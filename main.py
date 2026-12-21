from contextlib import asynccontextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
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
from trip_service import build_plan


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.check_required_env()
    database.init_db()
    engine.start()
    yield


app = FastAPI(title="Transit Optimizer API", version="2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_credentials=False,  # auth uses a bearer token, not cookies
    allow_methods=["GET", "POST", "PUT"],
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


def _now_local() -> str:
    return datetime.now(ZoneInfo(config.LOCAL_TZ)).strftime("%A %-I:%M %p")


# ---------- Public ----------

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


# The demo runs the real planner on generated buses, with no sign-in and no API keys spent.

@app.get("/demo/places")
def demo_places():
    return {"places": [dict(kind=k, **v, board_stop=None, alight_stop=None) for k, v in DEMO_PLACES.items()]}


@app.post("/demo/plan")
async def demo_plan(body: PlanRequest, request: Request):
    demo_limiter.check(request.client.host if request.client else "anon")
    return await build_plan(
        DemoTransit, body.origin.model_dump(), body.destination.model_dump(), _aware(body.arrive_by),
        body.target_label, _stop_dict(body.board_stop), _stop_dict(body.alight_stop),
        buffer_min=5 if body.buffer_min is None else body.buffer_min, pace=body.walk_pace or "normal",
        tz=_tz(body.tz),
    )


@app.get("/demo/stops/nearby")
async def demo_stops(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)):
    return {"stops": await DemoTransit.nearby_stops(lat, lon, 800)}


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
    return place.to_dict()


@app.put("/preferences")
def save_preferences(
    body: PreferencesIn,
    user: models.User = Depends(get_current_user), db: Session = Depends(database.get_db),
):
    prefs = _prefs(db, user)
    prefs.buffer_min, prefs.walk_pace, prefs.remind_before_min = body.buffer_min, body.walk_pace, body.remind_before_min
    db.commit()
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
    )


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
    reply = AIService.explain(request.plan, request.question, request.events, _now_local())

    rec = (request.plan or {}).get("recommended") or {}
    db.add(models.CommuteLog(
        user_email=user.email,
        stop_id=((request.plan or {}).get("board_stop") or {}).get("id"),
        direction=((request.plan or {}).get("destination") or {}).get("label") or request.direction,
        weather_temp=str(((request.plan or {}).get("weather") or {}).get("temp_c") or request.weather),
        user_question=request.question,
        ai_recommendation=reply,
    ))
    db.commit()
    return {"reply": reply, "grounded_on": rec.get("trip_id")}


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
