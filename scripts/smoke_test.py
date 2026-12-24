"""Check a deployed API in under a minute, without signing in.

    python scripts/smoke_test.py https://transit-optimizer-ai-backend.onrender.com

It waits for a sleeping free-tier server to wake, then checks health, CORS for the
frontend origin, the demo planner end to end, and that private endpoints refuse
anonymous calls. Exit code 0 means ready.
"""
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx

API = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")
ORIGIN = sys.argv[2] if len(sys.argv) > 2 else "https://transit-optimizer.vercel.app"
failures = 0


def check(name, ok, detail=""):
    global failures
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""))
    failures += 0 if ok else 1


with httpx.Client(timeout=90) as c:
    t0 = time.time()
    r = c.get(f"{API}/health")
    check("health", r.status_code == 200, f"{time.time() - t0:.1f}s incl. wake-up")

    r = c.options(f"{API}/plan", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"})
    check(f"CORS allows {ORIGIN}", r.headers.get("access-control-allow-origin") == ORIGIN,
          "set ALLOWED_ORIGINS on Render" if r.headers.get("access-control-allow-origin") != ORIGIN else "")

    places = c.get(f"{API}/demo/places").json()["places"]
    home, school = places[0], places[1]
    body = {"origin": home, "destination": school,
            "arrive_by": (datetime.now(timezone.utc) + timedelta(minutes=80)).isoformat()}
    r = c.post(f"{API}/demo/plan", json=body)
    rec = r.json().get("recommended") if r.status_code == 200 else None
    check("demo plan", rec is not None, r.json().get("summary", r.text[:120]) if r.status_code == 200 else r.text[:120])

    r = c.post(f"{API}/demo/routes", json=body | {"coffee": "starbucks"})
    data = r.json() if r.status_code == 200 else {}
    check("routes and coffee stops", r.status_code == 200,
          f"{len(data['routes'])} routes, {len(data['coffee'] or [])} coffee stops" if data.get("available")
          else "timetable not loaded (or it is night in Vancouver, when the demo is simulated)")

    for path in ("/me", "/calendar/feeds"):
        check(f"{path} needs sign-in", c.get(f"{API}{path}").status_code == 401)
    r = c.get(f"{API}/features")
    check("features endpoint", r.status_code == 200)
    if r.status_code == 200:
        f = r.json()
        print(f"INFO leave alerts are {'on' if f['push'] else 'off (VAPID_PRIVATE_KEY is not set)'}; "
              f"server awake for {f['awake_min']} min")

print("\nReady." if not failures else f"\n{failures} check(s) failed.")
sys.exit(1 if failures else 0)
