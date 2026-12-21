# Transit-Optimizer

Transit-Optimizer is a proactive web application designed to intelligently calculate optimal departure times. Unlike reactive applications, this platform operates as a background concierge, aiming to ensure users arrive at their scheduled events on time by evaluating upcoming schedules and processing backend calculations.

The architecture is cleanly separated into a lightweight frontend client and a robust Python backend responsible for data processing, API routing, and background task scheduling.

## 🏗️ System Architecture

The application utilizes a decoupled client-server model to ensure separation of concerns and high scalability.

| Component | Technology | Function |
| :--- | :--- | :--- |
| **Backend Engine** | FastAPI (Python) | Handles data processing, API routing, and background scheduling. |
| **Frontend Client** | HTML, JavaScript, CSS | Lightweight client for user interfaces and interaction. |
| **Cloud Hosting (API)** | Render | Public-facing server environment executing the Python backend. |
| **Cloud Hosting (UI)** | Vercel | Edge network delivery for the static frontend assets. |
| **Environment Security** | `python-dotenv` | Secures sensitive configuration keys outside of version control. |

## 🚀 Core Features & Implementation

The foundational architecture is successfully deployed and live in production. 

* **Live Deployment Pipeline:** Continuous integration established via GitHub, instantly triggering builds on Render and Vercel upon commits to the `main` branch.
* **Proactive Processing Loop:** A background scheduler initiates every 5 minutes to evaluate upcoming schedules and trigger internal application logic.
* **Secure Configuration:** All secrets and credentials are actively isolated from the codebase using strict environment variables.
* **Database Initialization:** Cloud storage formatting verified and prepared for user preference syncing.
* **RESTful API Design:** Backend built with FastAPI to efficiently serve data payloads and handle client-side requests.

## 🔐 Authentication

The frontend signs users in with Google Identity Services and sends the resulting ID token to `POST /login`. The backend verifies that token's signature, audience and expiry with `google-auth`, then issues its own short-lived session token (HS256 JWT). Every other endpoint reads the user from that session token; the API never trusts an email address sent in a request body. CORS is limited to the origins listed in `ALLOWED_ORIGINS`, and `/chat` is rate limited per user.

## 💻 Local Installation & Development

1. Clone the repository and install dependencies:
   ```bash
   pip install -r requirements-dev.txt
   ```
2. Copy `.env.example` to `.env` and fill in your own values. The server refuses to start if a required one is missing.

   | Variable | Required | Purpose |
   | :--- | :--- | :--- |
   | `GEMINIAI_API_KEY` | yes | Google Gemini API key |
   | `TRANSITLAND_API_KEY` | yes | Transitland v2 API key |
   | `SESSION_SECRET` | yes | Long random string that signs session tokens |
   | `ALLOWED_ORIGINS` | in production | Comma-separated frontend origins, e.g. your Vercel URL |
   | `GOOGLE_CLIENT_ID` | no | Overrides the OAuth client ID |
   | `DATABASE_URL` | no | Defaults to a local SQLite file |

3. Start the API:
   ```bash
   uvicorn main:app --reload --host 127.0.0.1 --port 8000
   ```
4. Serve the frontend from a local server (for example the VS Code Live Server extension on port 5500) and set `API_BASE` in `script.js` to your backend URL.

## ✅ Tests

```bash
pytest -q tests
```

GitHub Actions runs the same tests on every pull request.
