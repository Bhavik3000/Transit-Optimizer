"""Leave alerts: set your schedule once, then get a push when it's time to go.

For each student with alerts on, the server finds the first class of each day,
plans the trip backwards from it, follows the chosen bus as live times change,
and sends at most a few notifications:

  heads-up      "Leave in 5 min for CPSC 310"   (the lead time is their preference)
  time to go    "Time to go: the 49 at 8:20"
  change        only after the heads-up, when the leave time moves by 2+ minutes
  problem       once, when no trustworthy plan could be made: silence would look
                like "nothing to worry about"

Three constraints shape the code:
- Each alert row records what was sent, and a send is claimed in the database
  first. Two overlapping server instances (during a deploy) can't both send it.
- Transitland's free plan has a monthly request limit, so stops that worked are
  reused (2 requests per check instead of about 14) and checks get closer
  together only as the leave time approaches.
- The free database sleeps when idle and has a monthly compute limit, so the
  engine remembers when the next check is due and skips the database until then.
"""
from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import calendar_feeds
import config
import models
import push_service
from push_service import push
from transit_service import TransitService
from trip_service import build_plan

logger = logging.getLogger(__name__)

LOOKAHEAD_DAYS = 7
FIRST_CHECK = timedelta(hours=3)        # before class: when live planning starts
PROBLEM_NOTICE = timedelta(hours=2)     # before class: when to admit there is no plan
CHECKPOINTS_MIN = (45, 20, 8)           # re-reads before the heads-up
GO_WINDOW_MIN = 1.0                     # "time to go" is sent in the last minute
MOVED_MIN = 2                           # smaller changes are not worth a buzz
MIN_CLASS = timedelta(minutes=10)       # shorter "events" are deadlines (Canvas), not classes
_ONLINE = re.compile(r"\b(online|virtual|zoom|webex|ms teams|microsoft teams|teams\.microsoft|meet\.google)\b", re.I)


# ---------- Which class is the commute for? ----------

def timetable_events(classes: Iterable[models.WeeklyClass], first_day: date, days: int) -> list[dict]:
    """Expand weekly classes into dated events, in the campus time zone."""
    tz = ZoneInfo(config.LOCAL_TZ)
    out = []
    for c in classes:
        for i in range(days):
            day = first_day + timedelta(days=i)
            if day.weekday() not in c.days or (c.until and day > c.until):
                continue
            start = datetime.combine(day, time.fromisoformat(c.start), tzinfo=tz)
            end = datetime.combine(day, time.fromisoformat(c.end), tzinfo=tz)
            out.append({"title": c.title, "start": start.isoformat(), "end": end.isoformat(),
                        "location": c.location, "source": "timetable"})
    out.sort(key=lambda e: e["start"])
    return out


def is_commutable(event: dict) -> bool:
    """A timed, in-person event. Skips deadlines (no duration) and online classes."""
    if not event.get("end"):
        return False
    length = datetime.fromisoformat(event["end"]) - datetime.fromisoformat(event["start"])
    return length >= MIN_CLASS and not _ONLINE.search(f"{event['title']} {event.get('location') or ''}")


def next_commute(events: list[dict], now: datetime) -> dict | None:
    """The next class that is the FIRST of its day.

    Later classes don't count: by then the student is already on campus.
    """
    tz = ZoneInfo(config.LOCAL_TZ)
    first: dict[date, dict] = {}
    for e in sorted(filter(is_commutable, events), key=lambda e: datetime.fromisoformat(e["start"])):
        first.setdefault(datetime.fromisoformat(e["start"]).astimezone(tz).date(), e)
    return next((e for e in first.values() if datetime.fromisoformat(e["start"]) > now), None)


async def schedule_events(db: Session, user_id: int, now: datetime) -> tuple[list[dict], bool]:
    """Every event in the coming week, from midnight today, and whether every calendar could be read."""
    tz = ZoneInfo(config.LOCAL_TZ)
    midnight = datetime.combine(now.astimezone(tz).date(), time(0), tzinfo=tz)
    classes = db.query(models.WeeklyClass).filter_by(user_id=user_id).all()
    events = timetable_events(classes, midnight.date(), LOOKAHEAD_DAYS)
    feeds = [(f.url, f.label) for f in db.query(models.CalendarFeed).filter_by(user_id=user_id)]
    db.commit()  # don't hold a database connection while calling other servers
    complete = True
    for url, label in feeds:
        try:
            events += await calendar_feeds.events_from_feed(url, label, now=midnight, hours=24 * LOOKAHEAD_DAYS)
        except Exception as exc:  # one broken calendar must not stop the others
            logger.warning("Calendar feed failed during alert sync: %s", type(exc).__name__)
            complete = False
    return events, complete


