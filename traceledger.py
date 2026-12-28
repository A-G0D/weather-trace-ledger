#!/usr/bin/env python3
"""Trace Ledger: offline historical event/drift audit for numeric time series. MIT, Python 3.12 stdlib."""
import bisect, csv, datetime as dt, hashlib, importlib, io, json, math, os, random, re, stat, sys

sys.dont_write_bytecode = True
ALGO = "traceledger-1"
HERE = os.path.dirname(os.path.abspath(__file__))
MARK = ".traceledger.json"
METHODS = ("wasserstein", "median_shift")
STATUSES = ("unreviewed", "confirmed", "dismissed", "follow-up")
ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_GRID = 200_000
USAGE = ("usage: traceledger.py preview PLAN | batch PLAN OUT | verify PLAN OUT | "
         "replay PLAN OUT NOTES DEST | bridge OUT")
CAVEATS = [
    "Scores use only past data (causal); incidents are statistical shifts versus a frozen baseline, not confirmed real-world events.",
    "No ground-truth labels exist for the holdouts; raw alert counts and incident counts are burden measures, not accuracy.",
    "Thresholds match both methods on calibration exceedance rate; the max over features and autocorrelated windows make holdout burden differ.",
    "Seasonality, trends and regime changes after the baseline raise alerts in both methods (weather and bike-share data are strongly seasonal).",
    "Injected episodes are synthetic mean shifts in baseline-sd units; recall and delay depend on that choice, and repeats share one holdout.",
    "Wilson intervals assume independent episodes; they understate uncertainty. Real controls show how often a window alerts without injection.",
    "These public fixtures were studied before; no freshness or generalisation claim is made.",
]
HASH_TRUST = ("SHA-256 hashes are unkeyed integrity checks, not authentication. Anyone who can rewrite outputs can rewrite hashes; "
              "verify therefore recomputes everything from plan, sources and code. Trust roots are those three, not the output folder.")


class TLError(Exception):
    pass


def canon(o):
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def pretty(o):
    return json.dumps(o, sort_keys=True, indent=1, ensure_ascii=True, allow_nan=False) + "\n"


def sha(b):
    return hashlib.sha256(b if isinstance(b, bytes) else b.encode()).hexdigest()


def safe(s, n=120):
    return "".join(c if c.isprintable() else "?" for c in str(s))[:n]


def r6(x):
    return None if x is None else round(x, 6)


def jbytes(o):
    return (canon(o) + "\n").encode()


def read_regular(base, rel, limit):
    if (not isinstance(rel, str) or not rel or os.path.isabs(rel) or "\\" in rel or "\x00" in rel
            or ".." in rel.split("/")):
        raise TLError(f"unsafe path {safe(rel)}")
    full = os.path.join(base, *rel.split("/"))
    rb = os.path.realpath(base)
    if os.path.commonpath([os.path.realpath(os.path.dirname(full)), rb]) != rb:
        raise TLError(f"path escapes base: {safe(rel)}")
    try:
        fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError as e:
        raise TLError(f"cannot open {safe(rel)}: {e.strerror}")
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise TLError(f"not a regular file: {safe(rel)}")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise TLError(f"{safe(rel)} exceeds {limit} bytes")
    return data


def _n(d, k, dflt, lo, hi, typ=int):
    v = d.get(k, dflt)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not (lo <= v <= hi) or (typ is int and v != int(v)):
        raise TLError(f"{k} must be {typ.__name__} in [{lo},{hi}]")
    return typ(v)


def norm_plan(p):
    if not isinstance(p, dict) or p.get("schema_version") != 1:
        raise TLError("plan schema_version must be 1")
    g = {"schema_version": 1, "max_bytes": _n(p, "max_bytes", 5_000_000, 1000, 20_000_000),
         "max_rows": _n(p, "max_rows", 50_000, 10, MAX_GRID), "window": _n(p, "window", 14, 3, 365),
         "quantile": _n(p, "quantile", 0.95, 0.5, 0.999, float), "merge_gap": _n(p, "merge_gap", 7, 0, 1000),
         "seed": _n(p, "seed", 1, 0, 10**6)}
    inj = p.get("injection", {})
    if not isinstance(inj, dict):
        raise TLError("injection must be an object")
    g["injection"] = {"count": _n(inj, "count", 5, 1, 20), "delta": _n(inj, "delta", 2.0, 0.1, 20, float),
                      "repeats": _n(inj, "repeats", 3, 1, 10)}
    if "length" in inj:
        g["injection"]["length"] = _n(inj, "length", 14, 1, 365)
    js = p.get("jobs")
    if not isinstance(js, list) or not 1 <= len(js) <= 16:
        raise TLError("jobs must list 1-16 jobs")
    g["jobs"], seen = [], set()
    for j in js:
        jid = j.get("id") if isinstance(j, dict) else None
        if not (isinstance(jid, str) and ID_RE.match(jid)) or jid in seen:
            raise TLError("job id missing, invalid or duplicate")
        seen.add(jid)
        ft = j.get("features")
        if (not isinstance(ft, list) or not 1 <= len(ft) <= 8 or not all(isinstance(f, str) and f for f in ft)
                or len(set(ft)) != len(ft)):
            raise TLError(f"job {jid}: features must be 1-8 distinct names")
        for k in ("path", "timestamp", "time_format"):
            if not isinstance(j.get(k), str) or not j[k] or len(j[k]) > 256:
                raise TLError(f"job {jid}: {k} required")
        if j["timestamp"] in ft:
            raise TLError(f"job {jid}: timestamp column cannot be a feature")
        ends = []
        for k in ("baseline_end", "calibration_end"):
            try:
                e = dt.datetime.fromisoformat(j[k])
            except (KeyError, TypeError, ValueError):
                raise TLError(f"job {jid}: {k} must be an ISO date/time")
            if e.tzinfo:
                raise TLError(f"job {jid}: {k} must be timezone-naive")
            ends.append(e.isoformat())
        g["jobs"].append({"id": jid, "path": j["path"], "timestamp": j["timestamp"], "time_format": j["time_format"],
                          "interval_seconds": _n(j, "interval_seconds", 86400, 1, 31_622_400), "features": ft,
                          "baseline_end": ends[0], "calibration_end": ends[1],
                          "window": _n(j, "window", g["window"], 3, 365)})
    return g


