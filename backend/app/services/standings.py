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
    """One decided match, in whatever order it was actually played - the flat unit every format
    (round robin, elimination, and group_playoff's 3-way tie-break matches) gets recorded as.
    `participants` holds however many actually fought - 2 for an ordinary match, 3 for a
    group_playoff 3-way one (format_config["allow_three_way_matches"]) - one type covers both
    rather than a parallel N-way-only type, since nothing here actually depends on a fixed count.
    Byes (a pairing with a missing side) never produce a MatchResult at all - there's no winner to
    record for a bye, so callers should just skip recording one for a bye pairing entirely.

    `winner` is None for a TIE - round_robin/grouped_round_robin/swiss only
    (format_config["allow_ties"]; see compute_round_robin_standings and
    stage_progression._progress_swiss), where an unresolved-at-the-end match is allowed to stand
    as a draw instead of forcing a judge's decision. Never produced by single_elimination,
    double_elimination, or group_playoff's own decisive matches - those always need an outright
    winner to advance, so nothing downstream of them (bracket flow, standings.
    compute_elimination_standings, skill_rating's Plackett-Luce fit) needs to handle it, and
    doesn't."""

    participants: tuple[str, ...]
    winner: str | None
    round_label: str

    @property
    def losers(self) -> list[str]:
        """Everyone in this match other than the winner - a single entry for the common 2-way
        case, more for a 3-way match. There's no meaningful order among them for a 3-way match -
        it only ever tells us who's BEST of the group, never how the other two compare (see
        stage_progression._resolve_cluster, which only ever asks "who won", never "who was 2nd").
        Empty for a tie (winner is None) - nobody "lost" a draw, so this is deliberately NOT
        "everyone", which a naive `!= self.winner` comparison would otherwise give."""
        if self.winner is None:
            return []
        return [p for p in self.participants if p != self.winner]


@dataclass
class StandingsRow:
    entrant_id: str
    wins: int = 0
    losses: int = 0
    draws: int = 0  # round_robin/grouped_round_robin/swiss with format_config["allow_ties"] only - always 0 elsewhere
    points: int = 0
    rank: int = 0
    tied_with: list[str] = field(default_factory=list)


