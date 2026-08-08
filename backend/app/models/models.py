"""
Core domain models. See docs/ARCHITECTURE.md for the full design rationale.

Status/enum-like fields are plain strings (validated in the service layer) rather than
native DB enums, so we can evolve allowed values without a migration during early build-out.
"""
from __future__ import annotations

import secrets
import string
from datetime import datetime

from sqlalchemy import ARRAY, Column, ForeignKey, JSON, String, Table, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

_SHORT_ID_ALPHABET = string.ascii_letters + string.digits


def short_id() -> str:
    """6-char mixed-case alphanumeric ID used for every model's primary key - short and nice to
    read/type/share in a URL compared to a UUID. 62^6 ~= 56.8 billion combinations, plenty of
    headroom for this app's scale without needing collision-retry logic at the column-default
    level - this is just a fallback for any insert that doesn't go through
    app.core.ids.generate_unique_short_id, which every real creation site should use instead
    since it actually checks for a collision against the DB first (astronomically rare, but
    retrying is cheap - see that function)."""
    return "".join(secrets.choice(_SHORT_ID_ALPHABET) for _ in range(6))


class User(Base):
    """Stands in for a Clerk identity until real Clerk integration lands.

    A dev/demo login lets you "act as" any User row so every role's view can be
    exercised without wiring up real auth yet.
    """

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    display_name: Mapped[str] = mapped_column(String)
    persona_note: Mapped[str | None] = mapped_column(String, nullable=True)  # e.g. "Captain of Team Widowmaker"
    last_login_at: Mapped[datetime | None] = mapped_column(nullable=True)
    # used by the EO self-resignation rule: you may only resign if another EO has logged in at least once


class DemoSession(Base):
    """One "try it out" sandbox - owns exactly one auto-generated League (Team/Robot/Event/
    Arena/Match tree included) that a visitor can freely mangle without touching real data.

    Reuses the real referee console end-to-end rather than a parallel mock: whichever user is
    "acting" for this session (see app.services.demo) is granted LeagueStaff(capabilities=
    ["referee"]) on that one league - every existing route/template/permission check then works
    completely unchanged (see app.routers.demo).

    A *logged-in* visitor acts as themselves (owner_user_id set, demo_user_id left None) - their
    own fd_dev_session cookie never changes, so leaving the demo doesn't strand them logged in
    as someone else. An anonymous visitor has no real account to grant capability to, so one is
    auto-created for them (demo_user_id) and their browser is logged into it directly; since
    there's no login to key off of on their next visit, they're instead identified by this row's
    own id, round-tripped through localStorage (see app.routers.demo).
    """

    __tablename__ = "demo_sessions"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    kind: Mapped[str] = mapped_column(String)  # "referee" for now - scrutineer/admin/eo later
    owner_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    demo_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column()


class League(Base):
    __tablename__ = "leagues"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    name: Mapped[str] = mapped_column(String)
    weight_display_unit: Mapped[str] = mapped_column(String, default="g")  # g | kg | lb
    leaderboard_strategy: Mapped[str] = mapped_column(String, default="none")  # none|points|elo|trueskill|bradley_terry
    logo_url: Mapped[str | None] = mapped_column(String, nullable=True)
    demo_session_id: Mapped[str | None] = mapped_column(ForeignKey("demo_sessions.id"), nullable=True)
    # set only for a league auto-created by app.services.demo for a "try it out" session -
    # excluded from public league/event listings and swept away with the rest of that
    # session's data once it expires (see app.services.demo)

    events: Mapped[list["Event"]] = relationship(back_populates="league")
    teams: Mapped[list["Team"]] = relationship(back_populates="league")
    rulesets: Mapped[list["Ruleset"]] = relationship(back_populates="league")
    # Arena has no per-event state of its own (Match.arena_id points straight at it), so unlike
    # WeightClass below it's a genuine league-wide resource with no event-scoped copy - the same
    # physical arena is reused, unmodified, across every event a league runs. See docs/
    # ARCHITECTURE.md #20 (Arena/WeightClass league-level setup).
    arenas: Mapped[list["Arena"]] = relationship(back_populates="league")
    # Reusable DEFINITIONS an EO sets up once (name, weight limit, subclass bonuses, safety
    # checklist, compatible arenas, rules bullets) - same "league owns the template, Stage/Event
    # just references or clones from it" pattern Ruleset above already established. Setting up an
    # event's actual competition still creates its own WeightClass row (the one Entries/Stages/
    # results attach to - see that class's own docstring) pre-filled from whichever template it
    # was created from, so editing a template later never retroactively changes an event already
    # using a class cloned from it.
    weight_class_templates: Mapped[list["WeightClassTemplate"]] = relationship(back_populates="league")


