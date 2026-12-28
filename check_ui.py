"""Optional browser check of the real dashboard.html. Run from the repo root:
  BROWSER_PATH=/path/to/chromium python3 -B check_ui.py
Uses an already-installed Playwright (Python) and chromium; no network."""
import json, os, pathlib, sys, tempfile, urllib.parse, urllib.request


def main():
    bp = os.environ.get("BROWSER_PATH")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIPPED: playwright not importable"); return 0
    if not bp or not os.path.exists(bp):
        print("SKIPPED: BROWSER_PATH not set to an existing executable"); return 0
    page_path = pathlib.Path.cwd() / "dashboard.html"
    if not page_path.exists():
        print("FAIL: dashboard.html missing (run suite.py evaluate)"); return 1
    eid = json.load(open("evidence.json"))["id"]
    fails = []

    def chk(c, m):
        print(("ok   " if c else "FAIL ") + m)
        if not c: fails.append(m)
    with sync_playwright() as p, tempfile.TemporaryDirectory() as td:
        br = p.chromium.launch(executable_path=bp, headless=True)
        pg = br.new_context(accept_downloads=True).new_page()
        reqs = []; pg.on("request", lambda r: reqs.append(r.url))
        pg.goto(page_path.as_uri())
        chk(pg.locator("#eid").inner_text() == eid, "evidence id shown matches evidence.json")
        chk(pg.locator("#b0").count() == 1, "timeline has a first block")
        if pg.locator("#b0").count():
            pg.focus("#b0"); pg.keyboard.press("Enter")
            chk(pg.get_attribute("#b0", "aria-pressed") == "true", "keyboard selects block 0")
            chk(pg.locator("#g path").count() == 4, "graph draws four series")
            pg.focus("#note"); pg.keyboard.type("check note")
            f = os.path.join(td, "n.json")
            pg.focus("#exp")
            with pg.expect_download() as dl: pg.keyboard.press("Enter")
            dl.value.save_as(f)
            j = json.load(open(f))
            chk(j["evidence_id"] == eid and j["notes"] == {"0": "check note"}, "export is tied to evidence id and holds the note")
            pg.fill("#note", "")
            pg.set_input_files("#imp", f)
            pg.wait_for_function("document.getElementById('st').textContent.startsWith('Imported')")
            chk(pg.input_value("#note") == "check note", "import restores the note")
            bad = os.path.join(td, "bad.json"); json.dump({"evidence_id": "x", "notes": {"0": "z"}}, open(bad, "w"))
            pg.set_input_files("#imp", bad)
            pg.wait_for_function("document.getElementById('st').textContent.startsWith('Import rejected')")
            chk(pg.input_value("#note") == "check note", "foreign-evidence import rejected, notes unchanged")
            if pg.locator("#b1").count():
                pg.focus("#b0"); pg.keyboard.press("ArrowRight")
                chk(pg.get_attribute("#b1", "aria-pressed") == "true", "arrow key moves selection")
        href = pg.get_attribute("#legacy", "href"); url = urllib.parse.urljoin(pg.url, href)
        lp = urllib.request.url2pathname(urllib.parse.urlparse(url).path)
        chk(url.startswith("file:") and os.path.exists(lp), "legacy report link is a relative file URL to an existing file")
        if os.path.exists(lp):
            pg.goto(url); chk(pg.url.endswith("runs/index.html") and bool(pg.content()), "legacy report opens")
        chk(all(u.startswith(("file:", "data:", "blob:")) for u in reqs), "no non-local requests")
        br.close()
    print("FAILED: %d" % len(fails) if fails else "all checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
