"""
"Try it out" sandboxes - see app.models.models.DemoSession for the overall design (one demo
League per session, reusing the real judge console end-to-end via a throwaway auto-logged-in
User rather than a parallel mock UI).

Postgres has no Redis-style per-row TTL, so expiry is handled the ordinary way: expires_at is
just a column, checked at lookup time (an expired session is treated as if it doesn't exist),
and sweep_expired_sessions actually deletes the rows - wired into app.main's lifespan to run
periodically so expired demo data doesn't just accumulate forever.
"""
from datetime import datetime, timedelta

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import generate_unique_short_id
from app.models import (
    Arena,
    DemoSession,
    Entry,
    Event,
    InspectionItemDefinition,
    League,
    LeagueStaff,
    Match,
    MatchEvent,
    MatchParticipant,
    Robot,
    RobotEventInspectionStatus,
    RobotEventWeighIn,
    Ruleset,
    Stage,
    Team,
    TeamMember,
    User,
    WeightClass,
)
from app.services.matchmaking import generate_round_robin

DEMO_TTL = timedelta(hours=2)

# Short match/countdown durations so a visitor can watch a full fight play out (including a
# time-expiry -> judges' decision) in well under a minute, rather than the real 3-minute default.
DEMO_RULESET_CONFIG = {
    "match_duration_seconds": 45,
    "ko_countdown_seconds": 8,
    "release_timer_seconds": 8,
    "end_conditions": ["knockout", "double_knockout", "forfeit", "tap_out", "judges_decision"],
    "judges_decision_mode": "informal",
    "crowd_vote_authoritative": False,
}

DEMO_ROBOTS = [
    ("Team Widowmaker", "Widowmaker", "wheeled", "Horizontal spinner, hardened steel tooth bar."),
    ("Team ScrapHeap", "Scrap Heap Jr", "walker", "Four-legged walker, low profile wedge."),
    ("Team Ironclad", "Ironclad Mk2", "wheeled", "Full-body spinner, polycarbonate armour."),
    ("Team Nightshade", "Nightshade", "shuffler", "Shuffler drive, vertical crusher weapon."),
]


async def get_or_create_judge_session(db: AsyncSession, owner_user_id: str | None, token: str | None) -> DemoSession:
    """Resolves the caller's active judge demo session, creating one if none exists (or the
    one they had has expired). Logged-in visitors are looked up by owner_user_id so returning to
    /demo/judge always resumes the same sandbox; anonymous visitors are looked up by the token
    their browser stored in localStorage on a previous visit."""
    now = datetime.utcnow()
    session = None
    if owner_user_id:
        result = await db.execute(
            select(DemoSession).where(
                DemoSession.kind == "judge", DemoSession.owner_user_id == owner_user_id, DemoSession.expires_at > now
            )
        )
        session = result.scalar_one_or_none()
    elif token:
        result = await db.execute(
            select(DemoSession).where(DemoSession.kind == "judge", DemoSession.id == token, DemoSession.expires_at > now)
        )
        session = result.scalar_one_or_none()
    if session:
        return session
    return await _create_judge_session(db, owner_user_id)


async def _create_judge_session(db: AsyncSession, owner_user_id: str | None) -> DemoSession:
    """A logged-in visitor acts as themselves (no cookie change, nothing to undo when they leave
    the demo); an anonymous one needs a throwaway account to grant judge capability to, since
    there's no real one to use."""
    demo_user_id = None
    if owner_user_id is None:
        demo_user = User(display_name="Demo Judge", persona_note="Auto-created for a try-it-out session")
        db.add(demo_user)
        await db.flush()
        demo_user_id = demo_user.id

    session = DemoSession(
        kind="judge",
        owner_user_id=owner_user_id,
        demo_user_id=demo_user_id,
        expires_at=datetime.utcnow() + DEMO_TTL,
    )
    db.add(session)
    await db.flush()

    await _seed_judge_fixture(db, session, acting_user_id=owner_user_id or demo_user_id)
    await db.commit()
    return session


async def reset_judge_session(db: AsyncSession, session: DemoSession) -> None:
    """Wipes this session's existing league tree and reseeds a fresh copy of the same fixture -
    also refreshes expires_at, so hitting Reset counts as still-active use, not something that
    should be swept away sooner just because the original 2-hour window happened to be closer to
    up."""
    existing_league = await db.execute(select(League).where(League.demo_session_id == session.id))
    league = existing_league.scalar_one_or_none()
    if league:
        await _delete_league_tree(db, league.id)

    session.expires_at = datetime.utcnow() + DEMO_TTL
    await _seed_judge_fixture(db, session, acting_user_id=session.owner_user_id or session.demo_user_id)
    await db.commit()


