"""Weather Ledger daily sensor review extension (Python 3.12 stdlib only).
MIT License. Copyright (c) 2026 Project contributors.
Additive: independent of the earlier detector evaluation. Offline: no network, no data leaves the machine."""
import base64, csv, hashlib, json, math, os, re, shutil, sys, tempfile
from datetime import date, timedelta
from fractions import Fraction

VERSION = 1
METHOD = "seasonal-doy-window-v1"
STATUSES = ("pending", "confirmed", "dismissed", "needs_followup")
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
TOKEN = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NUM = re.compile(r"^-?\d{1,6}(\.\d{1,6})?$")
CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
WINS = ("fit", "calibration", "holdout")
SCALE = 1000


class SensorError(Exception):
    pass


def fail(m):
    raise SensorError(m)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def dumps(o):
    return json.dumps(o, sort_keys=True, indent=1) + "\n"


def canon(o):
    return json.dumps(o, sort_keys=True, separators=(",", ":")).encode()


def _pairs(p):
    d = {}
    for k, v in p:
        if k in d:
            fail("duplicate JSON key: %s" % k)
        d[k] = v
    return d


def _const(c):
    fail("nonfinite JSON number: %s" % c)


def load_json(path, limit=2_000_000):
    try:
        if os.path.getsize(path) > limit:
            fail("file too large: %s" % path)
        with open(path, "rb") as f:
            raw = f.read()
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_const), raw
    except (OSError, ValueError) as e:
        fail("cannot read %s: %s" % (path, e))


def _d(s):
    if not (isinstance(s, str) and ISO.match(s)):
        fail("bad ISO date %r" % (s,))
    try:
        return date.fromisoformat(s)
    except ValueError:
        fail("bad ISO date %r" % (s,))


def _int(v, lo=1, hi=10**9):
    return type(v) is int and lo <= v <= hi


def _num(v):
    return type(v) in (int, float) and math.isfinite(v)


def _tok(v):
    return isinstance(v, str) and bool(TOKEN.match(v))


def keys(o, req, opt=(), where="schema"):
    if not isinstance(o, dict):
        fail("%s must be an object" % where)
    if set(o) - set(req) - set(opt):
        fail("unknown %s keys: %s" % (where, sorted(set(o) - set(req) - set(opt))))
    if set(req) - set(o):
        fail("missing %s keys: %s" % (where, sorted(set(req) - set(o))))


def validate_schema(s):
    keys(s, ("schema_version", "date_column", "sensors", "windows", "limits", "policy"), ("title", "station"))
    if s["schema_version"] != 1:
        fail("unsupported schema_version")
    t = s.get("title", "")
    if not (isinstance(t, str) and len(t) <= 80 and not CTRL.search(t)):
        fail("bad title")
    if not (isinstance(s["date_column"], str) and s["date_column"]):
        fail("bad date_column")
    cols = [s["date_column"]]
    if "station" in s:
        keys(s["station"], ("column", "expected"), (), "station")
        if not (isinstance(s["station"]["column"], str) and s["station"]["column"] and _tok(s["station"]["expected"])):
            fail("bad station guard")
        cols.append(s["station"]["column"])
    if not (isinstance(s["sensors"], list) and 1 <= len(s["sensors"]) <= 8):
        fail("sensors must be a list of 1-8")
    names = []
    for x in s["sensors"]:
        keys(x, ("name", "column", "unit", "min", "max", "cost"), (), "sensor")
        if not (isinstance(x["name"], str) and NAME.match(x["name"])):
            fail("bad sensor name")
        if not (isinstance(x["column"], str) and x["column"]):
            fail("bad sensor column")
        if x["unit"] != "celsius":
            fail("only unit 'celsius' is supported")
        if not (_num(x["min"]) and _num(x["max"]) and x["min"] < x["max"]):
            fail("bad bounds for %s" % x["name"])
        if not _int(x["cost"], 1, 1000):
            fail("cost must be a positive integer")
        names.append(x["name"])
        cols.append(x["column"])
    if len(set(names)) != len(names) or len(set(cols)) != len(cols):
        fail("duplicate sensor/column names")
    keys(s["windows"], WINS, (), "windows")
    prev = None
    for w in WINS:
        v = s["windows"][w]
        if not (isinstance(v, list) and len(v) == 2):
            fail("window %s must be [start,end]" % w)
        a, b = _d(v[0]), _d(v[1])
        if a > b or (prev is not None and a <= prev):
            fail("windows must be ordered, non-empty, non-overlapping")
        prev = b
    keys(s["limits"], ("max_bytes", "max_rows", "max_span_days", "sample_display"), (), "limits")
    if not all(_int(v) for v in s["limits"].values()):
        fail("limits must be positive integers")
    if (_d(s["windows"]["holdout"][1]) - _d(s["windows"]["fit"][0])).days + 1 > s["limits"]["max_span_days"]:
        fail("time range exceeds max_span_days")
    p = s["policy"]
    keys(p, ("weekly_budget", "quantile", "half_width_days", "min_scale", "min_bucket_n", "high_severity_z"), (), "policy")
    if not (_int(p["weekly_budget"], 1, 10**6) and _int(p["half_width_days"], 0, 30) and _int(p["min_bucket_n"])):
        fail("bad policy integers")
    if not (_num(p["quantile"]) and 0 < p["quantile"] < 1 and _num(p["min_scale"]) and p["min_scale"] > 0
            and _num(p["high_severity_z"]) and p["high_severity_z"] > 0):
        fail("bad policy numbers")
    return s


