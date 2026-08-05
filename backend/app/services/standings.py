"""
Standings/advancement engine, layered on top of matchmaking.py's pairing generators. Pure,
stateless functions: given a flat list of decided match results, compute a ranked standings
table and (for advancement between stages) which entrants move on. Kept separate from
matchmaking.py, which stays purely about *pairing* generation (see that module's own docstring -
"one implementation of each bracket algorithm") - this module is the "who's ahead" half of the
(format, config, entrants, results_so_far) -> (next_matches, standings, advancement) engine
described in docs/ARCHITECTURE.md #7.
"""
from dataclasses import dataclass, field


@dataclass
class MatchResult:
    """One decided match, in whatever order it was actually played - the flat unit both
    round-robin and elimination stages get recorded as. Byes (either entrant is None) never
    produce a MatchResult at all - there's no winner to record for a bye, so callers should just
    skip recording one for a bye pairing entirely."""

    entrant_a: str
    entrant_b: str
    winner: str
    round_label: str


@dataclass
class ThreeWayMatchResult:
    """A single 3-robot rumble - group_playoff's "allow 3-way matches" option only, used to break
    a 3-way tie in one match instead of a mini round robin. Kept entirely separate from
    MatchResult (which every other format's 2-entrant-only pairing/scoring logic assumes) rather
    than adding a nullable third participant there - this only ever exists for group_playoff's own
    tie-break bookkeeping, never mixed into the shared results_so_far list."""

    participants: tuple[str, str, str]
    winner: str
    round_label: str


@dataclass
class StandingsRow:
    entrant_id: str
    wins: int = 0
    losses: int = 0
    points: int = 0
    rank: int = 0
    tied_with: list[str] = field(default_factory=list)


def compute_round_robin_standings(
    entrant_ids: list[str], results: list[MatchResult], scoring_method: str = "simple_points"
) -> list[StandingsRow]:
    """Tally wins/losses/points and rank. simple_points (the only scoring_method implemented so
    far - see Stage.format_config precedent in seed.py): 2 points per win, 0 per loss - there's no
    separate tie-scoring case, since every simulated/refereed match names a winner. Entrants tied
    on points share the same rank and list each other in tied_with, so a downstream advancement
    cutoff (see derive_advancement) can tell when it's cutting through a genuine tie rather than
    a clean line."""
    rows = {entrant_id: StandingsRow(entrant_id=entrant_id) for entrant_id in entrant_ids}
    for result in results:
        if result.winner not in rows:
            continue
        loser = result.entrant_b if result.winner == result.entrant_a else result.entrant_a
        rows[result.winner].wins += 1
        rows[result.winner].points += 2
        if loser in rows:
            rows[loser].losses += 1
    return _rank_by_points(list(rows.values()))


def _rank_by_points(rows: list[StandingsRow]) -> list[StandingsRow]:
    rows.sort(key=lambda r: (-r.points, -r.wins, r.entrant_id))
    rank = 0
    prev_points = None
    for i, row in enumerate(rows):
        if row.points != prev_points:
            rank = i + 1
            prev_points = row.points
        row.rank = rank
    _fill_tied_with(rows)
    return rows


def _fill_tied_with(rows: list[StandingsRow]) -> None:
    by_rank: dict[int, list[str]] = {}
    for row in rows:
        by_rank.setdefault(row.rank, []).append(row.entrant_id)
    for row in rows:
        row.tied_with = [entrant_id for entrant_id in by_rank[row.rank] if entrant_id != row.entrant_id]