async def get_session_for_acting_user(db: AsyncSession, user_id: str) -> DemoSession | None:
    """The session this particular user_id is currently acting for, if any - used by the Reset
    button, which only knows "whoever the request's own cookie identifies" (that's the real
    user themselves if they're logged in, or the throwaway demo_user_id if not)."""
    result = await db.execute(
        select(DemoSession).where(or_(DemoSession.owner_user_id == user_id, DemoSession.demo_user_id == user_id))
    )
    return result.scalar_one_or_none()


async def get_arena_for_session(db: AsyncSession, session: DemoSession) -> tuple[str, str] | None:
    """(event_id, arena_id) for this session's demo league, or None if it's somehow missing
    (shouldn't normally happen - every session gets one at creation)."""
    result = await db.execute(
        select(Arena.event_id, Arena.id).join(Event, Event.id == Arena.event_id).join(League, League.id == Event.league_id).where(
            League.demo_session_id == session.id
        )
    )
    row = result.first()
    return (row.event_id, row.id) if row else None


async def _seed_judge_fixture(db: AsyncSession, session: DemoSession, acting_user_id: str) -> None:
    league = League(
        id=await generate_unique_short_id(db, League),
        name="Try It Out League",
        weight_display_unit="g",
        leaderboard_strategy="none",
        demo_session_id=session.id,
    )
    db.add(league)
    await db.flush()

    db.add(LeagueStaff(league_id=league.id, user_id=acting_user_id, capabilities=["judge"]))

    event = Event(
        id=await generate_unique_short_id(db, Event),
        league_id=league.id,
        name="Demo Event",
        start_date=datetime.utcnow(),
        end_date=datetime.utcnow() + timedelta(hours=2),
    )
    db.add(event)
    await db.flush()

    arena = Arena(id=await generate_unique_short_id(db, Arena), event_id=event.id, name="Demo Arena", status="active")
    db.add(arena)
    await db.flush()

    weight_class = WeightClass(
        event_id=event.id,
        name="Antweight",
        base_max_weight_g=150,
        max_entrants=8,
        admission_mode="auto_confirm",
        waitlist_auto_promote=True,
    )
    db.add(weight_class)
    await db.flush()

    for key, label, needs_measure, max_value in [
        ("weapon_locks", "Weapon locks fitted & effective", False, None),
        ("battery_safety", "Battery securely mounted, no exposed terminals", False, None),
        ("rc_failsafe", "RC failsafe cuts weapon + drive on signal loss", False, None),
    ]:
        db.add(
            InspectionItemDefinition(
                weight_class_id=weight_class.id, key=key, label=label, requires_measurement=needs_measure, max_value=max_value
            )
        )

    ruleset = Ruleset(league_id=league.id, name="Demo Ruleset", config=DEMO_RULESET_CONFIG)
    db.add(ruleset)
    await db.flush()

    stage = Stage(
        weight_class_id=weight_class.id,
        ruleset_id=ruleset.id,
        name="Demo Round Robin",
        format="round_robin",
        format_config={"scoring_method": "simple_points"},
        participants_per_match=2,
    )
    db.add(stage)
    await db.flush()

    robot_ids = []
    for team_name, robot_name, locomotion, desc in DEMO_ROBOTS:
        team = Team(id=await generate_unique_short_id(db, Team), league_id=league.id, name=team_name)
        db.add(team)
        await db.flush()
        robot = Robot(team_id=team.id, name=robot_name, weight_class_label="Antweight", locomotion_type=locomotion, description=desc)
        db.add(robot)
        await db.flush()
        robot_ids.append(robot.id)
        db.add(Entry(robot_id=robot.id, weight_class_id=weight_class.id, status="confirmed"))
        db.add(
            RobotEventWeighIn(
                robot_id=robot.id, weight_class_id=weight_class.id,
                measured_weight_g=145 if locomotion == "wheeled" else None,
                status="compliant" if locomotion == "wheeled" else "pending",
            )
        )
    await db.flush()

    # first robot passes full inspection so the eligibility-warning path (prominent warning,
    # not a hard block) is visible on the others straight away without any extra clicks
    items_result = await db.execute(select(InspectionItemDefinition).where(InspectionItemDefinition.weight_class_id == weight_class.id))
    for item in items_result.scalars().all():
        db.add(RobotEventInspectionStatus(robot_id=robot_ids[0], item_id=item.id, status="passed", checked_at=datetime.utcnow()))

    rounds = generate_round_robin(robot_ids)
    position = 0
    for rnd in rounds:
        for a, b in rnd.pairs:
            if a is None or b is None:
                continue
            match = Match(
                stage_id=stage.id, arena_id=arena.id, queue_position=position,
                round_label=rnd.round_label, state="scheduled", ruleset_snapshot=DEMO_RULESET_CONFIG,
            )
            position += 1
            db.add(match)
            await db.flush()
            db.add(MatchParticipant(match_id=match.id, robot_id=a, slot=0))
            db.add(MatchParticipant(match_id=match.id, robot_id=b, slot=1))
    await db.flush()


