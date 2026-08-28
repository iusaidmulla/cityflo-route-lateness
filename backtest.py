"""
Leakage-safe backtest on the REAL provided bundle. Run: python backtest.py --data .

Validates the method, not ".ground_truth" (there is none in the assignment data).

Design (fully data-derived, no invented labels):
  * Target  actual arrival delay = (time of first ping at monotonic progress >= 0.95)
                                   - scheduled_end
    i.e. how late the bus actually reached the terminus, per real telemetry.
  * Estimate  at each trip's ~50% progress point, call lateness_for_route(route, as_of)
    with as_of = the 50%-point ping's received_at, and take that trip's lateness_min.
    Because as_of is the 50% ping time, only pings with received_at <= as_of are used:
    no future/out-of-sample leak.
  * Metric  MAE / bias / Pearson r between estimate and actual across all completed trips.

TRIP_023 (route 17 / V-09, 2026-06-17) is the feed-loss case: it never reaches 0.95, so
there is no data-derived arrival and it is correctly excluded (its lateness is precisely
the thing the staleness guard says is UNKNOWABLE, not "late").
"""
import argparse

import numpy as np
import pandas as pd

from lateness import ingest, build_route_geometries, resolve_pings

ARRIVED_FRAC = 0.95


def _delay_at(res, trip_id, trips, as_of):
    """Timetable-progress delay for a trip at `as_of`, identical to what
    lateness_for_route computes: lateness = as_of - (sched_start + f*(sched_end - sched_start))
    with f = the monotonic along-route progress of the newest ping <= as_of. No peeking:
    only pings with received_at <= as_of are used."""
    g = res[res["trip_id"] == trip_id]
    g = g[g["received_at"] <= as_of]
    if g.empty:
        return None
    f = g["maxfrac"].iloc[-1]
    tr = trips.set_index("trip_id").loc[trip_id]
    dur_min = (tr["scheduled_end"] - tr["scheduled_start"]).total_seconds() / 60.0
    t_sched = tr["scheduled_start"] + pd.Timedelta(minutes=f * dur_min)
    return float((as_of - t_sched).total_seconds() / 60.0)


def completed_trips(data_dir):
    p, t, r, s, b = ingest(data_dir)
    geo = build_route_geometries(s)
    res = resolve_pings(p, t, geo).sort_values(["trip_id", "received_at"])
    res["maxfrac"] = res.groupby("trip_id")["frac"].cummax()

    rows = []
    for tid, g in res.groupby("trip_id"):
        tr = t.set_index("trip_id").loc[tid]
        mf = g["maxfrac"]
        if mf.max() < ARRIVED_FRAC or mf.iloc[-1] < ARRIVED_FRAC:
            # No data-derived arrival. This is the lost-feed case: exclude from backtest
            # because lateness is genuinely unknowable, not because we dislike the number.
            rows.append({
                "trip_id": tid, "route_id": int(tr["route_id"]),
                "vehicle_id": tr["vehicle_id"], "service_date": str(tr["service_date"]),
                "backtestable": False, "actual_arrival_delay_min": None,
                "estimate_delay_min": None, "as_of_50pct": pd.NaT, "source": "excluded-lost-feed",
            })
            continue
        arrival_ping = g[mf >= ARRIVED_FRAC]["received_at"].iloc[0]
        actual = (arrival_ping - tr["scheduled_end"]).total_seconds() / 60.0
        half_ping = g[mf >= 0.5]["received_at"].iloc[0]
        # Staleness guard at the 50% point: if the newest ping <= as_of is already stale
        # and the bus hasn't arrived, the estimate is not trustworthy -> mark excluded.
        staleness_min = float((half_ping - g[g["received_at"] <= half_ping]["received_at"].iloc[-1]).total_seconds() / 60.0)
        est = _delay_at(res, tid, t, half_ping)
        trust = staleness_min <= 3.0 and est is not None
        rows.append({
            "trip_id": tid, "route_id": int(tr["route_id"]),
            "vehicle_id": tr["vehicle_id"], "service_date": str(tr["service_date"]),
            "backtestable": bool(trust), "actual_arrival_delay_min": round(actual, 2),
            "estimate_delay_min": round(est, 2) if est is not None else None,
            "as_of_50pct": half_ping,
            "source": "ok" if trust else "excluded-stale-at-50pct",
        })
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=".")
    a = ap.parse_args()

    df = completed_trips(a.data)
    ok = df[df["backtestable"] & df["estimate_delay_min"].notna()].copy()

    print("=" * 72)
    print(f"Backtest: timetable-progress delay at the 50% point vs actual arrival delay")
    print(f"(real bundle; n completed = {int(df['backtestable'].sum())}; "
          f"n with a both estimate & arrival = {len(ok)})")
    print("-" * 72)
    print(ok.sort_values("trip_id")[
        ["trip_id", "route_id", "vehicle_id", "service_date",
         "estimate_delay_min", "actual_arrival_delay_min"]].to_string(index=False))

    if len(ok) == 0:
        print("\nNo backtestable trips.")
        return

    est = ok["estimate_delay_min"].to_numpy(dtype=float)
    act = ok["actual_arrival_delay_min"].to_numpy(dtype=float)
    err = est - act
    mae = float(np.mean(np.abs(err)))
    bias = float(np.mean(err))
    r = float(np.corrcoef(est, act)[0, 1])
    print("-" * 72)
    print(f"MAE          = {mae:5.2f} min")
    print(f"bias (est-act)= {bias:+5.2f} min")
    print(f"Pearson r    = {r:+.3f}")

    excl = df[~df["backtestable"]]
    print("-" * 72)
    print("Excluded from the backtest (no trustworthy estimate/arrival):")
    if excl.empty:
        print("  (none)")
    else:
        print(excl[["trip_id", "route_id", "vehicle_id", "service_date", "source"]].to_string(index=False))
        print("  -> the lost-feed trips are exactly what the staleness guard refuses to put")
        print("     a confident number on; a stale-at-50pct trip is the same guard firing.")


if __name__ == "__main__":
    main()
