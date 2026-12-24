from datetime import datetime, timezone

from sqlalchemy import (
    JSON, Boolean, Column, Date, DateTime, Float, ForeignKey, Integer, String, TypeDecorator, UniqueConstraint,
)
from sqlalchemy.sql import func
from database import Base

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True)
    name = Column(String)
    
    # The Legacy Stop IDs (Needed for the Chat feature)
    home_stop_id = Column(String, default="s-c2b2j3t111-eastboundw49ave~balsamst") 
    ubc_stop_id = Column(String, default="s-c2b2j9x0c8-westboundw49ave~wiltshirest")

    # New Spatial Awareness Columns (Needed for the Proactive AI)
    home_address = Column(String, nullable=True)
    home_lat = Column(Float, nullable=True)
    home_lon = Column(Float, nullable=True)
    
    school_address = Column(String, nullable=True)
    school_lat = Column(Float, nullable=True)
    school_lon = Column(Float, nullable=True)

class CommuteLog(Base):
    __tablename__ = "commute_logs"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, default=func.now())
    
    user_email = Column(String, index=True) 
    stop_id = Column(String, index=True)
    direction = Column(String)
    weather_temp = Column(String)
    user_question = Column(String)
    ai_recommendation = Column(String)


class Place(Base):
    """A saved place (Home, UBC, the gym...) with the stops the student pinned for it.

    board_stop: the stop they catch when LEAVING this place.
    alight_stop: the stop they get off at when GOING TO this place.
    Both are optional; when empty the planner picks the best pair itself.
    """
    __tablename__ = "places"
    __table_args__ = (UniqueConstraint("user_id", "kind", name="uq_place_user_kind"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    kind = Column(String(24), nullable=False)  # home | school | custom slug
    label = Column(String(60), nullable=False)
    address = Column(String(300), nullable=True)
    lat = Column(Float, nullable=False)
    lon = Column(Float, nullable=False)
    board_stop = Column(JSON, nullable=True)
    alight_stop = Column(JSON, nullable=True)

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "label": self.label, "address": self.address,
            "lat": self.lat, "lon": self.lon,
            "board_stop": self.board_stop, "alight_stop": self.alight_stop,
        }


class Preferences(Base):
    __tablename__ = "preferences"

    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    buffer_min = Column(Integer, default=5, nullable=False)        # arrive this early
    walk_pace = Column(String(10), default="normal", nullable=False)  # relaxed | normal | brisk
    remind_before_min = Column(Integer, default=5, nullable=False)  # heads-up before leave time

    def to_dict(self) -> dict:
        return {"buffer_min": self.buffer_min, "walk_pace": self.walk_pace,
                "remind_before_min": self.remind_before_min}



class CalendarFeed(Base):
    """A subscribed .ics feed (Apple, Outlook, Canvas...). The URL often contains a
    private token, so it is never sent back to the browser in full."""
    __tablename__ = "calendar_feeds"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    label = Column(String(60), nullable=False)
    url = Column(String(2000), nullable=False)

    def to_dict(self) -> dict:
        from urllib.parse import urlsplit
        return {"id": self.id, "label": self.label, "host": urlsplit(self.url).hostname}


class UTCDateTime(TypeDecorator):
    """Aware datetimes in Python, plain UTC in the database (SQLite has no time zones)."""
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        return None if value is None else value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect):
        return None if value is None else value.replace(tzinfo=timezone.utc)


class WeeklyClass(Base):
    """A class typed in by hand: "CPSC 310, Mon/Wed/Fri, 9:30 to 10:30, until Apr 9"."""
    __tablename__ = "weekly_classes"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    title = Column(String(80), nullable=False)
    days = Column(JSON, nullable=False)          # [0, 2, 4]: Monday is 0
    start = Column(String(5), nullable=False)    # "09:30", campus time
    end = Column(String(5), nullable=False)
    until = Column(Date, nullable=True)          # last day of term
    location = Column(String(120), nullable=True)

    def to_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "days": self.days, "start": self.start, "end": self.end,
                "until": self.until.isoformat() if self.until else None, "location": self.location}


class PushSubscription(Base):
    """One browser or phone that gets leave alerts. Having at least one means alerts are on."""
    __tablename__ = "push_subscriptions"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    endpoint = Column(String(1000), unique=True, nullable=False)
    p256dh = Column(String(120), nullable=False)
    auth = Column(String(40), nullable=False)


class LeaveAlert(Base):
    """The commute to the first class of one day, and what has been sent about it."""
    __tablename__ = "leave_alerts"
    __table_args__ = (UniqueConstraint("user_id", "day", name="uq_alert_user_day"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    day = Column(Date, nullable=False)
    event_title = Column(String(120), nullable=False)
    event_start = Column(UTCDateTime, nullable=False)
    next_check_at = Column(UTCDateTime, index=True, nullable=True)  # empty: nothing left to do

    # The plan as of the last check.
    trip_id = Column(String(200), nullable=True)
    route = Column(String(60), nullable=True)
    board_name = Column(String(200), nullable=True)
    leave_at = Column(UTCDateTime, nullable=True)
    depart_at = Column(UTCDateTime, nullable=True)
    arrive_at = Column(UTCDateTime, nullable=True)
    stale = Column(Boolean, default=False, nullable=False)  # live times failed; using the last plan
    board_stop = Column(JSON(none_as_null=True), nullable=True)   # confirmed stops, reused to save requests
    alight_stop = Column(JSON(none_as_null=True), nullable=True)

    heads_up_sent_at = Column(UTCDateTime, nullable=True)  # last heads-up or change
    go_sent_at = Column(UTCDateTime, nullable=True)
    problem_sent_at = Column(UTCDateTime, nullable=True)
    problem = Column(String(300), nullable=True)

    def reset_plan(self, next_check_at: datetime) -> None:
        self.trip_id = self.route = self.board_name = self.problem = None
        self.leave_at = self.depart_at = self.arrive_at = None
        self.heads_up_sent_at = self.go_sent_at = self.problem_sent_at = None
        self.stale = False
        self.next_check_at = next_check_at

    def to_dict(self) -> dict:
        def iso(value):
            return value.isoformat() if value else None
        return {"title": self.event_title, "start": iso(self.event_start), "leave_at": iso(self.leave_at),
                "depart_at": iso(self.depart_at), "route": self.route, "board_stop": self.board_name,
                "problem": self.problem, "done": self.go_sent_at is not None}


class Reminder(Base):
    """One "Remind me" for one bus, sent only to the device that asked (see reminders.py)."""
    __tablename__ = "reminders"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    endpoint = Column(String(1000), unique=True, nullable=False)  # one reminder per device
    p256dh = Column(String(120), nullable=False)
    auth = Column(String(40), nullable=False)

    trip_id = Column(String(200), nullable=False)
    stop_id = Column(String(120), nullable=True)  # empty: no live times to follow
    route = Column(String(60), nullable=False)
    board_name = Column(String(200), nullable=False)
    leave_at = Column(UTCDateTime, nullable=False)
    depart_at = Column(UTCDateTime, nullable=False)
    remind_min = Column(Integer, nullable=False)

    next_check_at = Column(UTCDateTime, index=True, nullable=False)
    heads_up_sent_at = Column(UTCDateTime, nullable=True)
    go_sent_at = Column(UTCDateTime, nullable=True)
