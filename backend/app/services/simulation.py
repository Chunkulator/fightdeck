"""
Simulates a designed stage sequence (see app.services.stage_progression) using synthetic
entrants - never touches real Entry/Robot/Team rows. Per docs/ARCHITECTURE.md #7 ("output
renders to a scratch/preview view, nothing persisted"), all state travels as one JSON blob in a
hidden form field between requests (see SimState.to_json/from_json) rather than any DB table -
the dispatcher (stage_progression.compute_stage_progress) always recomputes everything from that
raw fact list from scratch, so there's exactly one source of truth and nothing server-side to
keep in sync.
"""
import json
import random
from dataclasses import dataclass, field

from app.models import Stage
from app.services.matchmaking import _next_power_of_two
from app.services.stage_progression import StageProgress, _distribute_evenly, compute_stage_progress
from app.services.standings import GroupStandings, MatchResult, StandingsRow, ThreeWayMatchResult, TieBreakInfo, derive_advancement

# Fixed flavor list so a simulation run has readable names instead of "Entrant 1".."Entrant 20" -
# never persisted, never touches Team/Robot/Entry.
SYNTHETIC_ENTRANT_NAMES = [
    "Ironclad", "Voltspike", "Grimwheel", "Ashfang", "Bolt Runner", "Shattergear",
    "Wrecking Ball", "Static Fury", "Copper Crush", "Night Terror", "Steel Wasp",
    "Rubble Rouser", "Tazerbite", "Doom Wheel", "Ember Claw", "Kilowatt", "Torque Fiend",
    "Scrap Titan", "Widow's Bite", "Last Stand",
]


def generate_synthetic_entrants(count: int = 20) -> list[str]:
    names = list(SYNTHETIC_ENTRANT_NAMES[:count])
    if count > len(SYNTHETIC_ENTRANT_NAMES):
        names += [f"Entrant {i + 1}" for i in range(len(SYNTHETIC_ENTRANT_NAMES), count)]
    return names


# Groups the 20 fixed synthetic robots into teams (a mix of solo and multi-robot entries, like a
# real league's roster) and gives each team a home city, several sharing one - purely so a
# grouped_round_robin simulation has real team/city data to exercise matchmaking.assign_groups's
# avoidance rules against. Never touches the real Team model. (team_name, city, member names).
SYNTHETIC_TEAMS: list[tuple[str, str, list[str]]] = [
    ("Fracture Point Robotics", "Sydney", ["Ironclad", "Voltspike"]),
    ("Ironfield Dynamics", "Sydney", ["Grimwheel"]),
    ("Nightshade Creations", "Melbourne", ["Ashfang"]),
    ("Glitch Robotics", "Melbourne", ["Bolt Runner", "Shattergear"]),
    ("Ursidae Labs", "Brisbane", ["Wrecking Ball"]),
    ("Amped Robotics", "Brisbane", ["Static Fury", "Copper Crush"]),
    ("Obsidian Forge", "Perth", ["Night Terror"]),
    ("Dustbowl Dynamics", "Perth", ["Steel Wasp"]),
    ("Magnetar Robotics", "Adelaide", ["Rubble Rouser", "Tazerbite"]),
    ("Hivemind Creations", "Adelaide", ["Doom Wheel"]),
    ("Roman Ruin Robotics", "Canberra", ["Ember Claw"]),
    ("Foundry Forty Robotics", "Canberra", ["Kilowatt", "Torque Fiend"]),
    ("Stormfront Engineering", "Hobart", ["Scrap Titan"]),
    ("Thornwood Robotics", "Hobart", ["Widow's Bite", "Last Stand"]),
]

SYNTHETIC_TEAM_OF: dict[str, str] = {}
SYNTHETIC_CITY_OF: dict[str, str] = {}
for _team_name, _city, _members in SYNTHETIC_TEAMS:
    for _name in _members:
        SYNTHETIC_TEAM_OF[_name] = _team_name
        SYNTHETIC_CITY_OF[_name] = _city


