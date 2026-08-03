"""
Weight class competition design + simulation. Design: an ordered sequence of Stages for one
WeightClass (see app.services.stage_progression for how source_stage_id/advancement_count encode
that sequence). Simulation: dry-runs that sequence with synthetic entrants, never touching real
Entry/Robot/Team data (see app.services.simulation) - per docs/ARCHITECTURE.md #7, nothing here
is persisted.

Gated the same way as the rest of the EO surface (events._viewer_context's is_eo/is_admin) -
reusing that function directly rather than duplicating the capability check.
"""
import json

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import require_user
from app.core.database import get_db
from app.core.templating import templates
from app.models import Entry, Event, Ruleset, Stage, User, WeightClass
from app.routers.events import _viewer_context
from app.services import stage_progression
from app.services.simulation import SimState, auto_play_current_stage, build_simulation_view, generate_synthetic_entrants

router = APIRouter(prefix="/events")


async def _load_weight_class(db: AsyncSession, event_id: str, weight_class_id: str, user: User):
    """Returns (event, ctx, weight_class) or (None, None, None) if the viewer isn't allowed here
    or the weight class doesn't belong to this event - callers redirect in that case."""
    event = await db.get(Event, event_id)
    ctx = await _viewer_context(db, user, event)
    if not (ctx["is_eo"] or ctx["is_admin"]):
        return None, None, None
    weight_class = await db.get(WeightClass, weight_class_id)
    if not weight_class or weight_class.event_id != event_id:
        return None, None, None
    return event, ctx, weight_class


async def _entrant_count_estimate(db: AsyncSession, weight_class_id: str, max_entrants: int | None) -> int:
    """Best real number to seed the design page's live match-count estimate with: confirmed
    entries if there are any yet, else every non-withdrawn entry (waitlisted counts - a design
    is usually sketched out before entries finish confirming), else max_entrants as a planning
    fallback for a weight class with no entries at all yet."""
    confirmed = await db.scalar(
        select(func.count()).select_from(Entry).where(Entry.weight_class_id == weight_class_id, Entry.status == "confirmed")
    )
    if confirmed:
        return confirmed
    non_withdrawn = await db.scalar(
        select(func.count()).select_from(Entry).where(Entry.weight_class_id == weight_class_id, Entry.status != "withdrawn")
    )
    if non_withdrawn:
        return non_withdrawn
    return max_entrants or 0


