"""Authentication: verify Google ID tokens once, then use our own signed session token."""
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from sqlalchemy.orm import Session

import config
import database
import models

SESSION_ALGORITHM = "HS256"
_bearer = HTTPBearer(auto_error=False)


def verify_google_credential(credential: str) -> dict:
    """Check the Google Sign-In credential's signature, audience, issuer and expiry.

    Returns the verified claims. Raises 401 if the token is not valid for our client ID.
    """
    try:
        claims = google_id_token.verify_oauth2_token(
            credential, google_requests.Request(), config.GOOGLE_CLIENT_ID
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid Google credential") from exc

    if not claims.get("email") or not claims.get("email_verified"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Google account email is not verified")
    return claims


def create_session_token(email: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": email,
        "iat": now,
        "exp": now + timedelta(hours=config.SESSION_TTL_HOURS),
    }
    return jwt.encode(payload, config.require("SESSION_SECRET"), algorithm=SESSION_ALGORITHM)


def decode_session_token(token: str) -> str:
    try:
        payload = jwt.decode(
            token, config.require("SESSION_SECRET"), algorithms=[SESSION_ALGORITHM]
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired or invalid") from exc
    return payload["sub"]


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(database.get_db),
) -> models.User:
    """FastAPI dependency: the signed-in user, taken from the session token only."""
    if credentials is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    email = decode_session_token(credentials.credentials)
    user = db.query(models.User).filter(models.User.email == email).first()
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User not found, sign in again")
    return user


class RateLimiter:
    """Small in-memory sliding-window limiter. Good enough for a single instance."""

    def __init__(self, limit: int, window_seconds: int = 3600):
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque] = defaultdict(deque)

    def check(self, key: str) -> None:
        now = time.monotonic()
        hits = self._hits[key]
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests, try again later")
        hits.append(now)


chat_limiter = RateLimiter(config.CHAT_LIMIT_PER_HOUR)
