"""
Cityflo Data Scientist take-home: "Is route X running late right now?"

Runnable slice: ingest CSVs, resolve a raw GPS ping stream -> vehicle-trip ->
along-route progress, and emit a lateness verdict for a chosen route + 'as-of'
timestamp.

Design decisions (full reasoning in README + memo):
  * Ordering clock = `received_at` (server ingest). The device clock `recorded_at` is
    trusted only when it agrees with the server; for vehicle V-04 the device clock is
    ~47 min slow and is rejected. This matters: using `recorded_at` for V-04 misplaces
    ~280 pings outside the trip window; using `received_at` they map correctly and the
    bus is shown on time.
  * Ping -> trip attribution: a ping belongs to the trip on that vehicle whose
    scheduled_start is the latest one on or before the ping time (same service date).
    Using the lower boundary (not scheduled_end) means a bus running late past its
    scheduled end keeps its pings attributed (not misread as off-trip / "fell off the
    map"). No vehicle runs more than one trip per service date, so this is unambiguous.
  * Along-route progress: perpendicular projection of each ping onto the ordered stop
    polyline, normalized to [0,1] by total route length.
  * Lateness = timetable-progress deviation. At as-of `now`, with actual progress f:
      T(f) = scheduled_start + f * (scheduled_end - scheduled_start)
      lateness_min = now - T(f)      # positive = late, negative = early
  * Robustness guards:
      - monotonic running-max of progress: a stray/regressing ping (GPS smear, spurious
        fix, late-buffered ping, dropped-then-resumed feed) can never drag the bus
        backwards and make it look later than it is;
      - staleness guard: if the newest ping <= as_of is older than `freshness_min`
        minutes and the bus has not reached the destination, we cannot trust the
        progress figure -> verdict = no_confidence_stale_feed (we withhold the number
        instead of reporting a confidently wrong one). This catches a bus that "quietly
        fell off the map" (e.g. route 17 / V-09 on 2026-06-17).
"""
import argparse

import pandas as pd
import numpy as np


# ----------------------------------------------------------------------------
# Distance / geometry helpers
# ----------------------------------------------------------------------------
def haversine_km(a_lat, a_lon, b_lat, b_lon):
    R = 6371.0
    dlat = np.radians(b_lat - a_lat)
    dlon = np.radians(b_lon - a_lon)
    la1 = np.radians(a_lat)
    la2 = np.radians(b_lat)
    h = np.sin(dlat / 2) ** 2 + np.cos(la1) * np.cos(la2) * np.sin(dlon / 2) ** 2
    return 2 * R * np.arcsin(np.sqrt(h))


class RouteGeometry:
    def __init__(self, lats, lons, cum_km, total_km, stop_ids, seqs):
        self.lats = lats
        self.lons = lons
        self.cum_km = cum_km
        self.total_km = total_km
        self.stop_ids = stop_ids
        self.seqs = seqs

    def along_fraction(self, la, lo):
        """Return along-route fraction [0,1] for a (lat,lon) fix by projecting onto the
        nearest route segment (minimizing perpendicular distance), then normalizing."""
        best_frac = None
        best_perp = None
        n = len(self.lats)
        for i in range(n - 1):
            la1 = self.lats[i]; lo1 = self.lons[i]
            la2 = self.lats[i + 1]; lo2 = self.lons[i + 1]
            cs = self.cum_km[i]
            seg_km = haversine_km(la1, lo1, la2, lo2)
            if seg_km == 0:
                continue
            dx = lo2 - lo1
            dy = la2 - la1
            seglen2 = dx * dx + dy * dy
            t = ((lo - lo1) * dx + (la - la1) * dy) / seglen2
            t = max(0.0, min(1.0, t))
            projx = lo1 + t * dx
            projy = la1 + t * dy
            perp = np.hypot(la - projy, lo - projx)
            if best_perp is None or perp < best_perp:
                best_perp = perp
                best_frac = (cs + t * seg_km) / self.total_km
        return 0.0 if best_frac is None else min(1.0, max(0.0, best_frac))


def build_route_geometries(stops):
    geo = {}
    for rid, rs in stops.groupby('route_id'):
        rs = rs.sort_values('seq')
        lats = rs['lat'].to_numpy()
        lons = rs['lon'].to_numpy()
        cum = np.zeros(len(rs))
        for i in range(1, len(rs)):
            cum[i] = cum[i - 1] + haversine_km(lats[i - 1], lons[i - 1], lats[i], lons[i])
        geo[rid] = RouteGeometry(lats, lons, cum, cum[-1],
                                 list(rs['stop_id']), list(rs['seq']))
    return geo


