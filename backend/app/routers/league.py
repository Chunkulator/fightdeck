"""
League landing + Roles management. See docs/ARCHITECTURE.md #4 for the capability model and
the EO governance rules this enforces: granting 'eo' is just an offer until accepted, an EO
can't revoke another EO's *accepted* eo capability, and may only resign their own accepted role
once another accepted EO exists in the league.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import (
    can_resign_eo,
    get_current_user,
    get_eo_league_id,
    get_league_capabilities,
    get_my_leagues,
    get_pending_eo_offer,
    require_user,
)
from app.core.database import get_db
from app.core.ids import generate_unique_short_id
from app.core.storage import InvalidImageUpload, delete_image_upload, save_image_upload
from app.core.templating import templates
from app.models import Event, League, LeagueStaff, User

router = APIRouter(prefix="/league")

ALL_CAPABILITIES = ["eo", "referee", "director", "admin", "scrutineer"]


@router.get("")
async def my_leagues(request: Request, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    staff_rows = await get_my_leagues(db, user.id)
    league_ids = [s.league_id for s in staff_rows]
    leagues = []
    if league_ids:
        result = await db.execute(select(League).where(League.id.in_(league_ids)))
        leagues = result.scalars().all()
    blocking_league_id = await get_eo_league_id(db, user.id)
    return templates.TemplateResponse(
        request, "leagues_list.html", {"user": user, "leagues": leagues, "blocking_league_id": blocking_league_id}
    )


@router.get("/new")
async def new_league_form(request: Request, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    """Anybody can create a league - the only gate is the system-wide "EO of at most one league
    at a time" rule (see app.core.auth), so this just tells them why if it applies."""
    blocking_league_id = await get_eo_league_id(db, user.id)
    return templates.TemplateResponse(request, "league_new.html", {"user": user, "blocking_league_id": blocking_league_id})


@router.post("/new")
async def create_league(
    name: str = Form(...), weight_display_unit: str = Form("g"),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    if await get_eo_league_id(db, user.id) is not None:
        return RedirectResponse(url="/league/new?error=already_eo", status_code=303)
    league = League(id=await generate_unique_short_id(db, League), name=name, weight_display_unit=weight_display_unit)
    db.add(league)
    await db.flush()
    # the creator is choosing this, not being offered it - no separate accept step needed
    db.add(LeagueStaff(
        id=await generate_unique_short_id(db, LeagueStaff), league_id=league.id, user_id=user.id,
        capabilities=["eo"], eo_accepted_at=datetime.utcnow(),
    ))
    await db.commit()
    return RedirectResponse(url=f"/league/{league.id}", status_code=303)


@router.get("/{league_id}")
async def league_landing(request: Request, league_id: str, user: User | None = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id) if user else set()
    pending_eo_offer = await get_pending_eo_offer(db, user.id, league_id) if user else False
    events_result = await db.execute(select(Event).where(Event.league_id == league_id).order_by(Event.start_date))
    events = events_result.scalars().all()
    return templates.TemplateResponse(
        request,
        "league_landing.html",
        {
            "user": user,
            "league": league,
            "caps": caps,
            "is_eo": "eo" in caps,
            "pending_eo_offer": pending_eo_offer,
            "events": events,
        },
    )


@router.post("/{league_id}/eo/accept")
async def accept_eo(league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(LeagueStaff).where(LeagueStaff.league_id == league_id, LeagueStaff.user_id == user.id))
    staff = result.scalar_one_or_none()
    if staff and "eo" in staff.capabilities and staff.eo_accepted_at is None:
        staff.eo_accepted_at = datetime.utcnow()
        await db.commit()
    return RedirectResponse(url=f"/league/{league_id}", status_code=303)


@router.post("/{league_id}/eo/decline")
async def decline_eo(league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(LeagueStaff).where(LeagueStaff.league_id == league_id, LeagueStaff.user_id == user.id))
    staff = result.scalar_one_or_none()
    if staff and "eo" in staff.capabilities and staff.eo_accepted_at is None:
        remaining = [c for c in staff.capabilities if c != "eo"]
        if remaining:
            staff.capabilities = remaining
        else:
            await db.delete(staff)
        await db.commit()
    return RedirectResponse(url=f"/league/{league_id}", status_code=303)


@router.post("/{league_id}/logo")
async def upload_league_logo(
    league_id: str, logo: UploadFile = File(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    try:
        url = await save_image_upload(logo, "leagues")
    except InvalidImageUpload:
        return RedirectResponse(url=f"/league/{league_id}?error=bad_upload", status_code=303)
    delete_image_upload(league.logo_url)
    league.logo_url = url
    await db.commit()
    return RedirectResponse(url=f"/league/{league_id}", status_code=303)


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

    if capability == "eo":
        blocking_league_id = await get_eo_league_id(db, target_user_id)
        if blocking_league_id is not None and blocking_league_id != league_id:
            return RedirectResponse(url=f"/league/{league_id}/roles?error=already_eo_elsewhere", status_code=303)

    result = await db.execute(select(LeagueStaff).where(LeagueStaff.league_id == league_id, LeagueStaff.user_id == target_user_id))
    staff = result.scalar_one_or_none()
    if staff is None:
        staff = LeagueStaff(id=await generate_unique_short_id(db, LeagueStaff), league_id=league_id, user_id=target_user_id, capabilities=[])
        db.add(staff)
        await db.flush()
    if capability not in staff.capabilities:
        staff.capabilities = [*staff.capabilities, capability]
        if capability == "eo":
            staff.eo_accepted_at = None  # a fresh grant is always a pending offer, not yet effective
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

    result = await db.execute(select(LeagueStaff).where(LeagueStaff.league_id == league_id, LeagueStaff.user_id == target_user_id))
    staff = result.scalar_one_or_none()

    if capability == "eo" and staff and staff.eo_accepted_at is not None:
        # already accepted - the strong protection applies: only self-resign, and only once
        # another accepted EO exists. An unaccepted offer (eo_accepted_at is None) skips all of
        # this - it's just an offer, and any current EO can rescind it, theirs or someone else's.
        if target_user_id != user.id:
            return RedirectResponse(url=f"/league/{league_id}/roles?error=cant_revoke_other_eo", status_code=303)
        if not await can_resign_eo(db, league_id, user.id):
            return RedirectResponse(url=f"/league/{league_id}/roles?error=no_other_eo", status_code=303)

    if staff and capability in staff.capabilities:
        remaining = [c for c in staff.capabilities if c != capability]
        if remaining:
            staff.capabilities = remaining
        else:
            # no capabilities left - this row no longer represents any role, drop it so the
            # person stops appearing on the Roles page at all
            await db.delete(staff)
        if capability == "eo" and remaining:
            staff.eo_accepted_at = None
        await db.commit()
    return RedirectResponse(url=f"/league/{league_id}/roles", status_code=303)