# ---------- Keeping the alert rows in step with the schedule ----------

def _place(db: Session, user_id: int, kind: str) -> models.Place | None:
    return db.query(models.Place).filter_by(user_id=user_id, kind=kind).first()


async def sync_user(db: Session, user_id: int, now: datetime) -> models.LeaveAlert | None:
    """Create or update the alert for this student's next commute, and return it."""
    events, complete = await schedule_events(db, user_id, now)
    event = next_commute(events, now)
    pending = db.query(models.LeaveAlert).filter(
        models.LeaveAlert.user_id == user_id, models.LeaveAlert.event_start > now)
    if event is None:
        if complete:  # class cancelled or removed; if a calendar was unreachable, keep the alert
            pending.delete()
            db.commit()
        return pending.first()

    start = datetime.fromisoformat(event["start"])
    day = start.astimezone(ZoneInfo(config.LOCAL_TZ)).date()
    alert = db.query(models.LeaveAlert).filter_by(user_id=user_id, day=day).first()
    if not complete and pending.first() is not None:
        # The missing calendar may hold an earlier class, so don't replace what we have.
        return pending.order_by(models.LeaveAlert.event_start).first()
    pending.filter(models.LeaveAlert.day != day).delete()
    if alert is None:
        alert = models.LeaveAlert(user_id=user_id, day=day)
        db.add(alert)
    db.query(models.LeaveAlert).filter(models.LeaveAlert.user_id == user_id,
                                       models.LeaveAlert.day < day - timedelta(days=30)).delete()
    alert.event_title = event["title"]
    if alert.event_start != start:
        alert.event_start = start
        alert.reset_plan(max(now, start - FIRST_CHECK))
    try:
        db.commit()
    except IntegrityError:  # the app and the background engine created it at the same moment
        db.rollback()
        alert = db.query(models.LeaveAlert).filter_by(user_id=user_id, day=day).first()
    return alert


def invalidate(db: Session, user_id: int, now: datetime, forget_stops: bool = False) -> None:
    """Preferences or places changed: plan again. Alerts already announced are left alone."""
    rows = db.query(models.LeaveAlert).filter(
        models.LeaveAlert.user_id == user_id, models.LeaveAlert.event_start > now,
        models.LeaveAlert.heads_up_sent_at.is_(None), models.LeaveAlert.go_sent_at.is_(None))
    for alert in rows:
        alert.reset_plan(max(now, alert.event_start - FIRST_CHECK))
    if forget_stops:
        db.query(models.LeaveAlert).filter_by(user_id=user_id).update({"board_stop": None, "alight_stop": None})
    db.commit()


# ---------- Planning ----------

class NoPlan(Exception):
    """No plan we would stake a student's morning on."""


async def _plan(db: Session, alert: models.LeaveAlert, now: datetime) -> dict:
    home, school = _place(db, alert.user_id, "home"), _place(db, alert.user_id, "school")
    if home is None or school is None:
        raise NoPlan("Save your Home and School first.")
    prefs = db.get(models.Preferences, alert.user_id)
    origin, dest = home.to_dict(), school.to_dict()
    pinned = home.board_stop is not None
    board, alight = alert.board_stop, alert.alight_stop
    if board is None or alight is None:
        # Yesterday's confirmed stops, so a normal morning costs few requests.
        last = (db.query(models.LeaveAlert)
                .filter(models.LeaveAlert.user_id == alert.user_id, models.LeaveAlert.board_stop.isnot(None),
                        models.LeaveAlert.alight_stop.isnot(None))
                .order_by(models.LeaveAlert.day.desc()).first())
        board, alight = (last.board_stop, last.alight_stop) if last else (None, None)
    kwargs = dict(arrive_by=alert.event_start, target_label=alert.event_title,
                  buffer_min=prefs.buffer_min if prefs else 5.0, pace=prefs.walk_pace if prefs else "normal", now=now)
    db.commit()

    async def attempt(b, a):
        plan = await build_plan(TransitService, origin, dest, board_stop=b, alight_stop=a, **kwargs)
        return plan, bool(plan["recommended"]) and (plan["stops_verified"] or pinned)

    good = False
    # A trip with a transfer has more than two stops, so it is always planned afresh.
    if board and alight:
        plan, good = await attempt(board, alight)
    if not good:
        plan, good = await attempt(home.board_stop, school.alight_stop)
    if not plan["recommended"]:
        raise NoPlan("I couldn't find a bus that gets you there.")
    if not good:
        raise NoPlan("I couldn't confirm which stop's buses go to your school. Pick your stop once and I'll remember it.")
    alert.board_stop, alert.alight_stop = (
        (plan["board_stop"], plan["alight_stop"])
        if plan["stops_verified"] and not plan.get("transfers") else (None, None))
    return plan


