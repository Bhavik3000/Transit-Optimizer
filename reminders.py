"""One-off "Remind me" pushes for the trip on screen.

Phones pause web pages as soon as the screen locks, so a timer in the page can't
remind anyone. The browser hands the chosen bus to the server instead, and the
server sends the push. If the bus's live time moves, the reminder moves with it.

A reminder goes only to the device that asked for it, and doesn't turn on the
daily leave alerts (alerts.py).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.orm import Session

import alerts
import models
import push_service
from push_service import push

logger = logging.getLogger(__name__)

GIVE_UP = timedelta(minutes=5)  # after the leave time: a later "time to go" helps nobody


async def _follow(reminder: models.Reminder, now: datetime) -> float:
    """Shift the reminder by however much its bus moved. Returns the minutes moved."""
    if not reminder.stop_id:
        return 0.0  # a timetable trip: no live times to follow
    try:
        departures = await alerts.TransitService.departures(reminder.stop_id, 7200)
    except HTTPException:
        return 0.0  # keep the last known time
    bus = next((d for d in departures if d.trip_id == reminder.trip_id), None)
    if bus is None:
        return 0.0
    moved = bus.depart_at - reminder.depart_at
    if moved:
        reminder.depart_at = reminder.depart_at + moved
        reminder.leave_at = reminder.leave_at + moved
    return moved.total_seconds() / 60


async def _send(db: Session, reminder: models.Reminder, column: str, before: datetime | None, now: datetime,
                kind: str, title: str) -> None:
    """Claim, then send, so overlapping servers can't both send it (as in alerts.py)."""
    db.flush()
    field = getattr(models.Reminder, column)
    claimed = db.execute(
        update(models.Reminder)
        .where(models.Reminder.id == reminder.id, field.is_(None) if before is None else field == before)
        .values({column: now}).execution_options(synchronize_session=False)).rowcount
    db.commit()
    if not claimed:
        return
    body = f"Catch the {reminder.route} at {alerts.clock(reminder.depart_at)} from {reminder.board_name}."
    ttl = max(60, int((reminder.leave_at - now).total_seconds()) + 120)
    result = await push.send(reminder.endpoint, reminder.p256dh, reminder.auth,
                             alerts.message(kind, title, body), ttl)
    if result == push_service.RETRY:
        setattr(reminder, column, before)
        db.commit()


async def check(db: Session, reminder: models.Reminder, now: datetime) -> None:
    if reminder.go_sent_at is not None or now > reminder.leave_at + GIVE_UP:
        db.delete(reminder)
        db.commit()
        return
    announced = reminder.heads_up_sent_at
    moved = await _follow(reminder, now)
    db.commit()
    left = (reminder.leave_at - now).total_seconds() / 60
    if left <= alerts.GO_WINDOW_MIN:
        await _send(db, reminder, "go_sent_at", None, now, "go", "Time to go")
    elif announced is None and reminder.remind_min and left <= reminder.remind_min:
        await _send(db, reminder, "heads_up_sent_at", None, now, "heads_up", f"Leave in {round(left)} min")
    elif announced is not None and abs(moved) >= alerts.MOVED_MIN:
        await _send(db, reminder, "heads_up_sent_at", announced, now, "change",
                    f"Your {reminder.route} is running {'late' if moved > 0 else 'early'}: "
                    f"leave at {alerts.clock(reminder.leave_at)}")
    reminder.next_check_at = max(now + timedelta(seconds=20), alerts.next_check(
        now, reminder.leave_at, reminder.remind_min, reminder.heads_up_sent_at is not None))
    db.commit()
