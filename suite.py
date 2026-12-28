#!/usr/bin/env python3
"""Seasonal-alarm suite (MIT, stdlib only). From the repo root:
  python3 -B suite.py freeze | evaluate | verify"""
import bisect, csv, datetime as dt, hashlib, itertools, json, math, os, random, statistics, subprocess, sys

STATION = "USW00013743"
CFG = {"station": STATION, "train": [2018, 2020], "dev": [2021, 2022], "fresh_year": 2026,
       "window": 14, "min_valid": 10, "block": 35, "dur": 10, "onset": [16, 20], "detect_span": 14,
       "mags": [1.0, 1.5, 2.0], "dev_reps": 5, "seed": 20260101, "boot": 2000, "merge_gap": 7,
       "raw_q": 0.95, "cand_grid": [0.99, 0.975, 0.95, 0.925, 0.9], "sens_tol": 0.02,
       "clim_half": 15, "min_block_valid": 32,
       "gate": {"min_blocks": 8, "alert_ci_low_gt": 0.0, "det_diff_min": -0.05,
                "det_ci_low_min": -0.2, "delay_max_increase": 1.0}}
LIM = ["Raw baseline is a reconstruction (14-day rolling empirical W1 per feature vs the training distribution, scaled by training std, max across TMAX/TMIN); it is not necessarily identical to the legacy method.",
       "Injected shifts are synthetic sustained shifts. There are no real incident labels.",
       "Unmodified controls are real weather. An alert on a control is not necessarily a false positive.",
       "Fresh blocks are non-overlapping 35-day windows from one station and one year. They are not independent repeats; n is small and intervals are wide.",
       "Years 2023-2025 are excluded from selection and testing. fresh.csv is read once, after the freeze, with no re-tuning.",
       "Blocks with under 32 valid values per feature are excluded; windows with under 10 valid values give no score.",
       "Missing-value sentinels (-9999) are treated as missing. Units are used as supplied (metric)."]


class SuiteError(Exception):
    pass


def canon(o): return (json.dumps(o, sort_keys=True, indent=1) + "\n").encode()
def sha(b): return hashlib.sha256(b).hexdigest()
def r6(x): return None if x is None else round(x, 6)
def r4(x): return None if x is None else round(x, 4)
def iso(o): return dt.date.fromordinal(o).isoformat()
def doy(o): return min(dt.date.fromordinal(o).timetuple().tm_yday, 365) - 1
def qtile(xs, q): s = sorted(xs); return s[max(0, math.ceil(q * len(s)) - 1)]


def rd(p):
    try:
        with open(p, "rb") as f: return f.read()
    except OSError as e:
        raise SuiteError("cannot read %s: %s" % (os.path.basename(p), e.strerror))


def atomic(path, data):
    tmp = "%s.tmp%d" % (path, os.getpid())
    with open(tmp, "wb") as f:
        f.write(data); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)


def num(s):
    s = (s or "").strip()
    if not s: return None
    x = float(s)
    if not math.isfinite(x): raise ValueError(s)
    return None if x <= -9990 else x


def load(raw, years, strict):
    """CSV bytes -> {ordinal: (tmax, tmin)}. Rows outside `years` are skipped (or refused if strict)."""
    out = {}
    rdr = csv.DictReader(raw.decode("utf-8-sig").splitlines())
    if not rdr.fieldnames or not {"STATION", "DATE", "TMAX", "TMIN"} <= set(rdr.fieldnames):
        raise SuiteError("CSV header must contain STATION,DATE,TMAX,TMIN")
    for r in rdr:
        d = (r.get("DATE") or "").strip()
        try: y = int(d[:4])
        except ValueError: raise SuiteError("bad DATE %r" % d)
        if not years[0] <= y <= years[1]:
            if strict: raise SuiteError("date %s outside %d" % (d, years[0]))
            continue
        if (r.get("STATION") or "").strip() != STATION: raise SuiteError("unexpected station on %s" % d)
        try:
            o = dt.date.fromisoformat(d).toordinal()
            v = (num(r["TMAX"]), num(r["TMIN"]))
        except (ValueError, TypeError): raise SuiteError("bad value on %s" % d)
        if o in out: raise SuiteError("duplicate date " + d)
        out[o] = v
    return out