class LeagueStaff(Base):
    """League-wide capability grants: eo, referee, director, admin, scrutineer - combinable.

    Granted league-wide (not per-event) since in practice the same pool of people fulfils
    these roles across all of a league's events. 'eo' carries special rules enforced in
    app.core.auth: an EO can't revoke another EO's eo capability once it's been *accepted*
    (before that it's just a pending offer, freely rescindable), and can only resign their own
    accepted role once another accepted EO exists (see docs/ARCHITECTURE.md #4)."""

    __tablename__ = "league_staff"
    __table_args__ = (UniqueConstraint("league_id", "user_id", name="uq_league_staff_league_user"),)

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    league_id: Mapped[str] = mapped_column(ForeignKey("leagues.id"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    capabilities: Mapped[list[str]] = mapped_column(ARRAY(String), default=list)
    eo_accepted_at: Mapped[datetime | None] = mapped_column(nullable=True)
    # 'eo' is granted immediately into `capabilities` but is only *effective* once accepted -
    # see app.core.auth.get_league_capabilities. None means "eo" (if present at all) is still
    # just a pending offer; other capabilities have no such two-step flow.

    user: Mapped["User"] = relationship()


class Team(Base):
    __tablename__ = "teams"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    league_id: Mapped[str] = mapped_column(ForeignKey("leagues.id"))
    name: Mapped[str] = mapped_column(String)
    logo_url: Mapped[str | None] = mapped_column(String, nullable=True)

    league: Mapped["League"] = relationship(back_populates="teams")
    robots: Mapped[list["Robot"]] = relationship(back_populates="team")
    members: Mapped[list["TeamMember"]] = relationship(back_populates="team")


class TeamMember(Base):
    __tablename__ = "team_members"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))

    team: Mapped["Team"] = relationship(back_populates="members")


class Robot(Base):
    __tablename__ = "robots"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"))
    name: Mapped[str] = mapped_column(String)
    weight_class_label: Mapped[str] = mapped_column(String)  # e.g. "Antweight" - descriptive, not FK
    locomotion_type: Mapped[str] = mapped_column(String, default="wheeled")  # wheeled|shuffler|walker
    photo_url: Mapped[str | None] = mapped_column(String, nullable=True)
    description: Mapped[str | None] = mapped_column(String, nullable=True)

    team: Mapped["Team"] = relationship(back_populates="robots")


class Event(Base):
    __tablename__ = "events"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    league_id: Mapped[str] = mapped_column(ForeignKey("leagues.id"))
    name: Mapped[str] = mapped_column(String)
    location: Mapped[str | None] = mapped_column(String, nullable=True)  # free-text, e.g. "Sydney, NSW" - simple
    # substring filter for "events near me" for now, not real geocoding/distance search
    start_date: Mapped[datetime] = mapped_column()
    end_date: Mapped[datetime] = mapped_column()
    image_url: Mapped[str | None] = mapped_column(String, nullable=True)

    league: Mapped["League"] = relationship(back_populates="events")
    weight_classes: Mapped[list["WeightClass"]] = relationship(back_populates="event")
    # No `arenas` relationship here - Arena belongs to the League now, not any one Event (see
    # League.arenas' own comment). Query `Arena.league_id == event.league_id` wherever "this
    # event's usable arenas" is needed instead.
    sessions: Mapped[list["EventSession"]] = relationship(back_populates="event")


