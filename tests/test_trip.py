import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from zoneinfo import ZoneInfo

import trip_service
import weather_service
from demo_transit import DEMO_PLACES, DemoTransit
from transit_service import parse_departures, parse_stops

NOW = datetime(2026, 12, 21, 16, 2, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def no_network_weather(monkeypatch):
    async def fake(lat, lon):
        return None
    monkeypatch.setattr(trip_service, "get_weather", fake)


class FixedDemo(DemoTransit):
    @staticmethod
    async def departures(stop_id, next_seconds=7200, which="departure", now=None, start_at=None):
        return await DemoTransit.departures(stop_id, next_seconds, which, now=NOW, start_at=start_at)


def run(coro):
    return asyncio.run(coro)


def test_demo_plan_to_ubc_picks_verified_westbound_stop():
    plan = run(trip_service.build_plan(
        FixedDemo, DEMO_PLACES["home"], DEMO_PLACES["school"],
        arrive_by=NOW + timedelta(minutes=75), target_label="CPSC 310", now=NOW))
    assert plan["board_stop"]["name"].startswith("Westbound")
    assert plan["stops_verified"] is True
    rec = plan["recommended"]
    assert rec["status"] == "comfortable"
    assert rec["ride_estimated"] is False
    assert "CPSC 310" in plan["summary"]


def test_demo_plan_home_uses_eastbound_stop_near_home():
    plan = run(trip_service.build_plan(
        FixedDemo, DEMO_PLACES["school"], DEMO_PLACES["home"], arrive_by=None, now=NOW))
    assert "Eastbound" in plan["alight_stop"]["name"]
    assert plan["recommended"]["status"] == "free"


def test_pinned_stops_are_respected():
    stop = {"id": "demo-41-wb-east-blvd", "name": "Westbound W 41 Ave @ East Blvd",
            "lat": 49.2342, "lon": -123.1555, "routes": ["41", "43"]}
    alight = {"id": "demo-ubc-exchange", "name": "UBC Exchange Bay 7", "lat": 49.2677,
              "lon": -123.2475, "routes": ["49", "41", "43"]}
    plan = run(trip_service.build_plan(
        FixedDemo, DEMO_PLACES["home"], DEMO_PLACES["school"], None, board_stop=stop, alight_stop=alight, now=NOW))
    assert plan["board_stop"]["id"] == "demo-41-wb-east-blvd"
    assert {o["route"] for o in plan["options"]} <= {"41", "43"}


def test_no_stops_near_origin_is_a_clear_404():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as err:
        run(trip_service.build_plan(FixedDemo, {"lat": 0, "lon": 0, "label": "x"}, DEMO_PLACES["school"], None))
    assert err.value.status_code == 404


def test_parse_transitland_departures_prefers_realtime():
    raw = {"stops": [{"departures": [{
        "service_date": "2026-12-21",
        "departure_time": "08:12:00",
        "departure": {"scheduled": "08:12:00", "scheduled_utc": "2026-12-21T16:12:00Z",
                      "estimated_utc": "2026-12-21T16:15:00Z", "delay": 180},
        "trip": {"id": 99, "trip_headsign": "49 UBC", "route": {"route_short_name": "49"}},
    }, {
        "service_date": "2026-12-21",
        "departure_time": "25:05:00",  # GTFS times past midnight
        "departure": {},
        "trip": {"id": 100, "trip_headsign": "UBC", "route": {"route_short_name": "49"}},
    }]}]}
    deps = parse_departures(raw)
    assert deps[0].depart_at == datetime(2026, 12, 21, 16, 15, tzinfo=timezone.utc)
    assert deps[0].realtime and deps[0].delay_min == 3 and deps[0].headsign == "UBC"
    assert deps[0].trip_id == "99@2026-12-21"
    assert deps[1].realtime is False
    # 25:05 on the 21st's service day is 1:05 AM local on the 22nd.
    local = deps[1].depart_at.astimezone(ZoneInfo("America/Vancouver"))
    assert (local.day, local.hour, local.minute) == (22, 1, 5)


def test_parse_stops_sorted_by_distance_with_routes():
    raw = {"stops": [
        {"onestop_id": "far", "stop_name": "Far", "geometry": {"coordinates": [-123.17, 49.23]},
         "route_stops": [{"route": {"route_short_name": "41"}}]},
        {"onestop_id": "near", "stop_name": "Near", "geometry": {"coordinates": [-123.1622, 49.2284]},
         "route_stops": [{"route": {"route_short_name": "49"}}, {"route": {"route_short_name": "49"}}]},
    ]}
    stops = parse_stops(raw, 49.2283, -123.1622)
    assert [s["id"] for s in stops] == ["near", "far"]
    assert stops[0]["routes"] == ["49"]


def test_weather_failure_never_breaks_a_plan(monkeypatch):
    class Boom:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): raise RuntimeError("offline")
        async def __aexit__(self, *a): ...
    monkeypatch.setattr(weather_service.httpx, "AsyncClient", Boom)
    weather_service._cache.clear()
    assert run(weather_service.get_weather(1.0, 2.0)) is None


def test_pinned_wrong_direction_stop_is_flagged_unverified():
    eastbound = {"id": "demo-49-eb-balsam", "name": "Eastbound W 49 Ave @ Balsam St",
                 "lat": 49.2264, "lon": -123.1599, "routes": ["49"]}
    plan = run(trip_service.build_plan(
        FixedDemo, DEMO_PLACES["home"], DEMO_PLACES["school"], None, board_stop=eastbound, now=NOW))
    assert plan["board_stop"]["id"] == "demo-49-eb-balsam"
    assert plan["stops_verified"] is False


def test_pinned_board_stop_gets_a_matching_alight_stop():
    larch = {"id": "demo-49-wb-larch", "name": "Westbound W 49 Ave @ Larch St",
             "lat": 49.2268, "lon": -123.1636, "routes": ["49"]}
    plan = run(trip_service.build_plan(
        FixedDemo, DEMO_PLACES["home"], DEMO_PLACES["school"], None, board_stop=larch, now=NOW))
    assert plan["stops_verified"] is True
    assert plan["recommended"]["ride_estimated"] is False
