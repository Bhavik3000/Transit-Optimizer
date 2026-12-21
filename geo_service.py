"""Address search via OpenStreetMap Nominatim (free, no key; 1 request/second policy)."""
from __future__ import annotations

import logging

import httpx

import config
from cache import TTLCache

logger = logging.getLogger(__name__)
_cache = TTLCache(ttl_seconds=24 * 3600)

NOMINATIM = "https://nominatim.openstreetmap.org/search"
HEADERS = {"User-Agent": "TransitOptimizer/2.0 (student commute planner)"}


class GeoService:
    @staticmethod
    async def search(query: str, limit: int = 5) -> list[dict]:
        query = (query or "").strip()
        if len(query) < 3:
            return []
        key = (query.lower(), limit)

        async def fetch():
            params = {
                "q": query, "format": "jsonv2", "limit": limit, "addressdetails": 0,
                # Prefer, but do not require, results in the home region.
                "viewbox": config.SEARCH_VIEWBOX, "countrycodes": config.SEARCH_COUNTRY,
            }
            async with httpx.AsyncClient(timeout=8.0, headers=HEADERS) as client:
                res = await client.get(NOMINATIM, params=params)
                res.raise_for_status()
                return [
                    {"label": r.get("name") or r["display_name"].split(",")[0],
                     "address": r["display_name"], "lat": float(r["lat"]), "lon": float(r["lon"])}
                    for r in res.json()
                ]

        try:
            return await _cache.get_or_fetch(key, fetch)
        except Exception as exc:
            logger.warning("Geocoding failed: %s", exc)
            return []

    @staticmethod
    async def get_coordinates(address: str):
        results = await GeoService.search(address, limit=1)
        if results:
            return results[0]["lat"], results[0]["lon"]
        return None, None
