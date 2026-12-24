"""TransLink's timetable in memory, and the search that finds trips with transfers.

The file is made by scripts/build_timetable.py. The search is RAPTOR (Delling,
Pajor and Werneck, 2012): round 1 finds every stop you can reach with one bus,
round 2 with two buses, and so on. That fits this app, because each round is
one more transfer, which is exactly the trade-off a student weighs up.

The app mostly asks the question backwards: "what is the LATEST I can leave and
still arrive by 9:25?". Instead of a second algorithm, a day is also kept as its
mirror image (times negated, stops reversed); the same search on the mirror
answers the backwards question.

Times inside this module are whole seconds after local midnight of one service day.
"""
from __future__ import annotations

import json
import math
import threading
from array import array
from bisect import bisect_left
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

FORMAT_VERSION = 1
INF = 1 << 30
DAY_S = 86400
CHANGE_RADIUS_M = 300   # how far apart two stops can be and still count as one transfer
SUBWAY = 1
NO_BOARDING, NO_ALIGHTING = 1, 2


@dataclass(frozen=True)
class Ride:
    """One vehicle, from one stop to another."""
    route: str
    route_type: int
    headsign: str
    board: int
    alight: int
    depart: int
    arrive: int


@dataclass(frozen=True)
class Walk:
    """Moving on foot between two stops (a transfer)."""
    from_stop: int
    to_stop: int
    metres: float


@dataclass(frozen=True)
class Journey:
    first_stop: int
    last_stop: int
    parts: tuple  # Ride and Walk, in order

    @property
    def rides(self) -> list[Ride]:
        return [p for p in self.parts if isinstance(p, Ride)]


def tidy_headsign(text: str, route: str) -> str:
    """'49 49TH Avenue/To UBC Exchange' -> 'UBC Exchange'; 'To Waterfront' -> 'Waterfront'."""
    if "/To " in text:
        return text.split("/To ", 1)[1].strip()
    for prefix in (f"{route} ", f"{route.lstrip('0')} "):
        text = text.removeprefix(prefix)
    return text.removeprefix("To ").strip()


