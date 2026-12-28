import contextlib, datetime as dt, io, json, os, random, subprocess, sys, tempfile, unittest

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import traceledger as tl

D0 = dt.date(2020, 1, 1)


def write_csv(path, n=300, shift=(240, 270), seed=3, head="date,a,b"):
    r = random.Random(seed)
    with open(path, "w", newline="") as f:
        f.write(head + "\n")
        for i in range(n):
            a = 10 + r.gauss(0, 1) + (6 if shift and shift[0] <= i < shift[1] else 0)
            f.write(f"{(D0 + dt.timedelta(i)).isoformat()},{a:.4f},{50 + 2 * r.gauss(0, 1):.4f}\n")


def plan_dict(**kw):
    p = {"schema_version": 1, "window": 7, "jobs": [{
        "id": "syn", "path": "syn.csv", "timestamp": "date", "time_format": "%Y-%m-%d", "interval_seconds": 86400,
        "features": ["a", "b"], "baseline_end": (D0 + dt.timedelta(139)).isoformat(),
        "calibration_end": (D0 + dt.timedelta(219)).isoformat()}]}
    p.update(kw)
    return p


def wj(path, o):
    with open(path, "w") as f:
        json.dump(o, f)


def rb(path):
    with open(path, "rb") as f:
        return f.read()


def wb(path, b):
    with open(path, "wb") as f:
        f.write(b)


def tree(d):
    return {os.path.relpath(os.path.join(r, f), d): rb(os.path.join(r, f)) for r, _, fs in os.walk(d) for f in fs}


def cli(*a):
    o, e = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
        rc = tl.main(list(a))
    return rc, o.getvalue(), e.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.td = t.name

    def p(self, *a):
        return os.path.join(self.td, *a)

    def mk(self, name="w", plan=None, **kw):
        d = self.p(name)
        os.makedirs(d)
        write_csv(os.path.join(d, "syn.csv"), **kw)
        pp = os.path.join(d, "plan.json")
        wj(pp, plan or plan_dict())
        return pp

    def batch(self, name="w", out="runs", **kw):
        pl = self.mk(name, **kw)
        o = self.p(out)
        self.assertEqual(cli("batch", pl, o)[0], 0)
        return pl, o