def compute_elimination_standings(entrant_ids: list[str], results: list[MatchResult]) -> list[StandingsRow]:
    """Derives finishing order from which round each entrant was eliminated in - later
    elimination = better placement, with everyone eliminated in the same round sharing a tied
    placement group (e.g. "5th-8th") by default. This works uniformly for single_elimination
    (whose Final is just the latest ordinary round) and double_elimination (whose Grand Final is
    likewise just the latest ordinary round in this ordering, so 2nd place falls out for free
    with no special-casing needed for that format).

    The one genuine special case is a bronze match (stage_progression._progress_single_elimination,
    single_elimination only, gated by format_config["bronze_match"]): if a "3rd Place Match"
    result is present, it overrides what would otherwise be a tied 3rd/4th group with a
    definitive 3rd and 4th. Its own win/loss still counts normally; it's excluded only from the
    *elimination-round* grouping so it can't be mistaken for another ordinary round.

    single_elimination only - double_elimination's "a second loss is what actually eliminates you"
    rule (a first loss just drops you into the losers bracket) is different enough from this
    function's "any loss eliminates you" assumption that reusing it would misrank anyone who
    reaches the Grand Final by way of the losers bracket - see compute_double_elimination_standings
    instead."""
    rows = {entrant_id: StandingsRow(entrant_id=entrant_id) for entrant_id in entrant_ids}
    round_order: list[str] = []
    eliminated_in_round: dict[str, int] = {}
    bronze_result: MatchResult | None = None

    for result in results:
        is_bronze = result.round_label == "3rd Place Match"
        if is_bronze:
            bronze_result = result
        elif result.round_label not in round_order:
            round_order.append(result.round_label)
        if result.winner not in rows:
            continue
        rows[result.winner].wins += 1
        loser = result.entrant_b if result.winner == result.entrant_a else result.entrant_a
        if loser in rows:
            rows[loser].losses += 1
            if not is_bronze:
                eliminated_in_round[loser] = round_order.index(result.round_label)

    never_lost = [entrant_id for entrant_id in entrant_ids if entrant_id not in eliminated_in_round]
    groups: dict[int, list[str]] = {}
    for entrant_id, round_index in eliminated_in_round.items():
        groups.setdefault(round_index, []).append(entrant_id)
    # never_lost (the champion) first, then later-eliminated-round groups before earlier ones
    ordered_groups = [never_lost] + [groups[i] for i in sorted(groups.keys(), reverse=True)]

    rank = 1
    for group in ordered_groups:
        if not group:
            continue
        for entrant_id in group:
            rows[entrant_id].rank = rank
        if len(group) > 1:
            for entrant_id in group:
                rows[entrant_id].tied_with = [e for e in group if e != entrant_id]
        rank += len(group)

    if bronze_result is not None and bronze_result.winner in rows:
        third = bronze_result.winner
        fourth = bronze_result.entrant_b if third == bronze_result.entrant_a else bronze_result.entrant_a
        rows[third].rank = 3
        rows[third].tied_with = []
        if fourth in rows:
            rows[fourth].rank = 4
            rows[fourth].tied_with = []

    return sorted(rows.values(), key=lambda r: (r.rank, r.entrant_id))


