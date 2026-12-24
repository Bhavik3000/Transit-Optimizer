import pytest
from fastapi import HTTPException

import auth
from ai_service import Answer
import main

GOOD_CLAIMS = {"email": "student@example.com", "email_verified": True, "name": "Student"}


@pytest.fixture()
def google_accepts(monkeypatch):
    """Pretend Google verified the credential, without calling Google."""
    calls = []

    def fake_verify(token, request, audience):
        calls.append((token, audience))
        if token != "valid-google-credential":
            raise ValueError("bad token")
        return GOOD_CLAIMS

    monkeypatch.setattr(auth.google_id_token, "verify_oauth2_token", fake_verify)
    return calls


def login(client):
    res = client.post("/login", json={"credential": "valid-google-credential"})
    assert res.status_code == 200
    return res.json()["session_token"]


def test_login_verifies_credential_against_our_client_id(client, google_accepts):
    login(client)
    assert google_accepts == [("valid-google-credential", auth.config.GOOGLE_CLIENT_ID)]


def test_login_rejects_forged_credential(client, google_accepts):
    res = client.post("/login", json={"credential": "forged"})
    assert res.status_code == 401


def test_login_ignores_email_in_body(client, google_accepts):
    # The old API trusted {"email": ...}; it must no longer be accepted.
    res = client.post("/login", json={"email": "victim@example.com", "name": "x"})
    assert res.status_code == 422


def test_unverified_google_email_is_rejected(client, monkeypatch):
    monkeypatch.setattr(
        auth.google_id_token,
        "verify_oauth2_token",
        lambda *a: {"email": "a@example.com", "email_verified": False},
    )
    assert client.post("/login", json={"credential": "x"}).status_code == 401


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("post", "/chat", {"question": "q", "weather": "5", "direction": "UBC"}),
        ("post", "/update-settings", {"home_address": "a", "school_address": "b"}),
        ("post", "/sync-calendar", {"access_token": "t"}),
        ("get", "/transit/some-stop", None),
        ("get", "/me", None),
        ("put", "/places/home", {"lat": 1, "lon": 2}),
        ("put", "/preferences", {"buffer_min": 5}),
        ("get", "/geocode?q=ubc+bus+loop", None),
        ("get", "/stops/nearby?lat=49.2&lon=-123.1", None),
        ("post", "/plan", {"origin": {"lat": 1, "lon": 2}, "destination": {"lat": 1, "lon": 2}}),
    ],
)
def test_endpoints_require_a_session(client, method, path, body):
    res = getattr(client, method)(path, json=body) if body else getattr(client, method)(path)
    assert res.status_code == 401


def test_tampered_session_token_is_rejected(client, google_accepts):
    token = login(client)
    res = client.post(
        "/sync-calendar",
        json={"access_token": "t"},
        headers={"Authorization": f"Bearer {token[:-2]}xx"},
    )
    assert res.status_code == 401


def test_chat_uses_the_session_user(client, google_accepts, monkeypatch):
    monkeypatch.setattr(main.AIService, "explain", lambda *a, **kw: Answer("Leave at 8:10"))
    token = login(client)

    res = client.post(
        "/chat",
        json={"question": "when?", "weather": "5°C", "direction": "UBC"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res.status_code == 200
    assert res.json()["reply"] == "Leave at 8:10"


def test_rate_limiter_blocks_after_limit():
    limiter = auth.RateLimiter(limit=2)
    limiter.check("a")
    limiter.check("a")
    with pytest.raises(HTTPException) as exc:
        limiter.check("a")
    assert exc.value.status_code == 429
    limiter.check("b")  # other users are unaffected


def test_cors_only_allows_configured_origins(client):
    res = client.options(
        "/chat",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in res.headers
