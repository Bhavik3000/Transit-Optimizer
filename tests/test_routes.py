"""Trips with transfers, coffee stops and the timetable behind them, on a small made-up city.

The map (one street running west to east, about 1.4 km between stops):

    home --- A ===10===> B ===10===> C(hub) ===20===> D(campus)
             A ===============30 (slow, direct)======> D

Route 10 gets you to the hub, route 20 from there to campus. Route 30 is a
single slow bus. All run every 10 minutes from 6:00 to 23:50.
"""
import asyncio
import io
import json
import random
import zipfile
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pytest

import main
import routes_service
import trip_service
from planner import Status, haversine_m
from routes_service import Finder, Request, compare, transfer_plan
from schedule_transit import ScheduleTransit
from scripts.build_timetable import compile_gtfs
from timetable import FORMAT_VERSION, Ride, Timetable, tidy_headsign

VAN = ZoneInfo("America/Vancouver")
DAY = date(2026, 12, 23)
LAT = 49.25
STOPS = {"A": -123.20, "B": -123.18, "C": -123.16, "D": -123.14}
HOME = {"label": "Home", "lat": LAT, "lon": -123.2010}
CAMPUS = {"label": "Campus", "lat": LAT, "lon": -123.1390}
WALK_S_PER_M = 1.3 / 80 * 60


def hms(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}:00"


def zip_of(files: dict[str, list]) -> zipfile.ZipFile:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, rows in files.items():
            z.writestr(f"{name}.txt", "\n".join(",".join(map(str, r)) for r in rows) + "\n")
    return zipfile.ZipFile(buf)