def _follow(alert: models.LeaveAlert, plan: dict) -> dict:
    """The bus to alert for. Once announced, stick with it unless it no longer works."""
    rec = plan["recommended"]
    if alert.heads_up_sent_at and alert.trip_id:
        same = next((o for o in plan["options"] if o["trip_id"] == alert.trip_id), None)
        if same and same["status"] != "missed" and (same["status"] != "late" or rec["status"] == "late"):
            return same
    return rec


# ---------- Wording ----------

def clock(dt: datetime) -> str:
    return dt.astimezone(ZoneInfo(config.LOCAL_TZ)).strftime("%-I:%M %p")


def _details(alert: models.LeaveAlert) -> str:
    text = f"Catch the {alert.route} at {clock(alert.depart_at)} from {alert.board_name}. "
    late = (alert.arrive_at - alert.event_start).total_seconds() / 60
    if late > 0:
        text += f"It gets you there about {clock(alert.arrive_at)}, {math.ceil(late)} min late: the earliest you can still make."
    else:
        text += f"You'll arrive about {clock(alert.arrive_at)}."
    if alert.stale:
        text += " Live times are unavailable, so this is from my last check."
    return text


def message(kind: str, title: str, body: str) -> dict:
    # The same tag means a newer alert replaces the older one instead of stacking up.
    return {"kind": kind, "title": title, "body": body, "tag": "leave", "url": "./"}


# ---------- Sending ----------

async def deliver(db: Session, user_id: int, message: dict, ttl: int) -> tuple[int, bool]:
    """Send to every device. Returns (devices reached, worth retrying)."""
    subs = [(s.id, s.endpoint, s.p256dh, s.auth)
            for s in db.query(models.PushSubscription).filter_by(user_id=user_id)]
    db.commit()
    reached, retry = 0, False
    for sub_id, endpoint, p256dh, auth in subs:
        result = await push.send(endpoint, p256dh, auth, message, ttl)
        if result == push_service.OK:
            reached += 1
        elif result == push_service.GONE:
            db.query(models.PushSubscription).filter_by(id=sub_id).delete()
            db.commit()
        elif result == push_service.RETRY:
            retry = True
    return reached, retry


async def _send_once(db: Session, alert: models.LeaveAlert, column: str, before: datetime | None,
                     now: datetime, message: dict, ttl: int) -> bool:
    """Claim the notification, then send it. Released again if no device could be reached.

    before: the column's value when this check began. If it has changed since,
    another server instance got there first and nothing is sent.
    """
    field = getattr(models.LeaveAlert, column)
    db.flush()
    claimed = db.execute(
        update(models.LeaveAlert).where(models.LeaveAlert.id == alert.id, field.is_(None) if before is None else field == before)
        .values({column: now}).execution_options(synchronize_session=False)).rowcount
    db.commit()
    if not claimed:
        return False
    if column != "problem_sent_at" and db.query(models.Reminder.id).filter_by(
            user_id=alert.user_id, trip_id=alert.trip_id).first():
        return True  # they pressed "Remind me" for this same bus: one buzz is enough
    reached, retry = await deliver(db, alert.user_id, message, ttl)
    if not reached and retry:
        setattr(alert, column, before)
        db.commit()
        return False
    return True


# ---------- One check of one alert ----------

@dataclass(frozen=True)
class Before:
    """What the student had been told when this check began."""
    trip_id: str | None
    leave_at: datetime | None
    announced_at: datetime | None


