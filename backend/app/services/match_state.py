"""
Match state machine.

scheduled -> loading -> [countdown] -> active <-> paused(unstick|safety) -> awaiting_decision -> complete

Key design point from docs/ARCHITECTURE.md #6: the arena is freed to load the next match as
soon as the fight itself ends (awaiting_decision), independent of whether the judges' decision
has actually been finalized. We don't need extra bookkeeping for that here - a match that's no
longer 'active'/'paused' simply doesn't block the next scheduled match on the same arena from
being started.

The KO countdown and the release timer run concurrently with the main clock (they don't pause
it). They're tracked as a time window on the Match row (active_countdown_kind/started_at/
seconds) rather than just a logged event, because the judge console needs to answer "is a
countdown live right now" - specifically to decide whether the main clock hitting zero should
auto-advance to the judges' decision, or wait because a KO call could still land.

Each participant gets its own dedicated KO button. Clicking one starts the KO countdown if
one isn't already running, and either way toggles that robot's "being counted out" flag - so a
judge can count 1, add a 2nd while the clock is still going, etc. When the countdown's window
elapses (see resolve_countdown): whoever's still toggled is knocked out, whoever isn't wins -
unless more than one survives, in which case it's genuinely unclear who won and it goes to the
judges' decision instead of auto-picking a winner. This generalizes past 2-way matches for
free, since it's driven by MatchParticipant rows rather than a fixed pair of robots.
"""
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Match, MatchEvent, MatchParticipant, Stage, WeightClass
from app.services.ws_hub import hub

END_CONDITIONS = {"knockout", "double_knockout", "forfeit", "tap_out"}

# only the KO countdown blocks the auto-transition to judges' decision - a release timer is a
# different kind of call (separating entangled robots) and doesn't gate it
BLOCKING_COUNTDOWN_KINDS = {"ko_countdown"}


async def get_event_id_for_match(db: AsyncSession, match: Match) -> str:
    result = await db.execute(
        select(WeightClass.event_id)
        .join(Stage, Stage.weight_class_id == WeightClass.id)
        .where(Stage.id == match.stage_id)
    )
    return result.scalar_one()


def countdown_remaining_seconds(match: Match) -> int | None:
    """None if no countdown has ever run or its window has elapsed."""
    if not match.active_countdown_kind or not match.active_countdown_started_at:
        return None
    elapsed = (datetime.utcnow() - match.active_countdown_started_at).total_seconds()
    remaining = int(match.active_countdown_seconds - elapsed)
    return remaining if remaining > 0 else None


def is_blocking_countdown_active(match: Match) -> bool:
    return match.active_countdown_kind in BLOCKING_COUNTDOWN_KINDS and countdown_remaining_seconds(match) is not None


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
        match_id=match.id, event_type=event_type, robot_id=robot_id, data=data or {}, created_by=user_id
    )
    db.add(ev)
    await db.flush()
    return ev


