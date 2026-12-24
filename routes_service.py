"""Ways to get there: trips with transfers, compared side by side, and coffee on the way.

trip_service.py plans around one direct bus, live. This module answers the wider
questions from the timetable (timetable.py): which combinations of buses and
trains also work, and what a coffee stop would cost in time. A live delay on the
first bus is added on top when the provider has one.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

import config
import planner
from planner import Leg, Option, Status, Weather, haversine_m
from timetable import SUBWAY, Journey, Ride, Timetable, Walk
from weather_service import get_weather

logger = logging.getLogger(__name__)

ACCESS_RADIUS_M = 900          # stops considered around the start and the destination
WALK_WHOLE_WAY_M = 1200        # closer than this, walking is a sensible way to do it
CHANGE_SPARE_S = 180           # spare time at every transfer, on top of the walk
EXAM_CHANGE_SPARE_S = 420
MAX_ROUTES = 4
WORTH_SHOWING_MIN = 40         # drop a route that costs this much more than the best one
TRANSFER_COST_MIN = 4.0        # a transfer has to win back this much to be recommended
NEAR_END_M = 900               # a shop this close to an end is "near" it, not "on the way"
LIVE_WINDOW = timedelta(hours=1, minutes=30)


# ---------- The timetable file ----------

class TimetableStore:
    """Loads the timetable once and swaps in a newer one as it is published.

    The app must keep working without it (first deploy, download blocked), so
    get() may return None and callers fall back to direct buses.
    """
    CHECK_EVERY_S = 12 * 3600
    RETRY_EVERY_S = 300

    def __init__(self) -> None:
        self.current: Timetable | None = None
        self._next_check = 0.0
        self._lock = asyncio.Lock()
        self._updating: asyncio.Task | None = None

    async def get(self) -> Timetable | None:
        if time.monotonic() >= self._next_check:
            if self.current is None:
                await self._check()
            elif self._updating is None or self._updating.done():
                self._updating = asyncio.create_task(self._check())  # answer from the one we have meanwhile
        tt = self.current
        return tt if tt and tt.covers(tt.service_day(datetime.now(timezone.utc))) else None

    async def _check(self) -> None:
        async with self._lock:
            if time.monotonic() >= self._next_check:
                ok = await self._refresh()
                self._next_check = time.monotonic() + (self.CHECK_EVERY_S if ok else self.RETRY_EVERY_S)

    async def _refresh(self) -> bool:
        path = Path(config.TIMETABLE_PATH)
        try:
            if config.TIMETABLE_URL:
                async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                    res = await client.get(config.TIMETABLE_URL)
                    res.raise_for_status()
                path.parent.mkdir(parents=True, exist_ok=True)
                part = path.with_suffix(".part")
                part.write_bytes(res.content)
                self.current = await asyncio.to_thread(Timetable.load, part, config.TRANSIT_TZ)
                part.replace(path)  # only after it loaded: a bad download never replaces a good file
                return True
        except Exception as exc:
            logger.warning("Could not download the timetable: %s", exc)
        if self.current is None and path.exists():
            try:
                self.current = await asyncio.to_thread(Timetable.load, path, config.TRANSIT_TZ)
            except Exception as exc:
                logger.warning("Could not read %s: %s", path, exc)
        return not config.TIMETABLE_URL and self.current is not None


store = TimetableStore()


# ---------- Finding trips ----------

@dataclass
class Piece:
    """Part of a trip with its own start and end: a transit journey, or a walk."""
    start: int
    end: int
    journey: Journey | None
    access_m: float = 0.0
    egress_m: float = 0.0
    walk_m: float = 0.0  # when journey is None


@dataclass
class Shop:
    name: str
    street: str
    lat: float
    lon: float

    def place(self) -> dict:
        return {"name": self.name, "lat": self.lat, "lon": self.lon}


class Finder:
    """All searches for one request. Plain synchronous code, run in a worker thread."""

    def __init__(self, tt: Timetable, now: datetime, when: datetime, pace: str, weather: Weather | None,
                 careful: bool = False):
        self.tt, self.now, self.day = tt, now, tt.service_day(when)
        self.pace, self.weather = pace, weather
        self.s_per_m = planner.walk_minutes(1.0, pace, weather) * 60
        self.change_s = EXAM_CHANGE_SPARE_S if careful else CHANGE_SPARE_S
        self.now_s = tt.seconds(now, self.day)

    def _stops(self, p: dict) -> dict[int, float]:
        near = {s: m for s, m in self.tt.stop_grid.near(p["lat"], p["lon"], ACCESS_RADIUS_M) if self.tt.served[s]}
        return near or {s: m for s, m in self.tt.stop_grid.near(p["lat"], p["lon"], 2 * ACCESS_RADIUS_M)
                        if self.tt.served[s]}

    def _search(self, start, goal, backwards=False, **kw):
        return self.tt.search(self.day, start, goal, backwards=backwards, walk_s_per_m=self.s_per_m,
                              change_s=self.change_s, **kw)

    # The margin before boarding is part of getting to the stop.
    def _to_stop(self, metres: float) -> int:
        return math.ceil(metres * self.s_per_m + planner.STOP_MARGIN_MIN * 60)

    def _from_stop(self, metres: float) -> int:
        return math.ceil(metres * self.s_per_m)

    def _backward(self, o, d, deadline: int, avoid, max_rides: int) -> list[Piece]:
        near_o, near_d = self._stops(o), self._stops(d)
        found = self._search({s: deadline - self._from_stop(m) for s, m in near_d.items()},
                             {s: self._to_stop(m) for s, m in near_o.items()},
                             backwards=True, avoid=avoid, max_rides=max_rides)
        return [self._piece(j, near_o, near_d) for _, j in found]

    def _forward(self, o, d, start: int, avoid, max_rides: int) -> list[Piece]:
        near_o, near_d = self._stops(o), self._stops(d)
        found = self._search({s: start + self._to_stop(m) for s, m in near_o.items()},
                             {s: self._from_stop(m) for s, m in near_d.items()}, avoid=avoid, max_rides=max_rides)
        return [self._piece(j, near_o, near_d) for _, j in found]

    # Each direction leaves something loose: searching backwards may ride past the closer stop,
    # searching forwards may leave long before it needs to. A second pass the other way tightens it.

    def latest(self, o: dict, d: dict, deadline: int, avoid=frozenset(), max_rides: int = 3) -> list[Piece]:
        """Leave as late as possible and be at d by the deadline: one trip per number of rides."""
        out = []
        for piece in self._backward(o, d, deadline, avoid, max_rides):
            sooner = self._forward(o, d, piece.start, avoid, len(piece.journey.rides))
            out.append(sooner[-1] if sooner and sooner[-1].end < piece.end else piece)
        return out

    def earliest(self, o: dict, d: dict, start: int, avoid=frozenset(), max_rides: int = 3) -> list[Piece]:
        """Leave at or after `start` and arrive as early as possible, without leaving earlier than needed."""
        out = []
        for piece in self._forward(o, d, start, avoid, max_rides):
            later = self._backward(o, d, piece.end, avoid, len(piece.journey.rides))
            out.append(later[-1] if later and later[-1].start > piece.start else piece)
        return out

    def _piece(self, j: Journey, near_o: dict, near_d: dict) -> Piece:
        a, b = near_o[j.first_stop], near_d[j.last_stop]
        return Piece(j.rides[0].depart - self._to_stop(a), j.rides[-1].arrive + self._from_stop(b), j, a, b)

    def on_foot(self, o: dict, d: dict, *, start: int | None = None, end: int | None = None) -> Piece | None:
        metres = haversine_m(o["lat"], o["lon"], d["lat"], d["lon"])
        if metres > WALK_WHOLE_WAY_M:
            return None
        seconds = self._from_stop(metres)
        begin = start if start is not None else end - seconds
        return Piece(begin, begin + seconds, None, walk_m=metres)

    @staticmethod
    def cost(piece: Piece, by_arrival: bool) -> float:
        """Lower is better: time lost, plus a penalty per transfer and a little for walking."""
        rides = piece.journey.rides if piece.journey else []
        clock = piece.end if by_arrival else -piece.start
        return clock / 60 + TRANSFER_COST_MIN * max(0, len(rides) - 1)

    def best(self, o: dict, d: dict, *, deadline: int | None = None, start: int | None = None) -> Piece | None:
        options = self.latest(o, d, deadline) if start is None else self.earliest(o, d, start)
        foot = self.on_foot(o, d, start=start, end=deadline)
        if foot:
            options.append(foot)
        return min(options, key=lambda p: self.cost(p, start is not None), default=None)

    def alternatives(self, o: dict, d: dict, *, deadline: int | None = None, start: int | None = None) -> list[Piece]:
        """Genuinely different ways, not the same buses ten minutes apart.

        Search once, then search again without each line the best answers used.
        """
        def run(avoid):
            return self.latest(o, d, deadline, avoid) if start is None else self.earliest(o, d, start, avoid)

        by_lines: dict[tuple, Piece] = {}
        foot = self.on_foot(o, d, start=start, end=deadline)
        if foot:
            by_lines[()] = foot
        todo, tried = [frozenset()], set()
        while todo and len(tried) < 6:
            avoid = todo.pop(0)
            if avoid in tried:
                continue
            tried.add(avoid)
            for piece in run(avoid):
                lines = tuple(r.route for r in piece.journey.rides)
                if lines not in by_lines:
                    by_lines[lines] = piece
                    todo += [avoid | {self._raw_name(name)} for name in lines]
        ranked = sorted(by_lines.values(), key=lambda p: self.cost(p, start is not None))
        if not ranked:
            return []
        limit = self.cost(ranked[0], start is not None) + WORTH_SHOWING_MIN
        return [p for p in ranked if self.cost(p, start is not None) <= limit][:MAX_ROUTES]

    def _raw_name(self, shown: str) -> str:
        return next((n for n in self.tt.route_name if (n.lstrip("0") or n) == shown), shown)

    # ---------- Turning a found trip into what the app shows ----------

    def _at(self, s: int) -> datetime:
        return self.tt.clock(s, self.day).astimezone(timezone.utc)

    def stop(self, i: int) -> dict:
        return {"name": self.tt.stop_name[i], "lat": self.tt.stop_lat[i], "lon": self.tt.stop_lon[i]}

    def legs(self, piece: Piece, o: dict, d: dict) -> list[Leg]:
        here = {"name": o.get("label") or "Start", "lat": o["lat"], "lon": o["lon"]}
        there = {"name": d.get("label") or "Destination", "lat": d["lat"], "lon": d["lon"]}

        def leg(kind, a, b, label, **kw):
            return Leg(kind, round((b - a) / 60, 1), label, self._at(a), self._at(b), **kw)

        if piece.journey is None:
            return [leg("walk", piece.start, piece.end, f"Walk to {there['name']}", from_place=here, to_place=there)]
        out: list[Leg] = []
        clock, place, walk_m = piece.start, here, piece.access_m
        for part in piece.journey.parts:
            if isinstance(part, Walk):
                walk_m = part.metres
                continue
            board, alight = self.stop(part.board), self.stop(part.alight)
            walked = clock + self._from_stop(walk_m)
            if walk_m:
                out.append(leg("walk", clock, walked, f"Walk to {board['name']}", from_place=place, to_place=board))
            following = self.tt.next_same_ride(part, self.day)
            out.append(leg("wait", walked, part.depart, f"Wait at {board['name']}", from_place=board, to_place=board))
            out.append(leg("ride", part.depart, part.arrive, f"Ride the {part.route}", route=part.route,
                           headsign=part.headsign, from_place=board, to_place=alight,
                           next_at=self._at(following.depart) if following else None))
            clock, place, walk_m = part.arrive, alight, 0.0
        out.append(leg("walk", clock, piece.end, f"Walk to {there['name']}", from_place=place, to_place=there))
        return out

    def option(self, legs: list[Leg], arrive_by: datetime | None, buffer_min: float) -> Option:
        return summarise_legs(legs, self.now, arrive_by, buffer_min)


def summarise_legs(legs: list[Leg], now: datetime, arrive_by: datetime | None, buffer_min: float,
                   realtime: bool = False, delay_min: int = 0) -> Option:
    """Build an Option from its steps. The first vehicle gives it its identity (trip_id, route)."""
    rides = [leg for leg in legs if leg.kind == "ride"]
    leave_at = legs[0].start_at.replace(second=0, microsecond=0)
    arrive_at = legs[-1].end_at
    if arrive_at.second or arrive_at.microsecond:
        arrive_at = arrive_at.replace(second=0, microsecond=0) + timedelta(minutes=1)
    status, slack = planner.rate(leave_at, arrive_at, now, arrive_by, buffer_min)
    first = rides[0] if rides else None
    scheduled = first.start_at - timedelta(minutes=delay_min) if first else leave_at
    return Option(
        # Built from the timetable, not a row number, so it survives a weekly timetable update.
        trip_id=(f"tt-{first.route}-{first.from_place['name']}-{scheduled:%Y%m%d%H%M}" if first
                 else f"walk-{leave_at:%Y%m%d%H%M}"),
        route=first.route if first else "Walk", headsign=(first.headsign or "") if first else "",
        leave_at=leave_at, depart_at=first.start_at if first else leave_at, arrive_at=arrive_at,
        slack_min=None if slack is None else round(slack, 1), status=status,
        realtime=realtime, delay_min=delay_min,
        ride_min=round(sum(leg.minutes for leg in rides), 1), ride_estimated=False, legs=legs,
        transfers=max(0, len(rides) - 1), via=" → ".join(leg.route for leg in rides) or "Walk",
        walk_min=round(sum(leg.minutes for leg in legs if leg.kind == "walk"), 1),
    )


# ---------- Coffee ----------

def matching_shops(tt: Timetable, query: str) -> list[int]:
    words = query.lower().split()
    if not words or words == ["coffee"]:
        return list(range(len(tt.shop_name)))
    return [i for i, name in enumerate(tt.shop_name) if all(w in name.lower() for w in words)]


def coffee_options(f: Finder, o: dict, d: dict, base: Piece, query: str, stay_min: int,
                   arrive_by: datetime | None, buffer_min: float, deadline: int | None, start: int) -> list[dict]:
    """The best shop near the destination, near the start and on the way, each with its real cost.

    With hundreds of shops, planning each one would be slow. Two searches rank
    them all: how early you can be at every stop, and how late you can leave every
    stop. The shops with the most time between the two get an exact plan.
    """
    tt, stay = f.tt, stay_min * 60
    end = deadline if deadline is not None else base.end + 90 * 60
    begin = max(start, base.start - 60 * 60) if deadline is not None else start
    near_o, near_d = f._stops(o), f._stops(d)
    reach = f._search({s: begin + f._to_stop(m) for s, m in near_o.items()}, {}, everywhere=True)
    leave = f._search({s: end - f._from_stop(m) for s, m in near_d.items()}, {}, backwards=True, everywhere=True)

    ranked: dict[str, list[tuple[float, int]]] = {"near_destination": [], "near_start": [], "on_the_way": []}
    for i in matching_shops(tt, query):
        lat, lon = tt.shop_grid.lat[i], tt.shop_grid.lon[i]
        from_o = haversine_m(o["lat"], o["lon"], lat, lon)
        to_d = haversine_m(lat, lon, d["lat"], d["lon"])
        stops = tt.stop_grid.near(lat, lon, 400)
        there = [reach[s] + m * f.s_per_m for s, m in stops if s in reach]
        away = [leave[s] - f._to_stop(m) for s, m in stops if s in leave]
        if from_o <= WALK_WHOLE_WAY_M:
            there.append(begin + from_o * f.s_per_m)
        if to_d <= WALK_WHOLE_WAY_M:
            away.append(end - to_d * f.s_per_m)
        if not there or not away:
            continue
        where = "near_destination" if to_d <= NEAR_END_M else "near_start" if from_o <= NEAR_END_M else "on_the_way"
        ranked[where].append((max(away) - min(there), i))

    results = []
    for where, keep, consider in (("near_destination", 1, 3), ("on_the_way", 2, 5), ("near_start", 1, 2)):
        planned = []
        for _, i in sorted(ranked[where], reverse=True)[:consider]:
            shop = Shop(tt.shop_name[i], tt.shop_street[i], tt.shop_grid.lat[i], tt.shop_grid.lon[i])
            spot = {"label": shop.name, "lat": shop.lat, "lon": shop.lon}
            if deadline is not None:
                second = f.best(spot, d, deadline=deadline)
                first = second and f.best(o, spot, deadline=second.start - stay)
            else:
                first = f.best(o, spot, start=start)
                second = first and f.best(spot, d, start=first.end + stay)
            if not first or not second:
                continue
            inside = Leg("errand", round((second.start - first.end) / 60, 1), f"Coffee at {shop.name}",
                         f._at(first.end), f._at(second.start), from_place=shop.place(), to_place=shop.place())
            option = f.option([*f.legs(first, o, spot), inside, *f.legs(second, spot, d)], arrive_by, buffer_min)
            extra = (base.start - first.start if deadline is not None else second.end - base.end) / 60
            planned.append({"where": where, "shop": {"name": shop.name, "street": shop.street, "lat": shop.lat,
                                                     "lon": shop.lon},
                            "extra_min": max(0, round(extra)), "option": option})
        planned.sort(key=lambda r: r["extra_min"] + TRANSFER_COST_MIN * r["option"].transfers)
        results += planned[:keep]
    return results


# ---------- Live delays ----------

async def with_live_first_bus(provider, option: Option, finder: Finder, dest: dict,
                              arrive_by: datetime | None, buffer_min: float) -> Option:
    """Shift a trip by the live delay of its first bus, and re-plan the rest if that breaks a connection."""
    i = next((i for i, leg in enumerate(option.legs) if leg.kind == "ride"), None)
    lookup = getattr(provider, "delay_at", None)
    if i is None or lookup is None or option.depart_at - finder.now > LIVE_WINDOW:
        return option
    ride = option.legs[i]
    delay = await lookup(ride.from_place, ride.route, ride.start_at)
    if delay is None:
        return option
    late = timedelta(seconds=delay)

    def moved(leg: Leg) -> Leg:
        return replace(leg, start_at=leg.start_at + late, end_at=leg.end_at + late)

    legs = [moved(leg) for leg in option.legs[:i + 1]]
    rest = option.legs[i + 1:]
    # Time after the first bus that can absorb a delay: waiting for the next one, or sitting in the café.
    j = next((j for j, leg in enumerate(rest) if leg.kind in ("wait", "errand")), None)
    if j is None:
        legs += [moved(leg) for leg in rest]
    else:
        slack = replace(rest[j], start_at=rest[j].start_at + late)
        spare = (slack.end_at - slack.start_at).total_seconds()
        cafe = rest[j].kind == "errand"
        needed = max(180, rest[j].minutes * 60 - 180) if cafe else 60
        if spare < needed:
            # From where the delay strands you: the stop you get off at, or the café once you have your coffee.
            if cafe:
                legs += [moved(leg) for leg in rest[:j]]
                stay = timedelta(seconds=needed)
                legs.append(replace(slack, end_at=slack.start_at + stay, minutes=round(needed / 60, 1)))
            place = slack.from_place if cafe else ride.to_place
            off = {"label": place["name"], "lat": place["lat"], "lon": place["lon"]}
            again = await asyncio.to_thread(
                finder.best, off, dest, start=finder.tt.seconds(legs[-1].end_at, finder.day) + 60)
            if again is None:
                return option
            legs += finder.legs(again, off, dest)
        else:
            legs += [*(moved(leg) for leg in rest[:j]),
                     replace(slack, minutes=round(max(0.0, spare) / 60, 1)), *rest[j + 1:]]
    return summarise_legs(legs, finder.now, arrive_by, buffer_min, realtime=True, delay_min=round(delay / 60))


# ---------- What the API calls ----------

@dataclass
class Request:
    origin: dict
    dest: dict
    arrive_by: datetime | None
    depart_after: datetime | None
    buffer_min: float
    pace: str
    now: datetime
    careful: bool = False


def _plan(tt: Timetable, r: Request, weather: Weather | None):
    """(finder, routes best first, base piece, deadline or None, earliest start)."""
    f = Finder(tt, r.now, r.arrive_by or r.depart_after or r.now, r.pace, weather, r.careful)
    start = max(f.now_s, tt.seconds(r.depart_after, f.day) if r.depart_after else f.now_s)
    pieces, deadline = [], None
    if r.arrive_by:
        target = tt.seconds(r.arrive_by, f.day)
        # First with the full buffer, then without it, then simply as soon as possible.
        for deadline in (target - int(r.buffer_min * 60), target):
            pieces = [p for p in f.alternatives(r.origin, r.dest, deadline=deadline) if p.start >= start // 60 * 60]
            if pieces:
                break
        else:
            deadline = None
    if not pieces:
        pieces = f.alternatives(r.origin, r.dest, start=start)
    return f, pieces, deadline, start


async def compare(provider, r: Request, coffee: str | None = None, stay_min: int = 10) -> dict:
    """Every sensible way to make this trip, and optionally with a coffee stop."""
    tt = await store.get()
    if tt is None or not tt.covers(tt.service_day(r.arrive_by or r.depart_after or r.now)):
        return {"available": False, "routes": [], "coffee": None}
    weather = await get_weather(r.origin["lat"], r.origin["lon"])
    f, pieces, deadline, start = await asyncio.to_thread(_plan, tt, r, weather)
    routes = [f.option(f.legs(p, r.origin, r.dest), r.arrive_by, r.buffer_min) for p in pieces]
    routes = list(await asyncio.gather(
        *(with_live_first_bus(provider, o, f, r.dest, r.arrive_by, r.buffer_min) for o in routes[:2]))) + routes[2:]

    found = None
    if coffee is not None and pieces:
        args = (f, r.origin, r.dest, pieces[0], coffee, stay_min, r.arrive_by, r.buffer_min)
        found = await asyncio.to_thread(coffee_options, *args, deadline, start)
        in_time = [c for c in found if c["option"].status != Status.MISSED]
        if not in_time and deadline is not None:  # too late for coffee and class: show how late it would be
            found = await asyncio.to_thread(coffee_options, *args, None, start)
            in_time = [c for c in found if c["option"].status != Status.MISSED]
        for c in in_time:
            c["option"] = planner.serialize(
                await with_live_first_bus(provider, c["option"], f, r.dest, r.arrive_by, r.buffer_min))
        found = in_time
    return {"available": True, "routes": [planner.serialize(o) for o in routes], "coffee": found,
            "timetable_built": tt.meta["built_at"]}


async def transfer_plan(provider, r: Request, weather: Weather | None) -> dict | None:
    """For places no single bus connects: the recommended trip, a safer earlier one and
    what happens if you miss it, in the same roles planner.choose() gives direct buses."""
    tt = await store.get()
    if tt is None or not tt.covers(tt.service_day(r.arrive_by or r.depart_after or r.now)):
        return None

    def work():
        f, pieces, _, start = _plan(tt, r, weather)
        if not pieces:
            return None
        pick = pieces[0]
        cheapest = lambda ps, arrival: min(ps, key=lambda p: f.cost(p, arrival), default=None)  # noqa: E731

        def after(p):
            return cheapest(f.earliest(r.origin, r.dest, p.start + 120), True)

        def before(p):
            earlier = [q for q in f.latest(r.origin, r.dest, p.end - 60) if start // 60 * 60 <= q.start < p.start]
            return cheapest(earlier, False)

        target = tt.seconds(r.arrive_by, f.day) if r.arrive_by else None
        missed, safer = after(pick), before(pick) if target else None
        if r.careful and target:  # exam mode: missing the first bus must still get you there
            for _ in range(3):
                if (missed and missed.end <= target) or safer is None:
                    break
                pick, missed, safer = safer, pick, before(safer)
        ways = [p for p in pieces if p.journey != pick.journey]
        return f, *(p and f.option(f.legs(p, r.origin, r.dest), r.arrive_by, r.buffer_min)
                    for p in (pick, safer, missed)), \
            [f.option(f.legs(p, r.origin, r.dest), r.arrive_by, r.buffer_min) for p in ways]

    result = await asyncio.to_thread(work)
    if result is None:
        return None
    f, pick, safer, missed, others = result
    pick = await with_live_first_bus(provider, pick, f, r.dest, r.arrive_by, r.buffer_min)
    unique = {o.trip_id: o for o in (*others, missed, safer, pick) if o}
    return {"recommended": pick, "safer": safer, "if_missed": missed,
            "options": sorted(unique.values(), key=lambda o: o.depart_at)}
