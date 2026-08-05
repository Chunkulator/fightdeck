"""
Match state machine.

scheduled -> loading -> [countdown] -> active <-> [countdown] <-> paused(unstick|safety) -> awaiting_decision -> complete

Resuming from paused passes back through the same "3, 2, 1, fight" countdown beat as the
initial start (begin_resume_countdown, see below) before landing on active again - not a direct
paused -> active jump.

Key design point from docs/ARCHITECTURE.md #6: the arena is freed to load the next match as
soon as the fight itself ends (awaiting_decision), independent of whether the referees' decision
has actually been finalized. We don't need extra bookkeeping for that here - a match that's no
longer 'active'/'paused' simply doesn't block the next scheduled match on the same arena from
being started.

The KO countdown and the release timer are driven off the match clock's own elapsed time
(match_elapsed_seconds), not wall-clock time - they're stored as "the match-elapsed-second at
which this started", not a datetime. That's what makes pausing the match freeze them in place
for free: match_elapsed_seconds is itself derived from current_clock_seconds, which already
holds steady while paused, so a KO/release countdown's "time elapsed since it started" stops
advancing right along with the main clock, with no special-case pause/resume handling needed
for the countdowns themselves. A referee can also start or toggle either one while paused (it
just starts "frozen" until the match resumes). Each start/cancel/reset is also logged as a
MatchEvent carrying the match-elapsed-second it happened at, so the whole KO/release timeline
can be replayed after the match, not just reconstructed from current state.

The pre-match "3, 2, 1, fight" countdown is the exception - it runs before the match clock
exists at all, so it's still a plain wall-clock time window (active_countdown_kind/started_at/
seconds).

Each participant gets its own dedicated KO button. Clicking one starts the KO countdown if
one isn't already running, and either way toggles that robot's "being counted out" flag - so a
referee can count 1, add a 2nd while the clock is still going, etc. When the countdown's window
elapses (see resolve_countdown): whoever's still toggled is knocked out, whoever isn't wins -
unless more than one survives, in which case it's genuinely unclear who won and it goes to the
referees' decision instead of auto-picking a winner. This generalizes past 2-way matches for
free, since it's driven by MatchParticipant rows rather than a fixed pair of robots.
"""
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import generate_unique_short_id
from app.models import Match, MatchEvent, MatchParticipant, Stage, WeightClass
from app.services.ws_hub import hub

END_CONDITIONS = {"knockout", "double_knockout", "forfeit", "tap_out"}


async def get_event_id_for_match(db: AsyncSession, match: Match) -> str:
    result = await db.execute(
        select(WeightClass.event_id)
        .join(Stage, Stage.weight_class_id == WeightClass.id)
        .where(Stage.id == match.stage_id)
    )
    return result.scalar_one()


def countdown_remaining_seconds(match: Match) -> int | None:
    """The pre-match "3,2,1,fight" beat only - still wall-clock, since it runs before the match
    clock exists. None if it's never run or its window has elapsed."""
    if not match.active_countdown_kind or not match.active_countdown_started_at:
        return None
    elapsed = (datetime.utcnow() - match.active_countdown_started_at).total_seconds()
    remaining = int(match.active_countdown_seconds - elapsed)
    return remaining if remaining > 0 else None


PHASE_COLORS = ["#3b82f6", "#d9a521", "#e0392e", "#2ea043", "#a855f7", "#06b6d4"]


def get_phases(match: Match) -> list[dict]:
    """A ruleset's match phases (see docs/ARCHITECTURE.md #17) drive arena obstacles - e.g. a
    weight class might run "screws enabled, pit closed" for 2 minutes then "screws enabled, pit
    open" for 2 minutes. Optional: most rulesets have none, in which case a match is just one
    undivided block for its whole match_duration_seconds, exactly as before this existed."""
    return match.ruleset_snapshot.get("phases") or []


