"""
League landing + Roles management. See docs/ARCHITECTURE.md #4 for the capability model and
the EO governance rules this enforces: granting 'eo' is just an offer until accepted, an EO
can't revoke another EO's *accepted* eo capability, and may only resign their own accepted role
once another accepted EO exists in the league.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, select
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
from app.models import (
    Arena,
    ArenaPartition,
    Event,
    League,
    LeagueStaff,
    Ruleset,
    User,
    WeightClassTemplate,
    WeightClassTemplateInspectionItem,
    WeightClassTemplateSubclass,
    weight_class_template_arenas,
)
# Shared with the referee's own per-match rules override (see that function's own docstring) -
# same ruleset_config_form.html editor, same form-parsing logic either way.
from app.routers.events import _ruleset_config_with_defaults, build_ruleset_config_from_form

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


# ---------------------------------------------------------------- Arenas
#
# Arena is a league-owned resource (see its own docstring in app.models.models) - no per-event
# copy, the same row is reused unmodified across every event this league runs, so there's exactly
# one management surface for it, here, rather than one per event.


def _safe_redirect(league_id: str, redirect_to: str | None, fallback_path: str) -> str:
    """redirect_to lets a form (e.g. the "+ New arena" shortcut on the weight-class template
    form) send the browser back to wherever it actually came from instead of always landing on
    the Arenas list - but it's client-submitted, so it's constrained to a path actually under
    this league's own URL space before being trusted, the same guard an open-redirect-conscious
    app would want on any user-suppliable redirect target."""
    if redirect_to and redirect_to.startswith(f"/league/{league_id}/"):
        return redirect_to
    return fallback_path


@router.get("/{league_id}/arenas")
async def league_arenas(request: Request, league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    result = await db.execute(
        select(Arena).where(Arena.league_id == league_id).options(selectinload(Arena.partitions)).order_by(Arena.name)
    )
    arenas = result.scalars().all()
    return templates.TemplateResponse(request, "league_arenas.html", {"user": user, "league": league, "arenas": arenas, "is_eo": True})


@router.post("/{league_id}/arenas/new")
async def create_arena(
    league_id: str, name: str = Form(...), partition_count: int = Form(0), redirect_to: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    arena = Arena(id=await generate_unique_short_id(db, Arena), league_id=league_id, name=name, status="active")
    db.add(arena)
    await db.flush()
    # 0 (the common case - most arenas aren't split into pens, see ArenaPartition's own
    # docstring) means literally no partition rows, not one - the referee console's own
    # partition-switch UI only shows up once an arena actually has more than one, and a single
    # partition on an otherwise-ordinary arena would just be a confusing extra click for no
    # reason, not a real subdivision.
    for i in range(max(0, partition_count)):
        db.add(ArenaPartition(
            id=await generate_unique_short_id(db, ArenaPartition), arena_id=arena.id, name=f"Partition {i + 1}", position=i,
        ))
    await db.commit()
    return RedirectResponse(url=_safe_redirect(league_id, redirect_to, f"/league/{league_id}/arenas"), status_code=303)


@router.post("/{league_id}/arenas/{arena_id}/status")
async def set_arena_status(
    league_id: str, arena_id: str, status: str = Form(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    arena = await db.get(Arena, arena_id)
    if arena and arena.league_id == league_id:
        arena.status = status
        await db.commit()
    return RedirectResponse(url=f"/league/{league_id}/arenas", status_code=303)


# ---------------------------------------------------------------- Classes (WeightClassTemplate)
#
# A reusable weight-class DEFINITION (name, weight limit, subclass bonuses, safety checklist,
# compatible arenas, rules bullets) - see WeightClassTemplate's own docstring for how this
# relates to the per-event WeightClass row Entries/Stages/results actually attach to (that one's
# still managed from the event's own EO dashboard, cloned from one of these).

_GRAMS_PER_UNIT = {"g": 1.0, "kg": 1000.0, "lb": 453.59237}


def _to_grams(value: float, unit: str) -> int:
    return round(value * _GRAMS_PER_UNIT.get(unit, 1.0))


def _from_grams(grams: int, unit: str) -> float | int:
    """int, not float, whenever the conversion lands on a whole number (the overwhelmingly
    common case for "g", the default unit - almost every weight limit is a round number of
    grams) - a plain float would render "1360.0" in the form's number input instead of "1360"."""
    per_unit = _GRAMS_PER_UNIT.get(unit, 1.0)
    value = round(grams / per_unit, 4)
    return int(value) if value == int(value) else value


