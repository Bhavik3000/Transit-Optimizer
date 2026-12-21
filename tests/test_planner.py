from datetime import datetime, timedelta, timezone

import pytest

import planner
from planner import Departure, Status, Weather

NOW = datetime(2026, 12, 21, 16, 0, tzinfo=timezone.utc)  # 8:00 AM Vancouver


def dep(minutes, route="49", ride=24, delay=0, realtime=True):
    t = NOW + timedelta(minutes=minutes)
    return Departure(f"t{minutes}", route, "UBC", t, realtime, delay, t + timedelta(minutes=ride))


def plan(deps, arrive_in=None, buffer=5, walk_to=6, walk_from=4):
    arrive_by = NOW + timedelta(minutes=arrive_in) if arrive_in is not None else None
    opts = planner.build_options(deps, NOW, walk_to, walk_from, 30, arrive_by=arrive_by, buffer_min=buffer)
    return opts, planner.choose(opts, arrive_by)


def test_leave_time_is_departure_minus_walk_and_stop_margin():
    opts, _ = plan([dep(20)])
    assert opts[0].leave_at == NOW + timedelta(minutes=13)  # 20 - 6 walk - 1 margin
    assert opts[0].arrive_at == NOW + timedelta(minutes=48)  # 20 + 24 ride + 4 walk


def test_recommends_latest_comfortable_bus_not_earliest():
    # Class at +60. Buses at 5 (missed? no: leave -2 => missed), 12, 20, 28.
    opts, picks = plan([dep(12), dep(20), dep(28)], arrive_in=60)
    statuses = [o.status for o in opts]
    # 12 -> arrive 40 (20 early), 20 -> arrive 48 (12 early), 28 -> arrive 56 (4 early: tight)
    assert statuses == [Status.COMFORTABLE, Status.COMFORTABLE, Status.TIGHT]
    assert picks["recommended"].trip_id == "t20"
    assert picks["safer"].trip_id == "t12"
    assert picks["if_missed"].trip_id == "t28"


def test_bus_you_cannot_reach_is_missed():
    opts, picks = plan([dep(3), dep(15)], arrive_in=90)
    assert opts[0].status == Status.MISSED
    assert picks["recommended"].trip_id == "t15"


def test_when_everything_is_late_pick_earliest_catchable():
    opts, picks = plan([dep(10), dep(20)], arrive_in=20)
    assert all(o.status == Status.LATE for o in opts)
    assert picks["recommended"].trip_id == "t10"


def test_without_target_next_bus_is_recommended():
    _, picks = plan([dep(15), dep(9)])
    assert picks["recommended"].trip_id == "t9"
    assert picks["if_missed"].trip_id == "t15"
    assert picks["recommended"].status == Status.FREE


def test_falls_back_to_estimated_ride_when_trip_not_matched():
    d = Departure("x", "49", "UBC", NOW + timedelta(minutes=20))
    opts = planner.build_options([d], NOW, 5, 5, fallback_ride_min=30)
    assert opts[0].ride_estimated is True
    assert opts[0].ride_min == 30


def test_rounding_never_makes_you_late():
    d = Departure("x", "49", "UBC", NOW + timedelta(minutes=20, seconds=30),
                  arrive_stop_at=NOW + timedelta(minutes=44, seconds=10))
    opts = planner.build_options([d], NOW, 6.5, 4.2, 30)
    # Leave is rounded down, arrival up.
    assert opts[0].leave_at.second == 0 and opts[0].leave_at <= d.depart_at - timedelta(minutes=7.5)
    assert opts[0].arrive_at >= d.arrive_stop_at + timedelta(minutes=4.2)


@pytest.mark.parametrize("weather,factor", [
    (None, 1.0),
    (Weather(temp_c=10, code=0), 1.0),
    (Weather(temp_c=8, precip_mm=1.2, code=63), 1.1),
    (Weather(temp_c=-2, code=73), 1.3),
])
def test_weather_slows_walking(weather, factor):
    assert planner.walk_minutes(800, "normal", weather) == pytest.approx(800 * 1.3 / 80 * factor)


def test_haversine_ubc_to_kerrisdale_is_about_6km():
    assert 6000 < planner.haversine_m(49.2283, -123.1622, 49.2612, -123.2489) < 7500


def test_nudges_explain_rain_and_delay():
    opts, picks = plan([dep(20, delay=4)], arrive_in=60)
    tips = planner.nudges(Weather(temp_c=6, precip_mm=2, code=63), picks["recommended"], 6)
    assert any("umbrella" in t for t in tips)
    assert any("4 min late" in t for t in tips)


def test_summary_mentions_leave_time_and_fallback():
    opts, picks = plan([dep(12), dep(20), dep(28)], arrive_in=60)
    text = planner.summarize(picks["recommended"], picks["if_missed"], NOW + timedelta(minutes=60),
                             "CPSC 310", lambda dt: dt.strftime("%H:%M"))
    assert text.startswith("Leave at 16:13 for the 49 at 16:20")
    assert "CPSC 310" in text and "If you miss it" in text


def test_summary_when_no_buses():
    assert "No more buses" in planner.summarize(None, None, None, None, str)
