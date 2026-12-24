"""Any calendar, through iCalendar (.ics).

Apple iCloud (public calendar link), Outlook (published calendar), Canvas
(the course calendar feed most universities provide), Proton, Fastmail and
Google all publish .ics feeds. One parser covers all of them, with no OAuth
app or API key per provider.

Staying up to date: a subscribed feed is re-read whenever a plan needs it
(cached 15 minutes), so changes in the source calendar show up on their own.

Safety: a feed URL comes from the user, so fetching it could be abused to
reach internal services (SSRF). We only allow http(s)/webcal, refuse hosts
that resolve to private, loopback or link-local addresses, follow no
redirects to such hosts, cap the size and time out quickly.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx
import icalendar
import recurring_ical_events
from fastapi import HTTPException

import config
from cache import TTLCache

logger = logging.getLogger(__name__)

MAX_BYTES = 2_000_000
MAX_REDIRECTS = 3
_cache = TTLCache(ttl_seconds=15 * 60, max_items=512)


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme == "webcal":
        scheme = "https"
    if scheme not in ("http", "https") or not parts.hostname:
        raise HTTPException(422, "Paste a calendar link that starts with https:// or webcal://")
    return urlunsplit((scheme, parts.netloc, parts.path, parts.query, ""))


def _host_is_public(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


async def _fetch(url: str) -> str:
    for _ in range(MAX_REDIRECTS + 1):
        host = urlsplit(url).hostname or ""
        if not await asyncio.to_thread(_host_is_public, host):
            raise HTTPException(422, "That calendar link points to a private address.")
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            async with client.stream("GET", url, headers={"Accept": "text/calendar"}) as res:
                if res.is_redirect and res.headers.get("location"):
                    url = normalize_url(str(res.url.join(res.headers["location"])))
                    continue
                if res.status_code != 200:
                    raise HTTPException(422, f"The calendar server answered {res.status_code}. Check the link is public.")
                body = b""
                async for chunk in res.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise HTTPException(422, "That calendar is too large (over 2 MB).")
                return body.decode(res.encoding or "utf-8", errors="replace")
    raise HTTPException(422, "Too many redirects.")


def _as_aware(value, tz: ZoneInfo) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=tz)
    if isinstance(value, date):
        return None  # all-day events are not something you commute to
    return None


def parse_ics(text: str, now: datetime | None = None, hours: int = 36, source: str = "ics",
              tz_name: str | None = None) -> list[dict]:
    """Expand recurring events (weekly lectures) and return the timed ones in the window."""
    now = now or datetime.now(timezone.utc)
    tz = ZoneInfo(tz_name or config.LOCAL_TZ)
    try:
        cal = icalendar.Calendar.from_ical(text)
    except ValueError as exc:
        raise HTTPException(422, "That doesn't look like a calendar file (.ics).") from exc
    window_end = now + timedelta(hours=hours)
    events = []
    for comp in recurring_ical_events.of(cal).between(now - timedelta(hours=1), window_end):
        start = _as_aware(comp.get("DTSTART").dt if comp.get("DTSTART") else None, tz)
        if start is None:
            continue
        end_prop = comp.get("DTEND")
        end = _as_aware(end_prop.dt, tz) if end_prop else None
        if end is None and comp.get("DURATION"):
            end = start + comp.get("DURATION").dt
        if comp.get("STATUS") and str(comp.get("STATUS")).upper() == "CANCELLED":
            continue
        events.append({
            "title": str(comp.get("SUMMARY") or "Busy")[:120],
            "start": start.isoformat(),
            "end": end.isoformat() if end else None,
            "location": str(comp.get("LOCATION"))[:200] if comp.get("LOCATION") else None,
            "source": source,
        })
    events.sort(key=lambda e: e["start"])
    return events[:50]


async def events_from_feed(url: str, label: str = "calendar", now: datetime | None = None,
                           hours: int = 36) -> list[dict]:
    url = normalize_url(url)
    text = await _cache.get_or_fetch(("ics", url), lambda: _fetch(url))
    return parse_ics(text, now=now, hours=hours, source=label)


def provider_hint(url: str) -> str:
    host = (urlsplit(normalize_url(url)).hostname or "").lower()
    if "icloud.com" in host:
        return "Apple Calendar"
    if "outlook" in host or "office365" in host or "live.com" in host:
        return "Outlook"
    if "instructure.com" in host or "canvas" in host:
        return "Canvas"
    if "google.com" in host:
        return "Google Calendar"
    return host or "Calendar"
