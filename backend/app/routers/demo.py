"""
"Try it out" entry points - no login required. See app.services.demo for how a session's
fixture/reset/expiry actually works; this module is just bootstrapping + handoff into the real
referee console routes (app.routers.events), which run completely unmodified from here on.
"""
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_user
from app.core.database import get_db
from app.core.templating import templates
from app.models import User
from app.services import demo

router = APIRouter(prefix="/demo")


@router.get("/referee")
async def demo_referee_entry(request: Request, user: User | None = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Logged-in visitors are resolved (and their sandbox created if needed) straight away - no
    need for the localStorage round-trip since owner_user_id already identifies them. Anonymous
    visitors have nothing server-side to key off, so this instead serves a tiny page whose own
    JS checks localStorage for a token from a previous visit and bounces to /demo/referee/enter
    either way (with or without one)."""
    if user is not None:
        # acting as themselves - no cookie change, so leaving the demo doesn't strand them
        # logged in as someone else
        session = await demo.get_or_create_referee_session(db, owner_user_id=user.id, token=None)
        return RedirectResponse(url=await _redirect_target(db, session), status_code=303)
    return templates.TemplateResponse(request, "demo_referee_entry.html", {"user": user})


@router.get("/referee/enter")
async def demo_referee_enter(request: Request, token: str | None = None, db: AsyncSession = Depends(get_db)):
    """Anonymous handoff step: resolves-or-creates the session for this token (a fresh one if
    the token is missing, unknown, or expired), logs the visitor in as that session's throwaway
    Demo Referee user, then renders a tiny bounce page that stashes the (possibly new) token in
    localStorage before finally landing on the real referee console."""
    session = await demo.get_or_create_referee_session(db, owner_user_id=None, token=token)
    resp = templates.TemplateResponse(
        request, "demo_bounce.html", {"user": None, "token": session.id, "redirect_url": await _redirect_target(db, session)}
    )
    resp.set_cookie("fd_dev_session", session.demo_user_id, httponly=True, max_age=60 * 60 * 24 * 30)
    return resp


@router.post("/referee/reset")
async def demo_referee_reset(user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    """Resets whichever demo session this request's user is currently acting for (themselves, if
    logged in; the throwaway demo user their cookie points at, if not) - wipes its league tree
    and reseeds a fresh copy of the fixture, then redirects into the new arena (a reset mints a
    new League/Event/Arena, so the URL changes even though it's "the same" sandbox from the
    visitor's point of view)."""
    session = await demo.get_session_for_acting_user(db, user.id)
    if session is None:
        return RedirectResponse(url="/demo/referee", status_code=303)
    await demo.reset_referee_session(db, session)
    return RedirectResponse(url=await _redirect_target(db, session), status_code=303)


async def _redirect_target(db: AsyncSession, session) -> str:
    target = await demo.get_arena_for_session(db, session)
    if target is None:
        return "/demo/referee"
    event_id, arena_id = target
    return f"/events/{event_id}/referee/{arena_id}"
