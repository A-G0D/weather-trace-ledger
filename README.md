# Trace Ledger

Standalone, offline historical event/drift audit for numeric time series (Python 3.12 stdlib only, MIT).
Nothing here was executed by its author; no test results are claimed. Run the commands below yourself.

## Commands
    python3 -B traceledger.py preview plan.json
    python3 -B traceledger.py batch plan.json runs
    python3 -B traceledger.py verify plan.json runs
    python3 -B traceledger.py replay plan.json runs notes.json restored
    python3 -B traceledger.py bridge bridge-out        # optional, see below
    python3 -B -m unittest test_traceledger            # synthetic, temp folders only
    BROWSER_PATH=/path/to/chromium python3 -B browser.py   # needs Playwright (Python); builds its own temp data

`batch` writes `runs/index.html` (self-contained, offline, no network), `runs/audit.json`, `runs/jobs/<id>.json`, `runs/.traceledger.json`, and prints per-job counts for both methods plus caveats.

## Data (not bundled; place next to plan.json)
- `monitor.csv`: NOAA NCEI daily summaries, station USW00013743, 2018-2025, metric, columns STATION,DATE,PRCP,TMAX,TMIN (TMAX/TMIN used). Source: https://www.ncei.noaa.gov/access/services/data/v1?dataset=daily-summaries&stations=USW00013743&startDate=2018-01-01&endDate=2025-12-31&dataTypes=TMAX,TMIN,PRCP&units=metric&format=csv (US federal public domain).
- `day.csv`: UCI Bike Sharing, daily, dteday 2011-2012, `cnt` and `registered` (CC BY 4.0, Fanaee-T, DOI 10.24432/C5W894).
Both were studied before; no freshness claim.

## Plan (schema_version 1)
Global: `window` (3-365 steps), `quantile` (calibration exceedance target), `merge_gap` (steps), `seed`, `max_bytes`, `max_rows`, `injection {count, delta (baseline sd), repeats, length}`. Jobs (1-16): `id`, `path` (relative to plan.json, no `..`, no symlinks, regular files only), `timestamp` column, `time_format` (strptime or `epoch`), `interval_seconds` (any regular cadence), `features` (1-8 numeric columns), `baseline_end`, `calibration_end` (inclusive ISO instants; a bare date means 00:00:00), optional per-job `window`. Segments: baseline <= baseline_end < calibration <= calibration_end < holdout.

## Method
- Baseline: per-feature median and MAD scale from baseline rows only, frozen; all later data is transformed with it.
- Causal scores at step t compare the last W steps with the W steps before them (z units): (A) Wasserstein-1 distance between the two empirical distributions, (B) simple |median shift|. Only data <= t is used.
- Thresholds: nearest-rank `quantile` of each feature's scores on the calibration segment, per method. Score/threshold ratio is maxed over features; ratio > 1 is a raw alert. Both methods therefore share the same calibration exceedance target (matched burden); holdout counts are reported as observed.
- Incidents: alerts closer than `merge_gap` steps merge. Each has peak ratio, severity (low <1.5, medium <2.5, high), rank, top-5 time evidence. No cause labels are invented; status starts `unreviewed`.
- Injection: per repeat, one +delta-sd shift of `length` steps in disjoint holdout slots (2W untouched lead-in), applied to copies. Recall, delay, Wilson 95% limits, and "control" hits (same windows on unmodified real holdout) are reported.
- Diagnostics: duplicates (first kept), conflicting duplicates, gaps, missing/non-finite values, unsorted input. Unparseable timestamps and off-grid timestamps refuse the job.

## Baseline version and hashes
`baseline.id` changes iff baseline-segment grid values, start time, step, features, baseline_end or the transform spec change. Window, quantile, calibration_end, injection settings or holdout data do not change it. `contract_hash` covers the whole normalised plan plus algorithm tag; `run_id` adds source-file SHA-256s; job `key`/`content_hash` bind each job file. Trust boundary: these are unkeyed integrity checks. Someone who can edit outputs can recompute hashes, so `verify` recomputes everything from plan + sources + code and demands byte equality. Resume reuses a job file only if it is self-consistent and keyed to the current data; run `verify` afterwards.

## Safety and recovery
Output dirs must be absent, empty, or carry this run's marker. Existing differing files are never overwritten or deleted; interrupted runs leave only `*.tl-tmp` files that the next run replaces. Stale (different run id), partial (missing files) and tampered outputs are refused explicitly. Report text is rendered via `textContent`; embedded JSON escapes `<`, `>`, `&`.

## Review notes
In the report choose an incident, set status and note, press Export (downloads JSON bound to run id and contract hash, with a non-cryptographic corruption checksum). `replay` verifies the run, validates notes (binding, known incident keys, statuses, sizes, checksum) and writes a new `restored/index.html`. A restored folder is not overwritten with different notes; use a new folder.

## Bridge (optional, isolated)
`bridge` imports `sensor` (Weather Ledger) from this script's folder, with `schema.json` and `monitor.csv` there, and calls `sensor.main` with `freeze`, `run`, `verify` using `bridge-out/weather.lock` (absent) and `bridge-out/desk` (a new path we do not pre-create; assumption that sensor creates it). It requires zero returns. Weather Ledger alarms are a different method; they are never merged with or counted as Trace Ledger incidents.

## Limitations
Univariate-window shift detection only; no seasonality model, so seasonal data alerts heavily after short baselines. Alerts are not labelled events. Max-over-features and overlapping windows inflate/auto-correlate alerts. Injection recall depends on chosen delta/length; Wilson limits ignore dependence between repeats. Single-timezone naive timestamps (offsets converted to UTC). Hard caps: 16 jobs, 8 features, 200,000 grid steps, 20 MB per source. Not self-reviewed by execution: expect to fix small bugs on first run.

The output directory must not already exist (not even as an empty directory), because the bridge creates it fresh and refuses to reuse or delete anything.