def compute_round_robin_standings(
    entrant_ids: list[str], results: list[MatchResult], scoring_method: str = "simple_points"
) -> list[StandingsRow]:
    """Tally wins/draws/losses/points and rank. simple_points (the only scoring_method implemented
    so far - see Stage.format_config precedent in seed.py): 2 points per win, 1 per draw, 0 per
    loss - the standard "half a win" convention (chess, most combat-sports round-robin ladders).
    A tie (result.winner is None - see MatchResult's own docstring on format_config["allow_ties"])
    credits every participant a draw, nobody a win or loss. Entrants tied on points share the same
    rank and list each other in tied_with, so a downstream advancement cutoff (see
    derive_advancement) can tell when it's cutting through a genuine tie rather than a clean line -
    note this is a tie in the STANDINGS (equal points), an entirely different thing from a drawn
    MATCH; an entrant can easily finish tied in the standings having never actually drawn a match."""
    rows = {entrant_id: StandingsRow(entrant_id=entrant_id) for entrant_id in entrant_ids}
    for result in results:
        if result.winner is None:
            for entrant_id in result.participants:
                if entrant_id in rows:
                    rows[entrant_id].draws += 1
                    rows[entrant_id].points += 1
            continue
        if result.winner not in rows:
            continue
        rows[result.winner].wins += 1
        rows[result.winner].points += 2
        for loser in result.losers:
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
    placement group (e.g. "5th-8th") by default. This works for single_elimination unmodified
    (whose Final is just the latest ordinary round, so the winner - who by construction never
    loses - falls out of the "never lost a match" check below, and the runner-up falls out of
    "eliminated in the last round").

    double_elimination's Grand Final needs real special-casing, unlike the docstring this replaced
    used to claim: its winner can perfectly legitimately have an EARLIER loss on their record (the
    whole point of a losers bracket is surviving one loss, not avoiding it), so "never lost a
    match" is the wrong test for 1st place there, and "eliminated in the last round" is the wrong
    test for 2nd - both would instead land on the Grand Final's LOSER, who (if they're the winners-
    bracket finalist) may easily have zero prior losses of their own, i.e. exactly backwards.
    Handled the same way bronze already was below: pulled out and excluded from the ordinary
    round-elimination grouping entirely, then 1st/2nd assigned directly from who actually won it -
    correct regardless of which bracket (winners or losers) either finalist arrived from.

    The other genuine special case is a bronze match (stage_progression._progress_single_elimination,
    single_elimination only, gated by format_config["bronze_match"]): if a "3rd Place Match"
    result is present, it overrides what would otherwise be a tied 3rd/4th group with a
    definitive 3rd and 4th. Its own win/loss still counts normally; it's excluded only from the
    *elimination-round* grouping so it can't be mistaken for another ordinary round."""
    rows = {entrant_id: StandingsRow(entrant_id=entrant_id) for entrant_id in entrant_ids}
    round_order: list[str] = []
    eliminated_in_round: dict[str, int] = {}
    bronze_result: MatchResult | None = None
    grand_final_result: MatchResult | None = None

    for result in results:
        is_bronze = result.round_label == "3rd Place Match"
        is_grand_final = result.round_label == "Grand Final"
        if is_bronze:
            bronze_result = result
        elif is_grand_final:
            grand_final_result = result
        elif result.round_label not in round_order:
            round_order.append(result.round_label)
        if result.winner not in rows:
            continue
        rows[result.winner].wins += 1
        for loser in result.losers:
            if loser in rows:
                rows[loser].losses += 1
                if not is_bronze and not is_grand_final:
                    eliminated_in_round[loser] = round_order.index(result.round_label)

    # Both Grand Final participants get their placement assigned explicitly below, not through
    # the ordinary never-lost/eliminated-in-round grouping - see the docstring above for why that
    # grouping gets exactly one of them backwards whenever the losers-bracket finalist wins it.
    grand_finalists = {grand_final_result.winner, *grand_final_result.losers} if grand_final_result else set()

    never_lost = [
        entrant_id for entrant_id in entrant_ids
        if entrant_id not in eliminated_in_round and entrant_id not in grand_finalists
    ]
    groups: dict[int, list[str]] = {}
    for entrant_id, round_index in eliminated_in_round.items():
        groups.setdefault(round_index, []).append(entrant_id)
    # never_lost (the champion, for single_elimination - empty for double_elimination once its
    # Grand Final is decided, since both finalists are excluded above) first, then later-
    # eliminated-round groups before earlier ones
    ordered_groups = [never_lost] + [groups[i] for i in sorted(groups.keys(), reverse=True)]

    rank = 3 if grand_final_result is not None else 1  # 1st/2nd reserved for the Grand Final below
    for group in ordered_groups:
        if not group:
            continue
        for entrant_id in group:
            rows[entrant_id].rank = rank
        if len(group) > 1:
            for entrant_id in group:
                rows[entrant_id].tied_with = [e for e in group if e != entrant_id]
        rank += len(group)

    if grand_final_result is not None and grand_final_result.winner in rows:
        champion = grand_final_result.winner
        runner_up = next(iter(grand_final_result.losers), None)
        rows[champion].rank = 1
        rows[champion].tied_with = []
        if runner_up is not None and runner_up in rows:
            rows[runner_up].rank = 2
            rows[runner_up].tied_with = []

    if bronze_result is not None and bronze_result.winner in rows:
        third = bronze_result.winner
        fourth = next(iter(bronze_result.losers), None)
        rows[third].rank = 3
        rows[third].tied_with = []
        if fourth is not None and fourth in rows:
            rows[fourth].rank = 4
            rows[fourth].tied_with = []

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