def read_csv(path, sch, until, prefix_only):
    lim = sch["limits"]
    lo, hi = _d(sch["windows"]["fit"][0]), _d(sch["windows"]["holdout"][1])
    full, pre = hashlib.sha256(), hashlib.sha256()
    total = pbytes = 0
    rows, prev, header, stopped, ix = [], None, None, False, {}
    sc = sch["station"]["column"] if "station" in sch else None
    try:
        f = open(path, "rb")
    except OSError as e:
        fail("cannot open CSV: %s" % e)
    with f:
        for n, raw in enumerate(f, 1):
            total += len(raw)
            if total > lim["max_bytes"]:
                fail("input exceeds max_bytes")
            line = raw[:-1] if raw.endswith(b"\n") else raw
            line = line[:-1] if line.endswith(b"\r") else line
            if not line:
                fail("line %d: blank line" % n)
            try:
                fields = next(csv.reader([line.decode("utf-8")], strict=True))
            except (UnicodeDecodeError, csv.Error, StopIteration) as e:
                fail("line %d: malformed (%s)" % (n, e))
            if header is None:
                header = fields
                if len(set(header)) != len(header):
                    fail("duplicate header names")
                need = [sch["date_column"]] + [s["column"] for s in sch["sensors"]] + ([sc] if sc else [])
                if [c for c in need if c not in header]:
                    fail("header missing columns: %s" % [c for c in need if c not in header])
                ix = {c: header.index(c) for c in need}
                full.update(raw)
                pre.update(raw)
                pbytes = total
                continue
            if len(fields) != len(header):
                fail("line %d: expected %d fields, got %d" % (n, len(header), len(fields)))
            try:
                d = _d(fields[ix[sch["date_column"]]])
            except SensorError as e:
                fail("line %d: %s" % (n, e))
            if prev is not None and d <= prev:
                fail("line %d: duplicate or out-of-order date %s" % (n, d))
            if not lo <= d <= hi:
                fail("line %d: date %s outside schema windows" % (n, d))
            prev = d
            if prefix_only and d > until:
                stopped = True
                break
            if len(rows) >= lim["max_rows"]:
                fail("input exceeds max_rows")
            if sc and fields[ix[sc]] != sch["station"]["expected"]:
                fail("line %d: station guard mismatch" % n)
            vals = []
            for s in sch["sensors"]:
                t = fields[ix[s["column"]]]
                if t == "":
                    vals.append(None)
                    continue
                if not NUM.match(t):
                    fail("line %d: %s is not a finite decimal: %r" % (n, s["name"], t))
                x = float(t)
                if not s["min"] <= x <= s["max"]:
                    fail("line %d: %s=%s outside bounds" % (n, s["name"], t))
                vals.append(x)
            rows.append((d, vals))
            full.update(raw)
            if d <= until:
                pre.update(raw)
                pbytes = total
    if header is None or not rows:
        fail("CSV has no data rows")
    return {"rows": rows, "total": total, "sha": None if stopped else full.hexdigest(),
            "pbytes": pbytes, "psha": pre.hexdigest()}


def index_days(sch, rows):
    by, d, out = dict(rows), _d(sch["windows"]["fit"][0]), []
    while d <= rows[-1][0]:
        out.append((d, by.get(d)))
        d += timedelta(1)
    return out


def diagnostics(sch, days):
    k = sch["limits"]["sample_display"]
    gaps = [d.isoformat() for d, v in days if v is None]
    mf = {}
    for i, s in enumerate(sch["sensors"]):
        m = [d.isoformat() for d, v in days if v is not None and v[i] is None]
        mf[s["name"]] = {"count": len(m), "sample": m[:k]}
    return {"days": len(days), "gap_days": len(gaps), "gap_sample": gaps[:k], "missing_fields": mf}


def doy(d):
    return date(2000, d.month, d.day).timetuple().tm_yday - 1


