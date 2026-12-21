"""Weather at the trip origin, from Open-Meteo (free, no key)."""
from __future__ import annotations

import logging

import httpx

from cache import TTLCache
from planner import Weather

logger = logging.getLogger(__name__)
_cache = TTLCache(ttl_seconds=600)

_CODES = {
    0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle", 61: "Light rain", 63: "Rain",
    65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain", 71: "Light snow", 73: "Snow",
    75: "Heavy snow", 77: "Snow grains", 80: "Showers", 81: "Showers", 82: "Heavy showers",
    85: "Snow showers", 86: "Snow showers", 95: "Thunderstorm", 96: "Thunderstorm", 99: "Thunderstorm",
}


def describe(code: int | None) -> str:
    return _CODES.get(code, "") if code is not None else ""


async def get_weather(lat: float, lon: float) -> Weather | None:
    key = (round(lat, 2), round(lon, 2))

    async def fetch():
        url = "https://api.open-meteo.com/v1/forecast"
        params = {
            "latitude": lat, "longitude": lon,
            "current": "temperature_2m,precipitation,weather_code,wind_speed_10m",
            "hourly": "precipitation_probability", "forecast_hours": 3, "timezone": "auto",
        }
        async with httpx.AsyncClient(timeout=6.0) as client:
            res = await client.get(url, params=params)
            res.raise_for_status()
            data = res.json()
        cur = data.get("current") or {}
        probs = [p for p in (data.get("hourly") or {}).get("precipitation_probability", []) if p is not None]
        code = cur.get("weather_code")
        w = Weather(
            temp_c=cur.get("temperature_2m"),
            precip_mm=cur.get("precipitation") or 0.0,
            wind_kmh=cur.get("wind_speed_10m") or 0.0,
            code=code,
            summary=describe(code),
            rain_chance=max(probs) if probs else None,
        )
        return w

    try:
        return await _cache.get_or_fetch(key, fetch)
    except Exception as exc:  # weather is a nice-to-have; never fail a plan over it
        logger.warning("Weather unavailable: %s", exc)
        return None
