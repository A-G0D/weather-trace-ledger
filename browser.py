#!/usr/bin/env python3
"""Real-Chromium UI check. Needs the Playwright Python package and BROWSER_PATH=<chromium executable>.
Builds its own synthetic data in a private temp folder, runs batch/replay via the CLI, loads files offline."""
import datetime as dt, json, math, os, random, subprocess, sys, tempfile
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
TL = str(HERE / "traceledger.py")


def cli(*a, ok=True):
    r = subprocess.run([sys.executable, "-B", TL, *map(str, a)], capture_output=True, text=True, timeout=300)
    if ok and r.returncode:
        sys.exit(f"CLI failed {a}: {r.stderr}")
    return r


def check(c, msg):
    if not c:
        sys.exit("FAIL: " + msg)
    print("ok:", msg)


def main():
    exe = os.environ.get("BROWSER_PATH")
    if not exe or not os.path.isfile(exe):
        sys.exit("set BROWSER_PATH to a Chromium executable")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sys.exit("playwright Python package is not available")
    with tempfile.TemporaryDirectory(prefix="tl-browser-") as td:
        td = Path(td)
        d0, r = dt.date(2022, 1, 1), random.Random(5)
        rows = ["date,a,b"]
        for i in range(400):
            a = 10 + r.gauss(0, 1) + (6 if 330 <= i < 361 else 0)
            rows.append(f"{(d0 + dt.timedelta(i)).isoformat()},{a:.4f},{50 + 2 * r.gauss(0, 1):.4f}")
        (td / "syn.csv").write_text("\n".join(rows) + "\n")
        plan = {"schema_version": 1, "window": 7, "jobs": [{
            "id": "syn", "path": "syn.csv", "timestamp": "date", "time_format": "%Y-%m-%d", "interval_seconds": 86400,
            "features": ["a", "b"], "baseline_end": (d0 + dt.timedelta(199)).isoformat(),
            "calibration_end": (d0 + dt.timedelta(279)).isoformat()}]}
        (td / "plan.json").write_text(json.dumps(plan))
        cli("batch", td / "plan.json", td / "runs")
        cli("verify", td / "plan.json", td / "runs")
        reqs = []
        with sync_playwright() as p:
            br = p.chromium.launch(executable_path=exe, headless=True)
            ctx = br.new_context(viewport={"width": 375, "height": 800}, accept_downloads=True, offline=True)
            pg = ctx.new_page()
            pg.on("request", lambda q: reqs.append(q.url))
            pg.goto((td / "runs" / "index.html").as_uri())
            check(pg.locator("#job option").count() == 1, "job selector populated")
            check(pg.locator("#tb tr").count() > 0, "incident rows rendered")
            check(pg.evaluate("document.documentElement.scrollWidth") <= 375, "no horizontal overflow at 375px")
            pg.keyboard.press("Tab")
            check(pg.evaluate("document.activeElement.className") == "skip", "first Tab reaches skip link")
            pg.select_option("#fs", "high")
            pg.select_option("#fs", "")
            pg.fill("#q", "I001")
            check(pg.locator("#tb tr").count() >= 1, "search filter keeps I001")
            pg.locator("#tb button").first.focus()
            pg.keyboard.press("Enter")
            check(pg.locator("#det svg[role=img]").count() == 1, "keyboard selection shows evidence chart")
            check(pg.evaluate("document.activeElement.tagName") == "BUTTON", "focus kept on incident button")
            pg.select_option("#status", "confirmed")
            note = "check <b>x</b> & done"
            pg.fill("#note", note)
            check(pg.locator("#det b").count() == 0, "note text rendered as text, not HTML")
            with pg.expect_download() as dl:
                pg.click("#export")
            dl.value.save_as(str(td / "notes.json"))
            exp = json.loads((td / "notes.json").read_text())
            check(json.loads(pg.input_value("#out")) == exp, "textarea mirrors downloaded export")
            check(len(exp["notes"]) == 1 and next(iter(exp["notes"].values()))["note"] == note, "export holds the review note")
            check(pg.evaluate("document.documentElement.scrollWidth") <= 375, "still no overflow with detail open")
            cli("replay", td / "plan.json", td / "runs", td / "notes.json", td / "restored")
            pg.goto((td / "restored" / "index.html").as_uri())
            pg.fill('#q', 'I001')
            pg.locator("#tb button").first.focus()
            pg.keyboard.press("Enter")
            check(pg.input_value("#note") == note and pg.input_value("#status") == "confirmed", "replay rehydrated annotation")
            bad = dict(exp, run_id="0" * 16)
            (td / "bad.json").write_text(json.dumps(bad))
            check(cli("replay", td / "plan.json", td / "runs", td / "bad.json", td / "rbad", ok=False).returncode != 0,
                  "CLI rejects stale notes")
            br.close()
        check(all(u.startswith(("file:", "blob:", "data:")) for u in reqs), "no network requests (offline)")
    print("browser checks passed")


if __name__ == "__main__":
    main()
