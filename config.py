"""Central configuration. Every secret comes from the environment, never from code."""
import os
import zoneinfo

from dotenv import load_dotenv

load_dotenv()

# The OAuth client ID is public (it ships in the frontend), so a default is fine.
DEFAULT_GOOGLE_CLIENT_ID = "587589370747-hhhn90kv03r8vno3hkn2olcobaahi5an.apps.googleusercontent.com"

REQUIRED_VARS = ("GEMINIAI_API_KEY", "TRANSITLAND_API_KEY", "SESSION_SECRET")


def require(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def check_required_env() -> None:
    """Fail at startup, with one clear message, if any secret is missing."""
    missing = [name for name in REQUIRED_VARS if not os.getenv(name)]
    if missing:
        raise RuntimeError(
            "Missing required environment variables: " + ", ".join(missing)
            + ". See .env.example."
        )


GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", DEFAULT_GOOGLE_CLIENT_ID)

# Comma-separated list of frontend origins allowed to call the API,
# e.g. "https://your-app.vercel.app,http://localhost:5500"
ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.getenv(
        "ALLOWED_ORIGINS", "http://localhost:5500,http://127.0.0.1:5500"
    ).split(",")
    if origin.strip()
]

# Optional regex for extra origins, e.g. Vercel preview deployments:
#   https://transit-optimizer-[a-z0-9-]+\.vercel\.app
ALLOWED_ORIGIN_REGEX = os.getenv("ALLOWED_ORIGIN_REGEX") or None

SESSION_TTL_HOURS = int(os.getenv("SESSION_TTL_HOURS", "12"))
# Optional: try this Gemini model first (see MODELS in ai_service.py).
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "")
CHAT_LIMIT_PER_HOUR = int(os.getenv("CHAT_LIMIT_PER_HOUR", "30"))
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./transit.db")

# Times shown to users, and GTFS times without an offset, are in this zone.
LOCAL_TZ = os.getenv("LOCAL_TZ", "America/Vancouver")
# Address search prefers results inside this box (min lon, min lat, max lon, max lat).
SEARCH_VIEWBOX = os.getenv("SEARCH_VIEWBOX", "-123.33,49.0,-122.4,49.42")
SEARCH_COUNTRY = os.getenv("SEARCH_COUNTRY", "ca")
DEMO_LIMIT_PER_HOUR = int(os.getenv("DEMO_LIMIT_PER_HOUR", "400"))

# The compiled TransLink timetable (scripts/build_timetable.py). GitHub Actions publishes a new
# one every week; the server downloads it at startup. Set TIMETABLE_URL to "" to use only the local file.
TIMETABLE_PATH = os.getenv("TIMETABLE_PATH", "data/timetable.npz")
TIMETABLE_URL = os.getenv(
    "TIMETABLE_URL", "https://github.com/Bhavik3000/Transit-Optimizer/releases/download/timetable/timetable.npz")
TRANSIT_TZ = "America/Vancouver"  # the zone TransLink's timetable is written in

# Use the pinned tzdata package, not the host's copy. British Columbia stopped
# changing clocks in 2026, and an older host copy would shift winter classes by an hour.
zoneinfo.reset_tzpath(to=[])

# Optional: turns on leave alerts (Web Push). Make one with scripts/generate_vapid.py.
# The public key is derived from it.
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "")
# Tells push services who is sending: a https:// or mailto: address.
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT") or next(
    (o for o in ALLOWED_ORIGINS if o.startswith("https://")), "https://transit-optimizer.vercel.app")
