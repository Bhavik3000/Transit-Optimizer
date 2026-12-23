import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from zoneinfo import ZoneInfo

import trip_service
import weather_service
from demo_transit import DEMO_PLACES, DemoTransit
from planner import Departure, haversine_m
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


class BusyExchange:
    """Langara to UBC: the nearest 49 stop goes the wrong way, and UBC has many bays.

    Every bay is within a short walk of campus, so the shortest-walk pairs all
    start at the eastbound stop. Only the westbound stop's trips reach UBC.
    """
    name = "fake"
    origin = {"lat": 49.2240, "lon": -123.1080}
    dest = {"lat": 49.2670, "lon": -123.2470}
    EB = {"id": "eb", "name": "Eastbound W 49 Ave @ Manitoba St", "lat": 49.2241, "lon": -123.1081, "routes": ["049"]}
    WB = {"id": "wb", "name": "Westbound W 49 Ave @ Manitoba St", "lat": 49.2245, "lon": -123.1095, "routes": ["049"]}
    BAYS = [{"id": f"bay{i}", "name": f"UBC Exchange Bay {i}", "lat": 49.2670 + i * 0.0002,
             "lon": -123.2470, "routes": ["049", "099"]} for i in range(1, 7)]
    reaches = "bay3"

    @classmethod
    async def nearby_stops(cls, lat, lon, radius_m=600):
        stops = [cls.EB, cls.WB] if lat < 49.25 else cls.BAYS
        return sorted(({**s, "distance_m": round(haversine_m(lat, lon, s["lat"], s["lon"]))} for s in stops),
                      key=lambda s: s["distance_m"])

    @classmethod
    async def departures(cls, stop_id, next_seconds=7200, which="departure", start_at=None):
        out = []
        for k in range(1, 9):
            t = NOW + timedelta(minutes=8 * k)
            if stop_id == "wb":
                out.append(Departure(f"w{k}", "049", "UBC", t, realtime=True))
            elif stop_id == "eb":
                out.append(Departure(f"e{k}", "049", "Metrotown Stn", t, realtime=True))
            elif stop_id == cls.reaches:
                out.append(Departure(f"w{k}", "049", "UBC", t + timedelta(minutes=45), realtime=True))
        return out


def test_both_sides_of_the_street_are_tried_before_giving_up():
    plan = run(trip_service.build_plan(BusyExchange, BusyExchange.origin, BusyExchange.dest,
                                       arrive_by=None, now=NOW))
    assert plan["board_stop"]["id"] == "wb"
    assert plan["stops_verified"] is True
    assert plan["stop_choices"] == []
    assert plan["recommended"]["ride_estimated"] is False


def test_unconfirmed_direction_offers_a_choice_with_headsigns():
    class NoMatch(BusyExchange):
        reaches = "nowhere"
    plan = run(trip_service.build_plan(NoMatch, NoMatch.origin, NoMatch.dest, arrive_by=None, now=NOW))
    assert plan["stops_verified"] is False
    choices = {c["stop"]["id"]: c["heading"] for c in plan["stop_choices"]}
    assert choices == {"eb": ["049 toward Metrotown Stn"], "wb": ["049 toward UBC"]}


def test_pinned_stop_never_asks_again():
    class NoMatch(BusyExchange):
        reaches = "nowhere"
    plan = run(trip_service.build_plan(NoMatch, NoMatch.origin, NoMatch.dest, None,
                                       board_stop=NoMatch.EB, now=NOW))
    assert plan["stop_choices"] == []
