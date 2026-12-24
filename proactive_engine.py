"""Runs the leave alerts in the background (see alerts.py for what they do).

A light timer ticks every 30 seconds. Almost every tick returns at once: the
engine remembers when the next check is due, so an idle night costs no database
or transit requests. The timer only lives while the server is awake, so free
hosting that sleeps needs an outside ping to /health (see DEPLOY.md).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

import alerts
import database
import models
import reminders
from push_service import push

logger = logging.getLogger(__name__)

TICK_SECONDS = 30
SYNC_EVERY = timedelta(minutes=30)  # how soon a calendar change is noticed


class ProactiveEngine:
    def __init__(self, session_factory=None):
        self._session_factory = session_factory or (lambda: database.SessionLocal())
        self._scheduler: AsyncIOScheduler | None = None
        self._lock = asyncio.Lock()
        self._poked = True
        self._wake_at = datetime.min.replace(tzinfo=timezone.utc)
        self._sync_at = self._wake_at
        self.started_at = datetime.now(timezone.utc)

    def start(self) -> None:
        if not push.enabled:
            logger.warning("Leave alerts are off: VAPID_PRIVATE_KEY is not set.")
            return
        self._scheduler = AsyncIOScheduler(timezone="UTC")
        self._scheduler.add_job(self.tick, "interval", seconds=TICK_SECONDS, coalesce=True,
                                max_instances=1, misfire_grace_time=TICK_SECONDS)
        self._scheduler.start()

    def stop(self) -> None:
        if self._scheduler:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None

    def poke(self) -> None:
        """Something changed (a class, a place, a device): look at the database on the next tick."""
        self._poked = True

    async def tick(self, now: datetime | None = None) -> bool:
        """Returns whether there was anything to do."""
        now = now or datetime.now(timezone.utc)
        if self._lock.locked() or (now < self._wake_at and not self._poked):
            return False
        async with self._lock:
            poked, self._poked = self._poked, False
            db = self._session_factory()
            try:
                # Due alerts first: a slow calendar server must not delay "time to go".
                await self._run_due(db, now)
                if poked or now >= self._sync_at:
                    await self._sync_all(db, now)
                    self._sync_at = now + SYNC_EVERY
                    await self._run_due(db, now)
                upcoming = (db.query(models.LeaveAlert.next_check_at)
                            .filter(models.LeaveAlert.next_check_at.isnot(None), self._has_device())
                            .order_by(models.LeaveAlert.next_check_at).first())
                reminder = db.query(models.Reminder.next_check_at).order_by(models.Reminder.next_check_at).first()
                self._wake_at = min([self._sync_at, *(row[0] for row in (upcoming, reminder) if row)])
            except Exception:
                logger.exception("Leave alert tick failed; trying again on the next one")
                self._poked = True
            finally:
                db.close()
        return True

    @staticmethod
    def _has_device():
        return models.LeaveAlert.user_id.in_(
            select(models.PushSubscription.user_id))

    async def _run_due(self, db, now: datetime) -> None:
        for (reminder_id,) in db.query(models.Reminder.id).filter(models.Reminder.next_check_at <= now).all():
            try:
                reminder = db.get(models.Reminder, reminder_id)
                if reminder is not None:
                    await reminders.check(db, reminder, now)
            except Exception:
                logger.exception("Reminder %s failed", reminder_id)
                db.rollback()
                db.query(models.Reminder).filter_by(id=reminder_id).update(
                    {"next_check_at": now + timedelta(minutes=1)})
                db.commit()
        due = [row.id for row in db.query(models.LeaveAlert.id).filter(
            models.LeaveAlert.next_check_at <= now, self._has_device())]
        for alert_id in due:
            try:
                alert = db.get(models.LeaveAlert, alert_id)
                if alert is not None:
                    await alerts.check_alert(db, alert, now)
            except Exception:
                logger.exception("Leave alert %s failed", alert_id)
                db.rollback()
                db.query(models.LeaveAlert).filter_by(id=alert_id).update(
                    {"next_check_at": now + timedelta(minutes=2)})
                db.commit()

    async def _sync_all(self, db, now: datetime) -> None:
        user_ids = [row[0] for row in db.query(models.PushSubscription.user_id).distinct()]
        for user_id in user_ids:
            try:
                await alerts.sync_user(db, user_id, now)
            except Exception:
                logger.exception("Schedule sync failed for user %s", user_id)
                db.rollback()


engine = ProactiveEngine()
