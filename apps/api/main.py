import asyncio
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from routes.webhooks import router as webhooks_router
from routes.health import router as health_router
from routes.api import router as api_router
from config import settings

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("renci")


@asynccontextmanager
async def lifespan(app: FastAPI):
    for name in ("twilio_auth_token", "email_webhook_secret", "admin_token"):
        if not getattr(settings, name):
            logger.warning(f"{name.upper()} is not set — the routes it protects will reject every request")
    task = None
    if settings.renci_email and settings.renci_email_app_password:
        try:
            from email_channel.poller import start_email_poller, stop_email_poller
            task = asyncio.create_task(start_email_poller(interval_seconds=15))
            logger.info("Email poller started")
        except Exception as e:
            logger.warning(f"Email poller skipped: {e}")
    yield
    if task:
        try:
            from email_channel.poller import stop_email_poller
            stop_email_poller()
            task.cancel()
        except Exception:
            pass


app = FastAPI(title="Renci API", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.cors_origins.split(",") if o.strip()],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health_router)
app.include_router(webhooks_router)
app.include_router(api_router)