@dataclass
class SimState:
    entrant_ids: list[str]
    stage_index: int = 0  # unused by build_simulation_view (which derives position itself) - kept only as a display hint for "which stage did I last look at"
    results_by_stage: list[list[dict]] = field(default_factory=list)
    # once a round-robin stage's advancement hits a tie at the cutoff, the admin's manual pick of
    # which tied entrants advance is recorded here (str(stage_index) -> chosen entrant_ids) so
    # re-computation doesn't re-ask once resolved
    tie_break_choices: dict[str, list[str]] = field(default_factory=dict)
    # the highest stage index whose completion the admin has explicitly clicked past (see
    # SimulationView.stage_complete) - without this, a stage finishing (whether by the last manual
    # pick or an auto-play call) would immediately compute and show the NEXT stage's advancement
    # in the same render, so its own final standings would never actually get shown on their own
    confirmed_through: int = -1
    # group_playoff's 3-way tiebreak matches - kept in their own parallel list rather than mixed
    # into results_by_stage since they're a different shape (3 participants, not 2)
    three_way_results_by_stage: list[list[dict]] = field(default_factory=list)
    # rumble stages a confirm-it-happened step has been clicked for - no winner, just a stage
    # index marker (a rumble has no result to record, unlike every other format here)
    rumble_played_stages: list[int] = field(default_factory=list)
    # mirrors confirmed_through, one step later: the highest stage index whose grouped_round_robin/
    # group_playoff QUALIFIERS list (see SimulationView.qualifiers_pending) has been explicitly
    # clicked past. Kept separate from confirmed_through because a group cutoff often lands on a
    # tie - resolving that tie already recomputes straight through to the next stage's own
    # progress in the same call, so without its own gate here the qualifiers list would never
    # actually get shown whenever a tie needed resolving (the common case, not an edge case).
    qualifiers_confirmed_through: int = -1

    def to_json(self) -> str:
        return json.dumps({
            "entrant_ids": self.entrant_ids,
            "stage_index": self.stage_index,
            "results_by_stage": self.results_by_stage,
            "tie_break_choices": self.tie_break_choices,
            "confirmed_through": self.confirmed_through,
            "three_way_results_by_stage": self.three_way_results_by_stage,
            "rumble_played_stages": self.rumble_played_stages,
            "qualifiers_confirmed_through": self.qualifiers_confirmed_through,
        })

    @staticmethod
    def from_json(raw: str) -> "SimState":
        data = json.loads(raw)
        return SimState(
            entrant_ids=data["entrant_ids"],
            stage_index=data.get("stage_index", 0),
            results_by_stage=data.get("results_by_stage", []),
            tie_break_choices=data.get("tie_break_choices", {}),
            confirmed_through=data.get("confirmed_through", -1),
            three_way_results_by_stage=data.get("three_way_results_by_stage", []),
            rumble_played_stages=data.get("rumble_played_stages", []),
            qualifiers_confirmed_through=data.get("qualifiers_confirmed_through", -1),
        )

    def results_for_stage(self, stage_index: int) -> list[MatchResult]:
        if stage_index >= len(self.results_by_stage):
            return []
        return [MatchResult(**r) for r in self.results_by_stage[stage_index]]

    def record_result(self, stage_index: int, entrant_a: str, entrant_b: str, winner: str, round_label: str) -> None:
        while len(self.results_by_stage) <= stage_index:
            self.results_by_stage.append([])
        self.results_by_stage[stage_index].append(
            {"entrant_a": entrant_a, "entrant_b": entrant_b, "winner": winner, "round_label": round_label}
        )

    def three_way_results_for_stage(self, stage_index: int) -> list[ThreeWayMatchResult]:
        if stage_index >= len(self.three_way_results_by_stage):
            return []
        return [
            ThreeWayMatchResult(participants=tuple(r["participants"]), winner=r["winner"], round_label=r["round_label"])
            for r in self.three_way_results_by_stage[stage_index]
        ]

    def record_three_way_result(self, stage_index: int, participants: tuple[str, str, str], winner: str, round_label: str) -> None:
        while len(self.three_way_results_by_stage) <= stage_index:
            self.three_way_results_by_stage.append([])
        self.three_way_results_by_stage[stage_index].append(
            {"participants": list(participants), "winner": winner, "round_label": round_label}
        )

    def is_rumble_played(self, stage_index: int) -> bool:
        return stage_index in self.rumble_played_stages

    def mark_rumble_played(self, stage_index: int) -> None:
        if stage_index not in self.rumble_played_stages:
            self.rumble_played_stages.append(stage_index)


@dataclass
class Qualifier:
    """One entrant advancing out of a grouped_round_robin/group_playoff stage, with the group
    they qualified from attached - standings.StandingsRow itself has no notion of "group" (a
    group only exists as a stage-level grouping, not a property of the entrant), so this pairs
    the two only where the UI needs to show which group a qualifier came from."""

    row: StandingsRow
    group_label: str


