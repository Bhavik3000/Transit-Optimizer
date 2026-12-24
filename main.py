import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

import config
import database
import models
from ai_service import AIService
from auth import (
    RateLimiter,
    chat_limiter,
    create_session_token,
    get_current_user,
    verify_google_credential,
)
from calendar_service import CalendarService
from demo_transit import DEMO_PLACES, DemoTransit
from geo_service import GeoService
from proactive_engine import engine
from transit_service import TransitService
from trip_service import TIMETABLE_STOP, build_plan, plan_day
from schedule_transit import ScheduleTransit
import alerts
import calendar_feeds
import push_service
import routes_service
from push_service import push


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.check_required_env()
    database.init_db()
    engine.start()
    loading = asyncio.create_task(routes_service.store.get())  # don't delay startup for the timetable
    yield
    loading.cancel()
    engine.stop()


app = FastAPI(title="Transit Optimizer API", version="2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_origin_regex=config.ALLOWED_ORIGIN_REGEX,
    allow_credentials=False,  # auth uses a bearer token, not cookies
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

demo_limiter = RateLimiter(config.DEMO_LIMIT_PER_HOUR)


# ---------- Request bodies ----------

class LoginRequest(BaseModel):
    # The Google Sign-In ID token ("credential"). Verified server-side; email and
    # name are read from its claims, never trusted from the request body.
    credential: str


class Stop(BaseModel):
    id: str = Field(max_length=120)
    name: str = Field(max_length=200)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    routes: list[str] = []


class Point(BaseModel):
    label: str = Field(default="", max_length=60)
    address: str | None = Field(default=None, max_length=300)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class PlaceIn(Point):
    board_stop: Stop | None = None
    alight_stop: Stop | None = None


class PlanRequest(BaseModel):
    origin: Point
    destination: Point
    arrive_by: datetime | None = None
    target_label: str | None = Field(default=None, max_length=120)
    board_stop: Stop | None = None
    alight_stop: Stop | None = None
    # Optional overrides; signed-in users default to their saved preferences.
    buffer_min: int | None = Field(default=None, ge=0, le=30)
    walk_pace: str | None = Field(default=None, pattern="^(relaxed|normal|brisk)$")
    # The device's IANA time zone, so the plain-language summary matches the clock on screen.
    tz: str | None = Field(default=None, max_length=64)
    depart_after: datetime | None = None
    exam_mode: bool = False


class RoutesRequest(PlanRequest):
    # Name to look for ("starbucks"), or "coffee" for any coffee shop. Leave out for no stop.
    coffee: str | None = Field(default=None, max_length=60)
    coffee_min: int = Field(default=10, ge=3, le=60)


class DayLeg(BaseModel):
    origin: Point
    destination: Point
    arrive_by: datetime | None = None
    depart_after: datetime | None = None
    label: str | None = Field(default=None, max_length=120)


class DayPlanRequest(BaseModel):
    legs: list[DayLeg] = Field(min_length=1, max_length=6)
    buffer_min: int | None = Field(default=None, ge=0, le=30)
    walk_pace: str | None = Field(default=None, pattern="^(relaxed|normal|brisk)$")
    tz: str | None = Field(default=None, max_length=64)


class FeedIn(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    label: str | None = Field(default=None, max_length=60)


class IcsIn(BaseModel):
    ics: str = Field(min_length=10, max_length=2_000_000)
    tz: str | None = Field(default=None, max_length=64)


_CLOCK = r"^([01]\d|2[0-3]):[0-5]\d$"


class WeeklyClassIn(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    days: list[int] = Field(min_length=1, max_length=7)  # Monday is 0
    start: str = Field(pattern=_CLOCK)
    end: str = Field(pattern=_CLOCK)
    until: date | None = None
    location: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def check(self):
        self.days = sorted(set(self.days))
        if not all(0 <= d <= 6 for d in self.days):
            raise ValueError("days must be 0 (Monday) to 6 (Sunday)")
        if self.end <= self.start:
            raise ValueError("a class must end after it starts")
        return self


class PushKeys(BaseModel):
    p256dh: str = Field(max_length=120)
    auth: str = Field(max_length=40)


class PushSubscriptionIn(BaseModel):
    endpoint: str = Field(max_length=1000)
    keys: PushKeys


class PushEndpoint(BaseModel):
    endpoint: str = Field(max_length=1000)


class ReminderIn(BaseModel):
    subscription: PushSubscriptionIn
    trip_id: str = Field(max_length=200)
    stop_id: str | None = Field(default=None, max_length=120)
    route: str = Field(max_length=60)
    board_name: str = Field(max_length=200)
    leave_at: datetime
    depart_at: datetime


class PreferencesIn(BaseModel):
    buffer_min: int = Field(default=5, ge=0, le=30)
    walk_pace: str = Field(default="normal", pattern="^(relaxed|normal|brisk)$")
    remind_before_min: int = Field(default=5, ge=0, le=30)


class SettingsRequest(BaseModel):
    home_address: str
    school_address: str


class CalendarSyncRequest(BaseModel):
    access_token: str


class ChatRequest(BaseModel):
    question: str = Field(max_length=500)
    plan: dict | None = None
    events: list = []
    # Legacy fields from the first version of the app; accepted, unused.
    weather: str = ""
    direction: str = ""


# ---------- Helpers ----------

def _prefs(db: Session, user: models.User) -> models.Preferences:
    prefs = db.get(models.Preferences, user.id)
    if prefs is None:
        prefs = models.Preferences(user_id=user.id, buffer_min=5, walk_pace="normal", remind_before_min=5)
        db.add(prefs)
        db.commit()
    return prefs


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=ZoneInfo(config.LOCAL_TZ))


def _stop_dict(stop: Stop | dict | None) -> dict | None:
    if stop is None:
        return None
    return stop.model_dump() if isinstance(stop, Stop) else stop


def _tz(name: str | None) -> str:
    if name:
        try:
            ZoneInfo(name)
            return name
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return config.LOCAL_TZ


def _replan_alerts(db: Session, user: models.User, forget_stops: bool = False) -> None:
    alerts.invalidate(db, user.id, datetime.now(timezone.utc), forget_stops)
    engine.poke()


def _now_local() -> str:
    return datetime.now(ZoneInfo(config.LOCAL_TZ)).strftime("%A %-I:%M %p")


# ---------- Public ----------

@app.get("/health")
def health():
    """Cheap liveness check for Render's health check and the frontend's warm-up ping."""
    return {"ok": True}


@app.get("/")
def read_root():
    return {"status": "Online", "message": "Transit Optimizer API is running", "version": app.version}


@app.post("/login")
def login_user(request: LoginRequest, db: Session = Depends(database.get_db)):
    claims = verify_google_credential(request.credential)
    email = claims["email"]
    name = claims.get("name") or email

    user = db.query(models.User).filter(models.User.email == email).first()
    if not user:
        user = models.User(email=email, name=name)
        db.add(user)
        db.commit()
        db.refresh(user)

    return {
        "status": "success",
        "session_token": create_session_token(user.email),
        "name": user.name,
        "home_stop": user.home_stop_id,
        "ubc_stop": user.ubc_stop_id,
    }


# The demo runs the real planner with no sign-in and no API keys spent: on TransLink's timetable
# during the day, and on simulated buses overnight or when the timetable isn't loaded.

async def demo_transit():
    tt = await routes_service.store.get()
    if tt and 6 <= datetime.now(tt.tz).hour < 22:
        return ScheduleTransit(tt)
    return DemoTransit


async def _routes(provider, body: RoutesRequest, buffer_min: int, pace: str) -> dict:
    return await routes_service.compare(provider, routes_service.Request(
        body.origin.model_dump(), body.destination.model_dump(), _aware(body.arrive_by), _aware(body.depart_after),
        buffer_min, pace, datetime.now(timezone.utc), body.exam_mode), body.coffee, body.coffee_min)


@app.get("/demo/places")
def demo_places():
    return {"places": [dict(kind=k, **v, board_stop=None, alight_stop=None) for k, v in DEMO_PLACES.items()]}


@app.post("/demo/plan")
async def demo_plan(body: PlanRequest, request: Request):
    demo_limiter.check(request.client.host if request.client else "anon")
    return await build_plan(
        await demo_transit(), body.origin.model_dump(), body.destination.model_dump(), _aware(body.arrive_by),
        body.target_label, _stop_dict(body.board_stop), _stop_dict(body.alight_stop),
        buffer_min=5 if body.buffer_min is None else body.buffer_min, pace=body.walk_pace or "normal",
        tz=_tz(body.tz), depart_after=_aware(body.depart_after), robust=body.exam_mode,
    )


@app.post("/demo/routes")
async def demo_routes(body: RoutesRequest, request: Request):
    demo_limiter.check(request.client.host if request.client else "anon")
    provider = await demo_transit()
    if provider is DemoTransit:  # real routes next to simulated buses would contradict each other
        return {"available": False, "routes": [], "coffee": None}
    return await _routes(provider, body, 5 if body.buffer_min is None else body.buffer_min, body.walk_pace or "normal")


def _legs(body: DayPlanRequest) -> list[dict]:
    return [{"origin": leg.origin.model_dump(), "destination": leg.destination.model_dump(),
             "arrive_by": _aware(leg.arrive_by), "depart_after": _aware(leg.depart_after),
             "label": leg.label} for leg in body.legs]


@app.post("/demo/plan/day")
async def demo_plan_day(body: DayPlanRequest, request: Request):
    demo_limiter.check(request.client.host if request.client else "anon")
    return {"legs": await plan_day(await demo_transit(), _legs(body), 5 if body.buffer_min is None else body.buffer_min,
                                   body.walk_pace or "normal", _tz(body.tz))}


@app.post("/calendar/parse")
def parse_calendar_file(body: IcsIn, request: Request):
    """Read an uploaded .ics file. Nothing is fetched or stored, so no sign-in is needed."""
    demo_limiter.check(request.client.host if request.client else "anon")
    return {"events": calendar_feeds.parse_ics(body.ics, source="file", tz_name=_tz(body.tz))}


@app.get("/features")
def features():
    """Lets the frontend show or hide features that need server keys."""
    uptime = datetime.now(timezone.utc) - engine.started_at
    return {"push": push.enabled, "vapid_public_key": push.public_key or None, "buddies": False,
            "assistant": AIService.last_status,  # "ok", or why the last question failed
            # Hours without a restart mean the keep-awake ping works and alerts can fire.
            "awake_min": int(uptime.total_seconds() // 60)}


@app.get("/demo/stops/nearby")
async def demo_stops(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)):
    return {"stops": await (await demo_transit()).nearby_stops(lat, lon, 800)}


# ---------- Signed in ----------

@app.get("/me")
def me(user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db)):
    places = db.query(models.Place).filter(models.Place.user_id == user.id).all()
    return {"name": user.name, "places": [p.to_dict() for p in places],
            "preferences": _prefs(db, user).to_dict()}


@app.put("/places/{kind}")
def save_place(
    kind: str, body: PlaceIn,
    user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db),
):
    kind = kind.lower()
    if not kind.isalnum() or len(kind) > 24:
        raise HTTPException(422, "Place name must be letters and numbers only")
    place = db.query(models.Place).filter_by(user_id=user.id, kind=kind).first()
    if place is None:
        if db.query(models.Place).filter_by(user_id=user.id).count() >= 8:
            raise HTTPException(422, "You can save up to 8 places")
        place = models.Place(user_id=user.id, kind=kind)
        db.add(place)
    place.label = body.label or kind.title()
    place.address = body.address
    place.lat, place.lon = body.lat, body.lon
    place.board_stop = _stop_dict(body.board_stop)
    place.alight_stop = _stop_dict(body.alight_stop)
    db.commit()
    _replan_alerts(db, user, forget_stops=True)
    return place.to_dict()


@app.put("/preferences")
def save_preferences(
    body: PreferencesIn,
    user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db),
):
    prefs = _prefs(db, user)
    prefs.buffer_min, prefs.walk_pace, prefs.remind_before_min = body.buffer_min, body.walk_pace, body.remind_before_min
    db.commit()
    _replan_alerts(db, user)
    return prefs.to_dict()


