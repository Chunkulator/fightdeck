"""Wipes and re-seeds the dev database with a sample league/event so every view has real data.

Run with: source venv/bin/activate && python seed.py
"""
import asyncio
from datetime import datetime, timedelta

from sqlalchemy import delete

from app.core.database import Base, async_session, engine
from app.core.ids import generate_unique_short_id
from app.models import (
    Arena,
    Entry,
    Event,
    EventSession,
    InspectionItemDefinition,
    League,
    LeagueStaff,
    Match,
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
    WeightClassTemplateSubclass,
)
from app.services.matchmaking import generate_round_robin

RULESET_CONFIG = {
    "match_duration_seconds": 180,
    "ko_countdown_seconds": 10,
    "release_timer_seconds": 10,
    "end_conditions": ["knockout", "double_knockout", "forfeit", "tap_out", "referees_decision"],
    "referees_decision_mode": "informal",
    "crowd_vote_authoritative": False,
}


async def main():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    async with async_session() as db:
        alice = User(id=await generate_unique_short_id(db, User), display_name="Alice Chen", persona_note="League EO")
        priya = User(
            id=await generate_unique_short_id(db, User), display_name="Priya Singh",
            persona_note="League EO (co-founder, hasn't logged in yet)",
        )
        bob = User(id=await generate_unique_short_id(db, User), display_name="Bob Nguyen", persona_note="Admin + Referee")
        carla = User(id=await generate_unique_short_id(db, User), display_name="Carla Ruiz", persona_note="Referee")
        dev_p = User(id=await generate_unique_short_id(db, User), display_name="Dev Patel", persona_note="Director")
        sam = User(id=await generate_unique_short_id(db, User), display_name="Sam Osei", persona_note="Scrutineer")
        jess = User(id=await generate_unique_short_id(db, User), display_name="Jess Adams", persona_note="Captain, Team Widowmaker")
        tom = User(id=await generate_unique_short_id(db, User), display_name="Tom Baker", persona_note="Captain, Team ScrapHeap")
        db.add_all([alice, priya, bob, carla, dev_p, sam, jess, tom])
        await db.flush()

        league = League(
            id=await generate_unique_short_id(db, League),
            name="Southern Cross Robot League",
            weight_display_unit="g",
            leaderboard_strategy="points",
        )
        db.add(league)
        await db.flush()

        db.add_all(
            [
                LeagueStaff(
                    id=await generate_unique_short_id(db, LeagueStaff), league_id=league.id, user_id=alice.id,
                    capabilities=["eo"], eo_accepted_at=datetime.utcnow(),
                ),
                # Priya's eo offer is still pending - she's never logged in to accept it (see persona note)
                LeagueStaff(id=await generate_unique_short_id(db, LeagueStaff), league_id=league.id, user_id=priya.id, capabilities=["eo"]),
                LeagueStaff(
                    id=await generate_unique_short_id(db, LeagueStaff), league_id=league.id, user_id=bob.id,
                    capabilities=["admin", "referee"],
                ),
                LeagueStaff(
                    id=await generate_unique_short_id(db, LeagueStaff), league_id=league.id, user_id=carla.id, capabilities=["referee"]
                ),
                LeagueStaff(
                    id=await generate_unique_short_id(db, LeagueStaff), league_id=league.id, user_id=dev_p.id, capabilities=["director"]
                ),
                LeagueStaff(
                    id=await generate_unique_short_id(db, LeagueStaff), league_id=league.id, user_id=sam.id, capabilities=["scrutineer"]
                ),
            ]
        )

        event = Event(
            id=await generate_unique_short_id(db, Event),
            league_id=league.id,
            name="Winter Championship 2026",
            location="Sydney, NSW",
            start_date=datetime.utcnow(),
            end_date=datetime.utcnow() + timedelta(days=1),
        )
        db.add(event)
        await db.flush()

        arena_a = Arena(id=await generate_unique_short_id(db, Arena), league_id=league.id, name="Arena A", status="active")
        db.add(arena_a)
        await db.flush()
        arena_b = Arena(id=await generate_unique_short_id(db, Arena), league_id=league.id, name="Arena B", status="active")
        db.add(arena_b)
        await db.flush()

        session1 = EventSession(
            id=await generate_unique_short_id(db, EventSession),
            event_id=event.id,
            name="Day 1 - Morning",
            starts_at=datetime.utcnow(),
            ends_at=datetime.utcnow() + timedelta(hours=4),
        )
        db.add(session1)
        await db.flush()

        # League-level reusable definition (see WeightClassTemplate's own docstring) - set up
        # once, then cloned into the event's own WeightClass below (and into any future event
        # that reuses "Antweight" - editing this template afterward never touches an event
        # already running a class cloned from it).
        antweight_template = WeightClassTemplate(
            id=await generate_unique_short_id(db, WeightClassTemplate),
            league_id=league.id,
            name="Antweight",
            base_max_weight_g=150,
            rules_bullets=["150g max (+ subclass bonus)", "No liquid propellant", "3 minute matches"],
        )
        db.add(antweight_template)
        await db.flush()
        for position, (sub_name, bonus) in enumerate([("Wheeled", 0.0), ("Shuffler", 50.0), ("Walker", 100.0)]):
            db.add(WeightClassTemplateSubclass(
                id=await generate_unique_short_id(db, WeightClassTemplateSubclass),
                template_id=antweight_template.id, name=sub_name, bonus_percent=bonus, position=position,
            ))
        antweight_template.compatible_arenas = [arena_a, arena_b]
        await db.flush()

        antweight = WeightClass(
            id=await generate_unique_short_id(db, WeightClass),
            event_id=event.id,
            template_id=antweight_template.id,
            name=antweight_template.name,
            base_max_weight_g=antweight_template.base_max_weight_g,
            rules_bullets=antweight_template.rules_bullets,
            max_entrants=8,
            admission_mode="auto_confirm",
            waitlist_auto_promote=True,
        )
        db.add(antweight)
        await db.flush()
        for position, (sub_name, bonus) in enumerate([("Wheeled", 0.0), ("Shuffler", 50.0), ("Walker", 100.0)]):
            db.add(WeightClassSubclass(
                id=await generate_unique_short_id(db, WeightClassSubclass),
                weight_class_id=antweight.id, name=sub_name, bonus_percent=bonus, position=position,
            ))
        await db.flush()

        ruleset = Ruleset(
            id=await generate_unique_short_id(db, Ruleset), league_id=league.id, name="Standard Antweight Ruleset", config=RULESET_CONFIG
        )
        db.add(ruleset)
        await db.flush()

        stage = Stage(
            id=await generate_unique_short_id(db, Stage),
            weight_class_id=antweight.id,
            ruleset_id=ruleset.id,
            name="Antweight Round Robin",
            format="round_robin",
            format_config={"scoring_method": "simple_points"},
            participants_per_match=2,
        )
        db.add(stage)
        await db.flush()

        for key, label, needs_measure, max_value in [
            ("weapon_locks", "Weapon locks fitted & effective", False, None),
            ("battery_safety", "Battery securely mounted, no exposed terminals", False, None),
            ("rc_failsafe", "RC failsafe cuts weapon + drive on signal loss", False, None),
            ("power_light", "Visible power indicator light", False, None),
            ("max_weapon_rpm", "Weapon RPM within class limit", True, 6000),
        ]:
            db.add(
                InspectionItemDefinition(
                    id=await generate_unique_short_id(db, InspectionItemDefinition),
                    weight_class_id=antweight.id, key=key, label=label, requires_measurement=needs_measure, max_value=max_value,
                )
            )
        await db.flush()

        teams_and_robots = [
            ("Team Widowmaker", jess, "Widowmaker", "wheeled", "Horizontal spinner, hardened steel tooth bar."),
            ("Team ScrapHeap", tom, "Scrap Heap Jr", "walker", "Four-legged walker, low profile wedge."),
            ("Team Ironclad", None, "Ironclad Mk2", "wheeled", "Full-body spinner, polycarbonate armour."),
            ("Team Nightshade", None, "Nightshade", "shuffler", "Shuffler drive, vertical crusher weapon."),
        ]

        robot_ids = []
        for team_name, captain, robot_name, locomotion, desc in teams_and_robots:
            team = Team(id=await generate_unique_short_id(db, Team), league_id=league.id, name=team_name)
            db.add(team)
            await db.flush()
            if captain is not None:
                db.add(TeamMember(id=await generate_unique_short_id(db, TeamMember), team_id=team.id, user_id=captain.id))
            robot = Robot(
                id=await generate_unique_short_id(db, Robot),
                team_id=team.id,
                name=robot_name,
                weight_class_label="Antweight",
                locomotion_type=locomotion,
                description=desc,
            )
            db.add(robot)
            await db.flush()
            robot_ids.append(robot.id)

            entry = Entry(
                id=await generate_unique_short_id(db, Entry), robot_id=robot.id, weight_class_id=antweight.id, status="confirmed"
            )
            db.add(entry)

            db.add(
                RobotEventWeighIn(
                    id=await generate_unique_short_id(db, RobotEventWeighIn),
                    robot_id=robot.id,
                    weight_class_id=antweight.id,
                    measured_weight_g=145 if locomotion == "wheeled" else None,
                    status="compliant" if locomotion == "wheeled" else "pending",
                )
            )

        await db.flush()

        # give Widowmaker a full passed safety inspection; leave the rest not-checked so the
        # eligibility-warning path (prominent warning, not a hard block) is visible in the UI
        items_result = await db.execute(
            InspectionItemDefinition.__table__.select().where(InspectionItemDefinition.weight_class_id == antweight.id)
        )
        items = items_result.fetchall()
        for item in items:
            db.add(
                RobotEventInspectionStatus(
                    id=await generate_unique_short_id(db, RobotEventInspectionStatus),
                    robot_id=robot_ids[0],
                    item_id=item.id,
                    status="passed",
                    measured_value=5400 if item.key == "max_weapon_rpm" else None,
                    checked_by=sam.id,
                    checked_at=datetime.utcnow(),
                )
            )

        # generate the round robin bracket via the pure matchmaking engine
        rounds = generate_round_robin(robot_ids)
        arenas_cycle = [arena_a.id, arena_b.id]
        arena_positions = {arena_a.id: 0, arena_b.id: 0}
        for round_idx, rnd in enumerate(rounds):
            for pair_idx, (a, b) in enumerate(rnd.pairs):
                arena_id = arenas_cycle[(round_idx * 10 + pair_idx) % len(arenas_cycle)]
                match = Match(
                    id=await generate_unique_short_id(db, Match),
                    stage_id=stage.id,
                    event_session_id=session1.id,
                    arena_id=arena_id,
                    queue_position=arena_positions[arena_id],
                    round_label=rnd.round_label,
                    state="scheduled",
                    ruleset_snapshot=RULESET_CONFIG,
                )
                arena_positions[arena_id] += 1
                db.add(match)
                await db.flush()
                db.add(MatchParticipant(id=await generate_unique_short_id(db, MatchParticipant), match_id=match.id, robot_id=a, slot=0))
                db.add(MatchParticipant(id=await generate_unique_short_id(db, MatchParticipant), match_id=match.id, robot_id=b, slot=1))

        await db.commit()
        print("Seeded:")
        print(f"  League:  {league.name} ({league.id})")
        print(f"  Event:   {event.name} ({event.id})")
        print(f"  Arenas:  Arena A ({arena_a.id}), Arena B ({arena_b.id})")
        print(f"  Stage:   {stage.name} - {len(rounds)} rounds, {sum(len(r.pairs) for r in rounds)} matches")
        print()
        print("Personas (visit /login):")
        for u in [alice, priya, bob, carla, dev_p, sam, jess, tom]:
            print(f"  {u.display_name:20s} {u.persona_note}")


if __name__ == "__main__":
    asyncio.run(main())
