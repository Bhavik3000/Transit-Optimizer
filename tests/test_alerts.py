"""Leave alerts: replay whole mornings, tick by tick, against a fake transit feed and push service."""
import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import http_ece
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException

import alerts
import auth
import database
import main
import models
import push_service
import trip_service
from planner import Departure
from proactive_engine import ProactiveEngine
from push_service import PushService, b64url

TZ = ZoneInfo("America/Vancouver")
MONDAY = date(2027, 1, 11)
HOME = {"label": "Home", "lat": 49.2283, "lon": -123.1622}
SCHOOL = {"label": "UBC", "lat": 49.2612, "lon": -123.2489}
ENDPOINT = "https://fcm.googleapis.com/fcm/send/device-1"


def at(hh, mm=0, day=MONDAY):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=TZ)


def make_key():
    key = ec.generate_private_key(ec.SECP256R1())
    return key, b64url(key.private_numbers().private_value.to_bytes(32, "big"))


class FakeTransit:
    """A bus every 10 minutes, 25 minutes to campus. Tests delay, cancel or break it."""
    name = "fake"

    def __init__(self):
        self.delays, self.cancelled = {}, set()
        self.down = self.wrong_way = False
        self.requests = 0
        self.day = MONDAY

    async def nearby_stops(self, lat, lon, radius_m=600):
        self.requests += 1
        end = ("home", HOME) if abs(lat - HOME["lat"]) < 0.01 else ("campus", SCHOOL)
        return [{"id": end[0], "name": f"{end[0].title()} Stop", "lat": end[1]["lat"], "lon": end[1]["lon"],
                 "routes": ["49"], "distance_m": 0}]

    async def departures(self, stop_id, next_seconds=7200, which="departure", start_at=None):
        self.requests += 1
        if self.down:
            raise HTTPException(502, "Live transit data is unavailable right now.")
        out = []
        for i in range(6 * 6, 6 * 16):
            trip = f"t{i // 6:02d}{i % 6}0"
            if trip in self.cancelled:
                continue
            delay = self.delays.get(trip, 0)
            when = at(i // 6, i % 6 * 10, self.day) + timedelta(minutes=delay + (25 if stop_id == "campus" else 0))
            out.append(Departure((f"other-{trip}" if self.wrong_way and stop_id == "campus" else trip),
                                 "49", "UBC", when, realtime=True, delay_min=delay))
        return out


@pytest.fixture()
def world(client, monkeypatch):
    transit, sent = FakeTransit(), []

    async def no_weather(lat, lon):
        return None

    async def fake_send(endpoint, p256dh, auth_key, message, ttl):
        outcome = world.push_result
        if outcome == push_service.OK:
            sent.append((world.now.astimezone(TZ).strftime("%H:%M"), message["kind"], message["title"], message["body"]))
        return outcome

    monkeypatch.setattr(trip_service, "get_weather", no_weather)
    monkeypatch.setattr(alerts, "TransitService", transit)
    monkeypatch.setattr(alerts.push, "send", fake_send)

    class World:
        pass
    world = World()
    world.transit, world.sent, world.push_result, world.now = transit, sent, push_service.OK, at(5)
    world.engine = ProactiveEngine()
    world.db = database.SessionLocal()
    user = models.User(email="s@example.com", name="Sam")
    world.db.add(user)
    world.db.commit()
    world.user_id = user.id
    for kind, p in (("home", HOME), ("school", SCHOOL)):
        world.db.add(models.Place(user_id=user.id, kind=kind, **p))
    world.db.add(models.Preferences(user_id=user.id, buffer_min=5, walk_pace="normal", remind_before_min=5))
    world.db.add(models.WeeklyClass(user_id=user.id, title="CPSC 310", days=[0, 2, 4], start="09:30", end="10:30"))
    world.db.add(models.PushSubscription(user_id=user.id, endpoint=ENDPOINT, p256dh="p", auth="a"))
    world.db.commit()

    def run(start, end, step=30, before_tick=None):
        async def go():
            world.now = start
            while world.now <= end:
                if before_tick:
                    before_tick(world.now)
                await world.engine.tick(world.now)
                world.now += timedelta(seconds=step)
        asyncio.run(go())
        world.db.expire_all()
    world.run = run
    world.kinds = lambda: [(t, k) for t, k, *_ in sent]
    yield world
    world.db.close()


# Class 9:30, 5 min buffer: the 8:50 bus arrives 9:15+, the 9:00 arrives 9:25. Leave at 8:59 for the 9:00.

def test_a_normal_morning_sends_exactly_a_heads_up_and_a_go(world):
    world.run(at(0), at(12))
    assert world.kinds() == [("08:54", "heads_up"), ("08:58", "go")]
    assert world.sent[0][2] == "Leave in 5 min for CPSC 310"
    assert "Catch the 49 at 9:00 AM from Home Stop" in world.sent[0][3]


def test_api_and_database_stay_idle_when_nothing_is_due(world):
    opened = []
    make = world.engine._session_factory
    world.engine._session_factory = lambda: opened.append(1) or make()
    world.run(at(0), at(5))  # 600 ticks
    assert len(opened) <= 11  # one look every 30 minutes
    assert world.transit.requests == 0
    world.run(at(5), at(12))
    assert world.transit.requests <= 20
    first_day = world.transit.requests
    world.transit.day = MONDAY + timedelta(days=2)
    world.run(at(5, day=MONDAY + timedelta(days=2)), at(8, day=MONDAY + timedelta(days=2)))
    assert world.transit.requests - first_day <= 12


def test_late_bus_moves_the_alert_and_says_so(world):
    def delay(now):
        if now >= at(8, 55):
            world.transit.delays["t0900"] = 4
            world.transit.delays["t0910"] = 6
    # Still in time for class with a tight margin, so the same bus is followed.
    world.run(at(5), at(12), before_tick=delay)
    kinds = world.kinds()
    assert kinds[0] == ("08:54", "heads_up")
    assert kinds[1][1] == "change" and "running late: leave at 9:03 AM" in world.sent[1][2]
    assert kinds[2] == ("09:02", "go") and len(kinds) == 3


def test_cancelled_bus_after_the_heads_up_is_a_change_of_plan(world):
    def cancel(now):
        if now >= at(8, 55):
            world.transit.cancelled.add("t0900")
    world.run(at(5), at(12), before_tick=cancel)
    assert world.kinds()[1][1] in ("change", "go")
    assert "Change of plan" in world.sent[1][2]
    assert world.kinds()[-1][1] == "go"


def test_delay_known_before_the_heads_up_just_shifts_it(world):
    world.transit.delays["t0850"] = 5
    world.transit.cancelled.add("t0900")
    world.run(at(5), at(12))
    assert world.kinds() == [("08:49", "heads_up"), ("08:53", "go")]


def test_transit_outage_uses_the_last_plan_and_says_so(world):
    def outage(now):
        world.transit.down = now >= at(8, 30)
    world.run(at(5), at(12), before_tick=outage)
    assert [k for _, k in world.kinds()] == ["heads_up", "go"]
    assert "Live times are unavailable" in world.sent[0][3]


def test_no_trustworthy_plan_is_reported_once_never_guessed(world):
    world.transit.wrong_way = True
    world.run(at(5), at(12))
    assert world.kinds() == [("07:30", "problem")]
    assert world.transit.requests < 100


def test_failed_delivery_is_retried_and_dead_devices_are_removed(world):
    def flaky(now):
        world.push_result = push_service.RETRY if now < at(8, 56) else push_service.OK
    world.run(at(5), at(8, 57), before_tick=flaky)
    assert [k for _, k in world.kinds()] == ["heads_up"]
    world.push_result = push_service.GONE
    world.run(at(8, 57), at(12))
    assert world.db.query(models.PushSubscription).count() == 0


def test_two_overlapping_servers_send_once(world):
    other = ProactiveEngine()

    async def go():
        world.now = at(5)
        while world.now <= at(10):
            await asyncio.gather(world.engine.tick(world.now), other.tick(world.now))
            world.now += timedelta(seconds=30)
    asyncio.run(go())
    assert [k for _, k in world.kinds()] == ["heads_up", "go"]


def test_class_moved_or_removed(world):
    def edit(now):
        if now == at(7):
            world.db.query(models.WeeklyClass).update({"start": "11:30", "end": "12:30"})
            world.db.commit()
    world.run(at(5), at(12), before_tick=edit)
    assert world.kinds() == [("10:54", "heads_up"), ("10:58", "go")]
    world.sent.clear()
    world.db.query(models.WeeklyClass).delete()
    world.db.commit()
    world.engine.poke()
    wed = MONDAY + timedelta(days=2)
    world.run(at(5, day=wed), at(12, day=wed), step=300)
    assert world.sent == []


def test_first_class_of_the_day_only_and_deadlines_ignored():
    def ev(title, start, end=None, location=None):
        return {"title": title, "start": start.isoformat(), "end": end and end.isoformat(), "location": location}
    events = [
        ev("Assignment 3 due", at(8), at(8)),
        ev("Office hours", at(8, 30), at(9), "Zoom"),
        ev("CPSC 310", at(9, 30), at(10, 30), "ICICS"),
        ev("MATH 200", at(14), at(15)),
        ev("ENGL 112", at(11, day=date(2027, 1, 12)), at(12, day=date(2027, 1, 12))),
    ]
    assert alerts.next_commute(events, at(7))["title"] == "CPSC 310"
    assert alerts.next_commute(events, at(12))["title"] == "ENGL 112"  # already on campus for MATH 200


def test_timetable_respects_weekdays_and_end_of_term():
    c = models.WeeklyClass(title="X", days=[0, 2], start="09:30", end="10:20", until=date(2027, 1, 13))
    days = [e["start"][:10] for e in alerts.timetable_events([c], MONDAY, 14)]
    assert days == ["2027-01-11", "2027-01-13"]


def test_unreachable_calendar_keeps_the_existing_alert(world, monkeypatch):
    world.db.add(models.CalendarFeed(user_id=world.user_id, label="Canvas", url="https://example.com/a.ics"))
    world.db.query(models.WeeklyClass).delete()
    world.db.commit()
    ok = True

    async def feed(url, label, now=None, hours=36):
        if not ok:
            raise HTTPException(422, "down")
        return [{"title": "BIOL 112", "start": at(9, 30).isoformat(), "end": at(10).isoformat(), "location": None}]
    monkeypatch.setattr(alerts.calendar_feeds, "events_from_feed", feed)
    assert asyncio.run(alerts.sync_user(world.db, world.user_id, at(5))).event_title == "BIOL 112"
    ok = False
    assert asyncio.run(alerts.sync_user(world.db, world.user_id, at(6))).event_title == "BIOL 112"


# ---------- Push protocol ----------

def test_push_is_encrypted_for_the_device_and_signed_by_us(monkeypatch):
    device, _ = make_key()
    secret = b"0123456789abcdef"
    p256dh = b64url(push_service._public_bytes(device))
    server_key, private = make_key()
    seen = {}

    def handler(request):
        seen["request"] = request
        return httpx.Response(seen["status"])
    real = httpx.AsyncClient
    monkeypatch.setattr(push_service.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    service = PushService(private, "https://app.example")
    results = {}
    for status in (201, 410, 503, 403):
        seen["status"] = status
        results[status] = asyncio.run(service.send(ENDPOINT, p256dh, b64url(secret), {"title": "Hi"}, 90))
    assert results == {201: "ok", 410: "gone", 503: "retry", 403: "failed"}
    req = seen["request"]
    plain = http_ece.decrypt(req.content, private_key=device, auth_secret=secret, version="aes128gcm")
    assert json.loads(plain) == {"title": "Hi"}
    token = req.headers["authorization"].split("t=")[1].split(",")[0]
    claims = jwt.decode(token, server_key.public_key(), algorithms=["ES256"], audience="https://fcm.googleapis.com")
    assert claims["sub"] == "https://app.example"
    assert req.headers["ttl"] == "90"


def test_bad_server_key_turns_alerts_off_instead_of_crashing():
    assert PushService("not-a-key", "https://x").enabled is False
    assert PushService("", "https://x").enabled is False


# ---------- API ----------

@pytest.fixture()
def signed_in(client, monkeypatch):
    monkeypatch.setattr(auth.google_id_token, "verify_oauth2_token",
                        lambda *a: {"email": "s@example.com", "email_verified": True, "name": "Sam"})
    token = client.post("/login", json={"credential": "ok"}).json()["session_token"]
    return {"Authorization": f"Bearer {token}"}


def subscription(endpoint=ENDPOINT):
    return {"endpoint": endpoint, "keys": {"p256dh": b64url(push_service._public_bytes(make_key()[0])),
                                           "auth": b64url(b"0" * 16)}}


def test_setup_flow(client, signed_in, monkeypatch):
    assert client.post("/push/subscribe", headers=signed_in, json=subscription()).status_code == 501
    monkeypatch.setattr(main, "push", PushService(make_key()[1], "https://x"))
    assert client.get("/features").json()["push"] is True
    status = client.get("/alerts", headers=signed_in).json()
    assert status["ready"] == {"home": False, "school": False, "schedule": False} and status["next"] is None

    cls = {"title": "CPSC 310", "days": [4, 0, 1, 2, 3, 5, 6], "start": "09:30", "end": "10:30"}
    created = client.post("/classes", headers=signed_in, json=cls)
    assert created.status_code == 200 and created.json()["days"] == [0, 1, 2, 3, 4, 5, 6]
    assert client.post("/classes", headers=signed_in, json={**cls, "end": "09:00"}).status_code == 422
    assert client.post("/classes", headers=signed_in, json={**cls, "days": [7]}).status_code == 422
    assert client.post("/push/subscribe", headers=signed_in, json=subscription()).status_code == 200
    client.post("/push/subscribe", headers=signed_in, json=subscription())  # same device again
    status = client.get("/alerts", headers=signed_in).json()
    assert status["devices"] == 1 and status["next"]["title"] == "CPSC 310"
    assert any(e["source"] == "timetable" for e in client.get("/calendar/events", headers=signed_in).json()["events"])

    assert client.delete(f"/classes/{created.json()['id']}", headers=signed_in).status_code == 200
    assert client.get("/alerts", headers=signed_in).json()["next"] is None
    client.post("/push/unsubscribe", headers=signed_in, json={"endpoint": ENDPOINT})
    assert client.get("/alerts", headers=signed_in).json()["devices"] == 0


@pytest.mark.parametrize("endpoint", [
    "https://169.254.169.254/latest", "http://fcm.googleapis.com/x", "https://evil.example/fcm.googleapis.com",
    "https://fcm.googleapis.com.evil.example/x", "https://fcm.googleapis.com:8443/x", "https://user@evil.example/",
])
def test_push_endpoint_must_be_a_real_push_service(client, signed_in, monkeypatch, endpoint):
    monkeypatch.setattr(main, "push", PushService(make_key()[1], "https://x"))
    assert client.post("/push/subscribe", headers=signed_in, json=subscription(endpoint)).status_code == 422


def test_alert_endpoints_need_sign_in(client):
    for method, path in (("get", "/alerts"), ("get", "/classes"), ("post", "/push/subscribe"), ("post", "/push/test")):
        assert getattr(client, method)(path, **({"json": subscription()} if method == "post" else {})).status_code == 401


# ---------- "Remind me" ----------

def remind(world, trip="t0900", stop="home", leave=(8, 55), depart=(9, 0), minutes=5):
    world.db.query(models.WeeklyClass).delete()
    world.db.add(models.Reminder(
        user_id=world.user_id, endpoint="https://fcm.googleapis.com/fcm/send/phone", p256dh="p", auth="a",
        trip_id=trip, stop_id=stop, route="49", board_name="Home Stop", leave_at=at(*leave), depart_at=at(*depart),
        remind_min=minutes, next_check_at=at(8)))
    world.db.commit()
    world.engine.poke()


def test_reminder_is_sent_once_then_forgotten(world):
    remind(world)
    world.run(at(8), at(10))
    assert world.kinds() == [("08:50", "heads_up"), ("08:54", "go")]
    assert world.sent[0][3] == "Catch the 49 at 9:00 AM from Home Stop."
    assert world.db.query(models.Reminder).count() == 0


def test_reminder_follows_a_late_bus(world):
    remind(world)

    def delay(now):
        if now >= at(8, 51):
            world.transit.delays["t0900"] = 6
    world.run(at(8), at(10), before_tick=delay)
    assert [k for _, k in world.kinds()] == ["heads_up", "change", "go"]
    assert "running late: leave at 9:01 AM" in world.sent[1][2]
    assert world.kinds()[2][0] == "09:00"


def test_reminder_survives_an_outage_and_timetable_trips(world):
    world.transit.down = True
    remind(world, minutes=0)
    world.run(at(8), at(10))
    assert world.kinds() == [("08:54", "go")]
    world.sent.clear()
    remind(world, trip="tt-49-x", stop=None)
    world.run(at(8), at(10))
    assert [k for _, k in world.kinds()] == ["heads_up", "go"]


def test_reminder_and_leave_alert_for_the_same_bus_buzz_once(world):
    remind(world, leave=(8, 59))
    world.db.add(models.WeeklyClass(user_id=world.user_id, title="CPSC 310", days=[0], start="09:30", end="10:30"))
    world.db.commit()
    world.run(at(5), at(12))
    assert [k for _, k in world.kinds()] == ["heads_up", "go"]


def test_reminder_api(client, signed_in, monkeypatch):
    soon = datetime.now(timezone.utc) + timedelta(minutes=20)
    body = {"subscription": subscription(), "trip_id": "t1", "stop_id": "s1", "route": "49", "board_name": "Stop",
            "leave_at": soon.isoformat(), "depart_at": (soon + timedelta(minutes=5)).isoformat()}
    assert client.post("/reminders", headers=signed_in, json=body).status_code == 501
    monkeypatch.setattr(main, "push", PushService(make_key()[1], "https://x"))
    assert client.post("/reminders", json=body).status_code == 401
    assert client.post("/reminders", headers=signed_in, json=body).status_code == 200
    assert client.post("/reminders", headers=signed_in, json={**body, "trip_id": "t2"}).status_code == 200
    with database.SessionLocal() as db:
        assert [r.trip_id for r in db.query(models.Reminder)] == ["t2"]
        assert db.query(models.PushSubscription).count() == 0  # a reminder doesn't turn on daily alerts
    old = {**body, "leave_at": (soon - timedelta(hours=2)).isoformat()}
    assert client.post("/reminders", headers=signed_in, json=old).status_code == 422
    client.post("/reminders/cancel", headers=signed_in, json={"endpoint": ENDPOINT})
    with database.SessionLocal() as db:
        assert db.query(models.Reminder).count() == 0
