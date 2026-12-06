"""Service entry point."""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import settings
from app.events import nats_client
from app.health.router import router as health_router
from app.push import presence
from app.push.dispatcher import handle_message_created
from app.push.router import router as push_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan resources like NATS/Redis connections."""
    await nats_client.connect(f"nats://nats:{settings.nats_port}")
    await nats_client.subscribe("chat.message.created", handle_message_created)
    yield
    await nats_client.close()
    await presence.close()


app = FastAPI(lifespan=lifespan)

app.include_router(health_router)
app.include_router(push_router)
