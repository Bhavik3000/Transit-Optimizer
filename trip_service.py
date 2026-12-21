"""Turns "from here, to there, by this time" into a ranked leave plan.

Steps: pick a boarding and alighting stop (or use the student's pinned ones),
read departures at both, match the same trip at both stops to get the real ride
time, then hand everything to the planner.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException

import config
import planner
from planner import Departure, haversine_m
from weather_service import get_weather

SEARCH_RADIUS_M = 800
MAX_PAIRS_TO_PROBE = 4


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
                        board: dict | None = None, alight: dict | None = None) -> dict:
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
        raise HTTPException(404, "No single bus connects stops near these two places yet. "
                                 "Transfers are on the roadmap.")
    pairs.sort(key=lambda p: p[0]["distance_m"] + p[1]["distance_m"])

    # Stops on either side of a street serve opposite directions. The only
    # reliable test is whether the same trip calls at both, in the right order.
    for o, d in pairs[:MAX_PAIRS_TO_PROBE]:
        board, alight = await asyncio.gather(
            provider.departures(o["id"], 7200), provider.departures(d["id"], 10800, which="arrival"),
        )
        if match_trips(board, alight):
            return {"board": o, "alight": d, "verified": True, "candidates": candidates}
    o, d = pairs[0]
    return {"board": o, "alight": d, "verified": False, "candidates": candidates}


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
) -> dict:
    now = now or datetime.now(timezone.utc)
    zone = ZoneInfo(tz or config.LOCAL_TZ)

    verified = None
    candidates: list[dict] = []
    if not board_stop or not alight_stop:
        pick = await suggest_stops(provider, origin, dest, pace, board_stop, alight_stop)
        board_stop, alight_stop = pick["board"], pick["alight"]
        verified = pick["verified"]
        candidates = pick["candidates"]

    # Look far enough ahead to reach the target time (2 to 6 hours).
    horizon = 7200
    if arrive_by:
        horizon = int(min(6 * 3600, max(7200, (arrive_by - now).total_seconds() + 1800)))
    weather_task = asyncio.create_task(get_weather(origin["lat"], origin["lon"]))
    board, alight = await asyncio.gather(
        provider.departures(board_stop["id"], horizon),
        provider.departures(alight_stop["id"], horizon + 3600, which="arrival"),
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
    picks = planner.choose(options, arrive_by)
    rec = picks["recommended"]

    # Show the most recent missed bus ("you just missed one") and a window of
    # buses around the recommendation, so the list stays short.
    missed = [o for o in options if o.status == planner.Status.MISSED][-1:]
    ahead = [o for o in options if o.status != planner.Status.MISSED]
    i = ahead.index(rec) if rec in ahead else 0
    start = max(0, min(i - 3, len(ahead) - 6))
    options = missed + ahead[start:start + 6]

    def fmt(dt: datetime) -> str:
        return dt.astimezone(zone).strftime("%-I:%M %p")

    return {
        "generated_at": now.isoformat(),
        "source": provider.name,
        "origin": origin,
        "destination": dest,
        "board_stop": board_stop,
        "alight_stop": alight_stop,
        "stops_verified": verified if verified is not None else bool(matched),
        "stop_candidates": candidates,
        "walk_to_stop_min": round(walk_to, 1),
        "walk_from_stop_min": round(walk_from, 1),
        "buffer_min": buffer_min,
        "arrive_by": arrive_by.isoformat() if arrive_by else None,
        "target_label": target_label,
        "weather": asdict(weather) if weather else None,
        "options": [planner.serialize(o) for o in options],
        "recommended": planner.serialize(rec),
        "safer": planner.serialize(picks["safer"]),
        "if_missed": planner.serialize(picks["if_missed"]),
        "summary": planner.summarize(rec, picks["if_missed"], arrive_by, target_label, fmt),
        "tips": planner.nudges(weather, rec, walk_to),
        "realtime": any(o.realtime for o in options),
    }
