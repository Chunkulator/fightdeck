"""
"Try it out" sandboxes - see app.models.models.DemoSession for the overall design (one demo
League per session, reusing the real referee console end-to-end via a throwaway auto-logged-in
User rather than a parallel mock UI).

Postgres has no Redis-style per-row TTL, so expiry is handled the ordinary way: expires_at is
just a column, checked at lookup time (an expired session is treated as if it doesn't exist),
and sweep_expired_sessions actually deletes the rows - wired into app.main's lifespan to run
periodically so expired demo data doesn't just accumulate forever.
"""
import random
import re
from datetime import datetime, timedelta

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import generate_unique_short_id
from app.models import (
    Arena,
    ArenaPartition,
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
    WeightClassSubclass,
    WeightClassTemplate,
    WeightClassTemplateInspectionItem,
    WeightClassTemplateSubclass,
    weight_class_template_arenas,
)

DEMO_TTL = timedelta(hours=2)

# Marks a throwaway User created for an anonymous visitor (see _create_referee_session) - never set
# on a real account, so sweep_expired_sessions can use it to find every demo user safe to delete,
# regardless of which DemoSession (there can be several over one throwaway user's history - see
# that function's docstring) originally created them.
DEMO_USER_PERSONA_NOTE = "Auto-created for a try-it-out session"

# Matches the real default ruleset (see seed.py's RULESET_CONFIG) so the demo behaves like an
# actual match rather than a sped-up preview - plus a two-phase example (screws stay on
# throughout, the pit opens partway through) to exercise the referee console's phase bar (see
# match_state.get_phase_progress) without needing a real WeightClass/Ruleset edited by hand.
DEMO_RULESET_CONFIG = {
    "ko_countdown_seconds": 10,
    "release_timer_seconds": 10,
    "end_conditions": ["knockout", "double_knockout", "forfeit", "tap_out", "referees_decision"],
    "referees_decision_mode": "informal",
    "crowd_vote_authoritative": False,
    "phases": [
        {"name": "Pit closed", "duration_seconds": 120, "obstacles": {"screws": True, "pit": False}},
        {"name": "Pit Open", "duration_seconds": 60, "obstacles": {"screws": True, "pit": True}},
    ],
}

# The demo weight class's Rumble stage (see _seed_referee_fixture's 4-stage default design) runs
# under its own ruleset rather than DEMO_RULESET_CONFIG: 5 minutes total (phases sum to 300s, per
# ruleset_config_form.html's "total match length is the sum of every phase's duration"), pit drop
# at the 4-minute mark, no release/pin timer or KO countdown (both explicitly 0 - see
# ruleset_config_form.html's own "0 disables it" labels), and no KO/DKO end conditions either - a
# rumble is an open-call free-for-all, not a 1v1 knockout decision, and Match.match_type ==
# 'rumble' tracks no per-robot KO/release/tap-out state at all (see
# referee_live_partition_panel.html's own comment) regardless of what this config says, but
# leaving ko_countdown_seconds implicit here would still show the wrong thing (10, the global
# default) if anyone opens "Demo Rumble Ruleset" on the league's own Rulesets page - explicit is
# clearer than relying on that behavioral irrelevance to hide a misleading displayed value.
DEMO_RUMBLE_RULESET_CONFIG = {
    "ko_countdown_seconds": 0,
    "release_timer_seconds": 0,
    "end_conditions": ["forfeit", "tap_out", "referees_decision"],
    "referees_decision_mode": "informal",
    "crowd_vote_authoritative": False,
    "phases": [
        {"name": "Pit closed", "duration_seconds": 240, "obstacles": {"screws": True, "pit": False}},
        {"name": "Pit Open", "duration_seconds": 60, "obstacles": {"screws": True, "pit": True}},
    ],
}