def zscore(b, d, x):
    k = doy(d)
    return abs(x - b["expected"][k]) / b["scale"][k]


def derive(sch, days):
    p, w = sch["policy"], sch["windows"]
    f0, f1 = _d(w["fit"][0]), _d(w["fit"][1])
    c0, c1 = _d(w["calibration"][0]), _d(w["calibration"][1])
    base, thr, ncal = {}, {}, {}
    for i, s in enumerate(sch["sensors"]):
        n = s["name"]
        bk = [[] for _ in range(366)]
        for d, v in days:
            if v is not None and v[i] is not None and f0 <= d <= f1:
                bk[doy(d)].append(v[i])
        ex, sc = [], []
        for k in range(366):
            vs = [x for o in range(-p["half_width_days"], p["half_width_days"] + 1) for x in bk[(k + o) % 366]]
            if len(vs) < p["min_bucket_n"]:
                fail("training bucket %d for %s has %d < min_bucket_n" % (k, n, len(vs)))
            m = sum(vs) / len(vs)
            sd = math.sqrt(sum((x - m) ** 2 for x in vs) / len(vs))
            ex.append(round(m, 6))
            sc.append(round(max(sd, p["min_scale"]), 6))
        base[n] = {"expected": ex, "scale": sc}
        zs = sorted(zscore(base[n], d, v[i]) for d, v in days if c0 <= d <= c1 and v is not None and v[i] is not None)
        if not zs:
            fail("no calibration observations for %s" % n)
        thr[n] = round(zs[math.ceil(Fraction(repr(p["quantile"])) * len(zs)) - 1], 6)
        ncal[n] = len(zs)
    return base, thr, ncal


def make_lock(sch, sh, rd, days):
    base, thr, ncal = derive(sch, days)
    body = {"kind": "weather-ledger-sensor-lock", "lock_version": VERSION, "method": METHOD, "schema_sha256": sh,
            "prefix": {"bytes": rd["pbytes"], "sha256": rd["psha"], "until": sch["windows"]["calibration"][1]},
            "baseline": base, "thresholds": thr, "calibration_n": ncal,
            "holdout": "locked; descriptive only; not used for fitting, thresholds or choices"}
    body["lock_sha256"] = sha(canon(body))
    return body


def check_lock(sch, sh, rd, days, lock):
    keys(lock, ("kind", "lock_version", "method", "schema_sha256", "prefix", "baseline", "thresholds",
                "calibration_n", "holdout", "lock_sha256"), (), "lock")
    if sha(canon({k: v for k, v in lock.items() if k != "lock_sha256"})) != lock["lock_sha256"]:
        fail("lock corrupted: self-hash mismatch")
    if lock["schema_sha256"] != sh:
        fail("stale lock: schema fingerprint differs")
    exp = make_lock(sch, sh, rd, days)
    if lock["prefix"] != exp["prefix"]:
        fail("stale lock: CSV prefix differs from locked prefix")
    if dumps(exp) != dumps(lock):
        fail("stale or tampered lock: recomputation from CSV prefix differs")


def week_end(d):
    return d + timedelta(days=6 - d.weekday())


