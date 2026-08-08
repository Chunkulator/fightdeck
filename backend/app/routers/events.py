"""
Event discovery + the event hub. Each event has a unique URL; anyone can view it (the public
View tab), but which other tabs are visible depends on the viewer's league-wide capabilities
(EO/admin -> EO tab, director -> Direct, scrutineer -> Scrutineering, referee -> Referee) plus
whether any of their teams have a robot entered here (-> Compete). See
docs/ARCHITECTURE.md #4 and #14.
"""
import copy
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import get_current_user, get_league_capabilities, require_user
from app.core.database import get_db
from app.core.ids import generate_unique_short_id
from app.core.storage import InvalidImageUpload, delete_image_upload, save_image_upload
from app.core.templating import templates
from app.models import (
    Arena,
    ArenaPartition,
    Entry,
    Event,
    InspectionItemDefinition,
    League,
    Match,
    MatchParticipant,
    Robot,
    RobotEventInspectionStatus,
    RobotEventWeighIn,
    Team,
    TeamMember,
    User,
    WeightClass,
    WeightClassSubclass,
    WeightClassTemplate,
)
from app.services import match_state
from app.services.eligibility import get_ineligible_robot_ids_for_weight_class, get_weight_class_id_for_stage

router = APIRouter(prefix="/events")

READINESS_LABELS = {
    "unknown": "Unknown",
    "ready_to_load": "Ready to Load",
    "loading_in": "Loading In",
    "loaded_in": "Loaded In",
    "ready_to_fight": "Ready to Fight",
    "dns": "DNS",
}


def _epoch_ms(dt: datetime | None) -> int | None:
    """Every stored datetime in this codebase is naive UTC (datetime.utcnow()) - attach that
    explicitly before converting, since a naive .timestamp() call assumes local time and would
    give the wrong epoch value otherwise. Used so the client can compute a running clock's
    remaining time from this absolute instant instead of a locally-ticked counter, which is
    what let two devices watching the same match drift up to ~2s apart (see live.js tickClock -
    each device's own setInterval phase, not the actual elapsed time, was driving the display)."""
    if dt is None:
        return None
    return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1000)


async def _is_demo_league(db: AsyncSession, league_id: str) -> bool:
    """True for a league auto-created by app.services.demo for a try-it-out session - the referee
    console shows a Reset button instead of nothing changing here at all otherwise."""
    league = await db.get(League, league_id)
    return bool(league and league.demo_session_id is not None)


async def _viewer_context(db: AsyncSession, user: User | None, event: Event | None) -> dict:
    """Raises a 404 if `event` is None - every single call site does `event = await db.get(Event,
    event_id)` immediately followed by this call with no None-check in between (a stale/bad
    event_id is the only way `event` ever arrives here None), so catching it once, centrally,
    turns what would otherwise be an unhandled AttributeError on `event.league_id` (a 500) into
    the 404 a nonexistent resource should actually produce - for every caller, including ones
    written after this comment."""
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    caps = await get_league_capabilities(db, user.id, event.league_id) if user else set()
    can_compete = False
    has_confirmed_entry = False
    if user:
        entries_query = (
            select(Entry.id, Entry.status)
            .join(Robot, Robot.id == Entry.robot_id)
            .join(TeamMember, TeamMember.team_id == Robot.team_id)
            .join(WeightClass, WeightClass.id == Entry.weight_class_id)
            .where(TeamMember.user_id == user.id, WeightClass.event_id == event.id)
        )
        result = await db.execute(entries_query)
        rows = result.all()
        can_compete = len(rows) > 0
        has_confirmed_entry = any(status == "confirmed" for _id, status in rows)
    return {
        "is_eo": "eo" in caps,
        "is_admin": "admin" in caps,
        "is_director": "director" in caps,
        "is_scrutineer": "scrutineer" in caps,
        "is_referee": "referee" in caps,
        "can_compete": can_compete,
        "has_confirmed_entry": has_confirmed_entry,
    }