def get_match_duration_seconds(match: Match) -> float:
    """The real match length. Derived from the phase list (its authoritative source) rather than
    kept in sync with a separate match_duration_seconds field whenever phases are defined - a
    ruleset shouldn't be able to have its phases and its overall duration silently disagree."""
    phases = get_phases(match)
    if phases:
        return sum(p["duration_seconds"] for p in phases)
    return match.ruleset_snapshot.get("match_duration_seconds", 180)


def match_elapsed_seconds(match: Match) -> float:
    """How many seconds of actual fight-time have elapsed, accounting for pauses - the
    match-clock equivalent of wall-clock time. This is what KO/release timers are measured
    against, so pausing the match (which freezes current_clock_seconds) freezes them too."""
    duration = get_match_duration_seconds(match)
    remaining = current_clock_seconds(match)
    if remaining is None:
        return 0.0
    return float(duration - remaining)


def get_phase_progress(match: Match) -> dict | None:
    """Everything the referee console's phase bar needs to render - the phase list (enriched with
    each phase's absolute start/end second and a display color) plus where the match currently
    sits in it. None if this match's ruleset has no phases at all (the common case), so the
    template can just skip rendering the bar entirely rather than showing a single meaningless
    "phase"."""
    phases = get_phases(match)
    if not phases:
        return None
    elapsed = match_elapsed_seconds(match)
    cumulative = 0.0
    current_index = 0
    enriched = []
    for i, phase in enumerate(phases):
        start = cumulative
        end = cumulative + phase["duration_seconds"]
        enriched.append({**phase, "start_seconds": start, "end_seconds": end, "color": PHASE_COLORS[i % len(PHASE_COLORS)]})
        if start <= elapsed < end:
            current_index = i
        cumulative = end
    return {
        "phases": enriched,
        "total_seconds": cumulative,
        "current_index": current_index,
        "elapsed_seconds": min(elapsed, cumulative),
    }


def ko_countdown_remaining_seconds(match: Match) -> int | None:
    """None if no KO countdown is currently running (or its window has elapsed)."""
    if match.ko_countdown_started_at_elapsed is None:
        return None
    duration = match.ruleset_snapshot.get("ko_countdown_seconds", 10)
    elapsed = match_elapsed_seconds(match) - match.ko_countdown_started_at_elapsed
    remaining = int(duration - elapsed)
    return remaining if remaining > 0 else None


def is_blocking_countdown_active(match: Match) -> bool:
    return ko_countdown_remaining_seconds(match) is not None


async def _broadcast_match(db: AsyncSession, match: Match, kind: str = "match_update") -> None:
    event_id = await get_event_id_for_match(db, match)
    payload = {
        "type": kind,
        "match_id": match.id,
        "arena_id": match.arena_id,
        "state": match.state,
        "pause_reason": match.pause_reason,
        "clock_seconds_remaining": current_clock_seconds(match),
        "decided_by": match.decided_by,
    }
    if match.arena_id:
        await hub.broadcast(f"arena:{match.arena_id}", payload)
    await hub.broadcast(f"event:{event_id}", payload)


def current_clock_seconds(match: Match) -> int | None:
    if match.clock_seconds_remaining is None:
        return None
    if match.state == "active" and match.clock_started_at:
        elapsed = (datetime.utcnow() - match.clock_started_at).total_seconds()
        return max(0, int(match.clock_seconds_remaining - elapsed))
    return match.clock_seconds_remaining


async def log_event(
    db: AsyncSession,
    match: Match,
    event_type: str,
    robot_id: str | None = None,
    data: dict | None = None,
    user_id: str | None = None,
) -> MatchEvent:
    ev = MatchEvent(
        id=await generate_unique_short_id(db, MatchEvent),
        match_id=match.id, event_type=event_type, robot_id=robot_id, data=data or {}, created_by=user_id,
    )
    db.add(ev)
    await db.flush()
    return ev


RTF = "ready_to_fight"
READINESS_STATES = ["dns", "unknown", "ready_to_load", "loading_in", "loaded_in", RTF]
CAPTAIN_READINESS_STATES = ("unknown", "ready_to_load")


