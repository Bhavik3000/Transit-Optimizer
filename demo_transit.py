"""A self-contained transit provider for the public demo.

It lets anyone try the app without signing in and without spending Transitland
quota, and it makes the UI testable offline. Buses are generated from the
current time, so the demo always looks live. Nothing here pretends to be real:
the API marks demo plans with source="demo" and the UI says so.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from planner import Departure, haversine_m

# A home near W 49th Ave in Kerrisdale and a lecture hall at UBC.
DEMO_PLACES = {
    "home": {"label": "Home", "address": "W 49th Ave & Larch St, Vancouver", "lat": 49.2283, "lon": -123.1622},
    "school": {"label": "UBC", "address": "ICICS, 2366 Main Mall, UBC", "lat": 49.2612, "lon": -123.2489},
}

# "dir" is the direction of trips that call at the stop: W = toward UBC,
# E = away from UBC, WE = a campus stop that sees both (W arriving, E leaving).
_STOPS = [
    {"id": "demo-49-wb-balsam", "name": "Westbound W 49 Ave @ Balsam St", "lat": 49.2267, "lon": -123.1597,
     "routes": ["49"], "dir": "W", "offset": 0},
    {"id": "demo-49-wb-larch", "name": "Westbound W 49 Ave @ Larch St", "lat": 49.2268, "lon": -123.1636,
     "routes": ["49"], "dir": "W", "offset": 1},
    {"id": "demo-41-wb-east-blvd", "name": "Westbound W 41 Ave @ East Blvd", "lat": 49.2342, "lon": -123.1555,
     "routes": ["41", "43"], "dir": "W", "offset": 0},
    {"id": "demo-49-eb-balsam", "name": "Eastbound W 49 Ave @ Balsam St", "lat": 49.2264, "lon": -123.1599,
     "routes": ["49"], "dir": "E", "offset": 0},
    {"id": "demo-ubc-exchange", "name": "UBC Exchange Bay 7", "lat": 49.2677, "lon": -123.2475,
     "routes": ["49", "41", "43"], "dir": "WE", "offset": 0},
    {"id": "demo-ubc-agronomy", "name": "Wesbrook Mall @ Agronomy Rd", "lat": 49.2593, "lon": -123.2460,
     "routes": ["49", "41"], "dir": "WE", "offset": -3},
]

# route: (headsign toward UBC, headsign away, minutes between buses, ride minutes)
_LINES = {
    "49": ("UBC", "Metrotown Stn", 8, 24),
    "41": ("UBC", "Joyce Stn", 10, 27),
    "43": ("UBC", "Joyce Stn", 15, 22),
}


def _jitter(seed: str, spread: int) -> int:
    """Deterministic pseudo-random delay so a refresh does not reshuffle buses."""
    h = int(hashlib.sha256(seed.encode()).hexdigest(), 16)
    return (h % (2 * spread + 1)) - spread


class DemoTransit:
    name = "demo"

    @staticmethod
    async def nearby_stops(lat: float, lon: float, radius_m: int = 600) -> list[dict]:
        out = []
        for s in _STOPS:
            d = haversine_m(lat, lon, s["lat"], s["lon"])
            if d <= max(radius_m, 1200):
                out.append({k: s[k] for k in ("id", "name", "lat", "lon", "routes")} | {"distance_m": round(d)})
        out.sort(key=lambda s: s["distance_m"])
        return out

    @staticmethod
    async def departures(stop_id: str, next_seconds: int = 7200, which: str = "departure",
                         now: datetime | None = None, start_at: datetime | None = None) -> list[Departure]:
        now = now or datetime.now(timezone.utc)
        stop = next((s for s in _STOPS if s["id"] == stop_id), None)
        if stop is None:
            return []
        begin = max(now, start_at) if start_at else now
        horizon = begin + timedelta(seconds=next_seconds)
        anchor = begin.replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
        out: list[Departure] = []
        for route in stop["routes"]:
            to_ubc, away, every, ride = _LINES[route]
            for direction in stop["dir"]:
                # On 49th Ave a trip starts at the anchor clock; it reaches campus `ride` min later.
                # Eastbound trips leave campus on the clock and reach 49th Ave `ride` min later.
                on_campus = stop["dir"] == "WE"
                extra = (ride if (direction == "W") == on_campus else 0) + stop["offset"]
                n = 0
                while True:
                    n += 1
                    base = anchor + timedelta(minutes=every * n)
                    trip = f"{route}{direction}-{base.strftime('%H%M')}"
                    delay = max(0, _jitter(trip, 4))
                    when = base + timedelta(minutes=extra + delay)
                    if when > horizon:
                        break
                    if when < begin - timedelta(minutes=5):
                        continue
                    out.append(Departure(
                        trip_id=trip, route=route, headsign=to_ubc if direction == "W" else away,
                        depart_at=when, realtime=(when - now) < timedelta(minutes=40), delay_min=delay,
                    ))
        out.sort(key=lambda d: d.depart_at)
        return out