@app.get("/geocode")
async def geocode(q: str = Query(min_length=3, max_length=200), user: models.User = Depends(get_current_user)):
    return {"results": await GeoService.search(q)}


@app.get("/stops/nearby")
async def stops_nearby(
    lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180),
    user: models.User = Depends(get_current_user),
):
    return {"stops": await TransitService.nearby_stops(lat, lon, 800)}


@app.post("/plan")
async def plan(
    body: PlanRequest,
    user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db),
):
    prefs = _prefs(db, user)
    return await build_plan(
        TransitService, body.origin.model_dump(), body.destination.model_dump(), _aware(body.arrive_by),
        body.target_label, _stop_dict(body.board_stop), _stop_dict(body.alight_stop),
        buffer_min=prefs.buffer_min if body.buffer_min is None else body.buffer_min,
        pace=body.walk_pace or prefs.walk_pace, tz=_tz(body.tz),
        depart_after=_aware(body.depart_after), robust=body.exam_mode,
    )


@app.post("/routes")
async def routes(
    body: RoutesRequest,
    user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db),
):
    """Different ways to make the trip, transfers included, and what a coffee stop adds to it."""
    prefs = _prefs(db, user)
    return await _routes(TransitService, body, prefs.buffer_min if body.buffer_min is None else body.buffer_min,
                         body.walk_pace or prefs.walk_pace)