def fighting_participants(participants: list[MatchParticipant]) -> list[MatchParticipant]:
    """Whoever's actually fighting in a match - everyone except robots marked dns. A dns robot
    sits the match out entirely (see is_match_ready_to_start/begin_pre_match_countdown) rather
    than needing to itself be ready_to_fight."""
    return [p for p in participants if p.readiness != "dns"]


def is_match_ready_to_start(match: Match, participants: list[MatchParticipant] | None = None) -> bool:
    """Single source of truth for "can this match's pre-match countdown begin" - shared by
    begin_pre_match_countdown itself, events._partition_readiness (the group-start gate for
    every loaded partition at once), and the Load In panel's own Start Match button (via
    referee_console passing this straight into the template instead of recomputing it in Jinja).
    Before this was three independent copies of the same rule that could - and did - drift out
    of sync with each other.

    A rumble (see Match.match_type) goes by its own single cohort-wide rumble_readiness instead
    of participants. A standard match needs at least two fighting (non-dns) participants, all
    ready_to_fight - exactly one non-dns participant is the existing all-but-one-dns Forfeit
    case (see the Load In panel), not a fight to start."""
    if match.match_type == "rumble":
        return match.rumble_readiness == RTF
    fighting = fighting_participants(participants or [])
    return len(fighting) >= 2 and all(p.readiness == RTF for p in fighting)


async def set_captain_readiness(db: AsyncSession, match: Match, robot_id: str, readiness: str, user_id: str | None = None) -> Match:
    """The team captain's own control, on their Compete tab - can only move between unknown and
    ready_to_load, and only while the robot is currently in one of those two - a referee who's
    already progressed it further (loading_in/loaded_in/ready_to_fight) or marked it dns can't
    be overridden by the captain."""
    if readiness not in CAPTAIN_READINESS_STATES:
        return match
    participants = await _load_participants(db, match.id)
    participant = next(p for p in participants if p.robot_id == robot_id)
    if participant.readiness in CAPTAIN_READINESS_STATES:
        participant.readiness = readiness
        await log_event(db, match, "readiness_changed", robot_id=robot_id, data={"readiness": readiness}, user_id=user_id)
        await db.commit()
        await _broadcast_match(db, match)
    return match