# The full 20-robot roster shared across every demo kind - one session's LeagueStaff row grants
# referee, scrutineer, and eo capabilities together (see docs/ARCHITECTURE.md #16) rather than
# splitting into separate per-role demo kinds. Every entrant is seeded as a
# real Team/Robot/Entry/WeighIn/InspectionStatus row, and every one of them gets exactly one
# scheduled match - see _seed_referee_fixture's scheduling comment for why real events (and this
# demo, to feel like one) never run a robot back within a few fights of its last one.
# weight_g values were hand-picked to respect the league's real weigh-in formula
# (base_max_weight_g * locomotion multiplier - see events.py's _weight_threshold_g): 150g flat
# for wheeled, 225g for shuffler (150 * 1.5), 300g for walker (150 * 2.0).
DEMO_ROBOTS = [
    {"robot_name": "Riftblade", "team_name": "Fracture Point Robotics", "locomotion": "wheeled", "weight_g": 149,
     "description": "Black and electric-blue wedge-shaped antweight with a vertical spinning blade disc mounted on top"},
    {"robot_name": "Copperhead", "team_name": "Venom Circuit Works", "locomotion": "wheeled", "weight_g": 147,
     "description": "Copper and bronze plated wedge robot with twin low side wedges and rivet detailing"},
    {"robot_name": "Thresher", "team_name": "Ironfield Dynamics", "locomotion": "wheeled", "weight_g": 150,
     "description": "Olive-green agricultural-styled robot with a horizontal spinning drum weapon full of small blades"},
    {"robot_name": "Nightcrawler", "team_name": "Nightshade Creations", "locomotion": "shuffler", "weight_g": 220,
     "description": "Matte black low-profile shuffler that scoots on twin oscillating pontoons, thin front wedge"},
    {"robot_name": "Clockwork Fury", "team_name": "Glitch Robotics", "locomotion": "wheeled", "weight_g": 146,
     "description": "Orange and black robot with exposed brass gears along the sides and a front spinning drum weapon"},
    {"robot_name": "Grim Paws", "team_name": "Ursidae Labs", "locomotion": "walker", "weight_g": 295,
     "description": "Brown and black bear-themed four-legged walking robot with a small crushing claw weapon"},
    {"robot_name": "Voltcatcher", "team_name": "Amped Robotics", "locomotion": "wheeled", "weight_g": 145,
     "description": "Yellow and black warning-striped robot with an electric coil-shaped weapon mounted on top"},
    {"robot_name": "Sable Fang", "team_name": "Obsidian Forge", "locomotion": "wheeled", "weight_g": 150,
     "description": "Dark purple and black robot shaped like a wolf's head with two front fang-like spikes"},
    {"robot_name": "Tumbleweed", "team_name": "Dustbowl Dynamics", "locomotion": "shuffler", "weight_g": 210,
     "description": "Tan and rust colored round low-profile shuffler robot that scoots side to side"},
    {"robot_name": "Ferrofluid", "team_name": "Magnetar Robotics", "locomotion": "wheeled", "weight_g": 144,
     "description": "Silver and black robot with a swirling liquid-metal paint pattern and a front hydraulic pincer"},
    {"robot_name": "Waspsting", "team_name": "Hivemind Creations", "locomotion": "wheeled", "weight_g": 143,
     "description": "Yellow and black striped robot with a thin vertical spike weapon mounted at the front"},
    {"robot_name": "Clawdius", "team_name": "Roman Ruin Robotics", "locomotion": "walker", "weight_g": 298,
     "description": "Bronze and red six-legged walking robot styled like a scorpion with a raised tail-hammer weapon"},
    {"robot_name": "Slagheap", "team_name": "Foundry Forty Robotics", "locomotion": "wheeled", "weight_g": 149,
     "description": "Rust-orange and black industrial robot with a chunky riveted wedge front"},
    {"robot_name": "Petrichor", "team_name": "Stormfront Engineering", "locomotion": "wheeled", "weight_g": 142,
     "description": "Slate-gray and teal robot with a raindrop-shaped shell and a front flipper weapon"},
    {"robot_name": "Bramblebite", "team_name": "Thornwood Robotics", "locomotion": "shuffler", "weight_g": 225,
     "description": "Dark green low-profile shuffler robot with thorny spike decorations along its front edge"},
    {"robot_name": "Chromewing", "team_name": "Aerodyne Robotics", "locomotion": "wheeled", "weight_g": 148,
     "description": "Chrome and white robot with wing-like side fairings and a front spinning disc weapon"},
    {"robot_name": "Mudslinger", "team_name": "Backwater Bots", "locomotion": "wheeled", "weight_g": 150,
     "description": "Brown and camo off-road-truck styled robot with a plow-style front wedge"},
    {"robot_name": "Static Cling", "team_name": "Fuzzlogic Robotics", "locomotion": "walker", "weight_g": 290,
     "description": "Pink and white fuzzy-textured six-legged walking robot with small pincer arms"},
    {"robot_name": "Ashfall", "team_name": "Cinderpath Creations", "locomotion": "wheeled", "weight_g": 147,
     "description": "Charcoal-gray and red robot with an ash-and-ember paint texture and a hammer weapon"},
    {"robot_name": "Rickshaw Ruin", "team_name": "Backalley Robotics", "locomotion": "shuffler", "weight_g": 215,
     "description": "Yellow and black taxi-cab themed low-profile shuffler with a checker pattern and small front scoop"},
]


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


