# Cityflo — Data Scientist take-home
## "Is route X running late right now, and by how much?"

A runnable, defensible slice that answers the lateness question from three mornings of
Mumbai GPS telemetry. The judgment — what to model, what to trust, what to cut — is
documented in [`MEMO.md`](MEMO.md).

## Contents

| file | purpose |
|---|---|
| `lateness.py` | the core slice: ingest → resolve pings → emit a lateness verdict |
| `data/*.csv` | the provided bundle (pings, trips, routes, stops, bookings) |
| `README.md` | this file: how to run |
| `MEMO.md` | the write-up: verdict path, modeling, artifacts, real-time story |

## Requirements

- Python 3.10+
- `pandas`, `numpy`
  ```bash
  pip install pandas numpy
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
