"""
Match state machine.

scheduled -> loading -> [countdown] -> active <-> paused(unstick|safety) -> awaiting_decision -> complete

Key design point from docs/ARCHITECTURE.md #6: the arena is freed to load the next match as
soon as the fight itself ends (awaiting_decision), independent of whether the judges' decision
has actually been finalized. We don't need extra bookkeeping for that here - a match that's no
longer 'active'/'paused' simply doesn't block the next scheduled match on the same arena from
being started.

KO/double-KO countdowns and the release timer run concurrently with the main clock (they don't
pause it) - v1 keeps them as logged MatchEvents broadcast live, rather than persistent Match
columns, since they're transient prompts for the judge UI rather than authoritative state.
"""
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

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


async def start_timer(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    duration = match.ruleset_snapshot.get("match_duration_seconds", 180)
    if match.clock_seconds_remaining is None:
        match.clock_seconds_remaining = duration
    match.state = "active"
    match.clock_started_at = datetime.utcnow()
    match.pause_reason = None
    await log_event(db, match, "match_timer_started", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def pause_timer(db: AsyncSession, match: Match, reason: str, user_id: str | None = None) -> Match:
    match.clock_seconds_remaining = current_clock_seconds(match)
    match.state = "paused"
    match.pause_reason = reason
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


async def start_countdown(db: AsyncSession, match: Match, kind: str, user_id: str | None = None) -> None:
    """kind: ko_countdown | double_ko_countdown | release_timer. Concurrent with the main clock."""
    duration_key = {
        "ko_countdown": "ko_countdown_seconds",
        "double_ko_countdown": "ko_countdown_seconds",
        "release_timer": "release_timer_seconds",
    }[kind]
    duration = match.ruleset_snapshot.get(duration_key, 10)
    await log_event(db, match, f"{kind}_started", data={"duration_seconds": duration}, user_id=user_id)
    await db.commit()
    event_id = await get_event_id_for_match(db, match)
    payload = {"type": "countdown_started", "match_id": match.id, "kind": kind, "duration_seconds": duration}
    if match.arena_id:
        await hub.broadcast(f"arena:{match.arena_id}", payload)
    await hub.broadcast(f"event:{event_id}", payload)


async def _load_participants(db: AsyncSession, match_id: str) -> list[MatchParticipant]:
    result = await db.execute(select(MatchParticipant).where(MatchParticipant.match_id == match_id))
    return list(result.scalars().all())


async def declare_end_condition(
    db: AsyncSession,
    match: Match,
    condition: str,
    losing_robot_id: str | None = None,
    user_id: str | None = None,
) -> Match:
    """tap_out / knockout / forfeit: whoever triggered it loses, everyone else in the match wins.
    double_knockout: everyone still active ties. These are clear-cut so we go straight to
    'complete' - no separate awaiting_decision step needed, unlike a time-expiry judges' decision."""
    participants = await _load_participants(db, match.id)
    if condition == "double_knockout":
        for p in participants:
            p.result = "tie"
            p.placement = 1
    else:
        for p in participants:
            if p.robot_id == losing_robot_id:
                p.result = "eliminated" if condition != "forfeit" else "loss"
                p.placement = 2
                p.eliminated_at = datetime.utcnow()
                p.elimination_reason = condition
            else:
                p.result = "win"
                p.placement = 1
    match.state = "complete"
    match.decided_by = condition
    await log_event(db, match, f"declared_{condition}", robot_id=losing_robot_id, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match, kind="match_complete")
    return match


async def time_expire(db: AsyncSession, match: Match, user_id: str | None = None) -> Match:
    """Main clock hit zero with no clear finish - frees the arena for the next match while the
    informal judges' decision is pending."""
    match.state = "awaiting_decision"
    match.clock_seconds_remaining = 0
    await log_event(db, match, "time_expired", user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match)
    return match


async def submit_informal_decision(
    db: AsyncSession, match: Match, winner_robot_id: str | None, tie: bool, user_id: str | None = None
) -> Match:
    participants = await _load_participants(db, match.id)
    if tie or winner_robot_id is None:
        for p in participants:
            p.result = "tie"
            p.placement = 1
    else:
        for p in participants:
            if p.robot_id == winner_robot_id:
                p.result = "win"
                p.placement = 1
            else:
                p.result = "loss"
                p.placement = 2
    match.state = "complete"
    match.decided_by = "judges_decision"
    await log_event(db, match, "judges_decision_submitted", robot_id=winner_robot_id, user_id=user_id)
    await db.commit()
    await _broadcast_match(db, match, kind="match_complete")
    return match
