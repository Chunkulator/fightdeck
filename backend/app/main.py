import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.core.auth import NotLoggedInError
from app.core.database import async_session
from app.routers import auth, demo, events, league, stage_design, team, websocket
from app.services.demo import sweep_expired_sessions

BASE_DIR = Path(__file__).parent

logger = logging.getLogger("fightdeck.demo")

# No Postgres equivalent of Redis's per-row TTL, so expired demo sessions are only ever
# *filtered out* at lookup time (see app.services.demo.get_or_create_referee_session) until this
# loop actually deletes them - runs in the background for the lifetime of the app rather than
# depending on some external scheduler (cron, pg_cron) that a simple dev deploy may not have.
SWEEP_INTERVAL_SECONDS = 15 * 60


async def _sweep_loop() -> None:
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
        try:
            async with async_session() as db:
                swept = await sweep_expired_sessions(db)
            if swept:
                logger.info("swept %d expired demo session(s)", swept)
        except Exception:
            logger.exception("demo session sweep failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_sweep_loop())
    yield
    task.cancel()


app = FastAPI(title="FightDeck", lifespan=lifespan)

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

app.include_router(auth.router)
app.include_router(demo.router)
app.include_router(events.router)
app.include_router(stage_design.router)
app.include_router(league.router)
app.include_router(team.router)
app.include_router(websocket.router)


@app.exception_handler(NotLoggedInError)
async def not_logged_in_handler(request: Request, exc: NotLoggedInError) -> RedirectResponse:
    return RedirectResponse(url="/login")


@app.get("/api/server-time")
async def server_time():
    """Polled periodically by live.js to re-sync each device's clock offset over the course of
    a long-running match - a page load or DOM patch only captures that offset at one instant,
    and a device's own system clock can drift away from the server's at its own rate afterward
    (cheap oscillators run a few to a few dozen ppm fast/slow) - unnoticeable within a single
    3-minute match, but real over a match that's paused/idle for longer, or a live view left
    open across several fights."""
    return {"now_ms": int(datetime.now(timezone.utc).timestamp() * 1000)}
