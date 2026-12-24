# Transit Optimizer

**Know the latest moment you can leave.**

Maps apps answer *"how do I get there?"* Transit apps answer *"when is the next bus?"*
A student commuting to class has a different question: *"How long can I stay home, and still make my 9:30?"*

Transit Optimizer merges your calendar, live bus departures and the weather into one answer: a countdown to the moment you should walk out the door, a picture of how your time is spent, and a plan B before you need one.

![Desktop, dark theme](docs/screenshots/app-dark.png)

## Why use it instead of Google Maps or a transit app

| You want to... | Maps / transit apps | Transit Optimizer |
| :--- | :--- | :--- |
| Make class on time | Type the destination and an arrival time, every day | Reads your next class from Google Calendar and plans for it automatically |
| Stay home as long as possible | Suggests the *earliest* route | Recommends the *latest* bus that still arrives with your chosen buffer |
| Know what happens if you miss it | Search again | Shows "if you miss it" and a "safer" earlier bus up front |
| Account for rain or snow | Same walking time in any weather | Pads walking time (+10% rain, +30% snow) and says so |
| Get nudged at the right time | Manual alarm | A reminder that follows your bus: if it runs late, the reminder moves and tells you |
| Tell someone you're late | Type it out | One tap "Share ETA", with the right wording if you're running late |

## Features

- **Leave-by countdown.** One large number, the time to leave, and a status in words (On time, Cutting it close, Will be late), never colour alone.
- **Time runway.** A bar that maps your next hour to space: time that's yours, walk, ride, walk, spare. It answers "can I grab a coffee?" at a glance.
- **Works backwards from class.** Pick *Next class* (from Google Calendar), *Arrive by* a time, or *Just go*.
- **Dynamic origin and stops.** Start from Home, School, any searched address, a campus preset or your current location. The planner finds stops near both ends, keeps only pairs that a bus actually connects (same trip seen at both stops, in order), and picks the pair with the least walking. You can pin a different stop, for example one with a shelter.
- **Real ride times.** The ride is measured by matching the same trip at the boarding and alighting stops, not guessed. If no match is found, it falls back to a distance estimate and labels it.
- **Minimal map.** MapLibre GL with OpenFreeMap tiles: open source, no API key. A schematic replaces it if tiles can't load.
- **Leave alerts, with the app closed.** Add your weekly classes or a calendar link once. Each morning the server plans the trip to your first class, follows the bus, and sends a push before and at the moment to leave. If the bus is late, early or cancelled after the first alert, you get one that says so. If no plan can be trusted, it tells you instead of staying silent.
- **Smart reminders.** Browser notifications before and at leave time, re-checked against live departures every 30 seconds.
- **Grounded AI.** Gemini answers questions about the plan ("what if I miss it?") but is never allowed to invent a time: all times are computed in tested Python code and passed to it as data.
- **Any calendar.** Google (one tap), or a subscription link from Apple iCloud, Outlook, Canvas or any `.ics` feed, re-read every 15 minutes so changes appear on their own. Weekly lectures (recurring events) are expanded correctly. A one-off `.ics` file upload works too. Feed links are fetched with SSRF protection and never sent back to the browser.
- **Your day, chained.** Add stops after class (the library until 6 PM, the gym) and get a leave time for every leg, including which bus to catch home. Short on-campus hops become "walk 7 min"; legs too far ahead say so instead of guessing.
- **Exam mode.** A 15-minute buffer and a bus whose *next* bus is still on time, so one miss never makes you late.
- **"I'm leaving" trip mode.** A full-screen live view: walk, wait, ride, walk, with a moving bus, the countdown to the bus, Share ETA and "I missed it".
- **On-time streak and minutes won back.** A private, on-device tally of days you left on time and how much later the plan let you leave than the first bus that would have worked. Small celebrations at milestones.
- **Motion with meaning.** Rolling countdown digits, a pulsing "now" dot and a leave marker on the runway, staggered card entrances, a pulse and a vibration when it's time to go. All disabled under "reduce motion".
- **Plan tonight for tomorrow.** If your next class is tomorrow morning, the plan uses the timetable around that time and says so; live times take over about two hours before.
- **Honest about slow or missing connections.** A "waking the server" notice during free-tier cold starts, an offline notice, and installable as an app (PWA with proper icons).
- **Try before signing in.** A demo runs the real planner on simulated buses and a sample day, with no keys spent.
- **Accessible by default.** Keyboard and screen-reader friendly, respects light/dark and reduced-motion settings, large tap targets, mobile-first layout, installable PWA.

## Design principles (HCI)

1. **One primary answer per screen.** The leave time is the hero. Everything else (options, map, calendar, chat) supports or explains it.
2. **Recognition over recall.** Saved places, campus presets and suggested questions replace typing.
3. **Make the system's reasoning visible.** The runway, the "Best / Safer / Next" tags and the plain-language summary show *why* a bus was picked.
4. **Honest uncertainty.** Live vs scheduled times, estimated ride times, unverified stop directions and simulated demo data are always labelled.
5. **Graceful degradation.** No calendar, no weather, no map tiles, no AI, no buses: each has its own clear empty state and the rest of the app keeps working.

## Architecture

