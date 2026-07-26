from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.routers import admin, audience, auth, competitor, judge, websocket

BASE_DIR = Path(__file__).parent

app = FastAPI(title="FightDeck")

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(judge.router)
app.include_router(competitor.router)
app.include_router(audience.router)
app.include_router(websocket.router)
