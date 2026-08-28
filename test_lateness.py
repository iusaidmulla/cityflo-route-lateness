"""
Focused tests for the lateness slice, run against the REAL provided bundle.

Scope: the behaviour that matters most and is most easily regressed --
  * stale-feed handling (a lost feed is "don't know", not "late")
  * monotonic progress (a regressing ping can't invent lateness)
  * clock-skew handling (received_at vs recorded_at for V-04)
  * key route verdicts and the honest handling of operator 7 / Route 12

The full ingest+resolve is ~15s, so the fixture is session-scoped: it runs once and
every test reuses the resolved series. Run:  python -m pytest -q test_lateness.py
"""
import math

import pandas as pd
import pytest

from lateness import ingest, build_route_geometries, resolve_pings, lateness_for_route

DATA = "."


@pytest.fixture(scope="session")
def bundle():
    p, t, r, s, b = ingest(DATA)
    geo = build_route_geometries(s)
    res = resolve_pings(p, t, geo)
    res = res.sort_values(["trip_id", "received_at"]).copy()
    res["maxfrac"] = res.groupby("trip_id")["frac"].cummax()
    return {"p": p, "t": t, "geo": geo, "res": res}


def verdict_for(bundle, route_id, as_of):
    out = lateness_for_route(DATA, route_id, as_of,
                             t=bundle["t"], resolved=bundle["res"])
    trips = out.get("route_trips")
    if trips is None:
        return out.get("verdict"), out.get("lateness_min"), None
    if len(trips) == 1:
        tr = trips[0]
        return tr["verdict"], tr["lateness_min"], tr.get("as_of_progress")
    raise AssertionError(f"expected 1 trip for route {route_id} at {as_of}, got {len(trips)}")


# --- clock skew ------------------------------------------------------------- #
def test_v04_device_clock_skew_is_real(bundle):
    p = bundle["p"]
    vp = p[p["vehicle_id"] == "V-04"]
    assert len(vp) == 451
    inside_received = ((vp["received_at"] >= pd.Timestamp("2026-06-16T07:30:00+05:30")) &
                       (vp["received_at"] <= pd.Timestamp("2026-06-16T08:45:00+05:30"))).sum()
    inside_recorded = ((vp["recorded_at"] >= pd.Timestamp("2026-06-16T07:30:00+05:30")) &
                       (vp["recorded_at"] <= pd.Timestamp("2026-06-16T08:45:00+05:30"))).sum()
    assert inside_received >= 440, "received_at should put V-04's pings in its trip window"
    assert inside_recorded <= 200, "recorded_at (device clock) misplaces most pings"


def test_v04_ordered_by_received_at_is_on_time(bundle):
    v, lat, _ = verdict_for(bundle, 14, "2026-06-16T08:00:00+05:30")
    assert v == "on_time"
    assert lat is not None and abs(lat) <= 5.0, "server-clock ordering resolves V-04 on time"


def test_clock_param_orders_by_chosen_column(bundle):
    p, t, geo, res = bundle["p"], bundle["t"], bundle["geo"], bundle["res"]
    rec = resolve_pings(p, t, geo, clock="recorded_at")
    # With the device clock, V-04's pings fall mostly OUTSIDE its trip window, so far
    # fewer pings are attributed to TRIP_017 than with the server clock.
    n_serv = int((res["trip_id"] == "TRIP_017").sum())
    n_dev = int((rec["trip_id"] == "TRIP_017").sum())
    assert n_serv > 400
    assert n_dev < 250


# --- monotonic progress ------------------------------------------------------ #
def test_monotonic_progress_non_decreasing(bundle):
    res = bundle["res"]
    assert not res.empty
    # running max never decreases within any trip
    assert not res.groupby("trip_id")["maxfrac"].apply(lambda s: (s.diff() < 0).any()).any()


def test_regressing_pings_absorbed_by_envelope(bundle):
    res = bundle["res"]
    n_regress = int((res["maxfrac"] - res["frac"] > 0.02).sum())
    assert n_regress >= 50, "this bundle contains GPS-smear pings"
    # none of those regressions drags the envelope backwards
    assert not res.groupby("trip_id")["maxfrac"].apply(lambda s: (s.diff() < 0).any()).any()


# --- stale feed -------------------------------------------------------------- #
def test_lost_feed_is_not_late(bundle):
    v, lat, prog = verdict_for(bundle, 17, "2026-06-17T09:00:00+05:30")
    assert v == "no_confidence_stale_feed", "feed lost before destination must withhold the verdict"
    assert lat is None, "no confident lateness number when the feed is stale"
    assert prog is not None and 0.0 < prog < 0.95, "bus was mid-route, not at destination"


def test_fresh_feed_gives_late_verdict(bundle):
    v, lat, _ = verdict_for(bundle, 21, "2026-06-15T07:40:00+05:30")
    assert v == "late"
    assert lat is not None and lat > 5.0


# --- route verdicts & integrity ---------------------------------------------- #
def test_route12_honest_on_time_not_forced_to_zero(bundle):
    # Mid-flight on all three mornings Route 12 reads a small genuine number, NOT a
    # forced zero and NOT silently rerouted. (rev C wanted a hard 0 / silent drop.)
    for asof in ("2026-06-15T07:35:00+05:30",
                 "2026-06-16T07:35:00+05:30",
                 "2026-06-17T07:35:00+05:30"):
        v, lat, _ = verdict_for(bundle, 12, asof)
        assert v == "on_time"
        assert lat is not None and 0.0 < abs(lat) <= 5.0, (
            "Route 12 should carry its real small figure, not a fabricated 0.0")


def test_operator7_vehicles_not_dropped(bundle):
    res = bundle["res"]
    for veh in ("V-11", "V-12"):
        n = int((res["vehicle_id"] == veh).sum())
        assert n > 0, f"operator 7 vehicle {veh} must NOT be silently dropped"
        trips = set(res[res["vehicle_id"] == veh]["trip_id"])
        assert trips, f"operator 7 vehicle {veh} has attributed trips"