class WeightClass(Base):
    """One event's actual run of a weight class - the row Entries/Stages/Matches/results attach
    to. Usually created by cloning a league-level WeightClassTemplate (see that class's own
    docstring and `template_id` below) so the same "Antweight" definition can run independently
    at many different events without them sharing any competition state - editing the template
    later never retroactively changes an event already using a class cloned from it."""

    __tablename__ = "weight_classes"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"))
    template_id: Mapped[str | None] = mapped_column(ForeignKey("weight_class_templates.id"), nullable=True)
    # Nullable: provenance only ("which template was this cloned from", surfaced so an EO can
    # tell at a glance) - nothing here reads it live, this row's own fields are the actual source
    # of truth for the event already using it, and a row predating this feature (or one an EO
    # chooses to set up from scratch, bypassing the template picker) simply has none.
    name: Mapped[str] = mapped_column(String)
    base_max_weight_g: Mapped[int] = mapped_column()
    rules_bullets: Mapped[list[str]] = mapped_column(JSON, default=list)
    # Short bullet-point rules summary for display between matches (in-venue display, OBS
    # overlay) - cloned from the template at setup time, editable per-event afterward same as
    # everything else here.
    max_entrants: Mapped[int | None] = mapped_column(nullable=True)
    admission_mode: Mapped[str] = mapped_column(default="auto_confirm")  # auto_confirm|waitlist_all
    waitlist_auto_promote: Mapped[bool] = mapped_column(default=True)
    crowd_favorite_enabled: Mapped[bool] = mapped_column(default=False)
    crowd_favorite_venue_restricted: Mapped[bool] = mapped_column(default=True)
    crowd_favorite_locked_at: Mapped[datetime | None] = mapped_column(nullable=True)

    event: Mapped["Event"] = relationship(back_populates="weight_classes")
    template: Mapped["WeightClassTemplate | None"] = relationship()
    stages: Mapped[list["Stage"]] = relationship(back_populates="weight_class")
    entries: Mapped[list["Entry"]] = relationship(back_populates="weight_class")
    # Replaces the old fixed shuffler_multiplier/walker_multiplier float fields - an arbitrary,
    # EO-named list instead of exactly two hardcoded locomotion types (see WeightClassSubclass's
    # own docstring). Cloned from the template's own subclasses at setup time.
    subclasses: Mapped[list["WeightClassSubclass"]] = relationship(
        back_populates="weight_class", order_by="WeightClassSubclass.position", cascade="all, delete-orphan"
    )


weight_class_template_arenas = Table(
    "weight_class_template_arenas",
    Base.metadata,
    Column("template_id", ForeignKey("weight_class_templates.id"), primary_key=True),
    Column("arena_id", ForeignKey("arenas.id"), primary_key=True),
)
# Which of the league's arenas a weight class template is set up to run in - e.g. a class with a
# large/heavy-hitting subclass might only be compatible with a reinforced arena, not every pen
# the league owns. Both sides are league-scoped already (no per-event copy needed for either -
# see WeightClass' own docstring for why WeightClass itself is the one thing here that DOES need
# one), so this lives at the template level and is inherited as-is by every event that clones the
# template - purely informational for now (nothing yet enforces it when assigning a match to an
# arena), same spirit as Robot.weight_class_label being descriptive, not load-bearing.


class WeightClassTemplate(Base):
    """A league-level, reusable weight-class DEFINITION an EO sets up once and reuses event after
    event - name, weight limit, subclass bonuses, safety checklist, compatible arenas, rules
    bullets. See League.weight_class_templates' own comment for the "template vs per-event clone"
    split this and WeightClass together implement."""

    __tablename__ = "weight_class_templates"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    league_id: Mapped[str] = mapped_column(ForeignKey("leagues.id"))
    name: Mapped[str] = mapped_column(String)
    base_max_weight_g: Mapped[int] = mapped_column()
    rules_bullets: Mapped[list[str]] = mapped_column(JSON, default=list)

    league: Mapped["League"] = relationship(back_populates="weight_class_templates")
    subclasses: Mapped[list["WeightClassTemplateSubclass"]] = relationship(
        back_populates="template", order_by="WeightClassTemplateSubclass.position", cascade="all, delete-orphan"
    )
    inspection_items: Mapped[list["WeightClassTemplateInspectionItem"]] = relationship(
        back_populates="template", order_by="WeightClassTemplateInspectionItem.position", cascade="all, delete-orphan"
    )
    compatible_arenas: Mapped[list["Arena"]] = relationship(secondary=weight_class_template_arenas)


class WeightClassTemplateSubclass(Base):
    """One row per named locomotion subclass a weight class template offers, e.g. the 3 built-in
    defaults (Wheeled 0%, Shuffler +50%, Walker +100%) - EO-editable, EO-extensible: an arbitrary
    set, not a fixed 3-value enum, unlike Robot.locomotion_type (still a fixed wheeled/shuffler/
    walker string today - see _weight_threshold_g's own docstring in app.routers.events for how
    that gap is bridged for now)."""

    __tablename__ = "weight_class_template_subclasses"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    template_id: Mapped[str] = mapped_column(ForeignKey("weight_class_templates.id"))
    name: Mapped[str] = mapped_column(String)
    bonus_percent: Mapped[float] = mapped_column(default=0.0)
    position: Mapped[int] = mapped_column(default=0)

    template: Mapped["WeightClassTemplate"] = relationship(back_populates="subclasses")


