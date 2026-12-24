"""Run the full API locally with no API keys, for UI work and end-to-end tests.

    python scripts/dev_server.py            # http://localhost:8000

What is swapped out (only in this process, never in production):
- Transitland -> the demo provider (simulated buses around Kerrisdale and UBC)
- Google sign-in -> POST /login with {"credential": "dev"} signs in dev@example.com
- Leave alerts -> a throwaway push key, so real push notifications work locally
- Gemini -> answers built from the plan
Weather (Open-Meteo) and address search (Nominatim) stay real when reachable.
"""
import base64
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

os.environ.setdefault("GEMINIAI_API_KEY", "dev-not-used")
os.environ.setdefault("TRANSITLAND_API_KEY", "dev-not-used")
os.environ.setdefault("SESSION_SECRET", "dev-only-secret-dev-only-secret-dev-only")
# Transfers and coffee stops need the timetable: run scripts/build_timetable.py once to get data/timetable.npz.
os.environ.setdefault("TIMETABLE_URL", "")
os.environ.setdefault("DATABASE_URL", "sqlite:///./dev.db")

from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402

os.environ.setdefault("VAPID_PRIVATE_KEY", base64.urlsafe_b64encode(
    ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value.to_bytes(32, "big")).decode())

import uvicorn  # noqa: E402

import alerts  # noqa: E402
import auth  # noqa: E402
from ai_service import Answer  # noqa: E402
import main  # noqa: E402
from demo_transit import DemoTransit  # noqa: E402


def fake_google(token, request, audience):
    if token != "dev":
        raise ValueError("dev server only accepts the 'dev' credential")
    return {"email": "dev@example.com", "email_verified": True, "name": "Dev Student"}


def fake_ai(plan, question, events, now_local):
    rec = (plan or {}).get("recommended")
    return Answer(f"(dev) {plan['summary']}" if plan and rec else "(dev) No plan to explain yet.")


auth.google_id_token.verify_oauth2_token = fake_google
main.TransitService = DemoTransit
alerts.TransitService = DemoTransit
main.AIService.explain = staticmethod(fake_ai)

if __name__ == "__main__":
    uvicorn.run(main.app, host="127.0.0.1", port=int(os.getenv("PORT", "8000")))
