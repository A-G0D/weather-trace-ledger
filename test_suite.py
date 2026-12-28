"""Run: python3 -B -m unittest test_suite  (temp dirs only; no network)."""
import bisect, csv, datetime as dt, json, math, os, random, shutil, tempfile, unittest
import suite


def write_csv(path, y0, y1, seed, amp=10.0, last=None, blank=0.0, drop=0.0):
    rng, a, d = random.Random(seed), 0.0, dt.date(y0, 1, 1)
    end, rows = last or dt.date(y1, 12, 31), []
    while d <= end:
        a = 0.6 * a + rng.gauss(0, 2)
        t = 15 + amp * math.sin(2 * math.pi * (d.timetuple().tm_yday - 110) / 365) + a
        if rng.random() >= drop:
            rows.append(["USW00013743", d.isoformat(), "0", "%.1f" % t if rng.random() >= blank else "", "%.1f" % (t - 8 + rng.gauss(0, 1))])
        d += dt.timedelta(1)
    with open(path, "w", newline="") as f:
        w = csv.writer(f); w.writerow(["STATION", "DATE", "PRCP", "TMAX", "TMIN"]); w.writerows(rows)


def brute_w1(x, y):
    xs, ys = sorted(x), sorted(y)
    pts, t = sorted(set(x) | set(y)), 0.0
    for a, b in zip(pts, pts[1:]):
        t += abs(bisect.bisect_right(xs, a) / len(xs) - bisect.bisect_right(ys, a) / len(ys)) * (b - a)
    return t