async def _delete_league_tree(db: AsyncSession, league_id: str) -> None:
    """Explicit ordered delete rather than DB-level ON DELETE CASCADE - none of these FKs cascade
    (real leagues never want an accidental cascading delete), and a demo league's tree is small
    enough that spelling it out here is simpler and safer than retrofitting cascade behaviour
    that would also apply to real data."""
    weight_class_ids = (await db.execute(select(WeightClass.id).where(WeightClass.event_id.in_(
        select(Event.id).where(Event.league_id == league_id)
    )))).scalars().all()
    stage_ids = (await db.execute(select(Stage.id).where(Stage.weight_class_id.in_(weight_class_ids)))).scalars().all()
    match_ids = (await db.execute(select(Match.id).where(Match.stage_id.in_(stage_ids)))).scalars().all()
    robot_ids = (await db.execute(select(Robot.id).where(Robot.team_id.in_(
        select(Team.id).where(Team.league_id == league_id)
    )))).scalars().all()

    await db.execute(delete(MatchEvent).where(MatchEvent.match_id.in_(match_ids)))
    await db.execute(delete(MatchParticipant).where(MatchParticipant.match_id.in_(match_ids)))
    await db.execute(delete(Match).where(Match.id.in_(match_ids)))
    await db.execute(delete(Stage).where(Stage.id.in_(stage_ids)))
    await db.execute(delete(Entry).where(Entry.robot_id.in_(robot_ids)))
    await db.execute(delete(RobotEventWeighIn).where(RobotEventWeighIn.robot_id.in_(robot_ids)))
    await db.execute(delete(RobotEventInspectionStatus).where(RobotEventInspectionStatus.robot_id.in_(robot_ids)))
    await db.execute(delete(InspectionItemDefinition).where(InspectionItemDefinition.weight_class_id.in_(weight_class_ids)))
    await db.execute(delete(Robot).where(Robot.id.in_(robot_ids)))
    await db.execute(delete(TeamMember).where(TeamMember.team_id.in_(select(Team.id).where(Team.league_id == league_id))))
    await db.execute(delete(Team).where(Team.league_id == league_id))
    await db.execute(delete(WeightClass).where(WeightClass.id.in_(weight_class_ids)))
    await db.execute(delete(Arena).where(Arena.event_id.in_(select(Event.id).where(Event.league_id == league_id))))
    await db.execute(delete(Event).where(Event.league_id == league_id))
    await db.execute(delete(Ruleset).where(Ruleset.league_id == league_id))
    await db.execute(delete(LeagueStaff).where(LeagueStaff.league_id == league_id))
    await db.execute(delete(League).where(League.id == league_id))


async def sweep_expired_sessions(db: AsyncSession) -> int:
    """Deletes every expired DemoSession along with its league tree and throwaway demo User.
    Returns how many were swept, purely for the caller's log line."""
    result = await db.execute(select(DemoSession).where(DemoSession.expires_at <= datetime.utcnow()))
    sessions = list(result.scalars().all())
    for session in sessions:
        league_result = await db.execute(select(League.id).where(League.demo_session_id == session.id))
        league_id = league_result.scalar_one_or_none()
        if league_id:
            await _delete_league_tree(db, league_id)
        await db.execute(delete(DemoSession).where(DemoSession.id == session.id))
        if session.demo_user_id:
            await db.execute(delete(User).where(User.id == session.demo_user_id))
    await db.commit()
    return len(sessions)
