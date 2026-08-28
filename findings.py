"""
Reproduces the key claims in MEMO.md from the provided CSVs. Run:
    python findings.py --data .
"""
import argparse
import pandas as pd
import numpy as np
from lateness import ingest, build_route_geometries, resolve_pings, lateness_for_route


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=".")
    a = ap.parse_args()
    d = a.data
    p, t, r, s, b = ingest(d)
    geo = build_route_geometries(s)

    print("=" * 70)
    print("1) Two-clock artifact: is any vehicle's device clock far off the server?")
    p["lag_s"] = (p["received_at"] - p["recorded_at"]).dt.total_seconds()
    per_veh = p.groupby("vehicle_id")["lag_s"].agg(["min", "max", "median"]).round(1)
    print(per_veh.to_string())
    print("-> V-04 has a constant ~2823 s (~47 min) device clock offset. All others <=~6 s.")

    print("\n" + "=" * 70)
    print("2) Route 12 honest endpoint lateness (NOT forced to 0):")
    res = resolve_pings(p, t, geo)
    for tid, x in res[res["route_id"] == 12].groupby("trip_id"):
        trip = t.set_index("trip_id").loc[tid]
        f = x["frac"].cummax().iloc[-1]
        dur = (trip["scheduled_end"] - trip["scheduled_start"]).total_seconds() / 60
        t_sched = trip["scheduled_start"] + pd.Timedelta(minutes=f * dur)
        lat = (trip["scheduled_end"] - t_sched).total_seconds() / 60
        print(f"   {tid}: endpoint lateness = {lat:.1f} min (progress {f:.2f})")

    print("\n" + "=" * 70)
    print("3) Decision-relevant verdicts (reproduced by lateness_for_route):")
    cases = [
        ("Route 21 / 15 Jun 07:40 (genuinely late)", 21, "2026-06-15T07:40:00+05:30"),
        ("Route 17 / 17 Jun 09:00 (feed lost -> withheld)", 17, "2026-06-17T09:00:00+05:30"),
        ("Route 12 / 16 Jun 08:05 (honest, on time)", 12, "2026-06-16T08:05:00+05:30"),
        ("Route 14 / 16 Jun 08:00 (V-04 clock-skew, on time)", 14, "2026-06-16T08:00:00+05:30"),
    ]
    for label, rid, asof in cases:
        out = lateness_for_route(d, rid, asof)
        print(f"\n   {label}")
        for tr in out.get("route_trips", [out]):
            v = tr.get("verdict", out.get("verdict"))
            lat = tr.get("lateness_min", out.get("lateness_min"))
            print(f"      verdict={v}  lateness={lat}  progress={tr.get('as_of_progress')}")

    print("\n" + "=" * 70)
    print("4) Regressing (GPS-smear) pings absorbed by the monotonic envelope:")
    res2 = res.sort_values(["trip_id", "received_at"])
    res2["maxfrac"] = res2.groupby("trip_id")["frac"].cummax()
    reg = (res2["maxfrac"] - res2["frac"] > 0.02).sum()
    print(f"   pings regressing >2% of route vs running max: {reg} / {len(res2)}")


if __name__ == "__main__":
    main()