def S(m, lo, n=10): return {"mean": m, "lo": lo, "hi": None, "n": n}


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp()
        write_csv(os.path.join(cls.root, "monitor.csv"), 2018, 2025, 1)
        write_csv(os.path.join(cls.root, "fresh.csv"), 2026, 2026, 2, last=dt.date(2026, 12, 16))
        shutil.copy("suite.py", cls.root)  # method hash is of the suite.py file next to the module
        assert suite.cmd_freeze(cls.root) == 0 and suite.cmd_evaluate(cls.root) == 0

    @classmethod
    def tearDownClass(cls): shutil.rmtree(cls.root, ignore_errors=True)

    def clone(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        for f in os.listdir(self.root):
            shutil.copy(os.path.join(self.root, f), d)
        return d

    def edit(self, root, name, fn):
        p = os.path.join(root, name)
        with open(p, "rb") as f: b = f.read()
        with open(p, "wb") as f: f.write(fn(b))

    def test_w1_independent(self):
        rng = random.Random(5)
        for _ in range(300):
            x = [rng.randint(0, 9) + rng.choice((0, .5)) for _ in range(rng.randint(1, 14))]
            y = sorted(rng.randint(0, 12) for _ in range(rng.randint(1, 40)))
            P = [0.0]
            for v in y: P.append(P[-1] + v)
            self.assertAlmostEqual(suite.w1(sorted(x), y, P), brute_w1(x, y), places=9)
        a = sorted(rng.random() for _ in range(20)); b = sorted(rng.random() for _ in range(20))
        P = [0.0]
        for v in b: P.append(P[-1] + v)
        self.assertAlmostEqual(suite.w1(a, b, P), sum(abs(p - q) for p, q in zip(a, b)) / 20, places=9)

    def test_no_future_leakage_in_scores(self):
        m = suite.freeze_state(self.root)[1]["cand"]
        o = dt.date(2026, 3, 1).toordinal(); rng = random.Random(3)
        vals = [(rng.gauss(10, 3), rng.gauss(2, 3)) for _ in range(35)]
        self.assertEqual(m.scores(o, vals[:25]), m.scores(o, vals)[:25])
        self.assertTrue(all(x is None for x in m.scores(o, [(None, 1.0)] * 20)))

    def test_excluded_years_and_fresh_do_not_affect_freeze(self):
        d = self.clone(); os.remove(os.path.join(d, "fresh.csv"))
        self.edit(d, "monitor.csv", lambda b: b"\n".join(l.replace(b",", b",", 1) if not l[12:16] in (b"2023", b"2024", b"2025") else l.rsplit(b",", 2)[0] + b",99.0,99.0" for l in b.split(b"\n") if l))
        a, _ = suite.freeze_state(self.root); b, _ = suite.freeze_state(d)
        self.assertEqual(a["dev"], b["dev"]); self.assertNotEqual(a["inputs"]["monitor_csv_sha256"], b["inputs"]["monitor_csv_sha256"])
        self.assertEqual(a["inputs"]["used_rows_sha256"], b["inputs"]["used_rows_sha256"])
        with self.assertRaises(suite.SuiteError): suite.build_outputs(d)  # stale: input file hash changed

    def test_tamper_rejected(self):
        for name, fn in (("lock.json", lambda b: b + b" "), ("monitor.csv", lambda b: b.replace(b"2023-01-05", b"2023-01-05", 1) + b"\n")):
            d = self.clone(); self.edit(d, name, fn)
            with self.assertRaises(suite.SuiteError): suite.build_outputs(d)
        d = self.clone()
        self.assertTrue(suite.verify(d, legacy=False))
        for name in ("evidence.json", "dashboard.html"):
            d = self.clone(); self.edit(d, name, lambda b: b + b" ")
            self.assertFalse(suite.verify(d, legacy=False))
        d = self.clone(); self.edit(d, "fresh.csv", lambda b: b.replace(b"2026-02-01", b"2026-02-01", 1)[:-8] + b"1.0,1.0\n")
        self.assertFalse(suite.verify(d, legacy=False))
        d = self.clone(); self.edit(d, "fresh.csv", lambda b: b + b"USW00013743,2027-01-01,0,1,1\n")
        self.assertFalse(suite.verify(d, legacy=False))

    def test_freeze_refuses_overwrite(self):
        d = self.clone(); self.edit(d, "monitor.csv", lambda b: b + b"\n")
        before = open(os.path.join(d, "lock.json"), "rb").read()
        self.assertEqual(suite.main(["freeze"], d), 1)
        self.assertEqual(before, open(os.path.join(d, "lock.json"), "rb").read())

    def test_missing_dates_and_fields(self):
        d = self.clone()
        write_csv(os.path.join(d, "fresh.csv"), 2026, 2026, 4, last=dt.date(2026, 12, 16), blank=0.02, drop=0.02)
        ev = json.loads(suite.build_outputs(d)[0])
        self.assertLessEqual(ev["blocks_used"], ev["blocks_total"])
        self.assertIn(ev["decision"]["decision"], ("retain_raw", "promote_candidate"))
        write_csv(os.path.join(d, "fresh.csv"), 2026, 2026, 4, last=dt.date(2026, 12, 16), blank=0.3)
        ev = json.loads(suite.build_outputs(d)[0])
        self.assertEqual(ev["blocks_used"], 0); self.assertFalse(ev["decision"]["promote"])

    def test_gate_blocks_false_promotion(self):
        g = suite.CFG["gate"]; good = dict(alert_days=S(2, .5), incidents=S(1, 0), detection=S(0, -.1), delay=S(.5, None, 5))
        self.assertTrue(suite.decide(good, g, True, 10)["promote"])
        self.assertFalse(suite.decide(good, g, True, 5)["promote"])
        self.assertFalse(suite.decide(good, g, False, 10)["promote"])
        for k, v in (("alert_days", S(2, 0)), ("detection", S(-.3, -.5)), ("detection", S(0, -.3)), ("delay", S(3, None, 4)), ("delay", S(None, None, 0))):
            self.assertFalse(suite.decide(dict(good, **{k: v}), g, True, 10)["promote"], k)

    def test_evidence_consistency_and_determinism(self):
        ev_b, html_b, ev = suite.build_outputs(self.root)
        self.assertEqual(ev_b, open(os.path.join(self.root, "evidence.json"), "rb").read())
        self.assertEqual((ev_b, html_b), suite.build_outputs(self.root)[:2])
        body = {k: v for k, v in ev.items() if k != "id"}
        self.assertEqual(ev["id"], suite.sha(suite.canon(body)))
        self.assertEqual(ev["decision"], suite.decide({"alert_days": ev["summary"][0] and {k: ev["summary"][0][k] for k in ("mean", "lo", "hi", "n")},
                         "detection": {k: ev["summary"][2][k] for k in ("mean", "lo", "hi", "n")},
                         "delay": {k: ev["summary"][3][k] for k in ("mean", "lo", "hi", "n")}}, suite.CFG["gate"], ev["dev"]["eligible"], ev["blocks_used"]))
        self.assertLessEqual(ev["blocks_used"] * 35, ev["fresh_days"])

    def test_dashboard_safe_and_portable(self):
        html = open(os.path.join(self.root, "dashboard.html"), encoding="utf-8").read()
        for bad in ('src="', "fetch(", "XMLHttpRequest", 'href="http', "import(", self.root, "/Users"):
            self.assertNotIn(bad, html)
        self.assertNotIn("<", suite.js_json("</script><b>&"))
        self.assertIn("runs/index.html", html); self.assertIn("evidence_id", html)
        self.assertNotIn(self.root, open(os.path.join(self.root, "evidence.json")).read())

    def test_legacy_verify_subprocess(self):
        d = self.clone(); open(os.path.join(d, "plan.json"), "w").write("{}")
        for rc, want in ((0, True), (3, False)):
            open(os.path.join(d, "traceledger.py"), "w").write("import sys\nsys.exit(%d if sys.argv[1:]==['verify','plan.json','runs'] else 9)\n" % rc)
            self.assertEqual(suite.verify(d, legacy=True), want)


if __name__ == "__main__":
    unittest.main()
