"""
Simulates a designed stage sequence (see app.services.stage_progression) using synthetic
entrants - never touches real Entry/Robot/Team rows. Per docs/ARCHITECTURE.md #7 ("output
renders to a scratch/preview view, nothing persisted"), all state travels as one JSON blob in a
hidden form field between requests (see SimState.to_json/from_json) rather than any DB table -
the dispatcher (stage_progression.compute_stage_progress) always recomputes everything from that
raw fact list from scratch, so there's exactly one source of truth and nothing server-side to
keep in sync.
"""
import itertools
import json
import random
from dataclasses import dataclass, field

from app.models import Stage
from app.services.matchmaking import _next_power_of_two
from app.services.skill_rating import SkillRating, compute_plackett_luce_ratings
from app.services.stage_progression import StageProgress, _distribute_evenly, _rematch_cost, compute_stage_progress
from app.services.standings import GroupStandings, MatchResult, StandingsRow, TieBreakInfo, derive_advancement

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


# Paired 1:1 by list position with SYNTHETIC_ENTRANT_NAMES above, purely so the EO's own
# competition-design simulation's match tiles (weight_class_simulate.html) can show a photo the
# same way the referee's own match tiles do (see app.core.templating's static_url for the same
# "expose a python helper as a Jinja global" pattern this follows). These are the real demo
# league's own seed-robot photos (app.services.demo._slugify's app/static/demo_assets/robots/
# *.png - a fixed, already-shipped set of 20), reused here purely as decoration - there's no claim
# the robot in the photo is actually named "Ironclad" etc, and nothing here reads or writes real
# Robot/Entry rows. Listed alphabetically by filename (arbitrary - the specific pairing doesn't
# matter, only that it's stable across a simulation run).
SYNTHETIC_ENTRANT_PHOTO_SLUGS = [
    "ashfall", "bramblebite", "chromewing", "clawdius", "clockwork_fury", "copperhead",
    "ferrofluid", "grim_paws", "mudslinger", "nightcrawler", "petrichor", "rickshaw_ruin",
    "riftblade", "sable_fang", "slagheap", "static_cling", "thresher", "tumbleweed",
    "voltcatcher", "waspsting",
]


