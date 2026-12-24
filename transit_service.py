"""Transit data: nearby stops and departures, normalised from Transitland.

The rest of the app only sees the small shapes returned here (Stop dicts and
planner.Departure objects), so another provider (a city's own GTFS-realtime
feed, or the demo provider) can be swapped in without touching the planner.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException

import config
from cache import TTLCache
from planner import Departure, haversine_m

logger = logging.getLogger(__name__)

_departures_cache = TTLCache(ttl_seconds=30)
_stops_cache = TTLCache(ttl_seconds=6 * 3600)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _local_ts(service_date: str | None, hms: str | None, tz: ZoneInfo) -> datetime | None:
    """GTFS times are 'HH:MM:SS' after midnight of the service date, and may exceed 24h."""
    if not service_date or not hms:
        return None
    try:
        h, m, s = (int(x) for x in hms.split(":"))
        base = datetime.combine(date.fromisoformat(service_date), time(0), tzinfo=tz)
    except ValueError:
        return None
    return base + timedelta(hours=h, minutes=m, seconds=s)


def _event_time(stop_time: dict, which: str, tz: ZoneInfo) -> tuple[datetime | None, bool, int]:
    """Return (time, is_realtime, delay_minutes) for 'departure' or 'arrival'."""
    event = stop_time.get(which) or {}
    estimated = _parse_ts(event.get("estimated_utc")) or _parse_ts(event.get("estimated_local"))
    if estimated is None and event.get("estimated"):
        estimated = _local_ts(stop_time.get("service_date"), event.get("estimated"), tz)
    scheduled = (
        _parse_ts(event.get("scheduled_utc"))
        or _parse_ts(event.get("scheduled_local"))
        or _local_ts(stop_time.get("service_date"),
                     event.get("scheduled") or stop_time.get(f"{which}_time"), tz)
    )
    delay_s = event.get("delay")
    if delay_s is None:
        delay_s = event.get("estimated_delay")
    if delay_s is None and estimated and scheduled:
        delay_s = (estimated - scheduled).total_seconds()
    delay_min = round((delay_s or 0) / 60)
    return (estimated or scheduled), estimated is not None, delay_min


def _route_name(trip: dict, headsign: str) -> str:
    route = trip.get("route") or {}
    name = route.get("route_short_name") or route.get("route_long_name")
    if not name and headsign:
        name = headsign.split(" ")[0]
    return name or "Bus"


def _trip_key(stop_time: dict) -> str:
    trip = stop_time.get("trip") or {}
    return f"{trip.get('id') or trip.get('trip_id')}@{stop_time.get('service_date', '')}"


def parse_departures(raw: dict, which: str = "departure", tz: ZoneInfo | None = None) -> list[Departure]:
    tz = tz or ZoneInfo(config.LOCAL_TZ)
    stops = raw.get("stops") or []
    out: list[Departure] = []
    for stop in stops[:1]:
        for st in stop.get("departures") or []:
            trip = st.get("trip") or {}
            headsign = trip.get("trip_headsign") or st.get("stop_headsign") or ""
            route = _route_name(trip, headsign)
            if headsign.startswith(route + " "):
                headsign = headsign[len(route):].strip()
            when, realtime, delay = _event_time(st, which, tz)
            if when is None:
                continue
            out.append(Departure(
                trip_id=_trip_key(st), route=route, headsign=headsign.title() if headsign.isupper() and len(headsign) > 5 else headsign,
                depart_at=when, realtime=realtime, delay_min=delay,
            ))
    return out


def parse_stops(raw: dict, lat: float, lon: float) -> list[dict]:
    out = []
    for stop in raw.get("stops") or []:
        coords = (stop.get("geometry") or {}).get("coordinates") or [None, None]
        if coords[0] is None:
            continue
        routes = []
        for rs in stop.get("route_stops") or []:
            r = rs.get("route") or {}
            name = r.get("route_short_name") or r.get("route_long_name")
            if name and name not in routes:
                routes.append(name)
        out.append({
            "id": stop.get("onestop_id") or str(stop.get("id")),
            "name": stop.get("stop_name") or "Unnamed stop",
            "lat": coords[1],
            "lon": coords[0],
            "routes": routes,
            "distance_m": round(haversine_m(lat, lon, coords[1], coords[0])),
        })
    out.sort(key=lambda s: s["distance_m"])
    return out


class TransitService:
    """Live data from Transitland's REST API."""

    BASE_URL = "https://transit.land/api/v2/rest"
    name = "transitland"

    @staticmethod
    async def _get(path: str, params: dict) -> dict:
        params = {**params, "apikey": config.require("TRANSITLAND_API_KEY")}
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                response = await client.get(f"{TransitService.BASE_URL}{path}", params=params)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                logger.warning("Transitland %s returned %s", path, exc.response.status_code)
                raise HTTPException(502, "Live transit data is unavailable right now.") from exc
            except httpx.HTTPError as exc:
                logger.warning("Transitland %s failed: %s", path, exc)
                raise HTTPException(503, "Could not reach the live transit service.") from exc

    @classmethod
    async def nearby_stops(cls, lat: float, lon: float, radius_m: int = 600) -> list[dict]:
        key = ("stops", round(lat, 3), round(lon, 3), radius_m)

        async def fetch():
            raw = await cls._get("/stops", {
                "lat": lat, "lon": lon, "radius": radius_m,
                "served_by_route_type": 3, "limit": 30, "include_routes": "true",
            })
            return parse_stops(raw, lat, lon)

        return await _stops_cache.get_or_fetch(key, fetch)

    @classmethod
    async def departures(cls, stop_id: str, next_seconds: int = 7200, which: str = "departure",
                         start_at: datetime | None = None) -> list[Departure]:
        """Departures in [start_at or now, + next_seconds].

        A window that starts later (tonight, planning tomorrow's 9 AM class) is
        asked for by service date and local clock time; those are schedule times.
        """
        now = datetime.now(timezone.utc)
        # An exchange like UBC sees dozens of buses an hour; a short list would end
        # before the trip being matched arrives there.
        limit = 200 if which == "arrival" else 40
        if start_at is None or start_at <= now + timedelta(minutes=5):
            key = ("dep", stop_id, next_seconds, which)
            params = {"next": next_seconds, "limit": limit}
        else:
            tz = ZoneInfo(config.LOCAL_TZ)
            local = start_at.astimezone(tz).replace(second=0, microsecond=0)
            end = local + timedelta(seconds=next_seconds)
            end_s = end.strftime("%H:%M:00") if end.date() == local.date() else "23:59:59"
            params = {"date": local.date().isoformat(), "start_time": local.strftime("%H:%M:00"),
                      "end_time": end_s, "limit": max(limit, 60)}
            key = ("dep-at", stop_id, local.isoformat(), next_seconds, which)

        async def fetch():
            raw = await cls._get(f"/stops/{stop_id}/departures", params)
            return parse_departures(raw, which)

        return await _departures_cache.get_or_fetch(key, fetch)

    @classmethod
    async def delay_at(cls, place: dict, route: str, scheduled: datetime) -> int | None:
        """Seconds a timetabled bus is running late at a stop, or None if it isn't tracked live.

        The timetable and Transitland number stops and trips differently, so the
        bus is recognised by place, line and scheduled time. Never raises: a trip
        without live data is still a good trip.
        """
        try:
            stops = await cls.nearby_stops(place["lat"], place["lon"], 100)
            same = [s for s in stops if s["name"] == place["name"]] or stops[:1]
            if not same:
                return None
            for d in await cls.departures(same[0]["id"]):
                planned = d.depart_at - timedelta(minutes=d.delay_min)
                if d.realtime and d.route.lstrip("0") == route and abs((planned - scheduled).total_seconds()) <= 90:
                    return round((d.depart_at - scheduled).total_seconds())
        except HTTPException:
            pass
        return None

    # Kept for the chat endpoint: a short, readable list of the next buses.
    @classmethod
    async def get_next_buses(cls, stop_id: str) -> dict:
        deps = await cls.departures(stop_id)
        return {
            "stop_id": stop_id,
            "next_buses": [
                {"route": d.route, "destination": d.headsign,
                 "departs": d.depart_at.isoformat(), "delay_minutes": d.delay_min,
                 "live": d.realtime}
                for d in deps[:4]
            ],
        }
