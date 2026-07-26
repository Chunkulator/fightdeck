"""
League landing + Roles management. See docs/ARCHITECTURE.md #4 for the capability model and
the EO-resignation rule this enforces: an EO can't revoke another EO's eo capability, and may
only resign their own once another logged-in EO exists in the league.
"""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import can_resign_eo, get_current_user, get_league_capabilities, get_my_leagues, require_user
from app.core.database import get_db
from app.core.templating import templates
from app.models import Event, League, LeagueStaff, User

router = APIRouter(prefix="/league")

ALL_CAPABILITIES = ["eo", "judge", "director", "admin", "scrutineer"]


@router.get("")
async def my_leagues(request: Request, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    staff_rows = await get_my_leagues(db, user.id)
    league_ids = [s.league_id for s in staff_rows]
    leagues = []
    if league_ids:
        result = await db.execute(select(League).where(League.id.in_(league_ids)))
        leagues = result.scalars().all()
    return templates.TemplateResponse(request, "leagues_list.html", {"user": user, "leagues": leagues})


@router.get("/{league_id}")
async def league_landing(request: Request, league_id: str, user: User | None = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id) if user else set()
    events_result = await db.execute(select(Event).where(Event.league_id == league_id).order_by(Event.start_date))
    events = events_result.scalars().all()
    return templates.TemplateResponse(
        request, "league_landing.html", {"user": user, "league": league, "caps": caps, "is_eo": "eo" in caps, "events": events}
    )


@router.get("/{league_id}/events")
async def league_events(request: Request, league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    events_result = await db.execute(select(Event).where(Event.league_id == league_id).order_by(Event.start_date))
    events = events_result.scalars().all()
    return templates.TemplateResponse(request, "league_events.html", {"user": user, "league": league, "events": events, "is_eo": True})


@router.get("/{league_id}/roles")
async def roles_page(request: Request, league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")

    staff_result = await db.execute(
        select(LeagueStaff).where(LeagueStaff.league_id == league_id).options(selectinload(LeagueStaff.user))
    )
    staff = staff_result.scalars().all()
    users_result = await db.execute(select(User).order_by(User.display_name))
    all_users = users_result.scalars().all()

    return templates.TemplateResponse(
        request,
        "league_roles.html",
        {
            "user": user,
            "league": league,
            "staff": staff,
            "all_users": all_users,
            "capabilities": ALL_CAPABILITIES,
            "is_eo": True,
        },
    )


@router.post("/{league_id}/roles/grant")
async def grant_role(
    league_id: str, target_user_id: str = Form(...), capability: str = Form(...),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")

    result = await db.execute(select(LeagueStaff).where(LeagueStaff.league_id == league_id, LeagueStaff.user_id == target_user_id))
    staff = result.scalar_one_or_none()
    if staff is None:
        staff = LeagueStaff(league_id=league_id, user_id=target_user_id, capabilities=[])
        db.add(staff)
        await db.flush()
    if capability not in staff.capabilities:
        staff.capabilities = [*staff.capabilities, capability]
    await db.commit()
    return RedirectResponse(url=f"/league/{league_id}/roles", status_code=303)


@router.post("/{league_id}/roles/revoke")
async def revoke_role(
    league_id: str, target_user_id: str = Form(...), capability: str = Form(...),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")

    if capability == "eo":
        if target_user_id != user.id:
            return RedirectResponse(url=f"/league/{league_id}/roles?error=cant_revoke_other_eo", status_code=303)
        if not await can_resign_eo(db, league_id, user.id):
            return RedirectResponse(url=f"/league/{league_id}/roles?error=no_other_eo", status_code=303)

    result = await db.execute(select(LeagueStaff).where(LeagueStaff.league_id == league_id, LeagueStaff.user_id == target_user_id))
    staff = result.scalar_one_or_none()
    if staff and capability in staff.capabilities:
        remaining = [c for c in staff.capabilities if c != capability]
        if remaining:
            staff.capabilities = remaining
        else:
            # no capabilities left - this row no longer represents any role, drop it so the
            # person stops appearing on the Roles page at all
            await db.delete(staff)
        await db.commit()
    return RedirectResponse(url=f"/league/{league_id}/roles", status_code=303)