@app.post("/plan/day")
async def plan_day_endpoint(
    body: DayPlanRequest,
    user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db),
):
    prefs = _prefs(db, user)
    return {"legs": await plan_day(
        TransitService, _legs(body), prefs.buffer_min if body.buffer_min is None else body.buffer_min,
        body.walk_pace or prefs.walk_pace, _tz(body.tz))}


@app.get("/calendar/feeds")
def list_feeds(user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db)):
    return {"feeds": [f.to_dict() for f in db.query(models.CalendarFeed).filter_by(user_id=user.id)]}


@app.post("/calendar/feeds")
async def add_feed(body: FeedIn, user: models.User = Depends(get_current_user),
                   db: Session = Depends(database.get_db)):
    url = calendar_feeds.normalize_url(body.url)
    if db.query(models.CalendarFeed).filter_by(user_id=user.id).count() >= 5:
        raise HTTPException(422, "You can subscribe to up to 5 calendars")
    label = body.label or calendar_feeds.provider_hint(url)
    events = await calendar_feeds.events_from_feed(url, label)  # validates before saving
    feed = models.CalendarFeed(user_id=user.id, label=label, url=url)
    db.add(feed)
    db.commit()
    engine.poke()
    return {**feed.to_dict(), "events_found": len(events)}


@app.delete("/calendar/feeds/{feed_id}")
def delete_feed(feed_id: int, user: models.User = Depends(get_current_user),
                db: Session = Depends(database.get_db)):
    feed = db.query(models.CalendarFeed).filter_by(id=feed_id, user_id=user.id).first()
    if feed is None:
        raise HTTPException(404, "Calendar not found")
    db.delete(feed)
    db.commit()
    engine.poke()
    return {"deleted": feed_id}