async def set_readiness(db: AsyncSession, match: Match, robot_id: str, readiness: str, user_id: str | None = None) -> Match:
    """Referee-only: sets a robot's readiness directly to any of the 6 states (the Load In tile's
    radio buttons) - no progression to enforce, a referee can jump straight to any state
    including back to dns/unknown."""
    if readiness not in READINESS_STATES:
        return match
    participants = await _load_participants(db, match.id)
    participant = next(p for p in participants if p.robot_id == robot_id)
    participant.readiness = readiness
    await log_event(db, match, "readiness_changed", robot_id=robot_id, data={"readiness": readiness}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


RUMBLE_READINESS_STATES = ["ready_to_load", "loading_in", "loaded_in", RTF]


async def set_all_readiness(db: AsyncSession, match: Match, readiness: str, user_id: str | None = None) -> Match:
    """A rumble's blanket Load In control (see Match.match_type) - it's an open call, not a
    roster (no MatchParticipant rows track who's actually in it - whichever robots are still
    working just get brought up and loaded in ad-hoc by their captains, entirely outside what
    this app records), so there's no per-robot readiness to set - just the cohort's own single
    shared readiness state on the match itself. No dns/unknown here (unlike set_readiness)."""
    if readiness not in RUMBLE_READINESS_STATES:
        return match
    match.rumble_readiness = readiness
    await log_event(db, match, "rumble_readiness_changed", data={"readiness": readiness}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def update_ruleset_snapshot(db: AsyncSession, match: Match, config: dict, user_id: str | None = None) -> Match:
    """The referee's per-match rules override (see events.py's match-config routes) - replaces
    ruleset_snapshot wholesale rather than merging, since the editor always submits every field
    it knows about. No broadcast: this only ever runs while the match is still scheduled/loading
    (the route guards that), so there's no live clock/phase bar anyone's watching yet - the new
    values simply take effect the next time this match actually starts."""
    match.ruleset_snapshot = config
    await log_event(db, match, "ruleset_edited", user_id=user_id)
    await db.commit()
    return match


async def begin_pre_match_countdown(db: AsyncSession, match: Match, user_id: str | None = None, now: datetime | None = None) -> Match:
    """The "3, 2, 1, fight" beat before the match clock actually starts. No-ops unless
    is_match_ready_to_start says so (see there for exactly what that requires - the same check
    events._partition_readiness uses to gate the group-start action, and the Load In panel's
    template uses to decide whether to show the Start Match button at all). Ineligible
    competitors (failed weigh-in/inspection) are surfaced as a prominent warning on the referee
    console, not a hard block here - a referee can still choose to start the fight anyway (see
    docs/ARCHITECTURE.md #1).

    `now` lets a caller starting several matches at once (one per arena partition, see
    docs/ARCHITECTURE.md #18) pass the same timestamp to each, so their pre-match beats stay in
    lockstep instead of drifting apart by however long the loop takes to run."""
    participants = [] if match.match_type == "rumble" else await _load_participants(db, match.id)
    if not is_match_ready_to_start(match, participants):
        return match
    now = now or datetime.utcnow()
    # A dns robot never fights - score it out right now, before the live view (and its
    # KO/Release/Tap Out controls) ever shows this match, rather than leaving it in limbo
    # until some later decision point. It already reads exactly like any other forfeit
    # (elimination_reason 'forfeit' -> the DNS badge in result_badge/referee_queue.html) whether
    # the fight between the rest ends in a knockout or goes to a referees' decision.
    for p in participants:
        if p.readiness == "dns":
            p.result = "loss"
            p.placement = 2
            p.elimination_reason = "forfeit"
            p.eliminated_at = now
    duration = match.ruleset_snapshot.get("pre_match_countdown_seconds", 4)
    match.state = "countdown"
    match.active_countdown_kind = "pre_match"
    match.active_countdown_started_at = now
    match.active_countdown_seconds = duration
    await log_event(db, match, "pre_match_countdown_started", data={"duration_seconds": duration}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def start_timer(db: AsyncSession, match: Match, user_id: str | None = None, now: datetime | None = None) -> Match:
    """See begin_pre_match_countdown's docstring re: `now` - the same shared-timestamp reasoning
    applies here, keeping every partition's match clock starting at the exact same instant."""
    if match.clock_seconds_remaining is None:
        match.clock_seconds_remaining = int(get_match_duration_seconds(match))
    match.state = "active"
    match.clock_started_at = now or datetime.utcnow()
    match.pause_reason = None
    # fully clears the pre-match "3,2,1,fight" beat, if any - countdown_remaining_seconds already
    # guards on active_countdown_kind alone, so leaving started_at/seconds stale here was
    # harmless in practice, but there's no reason to leave dead data sitting on the row
    match.active_countdown_kind = None
    match.active_countdown_started_at = None
    match.active_countdown_seconds = None
    await log_event(db, match, "match_timer_started", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def pause_timer(db: AsyncSession, match: Match, reason: str, user_id: str | None = None) -> Match:
    """Freezes the main clock - and, since match_elapsed_seconds is derived from it, freezes any
    running KO countdown or release timers right along with it (see module docstring). Nothing
    about them needs to be touched here; they just naturally hold steady until the match clock
    actually starts ticking again (see begin_resume_countdown/start_timer)."""
    match.clock_seconds_remaining = current_clock_seconds(match)
    match.state = "paused"
    match.pause_reason = reason
    await log_event(db, match, "match_paused", data={"reason": reason}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def begin_resume_countdown(db: AsyncSession, match: Match, user_id: str | None = None, now: datetime | None = None) -> Match:
    """Resuming from paused runs through the same "3, 2, 1, fight" beat as an initial start (see
    begin_pre_match_countdown) before the clock actually ticks again, instead of picking straight
    back up - no readiness check needed here, unlike the initial start, since the match is
    already underway and just paused. start_timer (via action_start_confirm, triggered the same
    way as an initial start once the beat's own window elapses) already resumes correctly on its
    own: clock_seconds_remaining is still whatever pause_timer left it at, so re-anchoring
    clock_started_at to `now` there picks the clock back up from that same remaining time rather
    than resetting it to the full match duration."""
    duration = match.ruleset_snapshot.get("pre_match_countdown_seconds", 4)
    match.state = "countdown"
    match.active_countdown_kind = "pre_match"
    match.active_countdown_started_at = now or datetime.utcnow()
    match.active_countdown_seconds = duration
    await log_event(db, match, "resume_countdown_started", data={"duration_seconds": duration}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


def release_timer_remaining(match: Match, participant: MatchParticipant) -> int | None:
    """None if this robot's release timer was never started (or has been reset). Once started,
    counts down and holds at 0 rather than returning to None - a referee has to click the button
    again to reset it back to not-counting. Measured against match_elapsed_seconds, so it
    freezes while the match is paused just like the KO countdown does."""
    if participant.release_timer_started_at_elapsed is None:
        return None
    duration = match.ruleset_snapshot.get("release_timer_seconds", 10)
    elapsed = match_elapsed_seconds(match) - participant.release_timer_started_at_elapsed
    return max(0, int(duration - elapsed))


async def toggle_release_timer(db: AsyncSession, match: Match, robot_id: str, user_id: str | None = None) -> Match:
    """Each robot's release timer runs independently - clicking starts it for that robot,
    clicking again (whether it's still counting or already sitting at 0) resets it back to
    not-counting. No shared match-level state, unlike the KO countdown. Can be toggled while
    the match is paused - it'll just start out frozen until the match resumes."""
    participants = await _load_participants(db, match.id)
    participant = next(p for p in participants if p.robot_id == robot_id)
    if participant.release_timer_started_at_elapsed is not None:
        participant.release_timer_started_at_elapsed = None
        await log_event(
            db, match, "release_timer_reset", robot_id=robot_id,
            data={"match_elapsed_seconds": match_elapsed_seconds(match)}, user_id=user_id,
        )
    else:
        participant.release_timer_started_at_elapsed = match_elapsed_seconds(match)
        duration = match.ruleset_snapshot.get("release_timer_seconds", 10)
        await log_event(
            db, match, "release_timer_started", robot_id=robot_id,
            data={"duration_seconds": duration, "match_elapsed_seconds": participant.release_timer_started_at_elapsed},
            user_id=user_id,
        )
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def toggle_ko(db: AsyncSession, match: Match, robot_id: str, user_id: str | None = None) -> Match:
    """The per-robot KO button. First click on any robot starts the countdown (if one isn't
    already running); every click toggles that specific robot's being-counted flag either way,
    so 1, 2, or more participants can end up marked without restarting the clock. Can be
    toggled while the match is paused - it'll just start out frozen until the match resumes."""
    if ko_countdown_remaining_seconds(match) is None:
        match.ko_countdown_started_at_elapsed = match_elapsed_seconds(match)
        duration = match.ruleset_snapshot.get("ko_countdown_seconds", 10)
        await log_event(
            db, match, "ko_countdown_started",
            data={"duration_seconds": duration, "match_elapsed_seconds": match.ko_countdown_started_at_elapsed},
            user_id=user_id,
        )

    participants = await _load_participants(db, match.id)
    participant = next(p for p in participants if p.robot_id == robot_id)
    participant.being_counted = not participant.being_counted
    await log_event(
        db, match, "ko_count_toggled", robot_id=robot_id,
        data={"being_counted": participant.being_counted, "match_elapsed_seconds": match_elapsed_seconds(match)},
        user_id=user_id,
    )

    if not any(p.being_counted for p in participants):
        # nobody's being counted anymore - cancel the countdown right away instead of leaving
        # it visibly ticking down to what would just resolve as a false alarm anyway
        match.ko_countdown_started_at_elapsed = None
        await log_event(db, match, "ko_countdown_cancelled", data={"match_elapsed_seconds": match_elapsed_seconds(match)}, user_id=user_id)

    await db.commit()
    await _broadcast_match(db, match)
    return match


async def _load_participants(db: AsyncSession, match_id: str) -> list[MatchParticipant]:
    result = await db.execute(select(MatchParticipant).where(MatchParticipant.match_id == match_id))
    return list(result.scalars().all())


async def declare_end_condition(
    db: AsyncSession,
    match: Match,
    condition: str,
    losing_robot_ids: list[str],
    user_id: str | None = None,
) -> Match:
    """tap_out / forfeit: whoever's in losing_robot_ids loses (or is eliminated for knockout),
    everyone else still fighting wins - unless that's *everyone still fighting*, in which case
    there's no winner and it's a tie instead (a full-house knockout - historically
    'double_knockout' - or an all-dns forfeit; either way nobody's left standing to award the
    win to). Only ever touches participants still result == 'unknown' - a robot already scored
    as dns (see begin_pre_match_countdown) sat this fight out entirely and keeps its own DNS
    badge no matter how the rest of the field resolves, rather than being swept up into a "wins
    by default" or "part of the tie" outcome it was never actually part of. These are clear-cut
    so we go straight to 'complete' - no separate awaiting_decision step needed, unlike a
    time-expiry referees' decision."""
    participants = await _load_participants(db, match.id)
    fighting = [p for p in participants if p.result == "unknown"]
    losing_set = set(losing_robot_ids)
    decided_by = condition
    if len(fighting) > 1 and losing_set == {p.robot_id for p in fighting}:
        for p in fighting:
            p.result = "tie"
            p.placement = 1
            # Everyone still fighting forfeited (all-DNS) or was knocked out together, not just
            # tied on merit - each still gets its own elimination_reason so the queue's per-robot
            # badge (result_badge in referee_queue.html) shows DNS instead of leaving the row with
            # no badge at all.
            if condition == "forfeit":
                p.elimination_reason = condition
                p.eliminated_at = datetime.utcnow()
        if condition == "knockout":
            decided_by = "double_knockout"
    else:
        for p in fighting:
            if p.robot_id in losing_set:
                p.result = "eliminated" if condition != "forfeit" else "loss"
                p.placement = 2
                p.eliminated_at = datetime.utcnow()
                p.elimination_reason = condition
            else:
                p.result = "win"
                p.placement = 1
    match.state = "complete"
    match.decided_by = decided_by
    match.completed_at = datetime.utcnow()
    match.ko_countdown_started_at_elapsed = None
    for p in participants:
        p.being_counted = False
        p.release_timer_started_at_elapsed = None
    await log_event(db, match, f"declared_{decided_by}", data={"robot_ids": losing_robot_ids}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match, kind="match_complete")
    return match


async def resolve_countdown(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    """Called when the KO countdown's own window (client-ticked, default 10s) runs out.
    Whoever is toggled 'being counted' at that moment is knocked out; whoever isn't wins -
    unless more than one robot survives the count, in which case there's no clear single
    winner and it's handed to the referees' decision instead of guessing. Survivors are counted
    among still-fighting (result == 'unknown') participants only - a robot already scored dns
    (see begin_pre_match_countdown) was never in this count to begin with, so it shouldn't
    inflate the survivor tally and block a clear-cut win the actual fighters earned."""
    participants = await _load_participants(db, match.id)
    fighting = [p for p in participants if p.result == "unknown"]
    counted = [p.robot_id for p in fighting if p.being_counted]
    survivor_count = len(fighting) - len(counted)

    if not counted:
        match.ko_countdown_started_at_elapsed = None
        for p in participants:
            p.being_counted = False
        await log_event(db, match, "ko_countdown_cleared", data={"match_elapsed_seconds": match_elapsed_seconds(match)}, user_id=user_id)
        await db.commit()
        await _broadcast_match(db, match)
        return match

    if survivor_count <= 1:
        return await declare_end_condition(db, match, "knockout", counted, user_id)

    # 2+ survivors: the counted robots are definitely out, but who wins among the rest isn't
    # decidable by the count alone - eliminate the counted ones now and hand the remainder to
    # the referees' decision (submit_informal_decision only touches still-pending participants)
    counted_set = set(counted)
    for p in participants:
        if p.robot_id in counted_set:
            p.result = "eliminated"
            p.elimination_reason = "knockout"
            p.eliminated_at = datetime.utcnow()
        p.being_counted = False
    match.state = "awaiting_decision"
    match.ko_countdown_started_at_elapsed = None
    await log_event(db, match, "ko_countdown_partial", data={"eliminated_robot_ids": counted}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def cancel_match(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    """Aborts the fight entirely - no result recorded, no decided_by. The match goes back to
    'scheduled' with all in-progress state wiped (clock, countdowns, readiness, any partial
    participant results), and is repositioned to the front of its arena's *queue* so it's the
    next match up rather than wherever it happened to be originally. Scoped to only compete
    with other scheduled/loading matches, not whatever's currently live - if this ever raced a
    truly live match's position, app.routers.events._live_match_for_arena (which every action
    route uses to find "the match to act on") could end up resolving to this one instead."""
    participants = await _load_participants(db, match.id)

    min_position_result = await db.execute(
        select(func.min(Match.queue_position)).where(
            Match.arena_id == match.arena_id, Match.id != match.id, Match.state.in_(["scheduled", "loading"])
        )
    )
    min_position = min_position_result.scalar_one_or_none()
    if min_position is not None:
        match.queue_position = min_position - 1

    match.state = "scheduled"
    match.pause_reason = None
    match.clock_seconds_remaining = None
    match.clock_started_at = None
    match.active_countdown_kind = None
    match.active_countdown_started_at = None
    match.active_countdown_seconds = None
    match.ko_countdown_started_at_elapsed = None
    match.decided_by = None
    match.completed_at = None
    match.partition_id = None  # frees the partition slot (if any) back to the shared queue
    if match.match_type == "rumble":
        match.rumble_readiness = "ready_to_load"

    for p in participants:
        p.result = "unknown"
        p.placement = None
        p.eliminated_at = None
        p.elimination_reason = None
        p.being_counted = False
        p.release_timer_started_at_elapsed = None
        p.readiness = "unknown"

    await log_event(db, match, "match_cancelled", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def request_referees_decision(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    """Referee-initiated early stoppage, while paused - ends the fight right now and moves
    straight to the referees' decision instead of resuming and waiting for time to expire.
    Unlike the automatic time-expire transition, this isn't gated on a live KO countdown - the
    referee is making a deliberate call to stop here, not letting the clock decide. Only valid
    while paused (matching where the button is shown) - a referee stops the clock first, then
    decides, rather than yanking a still-running fight to a decision."""
    if match.state != "paused":
        return match
    match.state = "awaiting_decision"
    match.active_countdown_kind = None
    match.ko_countdown_started_at_elapsed = None
    await log_event(db, match, "referees_decision_requested", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def time_expire(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    """Main clock hit zero with no clear finish - frees the arena for the next match while the
    informal referees' decision is pending. No-ops if a KO countdown is still live: a call could
    still land, so we don't want to yank the match into 'awaiting_decision' out from under it
    (server-side guard - the referee console's auto-trigger already checks this client-side, this
    is defense against timing drift between the two). Not rumble-specific - a rumble (see
    Match.match_type) has no KO countdown to guard against, but otherwise times out exactly like
    a standard match; see complete_rumble for how a rumble actually leaves awaiting_decision."""
    if is_blocking_countdown_active(match):
        return match
    match.state = "awaiting_decision"
    match.clock_seconds_remaining = 0
    match.active_countdown_kind = None
    match.ko_countdown_started_at_elapsed = None
    await log_event(db, match, "time_expired", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def submit_informal_decision(
    db: AsyncSession, match: Match, winner_robot_id: str, user_id: str | None = None
) -> Match:
    """Only touches participants still pending (result == 'unknown') - if a KO countdown already
    eliminated some robots before handing off here (resolve_countdown, 2+ survivors), those
    stay eliminated and the referees only decide among whoever's left. No tie option here - a
    referee's decision always resolves to a single winner among the pending survivors (unlike
    declare_end_condition's double_knockout/all-dns tie, which is a different situation: nobody
    left standing to award a win to at all)."""
    participants = await _load_participants(db, match.id)
    pending = [p for p in participants if p.result == "unknown"]
    for p in pending:
        if p.robot_id == winner_robot_id:
            p.result = "win"
            p.placement = 1
        else:
            p.result = "loss"
            p.placement = 2
    match.state = "complete"
    match.decided_by = "referees_decision"
    match.completed_at = datetime.utcnow()
    await log_event(db, match, "referees_decision_submitted", robot_id=winner_robot_id, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match, kind="match_complete")
    return match


async def edit_decision(db: AsyncSession, match: Match, winner_robot_id: str, user_id: str | None = None) -> Match:
    """Recent Matches panel's pencil control - corrects an already-complete match's winner after
    the fact. Unlike submit_informal_decision (which only ever touches still-pending
    participants), this always reassigns every participant: the original call might have been a
    knockout, tap-out, forfeit or referees' decision, and an edit always resolves to a clean
    referees'-decision-style win rather than trying to merge with whatever elimination_reason/badge
    the original decision carried. completed_at is left untouched, so this never disturbs the
    Recent Matches panel's queue_position-based ordering (see _recent_matches_for_arena in
    app.routers.events) - editing a result doesn't make it jump around the list."""
    if match.state != "complete" or match.match_type == "rumble":
        return match
    participants = await _load_participants(db, match.id)
    for p in participants:
        if p.robot_id == winner_robot_id:
            p.result = "win"
            p.placement = 1
        else:
            p.result = "loss"
            p.placement = 2
        p.elimination_reason = None
        p.eliminated_at = None
    match.decided_by = "referees_decision"
    await log_event(db, match, "decision_edited", robot_id=winner_robot_id, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match, kind="match_complete")
    return match


async def edit_disqualify(db: AsyncSession, match: Match, robot_id: str, user_id: str | None = None) -> Match:
    """Recent Matches panel's pencil control, DSQ side - retroactively disqualifies one
    participant of an already-complete match (e.g. a post-match weigh-in violation), rather than
    reassigning the winner outright (see edit_decision). "disqualified" is its own
    elimination_reason, distinct from "forfeit" (DNS) - a DSQ can happen to a robot that
    genuinely fought, where DNS specifically means it never started at all (see
    declare_end_condition) - so the two get their own badges (result_badge in referee_queue.html)
    rather than being conflated. Mirrors declare_end_condition's forfeit logic otherwise:
    whoever's left un-disqualified wins if there's exactly one of them, or it's an all-out tie if
    disqualifying this robot empties the field entirely - otherwise (2+ still standing) only this
    one robot's own badge changes, leaving whatever the others' results already were. Like
    edit_decision, completed_at is left untouched so this can't disturb the Recent Matches
    panel's queue_position-based ordering."""
    if match.state != "complete" or match.match_type == "rumble":
        return match
    participants = await _load_participants(db, match.id)
    target = next((p for p in participants if p.robot_id == robot_id), None)
    if not target:
        return match
    target.result = "loss"
    target.elimination_reason = "disqualified"
    target.eliminated_at = datetime.utcnow()
    target.placement = None
    still_standing = [p for p in participants if p.elimination_reason not in ("forfeit", "disqualified")]
    if len(still_standing) == 1:
        still_standing[0].result = "win"
        still_standing[0].placement = 1
    elif not still_standing:
        for p in participants:
            p.result = "tie"
            p.placement = 1
    match.decided_by = "disqualified"
    await log_event(db, match, "decision_edited_dsq", robot_id=robot_id, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match, kind="match_complete")
    return match


async def complete_rumble(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    """A rumble (see Match.match_type) times out into 'awaiting_decision' exactly like a
    standard match (see time_expire) - but it never tracked individual results, so there's no
    winner to pick between, just confirming the bout itself is over."""
    match.state = "complete"
    match.decided_by = "time_expired"
    match.completed_at = datetime.utcnow()
    await log_event(db, match, "rumble_completed", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match, kind="match_complete")
    return match