class Numerics(Base):
    def test_w1_oracle(self):
        r = random.Random(1)
        for _ in range(20):
            a, b = [r.gauss(0, 1) for _ in range(9)], [r.gauss(1, 2) for _ in range(9)]
            self.assertAlmostEqual(tl.w1(a, b), sum(abs(x - y) for x, y in zip(sorted(a), sorted(b))) / 9, 9)
        self.assertAlmostEqual(tl.w1([0], [1, 3]), 2.0)
        self.assertAlmostEqual(tl.w1([1, 3], [0]), 2.0)

    def test_median_oracle_and_prefix(self):
        z = [0.0] * 3 + [1.0] * 3
        self.assertEqual(tl.scores(z, 3, "median_shift")[5], 1.0)
        self.assertEqual(tl.scores(z, 3, "wasserstein")[5], 1.0)
        r = random.Random(2)
        z = [r.gauss(0, 1) if r.random() > .1 else None for _ in range(60)]
        for m in tl.METHODS:
            self.assertEqual(tl.scores(z, 5, m)[:40], tl.scores(z[:40], 5, m))

    def test_consolidate_oracle(self):
        self.assertEqual([(s, e) for s, e, _ in tl.consolidate([1, 2, 3, 9, 10], 2)], [(1, 3), (9, 10)])
        self.assertEqual([(s, e) for s, e, _ in tl.consolidate([1, 2, 3, 9, 10], 6)], [(1, 10)])

    def test_series_oracles_and_injection(self):
        pl, _ = self.batch()
        b = tl.run(pl)[2][0]
        h0, n, gap = b["segments"]["holdout_start"], b["n"], b["merge_gap"]
        for m in tl.METHODS:
            r = b["series"]["ratio"][m]
            al = [i for i in range(h0, n) if r[i] is not None and r[i] > 1]
            groups = []
            for i in al:
                if groups and i - groups[-1][1] <= gap:
                    groups[-1][1] = i
                else:
                    groups.append([i, i])
            self.assertEqual(b["holdout"][m]["alerts"], len(al))
            self.assertEqual([[x["start"], x["end"]] for x in b["incidents"][m]], groups)
            self.assertTrue(len(al) > 0)
            for e in b["injection"]["episodes"]:
                ctl = any(r[i] is not None and r[i] > 1 for i in range(e["start"], e["end"] + 7 + 1))
                self.assertEqual(e["control"][m], ctl)
        for rep in range(3):
            eps = sorted((e for e in b["injection"]["episodes"] if e["rep"] == rep), key=lambda e: e["start"])
            self.assertTrue(eps and eps[0]["start"] >= h0 + 14)
            for x, y in zip(eps, eps[1:]):
                self.assertLess(x["end"] + 7, y["start"])
        s = b["injection"]["summary"]["median_shift"]
        eps = b['injection']['episodes']
        self.assertTrue(eps)
        hits = 0
        ctrl = 0
        for ep in eps:
            ms = ep['hit']['median_shift']
            cs = ep['control']['median_shift']
            self.assertTrue(ms is None or (isinstance(ms, int) and not isinstance(ms, bool)))
            self.assertIsInstance(cs, bool)
            if ms is not None:
                self.assertTrue(ep['start'] <= ms <= ep['end'] + 7)
                hits += 1
            ctrl += int(cs)
        self.assertAlmostEqual(s['recall'], hits / len(eps), places=6)
        self.assertAlmostEqual(s['control_rate'], ctrl / len(eps), places=6)

    def test_no_leakage_and_baseline_version(self):
        a = tl.run(self.mk("a"))[2][0]
        b = tl.run(self.mk("b", shift=(250, 290)))[2][0]  # holdout-only change
        c = tl.run(self.mk("c", seed=9))[2][0]  # baseline data change
        self.assertEqual(a["baseline"], b["baseline"])
        self.assertEqual(a["thresholds"], b["thresholds"])
        self.assertNotEqual(a["baseline"]["id"], c["baseline"]["id"])
        self.assertNotEqual(a["content_hash"], b["content_hash"])

    def test_contract_hash(self):
        a = tl.run(self.mk("a"))
        b = tl.run(self.mk("b", plan=plan_dict(quantile=0.9)))
        self.assertNotEqual(a[1], b[1])
        self.assertNotEqual(a[0], b[0])
        self.assertEqual(a[2][0]["baseline"]["id"], b[2][0]["baseline"]["id"])


class Inputs(Base):
    def test_malformed(self):
        cases = {}
        for name, f in {
            "badcol": lambda p: p["jobs"][0].update(features=["a", "zz"]),
            "badfmt": lambda p: p["jobs"][0].update(time_format="%d/%m/%Y"),
            "offgrid": lambda p: p["jobs"][0].update(interval_seconds=172800),
            "abs": lambda p: p["jobs"][0].update(path="/etc/passwd"),
            "dotdot": lambda p: p["jobs"][0].update(path="../x.csv"),
            "dir": lambda p: p["jobs"][0].update(path="."),
            "bytes": lambda p: p.update(max_bytes=1000),
            "rows": lambda p: p.update(max_rows=10),
            "dupid": lambda p: p["jobs"].append(dict(p["jobs"][0])),
            "schema": lambda p: p.update(schema_version=2),
            "short": lambda p: p["jobs"][0].update(calibration_end="2020-10-01"),
            "window": lambda p: p.update(window=1),
            "order": lambda p: p["jobs"][0].update(baseline_end="2020-12-01"),
            "tz": lambda p: p["jobs"][0].update(baseline_end="2020-05-01T00:00:00+00:00"),
        }.items():
            with self.subTest(name):
                p = plan_dict()
                f(p)
                pl = self.mk("m_" + name, plan=p)
                for cmd in (["preview", pl], ["batch", pl, self.p("o_" + name)]):
                    rc, _, err = cli(*cmd)
                    self.assertNotEqual(rc, 0)
                    self.assertTrue(err.startswith("error:") or cmd[0] == "preview")
        d = self.p("bad")
        os.makedirs(d)
        wb(os.path.join(d, "plan.json"), b"{nope")
        self.assertNotEqual(cli("preview", os.path.join(d, "plan.json"))[0], 0)
        self.assertEqual(cli("bogus")[0], 2)

    def test_bad_timestamp_and_symlink(self):
        pl = self.mk("t")
        d = os.path.dirname(pl)
        wb(os.path.join(d, "syn.csv"), b"date,a,b\n2020-01-01,1,1\nnot-a-date,2,2\n")
        self.assertNotEqual(cli("preview", pl)[0], 0)
        os.remove(os.path.join(d, "syn.csv"))
        try:
            os.symlink(self.p("t", "plan.json"), os.path.join(d, "syn.csv"))
        except OSError:
            self.skipTest("no symlinks")
        rc, _, err = cli("preview", pl)
        self.assertNotEqual(rc, 0)

    def test_diagnostics_and_safe_text(self):
        d = self.p("g")
        os.makedirs(d)
        wb(os.path.join(d, "syn.csv"), ("date,a,b\x1b[31m\n2020-01-03,3,x\n2020-01-01,1,1\n2020-01-02,2,nan\n"
                                         "2020-01-02,9,\n2020-01-06,6,6\n").encode())
        p = plan_dict()
        p["jobs"][0]["features"] = ["a", "b\x1b[31m"]
        g = tl.norm_plan(p)
        S = tl.build_series(d, g["jobs"][0], g)
        x = S["diag"]
        self.assertEqual((S["n"], x["unique"], x["missing_steps"], x["gap_runs"], x["longest_gap"]), (6, 4, 2, 1, 2))
        self.assertEqual((x["duplicates"], x["conflicting_duplicates"], x["unsorted"], x["unparseable"], x["nonfinite"]),
                         (1, 1, True, 1, 1))
        self.assertEqual(x["missing_values"], [0, 2])
        wj(os.path.join(d, "plan.json"), p)
        rc, out, _ = cli("preview", os.path.join(d, "plan.json"))
        self.assertNotIn("\x1b", out)