def next_check(now: datetime, leave_at: datetime, remind_min: int, announced: bool) -> datetime:
    if announced:
        # Follow the bus closely, but no closer than every 2 minutes.
        left = (leave_at - now).total_seconds() / 60
        go = leave_at - timedelta(minutes=GO_WINDOW_MIN)
        return max(now, min(go, now + timedelta(minutes=max(2.0, left / 3))))
    target = leave_at - timedelta(minutes=max(remind_min, GO_WINDOW_MIN))
    for minutes in CHECKPOINTS_MIN:
        at = target - timedelta(minutes=minutes)
        if at > now + timedelta(minutes=1):
            return at
    return max(now, target)


async def check_alert(db: Session, alert: models.LeaveAlert, now: datetime) -> None:
    if now >= alert.event_start or alert.go_sent_at is not None:
        alert.next_check_at = None
        db.commit()
        return
    prefs = db.get(models.Preferences, alert.user_id)
    remind = prefs.remind_before_min if prefs else 5
    before = Before(alert.trip_id, alert.leave_at, alert.heads_up_sent_at)

    try:
        plan = await _plan(db, alert, now)
    except (NoPlan, HTTPException) as exc:
        reason = str(exc) if isinstance(exc, NoPlan) else exc.detail
        await _handle_failure(db, alert, now, reason, remind, before, transient=not isinstance(exc, NoPlan))
        return
    pick = _follow(alert, plan)
    alert.stale, alert.problem = False, None
    alert.trip_id, alert.route = pick["trip_id"], pick["route"]
    alert.board_name = plan["board_stop"]["name"]
    for key in ("leave_at", "depart_at", "arrive_at"):
        setattr(alert, key, datetime.fromisoformat(pick[key]))
    db.commit()
    await _notify(db, alert, now, remind, before)


async def _notify(db, alert, now, remind, before: Before) -> None:
    left = (alert.leave_at - now).total_seconds() / 60
    title = alert.event_title
    ttl = max(60, int(left * 60) + 120)
    switched = bool(before.announced_at) and before.trip_id not in (None, alert.trip_id)
    moved = (alert.leave_at - before.leave_at).total_seconds() / 60 if before.announced_at and before.leave_at else 0

    if left <= GO_WINDOW_MIN:
        change = "Change of plan, leave now" if switched else "Time to go"
        await _send_once(db, alert, "go_sent_at", None, now,
                         message("go", f"{change} for {title}", _details(alert)), ttl)
        if alert.go_sent_at is not None:  # sent by us or by an overlapping instance
            alert.next_check_at = None
            db.commit()
            return
    elif before.announced_at is None:
        if remind and left <= remind:
            await _send_once(db, alert, "heads_up_sent_at", None, now,
                             message("heads_up", f"Leave in {round(left)} min for {title}", _details(alert)), ttl)
    elif switched or abs(moved) >= MOVED_MIN:
        if switched:
            text = f"Change of plan: leave at {clock(alert.leave_at)}"
        else:
            text = f"Your {alert.route} is running {'late' if moved > 0 else 'early'}: leave at {clock(alert.leave_at)}"
        await _send_once(db, alert, "heads_up_sent_at", before.announced_at, now,
                         message("change", text, _details(alert)), ttl)
    alert.next_check_at = max(now + timedelta(seconds=20),
                              next_check(now, alert.leave_at, remind, alert.heads_up_sent_at is not None))
    db.commit()


async def _handle_failure(db, alert, now, reason: str, remind: int, before: Before,
                          transient: bool) -> None:
    """Keep the last good plan if there is one; otherwise say so while there's still time."""
    alert.problem = reason
    if alert.leave_at and (alert.leave_at - now) > timedelta(minutes=-2):
        alert.stale = True
        db.commit()
        return await _notify(db, alert, now, remind, before)
    left = alert.event_start - now
    if left <= PROBLEM_NOTICE and alert.problem_sent_at is None:
        await _send_once(db, alert, "problem_sent_at", None, now, message(
            "problem", f"Check your trip to {alert.event_title} ({clock(alert.event_start)})",
            f"{reason} Open the app to plan it."), int(left.total_seconds()))
    # A failed search reads every nearby stop, so don't repeat it often.
    alert.next_check_at = now + timedelta(minutes=5 if transient and alert.problem_sent_at is None else 15)
    db.commit()
