# Cityflo — Data Scientist take-home
## "Is route X running late right now, and by how much?"

A runnable, defensible slice that answers the lateness question from three mornings of
Mumbai GPS telemetry. The judgment — what to model, what to trust, what to cut — is
documented in [`MEMO.md`](MEMO.md).

## Contents

| file | purpose |
|---|---|
| `lateness.py` | the core slice: ingest → resolve pings → emit a lateness verdict |
| `findings.py` | reproduces every claim in `MEMO.md` from the CSVs |
| `backtest.py` | leakage-safe validation of the lateness method on the real bundle |
| `test_lateness.py` | focused behaviour tests (stale feed, monotonic progress, clock skew, verdicts) |
| `data/*.csv` | the provided bundle (pings, trips, routes, stops, bookings) |
| `README.md` | this file: how to run |
| `MEMO.md` | the write-up: verdict path, modeling, artifacts, real-time story |

## Requirements

- Python 3.10+
- `pandas`, `numpy`; `pytest` only if you run the test suite
  ```bash
  pip install pandas numpy pytest
  ```

## Run

```bash
python lateness.py --data . --route <ROUTE_ID> --as-of <TIMESTAMP_IST> [--threshold 5] [--freshness 3]
```

### Examples

```bash
# Route 9 at 07:10 on Mon 15 Jun 2026  -> on time
python lateness.py --data . --route 9  --as-of 2026-06-15T07:10:00+05:30

# Route 21 at 07:40 on Mon 15 Jun 2026 -> genuinely late (bus departs ~35 min late)
python lateness.py --data . --route 21 --as-of 2026-06-15T07:40:00+05:30

# Route 17 at 09:00 on Wed 17 Jun 2026 -> feed lost before dest -> withheld (no number)
python lateness.py --data . --route 17 --as-of 2026-06-17T09:00:00+05:30
```

### Verdicts

| verdict | meaning |
|---|---|
| `on_time` | |lateness| ≤ threshold (default 5 min) — includes a `lateness_min` figure |
| `late` | lateness > threshold — includes the minutes |
| `early` | lateness < -threshold |
| `arrived` | bus reached destination terminus (progress ≥ 0.95) — not "late" |
| `no_confidence_stale_feed` | newest ping is stale (> `--freshness` min) and the bus hasn't reached destination → the number is unknowable, so it is **withheld**, not guessed |
| `no_trip_scheduled` / `no_trip_started` / `no_pings` | no basis for a verdict |

## Definition of "late" (the call I made)

**Lateness = timetable-progress deviation.** Track how far along the route a bus actually
is, compare it to where the published timetable says it should be at that moment, and
report the gap in minutes:

```
T(f)        = scheduled_start + f * (scheduled_end - scheduled_start)   # when schedule
                                                                        # says the bus
                                                                        # should reach
                                                                        # progress f
lateness_min = as_of - T(f_actual)     # f_actual = monotonic along-route progress
```

Against the timetable, with progress measured along the ordered stop polyline. Riders are
told `promised_eta` per boarding stop, which is another defensible baseline; I chose the
timetable because it is a single per-route number ops can act on "right now," and it
degrades gracefully. See `MEMO.md` for the trade-offs and what a `promised_eta`-based
variant would need.

## Robustness (what the slice protects you from)

- **Ordering clock.** `received_at` (server) is authoritative. Vehicle `V-04`'s device
  clock runs ~47 min slow; using `recorded_at` for it misplaces most of its pings outside
  the trip window. The slice uses `received_at` and V-04 resolves correctly.
- **Monotonic progress.** A stray or regressing ping (GPS smear, spurious fix, a late
  buffered ping) can never drag the bus backward or make it look later than it is —
  progress is a running max.
- **Staleness guard.** If the newest ping is stale and the bus hasn't reached its
  destination, the slice withholds the verdict instead of confidently reporting a wrong
  number (e.g. route 17 / V-09 on 2026-06-17 lost its feed at 08:21).
- **Late-running attribution.** A bus that departs late and runs past its scheduled end
  keeps its pings attributed to the same trip, so its lateness is measured correctly.

## Validation

There is no ground-truth label in the assignment, so validation is **leakage-safe and fully
data-derived** — no invented answer is injected anywhere.

**Backtest (`python backtest.py --data .`).** For every trip that actually completes to
progress ≥ 0.95, the target is its real arrival delay (first ping past 95% minus scheduled
end). At that trip's ~50% point, using only pings already received by then, the slice's
timetable-progress figure is compared against the eventual arrival:

> 24 of 25 completed trips produce a trustworthy estimate. **Pearson r = +0.990** —
> the live figure ranks trips almost perfectly by how late they arrive. **MAE = 2.95 min,
> bias = +2.72 min** — the mid-route figure reads a little more late (less early) than the
> arrival lands; the timetable is slightly conservative on early-running trips and the
> monotonic envelope lags at the 50% mark. Honest limitation, not a defect: route 21's
> genuinely late trips (V-08, ~+24 to +34 min) are estimated at ~+27 to +37 and placed at
> the top, exactly what Ops wants.
>
> The one non-completed trip — **TRIP_023, route 17 / V-09 on 17 Jun** — is precisely the
> lost-feed case: it never reaches 95%, so it has **no** data-derived arrival and is *kept
> out* of the backtest. That is the same fact the staleness guard uses to refuse a
> confident number rather than guess.

**Tests (`python -m pytest -q test_lateness.py`).** Focused behaviour tests (9 passing),
each asserting a thing Ops' trust depends on:

- **Stale feed ≠ late** — route 17 at 09:00 on 17 Jun returns `no_confidence_stale_feed`
  with no number, while a fresh late route 21 returns a real `late`.
- **Monotonic progress** — a regressing ping can never drag the envelope backwards or
  invent lateness (84 GPS-smear pings absorbed).
- **Clock skew** — V-04's device clock offset is real (450 v 169 pings in-window under
  `received_at` v `recorded_at`); ordered by the server clock the trip resolves `on_time`.
- **Integrity** — Route 12 mid-flight reads its real small figure (never a coerced `0.0`,
  never silently rerouted); operator-7 vehicles V-11/V-12 are present with attributed trips
  (never dropped).

Re-run findings after any change: `python findings.py --data .` must print the same verdicts.