@router.get("")
async def list_events(request: Request, q: str = "", user: User | None = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    stmt = (
        select(Event)
        .join(League, League.id == Event.league_id)
        .where(League.demo_session_id.is_(None))
        .order_by(Event.start_date)
    )
    if q:
        stmt = stmt.where(Event.location.ilike(f"%{q}%"))
    result = await db.execute(stmt)
    events = result.scalars().all()
    return templates.TemplateResponse(request, "events_list.html", {"user": user, "events": events, "q": q})


@router.get("/{event_id}")
async def event_hub(request: Request, event_id: str, user: User | None = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Not a page of its own - redirects to whichever tab is most relevant for this viewer,
    in priority order: EO/admin > referee > scrutineer > director > compete (if a robot of
    theirs is confirmed here) > the public view."""
    event = await db.get(Event, event_id)
    if user is None:
        return RedirectResponse(url=f"/events/{event_id}/view")
    ctx = await _viewer_context(db, user, event)
    if ctx["is_eo"] or ctx["is_admin"]:
        return RedirectResponse(url=f"/events/{event_id}/eo")
    if ctx["is_referee"]:
        return RedirectResponse(url=f"/events/{event_id}/referee")
    if ctx["is_scrutineer"]:
        return RedirectResponse(url=f"/events/{event_id}/scrutineering")
    if ctx["is_director"]:
        return RedirectResponse(url=f"/events/{event_id}/direct")
    if ctx["has_confirmed_entry"]:
        return RedirectResponse(url=f"/events/{event_id}/compete")
    return RedirectResponse(url=f"/events/{event_id}/view")


# ---------------------------------------------------------------- EO tab (entries + queues)


@router.get("/{event_id}/eo")
async def eo_dashboard(request: Request, event_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not (ctx["is_eo"] or ctx["is_admin"]):
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")

    arenas_result = await db.execute(select(Arena).where(Arena.league_id == event.league_id).order_by(Arena.name))
    arenas = arenas_result.scalars().all()
    queues = {}
    for arena in arenas:
        m_result = await db.execute(
            select(Match)
            .where(Match.arena_id == arena.id, Match.state != "complete")
            .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
            .order_by(Match.queue_position)
        )
        queues[arena.id] = m_result.scalars().all()

    wc_result = await db.execute(
        select(WeightClass).where(WeightClass.event_id == event_id).options(selectinload(WeightClass.entries).selectinload(Entry.robot))
    )
    weight_classes = wc_result.scalars().all()

    # Every league-level class DEFINITION available to start THIS event's actual competition from
    # (see WeightClassTemplate's own docstring) - offered on the "Add weight class" picker below.
    templates_result = await db.execute(
        select(WeightClassTemplate).where(WeightClassTemplate.league_id == event.league_id).order_by(WeightClassTemplate.name)
    )
    class_templates = templates_result.scalars().all()

    return templates.TemplateResponse(
        request,
        "event_eo.html",
        {
            "user": user, "event": event, "arenas": arenas, "queues": queues,
            "weight_classes": weight_classes, "class_templates": class_templates, **ctx,
        },
    )


@router.post("/{event_id}/eo/match/{match_id}/move")
async def move_match(event_id: str, match_id: str, direction: str = Form(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    match = await db.get(Match, match_id)
    result = await db.execute(select(Match).where(Match.arena_id == match.arena_id, Match.state != "complete").order_by(Match.queue_position))
    queue = result.scalars().all()
    idx = next(i for i, m in enumerate(queue) if m.id == match.id)
    swap_idx = idx - 1 if direction == "up" else idx + 1
    if 0 <= swap_idx < len(queue):
        other = queue[swap_idx]
        match.queue_position, other.queue_position = other.queue_position, match.queue_position
        await db.commit()
    return RedirectResponse(url=f"/events/{event_id}/eo", status_code=303)


@router.post("/{event_id}/eo/entry/{entry_id}/status")
async def set_entry_status(event_id: str, entry_id: str, status: str = Form(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    entry = await db.get(Entry, entry_id)
    entry.status = status
    await db.commit()
    return RedirectResponse(url=f"/events/{event_id}/eo", status_code=303)


@router.post("/{event_id}/eo/weight-class/new")
async def create_weight_class_from_template(
    event_id: str, template_id: str = Form(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    """Clones a league WeightClassTemplate (name, weight limit, subclasses, rules bullets, safety
    checklist) into a fresh WeightClass for THIS event - the row Entries/Stages/results actually
    attach to (see that class's own docstring). Cloned, not shared: editing the template
    afterward never retroactively changes this event's own copy."""
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not (ctx["is_eo"] or ctx["is_admin"]):
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")

    template = await db.get(
        WeightClassTemplate, template_id,
        options=[selectinload(WeightClassTemplate.subclasses), selectinload(WeightClassTemplate.inspection_items)],
    )
    if template is None or template.league_id != event.league_id:
        return RedirectResponse(url=f"/events/{event_id}/eo", status_code=303)

    wc = WeightClass(
        id=await generate_unique_short_id(db, WeightClass),
        event_id=event_id,
        template_id=template.id,
        name=template.name,
        base_max_weight_g=template.base_max_weight_g,
        rules_bullets=list(template.rules_bullets),
        admission_mode="auto_confirm",
        waitlist_auto_promote=True,
    )
    db.add(wc)
    await db.flush()
    for sub in template.subclasses:
        db.add(WeightClassSubclass(
            id=await generate_unique_short_id(db, WeightClassSubclass),
            weight_class_id=wc.id, name=sub.name, bonus_percent=sub.bonus_percent, position=sub.position,
        ))
    for item in template.inspection_items:
        db.add(InspectionItemDefinition(
            id=await generate_unique_short_id(db, InspectionItemDefinition),
            weight_class_id=wc.id, key=item.key, label=item.label,
            requires_measurement=item.requires_measurement, max_value=item.max_value, position=item.position,
        ))
    await db.commit()
    return RedirectResponse(url=f"/events/{event_id}/eo", status_code=303)


@router.post("/{event_id}/eo/image")
async def upload_event_image(
    event_id: str, image: UploadFile = File(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not (ctx["is_eo"] or ctx["is_admin"]):
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")
    try:
        url = await save_image_upload(image, "events")
    except InvalidImageUpload:
        return RedirectResponse(url=f"/events/{event_id}/eo?error=bad_upload", status_code=303)
    delete_image_upload(event.image_url)
    event.image_url = url
    await db.commit()
    return RedirectResponse(url=f"/events/{event_id}/eo", status_code=303)


# ---------------------------------------------------------------- Direct tab (placeholder)


@router.get("/{event_id}/direct")
async def direct_console(request: Request, event_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not ctx["is_director"]:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")
    arenas_result = await db.execute(select(Arena).where(Arena.league_id == event.league_id).order_by(Arena.name))
    arenas = arenas_result.scalars().all()
    return templates.TemplateResponse(request, "event_direct.html", {"user": user, "event": event, "arenas": arenas, **ctx})


# ---------------------------------------------------------------- Scrutineering tab


def _weight_threshold_g(wc: WeightClass, locomotion_type: str) -> float:
    """wc.subclasses replaces the old fixed shuffler_multiplier/walker_multiplier fields with an
    arbitrary, EO-named list (see WeightClassTemplateSubclass's own docstring) - matched here by
    name against Robot.locomotion_type, which is still a fixed wheeled/shuffler/walker string
    (team_landing.html's registration dropdown isn't generalized yet, only weight-class SETUP is
    - see docs/ARCHITECTURE.md #20). Case-insensitive so the 3 built-in subclass defaults
    ("Wheeled"/"Shuffler"/"Walker") still match a robot's lowercase locomotion_type out of the
    box. No match (an EO-defined subclass with a name that doesn't correspond to any of Robot's 3
    fixed values, or a class with no subclasses at all) falls back to the base weight, no bonus -
    the same behavior "wheeled" already got under the old fixed fields."""
    for sub in wc.subclasses:
        if sub.name.lower() == locomotion_type.lower():
            return wc.base_max_weight_g * (1 + sub.bonus_percent / 100)
    return wc.base_max_weight_g


@router.get("/{event_id}/scrutineering")
async def scrutineering(request: Request, event_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not ctx["is_scrutineer"]:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")

    wc_result = await db.execute(
        select(WeightClass).where(WeightClass.event_id == event_id).options(selectinload(WeightClass.subclasses))
    )
    weight_classes = wc_result.scalars().all()

    # one table per weight class, since the checklist columns (InspectionItemDefinition) are
    # defined per weight class and can differ - e.g. "no_wedges"/"max_weapon_rpm" only apply
    # to some classes
    tables = []
    for wc in weight_classes:
        items_result = await db.execute(
            select(InspectionItemDefinition).where(InspectionItemDefinition.weight_class_id == wc.id)
            .order_by(InspectionItemDefinition.position)
        )
        items = items_result.scalars().all()

        entries_result = await db.execute(
            select(Entry).where(Entry.weight_class_id == wc.id).options(selectinload(Entry.robot))
        )
        table_rows = []
        for entry in entries_result.scalars().all():
            robot = entry.robot
            weighin_result = await db.execute(
                select(RobotEventWeighIn).where(RobotEventWeighIn.robot_id == robot.id, RobotEventWeighIn.weight_class_id == wc.id)
            )
            weighin = weighin_result.scalar_one_or_none()
            if weighin is None:
                weighin = RobotEventWeighIn(
                    id=await generate_unique_short_id(db, RobotEventWeighIn), robot_id=robot.id, weight_class_id=wc.id, status="pending"
                )
                db.add(weighin)
                await db.flush()

            item_cells = []
            for item in items:
                st_result = await db.execute(
                    select(RobotEventInspectionStatus).where(
                        RobotEventInspectionStatus.robot_id == robot.id, RobotEventInspectionStatus.item_id == item.id
                    )
                )
                status_row = st_result.scalar_one_or_none()
                if status_row is None:
                    status_row = RobotEventInspectionStatus(
                        id=await generate_unique_short_id(db, RobotEventInspectionStatus),
                        robot_id=robot.id, item_id=item.id, status="not_checked",
                    )
                    db.add(status_row)
                    await db.flush()
                item_cells.append(status_row)

            eligible = weighin.status == "compliant" and all(c.status == "passed" for c in item_cells)
            table_rows.append(
                {
                    "robot": robot,
                    "threshold_g": _weight_threshold_g(wc, robot.locomotion_type),
                    "weighin": weighin,
                    "item_cells": item_cells,
                    "eligible": eligible,
                }
            )
        tables.append({"weight_class": wc, "checklist_items": items, "rows": table_rows})
    await db.commit()

    return templates.TemplateResponse(request, "event_scrutineering.html", {"user": user, "event": event, "tables": tables, **ctx})


@router.post("/{event_id}/scrutineering/weighin/{weighin_id}")
async def set_weighin(
    event_id: str, weighin_id: str, measured_weight_g: float = Form(...), user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    weighin = await db.get(RobotEventWeighIn, weighin_id)
    robot = await db.get(Robot, weighin.robot_id)
    wc = await db.get(WeightClass, weighin.weight_class_id, options=[selectinload(WeightClass.subclasses)])
    threshold = _weight_threshold_g(wc, robot.locomotion_type)
    weighin.measured_weight_g = measured_weight_g
    weighin.status = "compliant" if measured_weight_g <= threshold else "overweight"
    weighin.checked_by = user.id
    weighin.checked_at = datetime.utcnow()
    await db.commit()
    return RedirectResponse(url=f"/events/{event_id}/scrutineering", status_code=303)


_NEXT_INSPECTION_STATUS = {"not_checked": "passed", "passed": "failed", "failed": "not_checked"}


@router.post("/{event_id}/scrutineering/inspection/{status_id}/cycle")
async def cycle_inspection_status(
    event_id: str, status_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)
):
    """One click steps a checklist item through not_checked -> passed -> failed -> not_checked."""
    row = await db.get(RobotEventInspectionStatus, status_id)
    row.status = _NEXT_INSPECTION_STATUS[row.status]
    row.checked_by = user.id
    row.checked_at = datetime.utcnow()
    await db.commit()
    return RedirectResponse(url=f"/events/{event_id}/scrutineering", status_code=303)


# ---------------------------------------------------------------- Referee tab
#
# The referee console has two distinct modes, each its own page:
#   - the queue view (referee_console/referee_queue.html) - awaiting-decision matches, the
#     next-to-start or currently-live match as one tile, and the rest of the queue behind it.
#   - the live view (referee_live, referee_live.html) - the single currently-live match's timer and
#     controls (KO/release/tap-out/pause). A match is "live" while state is one of
#     countdown/active/paused; everything else belongs to the queue view.
# Action routes below mostly redirect straight to the live view regardless of whether the
# action actually keeps the match live - referee_live itself redirects back to the queue view
# whenever there's no longer a live match, so that one rule handles every "the fight just ended"
# transition (cancel, KO resolving to a decision, time running out, etc.) uniformly.


LIVE_STATES = ["countdown", "active", "paused"]
QUEUED_STATES = ["scheduled", "loading"]


async def _arena_partitions(db: AsyncSession, arena_id: str) -> list[ArenaPartition]:
    """Most arenas have none of these - only arenas physically split into pens that share one
    match clock (see docs/ARCHITECTURE.md #18) get any rows here at all."""
    result = await db.execute(select(ArenaPartition).where(ArenaPartition.arena_id == arena_id).order_by(ArenaPartition.position))
    return list(result.scalars().all())


def _resolve_partition_id(partitions: list[ArenaPartition], requested: str | None) -> str | None:
    """None for an unpartitioned arena (the common case - every match's partition_id is None
    forever, so filtering by it below is a no-op). For a partitioned arena, whatever was
    requested (a tab click) if it's actually one of this arena's partitions, else the first one -
    there's always a partition selected once any exist, never an ambiguous "none of the above"."""
    if not partitions:
        return None
    valid_ids = {p.id for p in partitions}
    return requested if requested in valid_ids else partitions[0].id


async def _live_match_for_slot(db: AsyncSession, arena_id: str, partition_id: str | None) -> Match | None:
    """The match that per-fight action routes (ready/KO/release/tap-out/decision/etc.) apply to
    for one specific partition slot (or the whole arena, for an unpartitioned arena where
    partition_id is always None) - whichever match is currently live in that slot if one exists,
    else the front of that slot's queue. See _currently_live_match_for_slot's docstring for why
    this is resolved by *state* rather than by ordering both groups together."""
    return await _currently_live_match_for_slot(db, arena_id, partition_id) or await _next_up_match_for_slot(db, arena_id, partition_id)


async def _currently_live_match_for_slot(db: AsyncSession, arena_id: str, partition_id: str | None) -> Match | None:
    """Deliberately resolved by *state* rather than by ordering both groups together by
    queue_position and taking the lowest: at most one match is ever live in a given slot at a
    time by construction, so there's no ordering ambiguity to resolve there, and mixing the two
    previously let a queued match's position drift below the live match's (e.g. from repeated
    cancels re-fronting it - see cancel_match) and silently steal actions meant for the real live
    match."""
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == arena_id, Match.partition_id == partition_id, Match.state.in_(LIVE_STATES))
        .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        .order_by(Match.queue_position)
    )
    return result.scalars().first()


async def _currently_live_match_for_arena(db: AsyncSession, arena_id: str) -> Match | None:
    """Arena-wide, ignoring which partition (if any) it's in - used to tell whether *anything* is
    live right now, and as the shared clock's representative match (every match currently live
    across an arena's partitions is kept in lockstep by the group actions below, so any one of
    them reads the same clock/phase state as the rest)."""
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == arena_id, Match.state.in_(LIVE_STATES))
        .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        .order_by(Match.queue_position)
    )
    return result.scalars().first()


async def _matches_in_states_for_arena(db: AsyncSession, arena_id: str, states: list[str]) -> list[Match]:
    """Every match across ALL of an arena's partitions currently in one of `states` - the group
    that a shared-clock action (start/confirm/pause/resume/time-expire) applies to at once, since
    one clock governs every partition's fight together (see docs/ARCHITECTURE.md #18)."""
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == arena_id, Match.state.in_(states))
        .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        .order_by(Match.queue_position)
    )
    return list(result.scalars().all())


async def _next_up_match_for_slot(db: AsyncSession, arena_id: str, partition_id: str | None) -> Match | None:
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == arena_id, Match.partition_id == partition_id, Match.state.in_(QUEUED_STATES))
        .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        .order_by(Match.queue_position)
    )
    return result.scalars().first()


