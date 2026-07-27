"""
Placeholder "act as any person" auth, standing in for Clerk until real integration.

A dev session cookie just stores a user_id. /dev-login/{user_id} sets it, /api/auth/me
reads it back. No passwords, no tokens - this only exists so every role's view (EO,
judge, director, admin, scrutineer, competitor, public) can be exercised locally.

Capabilities (eo/judge/director/admin/scrutineer) are granted league-wide via LeagueStaff -
see docs/ARCHITECTURE.md #4. 'eo' carries two special rules, enforced here rather than in
the DB layer since they depend on cross-row state (has another EO ever logged in):

  - an EO can't revoke another EO's eo capability (only self-resign)
  - an EO may only resign if at least one OTHER EO in the league has logged in at least once
    (prevents a league being orphaned with zero verified-active EOs)
  - a person may hold 'eo' in at most one league at a time, system-wide - see get_eo_league_id.
    Anyone can create a new league (no special permission needed), but only while they aren't
    already EO elsewhere.
"""
from fastapi import Cookie, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models import LeagueStaff, User


class NotLoggedInError(Exception):
    """Raised by require_user when there's no session. Caught by a FastAPI exception handler
    (see app.main) that redirects to /login, rather than surfacing a raw JSON 401 - this is a
    browser app, not an API client, so a redirect is the right UX."""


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
        raise NotLoggedInError()
    return user


async def get_league_capabilities(db: AsyncSession, user_id: str, league_id: str) -> set[str]:
    result = await db.execute(
        select(LeagueStaff).where(LeagueStaff.league_id == league_id, LeagueStaff.user_id == user_id)
    )
    staff = result.scalar_one_or_none()
    return set(staff.capabilities) if staff else set()


async def get_my_leagues(db: AsyncSession, user_id: str) -> list[LeagueStaff]:
    """LeagueStaff rows (with any capability) for this user, used to populate the League nav."""
    result = await db.execute(select(LeagueStaff).where(LeagueStaff.user_id == user_id))
    return list(result.scalars().all())


async def get_eo_league_id(db: AsyncSession, user_id: str) -> str | None:
    """A person may be EO of at most one league at a time (system-wide, not just within a
    league) - this is what gates both creating a new league and being granted 'eo' in an
    existing one. Returns the one league they're currently EO of, if any."""
    result = await db.execute(select(LeagueStaff).where(LeagueStaff.user_id == user_id))
    for staff in result.scalars().all():
        if "eo" in staff.capabilities:
            return staff.league_id
    return None


async def can_resign_eo(db: AsyncSession, league_id: str, resigning_user_id: str) -> bool:
    """True if at least one OTHER EO in this league has logged in at least once."""
    result = await db.execute(
        select(LeagueStaff)
        .join(User, User.id == LeagueStaff.user_id)
        .where(
            LeagueStaff.league_id == league_id,
            LeagueStaff.user_id != resigning_user_id,
            User.last_login_at.is_not(None),
        )
    )
    for staff in result.scalars().all():
        if "eo" in staff.capabilities:
            return True
    return False