def w1(x, y, P):
    """Exact 1-D Wasserstein-1 between sorted sample x and sorted reference y (prefix sums P of y)."""
    n, m = len(x), len(y)

    def H(t):
        c = bisect.bisect_right(y, t)
        return (c * t - P[c]) / m
    tot = H(x[0])
    for i in range(1, n):
        a, b = x[i - 1], x[i]
        if a == b: continue
        c = i / n
        s = min(max(y[-(-i * m // n) - 1], a), b)
        ha, hs, hb = H(a), H(s), H(b)
        tot += c * (s - a) - (hs - ha) + (hb - hs) - c * (b - s)
    c = bisect.bisect_right(y, x[-1])
    return tot + ((P[m] - P[c]) - (m - c) * x[-1]) / m


class Model:
    def __init__(s, kind, train):
        s.clim = None
        cols = [[(o, v[f]) for o, v in sorted(train.items()) if v[f] is not None] for f in (0, 1)]
        if min(map(len, cols)) < 500: raise SuiteError("too few training values")
        s.raw_std = [statistics.pstdev([x for _, x in c]) for c in cols]
        if kind == "cand":  # training-only circular daily climatology (+-clim_half days)
            s.clim, h = [], CFG["clim_half"]
            for c in cols:
                sm, ct = [0.0] * 365, [0] * 365
                for o, x in c: sm[doy(o)] += x; ct[doy(o)] += 1
                tab = []
                for d in range(365):
                    n = sum(ct[(d + k) % 365] for k in range(-h, h + 1))
                    if not n: raise SuiteError("climatology gap")
                    tab.append(sum(sm[(d + k) % 365] for k in range(-h, h + 1)) / n)
                s.clim.append(tab)
        s.ref, s.std = [], []
        for f in (0, 1):
            xs = [s.tf(f, o, x) for o, x in cols[f]]
            ys = sorted(xs)
            s.ref.append((ys, [0.0] + list(itertools.accumulate(ys))))
            s.std.append(statistics.pstdev(xs))
        if min(s.std) <= 0: raise SuiteError("degenerate training data")

    def tf(s, f, o, x): return x if s.clim is None else x - s.clim[f][doy(o)]

    def scores(s, start, vals):
        """Causal: score at day i uses only days <= i of this block."""
        W = CFG["window"]
        tv = [[None if v[f] is None else s.tf(f, start + i, v[f]) for i, v in enumerate(vals)] for f in (0, 1)]
        out = [None] * len(vals)
        for i in range(W - 1, len(vals)):
            sc = []
            for f in (0, 1):
                xs = sorted(x for x in tv[f][i - W + 1:i + 1] if x is not None)
                if len(xs) < CFG["min_valid"]: break
                sc.append(w1(xs, s.ref[f][0], s.ref[f][1]) / s.std[f])
            else:
                out[i] = max(sc)
        return out


def blocks(data, y0, last):
    B, o0 = CFG["block"], dt.date(y0, 1, 1).toordinal()
    total = max(0, (last - o0 + 1) // B)
    res = []
    for i in range(total):
        o = o0 + i * B
        vals = [data.get(o + k, (None, None)) for k in range(B)]
        if all(sum(v[f] is not None for v in vals) >= CFG["min_block_valid"] for f in (0, 1)):
            res.append((i, o, vals))
    return res, total


def inject(vals, rng, sd):
    on, sg, mg = rng.randint(*CFG["onset"]), rng.choice((-1, 1)), rng.choice(CFG["mags"])
    out = []
    for i, v in enumerate(vals):
        if on <= i < on + CFG["dur"]:
            v = tuple(None if x is None else x + sg * mg * sd[f] for f, x in enumerate(v))
        out.append(v)
    return out, on, sg * mg


def episode_scores(models, o, vals, rng):
    inj, on, sh = inject(vals, rng, models["raw"].raw_std)
    return {"on": on, "shift": sh, **{k: (m.scores(o, vals), m.scores(o, inj)) for k, m in models.items()}}


def incidents(al):
    n, prev = 0, None
    for a in al:
        if prev is None or a - prev > CFG["merge_gap"]: n += 1
        prev = a
    return n


def judge(ep, k, thr):
    c, j = ep[k]; on = ep["on"]
    ca = [i for i, x in enumerate(c) if x is not None and x > thr]
    ja = [i for i, x in enumerate(j) if x is not None and x > thr]
    W = range(on, min(on + CFG["detect_span"] + 1, len(c)))
    cw, jw = [a for a in ca if a in W], [a for a in ja if a in W]
    det = bool(jw) and not cw  # incremental: alert in injected copy, none in same window of control
    return {"ctrl_days": len(ca), "ctrl_inc": incidents(ca), "inj_days": len(ja), "inj_inc": incidents(ja),
            "det": int(det), "delay": jw[0] - on if det else None, "ctrl_alerts": ca, "inj_alerts": ja}


def dev_study(models, data):
    bl = blocks(data, CFG["dev"][0], max(data))[0]
    if len(bl) < 10: raise SuiteError("development data too sparse")
    eps = [(r, episode_scores(models, o, v, random.Random("%s:dev:%d:%d" % (CFG["seed"], i, r))))
           for i, o, v in bl for r in range(CFG["dev_reps"])]
    cl = {k: [x for r, e in eps if r == 0 for x in e[k][0] if x is not None] for k in models}
    det = lambda k, t: sum(judge(e, k, t)["det"] for _, e in eps) / len(eps)
    frac = lambda k, t: sum(x > t for x in cl[k]) / len(cl[k])
    tr = round(qtile(cl["raw"], CFG["raw_q"]), 6); dr = det("raw", tr)
    pick = None
    for q in CFG["cand_grid"]:  # highest quantile (fewest alarms) that keeps synthetic sensitivity
        t = round(qtile(cl["cand"], q), 6)
        if det("cand", t) >= dr - CFG["sens_tol"]: pick = (q, t); break
    q, t = pick or (0.95, round(qtile(cl["cand"], 0.95), 6))
    dc = det("cand", t)
    return {"blocks": len(bl), "episodes": len(eps),
            "raw": {"thr": tr, "clean_alert_frac": r6(frac("raw", tr)), "det": r6(dr)},
            "cand": {"q": q, "thr": t, "clean_alert_frac": r6(frac("cand", t)), "det": r6(dc)},
            "eligible": dc >= dr - CFG["sens_tol"] and frac("cand", t) <= frac("raw", tr)}


def freeze_state(root):
    raw = rd(os.path.join(root, "monitor.csv"))  # only monitor.csv; 2023-2025 rows are skipped unparsed
    data = load(raw, [CFG["train"][0], CFG["dev"][1]], False)
    train = {o: v for o, v in data.items() if dt.date.fromordinal(o).year <= CFG["train"][1]}
    if len(train) < 700: raise SuiteError("too little training data")
    models = {"raw": Model("raw", train), "cand": Model("cand", train)}
    lock = {"schema": 1, "config": CFG, "method_sha256": sha(rd(os.path.abspath(__file__))),
            "inputs": {"monitor_csv_sha256": sha(raw), "used_rows_sha256": sha(canon(sorted(data.items()))),
                       "train_rows": len(train), "dev_rows": len(data) - len(train)},
            "dev": dev_study(models, data), "gate": CFG["gate"]}
    return lock, models


def stat(vals, tag):
    v = [x for x in vals if x is not None]
    if not v: return {"mean": None, "lo": None, "hi": None, "n": 0}
    rng, B = random.Random("%s:boot:%s" % (CFG["seed"], tag)), CFG["boot"]
    ms = sorted(sum(rng.choice(v) for _ in v) / len(v) for _ in range(B))
    return {"mean": r6(sum(v) / len(v)), "lo": r6(ms[int(.025 * B)]), "hi": r6(ms[int(.975 * B) - 1]), "n": len(v)}


def decide(st, gate, eligible, n):
    why = []
    if not eligible: why.append("development did not make the candidate eligible")
    if n < gate["min_blocks"]: why.append("only %d heldout blocks (need %d)" % (n, gate["min_blocks"]))
    a, d, dl = st["alert_days"], st["detection"], st["delay"]
    if a["lo"] is None or not a["lo"] > gate["alert_ci_low_gt"]: why.append("background-alert reduction not compellingly positive (CI lower bound not > %s)" % gate["alert_ci_low_gt"])
    if d["mean"] is None or d["mean"] < gate["det_diff_min"]: why.append("incremental detection loss beyond %s" % gate["det_diff_min"])
    if d["lo"] is None or d["lo"] < gate["det_ci_low_min"]: why.append("detection-difference CI lower bound below %s" % gate["det_ci_low_min"])
    if dl["n"] == 0: why.append("delay not assessable (no block detected by both)")
    elif dl["mean"] > gate["delay_max_increase"]: why.append("mean delay increase above %s days" % gate["delay_max_increase"])
    return {"promote": not why, "decision": "retain_raw" if why else "promote_candidate", "reasons": why}


def build_outputs(root):
    lockb = rd(os.path.join(root, "lock.json"))
    lock, models = freeze_state(root)
    if canon(lock) != lockb:
        raise SuiteError("stale or tampered state: lock.json differs from recomputation (monitor.csv, suite.py or lock.json changed)")
    fraw = rd(os.path.join(root, "fresh.csv"))
    fd = load(fraw, [CFG["fresh_year"]] * 2, True)
    if not fd: raise SuiteError("fresh.csv has no rows")
    bl, total = blocks(fd, CFG["fresh_year"], max(fd))
    thr = {"raw": lock["dev"]["raw"]["thr"], "cand": lock["dev"]["cand"]["thr"]}
    rows = []
    for i, o, v in bl:
        ep = episode_scores(models, o, v, random.Random("%s:fresh:%d" % (CFG["seed"], i)))
        row = {"i": i, "start": iso(o), "end": iso(o + CFG["block"] - 1), "onset": ep["on"],
               "onset_date": iso(o + ep["on"]), "shift": ep["shift"]}
        for k in models:
            row[k] = dict(judge(ep, k, thr[k]), thr=thr[k], ctrl=[r4(x) for x in ep[k][0]], inj=[r4(x) for x in ep[k][1]])
        rows.append(row)
    R, C = (lambda r: r["raw"]), (lambda r: r["cand"])
    both = lambda r: C(r)["delay"] - R(r)["delay"] if C(r)["delay"] is not None and R(r)["delay"] is not None else None
    st = {"alert_days": stat([R(r)["ctrl_days"] - C(r)["ctrl_days"] for r in rows], "a"),
          "incidents": stat([R(r)["ctrl_inc"] - C(r)["ctrl_inc"] for r in rows], "i"),
          "detection": stat([C(r)["det"] - R(r)["det"] for r in rows], "d"),
          "delay": stat([both(r) for r in rows], "l")}

    def mean(v):
        v = [x for x in v if x is not None]
        return r6(sum(v) / len(v)) if v else None
    meta = [("alert_days", "Background alert days per control block (diff = raw - candidate; positive = fewer alerts)", "ctrl_days"),
            ("incidents", "Background incidents per control block (diff = raw - candidate; positive = fewer)", "ctrl_inc"),
            ("detection", "Incremental detection rate (diff = candidate - raw; positive = better)", "det"),
            ("delay", "Detection delay in days, blocks detected by both (diff = candidate - raw; positive = slower)", "delay")]
    summary = [dict(label=l, raw=mean(R(r)[f] for r in rows), cand=mean(C(r)[f] for r in rows), **st[k]) for k, l, f in meta]
    ev = {"schema": 1, "lock_id": sha(lockb), "fresh_csv_sha256": sha(fraw), "fresh_days": len(fd),
          "blocks_total": total, "blocks_used": len(rows), "config": CFG, "dev": lock["dev"], "summary": summary,
          "decision": decide(st, CFG["gate"], lock["dev"]["eligible"], len(rows)), "blocks": rows, "limitations": LIM}
    ev["id"] = sha(canon(ev))
    return canon(ev), TPL.replace("__DATA__", js_json(ev)).encode(), ev


def js_json(o):
    return json.dumps(o, sort_keys=True).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def cmd_freeze(root):
    lock, _ = freeze_state(root); b = canon(lock); p = os.path.join(root, "lock.json")
    if os.path.exists(p):
        if rd(p) != b: raise SuiteError("lock.json exists and differs from recomputed freeze; refusing to overwrite")
        print("already frozen: lock_id " + sha(b)); return 0
    atomic(p, b); print("frozen: lock_id " + sha(b)); return 0


def cmd_evaluate(root):
    ev, html, e = build_outputs(root)
    atomic(os.path.join(root, "evidence.json"), ev); atomic(os.path.join(root, "dashboard.html"), html)
    print("evidence id %s: %s %s" % (e["id"], e["decision"]["decision"], "; ".join(e["decision"]["reasons"])))
    return 0


def verify(root, legacy=True):
    try: ev, html, _ = build_outputs(root)
    except SuiteError as e:
        print("FAIL recompute: %s" % e); return False
    ok = True
    for n, b in (("evidence.json", ev), ("dashboard.html", html)):
        try: same = rd(os.path.join(root, n)) == b
        except SuiteError: same = False
        print("%s %s expected sha256=%s" % ("OK  " if same else "FAIL", n, sha(b))); ok = ok and same
    if legacy:
        try:
            r = subprocess.run([sys.executable, "-B", "traceledger.py", "verify", "plan.json", "runs"], cwd=root,
                               capture_output=True, text=True, timeout=900)
            good, rc, tail = r.returncode == 0, r.returncode, (r.stdout + r.stderr).strip().splitlines()[-3:]
        except (OSError, subprocess.SubprocessError) as e:
            good, rc, tail = False, "n/a", [str(e)]
        print("%s legacy verify rc=%s" % ("OK  " if good else "FAIL", rc))
        for t in tail: print("     " + t)
        ok = ok and good
    return ok


def main(argv=None, root=None):
    a = sys.argv[1:] if argv is None else argv
    if root is None:
        root = os.getcwd()
        if os.path.realpath(root) != os.path.dirname(os.path.realpath(__file__)):
            print("run from the repo root (the directory containing suite.py)", file=sys.stderr); return 2
    try:
        if a == ["freeze"]: return cmd_freeze(root)
        if a == ["evaluate"]: return cmd_evaluate(root)
        if a == ["verify"]: return 0 if verify(root) else 1
    except SuiteError as e:
        print("REFUSED: %s" % e, file=sys.stderr); return 1
    print(__doc__, file=sys.stderr); return 2


TPL = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Seasonal alarm evaluation</title>
<style>
:root{color-scheme:light dark;--bg:#fff;--fg:#1a1a1a;--card:#f1f4f7;--ln:#6b7785;--raw:#9a3412;--cand:#1d4ed8}
@media(prefers-color-scheme:dark){:root{--bg:#14181c;--fg:#f0f0f0;--card:#1e252c;--ln:#8d99a6;--raw:#fdba74;--cand:#93c5fd}}
body{font:16px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg);max-width:62rem;margin:0 auto;padding:1rem}
section{background:var(--card);border-radius:8px;padding:1rem;margin:1rem 0}
table{border-collapse:collapse;width:100%}th,td{border-bottom:1px solid var(--ln);padding:.3rem;text-align:left}
button,textarea,input{font:inherit;color:inherit;background:var(--bg);border:2px solid var(--ln);border-radius:6px;padding:.3rem .6rem}
button[aria-pressed=true]{border-color:var(--cand);font-weight:700}
:focus-visible{outline:3px solid #f59e0b;outline-offset:2px}
#tl{display:flex;flex-wrap:wrap;gap:.4rem;padding:0;list-style:none}
textarea{width:100%;box-sizing:border-box;min-height:5rem}svg{width:100%;height:auto}
.banner{font-weight:700;padding:.6rem;border:2px solid var(--ln);border-radius:6px}pre{white-space:pre-wrap}
</style></head><body><main>
<h1>Seasonal NOAA alarm evaluation</h1>
<p>Evidence <code id="eid"></code><br>Lock <code id="lid"></code></p>
<p id="dec" class="banner" role="status"></p>
<section aria-labelledby="h1"><h2 id="h1">Paired results on heldout 2026 blocks</h2><div style="overflow-x:auto"><table id="sum"></table></div></section>
<section aria-labelledby="h2"><h2 id="h2">Heldout incident timeline</h2><p>Select a block. Left and right arrow keys move between blocks. Hit/miss is incremental detection of a synthetic shift.</p><ul id="tl"></ul>
<svg id="g" role="img" viewBox="0 0 640 280"></svg><div id="det"></div></section>
<section aria-labelledby="h3"><h2 id="h3">Notes</h2><label for="note">Note for the selected block</label><textarea id="note" maxlength="2000"></textarea>
<p><button id="exp" type="button">Export notes</button> <label for="imp">Import notes (JSON):</label> <input id="imp" type="file" accept="application/json,.json"></p><p id="st" role="status"></p></section>
<section><h2>Development (frozen) and gate</h2><pre id="dev"></pre></section>
<section><h2>Limitations</h2><ul id="lim"></ul></section>
<section><h2>Links</h2><ul><li><a id="legacy" href="runs/index.html">Legacy audit report</a></li><li><a href="runs/audit.json">Legacy audit evidence</a></li><li><a href="README.md">README</a></li><li><a href="GUIDE.md">GUIDE</a></li><li><a href="evidence.json">evidence.json</a></li><li><a href="lock.json">lock.json</a></li></ul></section>
<footer><p>Data: NOAA NCEI daily summaries, station USW00013743 (U.S. public domain). Not endorsed by NOAA. MIT licensed code.</p></footer>
</main><script type="application/json" id="d">__DATA__</script><script>
const D=JSON.parse(document.getElementById('d').textContent),$=i=>document.getElementById(i),NS='http://www.w3.org/2000/svg';
const E=(t,x,c)=>{const e=document.createElement(t);if(x!==undefined)e.textContent=x;if(c)e.className=c;return e};
const F=v=>v===null||v===undefined?'n/a':String(v);
let cur=0;const notes={};
$('eid').textContent=D.id;$('lid').textContent=D.lock_id;
$('dec').textContent=(D.decision.promote?'PROMOTE candidate':'RETAIN raw baseline')+(D.decision.reasons.length?': '+D.decision.reasons.join('; '):': all frozen gate criteria met');
const t=$('sum');t.createCaption().textContent='Fresh blocks used: '+D.blocks_used+' of '+D.blocks_total+'. Interval = seeded paired bootstrap over blocks.';
const hr=t.createTHead().insertRow();['Metric','Raw mean','Candidate mean','Paired difference','95% CI','n'].forEach(x=>{const c=E('th',x);c.scope='col';hr.appendChild(c)});
const tb=t.createTBody();D.summary.forEach(s=>{const r=tb.insertRow();[s.label,s.raw,s.cand,s.mean,'['+F(s.lo)+', '+F(s.hi)+']',s.n].forEach(x=>{r.insertCell().textContent=F(x)})});
$('dev').textContent=JSON.stringify({dev:D.dev,gate:D.config.gate},null,1);
D.limitations.forEach(x=>$('lim').appendChild(E('li',x)));
D.blocks.forEach((b,i)=>{const li=E('li'),bt=E('button',b.start+' to '+b.end+' (raw '+(b.raw.det?'hit':'miss')+', cand '+(b.cand.det?'hit':'miss')+')');bt.id='b'+i;bt.type='button';bt.setAttribute('aria-pressed','false');
bt.onclick=()=>sel(i);bt.onkeydown=e=>{const d=e.key==='ArrowRight'?1:e.key==='ArrowLeft'?-1:0;if(d&&D.blocks[i+d]){e.preventDefault();sel(i+d);$('b'+(i+d)).focus()}};li.appendChild(bt);$('tl').appendChild(li)});
function sel(i){cur=i;D.blocks.forEach((_,j)=>$('b'+j).setAttribute('aria-pressed',j===i));$('note').value=notes[i]||'';draw(D.blocks[i])}
$('note').oninput=e=>{if(D.blocks.length)notes[cur]=e.target.value};
function draw(b){const g=$('g');g.replaceChildren();const W=640,H=280,L=50,R=10,T=10,B=40,n=b.raw.ctrl.length,all=[];
['raw','cand'].forEach(k=>['ctrl','inj'].forEach(s=>b[k][s].forEach(v=>{if(v!==null)all.push(v/b[k].thr)})));
const ym=Math.max(2,...all)*1.05,X=i=>L+(W-L-R)*i/(n-1),Y=v=>T+(H-T-B)*(1-v/ym);
const S=(t,a)=>{const e=document.createElementNS(NS,t);for(const k in a)e.setAttribute(k,a[k]);return e};
const tx=(x,y,s,a)=>{const e=S('text',Object.assign({x:x,y:y,fill:'currentColor','font-size':12},a||{}));e.textContent=s;g.appendChild(e)};
g.appendChild(S('rect',{x:X(b.onset),y:T,width:X(b.onset+D.config.dur)-X(b.onset),height:H-T-B,fill:'#f59e0b',opacity:.25}));
g.appendChild(S('line',{x1:L,x2:W-R,y1:Y(1),y2:Y(1),stroke:'currentColor','stroke-width':1.5}));
g.appendChild(S('line',{x1:L,x2:W-R,y1:Y(0),y2:Y(0),stroke:'currentColor'}));
tx(L+4,Y(1)-4,'alert threshold = 1.0 (score / frozen threshold)');
for(let i=0;i<n;i+=7)tx(X(i),H-24,'d'+i,{'text-anchor':'middle'});
const stp=Math.ceil(ym/4);for(let v=0;v<=ym;v+=stp)tx(L-6,Y(v)+4,v,{'text-anchor':'end'});
tx(L,H-6,'solid = injected copy, dashed = unmodified control; orange = raw, blue = candidate; shaded = injection');
[['raw','ctrl',1],['raw','inj',0],['cand','ctrl',1],['cand','inj',0]].forEach(([k,s,dash])=>{let d='',pen=false;b[k][s].forEach((v,i)=>{if(v===null){pen=false;return}d+=(pen?'L':'M')+X(i).toFixed(1)+' '+Y(v/b[k].thr).toFixed(1);pen=true});
g.appendChild(S('path',{d:d,fill:'none','stroke-width':2,'stroke-dasharray':dash?'6 4':'0',style:'stroke:var(--'+k+')'}))});
g.setAttribute('aria-label','Score over threshold for block '+b.start+' to '+b.end+'. Raw '+(b.raw.det?'detected':'missed')+' the injected shift; candidate '+(b.cand.det?'detected':'missed')+' it.');
const d=$('det');d.replaceChildren();const ul=E('ul');
[['raw','Raw'],['cand','Candidate']].forEach(([k,nm])=>{const m=b[k];ul.appendChild(E('li',nm+': control alert days '+m.ctrl_days+' ('+m.ctrl_inc+' incidents; days '+(m.ctrl_alerts.join(', ')||'none')+'); injected alert days '+m.inj_days+' ('+m.inj_inc+' incidents); incremental detection '+(m.det?'yes':'no')+'; delay '+F(m.delay)+' days'))});
ul.appendChild(E('li','Injection: onset '+b.onset_date+' (day '+b.onset+'), '+D.config.dur+' days, shift '+b.shift+' x training std.'));d.appendChild(ul)}
$('exp').onclick=()=>{const n={};for(const k in notes)if(notes[k])n[k]=notes[k];
const u=URL.createObjectURL(new Blob([JSON.stringify({evidence_id:D.id,notes:n},null,1)],{type:'application/json'})),a=document.createElement('a');
a.href=u;a.download='notes-'+D.id.slice(0,12)+'.json';document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(u),1000);$('st').textContent='Exported '+Object.keys(n).length+' note(s).'};
$('imp').onchange=e=>{const f=e.target.files[0];if(!f)return;const r=new FileReader();r.onload=()=>{try{const j=JSON.parse(r.result);
if(!j||j.evidence_id!==D.id)throw 'evidence identity mismatch';if(typeof j.notes!=='object'||!j.notes)throw 'bad notes';const n={};
for(const k in j.notes){if(!/^\d+$/.test(k)||!D.blocks[+k]||typeof j.notes[k]!=='string'||j.notes[k].length>2000)throw 'invalid note entry';n[k]=j.notes[k]}
for(const k in notes)delete notes[k];Object.assign(notes,n);$('note').value=notes[cur]||'';$('st').textContent='Imported '+Object.keys(n).length+' note(s).'}
catch(x){$('st').textContent='Import rejected: '+x}e.target.value=''};r.readAsText(f)};
if(D.blocks.length)sel(0);else $('det').textContent='No eligible heldout blocks.';
</script></body></html>
'''

if __name__ == "__main__":
    sys.exit(main())