def load_plan(path):
    base = os.path.dirname(os.path.abspath(path))
    raw = read_regular(base, os.path.basename(path), 1_000_000)
    try:
        return base, norm_plan(json.loads(raw.decode("utf-8")))
    except ValueError as e:
        raise TLError(f"plan is not valid JSON: {safe(e)}")


def contract_hash(g):
    return sha(canon({"algo": ALGO, "plan": g}))


def parse_ts(s, fmt):
    s = s.strip()
    if fmt == "epoch":
        return dt.datetime(1970, 1, 1) + dt.timedelta(seconds=float(s))
    t = dt.datetime.strptime(s, fmt)
    return t.astimezone(dt.timezone.utc).replace(tzinfo=None) if t.tzinfo else t


def build_series(base, job, g):
    jid, feats = job["id"], job["features"]
    data = read_regular(base, job["path"], g["max_bytes"])
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise TLError(f"{jid}: source is not UTF-8")
    d = dict(rows=0, bad_time=0, duplicates=0, conflicting_duplicates=0, unsorted=False, unparseable=0, nonfinite=0)
    rows, last = {}, None
    try:
        rd = csv.DictReader(io.StringIO(text, newline=""))
        miss = [c for c in [job["timestamp"]] + feats if c not in (rd.fieldnames or [])]
        if miss:
            raise TLError(f"{jid}: missing columns {safe(miss)}")
        for row in rd:
            d["rows"] += 1
            if d["rows"] > g["max_rows"]:
                raise TLError(f"{jid}: more than max_rows={g['max_rows']} rows")
            try:
                t = parse_ts(row.get(job["timestamp"]) or "", job["time_format"])
            except (ValueError, OverflowError, TypeError):
                d["bad_time"] += 1
                continue
            vals = []
            for f in feats:
                s = (row.get(f) or "").strip()
                v = None
                if s:
                    try:
                        v = float(s)
                    except ValueError:
                        d["unparseable"] += 1
                    else:
                        if not math.isfinite(v):
                            v = None
                            d["nonfinite"] += 1
                vals.append(v)
            d["unsorted"] = d["unsorted"] or (last is not None and t < last)
            last = t
            if t in rows:
                d["duplicates"] += 1
                d["conflicting_duplicates"] += rows[t] != vals
            else:
                rows[t] = vals
    except csv.Error as e:
        raise TLError(f"{jid}: malformed CSV: {safe(e)}")
    if d["bad_time"]:
        raise TLError(f"{jid}: {d['bad_time']} rows have unparseable timestamps")
    if not rows:
        raise TLError(f"{jid}: no usable rows")
    ts = sorted(rows)
    t0, us, one = ts[0], job["interval_seconds"] * 1_000_000, dt.timedelta(microseconds=1)
    idxs = []
    for t in ts:
        q, r = divmod((t - t0) // one, us)
        if r:
            raise TLError(f"{jid}: timestamp {t.isoformat()} is off the regular grid")
        idxs.append(q)
    n = idxs[-1] + 1
    if n > MAX_GRID:
        raise TLError(f"{jid}: grid of {n} steps exceeds {MAX_GRID}")
    vals = [[None] * n for _ in feats]
    for t, i in zip(ts, idxs):
        for k, v in enumerate(rows[t]):
            vals[k][i] = v
    gaps = [b - a - 1 for a, b in zip(idxs, idxs[1:]) if b - a > 1]
    d.update(unique=len(ts), missing_steps=n - len(ts), gap_runs=len(gaps), longest_gap=max(gaps, default=0),
             missing_values=[sum(x is None for x in v) - (n - len(ts)) for v in vals])
    return {"t0": t0, "step": job["interval_seconds"], "n": n, "vals": vals, "diag": d, "sha": sha(data)}


def bounds(S, job):
    step, n = dt.timedelta(seconds=S["step"]), S["n"]
    f = lambda k: max(-1, min((dt.datetime.fromisoformat(job[k]) - S["t0"]) // step, n - 1))
    bi, ci = f("baseline_end"), f("calibration_end")
    try:
        be = dt.datetime.fromisoformat(job['baseline_end'])
        ce = dt.datetime.fromisoformat(job['calibration_end'])
        ordered = be < ce
    except (KeyError, TypeError, ValueError) as e:
        raise TLError(f'invalid baseline_end/calibration_end: {e}') from e
    if not ordered:
        raise TLError('baseline_end must be strictly before calibration_end')
    if not (0 <= bi < ci):
        raise TLError(f'invalid chronological indices: baseline index {bi}, calibration index {ci}')
    if n - (ci + 1) < 4 * job['window']:
        raise TLError('insufficient post-calibration data: need at least 4 * window points')
    return bi, ci, ci + 1


def med(xs):
    s = sorted(xs)
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def w1(a, b):
    """1-D Wasserstein-1 distance between two empirical samples (integral of |F-G|)."""
    sa, sb = sorted(a), sorted(b)
    xs = sorted(sa + sb)
    return sum(abs(bisect.bisect_right(sa, x0) / len(sa) - bisect.bisect_right(sb, x0) / len(sb)) * (x1 - x0)
               for x0, x1 in zip(xs, xs[1:]))


def scores(z, W, method):
    out, need = [None] * len(z), (W + 1) // 2
    for i in range(2 * W - 1, len(z)):
        ref = [x for x in z[i - 2 * W + 1:i - W + 1] if x is not None]
        cur = [x for x in z[i - W + 1:i + 1] if x is not None]
        if len(ref) >= need and len(cur) >= need:
            out[i] = w1(ref, cur) if method == "wasserstein" else abs(med(cur) - med(ref))
    return out


def all_scores(zs, W):
    return {m: [scores(z, W, m) for z in zs] for m in METHODS}


def combine(sc, thr):
    n = len(sc[0])
    rat, arg = [None] * n, [0] * n
    for i in range(n):
        for k, s in enumerate(sc):
            if s[i] is not None:
                q = s[i] / thr[k]
                if rat[i] is None or q > rat[i]:
                    rat[i], arg[i] = q, k
    return rat, arg


def nr_quantile(xs, q):
    s = sorted(xs)
    return s[max(0, math.ceil(q * len(s)) - 1)]


def consolidate(idx, gap):
    eps = []
    for i in idx:
        if eps and i - eps[-1][1] <= gap:
            eps[-1][1] = i
            eps[-1][2].append(i)
        else:
            eps.append([i, i, [i]])
    return eps


def sev(r):
    return "low" if r < 1.5 else "medium" if r < 2.5 else "high"


def incidents(al, rat, arg, feats, gap):
    inc = []
    for k, (s, e, a) in enumerate(consolidate(al, gap), 1):
        pts = sorted(a, key=lambda i: (-rat[i], i))
        inc.append({"id": "I%03d" % k, "start": s, "end": e, "alerts": len(a), "peak": pts[0],
                    "peak_ratio": r6(rat[pts[0]]), "severity": sev(rat[pts[0]]), "feature": feats[arg[pts[0]]],
                    "evidence": [[i, r6(rat[i]), feats[arg[i]]] for i in pts[:5]]})
    for rank, j in enumerate(sorted(range(len(inc)), key=lambda j: (-inc[j]["peak_ratio"], inc[j]["start"])), 1):
        inc[j]["rank"] = rank
    return inc


def wilson(k, n):
    if not n:
        return [None, None]
    z, p = 1.96, k / n
    d, c = 1 + z * z / n, p + z * z / (2 * n)
    a = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return [r6(max(0.0, (c - a) / d)), r6(min(1.0, (c + a) / d))]


def first_alert(rat, a, b):
    for i in range(a, min(b, len(rat) - 1) + 1):
        if rat[i] is not None and rat[i] > 1:
            return i
    return None


def inject_eval(zs, W, thr, h0, n, g, ji, real, feats, L):
    cfg, H = g["injection"], n - h0
    ns = min(cfg["count"], H // (L + 3 * W))
    if ns < 1:
        return None
    sl, eps = H // ns, []
    for r in range(cfg["repeats"]):
        rng = random.Random(g["seed"] * 100003 + ji * 101 + r)
        zz, cur = [list(z) for z in zs], []
        for k in range(ns):  # one episode per disjoint slot: nonoverlapping, 2W of untouched lead-in
            s = rng.randint(h0 + k * sl + 2 * W, h0 + (k + 1) * sl - (L + W))
            f = (k + r) % len(zs)
            for j in range(s, s + L):
                if zz[f][j] is not None:
                    zz[f][j] += cfg["delta"]
            cur.append({"rep": r, "start": s, "end": s + L - 1, "feature": feats[f], "hit": {}, "control": {}})
        sc = all_scores(zz, W)
        for m in METHODS:
            rat, _ = combine(sc[m], thr[m])
            for e in cur:
                e["hit"][m] = first_alert(rat, e["start"], e["end"] + W)
                e["control"][m] = first_alert(real[m], e["start"], e["end"] + W) is not None
        eps += cur
    summ = {}
    for m in METHODS:
        d = [e["hit"][m] - e["start"] for e in eps if e["hit"][m] is not None]
        kc = sum(e["control"][m] for e in eps)
        summ[m] = {"episodes": len(eps), "detected": len(d), "recall": r6(len(d) / len(eps)),
                   "recall_ci95": wilson(len(d), len(eps)), "median_delay": med(d) if d else None,
                   "control_hits": kc, "control_rate": r6(kc / len(eps)), "control_ci95": wilson(kc, len(eps))}
    return {"delta_sd": cfg["delta"], "length": L, "slots": ns, "episodes": eps, "summary": summ}


def analyze(S, job, g, key, ji):
    jid, W, n, feats = job["id"], job["window"], S["n"], job["features"]
    be, ce = dt.datetime.fromisoformat(job["baseline_end"]), dt.datetime.fromisoformat(job["calibration_end"])
    if not be < ce:
        raise TLError(f"{jid}: baseline_end must precede calibration_end")
    bi, ci, h0 = bounds(S, job)
    if n - h0 < 4 * W:
        raise TLError(f"{jid}: holdout has {max(0, n - h0)} steps; need >= {4 * W}")
    stats, zs = [], []
    for f, v in zip(feats, S["vals"]):
        xs = [x for x in v[:bi + 1] if x is not None]
        if len(xs) < max(20, 2 * W):
            raise TLError(f"{jid}: baseline for {safe(f)} has only {len(xs)} valid points")
        m = med(xs)
        sc, dg = 1.4826 * med([abs(x - m) for x in xs]), False
        if sc <= 0:
            mu = math.fsum(xs) / len(xs)
            sc = math.sqrt(math.fsum((x - mu) ** 2 for x in xs) / len(xs))
        if sc <= 0:
            sc, dg = 1.0, True
        stats.append({"feature": f, "median": r6(m), "scale": r6(sc), "n": len(xs), "degenerate": dg})
        zs.append([None if x is None else (x - m) / sc for x in v])  # frozen transform: baseline rows only
    bid = sha(canon({"v": "tl-baseline-1", "t0": S["t0"].isoformat(), "step": S["step"], "end": job["baseline_end"],
                     "features": feats, "stats": stats, "values": [v[:bi + 1] for v in S["vals"]]}))[:12]
    sc = all_scores(zs, W)
    thr = {}
    for m in METHODS:
        thr[m] = []
        for k in range(len(zs)):
            cal = [x for x in sc[m][k][bi + 1:ci + 1] if x is not None]
            if len(cal) < 20:
                raise TLError(f"{jid}: calibration has {len(cal)} scores for {safe(feats[k])}; need >= 20")
            thr[m].append(max(1e-9, nr_quantile(cal, g["quantile"])))
    rat, inc, hold, calib = {}, {}, {}, {}
    for m in METHODS:
        rat[m], arg = combine(sc[m], thr[m])
        r = rat[m]
        cal = [x for x in r[bi + 1:ci + 1] if x is not None]
        hv = [i for i in range(h0, n) if r[i] is not None]
        al = [i for i in hv if r[i] > 1]
        inc[m] = incidents(al, r, arg, feats, g["merge_gap"])
        calib[m] = {"points": len(cal), "alerts": sum(x > 1 for x in cal)}
        hold[m] = {"points": len(hv), "alerts": len(al), "incidents": len(inc[m]),
                   "alerts_by_feature": [sum(1 for i in range(h0, n) if sc[m][k][i] is not None
                                             and sc[m][k][i] / thr[m][k] > 1) for k in range(len(zs))]}
    ov = lambda a, b: sum(any(x["start"] <= y["end"] and y["start"] <= x["end"] for y in b) for x in a)
    agr = {"wasserstein_overlapping_median_shift": ov(inc[METHODS[0]], inc[METHODS[1]]),
           "median_shift_overlapping_wasserstein": ov(inc[METHODS[1]], inc[METHODS[0]])}
    injn = inject_eval(zs, W, thr, h0, n, g, ji, rat, feats, g["injection"].get("length", W))
    body = {"id": jid, "key": key, "source_sha256": S["sha"], "features": feats, "t0": S["t0"].isoformat(),
            "step": S["step"], "n": n, "window": W, "merge_gap": g["merge_gap"], "quantile": g["quantile"],
            "segments": {"baseline_end_index": bi, "calibration_end_index": ci, "holdout_start": h0},
            "diagnostics": S["diag"], "baseline": {"id": bid, "stats": stats},
            "thresholds": {m: [r6(x) for x in thr[m]] for m in METHODS}, "calibration": calib, "holdout": hold,
            "incidents": inc, "agreement": agr, "injection": injn,
            "series": {"values": [[r6(x) for x in v] for v in S["vals"]],
                       "ratio": {m: [None if x is None else round(x, 4) for x in rat[m]] for m in METHODS}}}
    body["content_hash"] = sha(canon(body))
    return body


class Sink:
    def __init__(s, out):
        s.out = out

    def claim(s, run_id, marker):
        o = s.out
        if os.path.islink(o):
            raise TLError("output path is a symlink")
        if os.path.isdir(o):
            names = os.listdir(o)
            if names:
                if MARK not in names:
                    raise TLError("refusing: directory is not empty and not a Trace Ledger output")
                try:
                    rid = json.loads(read_regular(o, MARK, 10_000))["run_id"]
                except (TLError, ValueError, KeyError, TypeError):
                    raise TLError("refusing: unreadable output marker")
                if rid != run_id:
                    raise TLError(f"stale output: directory holds run {safe(rid)}, current run is {run_id}; use a new directory")
        elif os.path.lexists(o):
            raise TLError("output path exists and is not a directory")
        else:
            os.makedirs(o)
        s.save(MARK, marker)

    def load_job(s, jid, key):
        rel = "jobs/" + jid + ".json"
        if not os.path.lexists(os.path.join(s.out, "jobs", jid + ".json")):
            return None
        try:
            body = json.loads(read_regular(s.out, rel, 100_000_000))
            h = body.pop("content_hash")
        except (TLError, ValueError, KeyError, AttributeError):
            raise TLError(f"partial or corrupt {rel}; refusing to reuse (use a new directory)")
        if h != sha(canon(body)) or body.get("key") != key:
            raise TLError(f"corrupt or stale {rel}; refusing to reuse (use a new directory)")
        body["content_hash"] = h
        return body

    def save(s, rel, data):
        p = os.path.join(s.out, *rel.split("/"))
        if os.path.lexists(p):
            if os.path.islink(p) or not os.path.isfile(p):
                raise TLError(f"refusing: {rel} exists and is not a regular file")
            with open(p, "rb") as f:
                if f.read() != data:
                    raise TLError(f"refusing to overwrite differing existing file {rel}")
            return
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tl-tmp"
        if os.path.islink(tmp):
            raise TLError("refusing: temp path is a symlink")
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)


def run(plan_path, sink=None):
    base, g = load_plan(plan_path)
    C = contract_hash(g)
    prep = [(ji, j, build_series(base, j, g)) for ji, j in enumerate(g["jobs"])]
    run_id = sha(canon({"c": C, "d": [[j["id"], S["sha"]] for _, j, S in prep]}))[:16]
    marker = (canon({"tool": "traceledger", "run_id": run_id, "contract_hash": C}) + "\n").encode()
    files = {MARK: marker}
    if sink:
        sink.claim(run_id, marker)
    bodies = []
    for ji, job, S in prep:
        key = sha(canon({"c": C, "job": job["id"], "d": S["sha"]}))
        body = sink.load_job(job["id"], key) if sink else None
        if body is None:
            body = analyze(S, job, g, key, ji)
            if sink:
                sink.save("jobs/" + job["id"] + ".json", jbytes(body))
        files["jobs/" + job["id"] + ".json"] = jbytes(body)
        bodies.append(body)
    audit = {"tool": "traceledger", "algorithm": ALGO, "schema_version": 1, "run_id": run_id, "contract_hash": C,
             "plan": g, "caveats": CAVEATS, "hash_trust": HASH_TRUST,
             "jobs": [{"id": b["id"], "key": b["key"], "source_sha256": b["source_sha256"], "baseline_id": b["baseline"]["id"],
                       "content_hash": b["content_hash"], "holdout": b["holdout"],
                       "injection_summary": b["injection"] and b["injection"]["summary"]} for b in bodies]}
    files["audit.json"] = pretty(audit).encode()
    files["index.html"] = render(run_id, C, bodies, {}).encode()
    if sink:
        sink.save("audit.json", files["audit.json"])
        sink.save("index.html", files["index.html"])
    return run_id, C, bodies, audit, files


def verify(plan_path, out):
    res = run(plan_path)
    run_id, C, files = res[0], res[1], res[4]
    if os.path.islink(out) or not os.path.isdir(out):
        raise TLError("output directory missing")
    try:
        cur = json.loads(read_regular(out, MARK, 10_000))
        rid, ch = cur["run_id"], cur["contract_hash"]
    except (TLError, ValueError, KeyError, TypeError):
        raise TLError("not a Trace Ledger output (marker missing or unreadable)")
    if rid != run_id or ch != C:
        raise TLError(f"stale: output is run {safe(rid)} but current plan/data/code give run {run_id}")
    for rel, data in files.items():
        try:
            disk = read_regular(out, rel, 200_000_000)
        except TLError:
            raise TLError(f"partial: {rel} is missing or unreadable")
        if disk != data:
            raise TLError(f"tampered or corrupt: {rel} differs from deterministic recomputation")
    return res


def notes_sum(run_id, notes):
    """FNV-1a over UTF-16 units: a corruption check shared with the page JS, NOT a security hash."""
    s = run_id + "".join("\n" + k + "\x01" + v["status"] + "\x01" + v["note"] for k, v in sorted(notes.items()))
    b, h = s.encode("utf-16-le", "surrogatepass"), 2166136261
    for i in range(0, len(b), 2):
        h = ((h ^ (b[i] | b[i + 1] << 8)) * 16777619) & 0xFFFFFFFF
    return "%08x" % h


def check_notes(raw, run_id, C, bodies):
    try:
        o = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise TLError("notes: not valid JSON")
    if (not isinstance(o, dict) or set(o) != {"kind", "version", "run_id", "contract_hash", "notes", "checksum"}
            or o["kind"] != "traceledger-notes" or o["version"] != 1):
        raise TLError("notes: wrong format")
    if o["run_id"] != run_id or o["contract_hash"] != C:
        raise TLError("notes: stale, bound to a different run id or contract")
    ns = o["notes"]
    if not isinstance(ns, dict) or len(ns) > 5000:
        raise TLError("notes: invalid notes object")
    known = {f"{b['id']}|{m}|{i['id']}" for b in bodies for m in METHODS for i in b["incidents"][m]}
    for k, v in ns.items():
        if (k not in known or not isinstance(v, dict) or set(v) != {"status", "note"} or v["status"] not in STATUSES
                or not isinstance(v["note"], str) or len(v["note"]) > 2000):
            raise TLError(f"notes: invalid entry {safe(k)}")
    if o["checksum"] != notes_sum(run_id, ns):
        raise TLError("notes: checksum mismatch (tampered or corrupt)")
    return ns


def replay(plan, out, notes_path, dest):
    run_id, C, bodies, _, _ = verify(plan, out)
    raw = read_regular(os.path.dirname(os.path.abspath(notes_path)), os.path.basename(notes_path), 2_000_000)
    notes = check_notes(raw, run_id, C, bodies)
    marker = (canon({"tool": "traceledger", "kind": "restored", "run_id": run_id, "contract_hash": C}) + "\n").encode()
    s = Sink(dest)
    s.claim(run_id, marker)
    s.save("index.html", render(run_id, C, bodies, notes).encode())
    print(f"replay ok: verified run {run_id}; restored {len(notes)} notes into {safe(dest)}/index.html")


def summary(run_id, C, bodies):
    print(f"Trace Ledger run {run_id} contract {C[:16]} algorithm {ALGO}")
    for b in bodies:
        print(f"job {safe(b['id'])}: {b['n']} grid steps, baseline {b['baseline']['id']}, "
              f"holdout {b['n'] - b['segments']['holdout_start']} steps")
        for m in METHODS:
            h, ij = b["holdout"][m], b["injection"]
            line = f"  {m:13s} raw alerts {h['alerts']}/{h['points']} incidents {h['incidents']}"
            if ij:
                s = ij["summary"][m]
                line += (f" | injected recall {s['detected']}/{s['episodes']} ci95 {s['recall_ci95']} "
                         f"median delay {s['median_delay']} | control hits {s['control_hits']}/{s['episodes']}")
            print(line)
    print("caveats:")
    for c in CAVEATS:
        print(" - " + c)


def preview(path):
    base, g = load_plan(path)
    print(f"plan ok, contract {contract_hash(g)}")
    bad = 0
    for job in g["jobs"]:
        try:
            S = build_series(base, job, g)
            bi, ci, h0 = bounds(S, job)
            d = S["diag"]
            print(f"job {safe(job['id'])}: {safe(job['path'])} rows {d['rows']} unique {d['unique']} grid {S['n']} "
                  f"from {S['t0'].isoformat()} step {S['step']}s")
            print("  diagnostics: " + ", ".join(f"{k}={v}" for k, v in d.items() if k not in ("rows", "unique")))
            print(f"  baseline steps {bi + 1}, calibration steps {ci - bi}, holdout steps {S['n'] - h0}, window {job['window']}")
        except TLError as e:
            bad += 1
            print(f"job {safe(job['id'])}: REFUSED {safe(e, 300)}")
    print("preview only; nothing written")
    if bad:
        raise TLError(f"{bad} job(s) refused")


def bridge(out):
    """Optional, isolated: drive the separate Weather Ledger sensor.py. Its alarms are never merged with Trace Ledger incidents."""
    for f in ("sensor.py", "schema.json", "monitor.csv"):
        if not os.path.isfile(os.path.join(HERE, f)):
            raise TLError(f"bridge unavailable: {f} not found next to traceledger.py")
    try:
        os.makedirs(out, exist_ok=False)
    except OSError as e:
        raise TLError(f'cannot create new output directory {out}: {e}') from e
    sys.path.insert(0, HERE)
    sensor = importlib.import_module("sensor")
    sch, mon = os.path.join(HERE, "schema.json"), os.path.join(HERE, "monitor.csv")
    lock, desk = os.path.join(out, "weather.lock"), os.path.join(out, "desk")
    for argv in (["freeze", sch, mon, lock], ["run", sch, mon, lock, desk], ["verify", sch, mon, lock, desk]):
        try:
            rc = sensor.main(list(argv))
        except SystemExit as e:
            rc = e.code
        if rc not in (0, None):
            raise TLError(f"sensor {argv[0]} returned {safe(rc)}")
    print("bridge ok: Weather Ledger freeze/run/verify returned 0. Its alarms are a separate method and are not "
          "merged with or counted as Trace Ledger incidents.")


def main(argv=None):
    a = sys.argv[1:] if argv is None else list(argv)
    cmd = a[0] if a else ""
    try:
        if cmd == "preview" and len(a) == 2:
            preview(a[1])
        elif cmd == "batch" and len(a) == 3:
            r = run(a[1], Sink(a[2]))
            summary(r[0], r[1], r[2])
            print(f"wrote {safe(a[2])}/index.html and audit.json")
        elif cmd == "verify" and len(a) == 3:
            r = verify(a[1], a[2])
            print(f"verify ok: run {r[0]} contract {r[1][:16]}; outputs byte-identical to recomputation")
            summary(r[0], r[1], r[2])
        elif cmd == "replay" and len(a) == 5:
            replay(*a[1:])
        elif cmd == "bridge" and len(a) == 2:
            bridge(a[1])
        else:
            print(USAGE, file=sys.stderr)
            return 2
    except (TLError, OSError) as e:
        print("error: " + safe(e, 400), file=sys.stderr)
        return 2
    return 0


def render(run_id, C, bodies, notes):
    data = {"run_id": run_id, "contract_hash": C, "algorithm": ALGO, "methods": list(METHODS),
            "statuses": list(STATUSES), "caveats": CAVEATS, "jobs": bodies, "notes": notes}
    p = canon(data).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return PAGE.replace("__DATA__", p)


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Trace Ledger report</title><style>
:root{--bg:#f4f6f8;--fg:#15202b;--card:#fff;--bd:#c5cdd5}*{box-sizing:border-box}
body{margin:0;font:16px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{padding:12px 16px;background:#102a43;color:#fff}h1{font-size:1.3rem;margin:0}header small{display:block;overflow-wrap:anywhere}
main{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.3fr);gap:12px;padding:12px;max-width:1200px;margin:auto}
section{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:12px;min-width:0}.full{grid-column:1/-1}
@media(max-width:700px){main{grid-template-columns:minmax(0,1fr)}.full{grid-column:auto}}
.wrap{overflow-x:auto}table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px;border-bottom:1px solid var(--bd);font-size:.9rem;overflow-wrap:anywhere}
caption{text-align:left;font-size:.85rem;padding-bottom:4px}.row{display:flex;flex-wrap:wrap;gap:10px}label{display:block;margin:6px 0}
button,select,input,textarea{font:inherit;min-height:44px;max-width:100%}textarea{width:100%}button{cursor:pointer;padding:0 12px}
:focus-visible{outline:3px solid #f5a623;outline-offset:2px}.skip{position:absolute;left:-999px}.skip:focus{left:8px;top:8px;background:#fff;padding:8px;z-index:9}
button[aria-pressed=true]{background:#dbe8ff;font-weight:700}svg{width:100%;height:auto;background:#fcfcfd;border:1px solid var(--bd)}
</style></head><body><a class="skip" href="#inc">Skip to incidents</a>
<header><h1>Trace Ledger</h1><small id="meta"></small></header><main>
<section aria-labelledby="hj"><h2 id="hj">Job</h2><div class="row"><label>Job <select id="job"></select></label><label>Method <select id="method"></select></label></div>
<div id="sum"></div><h3>Injection check</h3><div id="inj"></div><h3>Caveats</h3><ul id="cav"></ul></section>
<section id="inc" aria-labelledby="hi"><h2 id="hi">Incidents</h2><div class="row"><label>Severity <select id="fs"></select></label><label>Status <select id="ft"></select></label><label>Sort <select id="so"></select></label><label>Search <input id="q" type="search"></label></div>
<p id="cnt" role="status"></p><div class="wrap"><table><caption>Consolidated incidents: statistical shifts, not confirmed events</caption><thead><tr><th scope="col">Incident</th><th scope="col">Start</th><th scope="col">End</th><th scope="col">Severity</th><th scope="col">Peak ratio</th><th scope="col">Status</th></tr></thead><tbody id="tb"></tbody></table></div></section>
<section class="full" aria-labelledby="hd"><h2 id="hd">Evidence and review</h2><div id="det"></div>
<p><button id="export" type="button">Export notes JSON</button> <span id="live" role="status"></span></p><label>Exported JSON<textarea id="out" readonly rows="4"></textarea></label></section>
</main><script type="application/json" id="data">__DATA__</script><script>
"use strict";
const D=JSON.parse(document.getElementById("data").textContent),$=i=>document.getElementById(i);
const LB={wasserstein:"Wasserstein distance",median_shift:"Median shift baseline"};
const N={};for(const[k,v]of Object.entries(D.notes))N[k]={status:v.status,note:v.note};
const S={job:D.jobs[0].id,method:D.methods[0],sel:null,feat:0};
function el(t,p,...k){const e=document.createElement(t);for(const[a,v]of Object.entries(p||{}))a in e?e[a]=v:e.setAttribute(a,v);e.append(...k);return e}
function sv(t,p,...k){const e=document.createElementNS("http://www.w3.org/2000/svg",t);for(const[a,v]of Object.entries(p||{}))e.setAttribute(a,v);e.append(...k);return e}
const J=()=>D.jobs.find(j=>j.id===S.job),K=i=>S.job+"|"+S.method+"|"+i.id,ST=i=>(N[K(i)]||{}).status||"unreviewed";
const day=(j,i)=>new Date(Date.parse(j.t0+"Z")+i*j.step*1000).toISOString().slice(0,j.step%86400?19:10);
const pct=x=>(100*x).toFixed(1)+"%",f2=x=>x==null?"-":(+x).toFixed(2);
function table(h,rows){return el("div",{className:"wrap"},el("table",{},el("thead",{},el("tr",{},...h.map(x=>el("th",{scope:"col",textContent:x})))),el("tbody",{},...rows.map(r=>el("tr",{},...r.map(c=>el("td",{textContent:String(c)})))))))}
function fill(s,o){s.replaceChildren(...o.map(([v,t])=>el("option",{value:v,textContent:t})))}
$("meta").textContent="Run "+D.run_id+" | contract "+D.contract_hash.slice(0,16)+" | offline static report";
fill($("job"),D.jobs.map(j=>[j.id,j.id]));fill($("method"),D.methods.map(m=>[m,LB[m]]));
fill($("fs"),[["","all"],["low","low"],["medium","medium"],["high","high"]]);fill($("ft"),[["","all"],...D.statuses.map(s=>[s,s])]);
fill($("so"),[["rank","rank (peak ratio)"],["time","chronological"]]);
$("cav").replaceChildren(...D.caveats.map(c=>el("li",{textContent:c})));
$("job").onchange=()=>{S.job=$("job").value;S.sel=null;S.feat=0;all()};
$("method").onchange=()=>{S.method=$("method").value;S.sel=null;all()};
for(const i of["fs","ft","so"])$(i).onchange=renderList;$("q").oninput=renderList;$("export").onclick=exportNotes;
function all(){renderJob();renderList();renderDet()}
function renderJob(){const j=J(),d=j.diagnostics;
$("sum").replaceChildren(el("p",{textContent:j.n+" steps, "+day(j,0)+" to "+day(j,j.n-1)+" (step "+j.step+"s); window "+j.window+"; baseline version "+j.baseline.id+"; holdout from "+day(j,j.segments.holdout_start)+". Rows "+d.rows+", duplicates "+d.duplicates+", missing steps "+d.missing_steps+", non-numeric "+(d.unparseable+d.nonfinite)+"."}),
table(["Method","Holdout raw alerts","Alert rate","Incidents","Calibration alert rate"],D.methods.map(m=>{const h=j.holdout[m],c=j.calibration[m];return[LB[m],h.alerts+"/"+h.points,pct(h.alerts/Math.max(1,h.points)),h.incidents,pct(c.alerts/Math.max(1,c.points))]})));
const ij=j.injection;$("inj").replaceChildren(ij?table(["Method","Recall (95% CI)","Median delay","Control hits"],D.methods.map(m=>{const s=ij.summary[m];return[LB[m],s.detected+"/"+s.episodes+" ["+f2(s.recall_ci95[0])+", "+f2(s.recall_ci95[1])+"]",s.median_delay==null?"-":s.median_delay,s.control_hits+"/"+s.episodes]})):el("p",{textContent:"Holdout too short for injections."}))}
function renderList(){const j=J(),q=$("q").value.toLowerCase();
let L=j.incidents[S.method].filter(i=>(!$("fs").value||i.severity===$("fs").value)&&(!$("ft").value||ST(i)===$("ft").value)&&(!q||(i.id+" "+i.feature+" "+day(j,i.start)+" "+day(j,i.end)).toLowerCase().includes(q)));
if($("so").value==="rank")L=[...L].sort((a,b)=>a.rank-b.rank);
$("cnt").textContent=L.length+" of "+j.incidents[S.method].length+" incidents shown";
$("tb").replaceChildren(...L.map(i=>{const b=el("button",{type:"button",textContent:i.id+" (#"+i.rank+")"});b.setAttribute("aria-pressed",String(i.id===S.sel));
b.onclick=()=>{S.sel=i.id;renderList();renderDet();const p=document.querySelector("#tb button[aria-pressed=true]");p&&p.focus()};
return el("tr",{},el("td",{},b),...[day(j,i.start),day(j,i.end),i.severity,f2(i.peak_ratio),ST(i)].map(x=>el("td",{textContent:x})))}))}
function renderDet(){const j=J(),i=j.incidents[S.method].find(x=>x.id===S.sel),d=$("det");
if(!i){d.replaceChildren(el("p",{textContent:"Select an incident to inspect evidence, trend and review status."}));return}
const nt=N[K(i)]||{status:"unreviewed",note:""};
const fs=el("select",{id:"feat"});fill(fs,j.features.map((f,x)=>[x,f]));fs.value=S.feat;fs.onchange=()=>{S.feat=+fs.value;chart(j,i)};
const st=el("select",{id:"status"});fill(st,D.statuses.map(s=>[s,s]));st.value=nt.status;
const nb=el("textarea",{id:"note",rows:3,maxLength:2000,value:nt.note});
const put=()=>{N[K(i)]={status:st.value,note:nb.value}};st.onchange=()=>{put();renderList()};nb.oninput=put;
d.replaceChildren(el("h3",{textContent:i.id+": "+i.severity+" severity, rank "+i.rank+" ("+LB[S.method]+")"}),
el("p",{textContent:day(j,i.start)+" to "+day(j,i.end)+"; "+i.alerts+" alert steps; peak ratio "+f2(i.peak_ratio)+" on "+day(j,i.peak)+" ("+i.feature+"). Ratio 1 is the calibration threshold."}),
el("h4",{textContent:"Top time evidence (time, ratio, feature)"}),el("ol",{},...i.evidence.map(e=>el("li",{textContent:day(j,e[0])+" | "+f2(e[1])+" | "+e[2]}))),
el("label",{},"Chart feature ",fs),el("div",{id:"chart"}),el("label",{},"Status ",st),el("label",{},"Note ",nb));chart(j,i)}
function chart(j,i){const W=j.window,lo=Math.max(0,i.start-4*W),hi=Math.min(j.n-1,i.end+2*W),v=j.series.values[S.feat],r=j.series.ratio[S.method];
const x0=46,x1=632,x=k=>x0+(x1-x0)*(k-lo)/Math.max(1,hi-lo);
const rng=a=>{let m=1/0,M=-1/0;for(let k=lo;k<=hi;k++)if(a[k]!=null){m=Math.min(m,a[k]);M=Math.max(M,a[k])}return m>M?[0,1]:[m,M]};
const[a0,a1]=rng(v),b1=Math.max(1.2,rng(r)[1]);
const path=(a,y0,y1,m0,m1,c)=>{let d="",pen=0;for(let k=lo;k<=hi;k++){if(a[k]==null){pen=0;continue}d+=(pen?"L":"M")+x(k).toFixed(1)+" "+(y1-(y1-y0)*(a[k]-m0)/((m1-m0)||1)).toFixed(1);pen=1}return sv("path",{d,fill:"none",stroke:c,"stroke-width":"1.6"})};
const lab="Trend of "+j.features[S.feat]+" and "+LB[S.method]+" ratio around "+i.id+", "+day(j,lo)+" to "+day(j,hi);
const t=(X,Y,s)=>sv("text",{x:X,y:Y,"font-size":"11"},s);
$("chart").replaceChildren(sv("svg",{viewBox:"0 0 640 320",role:"img","aria-label":lab},sv("title",{},lab),
sv("rect",{x:x(i.start),y:8,width:Math.max(2,x(i.end)-x(i.start)),height:292,fill:"#f5a62344"}),
path(v,12,140,a0,a1,"#0b57d0"),path(r,180,300,0,b1,"#b3261e"),
sv("line",{x1:x0,x2:x1,y1:300-120/b1,y2:300-120/b1,stroke:"#555","stroke-dasharray":"4 3"}),
t(2,20,f2(a1)),t(2,140,f2(a0)),t(2,190,f2(b1)),t(2,300,"0"),t(2,300-120/b1-3,"1"),t(x0,316,day(j,lo)),t(x1-70,316,day(j,hi))))}
function sum(r,n){let s=r;for(const k of Object.keys(n).sort())s+="\n"+k+"\x01"+n[k].status+"\x01"+n[k].note;let h=2166136261;for(let i=0;i<s.length;i++){h^=s.charCodeAt(i);h=Math.imul(h,16777619)>>>0}return(h>>>0).toString(16).padStart(8,"0")}
function exportNotes(){const notes={};for(const k of Object.keys(N).sort()){const v=N[k];if(v.status!=="unreviewed"||v.note)notes[k]={status:v.status,note:v.note}}
const o={kind:"traceledger-notes",version:1,run_id:D.run_id,contract_hash:D.contract_hash,notes,checksum:sum(D.run_id,notes)},t=JSON.stringify(o,null,1);
$("out").value=t;const a=el("a",{href:URL.createObjectURL(new Blob([t],{type:"application/json"})),download:"traceledger-notes-"+D.run_id+".json"});
document.body.append(a);a.click();a.remove();$("live").textContent="Exported "+Object.keys(notes).length+" notes"}
all();
</script></body></html>
"""

if __name__ == "__main__":
    sys.exit(main())