async def toggle_ready(db: AsyncSession, match: Match, robot_id: str, user_id: str | None = None) -> Match:
    """Pre-match tile: each robot confirms ready before Start Match Timer appears."""
    participants = await _load_participants(db, match.id)
    participant = next(p for p in participants if p.robot_id == robot_id)
    participant.ready = not participant.ready
    await log_event(db, match, "robot_ready_toggled", robot_id=robot_id, data={"ready": participant.ready}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def begin_pre_match_countdown(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    """The "3, 2, 1, fight" beat before the match clock actually starts. No-ops unless every
    participant has confirmed ready."""
    participants = await _load_participants(db, match.id)
    if not all(p.ready for p in participants):
        return match
    duration = match.ruleset_snapshot.get("pre_match_countdown_seconds", 4)
    match.state = "countdown"
    match.active_countdown_kind = "pre_match"
    match.active_countdown_started_at = datetime.utcnow()
    match.active_countdown_seconds = duration
    await log_event(db, match, "pre_match_countdown_started", data={"duration_seconds": duration}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def start_timer(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    duration = match.ruleset_snapshot.get("match_duration_seconds", 180)
    if match.clock_seconds_remaining is None:
        match.clock_seconds_remaining = duration
    match.state = "active"
    match.clock_started_at = datetime.utcnow()
    match.pause_reason = None
    match.active_countdown_kind = None  # clears the pre-match "3,2,1,fight" beat, if any
    await log_event(db, match, "match_timer_started", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def pause_timer(db: AsyncSession, match: Match, reason: str, user_id: str | None = None) -> Match:
    match.clock_seconds_remaining = current_clock_seconds(match)
    match.state = "paused"
    match.pause_reason = reason
    match.active_countdown_kind = None  # whatever countdown was running is moot once paused
    for p in await _load_participants(db, match.id):
        p.being_counted = False
        p.release_timer_started_at = None
    await log_event(db, match, "match_paused", data={"reason": reason}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def resume_timer(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    match.state = "active"
    match.clock_started_at = datetime.utcnow()
    match.pause_reason = None
    await log_event(db, match, "match_resumed", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


def release_timer_remaining(participant: MatchParticipant, duration: int) -> int | None:
    """None if this robot's release timer was never started (or has been reset). Once started,
    counts down and holds at 0 rather than returning to None - a judge has to click the button
    again to reset it back to not-counting."""
    if not participant.release_timer_started_at:
        return None
    elapsed = (datetime.utcnow() - participant.release_timer_started_at).total_seconds()
    return max(0, int(duration - elapsed))


async def toggle_release_timer(db: AsyncSession, match: Match, robot_id: str, user_id: str | None = None) -> Match:
    """Each robot's release timer runs independently - clicking starts it for that robot,
    clicking again (whether it's still counting or already sitting at 0) resets it back to
    not-counting. No shared match-level state, unlike the KO countdown."""
    participants = await _load_participants(db, match.id)
    participant = next(p for p in participants if p.robot_id == robot_id)
    if participant.release_timer_started_at is not None:
        participant.release_timer_started_at = None
        await log_event(db, match, "release_timer_reset", robot_id=robot_id, user_id=user_id)
    else:
        participant.release_timer_started_at = datetime.utcnow()
        duration = match.ruleset_snapshot.get("release_timer_seconds", 10)
        await log_event(db, match, "release_timer_started", robot_id=robot_id, data={"duration_seconds": duration}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def toggle_ko(db: AsyncSession, match: Match, robot_id: str, user_id: str | None = None) -> Match:
    """The per-robot KO button. First click on any robot starts the countdown (if one isn't
    already running); every click toggles that specific robot's being-counted flag either way,
    so 1, 2, or more participants can end up marked without restarting the clock."""
    if not (match.active_countdown_kind == "ko_countdown" and countdown_remaining_seconds(match) is not None):
        duration = match.ruleset_snapshot.get("ko_countdown_seconds", 10)
        match.active_countdown_kind = "ko_countdown"
        match.active_countdown_started_at = datetime.utcnow()
        match.active_countdown_seconds = duration
        await log_event(db, match, "ko_countdown_started", data={"duration_seconds": duration}, user_id=user_id)

    participants = await _load_participants(db, match.id)
    participant = next(p for p in participants if p.robot_id == robot_id)
    participant.being_counted = not participant.being_counted
    await log_event(
        db, match, "ko_count_toggled", robot_id=robot_id, data={"being_counted": participant.being_counted}, user_id=user_id
    )

    if not any(p.being_counted for p in participants):
        # nobody's being counted anymore - cancel the countdown right away instead of leaving
        # it visibly ticking down to what would just resolve as a false alarm anyway
        match.active_countdown_kind = None
        await log_event(db, match, "ko_countdown_cancelled", user_id=user_id)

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
    """tap_out / forfeit: a single robot loses, everyone else in the match wins.
    knockout: whoever is in losing_robot_ids is eliminated, the rest win - unless that's
    *everyone* in the match, in which case it's a full-house KO and they all tie instead
    (this is what used to be a separate 'double_knockout' declare button; now it just falls
    out of how many participants were being counted when the KO countdown resolved).
    These are clear-cut so we go straight to 'complete' - no separate awaiting_decision step
    needed, unlike a time-expiry judges' decision."""
    participants = await _load_participants(db, match.id)
    losing_set = set(losing_robot_ids)
    decided_by = condition
    if condition == "knockout" and len(participants) > 1 and losing_set == {p.robot_id for p in participants}:
        for p in participants:
            p.result = "tie"
            p.placement = 1
        decided_by = "double_knockout"
    else:
        for p in participants:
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
    match.active_countdown_kind = None
    for p in participants:
        p.being_counted = False
        p.release_timer_started_at = None
    await log_event(db, match, f"declared_{decided_by}", data={"robot_ids": losing_robot_ids}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match, kind="match_complete")
    return match


async def resolve_countdown(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    """Called when the KO countdown's own window (client-ticked, default 10s) runs out.
    Whoever is toggled 'being counted' at that moment is knocked out; whoever isn't wins -
    unless more than one robot survives the count, in which case there's no clear single
    winner and it's handed to the judges' decision instead of guessing."""
    participants = await _load_participants(db, match.id)
    counted = [p.robot_id for p in participants if p.being_counted]
    survivor_count = len(participants) - len(counted)

    if not counted:
        match.active_countdown_kind = None
        for p in participants:
            p.being_counted = False
        await log_event(db, match, "ko_countdown_cleared", user_id=user_id)
        await db.commit()
        await _broadcast_match(db, match)
        return match

    if survivor_count <= 1:
        return await declare_end_condition(db, match, "knockout", counted, user_id)

    # 2+ survivors: the counted robots are definitely out, but who wins among the rest isn't
    # decidable by the count alone - eliminate the counted ones now and hand the remainder to
    # the judges' decision (submit_informal_decision only touches still-pending participants)
    counted_set = set(counted)
    for p in participants:
        if p.robot_id in counted_set:
            p.result = "eliminated"
            p.elimination_reason = "knockout"
            p.eliminated_at = datetime.utcnow()
        p.being_counted = False
    match.state = "awaiting_decision"
    match.active_countdown_kind = None
    await log_event(db, match, "ko_countdown_partial", data={"eliminated_robot_ids": counted}, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def cancel_match(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    """Aborts the fight entirely - no result recorded, no decided_by. The match goes back to
    'scheduled' with all in-progress state wiped (clock, countdowns, readiness, any partial
    participant results), and is repositioned to the front of its arena's queue so it's the
    next match up rather than wherever it happened to be originally."""
    participants = await _load_participants(db, match.id)

    min_position_result = await db.execute(
        select(func.min(Match.queue_position)).where(
            Match.arena_id == match.arena_id, Match.id != match.id, Match.state != "complete"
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
    match.decided_by = None
    match.completed_at = None

    for p in participants:
        p.result = "unknown"
        p.placement = None
        p.eliminated_at = None
        p.elimination_reason = None
        p.being_counted = False
        p.release_timer_started_at = None
        p.ready = False

    await log_event(db, match, "match_cancelled", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def time_expire(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    """Main clock hit zero with no clear finish - frees the arena for the next match while the
    informal judges' decision is pending. No-ops if a KO countdown is still live: a call could
    still land, so we don't want to yank the match into 'awaiting_decision' out from under it
    (server-side guard - the judge console's auto-trigger already checks this client-side, this
    is defense against timing drift between the two)."""
    if is_blocking_countdown_active(match):
        return match
    match.state = "awaiting_decision"
    match.clock_seconds_remaining = 0
    match.active_countdown_kind = None
    await log_event(db, match, "time_expired", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def submit_informal_decision(
    db: AsyncSession, match: Match, winner_robot_id: str | None, tie: bool, user_id: str | None = None
) -> Match:
    """Only touches participants still pending (result == 'unknown') - if a KO countdown already
    eliminated some robots before handing off here (resolve_countdown, 2+ survivors), those
    stay eliminated and the judges only decide among whoever's left."""
    participants = await _load_participants(db, match.id)
    pending = [p for p in participants if p.result == "unknown"]
    if tie or winner_robot_id is None:
        for p in pending:
            p.result = "tie"
            p.placement = 1
    else:
        for p in pending:
            if p.robot_id == winner_robot_id:
                p.result = "win"
                p.placement = 1
            else:
                p.result = "loss"
                p.placement = 2
    match.state = "complete"
    match.decided_by = "judges_decision"
    match.completed_at = datetime.utcnow()
    await log_event(db, match, "judges_decision_submitted", robot_id=winner_robot_id, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match, kind="match_complete")
    return match