@app.get("/calendar/events")
async def calendar_events(user: models.User = Depends(get_current_user),
                          db: Session = Depends(database.get_db)):
    """Upcoming events from the weekly classes and every subscribed feed, merged.
    A broken feed is reported, not fatal."""
    feeds = db.query(models.CalendarFeed).filter_by(user_id=user.id).all()
    now = datetime.now(timezone.utc)
    classes = db.query(models.WeeklyClass).filter_by(user_id=user.id).all()
    events = [e for e in alerts.timetable_events(classes, now.astimezone(ZoneInfo(config.LOCAL_TZ)).date(), 3)
              if now - timedelta(hours=1) < datetime.fromisoformat(e["start"]) < now + timedelta(hours=36)]
    problems = []
    for feed in feeds:
        try:
            events += await calendar_feeds.events_from_feed(feed.url, feed.label)
        except HTTPException as exc:
            problems.append({"id": feed.id, "label": feed.label, "error": exc.detail})
    events.sort(key=lambda e: datetime.fromisoformat(e["start"]))
    return {"events": events[:50], "problems": problems}


@app.get("/classes")
def list_classes(user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db)):
    rows = db.query(models.WeeklyClass).filter_by(user_id=user.id).order_by(models.WeeklyClass.start)
    return {"classes": [c.to_dict() for c in rows]}