async def get_or_create_referee_session(db: AsyncSession, owner_user_id: str | None, token: str | None) -> DemoSession:
    """Resolves the caller's active referee demo session, creating one if none exists (or the
    one they had has expired). Logged-in visitors are looked up by owner_user_id so returning to
    /demo/referee always resumes the same sandbox; anonymous visitors are looked up by the token
    their browser stored in localStorage on a previous visit."""
    now = datetime.utcnow()
    session = None
    if owner_user_id:
        result = await db.execute(
            select(DemoSession).where(
                DemoSession.kind == "referee", DemoSession.owner_user_id == owner_user_id, DemoSession.expires_at > now
            )
        )
        session = result.scalar_one_or_none()
    elif token:
        result = await db.execute(
            select(DemoSession).where(DemoSession.kind == "referee", DemoSession.id == token, DemoSession.expires_at > now)
        )
        session = result.scalar_one_or_none()
    if session:
        return session
    return await _create_referee_session(db, owner_user_id)


async def _create_referee_session(db: AsyncSession, owner_user_id: str | None) -> DemoSession:
    """A logged-in visitor acts as themselves (no cookie change, nothing to undo when they leave
    the demo); an anonymous one needs a throwaway account to grant referee capability to, since
    there's no real one to use."""
    demo_user_id = None
    if owner_user_id is None:
        demo_user = User(id=await generate_unique_short_id(db, User), display_name="Demo Referee", persona_note=DEMO_USER_PERSONA_NOTE)
        db.add(demo_user)
        await db.flush()
        demo_user_id = demo_user.id

    session = DemoSession(
        id=await generate_unique_short_id(db, DemoSession),
        kind="referee",
        owner_user_id=owner_user_id,
        demo_user_id=demo_user_id,
        expires_at=datetime.utcnow() + DEMO_TTL,
    )
    db.add(session)
    await db.flush()

    await _seed_referee_fixture(db, session, acting_user_id=owner_user_id or demo_user_id)
    await db.commit()
    return session


async def reset_referee_session(db: AsyncSession, session: DemoSession) -> None:
    """Wipes this session's existing league tree and reseeds a fresh copy of the same fixture -
    also refreshes expires_at, so hitting Reset counts as still-active use, not something that
    should be swept away sooner just because the original 2-hour window happened to be closer to
    up."""
    existing_league = await db.execute(select(League).where(League.demo_session_id == session.id))
    league = existing_league.scalar_one_or_none()
    if league:
        await _delete_league_tree(db, league.id)

    session.expires_at = datetime.utcnow() + DEMO_TTL
    await _seed_referee_fixture(db, session, acting_user_id=session.owner_user_id or session.demo_user_id)
    await db.commit()