def compute_double_elimination_standings(entrant_ids: list[str], results: list[MatchResult]) -> list[StandingsRow]:
    """Same later-round-eliminated-ranks-higher shape as compute_elimination_standings, but for
    double_elimination's own elimination rule: a SECOND loss is what actually eliminates someone
    - their first just drops them from the winners bracket into the losers bracket, very much
    still alive (see matchmaking.advance_double_elimination). Reusing compute_elimination_standings
    (whose "never_lost = champion" logic assumes a single loss is fatal) would misrank anyone who
    reaches the Grand Final by way of the losers bracket: they'd already have one loss on the books
    despite still being fully in contention.

    Concretely: whoever is still short of a second loss once there's nothing left to play is the
    champion - either with zero losses (the winners-bracket finalist won the Grand Final outright)
    or exactly one (the losers-bracket finalist won that Grand Final, forcing - and then winning -
    a Grand Final Reset, see matchmaking.advance_after_grand_final). Everyone else groups by the
    round their second loss landed in, same later-is-better ordering and tied-rank sharing as
    compute_elimination_standings for anyone eliminated in the same round as each other. Byes never
    produce a MatchResult (see that dataclass's own docstring), so they're a no-op here exactly
    like they are for compute_elimination_standings."""
    rows = {entrant_id: StandingsRow(entrant_id=entrant_id) for entrant_id in entrant_ids}
    round_order: list[str] = []
    eliminated_in_round: dict[str, int] = {}
    losses: dict[str, int] = {entrant_id: 0 for entrant_id in entrant_ids}

    for result in results:
        if result.round_label not in round_order:
            round_order.append(result.round_label)
        if result.winner not in rows:
            continue
        rows[result.winner].wins += 1
        loser = result.entrant_b if result.winner == result.entrant_a else result.entrant_a
        if loser in rows:
            rows[loser].losses += 1
            losses[loser] += 1
            if losses[loser] >= 2:
                eliminated_in_round[loser] = round_order.index(result.round_label)

    still_alive = [entrant_id for entrant_id in entrant_ids if entrant_id not in eliminated_in_round]
    groups: dict[int, list[str]] = {}
    for entrant_id, round_index in eliminated_in_round.items():
        groups.setdefault(round_index, []).append(entrant_id)
    # still_alive (the eventual champion, once the stage is actually complete) first, then
    # later-eliminated-round groups before earlier ones - identical shape to
    # compute_elimination_standings, see that function for why
    ordered_groups = [still_alive] + [groups[i] for i in sorted(groups.keys(), reverse=True)]

    rank = 1
    for group in ordered_groups:
        if not group:
            continue
        for entrant_id in group:
            rows[entrant_id].rank = rank
        if len(group) > 1:
            for entrant_id in group:
                rows[entrant_id].tied_with = [e for e in group if e != entrant_id]
        rank += len(group)

    return sorted(rows.values(), key=lambda r: (r.rank, r.entrant_id))


@dataclass
class GroupStandings:
    """One group's own standings within a grouped_round_robin stage (see
    app.services.stage_progression) - ranking is only meaningful within a group, never across
    the whole stage's entrant field, so this is kept separate from a flat StandingsRow list
    rather than trying to merge every group into one combined table."""

    group_label: str
    entrant_ids: list[str]
    standings: list[StandingsRow]


@dataclass
class TieBreakInfo:
    cutoff_rank: int
    tied_entrant_ids: list[str]
    slots_remaining: int
    group_label: str | None = None  # set when this tie belongs to one group of a grouped_round_robin stage


@dataclass
class AdvancementResult:
    ranked_entrant_ids: list[str]
    tie_break: TieBreakInfo | None = None


def derive_advancement(standings: list[StandingsRow], advancement_count: int) -> AdvancementResult:
    """Slices the top `advancement_count` entrants off a ranked standings table. If the cutoff
    falls inside a tied group (see StandingsRow.tied_with), this reports that ambiguity plainly
    instead of guessing an order - the design/simulation UI surfaces it as an explicit "these N
    are tied for M spots" step for the admin to resolve by hand rather than automatic tie-break
    logic (see the plan's rationale: fragile to get right, not worth it for v1)."""
    ordered = sorted(standings, key=lambda r: r.rank)
    if advancement_count >= len(ordered):
        return AdvancementResult(ranked_entrant_ids=[r.entrant_id for r in ordered])
    cutoff_row = ordered[advancement_count - 1]
    next_row = ordered[advancement_count]
    if next_row.rank != cutoff_row.rank:
        return AdvancementResult(ranked_entrant_ids=[r.entrant_id for r in ordered[:advancement_count]])
    already_clear = [r.entrant_id for r in ordered if r.rank < cutoff_row.rank]
    tied_group = [r.entrant_id for r in ordered if r.rank == cutoff_row.rank]
    slots_remaining = advancement_count - len(already_clear)
    return AdvancementResult(
        ranked_entrant_ids=already_clear,
        tie_break=TieBreakInfo(cutoff_rank=cutoff_row.rank, tied_entrant_ids=tied_group, slots_remaining=slots_remaining),
    )