class Grid:
    """Points bucketed into small squares, so "what is near here" checks a few squares only."""

    def __init__(self, lat: np.ndarray, lon: np.ndarray, cell_m: float = 300.0):
        self.lat, self.lon = lat.tolist(), lon.tolist()
        self.k_lat = 111_195.0
        self.k_lon = self.k_lat * math.cos(math.radians(float(lat.mean()) if len(lat) else 0.0))
        self.cell = cell_m
        self.cells: dict[tuple[int, int], list[int]] = defaultdict(list)
        for i, (a, b) in enumerate(zip(self.lat, self.lon)):
            self.cells[self._cell(a, b)].append(i)

    def _cell(self, lat: float, lon: float) -> tuple[int, int]:
        return int(lat * self.k_lat // self.cell), int(lon * self.k_lon // self.cell)

    def near(self, lat: float, lon: float, radius_m: float) -> list[tuple[int, float]]:
        """(index, straight-line metres), nearest first."""
        cy, cx = self._cell(lat, lon)
        r = math.ceil(radius_m / self.cell)
        found = []
        for y in range(cy - r, cy + r + 1):
            for x in range(cx - r, cx + r + 1):
                for i in self.cells.get((y, x), ()):
                    d = math.hypot((self.lat[i] - lat) * self.k_lat, (self.lon[i] - lon) * self.k_lon)
                    if d <= radius_m:
                        found.append((i, d))
        found.sort(key=lambda f: f[1])
        return found


@dataclass
class Line:
    """One pattern on one day. dep[i][t] is when trip t leaves the line's i-th stop."""
    route: int
    stops: list[int]
    rules: list[int]
    dep: list[array]
    arr: list[array]
    trips: list[int]  # row of each trip in the timetable file


class Day:
    """Everything that runs on one service day, in one direction of time."""

    def __init__(self, lines: list[Line], n_stops: int):
        self.lines = lines
        self.at_stop: list[list[tuple[int, int]]] = [[] for _ in range(n_stops)]
        for i, line in enumerate(lines):
            for pos, stop in enumerate(line.stops):
                self.at_stop[stop].append((i, pos))

    def mirrored(self) -> "Day":
        def flip(column: array) -> array:
            return array("i", (-np.frombuffer(column, dtype=np.int32)[::-1]).tobytes())
        swap = {0: 0, NO_BOARDING: NO_ALIGHTING, NO_ALIGHTING: NO_BOARDING, 3: 3}
        return Day([Line(
            route=ln.route, stops=ln.stops[::-1], rules=[swap[r] for r in reversed(ln.rules)],
            dep=[flip(c) for c in reversed(ln.arr)], arr=[flip(c) for c in reversed(ln.dep)],
            trips=ln.trips[::-1],
        ) for ln in self.lines], len(self.at_stop))


def no_overtaking(times: np.ndarray) -> list[np.ndarray]:
    """Split trips (rows, sorted by start) into groups in which no trip passes an earlier one.

    The search looks up "the next trip at this stop" by bisection, which is only
    right when trips stay in order all the way along.
    """
    if len(times) < 2 or (np.diff(times, axis=0) >= 0).all():
        return [np.arange(len(times))]
    groups: list[list[int]] = []
    for i in range(len(times)):
        for g in groups:
            if (times[i] >= times[g[-1]]).all():
                g.append(i)
                break
        else:
            groups.append([i])
    return [np.array(g) for g in groups]


class Timetable:
    def __init__(self, data: dict, tz: str = "America/Vancouver"):
        self.meta = json.loads(str(data["meta"]))
        if self.meta.get("version") != FORMAT_VERSION:
            raise ValueError(f"Timetable format {self.meta.get('version')} is not supported")
        self.tz = ZoneInfo(tz)
        self.first_day = date.fromisoformat(self.meta["first_day"])
        self.d = {k: v for k, v in data.items() if k != "meta"}
        self.stop_id = self.d["stop_id"].tolist()
        self.stop_name = self.d["stop_name"].tolist()
        self.stop_lat = self.d["stop_lat"].tolist()
        self.stop_lon = self.d["stop_lon"].tolist()
        self.route_name = self.d["route_name"].tolist()
        self.route_type = self.d["route_type"].tolist()
        self.headsign = self.d["headsign"].tolist()
        self.pat_at = np.r_[0, np.cumsum(self.d["pat_len"])]
        self.stop_grid = Grid(self.d["stop_lat"], self.d["stop_lon"])
        self.shop_grid = Grid(self.d["shop_lat"], self.d["shop_lon"])
        self.shop_name = self.d["shop_name"].tolist()
        self.shop_street = self.d["shop_street"].tolist()
        self._lock = threading.Lock()  # searches run in worker threads
        self._days: OrderedDict[date, tuple[Day, Day]] = OrderedDict()
        self._routes_at: list[list[str]] | None = None
        self._changes: dict[int, list[tuple[int, float]]] = {}

        self.stop_row = {s: i for i, s in enumerate(self.stop_id)}
        served = np.zeros(len(self.stop_id), dtype=bool)
        served[self.d["pat_stops"]] = True
        self.served = served.tolist()

    @classmethod
    def load(cls, path, tz: str = "America/Vancouver") -> "Timetable":
        with np.load(path, allow_pickle=False) as f:
            return cls({k: f[k] for k in f.files}, tz)

    def routes_at(self, stop: int) -> list[str]:
        """Line names serving a stop, as shown to people ('049' is '49')."""
        if self._routes_at is None:
            names: list[set[str]] = [set() for _ in self.stop_id]
            routes = np.repeat(self.d["pat_route"], self.d["pat_len"])
            for s, r in {*zip(self.d["pat_stops"].tolist(), routes.tolist())}:
                names[s].add(self.route_name[r].lstrip("0") or self.route_name[r])
            self._routes_at = [sorted(n) for n in names]
        return self._routes_at[stop]

    # ---------- Time ----------

    def covers(self, day: date) -> bool:
        return 0 <= (day - self.first_day).days < self.d["service_days"].shape[1]

    def service_day(self, when: datetime) -> date:
        """Buses at 1 AM belong to the evening before, like the paper timetable."""
        return (when.astimezone(self.tz) - timedelta(hours=3)).date()

    def _midnight(self, day: date) -> datetime:
        # GTFS counts from noon minus 12 h, so days with a clock change still work.
        noon = datetime(day.year, day.month, day.day, 12, tzinfo=self.tz)
        return datetime.fromtimestamp(noon.timestamp() - 12 * 3600, tz=self.tz)

    def seconds(self, when: datetime, day: date) -> int:
        return math.floor(when.timestamp() - self._midnight(day).timestamp())

    def clock(self, seconds: int, day: date) -> datetime:
        return datetime.fromtimestamp(self._midnight(day).timestamp() + seconds, tz=self.tz)

    # ---------- One day of service ----------

    def day(self, day: date) -> tuple[Day, Day]:
        """(as it runs, its mirror image). Built once a day; two days are kept."""
        with self._lock:
            if day in self._days:
                self._days.move_to_end(day)
                return self._days[day]
            forward = self._build_day(day)
            self._days[day] = built = (forward, forward.mirrored())
            while len(self._days) > 2:
                self._days.popitem(last=False)
            return built

    def _build_day(self, day: date) -> Day:
        d, column = self.d, (day - self.first_day).days
        end = d["prof_dep"][d["prof_at"][d["trip_profile"]] + d["pat_len"][d["trip_pattern"]] - 1] + d["trip_start"]
        rows, offsets = [], []
        # Yesterday's late-night trips and tomorrow's first ones can both matter.
        for shift in (-1, 0, 1):
            i = column + shift
            if not 0 <= i < d["service_days"].shape[1]:
                continue
            on = d["service_days"][d["trip_service"], i]
            if shift == -1:
                on = on & (end > DAY_S)
            elif shift == 1:
                on = on & (d["trip_start"] < 6 * 3600)
            r = np.flatnonzero(on)
            rows.append(r)
            offsets.append(np.full(len(r), shift * DAY_S, dtype=np.int32))
        rows, offsets = np.concatenate(rows), np.concatenate(offsets)
        starts = d["trip_start"][rows] + offsets
        order = np.lexsort((starts, d["trip_pattern"][rows]))
        rows, offsets, starts = rows[order], offsets[order], starts[order]
        pats = d["trip_pattern"][rows]
        cuts = np.flatnonzero(np.r_[True, pats[1:] != pats[:-1]])

        lines = []
        for a, b in zip(cuts, np.r_[cuts[1:], len(rows)]):
            p = int(pats[a])
            at, n = self.pat_at[p], int(d["pat_len"][p])
            where = d["prof_at"][d["trip_profile"][rows[a:b]]][:, None] + np.arange(n)
            dep = d["prof_dep"][where] + starts[a:b, None]
            arr = d["prof_arr"][where] + starts[a:b, None]
            for g in no_overtaking(np.hstack([dep, arr])):
                lines.append(Line(
                    route=int(d["pat_route"][p]), stops=d["pat_stops"][at:at + n].tolist(),
                    rules=d["pat_rules"][at:at + n].tolist(),
                    dep=[array("i", dep[g, i].astype(np.int32).tobytes()) for i in range(n)],
                    arr=[array("i", arr[g, i].astype(np.int32).tobytes()) for i in range(n)],
                    trips=rows[a + g].tolist(),
                ))
        return Day(lines, len(self.stop_id))

    def changes(self, stop: int) -> list[tuple[int, float]]:
        """Other stops close enough to change to, with straight-line metres."""
        if stop not in self._changes:
            near = self.stop_grid.near(self.stop_lat[stop], self.stop_lon[stop], CHANGE_RADIUS_M)
            self._changes[stop] = [(s, m) for s, m in near if s != stop and self.served[s]]
        return self._changes[stop]

    # ---------- Search ----------

    def search(self, day: date, start: dict[int, int], goal: dict[int, int], *, backwards: bool = False,
               walk_s_per_m: float, change_s: int = 180, max_rides: int = 3,
               avoid: frozenset[str] = frozenset(), everywhere: bool = False):
        """Best journeys from `start` stops to `goal` stops, one per number of rides.

        Forwards: start maps a stop to the time you are ready there; goal maps a
        stop to the seconds from it to the final destination. Finds the earliest
        arrival.
        Backwards: start maps a stop near the DESTINATION to the latest time you
        may get off there; goal maps a stop near the ORIGIN to the seconds it
        takes to get to it. Finds the latest departure.

        change_s is spare time kept at every transfer, on top of the walk.
        avoid: route names not to use, to get genuinely different alternatives.
        everywhere: ignore the goal and return the best time at every stop
        reached, {stop: time}.

        Returns [(time at the far end, Journey)], fewest rides first, each better
        than the one before it.
        """
        view = self.day(day)[1 if backwards else 0]
        sign = -1 if backwards else 1
        lines, at_stop = view.lines, view.at_stop
        banned = {i for i, name in enumerate(self.route_name) if name in avoid} if avoid else ()

        ready = {s: sign * t for s, t in start.items()}      # when you can board, this round
        best_arrive: dict[int, int] = {}                     # best over all rounds, for pruning
        best_ready = dict(ready)
        rounds = []                                          # per round: (how we got off, how we got ready)
        goal_best, found = INF, []

        for _ in range(max_rides):
            queue: dict[int, int] = {}
            for stop in ready:
                for line, pos in at_stop[stop]:
                    if line not in queue or pos < queue[line]:
                        queue[line] = pos
            got_off: dict[int, tuple] = {}
            for li, first in queue.items():
                line = lines[li]
                if line.route in banned:
                    continue
                stops, rules, dep, arr = line.stops, line.rules, line.dep, line.arr
                trip, boarded, n_trips = -1, -1, len(line.trips)
                for i in range(first, len(stops)):
                    stop = stops[i]
                    if trip >= 0 and not rules[i] & NO_ALIGHTING:
                        t = arr[i][trip]
                        if t < goal_best and t < best_arrive.get(stop, INF):
                            best_arrive[stop] = t
                            got_off[stop] = (t, li, trip, boarded, i)
                    r = ready.get(stop)
                    if r is not None and not rules[i] & NO_BOARDING and (trip < 0 or r <= dep[i][trip]):
                        t = bisect_left(dep[i], r)
                        if t < n_trips and (trip < 0 or t < trip):
                            trip, boarded = t, i
            if not got_off:
                break

            got_ready: dict[int, tuple] = {}
            for stop, (t, *_rest) in got_off.items():
                r = t + change_s
                if r < best_ready.get(stop, INF):
                    best_ready[stop] = r
                    got_ready[stop] = (r, stop, 0.0)
            for stop, (t, *_rest) in got_off.items():
                for other, metres in self.changes(stop):
                    r = t + change_s + int(metres * walk_s_per_m)
                    if r < best_ready.get(other, INF):
                        best_ready[other] = r
                        got_ready[other] = (r, stop, metres)
            rounds.append((got_off, got_ready))

            if not everywhere:
                end = None
                for stop, extra in goal.items():
                    if stop in got_off and got_off[stop][0] + extra < goal_best:
                        goal_best, end = got_off[stop][0] + extra, stop
                if end is not None:
                    found.append((sign * goal_best, self._trace(view, rounds, end, backwards)))
            ready = {s: r for s, (r, _, _) in got_ready.items()}

        if everywhere:
            return {s: sign * t for s, t in best_arrive.items()}
        return found

    def _trace(self, view: Day, rounds: list, stop: int, backwards: bool) -> Journey:
        parts: list = []
        for k in range(len(rounds) - 1, -1, -1):
            _, li, t, a, b = rounds[k][0][stop]
            line = view.lines[li]
            board, alight, depart, arrive = line.stops[a], line.stops[b], line.dep[a][t], line.arr[b][t]
            if backwards:
                board, alight, depart, arrive = alight, board, -arrive, -depart
            parts.append(self._ride(line, t, board, alight, depart, arrive))
            if k > 0:
                here = line.stops[a]
                _, came_from, metres = rounds[k - 1][1][here]
                if came_from != here:
                    parts.append(Walk(here, came_from, metres) if backwards else Walk(came_from, here, metres))
                stop = came_from
        if not backwards:
            parts.reverse()
        rides = [p for p in parts if isinstance(p, Ride)]
        return Journey(rides[0].board, rides[-1].alight, tuple(parts))

    # ---------- Lookups ----------

    def _ride(self, line: Line, t: int, board: int, alight: int, depart: int, arrive: int) -> Ride:
        name = self.route_name[line.route]
        head = self.headsign[self.d["trip_headsign"][line.trips[t]]]
        return Ride(route=name.lstrip("0") or name, route_type=self.route_type[line.route],
                    headsign=tidy_headsign(head, name), board=board, alight=alight, depart=depart, arrive=arrive)

    def next_same_ride(self, ride: Ride, day: date) -> Ride | None:
        """The next vehicle from the same stop that also gets to the same place: what you
        catch if you miss this connection."""
        view = self.day(day)[0]
        best = None
        for li, pos in view.at_stop[ride.board]:
            line = view.lines[li]
            if line.rules[pos] & NO_BOARDING or ride.alight not in line.stops[pos + 1:]:
                continue
            end = line.stops.index(ride.alight, pos + 1)
            t = bisect_left(line.dep[pos], ride.depart + 1)
            if t < len(line.trips) and (best is None or line.arr[end][t] < best.arrive):
                best = self._ride(line, t, ride.board, ride.alight, line.dep[pos][t], line.arr[end][t])
        return best