def mu(x):
    return "%d.%03d" % (x // SCALE, x % SCALE)


def knap(items, B):
    best = {0: (0, ())}
    for i, it in enumerate(items):
        for cost, (ben, idx) in list(best.items()):
            nc = cost + it["cost"]
            if nc > B:
                continue
            cand, cur = (ben + it["benefit"], idx + (i,)), best.get(nc)
            if cur is None or cand[0] > cur[0] or (cand[0] == cur[0] and cand[1] < cur[1]):
                best[nc] = cand
    return set(max(best.items(), key=lambda kv: (kv[1][0], -kv[0]))[1][1])


def greedy(items, B):
    left, out = B, {}
    for r, i in enumerate(sorted(range(len(items)), key=lambda i: (-items[i]["benefit"], i)), 1):
        c = items[i]["cost"]
        if c <= left:
            left -= c
            out[i] = (True, "severity rank %d; cost %d fit (budget left %d)" % (r, c, left))
        else:
            out[i] = (False, "severity rank %d; cost %d > remaining budget %d" % (r, c, left))
    return out


def build_events(sch, lock, days):
    B = sch["policy"]["weekly_budget"]
    hi = round(sch["policy"]["high_severity_z"] * SCALE)
    by, last, weeks, events = dict(days), days[-1][0], [], []
    for w in ("calibration", "holdout"):
        a, end = (_d(x) for x in sch["windows"][w])
        groups, d = {}, a
        while d <= min(end, last):
            groups.setdefault(week_end(d), []).append(d)
            d += timedelta(1)
        for we in sorted(groups):
            items, rows = [], []
            for d in groups[we]:
                v = by.get(d)
                row = {"date": d.isoformat(), "gap": v is None, "sensors": []}
                for i, s in enumerate(sch["sensors"]):
                    n, bl, k = s["name"], lock["baseline"][s["name"]], doy(d)
                    thr = lock["thresholds"][n]
                    e = {"name": n, "expected": bl["expected"][k], "observed": None, "z": None, "exceed": False}
                    if v is not None and v[i] is not None:
                        zz = zscore(bl, d, v[i])
                        e.update(observed=v[i], z=round(zz, 4), exceed=zz > thr)
                        if zz > thr:
                            items.append({"date": d.isoformat(), "sensor": n, "cost": s["cost"], "z": round(zz, 4),
                                          "benefit": max(1, round((zz - thr) * SCALE)), "obs": v[i],
                                          "exp": bl["expected"][k], "scale": bl["scale"][k], "thr": thr,
                                          "dir": "above" if v[i] > bl["expected"][k] else "below"})
                    row["sensors"].append(e)
                rows.append(row)
            ks, gr = knap(items, B), greedy(items, B)
            kc, ku = sum(items[i]["cost"] for i in ks), sum(items[i]["benefit"] for i in ks)
            gs = [i for i in gr if gr[i][0]]
            key = "%s:%s" % (w, we.isoformat())
            ids = []
            for i, it in enumerate(items):
                eid = sha(("%s|%s|%s" % (lock["lock_sha256"], it["date"], it["sensor"])).encode())[:16]
                ids.append(eid)
                if i in ks:
                    kr = "in optimal set (week cost %d of budget %d)" % (kc, B)
                elif it["cost"] > B:
                    kr = "cost %d exceeds weekly budget %d" % (it["cost"], B)
                else:
                    kr = "optimal set (cost %d of %d, utility %s) does not include it" % (kc, B, mu(ku))
                events.append({"id": eid, "window": w, "week": key, "week_end": we.isoformat(), "date": it["date"],
                               "sensor": it["sensor"], "direction": it["dir"], "observed": it["obs"],
                               "expected": it["exp"], "scale": it["scale"], "z": it["z"], "threshold": it["thr"],
                               "benefit_micro": it["benefit"], "cost": it["cost"], "high_severity": it["benefit"] >= hi,
                               "knapsack": {"selected": i in ks, "reason": kr},
                               "greedy": {"selected": gr[i][0], "reason": gr[i][1]}})
            weeks.append({"key": key, "window": w, "week_end": we.isoformat(), "budget": B, "days": rows,
                          "event_ids": ids, "knapsack": {"cost": kc, "utility_micro": ku},
                          "greedy": {"cost": sum(items[i]["cost"] for i in gs),
                                     "utility_micro": sum(items[i]["benefit"] for i in gs)}})
    return weeks, events


def metrics(sch, events, weeks, w):
    ws, es = [x for x in weeks if x["window"] == w], [e for e in events if e["window"] == w]
    out = {"weeks": len(ws), "weeks_with_exceedances": sum(1 for x in ws if x["event_ids"]), "exceedances": len(es),
           "available_utility_micro": sum(e["benefit_micro"] for e in es),
           "high_severity": sum(1 for e in es if e["high_severity"]), "policies": {}}
    for pol in ("knapsack", "greedy"):
        sel = [e for e in es if e[pol]["selected"]]
        out["policies"][pol] = {
            "reviewed": len(sel), "total_cost": sum(e["cost"] for e in sel),
            "utility_micro": sum(e["benefit_micro"] for e in sel),
            "missed_high": sum(1 for e in es if e["high_severity"] and not e[pol]["selected"]),
            "coverage": {s["name"]: [sum(1 for e in sel if e["sensor"] == s["name"]),
                                     sum(1 for e in es if e["sensor"] == s["name"])] for s in sch["sensors"]}}
    return out


def comparison(sch, M, diag):
    p = sch["policy"]
    L = ["Weather Ledger daily sensor review: policy comparison",
         "method %s | weekly budget %d | threshold quantile %s | costs %s" % (
             METHOD, p["weekly_budget"], p["quantile"], ", ".join("%s=%d" % (s["name"], s["cost"]) for s in sch["sensors"])),
         "fit window trains seasonal scales only; calibration window sets thresholds only; holdout is locked, descriptive only, and chose nothing.", ""]
    for w in ("calibration", "holdout"):
        m = M[w]
        L.append("[%s] %s to %s | weeks=%d with_exceedances=%d exceedances=%d high_severity=%d available_utility=%s" % (
            w, sch["windows"][w][0], sch["windows"][w][1], m["weeks"], m["weeks_with_exceedances"], m["exceedances"],
            m["high_severity"], mu(m["available_utility_micro"])))
        for pol in ("knapsack", "greedy"):
            q = m["policies"][pol]
            L.append("  %-9s reviewed=%d total_cost=%d utility=%s missed_high=%d coverage=%s" % (
                pol, q["reviewed"], q["total_cost"], mu(q["utility_micro"]), q["missed_high"],
                " ".join("%s=%d/%d" % (n, c[0], c[1]) for n, c in q["coverage"].items())))
        L.append("  knapsack minus greedy utility=%s" % mu(m["policies"]["knapsack"]["utility_micro"] - m["policies"]["greedy"]["utility_micro"]))
    L += ["", "diagnostics: days=%d gap_days=%d %s" % (diag["days"], diag["gap_days"], " ".join(
        "missing_%s=%d" % (n, v["count"]) for n, v in diag["missing_fields"].items())),
          "gap sample (first %d): %s" % (len(diag["gap_sample"]), ", ".join(diag["gap_sample"]) or "none"),
          "Gaps and missing fields are never imputed; they yield no exceedance.", "",
          "review burden = reviewed items and total cost; coverage = reviewed/exceedances per sensor.",
          "Proxy utility = sum of (z - calibrated threshold) over reviewed exceedances. It is a defined proxy, not measured",
          "incident detection, forecast skill or demonstrated benefit of reviewing; no no-review baseline is evaluated.",
          "Knapsack maximises utility per week exactly; greedy takes descending severity under the same budget.", ""]
    return "\n".join(L)


def build(sch, sh, rd, days, lock):
    weeks, events = build_events(sch, lock, days)
    M = {w: metrics(sch, events, weeks, w) for w in ("calibration", "holdout")}
    diag = diagnostics(sch, days)
    ev = dumps({"format": "weather-ledger-sensor-events", "version": 1, "lock_sha256": lock["lock_sha256"],
                "events": events}).encode()
    run = {"lock_sha256": lock["lock_sha256"], "csv_sha256": rd["sha"], "schema_sha256": sh,
           "run_id": sha(("%s|%s|%s" % (lock["lock_sha256"], rd["sha"], sha(ev))).encode())[:32]}
    return {"weeks": weeks, "events": events, "diag": diag, "cmp": comparison(sch, M, diag), "ev": ev, "run": run,
            "title": sch.get("title") or "Daily sensor review", "csv_bytes": rd["total"]}


CSS = """:root{color-scheme:light}body{font:16px/1.5 system-ui,sans-serif;margin:0;color:#1a1a1a;background:#f6f7f9}
header,main{max-width:64rem;margin:0 auto;padding:.75rem 1rem}
section{background:#fff;border:1px solid #c8ccd2;border-radius:6px;padding:.75rem 1rem;margin:0 0 1rem}
a{color:#0b4fa8}:focus-visible{outline:3px solid #b35900;outline-offset:2px}
.skip{position:absolute;left:-999px}.skip:focus{left:.5rem;top:.5rem;background:#fff;padding:.25rem}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:.85rem}
#tl{list-style:none;margin:.5rem 0;padding:0;display:flex;flex-wrap:wrap;gap:.4rem;max-height:14rem;overflow:auto}
button,select,textarea{font:inherit;min-height:2.5rem}
.week{padding:.25rem .6rem;border:1px solid #5b6470;background:#fff;border-radius:4px;cursor:pointer}
.week[data-count="0"]{color:#4a5260;border-style:dashed}
.week[aria-pressed="true"]{background:#0b4fa8;color:#fff;border-style:solid}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:.9rem}
td,th{border:1px solid #c8ccd2;padding:.2rem .4rem;text-align:left}
.ev{margin:.75rem 0;border:1px solid #8a919c;border-radius:6px}textarea{width:100%;box-sizing:border-box}
@media(max-width:600px){body{font-size:15px}.week{flex:1 1 100%}}"""

JS = r"""const D=JSON.parse(document.getElementById('data').textContent);
const E={};D.events.forEach(e=>E[e.id]=e);const S=Object.assign({},D.decisions);
const $=i=>document.getElementById(i);
const h=(t,a,...k)=>{const e=document.createElement(t);for(const x in a)e.setAttribute(x,a[x]);e.append(...k);return e};
const m=x=>(x/1000).toFixed(3);let cur=null;
document.title=D.title;$('t').textContent=D.title;$('cmp').textContent=D.comparison;
$('prov').textContent=['run_id '+D.run.run_id,'lock_sha256 '+D.run.lock_sha256,'csv_sha256 '+D.run.csv_sha256,'schema_sha256 '+D.run.schema_sha256,'Checksums detect accidental change; they do not authenticate the reviewer.','Diagnostics: '+JSON.stringify(D.diag)].join('\n');
function count(){const n=Object.values(S).filter(d=>d.status!=='pending'||d.note!=='').length;
$('dcount').textContent=n+' decision(s) recorded of '+D.events.length+' exceedance event(s).'+(D.restored?' Restored from decisions file sha256 '+D.restored+'.':'')}
function tl(){const t=$('tl');t.replaceChildren();const w=$('win').value,o=$('only').checked;
const ws=D.weeks.filter(x=>(w==='all'||x.window===w)&&(!o||x.event_ids.length));
if(!ws.length)t.append(h('li',{},'No weeks match this filter.'));
ws.forEach(x=>{const b=h('button',{type:'button','class':'week','data-week':x.key,'data-count':String(x.event_ids.length),'aria-pressed':String(x.key===cur)},x.window+' '+x.week_end+' \u00b7 '+x.event_ids.length+' exceedance(s)');b.onclick=()=>pick(x.key);t.append(h('li',{},b))})}
$('tl').addEventListener('keydown',e=>{const b=[...$('tl').querySelectorAll('button')],i=b.indexOf(document.activeElement);if(i<0)return;
const k={ArrowRight:i+1,ArrowDown:i+1,ArrowLeft:i-1,ArrowUp:i-1,Home:0,End:b.length-1}[e.key];if(k===undefined)return;e.preventDefault();b[Math.max(0,Math.min(b.length-1,k))].focus()});
function pick(k){cur=k;tl();const w=D.weeks.find(x=>x.key===k),box=$('week');box.replaceChildren();if(!w)return;
box.append(h('p',{},'Window '+w.window+(w.window==='holdout'?' (locked holdout, descriptive only)':'')+'. Week closes '+w.week_end+'. Budget '+w.budget+'. Knapsack: cost '+w.knapsack.cost+', utility '+m(w.knapsack.utility_micro)+'. Greedy: cost '+w.greedy.cost+', utility '+m(w.greedy.utility_micro)+'.'));
const tb=h('table',{}),tbd=h('tbody');
tb.append(h('caption',{},'Observed vs expected (Celsius); z = |observed - expected| / seasonal scale'),h('thead',{},h('tr',{},...['Date','Sensor','Observed','Expected','z','State'].map(x=>h('th',{scope:'col'},x)))),tbd);
w.days.forEach(d=>d.sensors.forEach(s=>tbd.append(h('tr',{},h('td',{},d.date),h('td',{},s.name),h('td',{},s.observed===null?'':String(s.observed)),h('td',{},String(s.expected)),h('td',{},s.z===null?'':String(s.z)),h('td',{},d.gap?'gap (no row)':s.observed===null?'missing value':s.exceed?'EXCEEDS threshold':'within')))));
box.append(h('div',{'class':'scroll',tabindex:'0',role:'region','aria-label':'Daily observations'},tb));
if(!w.event_ids.length)box.append(h('p',{},'No exceedances this week. Nothing to review; controls remain available.'));
w.event_ids.forEach(id=>{const e=E[id],d=S[id]||{status:'pending',note:''};
const f=h('fieldset',{'class':'ev'},h('legend',{},e.date+' '+e.sensor+' ('+e.direction+', z '+e.z+' > threshold '+e.threshold+')'),
h('p',{},'Observed '+e.observed+' vs expected '+e.expected+'; benefit '+m(e.benefit_micro)+(e.high_severity?' (high severity)':'')+'; cost '+e.cost+'.'),
h('p',{},'Knapsack: '+(e.knapsack.selected?'CHOSEN':'excluded')+' - '+e.knapsack.reason),
h('p',{},'Greedy: '+(e.greedy.selected?'CHOSEN':'excluded')+' - '+e.greedy.reason));
const sel=h('select',{'class':'status','data-id':id,id:'s'+id});
D.statuses.forEach(s=>{const o=h('option',{value:s},s);if(s===d.status)o.selected=true;sel.append(o)});
const ta=h('textarea',{'class':'note','data-id':id,id:'n'+id,maxlength:'1000',rows:'2'});ta.value=d.note;
const up=()=>{S[id]={status:sel.value,note:ta.value};count()};sel.onchange=up;ta.oninput=up;
f.append(h('label',{'for':'s'+id},'Status '),sel,h('br'),h('label',{'for':'n'+id},'Note '),ta);box.append(f)})}
$('export').onclick=()=>{const ds=Object.keys(S).sort().filter(i=>S[i].status!=='pending'||S[i].note!=='').map(i=>({id:i,status:S[i].status,note:S[i].note}));
const r=D.run,p={format:'weather-ledger-sensor-decisions',version:1,run_id:r.run_id,lock_sha256:r.lock_sha256,csv_sha256:r.csv_sha256,schema_sha256:r.schema_sha256,decisions:ds};
const u=URL.createObjectURL(new Blob([JSON.stringify(p,null,1)+'\n'],{type:'application/json'}));
const a=h('a',{href:u,download:'decisions.json'});document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(u),1000)};
$('win').onchange=tl;$('only').onchange=tl;
const f0=D.weeks.find(x=>x.event_ids.length)||D.weeks[0];tl();count();
if(f0)pick(f0.key);else $('week').textContent='No data weeks fall inside the review windows.';"""

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src '@@HASH@@'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Daily sensor review</title><style>@@CSS@@</style></head><body>
<a class="skip" href="#detail">Skip to details</a>
<header><h1 id="t">Daily sensor review</h1><p><a href="../report/index.html">Back to Weather Ledger report</a></p></header>
<main>
<section aria-labelledby="hc"><h2 id="hc">Policy comparison</h2><pre id="cmp"></pre></section>
<section aria-labelledby="ht"><h2 id="ht">Weekly timeline</h2>
<label for="win">Window </label><select id="win"><option value="all">all</option><option value="calibration">calibration</option><option value="holdout">holdout (locked, descriptive)</option></select>
<label><input type="checkbox" id="only"> Only weeks with exceedances</label>
<ul id="tl" aria-label="Weeks; arrow keys move between weeks"></ul></section>
<section id="detail" tabindex="-1" aria-labelledby="hd"><h2 id="hd">Week details</h2><div id="week"></div></section>
<section aria-labelledby="hx"><h2 id="hx">Reviewer decisions</h2><p id="dcount" role="status"></p>
<button type="button" id="export">Export decisions (JSON)</button></section>
<section aria-labelledby="hp"><h2 id="hp">Provenance</h2><pre id="prov"></pre></section>
</main>
<script type="application/json" id="data">@@DATA@@</script>
<script>@@JS@@</script></body></html>
"""


def render_html(b, decs, dsha):
    data = {"title": b["title"], "run": b["run"], "weeks": b["weeks"], "events": b["events"], "comparison": b["cmp"],
            "diag": b["diag"], "decisions": decs, "restored": dsha, "statuses": list(STATUSES)}
    j = json.dumps(data, sort_keys=True, separators=(",", ":"))
    j = j.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    h = "sha256-" + base64.b64encode(hashlib.sha256(JS.encode()).digest()).decode()
    return (PAGE.replace("@@HASH@@", h).replace("@@CSS@@", CSS).replace("@@JS@@", JS).replace("@@DATA@@", j))


def desk_files(b):
    html, cmp_b = render_html(b, {}, None).encode(), b["cmp"].encode()
    man = dict(b["run"], format="weather-ledger-sensor-manifest", version=1, csv_bytes=b["csv_bytes"],
               files={"index.html": sha(html), "events.json": sha(b["ev"]), "comparison.txt": sha(cmp_b)},
               note="Checksums detect accidental change only; they do not authenticate the reviewer.")
    return {"index.html": html, "events.json": b["ev"], "comparison.txt": cmp_b, "manifest.json": dumps(man).encode()}


def write_dir(path, files):
    if os.path.lexists(path):
        fail("refusing to overwrite existing path: %s" % path)
    parent = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(parent):
        fail("parent directory does not exist: %s" % parent)
    tmp = tempfile.mkdtemp(prefix=".sensor-tmp-", dir=parent)
    try:
        for n, data in files.items():
            with open(os.path.join(tmp, n), "xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        os.chmod(tmp, 0o755)
        if os.path.lexists(path):
            fail("refusing to overwrite existing path: %s" % path)
        os.rename(tmp, path)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def write_file(path, data):
    if os.path.lexists(path):
        fail("refusing to overwrite existing path: %s" % path)
    fd, tmp = tempfile.mkstemp(prefix=".sensor-tmp-", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o644)
        try:
            os.link(tmp, path)
        except FileExistsError:
            fail("refusing to overwrite existing path: %s" % path)
    finally:
        os.unlink(tmp)


def check_desk(desk, files):
    if os.path.islink(desk) or not os.path.isdir(desk):
        fail("desk is not a directory: %s" % desk)
    if sorted(os.listdir(desk)) != sorted(files):
        fail("desk file set differs: %s" % sorted(os.listdir(desk)))
    for n, data in files.items():
        p = os.path.join(desk, n)
        if os.path.islink(p):
            fail("desk file is a symlink: %s" % n)
        with open(p, "rb") as f:
            if f.read(len(data) + 1) != data:
                fail("desk file %s differs from deterministic recomputation (corrupted or stale)" % n)


def context(sp, cp, lp):
    o, raw = load_json(sp)
    sch, sh = validate_schema(o), sha(raw)
    rd = read_csv(cp, sch, _d(sch["windows"]["calibration"][1]), False)
    days = index_days(sch, rd["rows"])
    lock, _ = load_json(lp)
    check_lock(sch, sh, rd, days, lock)
    return sch, sh, rd, days, lock


def load_decisions(obj, run, ids):
    keys(obj, ("format", "version", "run_id", "lock_sha256", "csv_sha256", "schema_sha256", "decisions"), (), "decisions")
    if obj["format"] != "weather-ledger-sensor-decisions" or obj["version"] != 1:
        fail("not a sensor decisions file")
    for k in ("run_id", "lock_sha256", "csv_sha256", "schema_sha256"):
        if obj[k] != run[k]:
            fail("stale or foreign decisions: %s differs" % k)
    if not isinstance(obj["decisions"], list):
        fail("decisions must be a list")
    out = {}
    for d in obj["decisions"]:
        keys(d, ("id", "status", "note"), (), "decision")
        if not isinstance(d["id"], str):
            fail("decision id must be a string")
        if d["id"] in out:
            fail("duplicate decision id %s" % d["id"])
        if d["id"] not in ids:
            fail("unknown event id %s" % d["id"])
        if not isinstance(d["status"], str) or d["status"] not in STATUSES:
            fail("invalid status for %s" % d["id"])
        if not isinstance(d["note"], str) or len(d["note"]) > 1000 or CTRL.search(d["note"]):
            fail("invalid note for %s" % d["id"])
        out[d["id"]] = {"status": d["status"], "note": d["note"]}
    return out


def cmd_freeze(sp, cp, lp):
    o, raw = load_json(sp)
    sch = validate_schema(o)
    rd = read_csv(cp, sch, _d(sch["windows"]["calibration"][1]), True)
    lock = make_lock(sch, sha(raw), rd, index_days(sch, rd["rows"]))
    write_file(lp, dumps(lock).encode())
    print("locked %s (prefix %d bytes through %s; lock_sha256 %s)" % (lp, rd["pbytes"], lock["prefix"]["until"], lock["lock_sha256"]))
    return 0


def cmd_run(sp, cp, lp, desk):
    b = build(*context(sp, cp, lp))
    write_dir(desk, desk_files(b))
    print(b["cmp"], end="")
    print("wrote %s (run_id %s)" % (desk, b["run"]["run_id"]))
    return 0


def cmd_verify(sp, cp, lp, desk):
    b = build(*context(sp, cp, lp))
    check_desk(desk, desk_files(b))
    print("OK: lock and desk match byte-exact recomputation (run_id %s)" % b["run"]["run_id"])
    return 0


def cmd_replay(sp, cp, lp, desk, dp, out):
    b = build(*context(sp, cp, lp))
    check_desk(desk, desk_files(b))
    obj, raw = load_json(dp)
    decs = load_decisions(obj, b["run"], {e["id"] for e in b["events"]})
    dsha = sha(raw)
    canon_dec = dict(obj, decisions=[dict(id=i, **decs[i]) for i in sorted(decs)])
    cnt = {s: 0 for s in STATUSES}
    for e in b["events"]:
        cnt[decs.get(e["id"], {"status": "pending"})["status"]] += 1
    summ = ["Replay of reviewer decisions", "run_id: %s" % b["run"]["run_id"],
            "decisions file sha256: %s (checksum does not authenticate the reviewer)" % dsha,
            "events: %d; decisions restored: %d; notes: %d" % (len(b["events"]), len(decs), sum(1 for d in decs.values() if d["note"])),
            "status counts: " + " ".join("%s=%d" % (s, cnt[s]) for s in STATUSES), ""]
    write_dir(out, {"index.html": render_html(b, decs, dsha).encode(), "decisions.json": dumps(canon_dec).encode(),
                    "summary.txt": "\n".join(summ).encode()})
    print("\n".join(summ) + "wrote " + out)
    return 0


USAGE = ("usage: sensor.py freeze SCHEMA CSV LOCK | run SCHEMA CSV LOCK DESK | verify SCHEMA CSV LOCK DESK | "
         "replay SCHEMA CSV LOCK DESK DECISIONS OUT")


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    cmds = {"freeze": (3, cmd_freeze), "run": (4, cmd_run), "verify": (4, cmd_verify), "replay": (6, cmd_replay)}
    if not a or a[0] not in cmds or len(a) != cmds[a[0]][0] + 1:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        return cmds[a[0]][1](*a[1:])
    except (SensorError, OSError) as e:
        print("error: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
