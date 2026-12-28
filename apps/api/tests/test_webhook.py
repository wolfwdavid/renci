"""Tests for the FastAPI webhook endpoint and health check."""

import pytest
from xml.etree import ElementTree
from httpx import AsyncClient, ASGITransport
from unittest.mock import AsyncMock, patch
from twilio.request_validator import RequestValidator
from config import settings
from main import app

TWILIO_TOKEN = "test-twilio-token"
EMAIL_SECRET = "test-email-secret"
ADMIN_TOKEN = "test-admin-token"
SMS_FORM = {"From": "+12125551234", "Body": "Hi", "NumMedia": "0"}


@pytest.fixture(autouse=True)
def secrets(monkeypatch):
    """Configure the secrets the protected routes require."""
    monkeypatch.setattr(settings, "twilio_auth_token", TWILIO_TOKEN)
    monkeypatch.setattr(settings, "email_webhook_secret", EMAIL_SECRET)
    monkeypatch.setattr(settings, "admin_token", ADMIN_TOKEN)


def twilio_headers(params: dict, url: str = "http://test/webhooks/sms", token: str = TWILIO_TOKEN) -> dict:
    """Sign a form post the way Twilio does."""
    return {"X-Twilio-Signature": RequestValidator(token).compute_signature(url, params)}