async def _decided_match_for_slot(db: AsyncSession, arena_id: str, partition_id: str | None) -> Match | None:
    """A partition's fight can resolve (KO, tap-out, time running out...) while some other
    partition is still going under the still-running shared clock - the live view needs
    something to show for this slot in that gap, rather than just going blank. Prefers a match
    still awaiting a decision (there's something to act on) over the most recently completed one
    (there's nothing left to do here but show the result) - `cancel_match` is the only thing that
    clears `partition_id`, so a decided match still reports which slot it belongs to."""
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == arena_id, Match.partition_id == partition_id, Match.state == "awaiting_decision")
        .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        .order_by(Match.queue_position)
    )
    awaiting = result.scalars().first()
    if awaiting:
        return awaiting
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == arena_id, Match.partition_id == partition_id, Match.state == "complete")
        .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        .order_by(Match.completed_at.desc())
        .limit(1)
    )
    return result.scalars().first()


async def _partition_readiness(db: AsyncSession, arena_id: str, partitions: list[ArenaPartition]) -> tuple[bool, list[Match], list[str]]:
    """Whether every partition slot currently holding a match (or the single unpartitioned slot)
    is ready to start - an empty slot (nothing loaded there) doesn't block starting the ones that
    are ready, but a slot WITH a match that isn't fully ready blocks starting *any* of them,
    since one shared clock is about to start for the whole group (see docs/ARCHITECTURE.md #18).
    Returns (all_ready, every loaded match regardless of readiness, names of the not-yet-ready
    partitions for the Load In pane's message)."""
    slots = [(p.id, p.name) for p in partitions] or [(None, None)]
    matches = []
    not_ready_names = []
    for slot_id, slot_name in slots:
        m = await _next_up_match_for_slot(db, arena_id, slot_id)
        if m:
            matches.append(m)
            # See match_state.is_match_ready_to_start for exactly what "ready" means - the same
            # check begin_pre_match_countdown itself uses, so this can't drift out of sync with
            # what actually happens when the group-start action fires below.
            if not match_state.is_match_ready_to_start(m, m.participants):
                not_ready_names.append(slot_name)
    return (not not_ready_names, matches, not_ready_names)


async def _unassigned_matches_for_arena(db: AsyncSession, arena_id: str, exclude_id: str | None) -> list[Match]:
    """The shared "Up Next" pool - queued matches not yet loaded into any partition slot (for an
    unpartitioned arena, that's simply every queued match, exactly as before partitions existed).
    Read-only preview tiles apart from the one excluded (already shown as the current slot's Load
    In tile), not yet interactive."""
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == arena_id, Match.partition_id.is_(None), Match.state.in_(QUEUED_STATES))
        .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        .order_by(Match.queue_position)
    )
    return [m for m in result.scalars().all() if m.id != exclude_id]


