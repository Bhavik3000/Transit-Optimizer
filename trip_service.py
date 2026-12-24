"""Turns "from here, to there, by this time" into a ranked leave plan.

Steps: pick a boarding and alighting stop (or use the student's pinned ones),
read departures at both, match the same trip at both stops to get the real ride
time, then hand everything to the planner.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException

import config
import planner
import routes_service
from planner import Departure, haversine_m
from weather_service import get_weather

SEARCH_RADIUS_M = 800
MAX_STOPS_TO_READ = 6  # per end; each is one departures call, cached
MAX_HORIZON_S = 8 * 3600
FAR_AHEAD_S = 3 * 3600  # beyond this, plan from the schedule around the target time
DAY_PLAN_LIMIT_S = 36 * 3600
WALK_ONLY_M = 1200  # closer than this, walking beats waiting for a bus


TIMETABLE_STOP = "tt-"
NO_DIRECT_BUS = "No single bus connects these two places, and no trip with transfers was found."


def _common_routes(a: dict, b: dict) -> set[str]:
    return set(a.get("routes") or []) & set(b.get("routes") or [])


def match_trips(board: list[Departure], alight: list[Departure]) -> list[Departure]:
    """Keep buses that also reach the alighting stop later, with their arrival time there."""
    arrivals = {d.trip_id: d.depart_at for d in alight}
    matched = []
    for d in board:
        at = arrivals.get(d.trip_id)
        if at and at > d.depart_at:
            # Copy: departures are shared through the cache.
            matched.append(replace(d, arrive_stop_at=at))
    return matched


async def suggest_stops(provider, origin: dict, dest: dict, pace: str = "normal",
                        board: dict | None = None, alight: dict | None = None,
                        start_at: datetime | None = None) -> dict:
    """Choose the stop pair that minimises walking among pairs that a bus actually connects.

    A stop the student pinned (board or alight) is kept fixed and only the other end is chosen.
    """
    near_o, near_d = await asyncio.gather(
        provider.nearby_stops(origin["lat"], origin["lon"], SEARCH_RADIUS_M),
        provider.nearby_stops(dest["lat"], dest["lon"], SEARCH_RADIUS_M),
    )
    candidates = near_o[:8]
    if board:
        near_o = [{**board, "distance_m": round(haversine_m(origin["lat"], origin["lon"], board["lat"], board["lon"]))}]
    if alight:
        near_d = [{**alight, "distance_m": round(haversine_m(dest["lat"], dest["lon"], alight["lat"], alight["lon"]))}]
    if not near_o:
        raise HTTPException(404, "No bus stops within a 10 minute walk of your starting point.")
    if not near_d:
        raise HTTPException(404, "No bus stops within a 10 minute walk of your destination.")

    pairs = [
        (o, d) for o in near_o[:8] for d in near_d[:8]
        if _common_routes(o, d) and o["id"] != d["id"]
    ]
    if not pairs:
        raise HTTPException(404, NO_DIRECT_BUS)
    pairs.sort(key=lambda p: p[0]["distance_m"] + p[1]["distance_m"])

    # Stops on either side of a street serve opposite directions, and a big
    # exchange like UBC has many bays of which only one may see a given route.
    # The only reliable test is whether the same trip calls at both stops, in
    # order. Read each candidate stop once (in parallel, cached), then test
    # every pair in memory, nearest walk first.
    origins = list({o["id"]: o for o, _ in pairs}.values())[:MAX_STOPS_TO_READ]
    dests = list({d["id"]: d for _, d in pairs}.values())[:MAX_STOPS_TO_READ]
    reads = await asyncio.gather(
        *(provider.departures(o["id"], 7200, start_at=start_at) for o in origins),
        *(provider.departures(d["id"], 10800, which="arrival", start_at=start_at) for d in dests),
        return_exceptions=True,
    )
    reads = [[] if isinstance(r, BaseException) else r for r in reads]
    leaving = {o["id"]: r for o, r in zip(origins, reads)}
    arriving = {d["id"]: r for d, r in zip(dests, reads[len(origins):])}
    for o, d in pairs:
        if o["id"] in leaving and d["id"] in arriving and match_trips(leaving[o["id"]], arriving[d["id"]]):
            return {"board": o, "alight": d, "verified": True, "candidates": candidates}
    # Nothing matched: offer each nearby boarding stop (its shortest-walk pair).
    first: dict[str, tuple[dict, dict]] = {}
    for o, d in pairs:
        first.setdefault(o["id"], (o, d))
    o, d = pairs[0]
    return {"board": o, "alight": d, "verified": False, "candidates": candidates,
            "choices": await _direction_choices(provider, list(first.values()), start_at)}


async def _direction_choices(provider, pairs: list[tuple[dict, dict]], start_at) -> list[dict]:
    """When no trip could be matched, offer the nearby boarding stops with where their buses head.

    The student can tell "049 toward UBC" from "049 toward Metrotown" at a glance.
    """
    pairs = pairs[:4]
    deps = await asyncio.gather(*(provider.departures(o["id"], 7200, start_at=start_at) for o, _ in pairs),
                                return_exceptions=True)
    out = []
    for (o, d), ds in zip(pairs, deps):
        common = _common_routes(o, d)
        heads: list[str] = []
        if not isinstance(ds, BaseException):
            for dep in ds:
                label = f"{dep.route} toward {dep.headsign}" if dep.headsign else dep.route
                if dep.route in common and label not in heads:
                    heads.append(label)
        out.append({"stop": {k: o[k] for k in ("id", "name", "lat", "lon", "routes") if k in o},
                    "distance_m": o.get("distance_m"), "heading": heads[:2]})
    return out if len(out) > 1 else []


async def build_plan(
    provider,
    origin: dict,
    dest: dict,
    arrive_by: datetime | None,
    target_label: str | None = None,
    board_stop: dict | None = None,
    alight_stop: dict | None = None,
    buffer_min: float = 5.0,
    pace: str = "normal",
    now: datetime | None = None,
    tz: str | None = None,
    depart_after: datetime | None = None,
    robust: bool = False,
) -> dict:
    now = now or datetime.now(timezone.utc)
    zone = ZoneInfo(tz or config.LOCAL_TZ)

    # Which window of buses matters. Normally "from now". When the target is
    # hours away (tonight, planning tomorrow's 9 AM class) only the buses
    # around that time are fetched; those are schedule times, not live ones.
    anchor = arrive_by or (depart_after + timedelta(minutes=60) if depart_after else None)
    start_at = None
    horizon = 7200
    if anchor:
        lead = (anchor - now).total_seconds()
        if lead > FAR_AHEAD_S:
            start_at = (arrive_by - timedelta(minutes=150)) if arrive_by else (depart_after - timedelta(minutes=10))
            horizon = 4 * 3600
        else:
            horizon = int(min(MAX_HORIZON_S, max(7200, lead + 1800)))

    verified = None
    candidates: list[dict] = []
    choices: list[dict] = []
    # Stops read off a timetable trip have no Transitland id to look up. If a caller hands them
    # back (a re-check of an earlier plan), choose the stops again.
    if any(s and s["id"].startswith(TIMETABLE_STOP) for s in (board_stop, alight_stop)):
        board_stop = alight_stop = None
    pinned = board_stop is not None

    async def with_transfers() -> dict | None:
        weather = await get_weather(origin["lat"], origin["lon"])
        found = await routes_service.transfer_plan(provider, routes_service.Request(
            origin, dest, arrive_by, depart_after, buffer_min, pace, now, robust), weather)
        return found and _describe(
            provider, origin, dest, now, zone, weather, found["options"], found, arrive_by, target_label,
            buffer_min, depart_after, robust, start_at is not None)

    if board_stop and alight_stop and not _common_routes(board_stop, alight_stop):
        # Both ends are pinned to stops that no single line shares.
        if (board_stop.get("routes") and alight_stop.get("routes")) and (plan := await with_transfers()):
            return plan
    if not board_stop or not alight_stop:
        try:
            pick = await suggest_stops(provider, origin, dest, pace, board_stop, alight_stop, start_at)
        except HTTPException:
            if plan := await with_transfers():
                return plan
            raise
        # The timetable knows directions for sure, so it also settles a stop we could not confirm.
        if not pick["verified"] and not pinned and (plan := await with_transfers()):
            return plan
        board_stop, alight_stop = pick["board"], pick["alight"]
        verified = pick["verified"]
        candidates = pick["candidates"]
        choices = pick.get("choices") or []

    weather_task = asyncio.create_task(get_weather(origin["lat"], origin["lon"]))
    board, alight = await asyncio.gather(
        provider.departures(board_stop["id"], horizon, start_at=start_at),
        provider.departures(alight_stop["id"], horizon + 3600, which="arrival", start_at=start_at),
    )
    weather = await weather_task

    matched = match_trips(board, alight)
    if matched:
        deps = matched
    else:
        common = _common_routes(board_stop, alight_stop)
        deps = [replace(d, arrive_stop_at=None) for d in board if not common or d.route in common]

    walk_to = planner.walk_minutes(
        haversine_m(origin["lat"], origin["lon"], board_stop["lat"], board_stop["lon"]), pace, weather)
    walk_from = planner.walk_minutes(
        haversine_m(alight_stop["lat"], alight_stop["lon"], dest["lat"], dest["lon"]), pace, weather)
    fallback_ride = planner.estimated_ride_minutes(
        haversine_m(board_stop["lat"], board_stop["lon"], alight_stop["lat"], alight_stop["lon"]))

    options = planner.build_options(
        deps, now, walk_to, walk_from, fallback_ride,
        arrive_by=arrive_by, buffer_min=buffer_min, stop_name=board_stop["name"],
    )
    picks = planner.choose(options, arrive_by, depart_after=depart_after, robust=robust)
    rec = picks["recommended"]

    # Show the most recent missed bus ("you just missed one") and a window of
    # buses around the recommendation, so the list stays short.
    missed = [o for o in options if o.status == planner.Status.MISSED][-1:]
    ahead = [o for o in options if o.status != planner.Status.MISSED]
    i = ahead.index(rec) if rec in ahead else 0
    start = max(0, min(i - 3, len(ahead) - 6))
    return _describe(
        provider, origin, dest, now, zone, weather, missed + ahead[start:start + 6], picks, arrive_by, target_label,
        buffer_min, depart_after, robust, start_at is not None,
        board_stop=board_stop, alight_stop=alight_stop,
        verified=verified if verified is not None else bool(matched), candidates=candidates, choices=choices,
        walk_to=walk_to, walk_from=walk_from)


def _describe(provider, origin, dest, now, zone, weather, options, picks, arrive_by, target_label, buffer_min,
              depart_after, robust, ahead, *, board_stop=None, alight_stop=None, verified=True, candidates=(),
              choices=(), walk_to=None, walk_from=None) -> dict:
    """The plan as the API returns it. For a trip found in the timetable, the stops are read from its steps."""
    rec = picks["recommended"]
    if board_stop is None:
        rides = [leg for leg in rec.legs if leg.kind == "ride"]
        first, last = (rides[0].from_place, rides[-1].to_place) if rides else (rec.legs[0].from_place, rec.legs[-1].to_place)
        board_stop = {"id": f"{TIMETABLE_STOP}{first['name']}", **first, "routes": [rec.route]}
        alight_stop = {"id": f"{TIMETABLE_STOP}{last['name']}", **last, "routes": [rides[-1].route] if rides else []}
        walk_to = rec.legs[0].minutes if rec.legs[0].kind == "walk" else 0.0
        walk_from = rec.legs[-1].minutes if rides and rec.legs[-1].kind == "walk" else 0.0

    today = now.astimezone(zone).date()
    named_days: set = set()

    def fmt(dt: datetime) -> str:
        """Clock time; the day ("tomorrow") is named only the first time it comes up."""
        local = dt.astimezone(zone)
        clock = local.strftime("%-I:%M %p")
        days = (local.date() - today).days
        if days == 0 or local.date() in named_days:
            return clock
        named_days.add(local.date())
        return f"{clock} tomorrow" if days == 1 else f"{clock} {local.strftime('%A')}"

    return {
        "generated_at": now.isoformat(),
        "source": provider.name,
        "origin": origin,
        "destination": dest,
        "board_stop": board_stop,
        "alight_stop": alight_stop,
        "stops_verified": verified,
        "transfers": rec.transfers if rec else 0,
        "stop_candidates": list(candidates),
        # Non-empty only when the direction couldn't be confirmed: the app asks before planning on it.
        "stop_choices": list(choices),
        "walk_to_stop_min": round(walk_to, 1),
        "walk_from_stop_min": round(walk_from, 1),
        "buffer_min": buffer_min,
        "arrive_by": arrive_by.isoformat() if arrive_by else None,
        "depart_after": depart_after.isoformat() if depart_after else None,
        "exam_mode": robust,
        "target_label": target_label,
        "weather": asdict(weather) if weather else None,
        "options": [planner.serialize(o) for o in options],
        "recommended": planner.serialize(rec),
        "safer": planner.serialize(picks["safer"]),
        "if_missed": planner.serialize(picks["if_missed"]),
        "summary": planner.summarize(rec, picks["if_missed"], arrive_by, target_label, fmt),
        "tips": [tip for tip in (["Exam mode: this bus has an on-time bus right behind it, so one miss won't make you late."]
                 if robust and rec and rec.status == planner.Status.COMFORTABLE else []) + planner.nudges(weather, rec, walk_to)
                 if not (ahead and tip.startswith("No live tracking"))],
        "realtime": any(o.realtime for o in options),
        "ahead": ahead,
    }


async def plan_day(provider, legs: list[dict], buffer_min: float = 5.0, pace: str = "normal",
                   tz: str | None = None, now: datetime | None = None) -> list[dict]:
    """Plan a chain of trips: class, then the library, then home.

    Each leg is {origin, destination, arrive_by?, depart_after?, label?}.
    A short leg (under ~15 min on foot) is a walk, not a bus. A leg too far in
    the future for live data says so instead of guessing.
    """
    now = now or datetime.now(timezone.utc)
    out = []
    for leg in legs:
        o, d = leg["origin"], leg["destination"]
        arrive_by, depart_after = leg.get("arrive_by"), leg.get("depart_after")
        base = {"label": leg.get("label"), "origin": o, "destination": d,
                "arrive_by": arrive_by.isoformat() if arrive_by else None,
                "depart_after": depart_after.isoformat() if depart_after else None}
        dist = haversine_m(o["lat"], o["lon"], d["lat"], d["lon"])
        if dist <= WALK_ONLY_M:
            minutes = planner.walk_minutes(dist, pace)
            start = depart_after or ((arrive_by - timedelta(minutes=minutes + buffer_min)) if arrive_by else now)
            start = max(start, now) if not depart_after else start
            out.append({**base, "mode": "walk", "walk_min": round(minutes, 1),
                        "leave_at": start.isoformat(),
                        "arrive_at": (start + timedelta(minutes=minutes)).isoformat()})
            continue
        anchor = arrive_by or depart_after or now
        if (anchor - now).total_seconds() > DAY_PLAN_LIMIT_S:
            out.append({**base, "mode": "later",
                        "message": "Live times for this trip appear closer to the time."})
            continue
        try:
            plan = await build_plan(provider, o, d, arrive_by, leg.get("label"), buffer_min=buffer_min,
                                    pace=pace, now=now, tz=tz, depart_after=depart_after)
            out.append({**base, "mode": "bus", "plan": plan})
        except HTTPException as exc:
            out.append({**base, "mode": "error", "message": exc.detail})
    return out