class WeightClassSubclass(Base):
    """Same shape as WeightClassTemplateSubclass, one level down - the per-event WeightClass'
    OWN copy, cloned from its template at setup time (see WeightClass' own docstring for why)."""

    __tablename__ = "weight_class_subclasses"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    weight_class_id: Mapped[str] = mapped_column(ForeignKey("weight_classes.id"))
    name: Mapped[str] = mapped_column(String)
    bonus_percent: Mapped[float] = mapped_column(default=0.0)
    position: Mapped[int] = mapped_column(default=0)

    weight_class: Mapped["WeightClass"] = relationship(back_populates="subclasses")


class WeightClassTemplateInspectionItem(Base):
    """The template-level counterpart to InspectionItemDefinition below (same shape) - the
    reusable checklist an EO sets up once per weight class template; InspectionItemDefinition
    rows for an actual event are cloned from these at setup time, same pattern as
    WeightClassSubclass/WeightClassTemplateSubclass above."""

    __tablename__ = "weight_class_template_inspection_items"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    template_id: Mapped[str] = mapped_column(ForeignKey("weight_class_templates.id"))
    key: Mapped[str] = mapped_column(String)
    label: Mapped[str] = mapped_column(String)
    requires_measurement: Mapped[bool] = mapped_column(default=False)
    max_value: Mapped[float | None] = mapped_column(nullable=True)
    position: Mapped[int] = mapped_column(default=0)

    template: Mapped["WeightClassTemplate"] = relationship(back_populates="inspection_items")


class Arena(Base):
    __tablename__ = "arenas"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    league_id: Mapped[str] = mapped_column(ForeignKey("leagues.id"))
    name: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(default="active")  # active|retired
    obstacle_control_mode: Mapped[str] = mapped_column(default="manual")
    # manual|automatic - whether THIS arena's physical obstacles (pit, screws, etc, see a
    # ruleset's match phases below) are flipped by a referee watching the phase countdown, or by
    # hardware (USB RC servo controllers via WebUSB/WebSerial - not implemented yet, see
    # docs/ARCHITECTURE.md #17) reacting to phase boundaries on its own.

    league: Mapped["League"] = relationship(back_populates="arenas")
    partitions: Mapped[list["ArenaPartition"]] = relationship(back_populates="arena", order_by="ArenaPartition.position")


class ArenaPartition(Base):
    """A physical subdivision of one arena (e.g. two pens sharing the same enclosure) that can
    each hold their own loaded-in match, but fight under one shared match clock - see
    docs/ARCHITECTURE.md #18. Most arenas have none of these; the referee console only shows
    partition-switching buttons once an arena has more than one."""

    __tablename__ = "arena_partitions"
    __table_args__ = (UniqueConstraint("arena_id", "position", name="uq_arena_partition_position"),)

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    arena_id: Mapped[str] = mapped_column(ForeignKey("arenas.id"))
    name: Mapped[str] = mapped_column(String)
    position: Mapped[int] = mapped_column(default=0)

    arena: Mapped["Arena"] = relationship(back_populates="partitions")


class EventSession(Base):
    """A real, ticketed time-block. Named EventSession to avoid clashing with the DB session."""

    __tablename__ = "event_sessions"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"))
    name: Mapped[str] = mapped_column(String)
    starts_at: Mapped[datetime] = mapped_column()
    ends_at: Mapped[datetime] = mapped_column()

    event: Mapped["Event"] = relationship(back_populates="sessions")


class Ruleset(Base):
    """Reusable, named ruleset template. Config holds end-conditions/timers/decision-mode/crowd-vote flags."""

    __tablename__ = "rulesets"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    league_id: Mapped[str] = mapped_column(ForeignKey("leagues.id"))
    name: Mapped[str] = mapped_column(String)
    config: Mapped[dict] = mapped_column(JSON, default=dict)

    league: Mapped["League"] = relationship(back_populates="rulesets")


class Stage(Base):
    __tablename__ = "stages"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    weight_class_id: Mapped[str] = mapped_column(ForeignKey("weight_classes.id"))
    ruleset_id: Mapped[str] = mapped_column(ForeignKey("rulesets.id"))
    name: Mapped[str] = mapped_column(String)
    format: Mapped[str] = mapped_column(String)  # round_robin|grouped_round_robin|single_elimination|double_elimination|swiss
    format_config: Mapped[dict] = mapped_column(JSON, default=dict)
    participants_per_match: Mapped[int] = mapped_column(default=2)  # supports 3/4-way + rumble later
    source_stage_id: Mapped[str | None] = mapped_column(ForeignKey("stages.id"), nullable=True)
    advancement_count: Mapped[int | None] = mapped_column(nullable=True)

    weight_class: Mapped["WeightClass"] = relationship(back_populates="stages")
    ruleset: Mapped["Ruleset"] = relationship()
    matches: Mapped[list["Match"]] = relationship(back_populates="stage")


