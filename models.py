from sqlalchemy import JSON, Column, DateTime, Float, ForeignKey, Integer, String, UniqueConstraint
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