@app.post("/classes")
def add_class(body: WeeklyClassIn, user: models.User = Depends(get_current_user),
              db: Session = Depends(database.get_db)):
    if db.query(models.WeeklyClass).filter_by(user_id=user.id).count() >= 30:
        raise HTTPException(422, "You can add up to 30 classes")
    row = models.WeeklyClass(user_id=user.id, **body.model_dump())
    db.add(row)
    db.commit()
    engine.poke()
    return row.to_dict()


@app.delete("/classes/{class_id}")
def delete_class(class_id: int, user: models.User = Depends(get_current_user),
                 db: Session = Depends(database.get_db)):
    if not db.query(models.WeeklyClass).filter_by(id=class_id, user_id=user.id).delete():
        raise HTTPException(404, "Class not found")
    db.commit()
    engine.poke()
    return {"deleted": class_id}


# ---------- Leave alerts (Web Push) ----------

push_test_limiter = RateLimiter(10)


@app.get("/alerts")
async def alert_status(user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db)):
    """What the setup screen shows: is everything in place, and what is the next alert?"""
    kinds = {k for (k,) in db.query(models.Place.kind).filter_by(user_id=user.id)}
    has_schedule = any(db.query(m.id).filter_by(user_id=user.id).first()
                       for m in (models.WeeklyClass, models.CalendarFeed))
    devices = db.query(models.PushSubscription).filter_by(user_id=user.id).count()
    upcoming = await alerts.sync_user(db, user.id, datetime.now(timezone.utc)) if has_schedule else None
    if upcoming is not None:
        engine.poke()
    return {"available": push.enabled, "devices": devices,
            "ready": {"home": "home" in kinds, "school": "school" in kinds, "schedule": has_schedule},
            "next": upcoming.to_dict() if upcoming else None}


@app.post("/push/subscribe")
def push_subscribe(body: PushSubscriptionIn, user: models.User = Depends(get_current_user),
                   db: Session = Depends(database.get_db)):
    if not push.enabled:
        raise HTTPException(501, "Leave alerts are not set up on this server yet.")
    if not push_service.is_valid_subscription(body.endpoint, body.keys.p256dh, body.keys.auth):
        raise HTTPException(422, "That doesn't look like a browser push subscription.")
    sub = db.query(models.PushSubscription).filter_by(endpoint=body.endpoint).first()
    if sub is None:
        if db.query(models.PushSubscription).filter_by(user_id=user.id).count() >= 10:
            raise HTTPException(422, "Alerts are already on for 10 devices")
        sub = models.PushSubscription(endpoint=body.endpoint)
        db.add(sub)
    # A shared browser belongs to whoever turned alerts on last.
    sub.user_id, sub.p256dh, sub.auth = user.id, body.keys.p256dh, body.keys.auth
    db.commit()
    engine.poke()
    return {"subscribed": True}


@app.post("/push/unsubscribe")
def push_unsubscribe(body: PushEndpoint, user: models.User = Depends(get_current_user),
                     db: Session = Depends(database.get_db)):
    db.query(models.PushSubscription).filter_by(endpoint=body.endpoint, user_id=user.id).delete()
    db.commit()
    return {"subscribed": False}