def synthetic_entrant_photo_url(entrant_id: str) -> str | None:
    """None for an entrant beyond the fixed 20 (the "Entrant N" overflow names
    generate_synthetic_entrants falls back to for a field bigger than SYNTHETIC_ENTRANT_NAMES)."""
    try:
        index = SYNTHETIC_ENTRANT_NAMES.index(entrant_id)
    except ValueError:
        return None
    return f"/static/demo_assets/robots/{SYNTHETIC_ENTRANT_PHOTO_SLUGS[index]}.png"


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
            rumble_played_stages=data.get("rumble_played_stages", []),
            qualifiers_confirmed_through=data.get("qualifiers_confirmed_through", -1),
        )

    def results_for_stage(self, stage_index: int) -> list[MatchResult]:
        if stage_index >= len(self.results_by_stage):
            return []
        return [MatchResult(participants=tuple(r["participants"]), winner=r["winner"], round_label=r["round_label"]) for r in self.results_by_stage[stage_index]]

    def record_result(self, stage_index: int, participants: tuple[str, ...], winner: str | None, round_label: str) -> None:
        # winner=None records a TIE - round_robin/grouped_round_robin/swiss with
        # format_config["allow_ties"] only (see MatchResult's own docstring) - never called with
        # None for any other format, so nothing downstream needs to special-case it beyond what
        # standings.py/stage_progression._progress_swiss already do.
        while len(self.results_by_stage) <= stage_index:
            self.results_by_stage.append([])
        self.results_by_stage[stage_index].append(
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


def _collision_severity(a: "Qualifier", b: "Qualifier", matches_since_met: dict[frozenset, int]) -> tuple[int, int, int, float]:
    """How badly pairing `a` against `b` in the next stage's first round collides, as a 4-tier
    severity tuple - (same_team, same_city, same_source_group, rematch_cost) - compared
    lexicographically, so fixing a same-team collision always outranks fixing any number of
    same-city/group/rematch ones. Priority order (strongest avoidance first): same TEAM (real
    teams often share a pit crew or near-identical robots - the strongest "these two shouldn't
    meet yet" signal, avoided "to the greatest extent possible" per how this was specified);
    same CITY (regional rivals - a real but weaker signal than team); same SOURCE GROUP (which
    qualifying group they each came from - the original single-tier rule this generalizes);
    finally a graded rematch cost (see _rematch_cost) - the weakest signal, and the only one
    that isn't just a flat yes/no: never having met costs nothing, and among two candidate
    rematches the one further in the past (more matches since they last met) costs less, so it's
    preferred."""
    a_id, b_id = a.row.entrant_id, b.row.entrant_id
    same_team = SYNTHETIC_TEAM_OF.get(a_id) is not None and SYNTHETIC_TEAM_OF.get(a_id) == SYNTHETIC_TEAM_OF.get(b_id)
    same_city = SYNTHETIC_CITY_OF.get(a_id) is not None and SYNTHETIC_CITY_OF.get(a_id) == SYNTHETIC_CITY_OF.get(b_id)
    same_group = a.group_label == b.group_label
    rematch_cost = _rematch_cost(matches_since_met.get(frozenset({a_id, b_id})))
    return (int(same_team), int(same_city), int(same_group), rematch_cost)


def _total_collision_severity(seeds: list["Qualifier | None"], matches_since_met: dict[frozenset, int]) -> tuple[int, int, int, float]:
    """Sum of _collision_severity across every first-round pair (seed i vs seed
    bracket_size-1-i, per matchmaking.generate_single_elimination_round1), still compared
    lexicographically - so eliminating one same-team collision always beats eliminating any
    number of lower-tier ones. A bye slot (None) never collides with anything."""
    bracket_size = len(seeds)
    total = (0, 0, 0, 0.0)
    for i in range(bracket_size // 2):
        a, b = seeds[i], seeds[bracket_size - 1 - i]
        if a is not None and b is not None:
            sev = _collision_severity(a, b, matches_since_met)
            total = tuple(x + y for x, y in zip(total, sev))
    return total


def _avoid_collisions_first_round(
    qualifiers: list["Qualifier"], matches_since_met: dict[frozenset, int], skill_of: dict[str, float],
) -> list["Qualifier"]:
    """Greedy local-swap pass over the seed order _seed_group_qualifiers already produced and
    fixed - called separately by build_simulation_view, only when turning that seed list into the
    entrant order actually fed to the next stage, never to alter what's shown as each qualifier's
    own seed number. Seed i meets seed bracket_size-1-i in the very first round of whatever comes
    next, so a pairing that collides on team/city/source-group/rematch (see _collision_severity)
    isn't a useful way to open the stage. Only ever swaps entrants tied on identical (points,
    wins, skill) - swapping across different pointscores or skill would produce a next-round
    PAIRING that no longer matches the seed order it's supposed to be pairing, so this can only
    reorder within whatever "no correct answer anyway" band is left once both have already
    settled who's ahead of whom - vanishingly rare once skill is in the mix (two entrants need
    the literal same float, not just the same points/wins), but still checked properly rather
    than assumed away, since a genuine exact tie (e.g. neither has fought yet) is real and
    shouldn't lose this pass's own benefit.

    Repeatedly looks for any single swap, within one tie block, that strictly lowers the total
    collision severity tuple (lexicographic - see _total_collision_severity), and applies it -
    since each accepted swap strictly lowers a value bounded below by (0,0,0,0.0), this always
    terminates. Not always fully solvable (e.g. one team supplies more than half of a tied
    block): whatever collisions remain once no improving swap exists are simply unavoidable, and
    are left in place rather than churning forever chasing zero."""
    n = len(qualifiers)
    bracket_size = _next_power_of_two(n)
    seeds: list[Qualifier | None] = list(qualifiers) + [None] * (bracket_size - n)

    def _tie_key(q: "Qualifier") -> tuple[int, int, float]:
        return (q.row.points, q.row.wins, skill_of.get(q.row.entrant_id, 0.0))

    while _total_collision_severity(seeds, matches_since_met) > (0, 0, 0, 0.0):
        best = _total_collision_severity(seeds, matches_since_met)
        improved = False
        for i in range(bracket_size // 2):
            a, b = seeds[i], seeds[bracket_size - 1 - i]
            if a is None or b is None or _collision_severity(a, b, matches_since_met) == (0, 0, 0, 0.0):
                continue
            for side in (i, bracket_size - 1 - i):
                own = seeds[side]
                candidates = [
                    j
                    for j, other in enumerate(seeds)
                    if j != side and other is not None and _tie_key(other) == _tie_key(own)
                ]
                for j in candidates:
                    seeds[side], seeds[j] = seeds[j], seeds[side]
                    after = _total_collision_severity(seeds, matches_since_met)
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


def _matches_since_met(sim_state: SimState, upto_stage_index: int) -> dict[frozenset, int]:
    """For every pair of entrants who've already fought each other anywhere in the competition so
    far (stage 0 through upto_stage_index inclusive, both ordinary and 3-way tiebreak matches),
    how many OTHER matches have been played since the last time that pair met - 0 if their most
    recent meeting was literally the last match played so far, growing by 1 for every match
    played since. A pair absent from the returned dict has never met. Feeds _rematch_cost, the
    weakest tier _collision_severity checks, so seeding mildly prefers a longer-ago rematch over
    a more recent one when a stronger reason (team/city/source-group) doesn't already decide it.

    Every match anywhere in the competition counts toward the shared sequence, not just matches
    within one stage - a rematch just after crossing a stage boundary is exactly as "recent" as
    one within the same stage."""
    last_met_at: dict[frozenset, int] = {}
    total = 0
    for j in range(upto_stage_index + 1):
        for r in sim_state.results_for_stage(j):
            for pair in itertools.combinations(r.participants, 2):
                last_met_at[frozenset(pair)] = total
            total += 1
    return {pair: total - 1 - last_index for pair, last_index in last_met_at.items()}


def _seed_group_qualifiers(
    groups: list[GroupStandings], count: int, tie_break_choices: dict[str, list[str]], key_prefix: str,
    skill_ratings: dict[str, SkillRating],
) -> tuple[list[Qualifier] | None, TieBreakInfo | None, str | None]:
    """Pulls each group's own top `group_count` finishers (per _distribute_evenly), then re-ranks
    ALL of them together by overall pointscore (points, then wins, then EXPERIMENTAL Plackett-Luce
    skill - see skill_rating.py - then entrant_id as the final fully-deterministic fallback)
    rather than leaving them in group-then-rank order. This IS the seed - shown to the admin
    exactly as computed here, on the qualifiers screen, and never perturbed afterward by anything
    team/city/rematch-collision-related (see _avoid_collisions_first_round, deliberately NOT
    called from in here - that's a separate, later concern the caller applies only when turning
    this seed order into an actual next-round PAIRING, not to the seed order/number itself).
    This is what makes that later pairing correct in the first place, too: a following
    single_elimination stage always pairs its Round 1 positionally (seed 1 vs seed N, seed 2 vs
    seed N-1, ...) via matchmaking.generate_single_elimination_round1 - that pairing is only
    actually "seed 1 vs seed 8" if the entrant list it's fed is genuinely ordered by overall seed,
    not by "Group A's picks, then Group B's picks, ...". `groups` may be a single synthetic
    "Field" group wrapping a non-grouped stage's flat standings (see build_simulation_view) - with
    len(groups) == 1, _distribute_evenly just hands that one group the whole count, which is
    exactly "make sure position N is unambiguous" for a stage that was never grouped to begin
    with (a full round robin or Swiss feeding a cut stage).

    Skill is deliberately the SECOND-TO-LAST tiebreak, not the first: points and wins are real
    results, decided by actual matches this stage played - skill only ever steps in once those
    are exhausted, to make an otherwise-arbitrary (alphabetical) seed order within a genuine tie
    into an informed one instead. It still never decides WHO advances (that's `count`/points
    alone, resolved before this function ever sorts anything) or a group's own tied *cutoff*
    (advancement.tie_break, above, is still a human's call) - only which of two entrants who are
    already both through, and already tied on real results, seeds ahead of the other.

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
    skill_of = {entrant_id: rating.skill for entrant_id, rating in skill_ratings.items()}
    qualifiers.sort(key=lambda q: (-q.row.points, -q.row.wins, -skill_of.get(q.row.entrant_id, 0.0), q.row.entrant_id))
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
    qualifiers_pending: list[Qualifier] | None = None  # grouped_round_robin/group_playoff only: who's advancing into the next stage, re-ranked by OVERALL pointscore across every group (not group-then-rank order) and locally reordered within pointscore ties to avoid a team/city/source-group/rematch collision in the next stage's first round (see _avoid_collisions_first_round) - its own confirmation step after stage_complete and any tie-break, shown until the admin clicks its own "Continue" - see SimState.qualifiers_confirmed_through
    qualify_line_after: str | None = None  # flat standings only (round_robin/swiss/elimination): entrant_id the "N advance" line should render directly below - see _qualify_line_after
    group_qualify_line_after: dict[str, str] | None = None  # grouped standings only (grouped_round_robin/group_playoff): group_label -> entrant_id, same idea as qualify_line_after but per group
    # No skill_ratings field here (there used to be one) - EXPERIMENTAL Plackett-Luce skill (see
    # app.services.skill_rating) is computed inside build_simulation_view purely to feed
    # _reorder_by_skill (standings display order within a tied rank) and _seed_group_qualifiers
    # (the qualifier SEED order's own tiebreak), never surfaced to a template - nothing outside
    # build_simulation_view needs it, so it isn't threaded any further than that.


def _lookahead_advancement_count(stages: list[Stage], stage_index: int) -> int | None:
    """How many entrants will eventually advance OUT of stage `stage_index`, found by looking at
    whichever REAL stage after it actually applies a cut - skipping any group_playoff stage(s) in
    between, since those are pure pass-throughs that never reduce the field themselves (see
    build_simulation_view's own next_stage.format == "group_playoff" handling). None if there's
    no such stage (this is the last stage, or the immediately following real stage's own
    "Entrants" is blank, meaning it takes everyone unchanged too)."""
    j = stage_index + 1
    while j < len(stages) and stages[j].format == "group_playoff":
        j += 1
    return stages[j].advancement_count if j < len(stages) else None


def _qualify_line_after(rows: list[StandingsRow], qualify_count: int | None) -> str | None:
    """Which entrant_id a "N advance" qualification line should render directly below, in a
    `rows` table already sorted by rank - normally the entrant sitting at position
    `qualify_count`, but extended to the END of a tied cluster when that cluster straddles the
    cutoff (a tie at exactly the cutoff means position N itself isn't resolved yet - see
    stage_progression._progress_group_playoff's own "straddling cluster" logic), since everyone
    in that cluster still has a route through until it's resolved. None if there's nothing
    meaningful to show a line for (no count, or the count covers the whole table already)."""
    if not qualify_count or qualify_count <= 0 or qualify_count >= len(rows):
        return None
    cutoff_rank = rows[qualify_count - 1].rank
    last_index = qualify_count - 1
    while last_index + 1 < len(rows) and rows[last_index + 1].rank == cutoff_rank:
        last_index += 1
    return rows[last_index].entrant_id


def _qualify_line_info(progress: StageProgress, qualify_count: int | None) -> tuple[str | None, dict[str, str] | None]:
    """(qualify_line_after, group_qualify_line_after) for the given progress - whichever one
    applies depends on whether this stage's standings are flat (round_robin/swiss/elimination) or
    grouped (grouped_round_robin/group_playoff); the other is always None. qualify_count is split
    across groups the same way _distribute_evenly already splits real advancement counts
    elsewhere in this module, so the line always lines up with the actual per-group cutoff a
    following group_playoff (or the next real stage) would use."""
    if not qualify_count:
        return None, None
    if progress.groups is not None:
        counts = _distribute_evenly(qualify_count, len(progress.groups))
        lines = {}
        for group, n in zip(progress.groups, counts):
            after = _qualify_line_after(group.standings, n)
            if after is not None:
                lines[group.group_label] = after
        return None, (lines or None)
    return _qualify_line_after(progress.standings, qualify_count), None


def _reorder_by_skill(rows: list[StandingsRow], skill_ratings: dict[str, SkillRating]) -> list[StandingsRow]:
    """Same rows, same `rank` values (never touched here - rank is still decided purely by real
    results, exactly as before) - just reordered so that within each shared rank (a genuine tie -
    see StandingsRow.tied_with), whoever has the higher EXPERIMENTAL Plackett-Luce skill (see
    skill_rating.py) displays first, entrant_id breaking any further tie for full determinism.
    `rank` stays the PRIMARY sort key (this is a stable re-sort, not a reshuffle), so every
    downstream reader that assumes a standings list is globally rank-ordered - derive_advancement
    (re-sorts by rank internally anyway, so is unaffected either way), _qualify_line_after (finds
    a rank-N boundary and the end of its tied cluster by list position, which this preserves - it
    may end up anchored to a different entrant WITHIN that cluster, but any of them marks the same
    boundary equally well), _seed_group_qualifiers (re-sorts by its own points/wins/skill/
    entrant_id key regardless of input order) - keeps working unchanged. Purely a display
    convenience: a shared rank (e.g. "4 (tied)") is completely unaffected, only which order the
    tied rows print in below it."""
    if not skill_ratings:
        return rows
    skill_of = {entrant_id: rating.skill for entrant_id, rating in skill_ratings.items()}
    return sorted(rows, key=lambda r: (r.rank, -skill_of.get(r.entrant_id, 0.0), r.entrant_id))


def build_simulation_view(sim_state: SimState, stages: list[Stage]) -> SimulationView:
    """Walks the stage sequence from the start, threading each stage's advancement into the
    next, and stops at the first stage that still needs something from the admin: match results
    to decide, a tied advancement cutoff to resolve, or (new) a just-finished stage whose own
    final standings haven't been shown yet. Recomputes everything from sim_state's raw results
    every call - see module docstring."""
    entrants = list(sim_state.entrant_ids)
    source_groups: list[GroupStandings] | None = None  # set when the previous stage was grouped_round_robin/group_playoff, consumed by a following group_playoff stage
    results_so_far: list[MatchResult] = []
    for i, stage in enumerate(stages):
        results = sim_state.results_for_stage(i)
        results_so_far = results_so_far + results
        # EXPERIMENTAL (see SkillRating's own docstring and skill_rating.py's module docstring) -
        # refit every loop iteration, from results_so_far (stages 0..i only), NOT once upfront
        # from sim_state's entire result history regardless of loop position (the original,
        # buggy version). Feeds _reorder_by_skill (standings display order within a tied rank,
        # below) and _seed_group_qualifiers/_avoid_collisions_first_round (the qualifier seed
        # order's own tiebreak, and therefore which bracket position each entrant lands in) -
        # never surfaced on SimulationView itself, since nothing renders it directly.
        #
        # Computing this once upfront from EVERY stage's results meant a stage's own in-progress
        # results (Round 1 of a single_elimination Finals, say) fed back into the very skill
        # figure that had ALREADY decided who got seeded into that stage's bracket and against
        # whom, several loop iterations earlier - and since this whole function recomputes from
        # scratch on every call (see its own docstring), that feedback loop reshuffled an
        # already-decided bracket's pairings every time one of ITS OWN matches got recorded.
        # Confirmed live: playing a Finals-stage match, then reloading, showed a completely
        # different Round of 8 than the one that very match had just been recorded against, with
        # an entrant who'd already won a match reappearing in a fresh pairing as if unplayed.
        # Limiting the fit to results_so_far (only stages the loop has actually walked through by
        # this point in THIS iteration) breaks that cycle - a stage's own seeding can only ever
        # depend on skill as of the moment it was entered, never on anything decided within it
        # afterward, so replaying the same match history from scratch always reconstructs the
        # identical seeding for a given stage regardless of how much of ITS OWN or any LATER
        # stage has since been played - matching every other part of this module's own
        # stateless/pure-function contract (see e.g. generate_next_swiss_round's docstring).
        skill_ratings = compute_plackett_luce_ratings(sim_state.entrant_ids, results_so_far)
        # How many entrants eventually advance OUT of this stage - group_playoff never has its
        # own meaningful "Entrants" (it passes everyone through unchanged), so the N it resolves
        # ties for, and the N a "qualify" line on ITS OWN standings would show, is always
        # whatever the next REAL stage needs (skipping any further group_playoff pass-throughs -
        # see _lookahead_advancement_count). Deriving this automatically (rather than making the
        # admin duplicate the same number on both stages) avoids exactly the footgun that caused
        # ties beyond the real cutoff to get "resolved" anyway - a blank/forgotten field on the
        # group_playoff stage itself used to silently fall back to "everyone".
        qualify_count = _lookahead_advancement_count(stages, i)
        progress = compute_stage_progress(
            stage.format, stage.format_config, entrants, results,
            team_of=SYNTHETIC_TEAM_OF, city_of=SYNTHETIC_CITY_OF,
            source_groups=source_groups if stage.format == "group_playoff" else None,
            own_advancement_count=qualify_count if stage.format == "group_playoff" else None,
            rumble_played=sim_state.is_rumble_played(i),
        )
        # Display-order-only skill tiebreak (see _reorder_by_skill's own docstring for why this
        # is safe to do unconditionally, before anything else here reads progress.standings/
        # .groups) - applied right at the source so every consumer below (advancement, qualifier
        # seeding, the qualify-line marker, and whatever eventually renders) sees the same order.
        if progress.standings:
            progress.standings = _reorder_by_skill(progress.standings, skill_ratings)
        if progress.groups:
            for group in progress.groups:
                group.standings = _reorder_by_skill(group.standings, skill_ratings)
        if not progress.is_complete:
            qualify_line_after, group_qualify_line_after = _qualify_line_info(progress, qualify_count)
            return SimulationView(
                stage_index=i, entrant_ids=entrants, progress=progress, tie_break=None,
                qualify_line_after=qualify_line_after, group_qualify_line_after=group_qualify_line_after,
            )

        if i + 1 >= len(stages):
            return SimulationView(
                stage_index=i + 1, entrant_ids=None, progress=None, tie_break=None, final_standings=progress,
            )

        next_stage = stages[i + 1]
        count = next_stage.advancement_count or len(entrants)

        if i > sim_state.confirmed_through:
            # this stage just finished (whether by the last manual pick or an auto-play call) -
            # show its own final standings/bracket/groups on their own and wait for an explicit
            # "Continue" before computing (and possibly asking a tie-break about) the next stage's
            # advancement, so the admin always gets to see how a stage actually finished
            qualify_line_after, group_qualify_line_after = _qualify_line_info(progress, qualify_count)
            return SimulationView(
                stage_index=i, entrant_ids=entrants, progress=None, tie_break=None, stage_complete=progress,
                qualify_line_after=qualify_line_after, group_qualify_line_after=group_qualify_line_after,
            )

        if next_stage.format == "group_playoff":
            # group_playoff (Playoffs) needs the WHOLE field plus this stage's own finished
            # groups to know who's tied - it does its own advancement-cutoff/tie-break work
            # internally, so this stage's own advancement_count-driven reduction is skipped
            # entirely for this handoff. Playoffs works after ANY stage now, not just
            # grouped_round_robin (see docs/ARCHITECTURE.md's Playoffs generalization): a stage
            # that was never grouped to begin with (round_robin, swiss, an elimination stage's
            # own finishers) has progress.groups == None, so it's wrapped as one synthetic
            # "Field" group covering the whole flat standings - Playoffs' own per-group logic
            # then treats that like any single group, which is exactly "make sure position N is
            # unambiguous" for a stage that only ever had one group in the first place.
            source_groups = progress.groups if progress.groups is not None else [
                GroupStandings(group_label="Field", entrant_ids=entrants, standings=progress.standings)
            ]
        elif stage.format in ("grouped_round_robin", "group_playoff"):
            source_groups = None
            matches_since_met = _matches_since_met(sim_state, i)
            qualifiers, tie_break, tie_break_key = _seed_group_qualifiers(
                progress.groups, count, sim_state.tie_break_choices, str(i), skill_ratings,
            )
            if tie_break:
                return SimulationView(
                    stage_index=i, entrant_ids=entrants, progress=None, tie_break=tie_break, tie_break_key=tie_break_key,
                )
            if i > sim_state.qualifiers_confirmed_through:
                # every group's cutoff is resolved (no tie left) - show who's actually advancing,
                # re-ranked by overall pointscore across every group, and wait for its own
                # "Continue" before moving on. This is a separate gate from confirmed_through
                # above: a tie at the cutoff (the common case, not an edge case) means this point
                # is only reached on a LATER call after "Resolve tie" - without its own gate here,
                # that same call would recompute straight through into the next stage's own
                # progress and this list would never actually get shown.
                return SimulationView(
                    stage_index=i, entrant_ids=entrants, progress=None, tie_break=None, qualifiers_pending=qualifiers,
                )
            # `qualifiers` itself (shown verbatim on the qualifiers screen - see the
            # qualifiers_pending return above) is the real seed: points, then skill, then
            # entrant_id, nothing else. Collision-avoidance is a SEPARATE, later step that only
            # decides how those already-fixed seeds get paired into the next stage's actual Round
            # 1 - it reorders who occupies which POSITION in `entrants` (and therefore who plays
            # whom), but never changes a qualifier's own seed number as displayed above.
            skill_of = {entrant_id: rating.skill for entrant_id, rating in skill_ratings.items()}
            entrants = [q.row.entrant_id for q in _avoid_collisions_first_round(qualifiers, matches_since_met, skill_of)]
        elif stage.format in ("round_robin", "swiss"):
            source_groups = None
            key = str(i)
            chosen = sim_state.tie_break_choices.get(key)
            advancement = derive_advancement(progress.standings, count)
            if advancement.tie_break and not chosen:
                return SimulationView(
                    stage_index=i, entrant_ids=entrants, progress=None, tie_break=advancement.tie_break, tie_break_key=key,
                )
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


def auto_play_current_round(sim_state: SimState, stages: list[Stage]) -> None:
    """Randomly picks a winner for every match currently pending in whichever stage
    build_simulation_view says still needs attention - a single pass over exactly what's visible
    right now (one round's worth, per stage_progression._current_round_pairs's incremental
    reveal - or, for grouped_round_robin, each group's own current round, since groups progress
    independently), not a loop that keeps going into whatever becomes visible next. Looping used
    to blast through an entire stage's remaining rounds unattended in one click, which defeated
    the point of only ever revealing one round at a time: the admin should see (and choose to
    auto-play again for) each newly-revealed round, not have every future round decided before
    they can look at it. Also plays any pending 3-way matches (group_playoff only) and confirms a
    pending rumble - both are still one-shot "this round's worth of work", not a loop trigger
    either."""
    view = build_simulation_view(sim_state, stages)
    if view.progress is None:
        return
    # format_config["allow_ties"] (round_robin/grouped_round_robin/swiss only - see MatchResult's
    # own docstring) - auto-play should exercise the same tie outcome a manual admin could pick,
    # not just quietly skip it, or this button would never actually demonstrate the feature.
    allow_ties = bool(stages[view.stage_index].format_config.get("allow_ties"))
    for entrant_a, entrant_b, round_label, _rest_a, _rest_b in view.progress.next_matches:
        choices = [entrant_a, entrant_b, None] if allow_ties else [entrant_a, entrant_b]
        winner = random.choice(choices)
        sim_state.record_result(view.stage_index, (entrant_a, entrant_b), winner, round_label)
    for entrant_a, entrant_b, entrant_c, round_label in view.progress.three_way_matches or []:
        winner = random.choice([entrant_a, entrant_b, entrant_c])
        sim_state.record_result(view.stage_index, (entrant_a, entrant_b, entrant_c), winner, round_label)
    if view.progress.rumble_pending:
        sim_state.mark_rumble_played(view.stage_index)
