# Deploying Transit Optimizer

About 30 minutes, once. The frontend is static (Vercel), the API is FastAPI (Render), accounts live in Postgres (Neon free tier).

## 1. Replace the leaked keys first

Both keys were committed to this public repo in the past, so treat them as public even though the code no longer contains them.

- **Gemini**: create a new key in Google AI Studio, then delete the old one.
- **Transitland**: create a new key at transit.land (Account → API keys), then revoke the old one.

## 2. Database (Neon, free)

SQLite on Render is erased on every deploy and restart, so saved places and calendar links would vanish.

1. Create a project at neon.tech, region close to Render's (e.g. US West).
2. Copy the connection string (`postgresql://…?sslmode=require`). The app creates its tables on start.

## 3. API on Render

Either **New → Blueprint** and pick this repo (it reads `render.yaml`), or edit the existing service:

| Setting | Value |
| :--- | :--- |
| Build command | `pip install -r requirements.txt` |
| Start command | `uvicorn main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips="*"` |
| Health check path | `/health` |

Environment variables:

| Name | Value |
| :--- | :--- |
| `GEMINIAI_API_KEY` | new Gemini key |
| `TRANSITLAND_API_KEY` | new Transitland key |
| `SESSION_SECRET` | long random string (`python -c "import secrets; print(secrets.token_urlsafe(48))"`); changing it signs everyone out |
| `DATABASE_URL` | the Neon connection string |
| `ALLOWED_ORIGINS` | `https://transit-optimizer.vercel.app,http://localhost:5500` |
| `ALLOWED_ORIGIN_REGEX` | `https://transit-optimizer-[a-z0-9-]+\.vercel\.app` (lets Vercel preview links call the API) |
| `LOCAL_TZ` | `America/Vancouver` |

## 4. Google Cloud Console (OAuth client `587589370747-…`)

- **Credentials → OAuth client → Authorized JavaScript origins**: add `https://transit-optimizer.vercel.app` and `http://localhost:5500`. Sign-in fails with "origin not allowed" without this.
- **OAuth consent screen**: Google Calendar read access is a *sensitive* scope. While the app is in **Testing**, only the test users you list can connect Google Calendar (up to 100). For anyone to use it, submit the app for verification, or point students to the calendar-link option (Apple/Outlook/Canvas/Google's secret iCal link), which needs no Google review.

## 5. Frontend on Vercel

Nothing to build. Framework preset **Other**, root directory `/`, no build command. `vercel.json` adds security headers; `.vercelignore` keeps the Python code out of the static site. If the API URL ever changes, edit the one `<meta name="api-base">` line in `index.html`.

## 6. Timetable (automatic)

Transfers, the route comparison and coffee stops use a small file compiled from TransLink's timetable. The **timetable** workflow in GitHub Actions builds it on Mondays and Fridays, and whenever the builder changes on `main`, and publishes it on the `timetable` release. The server downloads it by itself; there is nothing to set on Render.

- To build it now: **Actions → timetable → Run workflow**.
- Each file covers five weeks. GitHub pauses scheduled workflows after 60 days without a commit; if that happens, re-enable it on the same page. Until then the app falls back to direct buses.

## 7. Leave alerts (push notifications)

Two steps. Without them the app works as before and the Leave alerts card stays hidden.

1. **Key.** Run `python scripts/generate_vapid.py` and add the value to Render as `VAPID_PRIVATE_KEY`. Keep it secret and don't change it later: a new key means every device has to turn alerts on again. (Optional: `VAPID_SUBJECT`, a `https://` or `mailto:` contact for push services; it defaults to the site's address.)
2. **Keep the server awake.** Alerts are sent by a timer inside the API, and Render's free tier sleeps after 15 minutes without a request. At [cron-job.org](https://cron-job.org) (free), create a job that opens `https://transit-optimizer-ai-backend.onrender.com/health` every 5 minutes. As a bonus, visitors no longer wait for a cold start.

To check: open `/features` on the API after a few hours. `awake_min` counts minutes since the server started; if it keeps resetting to a small number, the ping isn't working. In the app, **Send a test** on the Leave alerts card should reach your phone.

Free limits this fits in, checked December 2026: Render gives 750 hours a month per workspace, and one always-on service uses up to 744, so don't run a second free Render service alongside it. Neon gives 100 compute hours; the ping doesn't touch the database and the timer looks at it about every 30 minutes when nothing is due. Transitland's free plan is 5,000 requests a month; a normal morning uses roughly 10 to 25 per student.

On iPhone and iPad (iOS 16.4 or later), push only works after **Share → Add to Home Screen**, opened from the new icon.

## 8. Check it

```bash
pip install httpx
python scripts/smoke_test.py https://transit-optimizer-ai-backend.onrender.com
```

All checks should pass. Then on your phone: open the site, sign in, set Home and School, connect a calendar, and press **I'm leaving** once.

## Known limits of the free tiers

- Render's free web service sleeps after ~15 minutes idle; the first request then takes 30 to 60 seconds. The app pings the server as soon as the page opens and shows a "waking up" message meanwhile. The keep-awake ping in step 6 or a paid instance (~$7/month) removes this.
- **Remind me** and **Leave alerts** reach a locked phone only after step 6. Without it, Remind me works while the page is open.
- If the AI chat falls back to answers from the plan, open `/features` on the API right after asking: `assistant` is `ok`, `key` (Google rejected `GEMINIAI_API_KEY`), `limit` (quota used up), `model` (no listed model is available to this key; set `GEMINI_MODEL` to one that is) or `error`.