@router.get("/{event_id}/eo/weight-class/{weight_class_id}/design")
async def weight_class_design(
    request: Request, event_id: str, weight_class_id: str,
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    event, ctx, weight_class = await _load_weight_class(db, event_id, weight_class_id, user)
    if not event:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")
    stages = await stage_progression.get_stage_sequence(db, weight_class_id)
    rulesets_result = await db.execute(select(Ruleset).where(Ruleset.league_id == event.league_id).order_by(Ruleset.name))
    rulesets = rulesets_result.scalars().all()
    entrant_count = await _entrant_count_estimate(db, weight_class_id, weight_class.max_entrants)
    return templates.TemplateResponse(
        request,
        "weight_class_design.html",
        {
            "user": user, "event": event, "weight_class": weight_class, "stages": stages, "rulesets": rulesets,
            "entrant_count": entrant_count, **ctx,
        },
    )


@router.post("/{event_id}/eo/weight-class/{weight_class_id}/design")
async def save_weight_class_design(
    event_id: str, weight_class_id: str,
    stage_id: list[str] = Form(default=[]),
    stage_name: list[str] = Form(default=[]),
    stage_format: list[str] = Form(default=[]),
    stage_ruleset_id: list[str] = Form(default=[]),
    stage_advancement_count: list[str] = Form(default=[]),
    stage_format_config: list[str] = Form(default=[]),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Saves the whole stage list in one shot - add/remove/reorder all happen client-side (see
    weight_class_design.html's JS, mirroring the same pattern partials/ruleset_config_form.html
    already uses for phase rows) and only the final result is ever submitted. Existing stages
    (real stage_id) are updated in place; blank stage_id rows are newly-added stages; any
    existing stage not present in this submission gets deleted. The submitted row order becomes
    the new source_stage_id chain via stage_progression.set_stage_sequence."""
    event, ctx, weight_class = await _load_weight_class(db, event_id, weight_class_id, user)
    if not event:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")

    existing_result = await db.execute(select(Stage).where(Stage.weight_class_id == weight_class_id))
    existing_by_id = {s.id: s for s in existing_result.scalars().all()}
    submitted_ids: list[str] = []

    for i in range(len(stage_name)):
        try:
            format_config = json.loads(stage_format_config[i]) if i < len(stage_format_config) else {}
        except (TypeError, ValueError):
            format_config = {}
        advancement_raw = stage_advancement_count[i] if i < len(stage_advancement_count) else ""
        try:
            advancement_count = int(advancement_raw) if advancement_raw.strip() else None
        except ValueError:
            advancement_count = None

        row_id = stage_id[i] if i < len(stage_id) else ""
        if row_id and row_id in existing_by_id:
            stage = existing_by_id[row_id]
        else:
            stage = Stage(weight_class_id=weight_class_id, participants_per_match=2)
            db.add(stage)
        stage.name = stage_name[i].strip() or "Stage"
        stage.format = stage_format[i] if i < len(stage_format) else "round_robin"
        stage.ruleset_id = stage_ruleset_id[i] if i < len(stage_ruleset_id) and stage_ruleset_id[i] else stage.ruleset_id
        stage.advancement_count = advancement_count
        stage.format_config = format_config if isinstance(format_config, dict) else {}
        await db.flush()  # assigns stage.id for a brand-new row, needed for set_stage_sequence below
        submitted_ids.append(stage.id)

    for stage_id_to_remove, stage in existing_by_id.items():
        if stage_id_to_remove not in submitted_ids:
            await db.delete(stage)
    await db.flush()

    await stage_progression.set_stage_sequence(db, weight_class_id, submitted_ids)
    return RedirectResponse(url=f"/events/{event_id}/eo/weight-class/{weight_class_id}/design", status_code=303)


@router.get("/{event_id}/eo/weight-class/{weight_class_id}/simulate")
async def start_simulation(
    request: Request, event_id: str, weight_class_id: str,
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    event, ctx, weight_class = await _load_weight_class(db, event_id, weight_class_id, user)
    if not event:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")
    stages = await stage_progression.get_stage_sequence(db, weight_class_id)
    sim_state = SimState(entrant_ids=generate_synthetic_entrants(20))
    return _render_simulation(request, user, event, weight_class, stages, sim_state, ctx)


@router.post("/{event_id}/eo/weight-class/{weight_class_id}/simulate")
async def advance_simulation(
    request: Request, event_id: str, weight_class_id: str,
    sim_state: str = Form(...),
    # named sim_action, not action - a plain "action" form field shadows HTMLFormElement's own
    # .action property, which broke this exact form when tested via JS (form.action returned the
    # input element instead of the URL) - real browser submission of the rendered HTML wasn't
    # affected (that always uses the action *attribute*, not the JS property), but it's a latent
    # footgun for any future client-side JS, so named around it instead.
    sim_action: str = Form(...),  # "pick_winner" | "pick_three_way_winner" | "confirm_rumble" | "auto_play" | "resolve_tie" | "continue" | "restart"
    entrant_a: str | None = Form(None),
    entrant_b: str | None = Form(None),
    entrant_c: str | None = Form(None),  # group_playoff 3-way tiebreak matches only
    round_label: str | None = Form(None),
    winner: str | None = Form(None),
    tie_break_choice: list[str] = Form(default=[]),
    user: User = Depends(require_user), db: AsyncSession = Depends(get_db),
):
    """Every simulation step - manual winner pick, auto-play, or resolving a tied advancement
    cutoff - is one POST that reads the whole simulation state back from the hidden `sim_state`
    field, advances it in memory, and re-renders the same page with the updated state re-encoded
    into that same hidden field for the *next* request. Nothing here is ever written to the DB
    (see module docstring) - this deliberately renders a fresh 200 response instead of the
    redirect-after-POST pattern the rest of this app uses, since a redirect would have nowhere to
    carry the (unpersisted) state forward to."""
    event, ctx, weight_class = await _load_weight_class(db, event_id, weight_class_id, user)
    if not event:
        return RedirectResponse(url=f"/events/{event_id}?error=not_authorized")
    stages = await stage_progression.get_stage_sequence(db, weight_class_id)
    state = SimState.from_json(sim_state)

    if sim_action == "restart":
        state = SimState(entrant_ids=generate_synthetic_entrants(len(state.entrant_ids)))
    elif sim_action == "pick_winner" and entrant_a and entrant_b and winner and round_label:
        view = build_simulation_view(state, stages)
        if view.progress is not None:
            state.record_result(view.stage_index, entrant_a, entrant_b, winner, round_label)
    elif sim_action == "pick_three_way_winner" and entrant_a and entrant_b and entrant_c and winner and round_label:
        view = build_simulation_view(state, stages)
        if view.progress is not None:
            state.record_three_way_result(view.stage_index, (entrant_a, entrant_b, entrant_c), winner, round_label)
    elif sim_action == "confirm_rumble":
        # a rumble has no winner to pick - just a single "this happened" confirmation
        view = build_simulation_view(state, stages)
        if view.progress is not None and view.progress.rumble_pending:
            state.mark_rumble_played(view.stage_index)
    elif sim_action == "auto_play":
        auto_play_current_stage(state, stages)
    elif sim_action == "resolve_tie" and tie_break_choice:
        view = build_simulation_view(state, stages)
        if view.tie_break is not None:
            state.tie_break_choices[view.tie_break_key] = tie_break_choice
    elif sim_action == "continue":
        view = build_simulation_view(state, stages)
        if view.stage_complete is not None:
            state.confirmed_through = view.stage_index

    return _render_simulation(request, user, event, weight_class, stages, state, ctx)


def _render_simulation(request: Request, user: User, event, weight_class, stages, sim_state: SimState, ctx: dict):
    view = build_simulation_view(sim_state, stages)
    return templates.TemplateResponse(
        request,
        "weight_class_simulate.html",
        {
            "user": user,
            "event": event,
            "weight_class": weight_class,
            "stages": stages,
            "sim_state_json": sim_state.to_json(),
            "view": view,
            **ctx,
        },
    )