@pytest.mark.asyncio
async def test_health_endpoint():
    """Health endpoint returns healthy status."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"
    assert data["service"] == "renci-api"


@pytest.mark.asyncio
async def test_sms_webhook_new_user():
    """SMS webhook handles a new user registration start."""
    with patch("routes.webhooks.route_message", new_callable=AsyncMock, return_value="Welcome to Renci!"):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/webhooks/sms", data=SMS_FORM, headers=twilio_headers(SMS_FORM))
    assert resp.status_code == 200
    assert "Welcome to Renci!" in resp.text
    assert "<?xml" in resp.text
    assert "<Message>" in resp.text


@pytest.mark.asyncio
async def test_sms_webhook_returns_twiml():
    """SMS webhook returns valid TwiML XML."""
    form = {"From": "+12125551234", "Body": "Update hours Mon-Fri 9-5", "NumMedia": "0"}
    with patch("routes.webhooks.route_message", new_callable=AsyncMock, return_value="Hours updated!"):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/webhooks/sms", data=form, headers=twilio_headers(form))
    assert resp.headers["content-type"] == "application/xml"
    assert "<Response>" in resp.text
    assert "Hours updated!" in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Twilio-Signature": "not-a-signature"},
        twilio_headers(SMS_FORM, token="some-other-token"),
        twilio_headers({**SMS_FORM, "From": "+19998887777"}),
    ],
    ids=["missing", "garbage", "wrong-key", "signed-for-other-sender"],
)
async def test_sms_webhook_rejects_bad_signature(headers):
    """SMS webhook refuses requests Twilio did not sign, before any routing happens."""
    with patch("routes.webhooks.route_message", new_callable=AsyncMock) as route:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/webhooks/sms", data=SMS_FORM, headers=headers)
    assert resp.status_code == 403
    route.assert_not_awaited()


@pytest.mark.asyncio
async def test_sms_webhook_rejects_when_token_unset(monkeypatch):
    """With no auth token configured the SMS webhook fails closed."""
    monkeypatch.setattr(settings, "twilio_auth_token", "")
    with patch("routes.webhooks.route_message", new_callable=AsyncMock) as route:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/webhooks/sms", data=SMS_FORM, headers=twilio_headers(SMS_FORM, token=""))
    assert resp.status_code == 403
    route.assert_not_awaited()


@pytest.mark.asyncio
async def test_sms_webhook_validates_public_https_url_behind_proxy():
    """Behind a TLS-terminating proxy the signature is checked against the https URL Twilio signed."""
    form = {**SMS_FORM, "Body": ""}  # blank fields are signed too
    headers = twilio_headers(form, url="https://test/webhooks/sms")
    with patch("routes.webhooks.route_message", new_callable=AsyncMock, return_value="ok"):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            plain = await client.post("/webhooks/sms", data=form, headers=headers)
            proxied = await client.post(
                "/webhooks/sms", data=form, headers={**headers, "X-Forwarded-Proto": "https"}
            )
    assert plain.status_code == 403
    assert proxied.status_code == 200


@pytest.mark.asyncio
async def test_sms_webhook_escapes_reply():
    """Reply text cannot inject TwiML verbs."""
    reply = 'Tom & Jerry</Message><Redirect>https://evil.example</Redirect><Message>'
    with patch("routes.webhooks.route_message", new_callable=AsyncMock, return_value=reply):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/webhooks/sms", data=SMS_FORM, headers=twilio_headers(SMS_FORM))
    root = ElementTree.fromstring(resp.content)
    assert [child.tag for child in root] == ["Message"]
    assert root[0].text == reply
    assert len(root[0]) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"X-Webhook-Secret": "wrong"}], ids=["missing", "wrong"])
async def test_email_webhook_requires_secret(headers):
    """Email webhook refuses callers without the shared secret."""
    with patch("routes.webhooks.route_message", new_callable=AsyncMock) as route:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/webhooks/email", json={"from_address": "2125551234@vtext.com", "body": "Hi"}, headers=headers
            )
    assert resp.status_code == 401
    route.assert_not_awaited()


@pytest.mark.asyncio
async def test_email_webhook_rejects_when_secret_unset(monkeypatch):
    """With no secret configured the email webhook fails closed, even for an empty header."""
    monkeypatch.setattr(settings, "email_webhook_secret", "")
    with patch("routes.webhooks.route_message", new_callable=AsyncMock) as route:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/webhooks/email",
                json={"from_address": "2125551234@vtext.com", "body": "Hi"},
                headers={"X-Webhook-Secret": ""},
            )
    assert resp.status_code == 401
    route.assert_not_awaited()


@pytest.mark.asyncio
async def test_email_webhook_accepts_secret():
    """Email webhook routes the message when the shared secret matches."""
    with patch("routes.webhooks.route_message", new_callable=AsyncMock, return_value="Welcome!"):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/webhooks/email",
                json={"from_address": "2125551234@vtext.com", "body": "Hi"},
                headers={"X-Webhook-Secret": EMAIL_SECRET},
            )
    assert resp.status_code == 200
    assert resp.json()["response"] == "Welcome!"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/agent/toggle", "/webhooks/email/poll"])
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": ADMIN_TOKEN}, {"X-Webhook-Secret": EMAIL_SECRET}],
    ids=["missing", "wrong", "no-bearer-scheme", "email-secret"],
)
async def test_admin_routes_require_token(path, headers):
    """Agent toggle and manual poll refuse callers without the admin bearer token."""
    with patch("email_channel.poller.start_email_poller", new_callable=AsyncMock) as start, \
         patch("email_channel.poller.poll_emails_once", new_callable=AsyncMock) as poll:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(path, headers=headers)
    assert resp.status_code == 401
    start.assert_not_called()
    poll.assert_not_called()


@pytest.mark.asyncio
async def test_admin_routes_reject_when_token_unset(monkeypatch):
    """With no admin token configured the toggle fails closed."""
    monkeypatch.setattr(settings, "admin_token", "")
    with patch("email_channel.poller.start_email_poller", new_callable=AsyncMock) as start:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/agent/toggle", headers={"Authorization": "Bearer "})
    assert resp.status_code == 401
    start.assert_not_called()


@pytest.mark.asyncio
async def test_agent_toggle_accepts_admin_token():
    """Agent toggle works with the admin bearer token."""
    with patch("email_channel.poller.start_email_poller", new_callable=AsyncMock) as start:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/agent/toggle", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert resp.status_code == 200
    assert resp.json()["active"] is True
    start.assert_called_once()


@pytest.mark.asyncio
async def test_cors_allows_only_configured_origins():
    """CORS answers the web app's origin and no other."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        allowed = await client.get("/health", headers={"Origin": "http://localhost:5173"})
        other = await client.get("/health", headers={"Origin": "https://evil.example"})
    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-origin" not in other.headers