```
Browser (static PWA, ES modules, no build)          FastAPI backend (Render)
  index.html, styles.css, js/*.js     ──HTTPS──▶      main.py          routes, auth, validation
  - Google Identity sign-in                          trip_service.py  stop pairing, trip matching
  - MapLibre + OpenFreeMap                           planner.py       leave-time engine (pure, tested)
  - notifications via service worker                 transit_service  Transitland REST + TTL cache
                                                     weather_service  Open-Meteo (no key)
                                                     geo_service      Nominatim search (no key)
                                                     demo_transit     simulated provider for the demo
                                                     ai_service       Gemini, explanation only
                                                     proactive_engine background timer for leave alerts
                                                     alerts.py        whose class is next, what to send, when
                                                     push_service     Web Push (VAPID, encrypted payloads)
```

- **Provider interface.** `TransitService` and `DemoTransit` expose the same two calls (`nearby_stops`, `departures`), so another city's feed can be added without touching the planner.
- **Caching for scale.** Departures are cached for 30 s and stops for 6 h per key, with one in-flight request per key. Many students share a few stops, so upstream calls grow with stops, not users. The cache is in-process today; the interface is ready for Redis when running several instances.
- **Stateless API.** Signed session tokens (JWT), no server sessions, so instances can scale horizontally.

### API

| Method | Path | Auth | Purpose |
| :--- | :--- | :--- | :--- |
| POST | `/login` | Google ID token | Verify with Google, return a session token |
| GET | `/me` | session | Name, saved places, preferences |
| PUT | `/places/{kind}` | session | Save Home, School or another place, with pinned stops |
| PUT | `/preferences` | session | Buffer, walking pace, reminder lead time |
| GET | `/geocode?q=` | session | Address search |
| GET | `/stops/nearby?lat=&lon=` | session | Stops within 800 m |
| POST | `/plan` | session | The leave plan |
| POST | `/chat` | session | Ask about the plan (rate limited) |
| POST | `/sync-calendar` | session | Read the next 24 h from Google Calendar |
| POST | `/plan/day` | session | Plan a chain of legs (class, library, home) |
| GET/POST/DELETE | `/calendar/feeds` | session | Subscribe to .ics links (Apple, Outlook, Canvas) |
| GET | `/calendar/events` | session | Upcoming events from every subscribed feed |
| POST | `/calendar/parse` | none | Read an uploaded .ics file (nothing stored) |
| GET | `/features` | none | Which optional server features are configured |
| GET/POST | `/demo/places`, `/demo/plan`, `/demo/plan/day`, `/demo/stops/nearby` | none | Demo with simulated buses |

## Local development

1. Install dependencies:
   ```bash
   pip install -r requirements-dev.txt
   ```
2. Copy `.env.example` to `.env` and fill in your values. The server refuses to start if a required one is missing.

   | Variable | Required | Purpose |
   | :--- | :--- | :--- |
   | `GEMINIAI_API_KEY` | yes | Google Gemini API key |
   | `TRANSITLAND_API_KEY` | yes | Transitland v2 API key |
   | `SESSION_SECRET` | yes | Long random string that signs session tokens |
   | `ALLOWED_ORIGINS` | in production | Comma-separated frontend origins, e.g. your Vercel URL |
   | `GOOGLE_CLIENT_ID` | no | Overrides the OAuth client ID |
   | `DATABASE_URL` | no | Defaults to a local SQLite file |
   | `VAPID_PRIVATE_KEY` | no | Turns on leave alerts; see DEPLOY.md step 6 |
   | `LOCAL_TZ` | no | Default `America/Vancouver` |

3. Start the API and the frontend:
   ```bash
   uvicorn main:app --reload --port 8000
   python -m http.server 5500        # in another terminal
   ```
   No keys yet? `python scripts/dev_server.py` runs the whole API with simulated buses, a stand-in for Google sign-in (`{"credential": "dev"}`) and plan-based answers instead of Gemini.
4. Open http://localhost:5500 (the frontend talks to `localhost:8000` automatically) and click **Try the live demo**, or add `?demo` to the URL.

## Deploying

See [DEPLOY.md](DEPLOY.md): key rotation, Render (`render.yaml`), Neon Postgres, Google OAuth origins, Vercel, and `scripts/smoke_test.py` to check a deployment.

## Tests

```bash
pytest -q tests
```

The planner, trip matching, Transitland parsing, auth and every endpoint are covered. GitHub Actions runs the suite on each pull request.

## How leave alerts stay reliable on free hosting

- **Sent once.** Each notification is claimed with a conditional database update before it is sent, so two server instances overlapping during a deploy can't both send it. If no device could be reached, the claim is released and retried.
- **Sparing with limits.** The engine keeps the next due time in memory, so idle hours cost no database or transit requests. Stops confirmed one day are reused the next, and checks get closer together only as the leave time approaches.
- **Honest when it fails.** If live times drop out, the alert uses the last plan and says so. A "leave now" that can't be delivered in time expires instead of arriving late.
- **Tested as whole mornings.** The tests replay a day in 30-second steps: a normal day, a late bus, a cancelled bus, an outage, a moved class, a dead device.

## Roadmap

- **Alerts for the trip home**, and for days that don't start at home.
- **Commute buddies.** Opt-in: see when friends are on the same bus. Needs accounts to be durable first (Postgres).
- **Transfers.** Plans with one change, using Transitland's routing API.
- **Learning.** Use past trips to learn each student's real walking speed and each route's reliability by time of day.
- **Postgres** (Neon or Supabase) instead of SQLite for durable accounts.
