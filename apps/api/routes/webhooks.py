import hmac
from urllib.parse import parse_qsl
from xml.sax.saxutils import escape
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel
from twilio.request_validator import RequestValidator
from config import settings
from sms.twilio_handler import parse_incoming_sms, IncomingSMS
from sms.router import route_message

router = APIRouter()


def _check_secret(expected: str, provided: str | None) -> None:
    """Reject unless the caller presented the configured secret. An unset secret rejects everyone."""
    if not expected or not hmac.compare_digest((provided or "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")


def require_admin(authorization: str | None = Header(default=None)) -> None:
    """Require `Authorization: Bearer <ADMIN_TOKEN>`."""
    scheme, _, token = (authorization or "").partition(" ")
    _check_secret(settings.admin_token, token.strip() if scheme.lower() == "bearer" else None)


def require_email_secret(x_webhook_secret: str | None = Header(default=None)) -> None:
    """Require `X-Webhook-Secret: <EMAIL_WEBHOOK_SECRET>`."""
    _check_secret(settings.email_webhook_secret, x_webhook_secret)


@router.post("/webhooks/sms")
async def sms_webhook(request: Request):
    """Twilio SMS webhook — receives all incoming messages."""
    # Twilio posts urlencoded form data; blank values are part of what it signs.
    # Parsed with the stdlib because request.form() needs python-multipart, which is not installed.
    params = dict(parse_qsl((await request.body()).decode(errors="replace"), keep_blank_values=True))

    # Twilio signs the public https URL; behind Cloud Run's proxy the app sees http.
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    url = str(request.url.replace(scheme=proto))
    signature = request.headers.get("x-twilio-signature", "")
    if not settings.twilio_auth_token or not RequestValidator(settings.twilio_auth_token).validate(
        url, params, signature
    ):
        raise HTTPException(status_code=403, detail="Invalid Twilio signature")

    message = parse_incoming_sms(params)

    response_text = await route_message(message)

    # Return TwiML response
    twiml = f'<?xml version="1.0" encoding="UTF-8"?><Response><Message>{escape(response_text)}</Message></Response>'
    return Response(content=twiml, media_type="application/xml")


class EmailMessage(BaseModel):
    from_address: str
    body: str
    subject: str = "Renci"


@router.post("/webhooks/email", dependencies=[Depends(require_email_secret)])
async def email_webhook(msg: EmailMessage):
    """Direct email webhook — for testing or external email forwarding services.

    The caller is trusted to state the sender, so it must hold the shared secret.
    """
    sms_msg = IncomingSMS(
        from_number=msg.from_address,
        body=msg.body,
        media_urls=[],
        num_media=0,
    )
    response_text = await route_message(sms_msg)
    return {"response": response_text, "from": msg.from_address}


@router.post("/webhooks/email/poll", dependencies=[Depends(require_admin)])
async def email_poll():
    """Manually trigger an email poll cycle."""
    from email_channel.poller import poll_emails_once
    count = await poll_emails_once()
    return {"processed": count}


@router.get("/agent/status")
async def agent_status():
    """Get the live agent poller status."""
    from email_channel.poller import _running
    return {"active": _running}


@router.post("/agent/toggle", dependencies=[Depends(require_admin)])
async def agent_toggle():
    """Toggle the live agent email poller on/off."""
    import asyncio
    from email_channel.poller import _running, start_email_poller, stop_email_poller

    if _running:
        stop_email_poller()
        return {"active": False, "message": "Live agent stopped"}
    else:
        asyncio.create_task(start_email_poller(interval_seconds=15))
        return {"active": True, "message": "Live agent started"}
