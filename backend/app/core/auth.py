"""
Placeholder "act as any person" auth, standing in for Clerk until real integration.

A dev session cookie just stores a user_id. /dev-login/{user_id} sets it, /api/auth/me
reads it back. No passwords, no tokens - this only exists so every role's view (EO,
schedule_admin, judge, director, scrutineer, competitor, public) can be exercised locally.
"""
from fastapi import Cookie, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.models import EventStaff, LeagueEO, User


async def get_current_user(
    db: AsyncSession = Depends(get_db),
    session_user_id: str | None = Cookie(default=None, alias="fd_dev_session"),
) -> User | None:
    if not session_user_id:
        return None
    result = await db.execute(select(User).where(User.id == session_user_id))
    return result.scalar_one_or_none()


async def require_user(user: User | None = Depends(get_current_user)) -> User:
    if user is None:
        raise HTTPException(status_code=401, detail="Not logged in (use the persona picker at /login)")
    return user


async def get_event_capabilities(db: AsyncSession, user_id: str, event_id: str) -> set[str]:
    result = await db.execute(
        select(EventStaff).where(EventStaff.event_id == event_id, EventStaff.user_id == user_id)
    )
    staff = result.scalar_one_or_none()
    return set(staff.capabilities) if staff else set()


async def is_league_eo(db: AsyncSession, user_id: str, league_id: str) -> bool:
    result = await db.execute(
        select(LeagueEO).where(LeagueEO.league_id == league_id, LeagueEO.user_id == user_id)
    )
    return result.scalar_one_or_none() is not None