async def get_session_for_acting_user(db: AsyncSession, user_id: str) -> DemoSession | None:
    """The session this particular user_id is currently acting for, if any - used by the Reset
    button, which only knows "whoever the request's own cookie identifies" (that's the real
    user themselves if they're logged in, or the throwaway demo_user_id if not).

    More than one row can legitimately match: a demo user's login cookie outlives their 2-hour
    DemoSession (see app.routers.demo), so a returning anonymous visitor gets a *new* session
    under the same demo_user_id (this time as owner_user_id) rather than resuming the old
    (expired, but not yet swept) one - picks the most recently created match rather than crashing
    on a single-row assumption that doesn't hold here."""
    result = await db.execute(
        select(DemoSession)
        .where(or_(DemoSession.owner_user_id == user_id, DemoSession.demo_user_id == user_id))
        .order_by(DemoSession.created_at.desc())
    )
    return result.scalars().first()


async def get_arena_for_session(db: AsyncSession, session: DemoSession) -> tuple[str, str] | None:
    """(event_id, arena_id) for this session's demo league, or None if it's somehow missing
    (shouldn't normally happen - every session gets one at creation)."""
    result = await db.execute(
        select(Event.id, Arena.id)
        .join(League, League.id == Event.league_id)
        .join(Arena, Arena.league_id == League.id)
        .where(League.demo_session_id == session.id)
    )
    row = result.first()
    return (row[0], row[1]) if row else None


