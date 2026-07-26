from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.core.auth import NotLoggedInError
from app.routers import auth, events, league, team, websocket

BASE_DIR = Path(__file__).parent

app = FastAPI(title="FightDeck")

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

app.include_router(auth.router)
app.include_router(events.router)
app.include_router(league.router)
app.include_router(team.router)
app.include_router(websocket.router)


@app.exception_handler(NotLoggedInError)
async def not_logged_in_handler(request: Request, exc: NotLoggedInError) -> RedirectResponse:
    return RedirectResponse(url="/login")