def _count_first_round_collisions(seeds: list["Qualifier | None"]) -> int:
    """How many of the next stage's first-round pairs (seed i vs seed bracket_size-1-i, per
    matchmaking.generate_single_elimination_round1) would put two qualifiers from the same source
    group against each other. A bye slot (None) never collides with anything."""
    bracket_size = len(seeds)
    return sum(
        1
        for i in range(bracket_size // 2)
        if seeds[i] is not None
        and seeds[bracket_size - 1 - i] is not None
        and seeds[i].group_label == seeds[bracket_size - 1 - i].group_label
    )


def _avoid_same_group_first_round(qualifiers: list["Qualifier"]) -> list["Qualifier"]:
    """Greedy local-swap pass over the seed order _seed_group_qualifiers just produced: seed i
    meets seed bracket_size-1-i in the very first round of the next single_elimination stage, so
    two qualifiers who already share a group getting drawn against each other immediately isn't a
    useful re-run of a match their own group already settled. Only ever swaps entrants tied on
    identical (points, wins) - swapping across different pointscores would corrupt the ranking
    itself, so this can only reorder within the "no correct answer anyway" band the sort already
    left ambiguous.

    Repeatedly looks for any single swap, within one tie block, that strictly reduces the total
    collision count, and applies it - since each accepted swap strictly lowers a count bounded
    below by zero, this always terminates. Not always solvable (e.g. one group supplies more than
    half of a tied block): whatever collisions remain once no improving swap exists are simply
    unavoidable, and are left in place rather than churning forever chasing zero."""
    n = len(qualifiers)
    bracket_size = _next_power_of_two(n)
    seeds: list[Qualifier | None] = list(qualifiers) + [None] * (bracket_size - n)

    while _count_first_round_collisions(seeds) > 0:
        best = _count_first_round_collisions(seeds)
        improved = False
        for i in range(bracket_size // 2):
            a, b = seeds[i], seeds[bracket_size - 1 - i]
            if a is None or b is None or a.group_label != b.group_label:
                continue
            for side in (i, bracket_size - 1 - i):
                own = seeds[side]
                candidates = [
                    j
                    for j, other in enumerate(seeds)
                    if j != side and other is not None and (other.row.points, other.row.wins) == (own.row.points, own.row.wins)
                ]
                for j in candidates:
                    seeds[side], seeds[j] = seeds[j], seeds[side]
                    after = _count_first_round_collisions(seeds)
                    if after < best:
                        improved = True
                        break
                    seeds[side], seeds[j] = seeds[j], seeds[side]  # no improvement - revert
                if improved:
                    break
            if improved:
                break
        if not improved:
            break  # remaining collisions are unavoidable given the tie structure

    return [q for q in seeds if q is not None]


def _seed_group_qualifiers(
    groups: list[GroupStandings], count: int, tie_break_choices: dict[str, list[str]], key_prefix: str
) -> tuple[list[Qualifier] | None, TieBreakInfo | None, str | None]:
    """Pulls each group's own top `group_count` finishers (per _distribute_evenly), then re-ranks
    ALL of them together by overall pointscore (points, then wins, then entrant_id - the same
    tiebreak order _rank_by_points already uses within one group) rather than leaving them in
    group-then-rank order. This is what makes the *next* stage's seeding correct: a following
    single_elimination stage always pairs its Round 1 positionally (seed 1 vs seed N, seed 2 vs
    seed N-1, ...) via matchmaking.generate_single_elimination_round1 - that pairing is only
    actually "seed 1 vs seed 8" if the entrant list handed to it is genuinely ordered by overall
    seed, not by "Group A's picks, then Group B's picks, ...".

    Returns (None, tie_break, tie_break_key) if any group's own cutoff is still tied and
    unresolved - the caller decides what to do (block advancement, or just skip showing a
    preview) rather than this function guessing which case it's being used for."""
    per_group_counts = _distribute_evenly(count, len(groups))
    qualifiers: list[Qualifier] = []
    for group, group_count in zip(groups, per_group_counts):
        key = f"{key_prefix}:{group.group_label}"
        chosen = tie_break_choices.get(key)
        advancement = derive_advancement(group.standings, group_count)
        if advancement.tie_break and not chosen:
            advancement.tie_break.group_label = group.group_label
            return None, advancement.tie_break, key
        rows_by_id = {row.entrant_id: row for row in group.standings}
        qualifiers += [
            Qualifier(row=rows_by_id[entrant_id], group_label=group.group_label)
            for entrant_id in advancement.ranked_entrant_ids + (chosen or [])
        ]
    qualifiers.sort(key=lambda q: (-q.row.points, -q.row.wins, q.row.entrant_id))
    qualifiers = _avoid_same_group_first_round(qualifiers)
    return qualifiers, None, None


@dataclass
class SimulationView:
    stage_index: int  # the stage currently needing attention, or len(stages) if the whole sequence is done
    entrant_ids: list[str] | None  # that stage's entrant field - None once the whole sequence is done
    progress: StageProgress | None  # that stage's progress - None once the whole sequence is done
    tie_break: TieBreakInfo | None  # set instead of progress when blocked on an advancement tie feeding this stage
    tie_break_key: str | None = None  # sim_state.tie_break_choices key that resolves `tie_break` - callers never need to know the per-format key scheme
    final_standings: StageProgress | None = None  # the last stage's completed StageProgress, so the "sequence finished" view can still show where everyone placed
    stage_complete: StageProgress | None = None  # this (non-final) stage's own completed StageProgress, shown on its own until the admin clicks "Continue" - see SimState.confirmed_through
    qualifiers_pending: list[Qualifier] | None = None  # grouped_round_robin/group_playoff only: who's advancing into the next stage, re-ranked by OVERALL pointscore across every group (not group-then-rank order) and locally reordered within pointscore ties to avoid a same-group first-round pairing (see _avoid_same_group_first_round) - its own confirmation step after stage_complete and any tie-break, shown until the admin clicks its own "Continue" - see SimState.qualifiers_confirmed_through


def build_simulation_view(sim_state: SimState, stages: list[Stage]) -> SimulationView:
    """Walks the stage sequence from the start, threading each stage's advancement into the
    next, and stops at the first stage that still needs something from the admin: match results
    to decide, a tied advancement cutoff to resolve, or (new) a just-finished stage whose own
    final standings haven't been shown yet. Recomputes everything from sim_state's raw results
    every call - see module docstring."""
    entrants = list(sim_state.entrant_ids)
    source_groups: list[GroupStandings] | None = None  # set when the previous stage was grouped_round_robin/group_playoff, consumed by a following group_playoff stage
    for i, stage in enumerate(stages):
        results = sim_state.results_for_stage(i)
        if stage.format == "group_playoff":
            # group_playoff never has its own meaningful "Advances in" - it passes every entrant
            # through unchanged, so the N it resolves ties for is whatever the REAL next stage
            # actually needs. Deriving this automatically (rather than making the admin duplicate
            # the same number on both stages) avoids exactly the footgun that caused ties beyond
            # the real cutoff (e.g. rank 4 when only the top 2 matter) to get "resolved" anyway -
            # a blank/forgotten field on the group_playoff stage itself used to silently fall back
            # to "everyone", not the next stage's actual target.
            target_n = stages[i + 1].advancement_count if i + 1 < len(stages) else None
        else:
            target_n = stage.advancement_count
        progress = compute_stage_progress(
            stage.format, stage.format_config, entrants, results,
            team_of=SYNTHETIC_TEAM_OF, city_of=SYNTHETIC_CITY_OF,
            three_way_results=sim_state.three_way_results_for_stage(i),
            source_groups=source_groups if stage.format == "group_playoff" else None,
            own_advancement_count=target_n,
            rumble_played=sim_state.is_rumble_played(i),
        )
        if not progress.is_complete:
            return SimulationView(stage_index=i, entrant_ids=entrants, progress=progress, tie_break=None)

        if i + 1 >= len(stages):
            return SimulationView(stage_index=i + 1, entrant_ids=None, progress=None, tie_break=None, final_standings=progress)

        next_stage = stages[i + 1]
        count = next_stage.advancement_count or len(entrants)

        if i > sim_state.confirmed_through:
            # this stage just finished (whether by the last manual pick or an auto-play call) -
            # show its own final standings/bracket/groups on their own and wait for an explicit
            # "Continue" before computing (and possibly asking a tie-break about) the next stage's
            # advancement, so the admin always gets to see how a stage actually finished
            return SimulationView(stage_index=i, entrant_ids=entrants, progress=None, tie_break=None, stage_complete=progress)

        if next_stage.format == "group_playoff":
            # group_playoff needs the WHOLE field plus this stage's own finished groups to know
            # who's tied - it does its own advancement-cutoff/tie-break work internally, so this
            # stage's own advancement_count-driven reduction is skipped entirely for this handoff
            source_groups = progress.groups
        elif stage.format in ("grouped_round_robin", "group_playoff"):
            source_groups = None
            qualifiers, tie_break, tie_break_key = _seed_group_qualifiers(progress.groups, count, sim_state.tie_break_choices, str(i))
            if tie_break:
                return SimulationView(stage_index=i, entrant_ids=entrants, progress=None, tie_break=tie_break, tie_break_key=tie_break_key)
            if i > sim_state.qualifiers_confirmed_through:
                # every group's cutoff is resolved (no tie left) - show who's actually advancing,
                # re-ranked by overall pointscore across every group, and wait for its own
                # "Continue" before moving on. This is a separate gate from confirmed_through
                # above: a tie at the cutoff (the common case, not an edge case) means this point
                # is only reached on a LATER call after "Resolve tie" - without its own gate here,
                # that same call would recompute straight through into the next stage's own
                # progress and this list would never actually get shown.
                return SimulationView(stage_index=i, entrant_ids=entrants, progress=None, tie_break=None, qualifiers_pending=qualifiers)
            entrants = [q.row.entrant_id for q in qualifiers]
        elif stage.format in ("round_robin", "swiss"):
            source_groups = None
            key = str(i)
            chosen = sim_state.tie_break_choices.get(key)
            advancement = derive_advancement(progress.standings, count)
            if advancement.tie_break and not chosen:
                return SimulationView(stage_index=i, entrant_ids=entrants, progress=None, tie_break=advancement.tie_break, tie_break_key=key)
            entrants = advancement.ranked_entrant_ids + (chosen or [])
        elif stage.format == "rumble":
            # no winner, nothing eliminated - whoever was already in the running before the
            # rumble carries forward unchanged (rare in practice, since a rumble is meant to be
            # the last, festival-style stage of an event rather than something later stages
            # advance from - but nothing here assumes it must be last)
            source_groups = None
        else:
            # elimination-stage advancement is always just "the stage's outright winner(s)" -
            # unambiguous by construction, no tie-break possible (see the plan's rationale)
            source_groups = None
            entrants = [row.entrant_id for row in progress.standings[:count]]

    return SimulationView(stage_index=len(stages), entrant_ids=None, progress=None, tie_break=None)


def auto_play_current_stage(sim_state: SimState, stages: list[Stage]) -> None:
    """Randomly picks a winner for every remaining match in whichever stage
    build_simulation_view says still needs attention, looping until that stage completes or a
    tie-break needs the admin's input - never crosses into a later stage or resolves a tie-break
    automatically, since that's always the admin's call by design.

    Pins the stage index it started on: once a stage's own matches are all decided,
    build_simulation_view immediately reports the *next* stage's progress (assuming there's no
    tie blocking advancement into it) - without checking that the stage index hasn't moved on,
    this would just keep going and auto-play every remaining stage in one call instead of only
    the one the admin actually clicked "auto-play" for. Also plays any pending 3-way matches
    (group_playoff only) and confirms a pending rumble - a stage isn't done just because
    next_matches is empty if it's still waiting on either of those."""
    view = build_simulation_view(sim_state, stages)
    target_stage_index = view.stage_index

    def _has_pending(v):
        return v.progress is not None and (v.progress.next_matches or v.progress.three_way_matches or v.progress.rumble_pending)

    while view.stage_index == target_stage_index and _has_pending(view):
        for entrant_a, entrant_b, round_label, _rest_a, _rest_b in view.progress.next_matches:
            winner = random.choice([entrant_a, entrant_b])
            sim_state.record_result(view.stage_index, entrant_a, entrant_b, winner, round_label)
        for entrant_a, entrant_b, entrant_c, round_label in view.progress.three_way_matches or []:
            winner = random.choice([entrant_a, entrant_b, entrant_c])
            sim_state.record_three_way_result(view.stage_index, (entrant_a, entrant_b, entrant_c), winner, round_label)
        if view.progress.rumble_pending:
            sim_state.mark_rumble_played(view.stage_index)
        view = build_simulation_view(sim_state, stages)