async def _seed_referee_fixture(db: AsyncSession, session: DemoSession, acting_user_id: str) -> None:
    league = League(
        id=await generate_unique_short_id(db, League),
        name="Try It Out League",
        weight_display_unit="g",
        leaderboard_strategy="none",
        demo_session_id=session.id,
    )
    db.add(league)
    await db.flush()

    # eo_accepted_at must be set immediately - unlike a real league's pending EO invite (see
    # get_league_capabilities), a demo visitor should have full access right away, not a
    # not-yet-accepted offer that silently drops "eo" from their effective capabilities.
    db.add(LeagueStaff(
        id=await generate_unique_short_id(db, LeagueStaff),
        league_id=league.id, user_id=acting_user_id, capabilities=["referee", "scrutineer", "eo"],
        eo_accepted_at=datetime.utcnow(),
    ))

    event = Event(
        id=await generate_unique_short_id(db, Event),
        league_id=league.id,
        name="Demo Event",
        start_date=datetime.utcnow(),
        end_date=datetime.utcnow() + timedelta(hours=2),
    )
    db.add(event)
    await db.flush()

    arena = Arena(id=await generate_unique_short_id(db, Arena), league_id=league.id, name="Demo Arena", status="active")
    db.add(arena)
    await db.flush()

    # Two pens sharing one arena and one match clock (see docs/ARCHITECTURE.md #18) - lets the
    # referee demo exercise the partition-switch buttons without needing a second arena.
    partition_a = ArenaPartition(id=await generate_unique_short_id(db, ArenaPartition), arena_id=arena.id, name="Partition 1", position=0)
    partition_b = ArenaPartition(id=await generate_unique_short_id(db, ArenaPartition), arena_id=arena.id, name="Partition 2", position=1)
    db.add(partition_a)
    db.add(partition_b)
    await db.flush()
    partition_slots = [partition_a.id, partition_b.id]

    # League-level reusable definition (see WeightClassTemplate's own docstring) - the demo's own
    # per-event WeightClass below is cloned from this, same as a real EO's would be, so the
    # league's own Classes page (/league/{id}/classes) has something to show rather than reading
    # "No classes yet" for a demo league that's otherwise entirely about running Antweight fights.
    antweight_template = WeightClassTemplate(
        id=await generate_unique_short_id(db, WeightClassTemplate),
        league_id=league.id,
        name="Antweight",
        base_max_weight_g=150,
        rules_bullets=["150g max (+ subclass bonus)", "No liquid propellant", "3 minute matches"],
    )
    db.add(antweight_template)
    await db.flush()
    # The 3 built-in defaults (see WeightClassTemplateSubclass's own docstring).
    for position, (sub_name, bonus) in enumerate([("Wheeled", 0.0), ("Shuffler", 50.0), ("Walker", 100.0)]):
        db.add(WeightClassTemplateSubclass(
            id=await generate_unique_short_id(db, WeightClassTemplateSubclass),
            template_id=antweight_template.id, name=sub_name, bonus_percent=bonus, position=position,
        ))
    for position, (key, label, needs_measure, max_value) in enumerate([
        ("weapon_locks", "Weapon locks fitted & effective", False, None),
        ("battery_safety", "Battery securely mounted, no exposed terminals", False, None),
        ("rc_failsafe", "RC failsafe cuts weapon + drive on signal loss", False, None),
    ]):
        db.add(WeightClassTemplateInspectionItem(
            id=await generate_unique_short_id(db, WeightClassTemplateInspectionItem),
            template_id=antweight_template.id, key=key, label=label, requires_measurement=needs_measure,
            max_value=max_value, position=position,
        ))
    # Raw Core-level insert against the association table, not `template.compatible_arenas =
    # [arena]` - that ORM relationship-assignment form fires a lazy-load for the CURRENT value
    # first (to diff against the new one), which needs sync IO async SQLAlchemy doesn't allow
    # outside an explicit await, even on a brand-new object with nothing to load (MissingGreenlet
    # - see league.py's own _save_class_form, which hit exactly this live before being fixed the
    # same way).
    await db.execute(weight_class_template_arenas.insert(), [{"template_id": antweight_template.id, "arena_id": arena.id}])
    await db.flush()

    weight_class = WeightClass(
        id=await generate_unique_short_id(db, WeightClass),
        event_id=event.id,
        template_id=antweight_template.id,
        name=antweight_template.name,
        base_max_weight_g=antweight_template.base_max_weight_g,
        rules_bullets=list(antweight_template.rules_bullets),
        max_entrants=len(DEMO_ROBOTS) + 4,
        admission_mode="auto_confirm",
        waitlist_auto_promote=True,
    )
    db.add(weight_class)
    await db.flush()

    for position, (sub_name, bonus) in enumerate([("Wheeled", 0.0), ("Shuffler", 50.0), ("Walker", 100.0)]):
        db.add(WeightClassSubclass(
            id=await generate_unique_short_id(db, WeightClassSubclass),
            weight_class_id=weight_class.id, name=sub_name, bonus_percent=bonus, position=position,
        ))

    for position, (key, label, needs_measure, max_value) in enumerate([
        ("weapon_locks", "Weapon locks fitted & effective", False, None),
        ("battery_safety", "Battery securely mounted, no exposed terminals", False, None),
        ("rc_failsafe", "RC failsafe cuts weapon + drive on signal loss", False, None),
    ]):
        db.add(
            InspectionItemDefinition(
                id=await generate_unique_short_id(db, InspectionItemDefinition),
                weight_class_id=weight_class.id, key=key, label=label, requires_measurement=needs_measure,
                max_value=max_value, position=position,
            )
        )

    ruleset = Ruleset(id=await generate_unique_short_id(db, Ruleset), league_id=league.id, name="Demo Ruleset", config=DEMO_RULESET_CONFIG)
    db.add(ruleset)
    rumble_ruleset = Ruleset(
        id=await generate_unique_short_id(db, Ruleset), league_id=league.id, name="Demo Rumble Ruleset", config=DEMO_RUMBLE_RULESET_CONFIG
    )
    db.add(rumble_ruleset)
    await db.flush()

    # Default competition design for the demo weight class: a full 4-stage sequence (group stage
    # -> playoffs -> single-elim finals -> closing rumble) so the Competition design/Simulate
    # pages have a realistic multi-stage example to show, not just a single bare stage. The real
    # scheduled Match rows built below (referee-console demo) all still attach to `stage` (the
    # first stage) - stage.format/name are design-only metadata nothing else in the app reads
    # (see app.routers.stage_design), so this doesn't affect how those matches actually run.
    stage = Stage(
        id=await generate_unique_short_id(db, Stage),
        weight_class_id=weight_class.id,
        ruleset_id=ruleset.id,
        name="Group Stage",
        format="grouped_round_robin",
        format_config={"matches_per_entrant": 4},
        participants_per_match=2,
    )
    db.add(stage)
    await db.flush()
    playoffs_stage = Stage(
        id=await generate_unique_short_id(db, Stage),
        weight_class_id=weight_class.id,
        ruleset_id=ruleset.id,
        name="Playoffs",
        format="group_playoff",
        format_config={"allow_three_way_matches": True},
        participants_per_match=2,
        source_stage_id=stage.id,
    )
    db.add(playoffs_stage)
    await db.flush()
    finals_stage = Stage(
        id=await generate_unique_short_id(db, Stage),
        weight_class_id=weight_class.id,
        ruleset_id=ruleset.id,
        name="Finals",
        format="single_elimination",
        format_config={"bronze_match": True},
        participants_per_match=2,
        source_stage_id=playoffs_stage.id,
        advancement_count=8,
    )
    db.add(finals_stage)
    await db.flush()
    rumble_stage = Stage(
        id=await generate_unique_short_id(db, Stage),
        weight_class_id=weight_class.id,
        ruleset_id=rumble_ruleset.id,
        name="Rumble",
        format="rumble",
        format_config={},
        source_stage_id=finals_stage.id,
    )
    db.add(rumble_stage)
    await db.flush()

    # Weigh-in threshold matches events.py's own _weight_threshold_g formula exactly (same
    # base_max_weight_g/multiplier fields, model defaults 1.5x shuffler / 2.0x walker), so every
    # robot's compliant/overweight status here is exactly what a real scrutineer would compute.
    weight_multiplier = {"wheeled": 1.0, "shuffler": 1.5, "walker": 2.0}

    all_robot_ids = []
    for robot_data in DEMO_ROBOTS:
        team = Team(
            id=await generate_unique_short_id(db, Team), league_id=league.id, name=robot_data["team_name"],
            logo_url=f"/static/demo_assets/logos/{_slugify(robot_data['team_name'])}.png",
        )
        db.add(team)
        await db.flush()
        robot = Robot(
            id=await generate_unique_short_id(db, Robot),
            team_id=team.id, name=robot_data["robot_name"], weight_class_label="Antweight",
            locomotion_type=robot_data["locomotion"], description=robot_data["description"],
            photo_url=f"/static/demo_assets/robots/{_slugify(robot_data['robot_name'])}.png",
        )
        db.add(robot)
        await db.flush()
        all_robot_ids.append(robot.id)
        db.add(Entry(
            id=await generate_unique_short_id(db, Entry), robot_id=robot.id, weight_class_id=weight_class.id, status="confirmed"
        ))
        threshold = weight_class.base_max_weight_g * weight_multiplier[robot_data["locomotion"]]
        db.add(
            RobotEventWeighIn(
                id=await generate_unique_short_id(db, RobotEventWeighIn),
                robot_id=robot.id, weight_class_id=weight_class.id,
                measured_weight_g=robot_data["weight_g"],
                status="compliant" if robot_data["weight_g"] <= threshold else "overweight",
            )
        )
    await db.flush()

    # Real events don't round-robin a handful of robots back-to-back - a robot that's just
    # fought needs real repair time before it's safe to fight again, so each entrant normally
    # gets exactly one scheduled match per session, spread across the whole program rather than
    # clustered. With an even-sized roster that's just "shuffle, then pair up consecutively" -
    # nobody repeats at all. One match is a 3-way standard match instead of a straight pair -
    # exercises the referee console's already-generic N-participant handling (robot-columns/KO/
    # release all loop over match.participants rather than assuming exactly two) - which leaves
    # one extra robot short of a pair; same as an odd-sized roster, that leftover robot simply
    # doesn't fight this session rather than forcing a second match for someone.
    shuffled_robot_ids = random.sample(all_robot_ids, len(all_robot_ids))
    three_way_group = tuple(shuffled_robot_ids[:3])
    paired_ids = shuffled_robot_ids[3:]
    pairs = list(zip(paired_ids[0::2], paired_ids[1::2]))
    # the first two matches become each partition's pre-loaded Load In slot (see partition_slots
    # below) - inserting the 3-way group right after keeps both slots simple 1v1 bouts. A rumble
    # (see Match.match_type) has no roster to draw robots from at all - it's an open call, not
    # scheduled with any of the roster above - so it's just appended empty at the very end of
    # the queue, as asked for.
    match_groups = [(g, "standard") for g in pairs[:2]] + [(three_way_group, "standard")]
    match_groups += [(g, "standard") for g in pairs[2:]] + [((), "rumble")]

    # Everyone passes full inspection except the last couple of robots in the shuffle order, so
    # the eligibility-warning path (prominent warning, not a hard block) still has something to
    # show without making ineligibility - which should be the unusual case at a real event - the
    # norm across the whole roster.
    items_result = await db.execute(select(InspectionItemDefinition).where(InspectionItemDefinition.weight_class_id == weight_class.id))
    items = items_result.scalars().all()
    still_ineligible_robot_ids = set(shuffled_robot_ids[-2:])
    for robot_id in shuffled_robot_ids:
        if robot_id in still_ineligible_robot_ids:
            continue
        for item in items:
            db.add(RobotEventInspectionStatus(
                id=await generate_unique_short_id(db, RobotEventInspectionStatus),
                robot_id=robot_id, item_id=item.id, status="passed", checked_at=datetime.utcnow(),
            ))

    # A couple of eligible robots' captains just haven't gotten around to marking ready yet
    # either - distinct from the still-ineligible ones above, so the Load In tile shows both
    # "not ready" reasons a referee would actually see at a real event.
    not_yet_ready_robot_ids = set(shuffled_robot_ids[-4:-2])

    for position, (robot_group, match_type) in enumerate(match_groups):
        match = Match(
            id=await generate_unique_short_id(db, Match),
            stage_id=stage.id, arena_id=arena.id, queue_position=position, match_type=match_type,
            partition_id=partition_slots[position] if position < len(partition_slots) else None,
            round_label="Round 1", state="scheduled", ruleset_snapshot=DEMO_RULESET_CONFIG,
            rumble_readiness="ready_to_load" if match_type == "rumble" else None,
        )
        db.add(match)
        await db.flush()
        # Real team captains generally mark their own robot ready to load well before the referee
        # actually calls them up - most robots seed already at ready_to_load, except the
        # still-ineligible ones (whose captain wouldn't plausibly have done that yet either) and
        # a couple of eligible ones left at the unknown default on purpose (see above). robot_group
        # is empty for the rumble - see Match.match_type - so this loop is simply a no-op there.
        for slot, robot_id in enumerate(robot_group):
            not_ready = robot_id in still_ineligible_robot_ids or robot_id in not_yet_ready_robot_ids
            readiness = "unknown" if not_ready else "ready_to_load"
            db.add(MatchParticipant(
                id=await generate_unique_short_id(db, MatchParticipant), match_id=match.id, robot_id=robot_id, slot=slot, readiness=readiness
            ))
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
    # Arena is a league-owned resource now (see Arena's own docstring - no event_id anymore), so
    # this is a direct league_id filter rather than going via the league's event(s).
    arena_ids = (await db.execute(select(Arena.id).where(Arena.league_id == league_id))).scalars().all()
    weight_class_template_ids = (await db.execute(
        select(WeightClassTemplate.id).where(WeightClassTemplate.league_id == league_id)
    )).scalars().all()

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
    await db.execute(delete(WeightClassSubclass).where(WeightClassSubclass.weight_class_id.in_(weight_class_ids)))
    await db.execute(delete(WeightClass).where(WeightClass.id.in_(weight_class_ids)))
    await db.execute(delete(WeightClassTemplateSubclass).where(WeightClassTemplateSubclass.template_id.in_(weight_class_template_ids)))
    await db.execute(delete(WeightClassTemplateInspectionItem).where(WeightClassTemplateInspectionItem.template_id.in_(weight_class_template_ids)))
    await db.execute(delete(weight_class_template_arenas).where(weight_class_template_arenas.c.template_id.in_(weight_class_template_ids)))
    await db.execute(delete(WeightClassTemplate).where(WeightClassTemplate.id.in_(weight_class_template_ids)))
    await db.execute(delete(ArenaPartition).where(ArenaPartition.arena_id.in_(arena_ids)))
    await db.execute(delete(Arena).where(Arena.league_id == league_id))
    await db.execute(delete(Event).where(Event.league_id == league_id))
    await db.execute(delete(Ruleset).where(Ruleset.league_id == league_id))
    await db.execute(delete(LeagueStaff).where(LeagueStaff.league_id == league_id))
    await db.execute(delete(League).where(League.id == league_id))