async def _awaiting_decision_matches_for_arena(db: AsyncSession, arena_id: str) -> list[Match]:
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == arena_id, Match.state == "awaiting_decision")
        .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        .order_by(Match.queue_position.desc())
    )
    return list(result.scalars().all())


RECENT_MATCHES_PAGE_SIZE = 5


async def _recent_matches_for_arena(db: AsyncSession, arena_id: str, completed_limit: int) -> tuple[list[Match], bool]:
    """The queue view's Recent Matches panel: every match still awaiting a decision (always
    shown in full - there's no reasonable "too many pending decisions to display" case, a referee
    needs to see all of them) plus the `completed_limit` most recently completed matches,
    oldest first (newest at the bottom, closest to Load In/Up Next below it). Returns (combined
    list, has_more) - has_more drives whether the "Earlier matches" button renders at all,
    fetching one extra completed row to answer that without a separate count query. That button
    sits above the list (see referee_queue.html) - loading more history inserts *older* matches,
    which now belong above the current oldest entry, right where the button already is.

    Both buckets are selected/ordered by queue_position, not completed_at: queue_position is
    assigned once at scheduling and never changes, whereas completed_at is stamped fresh the
    instant a referee enters a decision. Sorting the combined list by completed_at would make a
    match jump to a different position in the list the moment it's decided, reshuffling the
    whole panel out from under the referee mid-click. queue_position keeps every match's slot
    stable across its awaiting_decision -> complete transition."""
    awaiting = await _awaiting_decision_matches_for_arena(db, arena_id)
    result = await db.execute(
        select(Match)
        .where(Match.arena_id == arena_id, Match.state == "complete")
        .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        .order_by(Match.queue_position.desc())
        .limit(completed_limit + 1)
    )
    completed = list(result.scalars().all())
    has_more = len(completed) > completed_limit
    combined = sorted(awaiting + completed[:completed_limit], key=lambda m: m.queue_position)
    return combined, has_more