@router.get("/{league_id}/classes")
async def league_classes(request: Request, league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    result = await db.execute(
        select(WeightClassTemplate)
        .where(WeightClassTemplate.league_id == league_id)
        .options(selectinload(WeightClassTemplate.subclasses), selectinload(WeightClassTemplate.compatible_arenas))
        .order_by(WeightClassTemplate.name)
    )
    class_templates = result.scalars().all()
    return templates.TemplateResponse(
        request, "league_classes.html",
        {"user": user, "league": league, "class_templates": class_templates, "weight_unit": league.weight_display_unit, "is_eo": True},
    )


async def _class_form_context(db: AsyncSession, league: League, template: WeightClassTemplate | None) -> dict:
    arenas_result = await db.execute(select(Arena).where(Arena.league_id == league.id).order_by(Arena.name))
    arenas = arenas_result.scalars().all()
    weight_unit = league.weight_display_unit
    return {
        "league": league,
        "template": template,
        "arenas": arenas,
        "compatible_arena_ids": {a.id for a in template.compatible_arenas} if template else set(),
        "weight_unit": weight_unit,
        "base_weight_display": _from_grams(template.base_max_weight_g, weight_unit) if template else "",
        "is_eo": True,
    }


@router.get("/{league_id}/classes/new")
async def new_class_form(request: Request, league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    ctx = await _class_form_context(db, league, None)
    return templates.TemplateResponse(request, "league_class_form.html", {"user": user, **ctx})


@router.get("/{league_id}/classes/{template_id}/edit")
async def edit_class_form(
    request: Request, league_id: str, template_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    template = await db.get(
        WeightClassTemplate, template_id,
        options=[
            selectinload(WeightClassTemplate.subclasses),
            selectinload(WeightClassTemplate.inspection_items),
            selectinload(WeightClassTemplate.compatible_arenas),
        ],
    )
    ctx = await _class_form_context(db, league, template)
    return templates.TemplateResponse(request, "league_class_form.html", {"user": user, **ctx})


async def _save_class_form(db: AsyncSession, league: League, request: Request, template: WeightClassTemplate | None) -> None:
    """Shared by create and update - a class template's subclass list, safety checklist, and
    compatible-arena set are each wholesale-replaced from the submitted form rather than diffed
    row by row (delete-then-reinsert): simpler, and cheap enough for lists this short (a handful
    of subclasses/checks per class) that there's no real cost to matching stage_row's own
    clone-driven "just re-render the whole list" approach here at the data layer too."""
    form = await request.form()
    name = (form.get("name") or "").strip()
    weight_unit = form.get("weight_unit") or league.weight_display_unit
    base_weight = float(form.get("base_weight") or 0)
    rules_bullets = [line.strip() for line in (form.get("rules_bullets") or "").splitlines() if line.strip()]

    if template is None:
        template = WeightClassTemplate(id=await generate_unique_short_id(db, WeightClassTemplate), league_id=league.id)
        db.add(template)
    template.name = name
    template.base_max_weight_g = _to_grams(base_weight, weight_unit)
    template.rules_bullets = rules_bullets
    await db.flush()

    await db.execute(delete(WeightClassTemplateSubclass).where(WeightClassTemplateSubclass.template_id == template.id))
    for position, (sub_name, bonus) in enumerate(zip(form.getlist("subclass_name"), form.getlist("subclass_bonus"))):
        if not sub_name.strip():
            continue
        db.add(WeightClassTemplateSubclass(
            id=await generate_unique_short_id(db, WeightClassTemplateSubclass),
            template_id=template.id, name=sub_name.strip(), bonus_percent=float(bonus or 0), position=position,
        ))

    await db.execute(delete(WeightClassTemplateInspectionItem).where(WeightClassTemplateInspectionItem.template_id == template.id))
    check_keys = form.getlist("check_key")
    check_labels = form.getlist("check_label")
    check_kinds = form.getlist("check_kind")  # pass_fail|measured - a <select>, always one value per row (unlike a checkbox, never silently absent - see the row macro's own comment)
    check_max_values = form.getlist("check_max_value")
    for position, (key, label, kind, max_value) in enumerate(zip(check_keys, check_labels, check_kinds, check_max_values)):
        if not label.strip():
            continue
        db.add(WeightClassTemplateInspectionItem(
            id=await generate_unique_short_id(db, WeightClassTemplateInspectionItem),
            template_id=template.id,
            key=(key.strip() or label.strip().lower().replace(" ", "_")),
            label=label.strip(),
            requires_measurement=(kind == "measured"),
            max_value=float(max_value) if kind == "measured" and max_value else None,
            position=position,
        ))

    # Raw Core-level delete+insert against the association table itself, not an ORM
    # `template.compatible_arenas = [...]` assignment - that traded-off-simpler form always fires
    # a lazy-load for the relationship's CURRENT value first (to diff against the new one for
    # change-tracking), even on a brand-new object with nothing to load, which needs sync IO async
    # SQLAlchemy doesn't allow outside an explicit await (MissingGreenlet). Same wholesale-replace
    # shape as the subclasses/checklist deletes above regardless, just at the table level.
    submitted_arena_ids = form.getlist("compatible_arena_ids")
    valid_arena_ids = (await db.execute(
        select(Arena.id).where(Arena.id.in_(submitted_arena_ids), Arena.league_id == league.id)
    )).scalars().all()
    await db.execute(delete(weight_class_template_arenas).where(weight_class_template_arenas.c.template_id == template.id))
    if valid_arena_ids:
        await db.execute(
            weight_class_template_arenas.insert(),
            [{"template_id": template.id, "arena_id": arena_id} for arena_id in valid_arena_ids],
        )

    await db.commit()


@router.post("/{league_id}/classes/new")
async def create_class(request: Request, league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    await _save_class_form(db, league, request, None)
    return RedirectResponse(url=f"/league/{league_id}/classes", status_code=303)


@router.post("/{league_id}/classes/{template_id}")
async def update_class(
    request: Request, league_id: str, template_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    template = await db.get(WeightClassTemplate, template_id)
    if template is None or template.league_id != league_id:
        return RedirectResponse(url=f"/league/{league_id}/classes", status_code=303)
    await _save_class_form(db, league, request, template)
    return RedirectResponse(url=f"/league/{league_id}/classes", status_code=303)


# ---------------------------------------------------------------- Rulesets
#
# Reusable, named rules templates (end-conditions/timers/decision-mode/crowd-vote - see Ruleset's
# own docstring) a Stage picks by reference (Stage.ruleset_id) - unlike WeightClassTemplate, there
# is no per-event clone step: a Ruleset carries no competition state of its own (just config), so
# the exact same row can be safely shared and referenced by many stages across many events at
# once, same as Arena. No delete here either, same reasoning as Classes not having one - Stage's
# own ruleset_id FK isn't nullable, so removing a Ruleset already in use would either violate that
# constraint or silently orphan stages; retiring isn't offered since (unlike Arena) there's no
# status field or existing convention for one on this table.


@router.get("/{league_id}/rulesets")
async def league_rulesets(request: Request, league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    result = await db.execute(select(Ruleset).where(Ruleset.league_id == league_id).order_by(Ruleset.name))
    rulesets = result.scalars().all()
    return templates.TemplateResponse(request, "league_rulesets.html", {"user": user, "league": league, "rulesets": rulesets, "is_eo": True})


@router.get("/{league_id}/rulesets/new")
async def new_ruleset_form(request: Request, league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    return templates.TemplateResponse(
        request, "league_ruleset_form.html",
        {"user": user, "league": league, "ruleset": None, "config": _ruleset_config_with_defaults({}), "is_eo": True},
    )


@router.get("/{league_id}/rulesets/{ruleset_id}/edit")
async def edit_ruleset_form(
    request: Request, league_id: str, ruleset_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    ruleset = await db.get(Ruleset, ruleset_id)
    if ruleset is None or ruleset.league_id != league_id:
        return RedirectResponse(url=f"/league/{league_id}/rulesets", status_code=303)
    return templates.TemplateResponse(
        request, "league_ruleset_form.html",
        {"user": user, "league": league, "ruleset": ruleset, "config": _ruleset_config_with_defaults(ruleset.config), "is_eo": True},
    )


async def _save_ruleset_form(db: AsyncSession, league: League, request: Request, ruleset: Ruleset | None) -> None:
    form = await request.form()
    config = build_ruleset_config_from_form(
        form.getlist("phase_name"), form.getlist("phase_duration_seconds"), form.getlist("phase_obstacles"),
        form.get("ko_countdown_seconds"), form.get("release_timer_seconds"), form.get("pre_match_countdown_seconds") or "4",
        form.get("tap_out_enabled") == "true",
        reference_config=ruleset.config if ruleset else {},
        crowd_vote_authoritative=(form.get("crowd_vote_authoritative") == "true"),
    )
    if ruleset is None:
        ruleset = Ruleset(id=await generate_unique_short_id(db, Ruleset), league_id=league.id)
        db.add(ruleset)
    ruleset.name = (form.get("name") or "").strip() or "Untitled ruleset"
    ruleset.config = config
    await db.commit()


@router.post("/{league_id}/rulesets/new")
async def create_ruleset(request: Request, league_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    await _save_ruleset_form(db, league, request, None)
    return RedirectResponse(url=f"/league/{league_id}/rulesets", status_code=303)


@router.post("/{league_id}/rulesets/{ruleset_id}")
async def update_ruleset(
    request: Request, league_id: str, ruleset_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    league = await db.get(League, league_id)
    caps = await get_league_capabilities(db, user.id, league_id)
    if "eo" not in caps:
        return RedirectResponse(url=f"/league/{league_id}?error=not_authorized")
    ruleset = await db.get(Ruleset, ruleset_id)
    if ruleset is None or ruleset.league_id != league_id:
        return RedirectResponse(url=f"/league/{league_id}/rulesets", status_code=303)
    await _save_ruleset_form(db, league, request, ruleset)
    return RedirectResponse(url=f"/league/{league_id}/rulesets", status_code=303)