class Entry(Base):
    """A Robot opting into a specific Event + WeightClass."""

    __tablename__ = "entries"
    __table_args__ = (UniqueConstraint("robot_id", "weight_class_id", name="uq_entry_robot_weightclass"),)

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    robot_id: Mapped[str] = mapped_column(ForeignKey("robots.id"))
    weight_class_id: Mapped[str] = mapped_column(ForeignKey("weight_classes.id"))
    status: Mapped[str] = mapped_column(default="waitlisted")  # waitlisted|confirmed|withdrawn

    robot: Mapped["Robot"] = relationship()
    weight_class: Mapped["WeightClass"] = relationship(back_populates="entries")


class Match(Base):
    __tablename__ = "matches"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    stage_id: Mapped[str] = mapped_column(ForeignKey("stages.id"))
    event_session_id: Mapped[str | None] = mapped_column(ForeignKey("event_sessions.id"), nullable=True)
    arena_id: Mapped[str | None] = mapped_column(ForeignKey("arenas.id"), nullable=True)
    partition_id: Mapped[str | None] = mapped_column(ForeignKey("arena_partitions.id"), nullable=True)
    # which of the arena's partitions (if any) this match is loaded into - None for an
    # unpartitioned arena, or for a match still sitting in the shared unassigned queue waiting
    # to be loaded into a specific partition (see docs/ARCHITECTURE.md #18)
    queue_position: Mapped[int] = mapped_column(default=0)
    round_label: Mapped[str | None] = mapped_column(String, nullable=True)  # e.g. "Round 2", "Quarter Final"
    match_type: Mapped[str] = mapped_column(default="standard")
    # standard|rumble - a rumble is an open call, not a scheduled roster: it has no
    # MatchParticipant rows at all, since which robots actually turn up and get loaded in ad-hoc
    # by their captains isn't something this app tracks. No per-robot readiness, no
    # KO/release/tap-out/referees'-decision once it's running - just rumble_readiness below (one
    # blanket Ready to Load/Loading In/Loaded In/Ready to Fight control for the whole cohort at
    # once, see match_state.set_all_readiness) and, once started, the shared timer,
    # pause/resume, cancel, and the phase bar.
    rumble_readiness: Mapped[str | None] = mapped_column(String, nullable=True)
    # ready_to_load|loading_in|loaded_in|ready_to_fight - only meaningful for match_type="rumble"
    # (None for a standard match); see match_type's docstring above.
    state: Mapped[str] = mapped_column(default="scheduled")
    # scheduled|loading|countdown|active|paused|awaiting_decision|complete
    pause_reason: Mapped[str | None] = mapped_column(String, nullable=True)  # unstick|safety_inspection
    clock_seconds_remaining: Mapped[int | None] = mapped_column(nullable=True)
    clock_started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    # the pre-match "3,2,1,fight" beat - the only countdown that still runs on wall-clock time,
    # since it happens before the match clock exists at all (see app.services.match_state)
    active_countdown_kind: Mapped[str | None] = mapped_column(String, nullable=True)
    active_countdown_started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    active_countdown_seconds: Mapped[int | None] = mapped_column(nullable=True)
    # the KO countdown is driven off the match clock's own elapsed time (not wall-clock), so
    # pausing the match freezes it and resuming continues it from where it was - see
    # match_state.match_elapsed_seconds. None means no KO countdown is currently running.
    ko_countdown_started_at_elapsed: Mapped[float | None] = mapped_column(nullable=True)
    ruleset_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    decided_by: Mapped[str | None] = mapped_column(String, nullable=True)
    # knockout|double_knockout|forfeit|tap_out|referees_decision
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    # set when state -> complete; lets the arena page find "the last match" reliably (queue
    # position reflects scheduled order, not completion order, once matches get reordered)

    stage: Mapped["Stage"] = relationship(back_populates="matches")
    participants: Mapped[list["MatchParticipant"]] = relationship(back_populates="match", order_by="MatchParticipant.slot")
    # ordered by slot (not insertion order) so a robot's position - e.g. in the KO countdown
    # toggle buttons - stays stable across reloads instead of shuffling on every request
    events: Mapped[list["MatchEvent"]] = relationship(back_populates="match")


