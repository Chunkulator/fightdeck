"""
Placeholder "act as any person" auth, standing in for Clerk until real integration.

A dev session cookie just stores a user_id. /dev-login/{user_id} sets it, /api/auth/me
reads it back. No passwords, no tokens - this only exists so every role's view (EO,
referee, director, admin, scrutineer, competitor, public) can be exercised locally.

Capabilities (eo/referee/director/admin/scrutineer) are granted league-wide via LeagueStaff -
see docs/ARCHITECTURE.md #4. 'eo' carries special rules, enforced here rather than in the DB
layer since they depend on cross-row state:

  - granting 'eo' is only an *offer* until the recipient explicitly accepts it
    (LeagueStaff.eo_accepted_at) - get_league_capabilities only treats 'eo' as effective once
    accepted, so a pending offer can't yet act as EO.
  - an EO can't revoke another EO's eo capability once it's been accepted (only self-resign) -
    but an unaccepted offer is just that, an offer, and any current EO can rescind it (their
    own or someone else's).
  - an EO may only resign an *accepted* eo role once at least one OTHER accepted EO exists in
    the league (prevents a league being orphaned with zero active EOs) - declining an offer
    you never accepted has no such restriction.
  - a person may hold 'eo' (offered or accepted) in at most one league at a time, system-wide -
    see get_eo_league_id. Anyone can create a new league (no special permission needed), but
    only while they aren't already EO elsewhere.
"""
from datetime import datetime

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
    """The *effective* capability set - 'eo' is only included once it's been accepted
    (LeagueStaff.eo_accepted_at is set), so a pending offer can't yet act as EO."""
    result = await db.execute(
        select(LeagueStaff).where(LeagueStaff.league_id == league_id, LeagueStaff.user_id == user_id)
    )
    staff = result.scalar_one_or_none()
    if not staff:
        return set()
    caps = set(staff.capabilities)
    if "eo" in caps and staff.eo_accepted_at is None:
        caps.discard("eo")
    return caps


async def get_pending_eo_offer(db: AsyncSession, user_id: str, league_id: str) -> bool:
    """True if this user has been offered 'eo' in this league but hasn't accepted (or
    declined) it yet - used to show the accept/decline prompt on the league landing page."""
    result = await db.execute(
        select(LeagueStaff).where(LeagueStaff.league_id == league_id, LeagueStaff.user_id == user_id)
    )
    staff = result.scalar_one_or_none()
    return bool(staff and "eo" in staff.capabilities and staff.eo_accepted_at is None)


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
    """True if at least one OTHER EO in this league has actually accepted the role (not just
    been offered it) - only relevant to resigning an *accepted* eo role; declining a pending
    offer you never accepted isn't gated by this at all (see revoke_role)."""
    result = await db.execute(
        select(LeagueStaff).where(LeagueStaff.league_id == league_id, LeagueStaff.user_id != resigning_user_id)
    )
    for staff in result.scalars().all():
        if "eo" in staff.capabilities and staff.eo_accepted_at is not None:
            return True
    return False
