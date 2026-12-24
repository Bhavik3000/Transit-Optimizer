"""The timetable as a transit provider: the same two calls as TransitService, no network.

Used by the public demo, so visitors plan with TransLink's real stops and times
without an account or any API quota.
"""
from __future__ import annotations

from bisect import bisect_left
from datetime import datetime, timedelta, timezone

from planner import Departure
from timetable import NO_ALIGHTING, NO_BOARDING, Timetable, tidy_headsign

PREFIX = "tl-"


class ScheduleTransit:
    name = "timetable"

    def __init__(self, tt: Timetable):
        self.tt = tt

    async def nearby_stops(self, lat: float, lon: float, radius_m: int = 600) -> list[dict]:
        tt = self.tt
        return [{
            "id": PREFIX + tt.stop_id[i], "name": tt.stop_name[i], "lat": tt.stop_lat[i], "lon": tt.stop_lon[i],
            "routes": tt.routes_at(i), "distance_m": round(metres),
        } for i, metres in tt.stop_grid.near(lat, lon, radius_m) if tt.served[i]]

    async def departures(self, stop_id: str, next_seconds: int = 7200, which: str = "departure",
                         start_at: datetime | None = None, now: datetime | None = None) -> list[Departure]:
        tt = self.tt
        stop = tt.stop_row.get(stop_id.removeprefix(PREFIX))
        begin = max(now or datetime.now(timezone.utc), start_at or datetime.min.replace(tzinfo=timezone.utc))
        day = tt.service_day(begin)
        if stop is None or not tt.covers(day):
            return []
        first = tt.seconds(begin, day)
        closed = NO_ALIGHTING if which == "arrival" else NO_BOARDING
        out = []
        view = tt.day(day)[0]
        for i, pos in view.at_stop[stop]:
            line = view.lines[i]
            if line.rules[pos] & closed:
                continue
            times = (line.arr if which == "arrival" else line.dep)[pos]
            name = tt.route_name[line.route]
            for t in range(bisect_left(times, first), len(times)):
                if times[t] > first + next_seconds:
                    break
                started = tt.clock(line.dep[0][t], day)
                out.append(Departure(
                    trip_id=f"{line.trips[t]}@{started:%Y%m%d}", route=name.lstrip("0") or name,
                    headsign=tidy_headsign(tt.headsign[tt.d["trip_headsign"][line.trips[t]]], name),
                    depart_at=tt.clock(times[t], day).astimezone(timezone.utc),
                ))
        out.sort(key=lambda d: d.depart_at)
        return out