@router.get("/{event_id}/referee")
async def referee_arena_picker(request: Request, event_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not ctx["is_referee"]:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")
    result = await db.execute(select(Arena).where(Arena.league_id == event.league_id, Arena.status == "active").order_by(Arena.name))
    arenas = result.scalars().all()
    return templates.TemplateResponse(request, "referee_pick_arena.html", {"user": user, "event": event, "arenas": arenas, **ctx})


async def _ineligible_robot_ids_for_matches(db: AsyncSession, matches: list[Match]) -> set[str]:
    """Batch-computes eligibility across every match passed in, grouping by weight class so an
    arena queue spanning multiple weight classes only costs one batch query per weight class,
    not one per robot."""
    stage_ids = {m.stage_id for m in matches}
    ineligible: set[str] = set()
    for stage_id in stage_ids:
        weight_class_id = await get_weight_class_id_for_stage(db, stage_id)
        ineligible |= await get_ineligible_robot_ids_for_weight_class(db, weight_class_id)
    return ineligible


@router.get("/{event_id}/referee/{arena_id}")
async def referee_console(
    request: Request, event_id: str, arena_id: str, partition: str | None = None, recent_count: int = RECENT_MATCHES_PAGE_SIZE,
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Queue view: Recent Matches (anything awaiting a decision, plus the last `recent_count`
    completed matches - see _recent_matches_for_arena), then one tile that's either the
    currently-live match (click through to the live view) or the next match to load in (ready up
    and start), then the rest of the queue - draggable to reorder, and clickable to load in
    directly.

    Everything below is scoped to `partition` - one specific arena partition's slot, or the
    whole arena for the common case of an unpartitioned one (see docs/ARCHITECTURE.md #18). The
    partition-switch buttons only render once an arena has more than one. `recent_count` is
    independent of partition - Recent Matches is arena-wide, not scoped to one partition slot."""
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not ctx["is_referee"]:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")
    arena = await db.get(Arena, arena_id)
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    live_match = await _currently_live_match_for_slot(db, arena_id, selected_partition_id)
    live_match_clock = match_state.current_clock_seconds(live_match) if live_match else None
    live_match_clock_started_at_ms = (
        _epoch_ms(live_match.clock_started_at) if live_match and live_match.state == "active" else None
    )
    next_match = None if live_match else await _next_up_match_for_slot(db, arena_id, selected_partition_id)
    upcoming_matches = await _unassigned_matches_for_arena(db, arena_id, exclude_id=next_match.id if next_match else None)
    ineligible_robot_ids = await _ineligible_robot_ids_for_matches(
        db, ([next_match] if next_match else []) + upcoming_matches
    )
    recent_matches, has_more_recent = await _recent_matches_for_arena(db, arena_id, recent_count)
    is_demo = await _is_demo_league(db, event.league_id)
    all_partitions_ready, _, not_ready_partition_names = await _partition_readiness(db, arena_id, partitions)
    # Same check _partition_readiness/begin_pre_match_countdown use (see
    # match_state.is_match_ready_to_start) - computed here rather than re-derived in the
    # template, so there's exactly one place that knows what "ready to start" means.
    next_match_ready_to_start = next_match is not None and match_state.is_match_ready_to_start(next_match, next_match.participants)
    return templates.TemplateResponse(
        request,
        "referee_queue.html",
        {
            "user": user,
            "event": event,
            "arena": arena,
            "partitions": partitions,
            "selected_partition_id": selected_partition_id,
            "live_match": live_match,
            "live_match_clock": live_match_clock,
            "live_match_clock_started_at_ms": live_match_clock_started_at_ms,
            "server_now_ms": _epoch_ms(datetime.utcnow()),
            "next_match": next_match,
            "next_match_ready_to_start": next_match_ready_to_start,
            "upcoming_matches": upcoming_matches,
            "ineligible_robot_ids": ineligible_robot_ids,
            "readiness_labels": READINESS_LABELS,
            "recent_matches": recent_matches,
            "has_more_recent": has_more_recent,
            "recent_count": recent_count,
            "recent_page_size": RECENT_MATCHES_PAGE_SIZE,
            "is_demo": is_demo,
            "all_partitions_ready": all_partitions_ready,
            "not_ready_partition_names": not_ready_partition_names,
            **ctx,
        },
    )


@router.post("/{event_id}/referee/{arena_id}/load-in")
async def action_load_in(
    event_id: str, arena_id: str, match_id: str = Form(...), partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Promotes a scheduled match to the front of the queue - it becomes the Load In tile, and
    whatever was Load In before is pushed back into Up Next, keeping everyone else's relative
    order unchanged.

    Partitioned arenas work differently: there's no single front-of-queue position to swap -
    instead the chosen match is explicitly assigned to this partition slot, and whatever was
    loaded there before is released back into the shared unassigned pool (see
    docs/ARCHITECTURE.md #18)."""
    partitions = await _arena_partitions(db, arena_id)
    if partitions:
        selected_partition_id = _resolve_partition_id(partitions, partition)
        target = await db.get(Match, match_id)
        if target and target.arena_id == arena_id and target.state in QUEUED_STATES:
            current = await _next_up_match_for_slot(db, arena_id, selected_partition_id)
            # Every match loaded across this arena's partitions runs under one shared clock
            # together (see docs/ARCHITECTURE.md #18) and so must share one ruleset - a newly
            # loaded match adopts whatever's already loaded elsewhere in this arena, rather than
            # keeping its own snapshot and clashing with the others (see match_config_form).
            _, currently_loaded, _ = await _partition_readiness(db, arena_id, partitions)
            other_loaded = [m for m in currently_loaded if m.id != target.id and (not current or m.id != current.id)]
            if current and current.id != target.id:
                current.partition_id = None
            target.partition_id = selected_partition_id
            if other_loaded:
                target.ruleset_snapshot = other_loaded[0].ruleset_snapshot
            await db.commit()
        return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}?partition={selected_partition_id}", status_code=303)

    result = await db.execute(
        select(Match).where(Match.arena_id == arena_id, Match.state.in_(QUEUED_STATES)).order_by(Match.queue_position)
    )
    queued = list(result.scalars().all())
    target = next((m for m in queued if m.id == match_id), None)
    if target:
        reordered = [target] + [m for m in queued if m.id != match_id]
        for i, m in enumerate(reordered):
            m.queue_position = i
        await db.commit()
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/delay")
async def action_delay_match(
    event_id: str, arena_id: str, partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """The opposite of load-in: pushes the current Load In match to the back of the queue and
    promotes whatever was next in Up Next to Load In instead - for a team that isn't ready yet
    and needs more time without holding up the arena. No-ops if there's nothing else queued to
    promote in its place (the UI hides the button in that case too).

    Partitioned arenas: just frees this slot back to the shared pool, pushed to the back of it -
    the slot stays empty until a referee explicitly loads something else into it (matches are
    assigned to a partition deliberately, not auto-promoted - see docs/ARCHITECTURE.md #18)."""
    partitions = await _arena_partitions(db, arena_id)
    if partitions:
        selected_partition_id = _resolve_partition_id(partitions, partition)
        current = await _next_up_match_for_slot(db, arena_id, selected_partition_id)
        if current:
            max_position = (await db.execute(select(func.max(Match.queue_position)).where(Match.arena_id == arena_id))).scalar_one_or_none() or 0
            current.partition_id = None
            current.queue_position = max_position + 1
            await db.commit()
        return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}?partition={selected_partition_id}", status_code=303)

    result = await db.execute(
        select(Match).where(Match.arena_id == arena_id, Match.state.in_(QUEUED_STATES)).order_by(Match.queue_position)
    )
    queued = list(result.scalars().all())
    if len(queued) > 1:
        reordered = queued[1:] + [queued[0]]
        for i, m in enumerate(reordered):
            m.queue_position = i
        await db.commit()
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}", status_code=303)


DEFAULT_KO_COUNTDOWN_SECONDS = 10
DEFAULT_RELEASE_TIMER_SECONDS = 10
DEFAULT_PRE_MATCH_COUNTDOWN_SECONDS = 4
DEFAULT_PHASE_DURATION_SECONDS = 180
DEFAULT_END_CONDITIONS = ["knockout", "double_knockout", "forfeit", "tap_out", "referees_decision"]


def _ruleset_config_with_defaults(snapshot: dict) -> dict:
    """Fills in the rules editor's defaults for whatever a given ruleset_snapshot/Ruleset.config
    is missing - a freshly-scheduled match (or one seeded before a field existed) won't
    necessarily have every key the editor now expects, and a brand-new league-level Ruleset (see
    app.routers.league) starts from `{}` entirely. At least one phase is always present - see
    match_config.html/ruleset_config_form.html, which enforce that invariant client-side too
    (the "Remove" control is unavailable on the last remaining phase). crowd_vote_authoritative
    is carried through even though the referee's own per-match editor never shows or edits it
    (see ruleset_config_form.html's show_crowd_vote_toggle) - the league-level Ruleset editor
    does, and needs its checkbox to reflect the actually-stored value, not silently default to
    unchecked on every edit."""
    phases = snapshot.get("phases") or [{"name": "Main phase", "duration_seconds": DEFAULT_PHASE_DURATION_SECONDS, "obstacles": {}}]
    end_conditions = snapshot.get("end_conditions") or DEFAULT_END_CONDITIONS
    return {
        "phases": phases,
        "ko_countdown_seconds": snapshot.get("ko_countdown_seconds", DEFAULT_KO_COUNTDOWN_SECONDS),
        "release_timer_seconds": snapshot.get("release_timer_seconds", DEFAULT_RELEASE_TIMER_SECONDS),
        "pre_match_countdown_seconds": snapshot.get("pre_match_countdown_seconds", DEFAULT_PRE_MATCH_COUNTDOWN_SECONDS),
        "tap_out_enabled": "tap_out" in end_conditions,
        "crowd_vote_authoritative": snapshot.get("crowd_vote_authoritative", False),
    }


@router.get("/{event_id}/referee/{arena_id}/match-config")
async def match_config_form(
    request: Request, event_id: str, arena_id: str, match_id: str,
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """The referee's rules override, reachable from the Load In panel's "Match Rules" button -
    only while the match hasn't started yet (see match_state.update_ruleset_snapshot's docstring
    for why). Despite the button living on one specific partition's Load In tile, this edits the
    rules for *every* match currently loaded across the arena's partitions at once, not just the
    one clicked - they all run under one shared clock together (see docs/ARCHITECTURE.md #18),
    so they can't disagree on phase timings/durations from each other. `match_id` (whichever tile
    the referee actually clicked) is only used to pick which of those matches' current snapshot
    pre-fills the form - by the time this is reachable at all they should already agree (see
    action_load_in and action_match_config_save), so any of them would do. Renders
    ruleset_config_form.html, the same reusable form a future weight-class/stage-level editor
    will also include."""
    event = await db.get(Event, event_id)
    arena = await db.get(Arena, arena_id)
    ctx = await _viewer_context(db, user, event)
    if not ctx["is_referee"]:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")
    partitions = await _arena_partitions(db, arena_id)
    _, matches, _ = await _partition_readiness(db, arena_id, partitions)
    if not matches:
        return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}", status_code=303)
    base_match = next((m for m in matches if m.id == match_id), matches[0])
    return templates.TemplateResponse(
        request,
        "match_config.html",
        {
            "user": user,
            "event": event,
            "arena": arena,
            "matches": matches,
            "config": _ruleset_config_with_defaults(base_match.ruleset_snapshot),
            "is_rumble": all(m.match_type == "rumble" for m in matches),
            **ctx,
        },
    )


def _clamp_int(raw: str | None, minimum: int, default: int) -> int:
    if raw is None:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def build_ruleset_config_from_form(
    phase_name: list[str], phase_duration_seconds: list[str], phase_obstacles: list[str],
    ko_countdown_seconds: str | None, release_timer_seconds: str | None, pre_match_countdown_seconds: str,
    tap_out_enabled: bool, reference_config: dict, crowd_vote_authoritative: bool | None = None,
) -> dict:
    """Shared by the referee's per-match rules override (action_match_config_save below) and the
    league-level Ruleset editor (app.routers.league) - same form (ruleset_config_form.html),
    same parsing either way. `reference_config` supplies fallbacks for whichever fields THIS
    particular caller's form doesn't collect - the match editor doesn't expose ko/release timers
    at all for a rumble (falls back to the match's own existing snapshot values), and doesn't
    expose crowd_vote_authoritative or referees_decision_mode at all (both always carried forward
    unchanged - see this function's own crowd_vote_authoritative default below and
    match_config_form's docstring for why the match-level override deliberately doesn't touch
    them). referees_decision_mode itself isn't a parameter at all - v1 ships informal mode only
    (see docs/ARCHITECTURE.md §9), nothing anywhere lets it be anything else yet."""
    phases = []
    for name, duration, obstacles_json in zip(phase_name, phase_duration_seconds, phase_obstacles):
        try:
            obstacles = json.loads(obstacles_json)
        except (TypeError, ValueError):
            obstacles = {}
        phases.append({
            "name": name.strip() or "Phase",
            "duration_seconds": _clamp_int(duration, 1, DEFAULT_PHASE_DURATION_SECONDS),
            "obstacles": obstacles if isinstance(obstacles, dict) else {},
        })
    if not phases:
        phases = [{"name": "Main phase", "duration_seconds": DEFAULT_PHASE_DURATION_SECONDS, "obstacles": {}}]

    end_conditions = ["knockout", "double_knockout", "forfeit", "referees_decision"]
    if tap_out_enabled:
        end_conditions.append("tap_out")

    return {
        "phases": phases,
        "ko_countdown_seconds": _clamp_int(ko_countdown_seconds, 0, reference_config.get("ko_countdown_seconds", DEFAULT_KO_COUNTDOWN_SECONDS)),
        "release_timer_seconds": _clamp_int(release_timer_seconds, 0, reference_config.get("release_timer_seconds", DEFAULT_RELEASE_TIMER_SECONDS)),
        "pre_match_countdown_seconds": _clamp_int(pre_match_countdown_seconds, 0, DEFAULT_PRE_MATCH_COUNTDOWN_SECONDS),
        "end_conditions": end_conditions,
        "referees_decision_mode": reference_config.get("referees_decision_mode", "informal"),
        "crowd_vote_authoritative": (
            reference_config.get("crowd_vote_authoritative", False) if crowd_vote_authoritative is None else crowd_vote_authoritative
        ),
    }


@router.post("/{event_id}/referee/{arena_id}/match-config")
async def action_match_config_save(
    event_id: str, arena_id: str,
    phase_name: list[str] = Form(default=[]),
    phase_duration_seconds: list[str] = Form(default=[]),
    phase_obstacles: list[str] = Form(default=[]),
    ko_countdown_seconds: str | None = Form(None),
    release_timer_seconds: str | None = Form(None),
    pre_match_countdown_seconds: str = Form(...),
    tap_out_enabled: bool = Form(False),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Saves the referee's rules override onto every match currently loaded across the arena's
    partitions at once (see match_config_form's docstring for why - one shared clock, one
    ruleset). Re-derives that set fresh rather than trusting anything from the GET request, so a
    race (a match starting, or a new one being loaded into another partition) between viewing
    the form and submitting it can't apply the change somewhere stale. ko_countdown_seconds/
    release_timer_seconds are optional because ruleset_config_form.html doesn't render those
    inputs at all when every loaded match is a rumble - in that case whichever match's existing
    values get carried forward unchanged (inert for a rumble either way - see
    docs/ARCHITECTURE.md #19)."""
    partitions = await _arena_partitions(db, arena_id)
    _, matches, _ = await _partition_readiness(db, arena_id, partitions)
    if not matches:
        return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}", status_code=303)

    config = build_ruleset_config_from_form(
        phase_name, phase_duration_seconds, phase_obstacles,
        ko_countdown_seconds, release_timer_seconds, pre_match_countdown_seconds,
        tap_out_enabled, reference_config=matches[0].ruleset_snapshot,
    )
    for m in matches:
        await match_state.update_ruleset_snapshot(db, m, copy.deepcopy(config), user.id)
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/reorder")
async def action_reorder_queue(
    event_id: str, arena_id: str, match_id: list[str] = Form(...), partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Drag-and-drop reorder of the Up Next list - match_id is that list's new order.

    Partitioned arenas: the dragged list is exactly the shared unassigned pool (partition_id is
    None) - nothing to exclude, since each partition's own Load In match is already assigned
    elsewhere and never appears in this list. Unpartitioned: the Load In match (if any) isn't
    part of the dragged list either, so it keeps position 0 and the reordered matches are placed
    right after it, same as before partitions existed."""
    partitions = await _arena_partitions(db, arena_id)
    if partitions:
        result = await db.execute(
            select(Match).where(Match.arena_id == arena_id, Match.partition_id.is_(None), Match.state.in_(QUEUED_STATES))
        )
        matches_by_id = {m.id: m for m in result.scalars().all()}
        for i, mid in enumerate(match_id):
            m = matches_by_id.get(mid)
            if m:
                m.queue_position = i
        await db.commit()
        selected_partition_id = _resolve_partition_id(partitions, partition)
        return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}?partition={selected_partition_id}", status_code=303)

    next_match = await _next_up_match_for_slot(db, arena_id, None)
    live_match = await _currently_live_match_for_slot(db, arena_id, None)
    start_index = 1 if (next_match and not live_match) else 0
    result = await db.execute(select(Match).where(Match.arena_id == arena_id, Match.state.in_(QUEUED_STATES)))
    matches_by_id = {m.id: m for m in result.scalars().all()}
    skip_id = next_match.id if (next_match and not live_match) else None
    for i, mid in enumerate(match_id):
        m = matches_by_id.get(mid)
        if m and m.id != skip_id:
            m.queue_position = start_index + i
    await db.commit()
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}", status_code=303)


async def _partition_panel_context(db: AsyncSession, arena_id: str, selected_partition_id: str | None) -> dict:
    """Everything the partition-specific fragment of the live view needs (robot columns/
    KO/release controls, or the decided-match panel) - factored out so both the full page
    (referee_live) and the lightweight AJAX fragment (referee_live_panel, fetched when switching
    partition tabs) render identically without duplicating the lookup. Deliberately excludes
    anything clock/phase-bar related - those belong to the *arena's* shared match clock, not to
    any one partition, and must never be re-rendered just because the viewed partition changed
    (see docs/ARCHITECTURE.md #18)."""
    match = await _currently_live_match_for_slot(db, arena_id, selected_partition_id)
    if not match:
        # this slot's own fight isn't live anymore - either nothing was ever loaded here, or it
        # already resolved (KO, time-expire, ...) while some other partition is still going
        # under the still-running shared clock. Fall back to whatever's most relevant to show:
        # a decision still pending, or the most recent result, so the live view doesn't just go
        # blank for this partition while the arena's still live elsewhere.
        match = await _decided_match_for_slot(db, arena_id, selected_partition_id)
    if match and match.state in LIVE_STATES:
        ko_remaining = match_state.ko_countdown_remaining_seconds(match)
        release_remaining_by_robot = {p.robot_id: match_state.release_timer_remaining(match, p) for p in match.participants}
    else:
        ko_remaining = None
        release_remaining_by_robot = {}
    return {"match": match, "ko_remaining": ko_remaining, "release_remaining_by_robot": release_remaining_by_robot}


@router.get("/{event_id}/referee/{arena_id}/live-panel")
async def referee_live_panel(
    request: Request, event_id: str, arena_id: str, partition: str | None = None,
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Just the partition-specific fragment of the live view - fetched by live.js when a referee
    switches partition tabs, so only the robot columns/KO/release controls get replaced. The
    shared match clock (#clock, #phase-bar, pause/resume) lives outside this fragment entirely
    and is never touched by a tab switch, so its own ticking JS keeps running uninterrupted
    instead of restarting and visibly glitching (see docs/ARCHITECTURE.md #18)."""
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not ctx["is_referee"]:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")
    arena = await db.get(Arena, arena_id)
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    arena_match = await _currently_live_match_for_arena(db, arena_id)
    panel_ctx = await _partition_panel_context(db, arena_id, selected_partition_id)
    return templates.TemplateResponse(
        request,
        "partials/referee_live_partition_panel.html",
        {
            "event": event,
            "arena": arena,
            "arena_match": arena_match,
            "selected_partition_id": selected_partition_id,
            **panel_ctx,
        },
    )


@router.get("/{event_id}/referee/{arena_id}/live")
async def referee_live(
    request: Request, event_id: str, arena_id: str, partition: str | None = None,
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Live view: the shared match clock plus this partition slot's fight controls (or the whole
    arena's, for the common unpartitioned case). Redirects back to the queue view if nothing is
    live anywhere in the arena right now - the one rule every action route below relies on to
    land back on the queue view once the last live match stops being live, for whatever reason
    (cancelled, KO'd, timed out, ...).

    `arena_match` is whichever match is live *anywhere* in the arena - the shared clock's
    representative, since every match currently live across partitions is kept in lockstep by
    the group actions below (see docs/ARCHITECTURE.md #18), so any one of them reads the same
    clock/countdown/phase state as the rest. The partition-specific `match` (used for the
    fight-specific controls) comes from _partition_panel_context - shared with referee_live_panel
    so switching tabs re-fetches only that piece, never this route."""
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not ctx["is_referee"]:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")
    arena = await db.get(Arena, arena_id)
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    arena_match = await _currently_live_match_for_arena(db, arena_id)
    if not arena_match:
        suffix = f"?partition={selected_partition_id}" if partitions else ""
        return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}{suffix}", status_code=303)
    panel_ctx = await _partition_panel_context(db, arena_id, selected_partition_id)
    clock = match_state.current_clock_seconds(arena_match)
    # pre-match "3,2,1,fight" beat only - still wall-clock (see match_state module docstring)
    countdown_remaining = match_state.countdown_remaining_seconds(arena_match)
    phase_progress = match_state.get_phase_progress(arena_match)
    match = panel_ctx["match"]
    blocking_countdown = match_state.is_blocking_countdown_active(match) if match and match.state in LIVE_STATES else False
    return templates.TemplateResponse(
        request,
        "referee_live.html",
        {
            "user": user,
            "event": event,
            "arena": arena,
            "partitions": partitions,
            "selected_partition_id": selected_partition_id,
            "arena_match": arena_match,
            "clock": clock,
            "clock_started_at_ms": _epoch_ms(arena_match.clock_started_at) if arena_match.state == "active" else None,
            "server_now_ms": _epoch_ms(datetime.utcnow()),
            "blocking_countdown": blocking_countdown,
            "countdown_remaining": countdown_remaining,
            **panel_ctx,
            "phase_progress": phase_progress,
            **ctx,
        },
    )


@router.post("/{event_id}/referee/{arena_id}/start")
async def action_start(
    event_id: str, arena_id: str, partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Begins the "3, 2, 1, fight" beat - the match clock itself starts once that resolves
    (see action_start_confirm). A shared-clock group action: every partition slot that currently
    has a match loaded gets the beat started at once (with the same timestamp, see
    match_state.begin_pre_match_countdown), not just the slot the referee happened to click Start
    from - but only if EVERY loaded slot is fully ready (see _partition_readiness): one shared
    clock is about to start for the whole group, so it no-ops entirely rather than starting some
    partitions' fights while another is still readying up. Always redirects to the live view: if
    this no-ops, referee_live's own "redirect if nothing's live" rule just bounces straight back."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    all_ready, matches, _ = await _partition_readiness(db, arena_id, partitions)
    if all_ready:
        now = datetime.utcnow()
        for m in matches:
            await match_state.begin_pre_match_countdown(db, m, user.id, now=now)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}/live{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/start/confirm")
async def action_start_confirm(
    event_id: str, arena_id: str, partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """The pre-match countdown's own window (client-ticked) ran out - start the real clock for
    every match currently in the countdown beat at once, so they all start at the same instant
    (see match_state.start_timer)."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    now = datetime.utcnow()
    for m in await _matches_in_states_for_arena(db, arena_id, ["countdown"]):
        await match_state.start_timer(db, m, user.id, now=now)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}/live{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/readiness/set")
async def action_readiness_set(
    event_id: str, arena_id: str, robot_id: str = Form(...), readiness: str = Form(...), partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Referee-only: the Load In tile's radio buttons - sets a robot's readiness directly to any
    of the 6 states."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    match = await _live_match_for_slot(db, arena_id, selected_partition_id)
    if match:
        await match_state.set_readiness(db, match, robot_id, readiness, user.id)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/readiness/set-all")
async def action_readiness_set_all(
    event_id: str, arena_id: str, readiness: str = Form(...), partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """A rumble's blanket Load In control (see Match.match_type) - one action moves every loaded
    robot to the same readiness together."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    match = await _live_match_for_slot(db, arena_id, selected_partition_id)
    if match:
        await match_state.set_all_readiness(db, match, readiness, user.id)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/pause")
async def action_pause(
    event_id: str, arena_id: str, reason: str = Form(...), partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """A shared-clock group action - pauses every partition's currently-active match at once,
    since they all run off one clock/buzzer (see docs/ARCHITECTURE.md #18)."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    for m in await _matches_in_states_for_arena(db, arena_id, ["active"]):
        await match_state.pause_timer(db, m, reason, user.id)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}/live{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/resume")
async def action_resume(
    event_id: str, arena_id: str, partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Shared-clock group action, mirroring action_pause - begins the same "3, 2, 1, fight" beat
    as an initial start (see match_state.begin_resume_countdown) for every still-paused partition
    match at once (a partition whose match already moved on to awaiting_decision, e.g. after an
    early Referee's Decision while everyone else was paused, is naturally excluded - it's no longer
    in state 'paused'). The clock only actually starts ticking again once that beat's own window
    elapses, via the exact same action_start_confirm/start_timer path an initial start uses."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    now = datetime.utcnow()
    for m in await _matches_in_states_for_arena(db, arena_id, ["paused"]):
        await match_state.begin_resume_countdown(db, m, user.id, now=now)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}/live{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/cancel")
async def action_cancel(
    event_id: str, arena_id: str, partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Aborts the fight with no result recorded - back to scheduled, into the shared unassigned
    queue. Used both for the confirmed Cancel Fight (while active/paused) and the immediate
    one-click Cancel shown in the live view during the pre-match countdown - either way,
    cancelling always exits live mode, so this redirects straight to the queue view.

    Cancelling during the shared pre-match countdown aborts the whole synchronized start (every
    partition currently in that beat), since it's one shared countdown, not a fight-specific
    one - see docs/ARCHITECTURE.md #18. Cancelling an active/paused fight, though, only aborts
    this one partition's own bout; the shared clock (and whatever's still running in any other
    partition) keeps going."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    countdown_matches = await _matches_in_states_for_arena(db, arena_id, ["countdown"])
    if countdown_matches:
        for m in countdown_matches:
            await match_state.cancel_match(db, m, user.id)
    else:
        target = await _currently_live_match_for_slot(db, arena_id, selected_partition_id)
        if target:
            await match_state.cancel_match(db, target, user.id)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/countdown/release")
async def action_release_timer(
    event_id: str, arena_id: str, robot_id: str = Form(...), partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Per-robot: starts that robot's release timer, or resets it if one's already running
    (whether still counting down or already sitting at 0)."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    match = await _live_match_for_slot(db, arena_id, selected_partition_id)
    if match:
        await match_state.toggle_release_timer(db, match, robot_id, user.id)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}/live{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/declare")
async def action_declare(
    event_id: str, arena_id: str, condition: str = Form(...), robot_id: list[str] = Form(default=[]), partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """tap_out (one robot, from the live view) or forfeit (one or more dns robots at once,
    from the queue view's Load In tile - see robot_id repeated per dns robot) - declared
    directly, not via a countdown. Forfeit only happens pre-start; tap_out only mid-fight -
    redirect back to whichever one this came from."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    match = await _live_match_for_slot(db, arena_id, selected_partition_id)
    if match:
        await match_state.declare_end_condition(db, match, condition, robot_id, user.id)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    if condition == "forfeit":
        return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}{suffix}", status_code=303)
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}/live{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/countdown/ko")
async def action_ko_toggle(
    event_id: str, arena_id: str, robot_id: str = Form(...), partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """The dedicated per-robot KO button - starts the KO countdown if none is running yet,
    and either way toggles that robot's being-counted flag."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    match = await _live_match_for_slot(db, arena_id, selected_partition_id)
    if match:
        await match_state.toggle_ko(db, match, robot_id, user.id)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}/live{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/countdown/resolve")
async def action_resolve_countdown(
    event_id: str, arena_id: str, partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """The KO countdown's own window (client-ticked) ran out - whoever is toggled 'being
    counted' right now is ruled knocked out; nobody toggled means it was a false alarm. If this
    resolves the match (knockout/partial-elimination), referee_live's own redirect rule bounces
    back to the queue view - no need to branch on the outcome here."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    match = await _live_match_for_slot(db, arena_id, selected_partition_id)
    if match and match.ko_countdown_started_at_elapsed is not None:
        await match_state.resolve_countdown(db, match, user.id)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}/live{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/time-expire")
async def action_time_expire(
    event_id: str, arena_id: str, partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Shared-clock group action - the one clock hit zero, so every partition's still-active
    match times out together (one still mid-KO-count is left alone for now; match_state.time_expire
    itself no-ops on that one so a call could still land)."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    for m in await _matches_in_states_for_arena(db, arena_id, ["active"]):
        await match_state.time_expire(db, m, user.id)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}/live{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/referees-decision")
async def action_referees_decision(
    event_id: str, arena_id: str, partition: str | None = Form(None),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Live view's paused-state "Referee's Decision" button - ends the fight now instead of
    resuming and waiting for time to expire. Scoped to this partition's own fight only - the
    shared clock (and whatever's still running in any other partition) stays paused until Resume."""
    partitions = await _arena_partitions(db, arena_id)
    selected_partition_id = _resolve_partition_id(partitions, partition)
    match = await _currently_live_match_for_slot(db, arena_id, selected_partition_id)
    if match:
        await match_state.request_referees_decision(db, match, user.id)
    suffix = f"?partition={selected_partition_id}" if partitions else ""
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}/live{suffix}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/decision")
async def action_decision(
    event_id: str, arena_id: str, match_id: str = Form(...), winner_robot_id: str = Form(...),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Targets a specific match_id rather than 'the live match' - there can be more than one
    match sitting in awaiting_decision on an arena if the referee starts a new match before
    resolving an earlier one (that's expected, not a bug - see docs/ARCHITECTURE.md #6). A
    referee's decision always names a winner - no tie option (see match_state.submit_informal_decision)."""
    match = await db.get(Match, match_id)
    if match and match.state == "awaiting_decision":
        await match_state.submit_informal_decision(db, match, winner_robot_id, user.id)
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/decision/rumble-complete")
async def action_rumble_complete(
    event_id: str, arena_id: str, match_id: str = Form(...),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """A rumble (see Match.match_type) reaching awaiting_decision has no individual winner to
    pick - the Recent Matches panel shows a single "Mark Complete" button here instead of the
    per-robot winner buttons action_decision handles."""
    match = await db.get(Match, match_id)
    if match and match.state == "awaiting_decision":
        await match_state.complete_rumble(db, match, user.id)
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/decision/edit")
async def action_decision_edit(
    event_id: str, arena_id: str, match_id: str = Form(...), winner_robot_id: str = Form(...),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Recent Matches panel's pencil control (see referee_queue.html's result-edit-slot) - lets a
    referee correct an already-decided match's winner after the fact. Unlike action_decision, which
    only ever resolves a still-pending awaiting_decision match, this targets an already-complete
    one; see match_state.edit_decision for how the reassignment itself works."""
    match = await db.get(Match, match_id)
    if match:
        await match_state.edit_decision(db, match, winner_robot_id, user.id)
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}", status_code=303)


@router.post("/{event_id}/referee/{arena_id}/decision/edit-dsq")
async def action_decision_edit_dsq(
    event_id: str, arena_id: str, match_id: str = Form(...), robot_id: str = Form(...),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Recent Matches panel's pencil control, DSQ side - the red "DSQ?" button next to the green
    "Winner?" one, for retroactively disqualifying a participant instead of reassigning the win;
    see match_state.edit_disqualify for how the rest of the field is affected (and why DSQ is a
    separate status from DNS)."""
    match = await db.get(Match, match_id)
    if match:
        await match_state.edit_disqualify(db, match, robot_id, user.id)
    return RedirectResponse(url=f"/events/{event_id}/referee/{arena_id}", status_code=303)


# ---------------------------------------------------------------- Compete tab


@router.get("/{event_id}/compete")
async def compete(request: Request, event_id: str, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not ctx["can_compete"]:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")

    result = await db.execute(
        select(Entry)
        .join(Robot, Robot.id == Entry.robot_id)
        .join(TeamMember, TeamMember.team_id == Robot.team_id)
        .join(WeightClass, WeightClass.id == Entry.weight_class_id)
        .where(TeamMember.user_id == user.id, WeightClass.event_id == event.id)
        .options(selectinload(Entry.robot), selectinload(Entry.weight_class))
    )
    entries = result.scalars().unique().all()

    rows = []
    for entry in entries:
        m_result = await db.execute(
            select(Match)
            .join(MatchParticipant, MatchParticipant.match_id == Match.id)
            .where(MatchParticipant.robot_id == entry.robot_id, Match.state != "complete")
            .order_by(Match.queue_position)
        )
        next_match = m_result.scalars().first()
        participant = None
        if next_match:
            p_result = await db.execute(
                select(MatchParticipant).where(MatchParticipant.match_id == next_match.id, MatchParticipant.robot_id == entry.robot_id)
            )
            participant = p_result.scalar_one_or_none()
        rows.append({"entry": entry, "robot": entry.robot, "next_match": next_match, "participant": participant})

    return templates.TemplateResponse(request, "event_compete.html", {"user": user, "event": event, "rows": rows, **ctx})


@router.post("/{event_id}/compete/match/{match_id}/robot/{robot_id}/readiness")
async def set_match_readiness(
    event_id: str, match_id: str, robot_id: str, readiness: str = Form(...),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """The captain's "ready to load in at the next scheduled match" control - unknown <->
    ready_to_load only (see match_state.set_captain_readiness). Only the robot's own team can
    set it - checked here rather than relying on the UI only showing their own robots."""
    is_member_result = await db.execute(
        select(TeamMember.id)
        .join(Robot, Robot.team_id == TeamMember.team_id)
        .where(Robot.id == robot_id, TeamMember.user_id == user.id)
    )
    if is_member_result.scalar_one_or_none() is None:
        return RedirectResponse(url=f"/events/{event_id}/compete?error=not_authorized", status_code=303)
    match = await db.get(Match, match_id)
    if match:
        await match_state.set_captain_readiness(db, match, robot_id, readiness, user.id)
    return RedirectResponse(url=f"/events/{event_id}/compete", status_code=303)


# ---------------------------------------------------------------- View tab (public)


@router.get("/{event_id}/view")
async def public_view(request: Request, event_id: str, user: User | None = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    from app.models import Stage

    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    arenas_result = await db.execute(select(Arena).where(Arena.league_id == event.league_id).order_by(Arena.name))
    arenas = arenas_result.scalars().all()

    live = {}
    for arena in arenas:
        m_result = await db.execute(
            select(Match)
            .where(Match.arena_id == arena.id, Match.state != "complete")
            .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
            .order_by(Match.queue_position)
            .limit(4)
        )
        live[arena.id] = m_result.scalars().all()

    wc_result = await db.execute(select(WeightClass).where(WeightClass.event_id == event_id))
    weight_classes = wc_result.scalars().all()

    standings = {}
    for wc in weight_classes:
        s_result = await db.execute(
            select(Match)
            .join(Stage, Stage.id == Match.stage_id)
            .where(Match.state == "complete", Stage.weight_class_id == wc.id)
            .options(selectinload(Match.participants).selectinload(MatchParticipant.robot))
        )
        standings[wc.id] = s_result.scalars().unique().all()

    return templates.TemplateResponse(
        request,
        "event_view.html",
        {"user": user, "event": event, "arenas": arenas, "live": live, "weight_classes": weight_classes, "standings": standings, **ctx},
    )