def city(lines, stops=None, shops=(), first=DAY - timedelta(days=1), days=7):
    """lines: route -> (list of (stop, minutes from start), start minutes)."""
    stops = stops or {k: (LAT, lon) for k, lon in STOPS.items()}
    trips, times = [["trip_id", "route_id", "service_id", "trip_headsign"]], \
        [["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "pickup_type", "drop_off_type"]]
    for route, (path, starts) in lines.items():
        for n, start in enumerate(starts):
            trip = f"{route}-{n}"
            trips.append([trip, route, "all", f"{route} To {path[-1][0]}"])
            for seq, (stop, at) in enumerate(path):
                last = seq == len(path) - 1
                times.append([trip, hms(start + at), hms(start + at), stop, seq + 1, int(last), int(seq == 0)])
    data = compile_gtfs(zip_of({
        "calendar": [["service_id", "start_date", "end_date", "monday", "tuesday", "wednesday", "thursday", "friday",
                      "saturday", "sunday"], ["all", "20260101", "20271231", 1, 1, 1, 1, 1, 1, 1]],
        "routes": [["route_id", "route_short_name", "route_long_name", "route_type"]] + [[r, r, r, 3] for r in lines],
        "stops": [["stop_id", "stop_name", "stop_lat", "stop_lon", "stop_code"]]
        + [[s, f"Stop {s}", la, lo, ""] for s, (la, lo) in stops.items()],
        "trips": trips, "stop_times": times,
    }), first, days)
    names, streets, lats, lons = zip(*shops) if shops else ((), (), (), ())
    data |= {"shop_name": np.array(names, dtype=str), "shop_street": np.array(streets, dtype=str),
             "shop_lat": np.array(lats, dtype=float), "shop_lon": np.array(lons, dtype=float),
             "meta": np.array(json.dumps({"version": FORMAT_VERSION, "first_day": first.isoformat(), "days": days,
                                          "built_at": "2026-12-22T00:00:00+00:00"}))}
    return Timetable(data)


EVERY_10 = range(6 * 60, 24 * 60, 10)
TWO_BUSES = {"010": ([("A", 0), ("B", 4), ("C", 8)], EVERY_10), "020": ([("C", 0), ("D", 6)], [t + 2 for t in EVERY_10])}
DIRECT = {"030": ([("A", 0), ("D", 45)], EVERY_10)}
SHOPS = [("Starbucks", "Campus Rd", LAT, -123.1395), ("Starbucks", "Hub St", LAT, -123.1605),
         ("Starbucks", "Far Away", 49.40, -122.5), ("Beans", "Hub St", LAT, -123.1602)]


def at(h, m=0, day=DAY):
    return datetime(day.year, day.month, day.day, h, m, tzinfo=VAN)


def ask(arrive_by=at(9, 30), now=at(7), **kw):
    return Request(**{"origin": HOME, "dest": CAMPUS, "arrive_by": arrive_by, "depart_after": None,
                      "buffer_min": 5, "pace": "normal", "now": now} | kw)


def run(coro):
    return asyncio.run(coro)


class NoLive:
    name = "none"


@pytest.fixture()
def use(monkeypatch):
    async def no_weather(lat, lon):
        return None
    monkeypatch.setattr(routes_service, "get_weather", no_weather)
    monkeypatch.setattr(trip_service, "get_weather", no_weather)

    def install(tt):
        class Store:
            async def get(self):
                return tt
        monkeypatch.setattr(routes_service, "store", Store())
        return tt
    return install


def when(iso):
    return datetime.fromisoformat(iso).astimezone(VAN)


# ---------- The search ----------

def brute_force(trips, stops, start, goal, change_s, max_rides):
    """Earliest arrival per number of rides, by trying everything. Slow and obviously right."""
    ready, best = dict(start), [None] * max_rides
    for k in range(max_rides):
        off = {}
        for path in trips:
            on = False
            for i, (stop, t) in enumerate(path):
                if on:
                    off[stop] = min(off.get(stop, 1 << 30), t)
                if i < len(path) - 1 and ready.get(stop, 1 << 30) <= t:
                    on = True
        ends = [t + goal[s] for s, t in off.items() if s in goal]
        best[k] = min(ends + ([best[k - 1]] if k and best[k - 1] is not None else []), default=None)
        for s, t in off.items():
            for o in stops:
                metres = haversine_m(*stops[s], *stops[o])
                if o == s or metres <= 300:
                    ready[o] = min(ready.get(o, 1 << 30), t + change_s + (0 if o == s else int(metres * WALK_S_PER_M)))
    return best


@pytest.mark.parametrize("seed", range(25))
def test_search_agrees_with_brute_force_in_both_directions(seed):
    rng = random.Random(seed)
    names = [f"S{i}" for i in range(12)]
    stops = {n: (LAT + rng.uniform(-.004, .004), -123.1 + rng.uniform(-.006, .006)) for n in names}
    lines = {}
    for r in range(6):
        path, t = [], 0
        for s in rng.sample(names, rng.randint(3, 6)):
            path.append((s, t))
            t += rng.randint(1, 9)
        lines[f"{r + 1}"] = (path, sorted(rng.sample(range(480, 600), 6)))
    tt = city(lines, stops)
    row = tt.stop_row
    trips = [[(row[s], (start + m) * 60) for s, m in path] for path, starts in lines.values() for start in starts]
    where = {i: stops[n] for n, i in row.items()}
    a, b = row["S0"], row["S1"]

    want = brute_force(trips, where, {a: 480 * 60}, {b: 0}, 120, 3)[-1]
    got = tt.search(DAY, {a: 480 * 60}, {b: 0}, walk_s_per_m=WALK_S_PER_M, change_s=120)
    assert (got[-1][0] if got else None) == want

    # Backwards is the same question with the clock reversed.
    mirror = [[(s, -t) for s, t in reversed(p)] for p in trips]
    want = brute_force(mirror, where, {b: -620 * 60}, {a: 0}, 120, 3)[-1]
    got = tt.search(DAY, {b: 620 * 60}, {a: 0}, backwards=True, walk_s_per_m=WALK_S_PER_M, change_s=120)
    assert (got[-1][0] if got else None) == (None if want is None else -want)

    for _, journey in got:  # and the itinerary itself must be possible
        rides = journey.rides
        assert all(x.depart <= x.arrive for x in rides)
        assert all(y.depart - x.arrive >= 120 for x, y in zip(rides, rides[1:]))


def test_a_bus_that_overtakes_does_not_confuse_the_search():
    slow = [("A", 0), ("B", 30), ("D", 60)]
    fast = [("A", 0), ("B", 3), ("D", 6)]
    tt = city({"1": (slow, [480]), "2": (fast, [485])})
    same_line = city({"1": (slow, [480]), "1x": (fast, [485])})
    for t in (tt, same_line):
        (arrive, _), = t.search(DAY, {t.stop_row["A"]: 480 * 60}, {t.stop_row["D"]: 0}, walk_s_per_m=1)[-1:]
        assert arrive == 491 * 60


def test_late_night_trips_belong_to_the_evening_before():
    tt = city({"8": ([("A", 0), ("D", 20)], [24 * 60 + 30])})  # 24:30, i.e. 12:30 AM the next day
    f = Finder(tt, at(0, 10, DAY + timedelta(days=1)), at(0, 10, DAY + timedelta(days=1)), "normal", None)
    piece = f.earliest(HOME, CAMPUS, f.now_s)[0]
    assert f._at(piece.journey.rides[0].depart).astimezone(VAN) == at(0, 30, DAY + timedelta(days=1))


def test_headsigns_read_like_the_sign_on_the_bus():
    assert tidy_headsign("49 49TH Avenue/To UBC Exchange", "049") == "UBC Exchange"
    assert tidy_headsign("To Waterfront", "Expo Line") == "Waterfront"
    assert tidy_headsign("Metrotown Station", "144") == "Metrotown Station"


# ---------- Comparing ways ----------

def test_transfer_and_direct_are_offered_side_by_side(use):
    use(city(TWO_BUSES | DIRECT))
    out = run(compare(NoLive, ask()))
    ways = {o["via"]: o for o in out["routes"]}
    assert set(ways) == {"10 → 20", "30"}
    assert out["routes"][0]["via"] == "10 → 20"  # leaves much later, so it is worth the transfer
    assert ways["10 → 20"]["transfers"] == 1
    for o in ways.values():
        assert o["status"] == Status.COMFORTABLE and when(o["arrive_at"]) <= at(9, 25)


def test_every_step_joins_up_and_the_change_has_time_to_spare(use):
    use(city(TWO_BUSES))
    o = run(compare(NoLive, ask()))["routes"][0]
    legs = o["legs"]
    assert all(a["end_at"] == b["start_at"] for a, b in zip(legs, legs[1:]))
    first, second = [leg for leg in legs if leg["kind"] == "ride"]
    assert when(second["start_at"]) - when(first["end_at"]) >= timedelta(minutes=3)
    assert when(second["next_at"]) - when(second["start_at"]) == timedelta(minutes=10)


def test_a_transfer_that_saves_little_is_not_recommended(use):
    quick_direct = {"030": ([("A", 0), ("D", 21)], EVERY_10)}
    use(city(TWO_BUSES | quick_direct))
    assert run(compare(NoLive, ask()))["routes"][0]["transfers"] == 0


def test_too_late_for_class_shows_the_soonest_arrival(use):
    use(city(TWO_BUSES))
    o = run(compare(NoLive, ask(now=at(9, 21))))["routes"][0]
    assert o["status"] == Status.LATE and when(o["leave_at"]) >= at(9, 21)


def test_without_a_timetable_the_card_is_simply_unavailable(use):
    use(None)
    assert run(compare(NoLive, ask()))["available"] is False


# ---------- Coffee ----------

def test_coffee_near_campus_and_on_the_way_with_their_cost(use):
    use(city(TWO_BUSES, shops=SHOPS))
    out = run(compare(NoLive, ask(), "starbucks", 10))
    base = out["routes"][0]
    stops = {c["where"]: c for c in out["coffee"]}
    assert stops["near_destination"]["shop"]["street"] == "Campus Rd"
    assert stops["on_the_way"]["shop"]["street"] == "Hub St"
    for c in stops.values():
        o = c["option"]
        cafe = next(leg for leg in o["legs"] if leg["kind"] == "errand")
        assert cafe["minutes"] >= 10
        assert when(o["arrive_at"]) <= at(9, 25)
        earlier = (when(base["leave_at"]) - when(o["leave_at"])).total_seconds() / 60
        assert c["extra_min"] == pytest.approx(earlier, abs=1) and earlier > 0


def test_coffee_search_matches_names_and_any(use):
    use(city(TWO_BUSES, shops=SHOPS))
    names = lambda q: {c["shop"]["name"] for c in run(compare(NoLive, ask(), q))["coffee"]}  # noqa: E731
    assert names("beans") == {"Beans"}
    assert names("coffee") >= {"Starbucks"}
    assert names("no such shop") == set()


def test_coffee_when_there_is_no_time_says_how_late(use):
    use(city(TWO_BUSES, shops=SHOPS))
    out = run(compare(NoLive, ask(now=at(8, 58)), "starbucks", 10))
    assert out["coffee"] and all(c["option"]["status"] == Status.LATE for c in out["coffee"])


# ---------- Live delays ----------

def delayed(seconds):
    class Live:
        name = "live"

        @staticmethod
        async def delay_at(place, route, scheduled):
            return seconds if route == "10" else None
    return Live


def test_a_small_delay_moves_the_first_bus_only(use):
    use(city(TWO_BUSES))
    now = at(8, 20)
    plain = run(compare(NoLive, ask(now=now)))["routes"][0]
    late = run(compare(delayed(120), ask(now=now)))["routes"][0]
    assert when(late["leave_at"]) - when(plain["leave_at"]) == timedelta(minutes=2)
    assert late["arrive_at"] == plain["arrive_at"] and late["realtime"] and late["delay_min"] == 2
    assert late["trip_id"] == plain["trip_id"]  # still the same bus, so a reminder can follow it


def test_a_delay_that_breaks_the_connection_replans_the_rest(use):
    use(city(TWO_BUSES))
    now = at(8, 20)
    plain = run(compare(NoLive, ask(now=now)))["routes"][0]
    late = run(compare(delayed(600), ask(now=now)))["routes"][0]
    assert when(late["arrive_at"]) - when(plain["arrive_at"]) == timedelta(minutes=10)
    first, second = [leg for leg in late["legs"] if leg["kind"] == "ride"]
    assert when(second["start_at"]) > when(first["end_at"])


# ---------- Inside the leave plan ----------

def test_plan_uses_a_transfer_when_no_single_bus_goes_there(use):
    tt = use(city(TWO_BUSES))
    plan = run(trip_service.build_plan(ScheduleTransit(tt), HOME, CAMPUS, at(9, 30), "CPSC 310", now=at(7)))
    rec = plan["recommended"]
    assert plan["transfers"] == rec["transfers"] == 1 and plan["stops_verified"]
    assert plan["board_stop"]["name"] == "Stop A" and plan["alight_stop"]["name"] == "Stop D"
    assert rec["route"] == "10" and rec["trip_id"] in {o["trip_id"] for o in plan["options"]}
    assert when(plan["safer"]["leave_at"]) < when(rec["leave_at"]) < when(plan["if_missed"]["leave_at"])
    assert "then the 20 at" in plan["summary"] and "CPSC 310" in plan["summary"]


def test_exam_mode_keeps_a_backup_that_is_still_on_time(use):
    use(city(TWO_BUSES))
    found = run(transfer_plan(NoLive, ask(buffer_min=1, careful=True), None))
    assert found["if_missed"].arrive_at <= at(9, 30)


def test_a_direct_bus_is_still_planned_the_old_way(use):
    tt = use(city(DIRECT))
    plan = run(trip_service.build_plan(ScheduleTransit(tt), HOME, CAMPUS, at(9, 30), now=at(7)))
    assert plan["transfers"] == 0 and plan["recommended"]["route"] == "30" and plan["stops_verified"]


def test_an_earlier_plan_can_be_checked_again_with_its_own_stops(use):
    tt = use(city(TWO_BUSES))
    first = run(trip_service.build_plan(ScheduleTransit(tt), HOME, CAMPUS, at(9, 30), now=at(7)))
    again = run(trip_service.build_plan(ScheduleTransit(tt), HOME, CAMPUS, at(9, 30), now=at(7, 5),
                                        board_stop=first["board_stop"], alight_stop=first["alight_stop"]))
    assert again["recommended"]["trip_id"] == first["recommended"]["trip_id"]


def test_no_way_at_all_is_a_clear_404(use):
    from fastapi import HTTPException
    tt = use(city({"010": ([("A", 0), ("B", 4)], EVERY_10), "020": TWO_BUSES["020"]}))  # a gap between B and C
    with pytest.raises(HTTPException) as err:
        run(trip_service.build_plan(ScheduleTransit(tt), HOME, CAMPUS, at(9, 30), now=at(7)))
    assert err.value.status_code == 404


# ---------- API and storage ----------

def test_routes_endpoints(client, use, monkeypatch):
    use(None)
    body = {"origin": HOME, "destination": CAMPUS, "coffee": "starbucks"}
    assert client.post("/routes", json=body).status_code == 401
    assert client.post("/demo/routes", json=body).json() == {"available": False, "routes": [], "coffee": None}
    tt = city(TWO_BUSES, shops=SHOPS)
    use(tt)

    async def provider():
        return ScheduleTransit(tt)
    monkeypatch.setattr(main, "demo_transit", provider)
    tomorrow = DAY + timedelta(days=1)
    monkeypatch.setattr(routes_service, "compare", _at_seven(compare))
    data = client.post("/demo/routes", json=body | {"arrive_by": at(9, 30, tomorrow).isoformat()}).json()
    assert data["routes"][0]["via"] == "10 → 20" and data["coffee"]


def _at_seven(real):
    async def wrapped(provider, r, *rest):
        r.now = at(7, day=DAY + timedelta(days=1))
        return await real(provider, r, *rest)
    return wrapped


def test_saved_file_round_trips_and_a_bad_one_is_ignored(tmp_path, monkeypatch):
    tt = city(TWO_BUSES, first=datetime.now(VAN).date() - timedelta(days=1))
    path = tmp_path / "timetable.npz"
    np.savez_compressed(path, **tt.d, meta=np.array(json.dumps(tt.meta)))
    monkeypatch.setattr(routes_service.config, "TIMETABLE_PATH", str(path))
    assert run(routes_service.TimetableStore().get()).stop_name == tt.stop_name
    path.write_bytes(b"not a timetable")
    assert run(routes_service.TimetableStore().get()) is None


def test_live_delay_is_found_by_place_line_and_scheduled_time(monkeypatch):
    from planner import Departure
    from transit_service import TransitService
    due = at(8, 20).astimezone(timezone.utc)

    async def stops(lat, lon, radius_m=600):
        return [{"id": "x", "name": "Other side"}, {"id": "s", "name": "Stop A"}]

    async def deps(stop_id, *a, **k):
        assert stop_id == "s"
        return [Departure("t0", "010", "", due - timedelta(minutes=10), True, 0),
                Departure("t1", "010", "", due + timedelta(minutes=4), True, 4)]
    monkeypatch.setattr(TransitService, "nearby_stops", staticmethod(stops))
    monkeypatch.setattr(TransitService, "departures", staticmethod(deps))
    place = {"name": "Stop A", "lat": LAT, "lon": -123.2}
    assert run(TransitService.delay_at(place, "10", due)) == 240
    assert run(TransitService.delay_at(place, "20", due)) is None