@app.post("/reminders")
def set_reminder(body: ReminderIn, user: models.User = Depends(get_current_user),
                 db: Session = Depends(database.get_db)):
    """Remind this device about one bus. A new reminder replaces the device's last one."""
    if not push.enabled:
        raise HTTPException(501, "Background reminders are not set up on this server yet.")
    sub = body.subscription
    if not push_service.is_valid_subscription(sub.endpoint, sub.keys.p256dh, sub.keys.auth):
        raise HTTPException(422, "That doesn't look like a browser push subscription.")
    now, leave_at, depart_at = datetime.now(timezone.utc), _aware(body.leave_at), _aware(body.depart_at)
    if not now - timedelta(minutes=1) <= leave_at <= now + timedelta(hours=48) or depart_at < leave_at:
        raise HTTPException(422, "That bus is no longer one you can be reminded about.")
    db.query(models.Reminder).filter_by(endpoint=sub.endpoint).delete()
    live = body.stop_id and not body.stop_id.startswith(TIMETABLE_STOP) and not body.trip_id.startswith("tt-")
    db.add(models.Reminder(
        user_id=user.id, endpoint=sub.endpoint, p256dh=sub.keys.p256dh, auth=sub.keys.auth,
        trip_id=body.trip_id, stop_id=body.stop_id if live else None, route=body.route, board_name=body.board_name,
        leave_at=leave_at, depart_at=depart_at, remind_min=_prefs(db, user).remind_before_min, next_check_at=now))
    db.commit()
    engine.poke()
    return {"reminding": True}


@app.post("/reminders/cancel")
def cancel_reminder(body: PushEndpoint, user: models.User = Depends(get_current_user),
                    db: Session = Depends(database.get_db)):
    db.query(models.Reminder).filter_by(endpoint=body.endpoint, user_id=user.id).delete()
    db.commit()
    return {"reminding": False}


@app.post("/push/test")
async def push_test(user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db)):
    push_test_limiter.check(user.email)
    message = {"kind": "test", "title": "Leave alerts are working", "tag": "test", "url": "./",
               "body": "This is how you'll hear from me when it's time to go."}
    reached, _ = await alerts.deliver(db, user.id, message, ttl=60)
    if not reached:
        raise HTTPException(502, "The notification couldn't be delivered. Turn alerts off and on again on this device.")
    return {"reached": reached}


@app.get("/transit/{stop_id}")
async def get_transit_estimates(stop_id: str, user: models.User = Depends(get_current_user)):
    return await TransitService.get_next_buses(stop_id)


@app.post("/chat")
async def chat_with_assistant(
    request: ChatRequest,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    chat_limiter.check(user.email)
    # The Gemini call blocks, so it runs in a thread: other students' requests and alerts keep moving.
    answer = await asyncio.to_thread(
        AIService.explain, request.plan, request.question, request.events, _now_local())

    rec = (request.plan or {}).get("recommended") or {}
    db.add(models.CommuteLog(
        user_email=user.email,
        stop_id=((request.plan or {}).get("board_stop") or {}).get("id"),
        direction=((request.plan or {}).get("destination") or {}).get("label") or request.direction,
        weather_temp=str(((request.plan or {}).get("weather") or {}).get("temp_c") or request.weather),
        user_question=request.question,
        ai_recommendation=answer.text or f"({answer.problem})",
    ))
    db.commit()
    # reply is null when Gemini failed: the app then answers from the plan itself.
    return {"reply": answer.text, "problem": answer.problem, "grounded_on": rec.get("trip_id")}


@app.post("/update-settings")
async def update_settings(
    request: SettingsRequest,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(database.get_db),
):
    """Legacy endpoint from v1; the app now saves places through PUT /places/{kind}."""
    user.home_address = request.home_address
    user.school_address = request.school_address
    home_coords = await GeoService.get_coordinates(request.home_address)
    school_coords = await GeoService.get_coordinates(request.school_address)
    if home_coords[0]:
        user.home_lat, user.home_lon = home_coords
    if school_coords[0]:
        user.school_lat, user.school_lon = school_coords
    db.commit()
    return {"message": "Spatial coordinates locked in!"}


@app.post("/sync-calendar")
async def sync_calendar(request: CalendarSyncRequest, user: models.User = Depends(get_current_user)):
    events = await CalendarService.get_upcoming_events(request.access_token)
    if not events:
        return {"message": "No upcoming events found or token invalid.", "events": []}
    return {"message": "Calendar synced successfully!", "events": events}