# ----------------------------------------------------------------------------
# Ingest
# ----------------------------------------------------------------------------
def ingest(data_dir):
    p = pd.read_csv(f"{data_dir}/data_gps_pings.csv")
    t = pd.read_csv(f"{data_dir}/data_trips.csv")
    r = pd.read_csv(f"{data_dir}/data_routes.csv")
    s = pd.read_csv(f"{data_dir}/data_stops.csv")
    b = pd.read_csv(f"{data_dir}/data_bookings.csv")
    for col in ("recorded_at", "received_at"):
        p[col] = pd.to_datetime(p[col])
    for col in ("scheduled_start", "scheduled_end"):
        t[col] = pd.to_datetime(t[col])
    b["booked_at"] = pd.to_datetime(b["booked_at"])
    b["promised_eta"] = pd.to_datetime(b["promised_eta"])
    return p, t, r, s, b


# ----------------------------------------------------------------------------
# Resolve pings to per-vehicle-trip progress
# ----------------------------------------------------------------------------
def resolve_pings(pings, trips, geometry, clock="received_at"):
    """Return one row per in-trip ping joined to its scheduled trip, with along-route
    fraction. The ordering/attribution clock is `clock` (default "received_at" = the server
    ingest clock, which is authoritative: see the V-04 device-skew artifact). Pass
    clock="recorded_at" only to demonstrate/cross-check what trusting the device clock would
    do to a skewed vehicle.

    Attribution rule: a ping belongs to the trip on that vehicle whose scheduled_start is
    the latest one on or before the ping time (same service date). Using scheduled_start as
    the lower boundary (not scheduled_end) means a bus running late into/past its scheduled
    end keeps its pings attributed to the same trip instead of being misread as buffer or
    'fell off the map'. No vehicle runs more than one trip per service date, so this is
    unambiguous. Pings before a trip's scheduled_start (depot/pre-trip telemetry) are
    dropped so an idling, not-yet-departed bus is not read as late.
    """
    if clock not in ("received_at", "recorded_at"):
        raise ValueError("clock must be 'received_at' or 'recorded_at'")
    trips = trips.copy()
    trips["sstart"] = trips["scheduled_start"]
    trips = trips.sort_values(["vehicle_id", "sstart"])
    rows = []
    for veh_id, pg in pings.sort_values(clock).groupby("vehicle_id", sort=True):
        vt = trips[trips["vehicle_id"] == veh_id]
        if vt.empty:
            continue
        sstarts = vt["sstart"].to_numpy()
        trip_ids = vt["trip_id"].to_numpy()
        route_ids = vt["route_id"].to_numpy()
        # idx: index of last trip whose sstart <= ping time
        idx = np.searchsorted(sstarts, pg[clock].to_numpy(), side="right") - 1
        for k, i in enumerate(idx):
            if i < 0:
                continue  # ping before this vehicle's first trip start -> drop
            trip_id = trip_ids[i]
            route_id = route_ids[i]
            g = geometry[route_id]
            frac = g.along_fraction(pg["lat"].iloc[k], pg["lon"].iloc[k])
            rows.append({
                "ping_id": pg["ping_id"].iloc[k],
                "vehicle_id": veh_id,
                "operator_id": pg["operator_id"].iloc[k],
                "trip_id": trip_id,
                "route_id": route_id,
                "received_at": pg["received_at"].iloc[k],
                "recorded_at": pg["recorded_at"].iloc[k],
                "scheduled_start": vt["sstart"].iloc[i],
                "scheduled_end": vt["scheduled_end"].iloc[i],
                "frac": frac,
                "speed_kmph": pg["speed_kmph"].iloc[k],
            })
    return pd.DataFrame(rows)


def trip_progress_series(resolved, trip_id):
    """Monotonic running-max progress for one trip, ordered by received_at."""
    x = resolved[resolved["trip_id"] == trip_id].sort_values("received_at")
    x = x.copy()
    x["maxfrac"] = x["frac"].cummax()
    return x


