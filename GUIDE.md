# Seasonal-alarm suite guide

Adds a frozen, auditable comparison on top of the existing local audit. The legacy audit (`traceledger.py`, `plan.json`, `runs/index.html`, `runs/audit.json`, `README.md`) is not modified; its versioned baselines and review traces stay available and are linked from the dashboard. This guide makes no claims about results. Run the commands yourself and read the output.

## What it does
- Raw baseline: reconstructed 14-day rolling empirical Wasserstein-1 (W1) of TMAX and TMIN against the training distribution, divided by training std, max across features. It is not necessarily identical to the legacy method.
- Candidate: the same W1 statistic on residuals from a training-only circular daily climatology (±15 days).
- Data roles: 2018-2020 train, 2021-2022 development, 2023-2025 never parsed or used, 2026 `fresh.csv` read only by `evaluate`.
- Freeze: thresholds (raw: 95% quantile of clean development scores; candidate: highest quantile in a fixed grid that keeps seeded synthetic-shift sensitivity within 0.02 of raw), the selection rule and the gate are written to `lock.json` with SHA-256 of inputs, config, and `suite.py`.
- Evaluate: 35-day non-overlapping fresh blocks. Each has an unmodified control and a seeded injected copy (10-day sustained shift, same injection scored by both methods). Reported: background alert days and incidents (alerts merged at gaps of 7 days or less), incremental detection, delay, and seeded paired bootstrap CIs over blocks.
- Gate (frozen): promote the candidate only if development made it eligible, at least 8 blocks exist, the background-alert reduction CI lower bound is above 0, detection loss is no worse than -0.05 (CI lower bound at least -0.2), and the mean delay increase is at most 1 day. Otherwise the raw baseline is retained and the downside is reported.

## Commands (repo root, Python 3.9+, stdlib only)
```
python3 -B suite.py freeze      # reads monitor.csv only; writes lock.json; refuses to overwrite a different lock
python3 -B suite.py evaluate    # checks the freeze, reads fresh.csv; writes evidence.json and dashboard.html
python3 -B suite.py verify      # recomputes exact bytes, then runs: python3 -B traceledger.py verify plan.json runs
python3 -B -m unittest test_suite
BROWSER_PATH=/path/to/chromium python3 -B check_ui.py   # optional, needs preinstalled Playwright
```
Stale or tampered state (changed `monitor.csv`, `suite.py`, `lock.json`, or outputs) is refused. Writes are atomic (temp file then rename). Outputs are deterministic and contain only relative paths.

## Release steps
1. Put `monitor.csv` (STATION,DATE,PRCP,TMAX,TMIN, station USW00013743) in the repo root. Run `freeze` and keep `lock.json` unchanged. Changing `suite.py` or the inputs invalidates the lock, so start a new release directory for a new method.
2. Only after the freeze, add `fresh.csv` (2026 only; any other year is refused). Run `evaluate` once. Do not re-tune.
3. Run `verify`, the unit tests, and optionally `check_ui.py`. Record what you observed.
4. Bundle: `suite.py`, `test_suite.py`, `check_ui.py`, `GUIDE.md`, `lock.json`, `evidence.json`, `dashboard.html`, the inherited files (`README.md`, `LICENSE`, `traceledger.py`, `plan.json`, `schema.json`, `runs/`), and the input CSVs if you may redistribute them. Open `dashboard.html` from the bundle root so relative links work.

## Dashboard notes
Notes are held in memory per block and exported as JSON tied to the evidence id. Import refuses files for other evidence. All text is rendered with `textContent`; no network requests.

## Limitations
- Injected shifts are synthetic; there are no real incident labels.
- Unmodified controls are real weather, so a control alert is not necessarily a false positive.
- The fresh blocks come from one station and one year. They are not independent repeats, n is small, and intervals are wide. The gate is conservative and may keep the raw baseline.
- Blocks with too many missing values are excluded and counted in `blocks_total` vs `blocks_used`.

## Credit and license
Data: NOAA NCEI daily summaries (U.S. public domain), station USW00013743. Not endorsed by NOAA. Code under the MIT license (see `LICENSE`).
