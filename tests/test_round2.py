import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

import calendar_feeds
import planner
import trip_service
from demo_transit import DEMO_PLACES, DemoTransit
from planner import Departure, Status

NOW = datetime(2026, 12, 21, 16, 2, tzinfo=timezone.utc)

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//EN
BEGIN:VEVENT
UID:lecture-1
SUMMARY:CPSC 310 Lecture
LOCATION:ICICS X150
DTSTART;TZID=America/Vancouver:20261214T093000
DTEND;TZID=America/Vancouver:20261214T110000
RRULE:FREQ=WEEKLY;BYDAY=MO,WE
END:VEVENT
BEGIN:VEVENT
UID:holiday
SUMMARY:All day thing
DTSTART;VALUE=DATE:20261221
END:VEVENT
BEGIN:VEVENT
UID:cancelled
SUMMARY:Cancelled lab
STATUS:CANCELLED
DTSTART:20261221T200000Z
DTEND:20261221T210000Z
END:VEVENT
END:VCALENDAR
"""


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    async def no_weather(lat, lon):
        return None
    monkeypatch.setattr(trip_service, "get_weather", no_weather)


class FixedDemo(DemoTransit):
    @staticmethod
    async def departures(stop_id, next_seconds=7200, which="departure", now=None, start_at=None):
        return await DemoTransit.departures(stop_id, next_seconds, which, now=NOW, start_at=start_at)


def test_ics_expands_weekly_lecture_and_skips_all_day_and_cancelled():
    events = calendar_feeds.parse_ics(ICS, now=datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc), hours=36)
    assert [e["title"] for e in events] == ["CPSC 310 Lecture"]
    start = datetime.fromisoformat(events[0]["start"])
    assert (start.month, start.day, start.hour, start.minute) == (12, 21, 9, 30)  # Monday recurrence
    assert events[0]["location"] == "ICICS X150"


def test_garbage_is_not_a_calendar():
    with pytest.raises(HTTPException):
        calendar_feeds.parse_ics("hello")


@pytest.mark.parametrize("url", ["ftp://x.com/a.ics", "file:///etc/passwd", "javascript:alert(1)", "notaurl"])
def test_feed_url_schemes_are_restricted(url):
    with pytest.raises(HTTPException):
        calendar_feeds.normalize_url(url)


def test_webcal_becomes_https():
    assert calendar_feeds.normalize_url("webcal://p01-caldav.icloud.com/published/2/abc") == \
        "https://p01-caldav.icloud.com/published/2/abc"
    assert calendar_feeds.provider_hint("webcal://p01-caldav.icloud.com/x") == "Apple Calendar"


def test_private_addresses_are_refused():
    assert calendar_feeds._host_is_public("127.0.0.1") is False
    assert calendar_feeds._host_is_public("169.254.169.254") is False  # cloud metadata
    with pytest.raises(HTTPException):
        asyncio.run(calendar_feeds._fetch("http://localhost:8000/secret"))


def dep(minutes, ride=24):
    t = NOW + timedelta(minutes=minutes)
    return Departure(f"t{minutes}", "49", "UBC", t, True, 0, t + timedelta(minutes=ride))


def test_exam_mode_keeps_an_on_time_bus_behind_you():
    deps = [dep(10), dep(18), dep(26)]
    arrive_by = NOW + timedelta(minutes=52)  # arrivals: t10 +38, t18 +46 (6 early), t26 +54 (late)
    opts = planner.build_options(deps, NOW, 5, 4, 30, arrive_by=arrive_by, buffer_min=5)
    normal = planner.choose(opts, arrive_by)
    exam = planner.choose(opts, arrive_by, robust=True)
    assert normal["recommended"].trip_id == "t18"
    assert exam["recommended"].trip_id == "t10"  # its next bus (t18) is still on time
    assert exam["if_missed"].status == Status.COMFORTABLE


def test_depart_after_skips_buses_before_you_are_free():
    opts = planner.build_options([dep(10), dep(18), dep(26)], NOW, 5, 4, 30)
    picks = planner.choose(opts, None, depart_after=NOW + timedelta(minutes=15))
    assert picks["recommended"].trip_id == "t26"  # t18 means leaving at +12, too early


def test_day_chain_walks_on_campus_then_buses_home():
    library = {"label": "IKB Library", "lat": 49.2676, "lon": -123.2526}
    legs = [
        {"origin": DEMO_PLACES["school"], "destination": library,
         "depart_after": NOW + timedelta(minutes=30), "label": "Library"},
        {"origin": library, "destination": DEMO_PLACES["home"],
         "depart_after": NOW + timedelta(minutes=90), "label": "Home"},
    ]
    out = asyncio.run(trip_service.plan_day(FixedDemo, legs, now=NOW))
    assert out[0]["mode"] == "walk" and out[0]["walk_min"] < 15
    assert out[1]["mode"] == "bus"
    rec = out[1]["plan"]["recommended"]
    assert datetime.fromisoformat(rec["leave_at"]) >= NOW + timedelta(minutes=90)


def test_day_chain_far_future_leg_says_later():
    legs = [{"origin": DEMO_PLACES["school"], "destination": DEMO_PLACES["home"],
             "depart_after": NOW + timedelta(hours=40)}]
    out = asyncio.run(trip_service.plan_day(FixedDemo, legs, now=NOW))
    assert out[0]["mode"] == "later"


def test_plans_tomorrows_class_from_the_schedule_tonight():
    """At 11 PM, a 9:30 AM class tomorrow gets a real plan, labelled as schedule-based."""
    class_at = NOW + timedelta(hours=14)
    plan = asyncio.run(trip_service.build_plan(
        FixedDemo, DEMO_PLACES["home"], DEMO_PLACES["school"], arrive_by=class_at, now=NOW))
    rec = plan["recommended"]
    assert plan["ahead"] is True
    assert rec is not None and rec["status"] == "comfortable"
    leave = datetime.fromisoformat(rec["leave_at"])
    assert class_at - timedelta(hours=2) < leave < class_at


def test_transitland_far_window_uses_date_and_clock_params(monkeypatch):
    import transit_service
    seen = {}

    async def fake_get(path, params):
        seen.update(params)
        return {"stops": []}
    monkeypatch.setattr(transit_service.TransitService, "_get", staticmethod(fake_get))
    transit_service._departures_cache.clear()
    start = datetime.now(timezone.utc) + timedelta(hours=10)
    asyncio.run(transit_service.TransitService.departures("s1", 3600, start_at=start))
    assert "date" in seen and "start_time" in seen and "next" not in seen