class MatchParticipant(Base):
    """One robot's slot in a match. A join table (not robot_a/robot_b columns) so matches can
    have 2, 3, 4+ participants (rumbles) without a schema change."""

    __tablename__ = "match_participants"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    match_id: Mapped[str] = mapped_column(ForeignKey("matches.id"))
    robot_id: Mapped[str] = mapped_column(ForeignKey("robots.id"))
    slot: Mapped[int] = mapped_column(default=0)
    result: Mapped[str] = mapped_column(default="unknown")  # unknown|win|loss|tie|eliminated
    placement: Mapped[int | None] = mapped_column(nullable=True)  # 1st, 2nd... for rumbles/multi-way
    eliminated_at: Mapped[datetime | None] = mapped_column(nullable=True)
    elimination_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    being_counted: Mapped[bool] = mapped_column(default=False)
    # toggled live by the referee during an active KO countdown - which robot(s) are currently
    # being counted out. Not persistent result data - reset once the countdown resolves.
    release_timer_started_at_elapsed: Mapped[float | None] = mapped_column(nullable=True)
    # each robot's release timer runs independently (unlike the KO countdown, which is one
    # shared match-level clock) - None means not counting; once started it counts down and
    # holds at 0 rather than disappearing, until the referee resets it with another click. Like
    # the KO countdown, this is a match-elapsed-seconds value (see match_state.match_elapsed_seconds)
    # so pausing the match freezes it in place.
    readiness: Mapped[str] = mapped_column(default="unknown")
    # dns|unknown|ready_to_load|loading_in|loaded_in|ready_to_fight - a robot's progress toward
    # actually fighting. The team captain can only toggle unknown<->ready_to_load (their own
    # confirmation); a referee can do that too, or advance/cycle through the rest, or mark dns
    # independently (see app.services.match_state). Start Match Timer only appears once every
    # participant is ready_to_fight; Forfeit appears once all-but-one (or all) are dns.

    match: Mapped["Match"] = relationship(back_populates="participants")
    robot: Mapped["Robot"] = relationship()


class MatchEvent(Base):
    """Timestamped audit log entry. Match-level (pause, countdown) or per-robot (tap_out, KO)."""

    __tablename__ = "match_events"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    match_id: Mapped[str] = mapped_column(ForeignKey("matches.id"))
    robot_id: Mapped[str | None] = mapped_column(ForeignKey("robots.id"), nullable=True)
    event_type: Mapped[str] = mapped_column(String)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    match: Mapped["Match"] = relationship(back_populates="events")


class InspectionItemDefinition(Base):
    __tablename__ = "inspection_item_definitions"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    weight_class_id: Mapped[str] = mapped_column(ForeignKey("weight_classes.id"))
    key: Mapped[str] = mapped_column(String)  # weapon_locks|battery_safety|rc_failsafe|power_light|no_wedges|max_weapon_rpm
    label: Mapped[str] = mapped_column(String)
    requires_measurement: Mapped[bool] = mapped_column(default=False)
    max_value: Mapped[float | None] = mapped_column(nullable=True)  # e.g. max RPM
    position: Mapped[int] = mapped_column(default=0)
    # Preserves the order an EO entered these in on the template (WeightClassTemplateInspectionItem
    # - rows here are cloned from there at setup time) - the scrutineering table would otherwise
    # fall back to whatever order the DB happens to return, which isn't guaranteed to match.


class RobotEventInspectionStatus(Base):
    __tablename__ = "robot_event_inspection_status"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    robot_id: Mapped[str] = mapped_column(ForeignKey("robots.id"))
    item_id: Mapped[str] = mapped_column(ForeignKey("inspection_item_definitions.id"))
    status: Mapped[str] = mapped_column(default="not_checked")  # not_checked|passed|failed
    measured_value: Mapped[float | None] = mapped_column(nullable=True)
    checked_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(nullable=True)


class RobotEventWeighIn(Base):
    __tablename__ = "robot_event_weigh_ins"

    id: Mapped[str] = mapped_column(String(6), primary_key=True, default=short_id)
    robot_id: Mapped[str] = mapped_column(ForeignKey("robots.id"))
    weight_class_id: Mapped[str] = mapped_column(ForeignKey("weight_classes.id"))
    measured_weight_g: Mapped[float | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(default="pending")  # pending|compliant|overweight
    checked_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(nullable=True)