class Outputs(Base):
    def test_determinism_and_summary(self):
        pl, o1 = self.batch("a", "r1")
        rc, out, _ = cli("batch", pl, self.p("r2"))
        self.assertEqual(tree(o1), tree(self.p("r2")))
        self.assertIn("job syn", out)
        self.assertIn("wasserstein", out)
        self.assertIn("median_shift", out)
        self.assertIn("caveats", out)
        self.assertEqual(cli("verify", pl, o1)[0], 0)
        self.assertEqual(cli("batch", pl, o1)[0], 0)  # idempotent
        self.assertEqual(tree(o1), tree(self.p("r2")))

    def test_html_safe_embedding(self):
        pl, o = self.batch()
        h = rb(os.path.join(o, "index.html")).decode()
        self.assertEqual(h.count("</script>"), 2)
        self.assertNotIn("innerHTML", h)

    def test_resume_recovery_and_foreign(self):
        pl, o = self.batch()
        ref = tree(o)
        for f in ("audit.json", "index.html", "jobs/syn.json"):
            os.remove(os.path.join(o, f))
        wb(os.path.join(o, "jobs", "syn.json.tl-tmp"), b"junk")
        wb(os.path.join(o, "mine.txt"), b"keep")
        self.assertEqual(cli("batch", pl, o)[0], 0)
        t = tree(o)
        self.assertEqual(t.pop("mine.txt"), b"keep")
        self.assertEqual(t, ref)
        self.assertEqual(cli("verify", pl, o)[0], 0)
        f = self.p("foreign")
        os.makedirs(f)
        wb(os.path.join(f, "x.txt"), b"x")
        rc, _, err = cli("batch", pl, f)
        self.assertNotEqual(rc, 0)
        self.assertEqual(os.listdir(f), ["x.txt"])

    def test_refusals(self):
        pl, o = self.batch()
        job = os.path.join(o, "jobs", "syn.json")
        good = rb(job)
        wb(job, good.replace(b'"window":7', b'"window":8'))
        rc, _, err = cli("verify", pl, o)
        self.assertNotEqual(rc, 0)
        self.assertIn("tamper", err)
        self.assertNotEqual(cli("batch", pl, o)[0], 0)
        wb(job, good)
        wb(os.path.join(o, "index.html"), b"<html>")
        self.assertIn("tamper", cli("verify", pl, o)[2])
        wb(os.path.join(o, "index.html"), rb(os.path.join(self.p("w"), "..", "w", "plan.json")))  # still wrong
        os.remove(os.path.join(o, "audit.json"))
        self.assertIn("partial", cli("verify", pl, o)[2])
        pl2, o2 = self.batch("w2", "runs2")
        write_csv(os.path.join(self.p("w2"), "syn.csv"), seed=4)
        self.assertIn("stale", cli("verify", pl2, o2)[2])
        self.assertIn("stale", cli("batch", pl2, o2)[2])

    def notes(self, pl, mutate=None):
        run_id, C, bodies = tl.run(pl)[:3]
        b = bodies[0]
        m = next(m for m in tl.METHODS if b["incidents"][m])
        ns = {f"syn|{m}|I001": {"status": "confirmed", "note": "x</script><b>é"}}
        o = {"kind": "traceledger-notes", "version": 1, "run_id": run_id, "contract_hash": C, "notes": ns,
             "checksum": tl.notes_sum(run_id, ns)}
        if mutate:
            mutate(o)
        path = self.p("notes_%d.json" % len(os.listdir(self.td)))
        wj(path, o)
        return path

    def test_replay(self):
        pl, o = self.batch()
        n = self.notes(pl)
        self.assertEqual(cli("replay", pl, o, n, self.p("r1"))[0], 0)
        self.assertEqual(cli("replay", pl, o, n, self.p("r2"))[0], 0)
        h = rb(self.p("r1", "index.html"))
        self.assertEqual(h, rb(self.p("r2", "index.html")))
        self.assertNotIn(b"</script><b>", h)
        self.assertIn(b"\\u003c/script", h)
        self.assertEqual(cli("replay", pl, o, n, self.p("r1"))[0], 0)  # idempotent
        bad = {
            "stale": lambda x: x.update(run_id="0" * 16),
            "key": lambda x: x["notes"].update({"syn|median_shift|I999": {"status": "confirmed", "note": ""}}),
            "status": lambda x: x["notes"][next(iter(x["notes"]))].update(status="bogus"),
            "tamper": lambda x: x["notes"][next(iter(x["notes"]))].update(note="changed"),
            "long": lambda x: x["notes"][next(iter(x["notes"]))].update(note="z" * 2001),
            "extra": lambda x: x.update(extra=1),
        }
        for name, f in bad.items():
            with self.subTest(name):
                rc, _, err = cli("replay", pl, o, self.notes(pl, f), self.p("rb_" + name))
                self.assertNotEqual(rc, 0)
                self.assertIn("notes:", err)
                self.assertFalse(os.path.exists(self.p("rb_" + name)))
        wb(self.p("junk.json"), b"[")
        self.assertNotEqual(cli("replay", pl, o, self.p("junk.json"), self.p("rj"))[0], 0)
        os.remove(os.path.join(o, "audit.json"))
        self.assertNotEqual(cli("replay", pl, o, n, self.p("r3"))[0], 0)

    def test_subprocess_cli(self):
        pl = self.mk()
        for a in (["preview", pl], ["batch", pl, self.p("sr")], ["verify", pl, self.p("sr")]):
            r = subprocess.run([sys.executable, "-B", os.path.join(HERE, "traceledger.py"), *a],
                               cwd=self.td, capture_output=True, text=True, timeout=300)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_bridge_stub(self):
        hd = self.p("hd")
        os.makedirs(hd)
        for f in ("schema.json", "monitor.csv"):
            wb(os.path.join(hd, f), b"{}")
        wb(os.path.join(hd, "sensor.py"), b"import os\nCALLS=[]\ndef main(argv):\n    CALLS.append((list(argv), os.path.exists(argv[3])))\n    return 0\n")
        old = tl.HERE
        tl.HERE = hd
        sys.modules.pop("sensor", None)
        self.addCleanup(lambda: (setattr(tl, "HERE", old), sys.modules.pop("sensor", None),
                                 sys.path.remove(hd) if hd in sys.path else None))
        out = self.p("bo")
        self.assertEqual(cli("bridge", out)[0], 0)
        calls = sys.modules["sensor"].CALLS
        self.assertEqual([c[0][0] for c in calls], ["freeze", "run", "verify"])
        self.assertEqual([len(c[0]) for c in calls], [4, 5, 5])
        self.assertFalse(calls[0][1])
        self.assertNotEqual(cli("bridge", out)[0], 0)  # no longer fresh


if __name__ == "__main__":
    unittest.main()
