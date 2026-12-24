"""The leave-time engine.

Everything time-critical is computed here, in plain code that is unit tested.
The language model never invents a time: it only explains the plan this module
produces.

The core idea that separates this from a trip planner: a trip planner answers
"what is the earliest I can arrive?". A student usually wants the opposite:
"what is the LATEST I can leave and still be on time, and what is my backup if
I miss that bus?". So for every upcoming bus we work backwards from the class
start time and rank the options by how much free time they leave at home,
subject to arriving with the student's chosen buffer.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

# Average walking speeds in metres per minute.
WALK_PACE_M_PER_MIN = {"relaxed": 70.0, "normal": 80.0, "brisk": 95.0}

# Street networks are not straight lines: multiply crow-flies distance by this.
WALK_DETOUR = 1.3

# Used only when we cannot match the same trip at the alighting stop.
BUS_SPEED_M_PER_MIN = 300.0  # ~18 km/h including stops, typical urban bus
BUS_DETOUR = 1.25

# Be at the stop this long before the bus is due, so a bus that runs a little
# early does not leave without you.
STOP_MARGIN_MIN = 1.0


class Status:
    MISSED = "missed"          # you would have had to leave already
    COMFORTABLE = "comfortable"  # arrives with at least your buffer to spare
    TIGHT = "tight"            # on time, but inside your buffer
    LATE = "late"              # arrives after the target
    FREE = "free"              # no target: just the next buses


@dataclass
class Departure:
    """One bus leaving the boarding stop."""
    trip_id: str
    route: str
    headsign: str
    depart_at: datetime
    realtime: bool = False
    delay_min: int = 0
    # Arrival at the alighting stop, if the same trip was found there.
    arrive_stop_at: datetime | None = None


@dataclass
class Leg:
    kind: str  # walk | wait | ride | errand
    minutes: float
    label: str
    # Filled in for trips found in the timetable, where every step has its own times and places.
    start_at: datetime | None = None
    end_at: datetime | None = None
    route: str | None = None
    headsign: str | None = None
    from_place: dict | None = None  # {name, lat, lon}
    to_place: dict | None = None
    next_at: datetime | None = None  # the next departure, if you miss this connection


@dataclass
class Option:
    trip_id: str
    route: str
    headsign: str
    leave_at: datetime
    depart_at: datetime
    arrive_at: datetime
    slack_min: float | None
    status: str
    realtime: bool
    delay_min: int
    ride_min: float
    ride_estimated: bool
    legs: list[Leg] = field(default_factory=list)
    transfers: int = 0
    via: str = ""       # every line used, in order: "Expo Line → R4"
    walk_min: float = 0.0


@dataclass
class Weather:
    temp_c: float | None = None
    precip_mm: float = 0.0
    wind_kmh: float = 0.0
    code: int | None = None
    summary: str = ""
    rain_chance: float | None = None  # max precipitation probability, next 3 h

    @property
    def is_wet(self) -> bool:
        return self.precip_mm >= 0.2 or (self.code is not None and 51 <= self.code <= 82)

    @property
    def is_snow(self) -> bool:
        return self.code is not None and (71 <= self.code <= 77 or self.code in (85, 86))

    @property
    def is_cold(self) -> bool:
        return self.temp_c is not None and self.temp_c <= 2


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def weather_walk_factor(weather: Weather | None) -> float:
    """People walk slower in rain and much slower on snow and ice."""
    if weather is None:
        return 1.0
    if weather.is_snow:
        return 1.3
    if weather.is_wet:
        return 1.1
    return 1.0


def walk_minutes(distance_m: float, pace: str = "normal", weather: Weather | None = None) -> float:
    speed = WALK_PACE_M_PER_MIN.get(pace, WALK_PACE_M_PER_MIN["normal"])
    return distance_m * WALK_DETOUR / speed * weather_walk_factor(weather)


def estimated_ride_minutes(distance_m: float) -> float:
    return max(3.0, distance_m * BUS_DETOUR / BUS_SPEED_M_PER_MIN)


def _round_up_minute(dt: datetime) -> datetime:
    """Shown times are whole minutes; round leave times DOWN and arrivals UP
    so rounding never makes the student late."""
    if dt.second or dt.microsecond:
        dt = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return dt


def _round_down_minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def rate(leave_at: datetime, arrive_at: datetime, now: datetime, arrive_by: datetime | None,
         buffer_min: float) -> tuple[str, float | None]:
    """(status, minutes to spare) for a trip."""
    slack = None if arrive_by is None else (arrive_by - arrive_at).total_seconds() / 60
    if leave_at < _round_down_minute(now):
        return Status.MISSED, slack
    if slack is None:
        return Status.FREE, None
    if slack < 0:
        return Status.LATE, slack
    return (Status.TIGHT if slack < buffer_min else Status.COMFORTABLE), slack


def build_options(
    departures: list[Departure],
    now: datetime,
    walk_to_stop_min: float,
    walk_from_stop_min: float,
    fallback_ride_min: float,
    arrive_by: datetime | None = None,
    buffer_min: float = 5.0,
    stop_name: str = "the stop",
) -> list[Option]:
    options: list[Option] = []
    for dep in sorted(departures, key=lambda d: d.depart_at):
        if dep.arrive_stop_at and dep.arrive_stop_at > dep.depart_at:
            ride = (dep.arrive_stop_at - dep.depart_at).total_seconds() / 60
            ride_estimated = False
        else:
            ride = fallback_ride_min
            ride_estimated = True

        leave_at = _round_down_minute(
            dep.depart_at - timedelta(minutes=walk_to_stop_min + STOP_MARGIN_MIN)
        )
        arrive_at = _round_up_minute(
            dep.depart_at + timedelta(minutes=ride + walk_from_stop_min)
        )

        status, slack = rate(leave_at, arrive_at, now, arrive_by, buffer_min)

        legs = [
            Leg("walk", round(walk_to_stop_min, 1), f"Walk to {stop_name}"),
            Leg("wait", STOP_MARGIN_MIN, "Be at the stop"),
            Leg("ride", round(ride, 1), f"Ride the {dep.route}"),
            Leg("walk", round(walk_from_stop_min, 1), "Walk to destination"),
        ]
        options.append(Option(
            trip_id=dep.trip_id,
            route=dep.route,
            headsign=dep.headsign,
            leave_at=leave_at,
            depart_at=dep.depart_at,
            arrive_at=arrive_at,
            slack_min=None if slack is None else round(slack, 1),
            status=status,
            realtime=dep.realtime,
            delay_min=dep.delay_min,
            ride_min=round(ride, 1),
            ride_estimated=ride_estimated,
            legs=legs,
            via=dep.route,
            walk_min=round(walk_to_stop_min + walk_from_stop_min, 1),
        ))
    return options


def choose(options: list[Option], arrive_by: datetime | None,
           depart_after: datetime | None = None, robust: bool = False) -> dict[str, Option | None]:
    """Pick the recommended bus, a safer earlier bus, and what happens if you miss it.

    With a target: recommend the LATEST comfortable bus (most time at home).
    "safer" is the catchable on-time bus before it, for when you are ready early
    or the stakes are high (an exam). "if_missed" is the bus after it, so the cost
    of missing the recommended one is visible up front.
    If nothing is comfortable, the latest tight one. If everything is late, the
    earliest bus you can still catch, which minimises lateness.
    Without a target: the next catchable bus and the one after it.

    depart_after: the student can't leave before this (class ends, library
    session) so earlier buses are skipped.
    robust (exam mode): only recommend a bus whose NEXT bus would still get
    you there on time, so one missed bus never makes you late.
    """
    live = [o for o in options if o.status != Status.MISSED]
    if depart_after is not None:
        live = [o for o in live if o.leave_at >= _round_down_minute(depart_after)]
    result: dict[str, Option | None] = {"recommended": None, "safer": None, "if_missed": None}
    if not live:
        return result

    def after(pick: Option) -> Option | None:
        later = [o for o in live if o.depart_at > pick.depart_at]
        return later[0] if later else None

    if arrive_by is None:
        result["recommended"] = live[0]
        result["if_missed"] = after(live[0])
        return result

    on_time = (Status.COMFORTABLE, Status.TIGHT)
    if robust:
        safe = [o for o in live if o.status == Status.COMFORTABLE
                and (nxt := after(o)) is not None and nxt.status in on_time]
        if safe:
            pick = safe[-1]
            earlier = [o for o in live if o.depart_at < pick.depart_at and o.status in on_time]
            result.update(recommended=pick, safer=earlier[-1] if earlier else None, if_missed=after(pick))
            return result

    for wanted in on_time:
        matches = [o for o in live if o.status == wanted]
        if matches:
            pick = matches[-1]
            earlier = [o for o in live if o.depart_at < pick.depart_at
                       and o.status in (Status.COMFORTABLE, Status.TIGHT)]
            result["recommended"] = pick
            result["safer"] = earlier[-1] if earlier else None
            result["if_missed"] = after(pick)
            return result

    result["recommended"] = live[0]
    result["if_missed"] = after(live[0])
    return result


def nudges(weather: Weather | None, recommended: Option | None, walk_to_stop_min: float) -> list[str]:
    """Short, practical tips. Each one exists because it changes what to do."""
    tips: list[str] = []
    if weather:
        if weather.is_snow:
            tips.append("Snow on the ground: walking time is padded by 30%. Wear shoes with grip.")
        elif weather.is_wet:
            tips.append("It's wet out: bring an umbrella. Walking time is padded by 10%.")
        elif weather.rain_chance is not None and weather.rain_chance >= 50:
            tips.append(f"{round(weather.rain_chance)}% chance of rain in the next few hours: pack an umbrella.")
        if weather.is_cold:
            tips.append("It's near freezing: leave on time rather than early, to cut your wait at the stop.")
    if recommended and recommended.ride_estimated:
        tips.append("Ride time is an estimate (we could not match this bus at your stop). Allow a few extra minutes.")
    if recommended and not recommended.realtime:
        tips.append("No live tracking for this bus right now: times are from the schedule.")
    if recommended and recommended.delay_min >= 3:
        tips.append(f"This bus is running {recommended.delay_min} min late, which is already counted in your leave time.")
    if walk_to_stop_min > 12:
        tips.append("Your stop is a long walk away. A closer stop may give you more time: try the stop picker.")
    return tips


def summarize(recommended: Option | None, if_missed: Option | None, arrive_by: datetime | None,
              target_label: str | None, fmt) -> str:
    """A plain-language sentence that is correct without any AI."""
    if recommended is None:
        return "No more buses found in the next two hours from this stop."
    head = f"Leave at {fmt(recommended.leave_at)} for the {recommended.route} at {fmt(recommended.depart_at)}"
    tail = f", arriving about {fmt(recommended.arrive_at)}"
    if arrive_by is not None:
        what = f" for {target_label}" if target_label else ""
        if recommended.status == Status.LATE:
            late = -recommended.slack_min if recommended.slack_min is not None else 0
            tail += f": about {math.ceil(late)} min late{what}. This is the earliest bus you can still catch"
        elif recommended.slack_min is not None:
            tail += f", {math.floor(recommended.slack_min)} min before {fmt(arrive_by)}{what}"
    if recommended.transfers:
        rides = [leg for leg in recommended.legs if leg.kind == "ride"]
        head += "".join(f", then the {leg.route} at {fmt(leg.start_at)}" for leg in rides[1:])
    sentence = head + tail + "."
    if if_missed is not None:
        sentence += f" If you miss it, the next {if_missed.route} gets you there about {fmt(if_missed.arrive_at)}"
        if if_missed.status == Status.LATE and if_missed.slack_min is not None:
            sentence += f", {math.ceil(-if_missed.slack_min)} min late"
        sentence += "."
    return sentence


def serialize(option: Option | None) -> dict | None:
    if option is None:
        return None
    data = asdict(option)
    for part, keys in ((data, ("leave_at", "depart_at", "arrive_at")),
                       *((leg, ("start_at", "end_at", "next_at")) for leg in data["legs"])):
        for key in keys:
            if part[key] is not None:
                part[key] = part[key].isoformat()
    return data