async def sweep_expired_sessions(db: AsyncSession) -> int:
    """Deletes every expired DemoSession along with its league tree, then any throwaway demo User
    left with nothing referencing it anymore. Returns how many sessions were swept, purely for
    the caller's log line.

    A demo user's login cookie outlives their 2-hour DemoSession (see app.routers.demo) - a
    returning anonymous visitor whose session already expired gets a *new* DemoSession under the
    same demo_user_id (as owner_user_id this time, since by then their cookie already identifies
    a "real" user to get_current_user), so one throwaway user can end up owning several sessions
    over their history. Deleting a demo user's row used to happen straight after deleting *the*
    session that originally created them - if any of their other sessions' leagues still had a
    LeagueStaff row for that same user (very possible - each session grants LeagueStaff on its
    own new league), that delete violated a foreign key and aborted this entire sweep, silently
    leaving every expired session (not just the affected one) unswept forever, since the next
    sweep would hit the exact same violation again. Deleting every expired session's league tree
    first, then only deleting a demo user once no DemoSession anywhere (swept or still active)
    references them anymore, avoids that ordering trap - matched by persona_note rather than by
    which session created them, so this catches a demo user regardless of how many sessions
    they've had, and can never touch a genuine account (which never has this persona_note)."""
    result = await db.execute(select(DemoSession).where(DemoSession.expires_at <= datetime.utcnow()))
    sessions = list(result.scalars().all())
    for session in sessions:
        league_result = await db.execute(select(League.id).where(League.demo_session_id == session.id))
        league_id = league_result.scalar_one_or_none()
        if league_id:
            await _delete_league_tree(db, league_id)
        await db.execute(delete(DemoSession).where(DemoSession.id == session.id))

    demo_user_ids = await db.execute(select(User.id).where(User.persona_note == DEMO_USER_PERSONA_NOTE))
    for user_id in demo_user_ids.scalars().all():
        still_referenced = await db.execute(
            select(DemoSession.id)
            .where(or_(DemoSession.owner_user_id == user_id, DemoSession.demo_user_id == user_id))
            .limit(1)
        )
        if still_referenced.scalar_one_or_none() is None:
            await db.execute(delete(User).where(User.id == user_id))

    await db.commit()
    return len(sessions)