# ----------------------------------------------------------------------------
# Lateness verdict for a route + as-of time
# ----------------------------------------------------------------------------
def lateness_for_route(data_dir, route_id, as_of, late_threshold_min=5.0,
                       freshness_min=3.0, t=None, resolved=None):
    """Emit a lateness verdict for `route_id` at `as_of` on the provided bundle.

    `data_dir` is used unless `t` and `resolved` are supplied (dependency injection used by
    the tests/backtest so the expensive ingest+resolve runs once per process instead of once
    per query). `resolved` may already carry a monotonic `maxfrac` column; if not, it is
    computed here.
    """
    if t is None or resolved is None:
        p, t, r, s, b = ingest(data_dir)
        geo = build_route_geometries(s)
        resolved = resolve_pings(p, t, geo)
        t = t.copy()
    if "maxfrac" not in resolved.columns or resolved["maxfrac"].isna().any():
        resolved = resolved.sort_values(["trip_id", "received_at"]).copy()
        resolved["maxfrac"] = resolved.groupby("trip_id")["frac"].cummax()
    as_of = pd.Timestamp(as_of)

    # Candidate trips for the route: all trips on this route on the as_of service date
    # (or the day whose schedule is relevant). If as_of falls in a trip's window, use it;
    # otherwise use the most recent trip that started before as_of (may still be running
    # if it departed late and pushed past scheduled_end).
    day = as_of.date().isoformat()
    trips_route = t[(t["route_id"] == route_id) & (t["service_date"] == day)]
    if trips_route.empty:
        return {
            "route_id": route_id, "as_of": as_of,
            "verdict": "no_trip_scheduled", "lateness_min": None,
            "detail": "No trip scheduled on this route for the as-of date.",
        }
    # Trips that have started (scheduled_start <= as_of) - could be mid-flight or late
    started = trips_route[trips_route["scheduled_start"] <= as_of]
    if started.empty:
        return {
            "route_id": route_id, "as_of": as_of,
            "verdict": "no_trip_started", "lateness_min": None,
            "detail": "No trip on this route has departed (scheduled_start) by as_of.",
        }
    # A trip is still 'live' if it has fresh telemetry up to as_of (i.e. we can still
    # see the bus). Use trip(s) whose latest ping <= as_of is within freshness window OR
    # whose scheduled window contains as_of.
    results = []
    for _, trip in started.iterrows():
        x = trip_progress_series(resolved, trip["trip_id"])
        past = x[x["received_at"] <= as_of]
        if past.empty:
            results.append({
                "trip_id": trip["trip_id"],
                "verdict": "no_pings",
                "lateness_min": None,
                "note": "No pings observed up to as_of.",
            })
            continue
        last = past.iloc[-1]
        staleness_min = (as_of - last["received_at"]).total_seconds() / 60.0
        f = last["maxfrac"]
        dur_min = (trip["scheduled_end"] - trip["scheduled_start"]).total_seconds() / 60.0
        t_sched = trip["scheduled_start"] + pd.Timedelta(minutes=f * dur_min)
        lat_min = (as_of - t_sched).total_seconds() / 60.0

        reached_dest = f >= 0.95
        feed_lost = staleness_min > freshness_min and not reached_dest

        if reached_dest:
            verdict = "arrived"  # bus reached the destination terminus
        elif feed_lost:
            # We lost the feed before the bus reached its destination; the progress
            # (and therefore lateness) is unknowable. Do not report a confident number.
            verdict = "no_confidence_stale_feed"
        elif lat_min > late_threshold_min:
            verdict = "late"
        elif lat_min < -late_threshold_min:
            verdict = "early"
        else:
            verdict = "on_time"
        results.append({
            "trip_id": trip["trip_id"],
            "scheduled_start": trip["scheduled_start"],
            "scheduled_end": trip["scheduled_end"],
            "verdict": verdict,
            "lateness_min": None if (feed_lost or reached_dest) else round(float(lat_min), 1),
            "as_of_progress": round(float(f), 3),
            "last_ping_at": last["received_at"],
            "staleness_min": round(float(staleness_min), 1),
            "note": ("" if verdict == "late" else
                     "Feed went dark before bus reached destination - lateness not "
                     "confidently knowable." if feed_lost else
                     "Bus reached destination terminus (not late)." if reached_dest else ""),
        })
    return {"route_id": route_id, "as_of": as_of, "route_trips": results}


# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=".")
    ap.add_argument("--route", type=int, required=True)
    ap.add_argument("--as-of", required=True, help="e.g. 2026-06-16T08:00:00+05:30")
    ap.add_argument("--threshold", type=float, default=5.0)
    ap.add_argument("--freshness", type=float, default=3.0,
                    help="minutes of ping staleness before we stop trusting progress")
    a = ap.parse_args()
    out = lateness_for_route(a.data, a.route, a.as_of, a.threshold, a.freshness)
    print(f"Route {out['route_id']} at {out['as_of']}")
    if "route_trips" not in out:
        print(f"  verdict={out.get('verdict')} lateness={out.get('lateness_min')} "
              f"detail={out.get('detail','')}")
        return
    for tr in out["route_trips"]:
        print(f"  trip {tr['trip_id']}: verdict={tr['verdict']} "
              f"lateness={tr['lateness_min']} min progress={tr.get('as_of_progress')} "
              f"staleness={tr.get('staleness_min')} note={tr.get('note','')}")


if __name__ == "__main__":
    main()
