"""
Stage sequencing + the unified matchmaking dispatcher docs/ARCHITECTURE.md #7 describes:
(format, config, entrants, results_so_far) -> (next_matches, standings, is_complete). Reused
identically by weight-class competition design/simulation (the only caller so far - see
app.services.simulation) and, eventually, real live-event stage advancement (not built yet - see
the plan's explicit scope boundary).

Stage-to-stage sequencing reuses the existing (previously-unused) Stage.source_stage_id/
advancement_count columns rather than adding a schema change:
- `source_stage_id` on a stage = the immediately preceding stage its entrants are drawn from
  (None = first stage in the weight class's sequence).
- `advancement_count` lives on the *destination* stage = how many top finishers from
  `source_stage_id`'s standings populate it.
v1 enforces a strict linear chain per weight class - no two stages share a source_stage_id, and
there's exactly one head (source_stage_id IS NULL). There's no separate order/sequence column;
order is always derived by walking the chain (get_stage_sequence), and every write
(add/reorder/delete) goes through set_stage_sequence, which rewrites the *whole* chain from an
explicit ordered list rather than doing incremental pointer surgery for a single move - simpler,
no partial-update edge cases.
"""
import itertools
import random
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Stage
from app.services import matchmaking
from app.services.standings import (
    GroupStandings,
    MatchResult,
    StandingsRow,
    _rank_by_points,
    compute_elimination_standings,
    compute_round_robin_standings,
)


@dataclass
class BracketMatch:
    entrant_a: str | None
    entrant_b: str | None
    winner: str | None  # None while undecided; a bye's real entrant counts as the winner
    bye: bool = False  # True when a None side is a genuine bye (round 1 padding only) rather than
    # a real opponent slot still waiting on an earlier match - the two render differently
    # ("BYE" vs "TBD"), so the distinction is computed once here instead of re-derived per template.
    row: float | None = None  # double_elimination's losers bracket only - see _progress_double_elimination's
    # row-tracking docstring. None for single_elimination and every winners-bracket match, which
    # position themselves via bracket_tree's power-of-two grid math instead.
    bridge_from: tuple[float, ...] = ()  # double_elimination losers bracket only - the `row` of
    # whichever of THIS match's own participants survived a match in the immediately preceding
    # losers round (0, 1, or 2 of them - see _progress_double_elimination). Empty for every other
    # match: losers round 1 (nothing precedes it), and any match where a participant instead just
    # dropped in fresh from a winners-bracket loss this same round (no losers-bracket match to draw
    # a connecting line back to).


@dataclass
class BracketRound:
    round_label: str
    matches: list[BracketMatch]


@dataclass
class BracketView:
    """The full round-by-round shape of an elimination stage, for rendering an actual bracket
    tree rather than just a flat standings table - StageProgress's next_matches/standings alone
    don't carry the round structure needed for that. `rounds` is the whole bracket for
    single_elimination, or just the winners bracket for double_elimination (`losers_rounds` and
    `grand_final` cover the rest of that format's shape)."""

    rounds: list[BracketRound]
    losers_rounds: list[BracketRound] | None = None  # double_elimination only
    grand_final: BracketMatch | None = None  # double_elimination only
    bronze: BracketMatch | None = None  # single_elimination with format_config["bronze_match"] only


@dataclass
class StageProgress:
    next_matches: list[tuple[str, str, str, int | None, int | None]]  # (entrant_a, entrant_b, round_label, rest_a, rest_b) - rest_* = matches since that entrant's last fight, None if their first
    standings: list[StandingsRow]  # empty for grouped_round_robin - see `groups` instead
    is_complete: bool
    groups: list[GroupStandings] | None = None  # only set for grouped_round_robin/group_playoff
    bracket: BracketView | None = None  # only set for single_elimination/double_elimination
    three_way_matches: list[tuple[str, str, str, str]] | None = None  # (entrant_a, entrant_b, entrant_c, round_label) - group_playoff with allow_three_way_matches only
    rumble_pending: bool = False  # rumble only - true until the stage is confirmed fought; no participant list or winner to track


def _results_by_key(results_so_far: list[MatchResult]) -> dict[tuple[frozenset, str], MatchResult]:
    return {(frozenset(r.participants), r.round_label): r for r in results_so_far}


def _decide_round(
    pairs: list[tuple[str | None, str | None]], round_label: str, results_by_key: dict
) -> tuple[bool, list[str], list[str], list[tuple[str, str, str]]]:
    """For one round's pairs: returns (fully decided?, winners, losers, still-undecided pairs).
    A bye (either side is None) auto-resolves in favor of the real entrant - there's no match to
    play, so no MatchResult is ever recorded for one (see MatchResult's own docstring). Always
    exactly 2-entrant pairs here (round-robin/swiss/elimination pairing generators never produce
    anything else), so each result has exactly one loser."""
    winners, losers, undecided = [], [], []
    for a, b in pairs:
        if a is None or b is None:
            winners.append(a if a is not None else b)
            continue
        result = results_by_key.get((frozenset({a, b}), round_label))
        if result is None:
            undecided.append((a, b, round_label))
            continue
        winners.append(result.winner)
        losers.append(result.losers[0])
    return not undecided, winners, losers, undecided


def _already_played(results_so_far: list[MatchResult]) -> list[tuple[str, ...]]:
    """The chronological participants-tuple history optimize_match_order needs to seed rest state
    across the decided/undecided boundary - results_so_far is always recorded in the order matches
    were actually decided (see SimState.record_result), so no re-sorting is needed here. Each
    entry is 2-wide for an ordinary match, 3-wide for a group_playoff 3-way one - see
    matchmaking._seed_last_played, which accepts either."""
    return [r.participants for r in results_so_far]


def _current_round_pairs(
    rounds: list[matchmaking.PairingRound], label_fn, results_by_key: dict
) -> list[tuple[str, str, str]]:
    """Walks `rounds` in schedule order and returns just the undecided (a, b, round_label) pairs
    of the FIRST round that isn't fully decided yet - later rounds stay hidden/unscheduled until
    that one is, same as _progress_swiss already does (a round's own pairing can genuinely depend
    on the previous round's results there) and _progress_single_elimination's incremental bracket
    reveal (a later round has nothing real to show until its own feeder matches are decided). For
    round_robin/grouped_round_robin the pairing itself doesn't depend on earlier results, but
    serving one round at a time still matches how an event actually runs a round-robin stage -
    round 2 isn't fought until round 1 is. A bye pair (either side None) never blocks a round -
    there's no match to play, so it's simply skipped rather than counted as undecided."""
    for rnd in rounds:
        round_label = label_fn(rnd.round_label)
        undecided = [
            (a, b, round_label) for a, b in rnd.pairs
            if a is not None and b is not None and (frozenset({a, b}), round_label) not in results_by_key
        ]
        if undecided:
            return undecided
    return []


def _distribute_evenly(total: int, buckets: int) -> list[int]:
    """Splits `total` as evenly as possible across `buckets` counts - e.g. total=8, buckets=5
    gives [2,2,2,1,1]. Used to turn a grouped_round_robin/group_playoff stage's overall "how many
    advance" figure (the next stage's advancement_count) into each individual group's own cutoff,
    which is almost always 1 or 2 per group (FIFA's "top 2 from each group of 4" being the
    classic case)."""
    base, extra = divmod(max(0, total), max(1, buckets))
    return [base + (1 if i < extra else 0) for i in range(buckets)]


def _progress_round_robin(format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult]) -> StageProgress:
    scoring_method = format_config.get("scoring_method", "simple_points")
    results_by_key = _results_by_key(results_so_far)
    next_matches = _current_round_pairs(matchmaking.generate_round_robin(entrant_ids), lambda label: label, results_by_key)
    history = _already_played(results_so_far)
    ordered = matchmaking.optimize_match_order(next_matches, history)
    annotated = matchmaking.annotate_rest(ordered, history)
    standings = compute_round_robin_standings(entrant_ids, results_so_far, scoring_method)
    return StageProgress(next_matches=annotated, standings=standings, is_complete=not annotated)


def _progress_grouped_round_robin(
    format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult],
    team_of: dict[str, str], city_of: dict[str, str],
) -> StageProgress:
    """FIFA-World-Cup-style group stage: split entrants into groups (matchmaking.assign_groups),
    run an independent round robin within each, and report every group's own standings - there's
    no single combined ranking, since rank is only meaningful within a group (see GroupStandings).
    Group assignment is derived deterministically from the entrant set itself (a hash of the
    sorted entrant_ids seeds the RNG) rather than stored anywhere, so - like every other format
    here - replaying the same entrants + results always reconstructs the identical groups; the
    actual groups differ run to run only because the *entrant set* reaching this stage differs
    (e.g. a randomized earlier stage), not because of hidden extra state."""
    matches_per_entrant = format_config.get("matches_per_entrant", 3)
    group_size = max(2, matches_per_entrant + 1)
    seed = hash(tuple(sorted(entrant_ids)))
    groups = matchmaking.assign_groups(entrant_ids, group_size, team_of, city_of, rng=random.Random(seed))
    scoring_method = format_config.get("scoring_method", "simple_points")

    results_by_key = _results_by_key(results_so_far)
    all_next_matches: list[tuple[str, str, str]] = []
    group_standings: list[GroupStandings] = []
    for i, group in enumerate(groups):
        label = f"Group {chr(65 + i)}"
        group_results = [r for r in results_so_far if all(p in group for p in r.participants)]
        # each group is its own independent round-robin schedule (groups can even differ in size -
        # see assign_groups), so "current round" is scoped per group: group A can be on its Round 3
        # while group B is still on Round 1, since they share no entrants and don't block each
        # other - only WITHIN one group does a later round stay hidden until its own is decided.
        all_next_matches.extend(
            _current_round_pairs(matchmaking.generate_round_robin(group), lambda rl, label=label: f"{label} · {rl}", results_by_key)
        )
        group_standings.append(GroupStandings(
            group_label=label, entrant_ids=group,
            standings=compute_round_robin_standings(group, group_results, scoring_method),
        ))

    # scheduled as ONE combined event queue across every group (not each group optimized on its
    # own then merged) - since no entrant appears in more than one group, mixing them into a
    # single pool only ever gives the scheduler more options to pick a well-rested match from,
    # and spreads each entrant's 3 matches out over the whole queue rather than just its own
    # group's 6-match slice of it (20 entrants x 3 matches each across 30 total matches lands
    # everyone's rest close to the 30/3=10 "matches since last fight" mean, not clustered near
    # whatever a single group's own 6-match schedule alone would allow)
    history = _already_played(results_so_far)
    ordered = matchmaking.optimize_match_order(all_next_matches, history)
    annotated = matchmaking.annotate_rest(ordered, history)
    return StageProgress(next_matches=annotated, standings=[], is_complete=not annotated, groups=group_standings)


def _merge_playoff_membership(group: GroupStandings, cutoff_rank: int, tiers: list[list[str]]) -> GroupStandings:
    """Once a straddling cluster's own membership (not full order - see _resolve_cluster) is
    settled - fully or partway through - folds that back into the group's real standings:
    entrants that were already clear of the tie keep their exact original row untouched; the
    cluster splits into consecutive new tied groups, one per (non-empty) list in `tiers`, in the
    order given - each sharing its own rank starting at `cutoff_rank` and stepping forward by the
    previous tier's size, since only membership within a tier was ever determined, not further
    internal order. Typically 2 tiers (still-qualifying / not), but a cluster mid-resolution via a
    3-way match can have 3: confirmed-through, still-contesting, and (once some rounds are behind
    it) already-eliminated - see _resolve_cluster's own docstring for why a 3-way match's winner
    is provably safe before its 2 losers are. Win/loss/points stay exactly as the group stage
    itself produced - those numbers describe the group stage, not the tie-break matches used only
    to settle membership."""
    all_moved = {entrant_id for tier in tiers for entrant_id in tier}
    by_id = {row.entrant_id: row for row in group.standings}
    new_rows = [row for row in group.standings if row.entrant_id not in all_moved]
    rank = cutoff_rank
    for tier in tiers:
        for entrant_id in tier:
            original = by_id[entrant_id]
            new_rows.append(StandingsRow(
                entrant_id=entrant_id, wins=original.wins, losses=original.losses, points=original.points,
                rank=rank, tied_with=[e for e in tier if e != entrant_id],
            ))
        rank += len(tier)
    new_rows.sort(key=lambda r: (r.rank, r.entrant_id))
    return GroupStandings(group_label=group.group_label, entrant_ids=group.entrant_ids, standings=new_rows)


def _rematch_cost(gap: int | None) -> float:
    """How bad a rematch is, as a function of how long ago the pair last met - never having met
    (gap is None) costs nothing; meeting again costs more the MORE RECENTLY they last fought.
    1/(gap+1) is a smooth, strictly decreasing map from "just met" (cost 1) down toward 0 as the
    gap grows - always < 1, so recency never outweighs a same-team/city collision, only refines
    ordering among otherwise-equal candidates. Shared with app.services.simulation's own qualifier
    -seeding use of the same idea (see that module's _rematch_cost callers) - this is the one
    canonical definition, kept here since stage_progression is the reusable layer."""
    return 0.0 if gap is None else 1.0 / (gap + 1)


def _pairwise_cost(a: str, b: str, team_of: dict[str, str], city_of: dict[str, str], matches_since_met: dict[frozenset, int]) -> tuple[int, int, float]:
    """How badly `a` and `b` collide if matched against each other - (same_team, same_city,
    rematch_cost), compared lexicographically (strongest avoidance first): same TEAM (real teams
    often share a pit crew or near-identical robots), same CITY (regional rivals, weaker signal),
    then a graded rematch cost (see _rematch_cost) - the weakest signal, and the only graded one."""
    same_team = team_of.get(a) is not None and team_of.get(a) == team_of.get(b)
    same_city = city_of.get(a) is not None and city_of.get(a) == city_of.get(b)
    rematch_cost = _rematch_cost(matches_since_met.get(frozenset({a, b})))
    return (int(same_team), int(same_city), rematch_cost)


def _group_cost(group: tuple[str, ...], team_of: dict[str, str], city_of: dict[str, str], matches_since_met: dict[frozenset, int]) -> tuple[int, int, float]:
    """Sum of _pairwise_cost across every pair within one proposed match (3 pairs for a 3-way
    match, 1 for a 2-way) - still lexicographic, so a group with zero same-team pairs always beats
    one with any, regardless of city/rematch cost."""
    total = (0, 0, 0.0)
    for a, b in itertools.combinations(group, 2):
        cost = _pairwise_cost(a, b, team_of, city_of, matches_since_met)
        total = tuple(x + y for x, y in zip(total, cost))
    return total


def _build_reduction_groups(
    pool: list[str], num_3way: int, num_2way: int,
    team_of: dict[str, str], city_of: dict[str, str], matches_since_met: dict[frozenset, int],
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    """Partitions `pool` into `num_3way` 3-way groups and `num_2way` 2-way groups (consuming
    exactly 3*num_3way + 2*num_2way of pool - see _round_reduction_plan for how those counts are
    chosen; anyone left over simply isn't included in either list), greedily minimizing team/city/
    rematch-recency collisions (see _group_cost). Builds one group at a time - 3-way groups first,
    since they carry more pairwise interactions to get right (3 pairs vs 1) - always picking
    whichever valid combination from what's left has the lowest cost, ties broken deterministically
    by the combination itself. Pool sizes here are always small (a tied cluster within one stage),
    so exhaustively checking every remaining combination each pick is cheap."""
    remaining = sorted(pool)
    threes: list[tuple[str, str, str]] = []
    twos: list[tuple[str, str]] = []
    for _ in range(num_3way):
        best = min(
            itertools.combinations(remaining, 3),
            key=lambda combo: (_group_cost(combo, team_of, city_of, matches_since_met), combo),
        )
        threes.append(best)
        for e in best:
            remaining.remove(e)
    for _ in range(num_2way):
        best = min(
            itertools.combinations(remaining, 2),
            key=lambda combo: (_group_cost(combo, team_of, city_of, matches_since_met), combo),
        )
        twos.append(best)
        for e in best:
            remaining.remove(e)
    return threes, twos


def _greedy_no_bye_split(pool_size: int, allow_three_way: bool) -> tuple[int, int]:
    """Max (num_3way, num_2way) covering ALL of pool_size with zero leftover, maximizing 3-way
    matches (allowed at all) since each removes 2 of 3 from contention in one match - the most
    efficient way to narrow a tied cluster down. 2 and 3 are coprime, so some split with zero
    remainder always exists for pool_size >= 2 when 3-way is allowed."""
    if allow_three_way:
        x = pool_size // 3
        while x >= 0:
            remainder = pool_size - 3 * x
            if remainder % 2 == 0:
                return x, remainder // 2
            x -= 1
        return 0, 0  # unreachable for pool_size >= 2
    if pool_size % 2 == 0:
        return 0, pool_size // 2
    return 0, (pool_size - 1) // 2  # one entrant sits out this round (2-way-only, odd pool)


def _round_reduction_plan(pool_size: int, target: int, allow_three_way: bool) -> tuple[int, int]:
    """How to structure ONE round reducing `pool_size` tied candidates toward `target` survivors
    (pool_size > target is guaranteed by the caller - see _resolve_cluster). Prefers 3-way matches
    over 2-way (each eliminates 2 instead of 1, converging faster) and, whenever the WHOLE current
    pool can keep contesting without dropping below target, has everyone play - no free byes while
    the outcome for the group as a whole is still undecided, matching how an ordinary elimination
    round works. Only once playing everyone would overshoot PAST target does it fall back to
    playing just enough of the pool to eliminate exactly the remaining excess, since everyone left
    out at that point is already guaranteed to advance regardless of how that decider goes."""
    excess = pool_size - target
    full_x, full_y = _greedy_no_bye_split(pool_size, allow_three_way)
    if 2 * full_x + full_y <= excess:
        return full_x, full_y
    if allow_three_way:
        x = excess // 2
        y = excess - 2 * x
    else:
        x, y = 0, excess
    return x, y


def _matches_since_met_within(rounds_history: list[list[MatchResult]]) -> dict[frozenset, int]:
    """Like a cross-stage "matches since met" tally, but scoped to one cluster's own resolution
    rounds (see _resolve_cluster) and measured in ROUNDS rather than individual matches - matches
    within the same round happen concurrently, with no meaningful order between them, so treating
    everyone decided in one round as equally "that round ago" is the right granularity here."""
    last_met_round: dict[frozenset, int] = {}
    for round_index, results in enumerate(rounds_history):
        for r in results:
            for a, b in itertools.combinations(r.participants, 2):
                last_met_round[frozenset({a, b})] = round_index
    current_round = len(rounds_history)
    return {pair: current_round - 1 - last_index for pair, last_index in last_met_round.items()}


def _resolve_cluster(
    tied: list[str], slots_needed: int, label: str, cluster_rank: int, allow_three_way: bool,
    results_by_key: dict, team_of: dict[str, str], city_of: dict[str, str],
) -> tuple[list[str], list[str], list[str], bool, list[tuple[str, str, str]], list[tuple[str, str, str, str]]]:
    """Adaptively replays this cluster's own elimination-style reduction from round 1 forward,
    using whatever results (2-way or 3-way - both are just MatchResult, see that dataclass) have
    already been recorded in `results_by_key`. Returns (confirmed_through, still_contesting,
    eliminated_so_far, is_resolved, pending_2way, pending_3way):
    - `confirmed_through` is only ever non-empty WHILE the cluster is still resolving - a 3-way
      match's winner is provably safe the moment that match is decided (only ITS OWN 2 losers
      remain contested - see the "prefer 3-way" branch below), so they're split out from
      `still_contesting` immediately rather than waiting for the whole cluster to finish, the same
      "show real progress every round" principle eliminated_so_far already follows elsewhere in
      this function. Once the cluster is fully resolved there's no remaining uncertainty left to
      keep them visually distinct, so this is always [] then - see `still_contesting` below.
    - `still_contesting` is whoever doesn't have a fixed final fate yet - while still narrowing
      down, exactly `slots_needed - len(confirmed_through)`; once `is_resolved` is True, it's the
      WHOLE final winning set instead (confirmed_through folded back in).
    - `eliminated_so_far` accumulates every entrant cut by a round that's ALREADY fully decided,
      even while a later round is still pending - each completed round narrows the field for good
      (losers never come back), so there's no reason to wait for the WHOLE cluster to finish
      before reflecting that in the group's standings.
    - a round with any undecided match returns immediately with THAT round's pending matches -
      later rounds stay hidden until this one is fully decided, the same incremental-reveal
      principle used elsewhere in this module for round_robin/swiss/elimination brackets."""
    pool = sorted(tied)
    confirmed: list[str] = []
    eliminated: list[str] = []
    round_number = 1
    rounds_history: list[list[MatchResult]] = []
    # Set only right after a "prefer 3-way over excluding someone" round (see below) - the two
    # entrants who lost that 3-way still need a decider before either of them is confirmed out,
    # since a 3-way's loss doesn't carry any order between 2nd and 3rd place on its own.
    pending_decider: tuple[str, str] | None = None

    while len(pool) > slots_needed - len(confirmed):
        round_label = f"{label} · Playoff Round {round_number} (rank {cluster_rank})"

        if pending_decider is not None:
            a, b = pending_decider
            result = results_by_key.get((frozenset({a, b}), round_label))
            if result is None:
                return confirmed, pool, eliminated, False, [(a, b, round_label)], []
            loser = result.losers[0]
            eliminated.append(loser)
            pool = sorted(e for e in pool if e != loser)
            rounds_history.append([result])
            pending_decider = None
            round_number += 1
            continue

        remaining_target = slots_needed - len(confirmed)
        excess = len(pool) - remaining_target
        matches_since_met = _matches_since_met_within(rounds_history)

        if excess == 1 and allow_three_way and len(pool) >= 3:
            # The ordinary plan for eliminating exactly 1 more is a single 2-way decider (see
            # _round_reduction_plan) - correct, but it necessarily leaves everyone outside that
            # pair sitting out untouched, even though a 3-way match could include one more person
            # instead. Run that 3-way instead: its winner is immediately safe (moved into
            # `confirmed`), and its 2 losers go into a decider (the pending_decider case above)
            # rather than being eliminated outright - a 3-way match only ever tells us who's BEST
            # of the 3, not who's worst, so eliminating both losers here would risk cutting
            # someone who should have gone through. This costs one extra round for a strictly
            # better outcome: one more entrant actually gets to compete instead of an arbitrary
            # bye.
            threes, _ = _build_reduction_groups(pool, 1, 0, team_of, city_of, matches_since_met)
            a, b, c = threes[0]
            result = results_by_key.get((frozenset({a, b, c}), round_label))
            if result is None:
                return confirmed, pool, eliminated, False, [], [(a, b, c, round_label)]
            winner = result.winner
            confirmed.append(winner)
            pool = sorted(e for e in pool if e != winner)
            pending_decider = tuple(sorted(result.losers))
            rounds_history.append([result])
            round_number += 1
            continue

        num_3way, num_2way = _round_reduction_plan(len(pool), remaining_target, allow_three_way)
        threes, twos = _build_reduction_groups(pool, num_3way, num_2way, team_of, city_of, matches_since_met)

        pending_3way: list[tuple[str, str, str, str]] = []
        pending_2way: list[tuple[str, str, str]] = []
        winners: list[str] = []
        decided: list[MatchResult] = []

        for a, b, c in threes:
            result = results_by_key.get((frozenset({a, b, c}), round_label))
            if result is None:
                pending_3way.append((a, b, c, round_label))
            else:
                winners.append(result.winner)
                decided.append(result)
        for a, b in twos:
            result = results_by_key.get((frozenset({a, b}), round_label))
            if result is None:
                pending_2way.append((a, b, round_label))
            else:
                winners.append(result.winner)
                decided.append(result)

        if pending_2way or pending_3way:
            return confirmed, pool, eliminated, False, pending_2way, pending_3way

        rounds_history.append(decided)
        participants = {e for group in threes for e in group} | {e for group in twos for e in group}
        eliminated.extend(sorted(participants - set(winners)))
        sitting_out = [e for e in pool if e not in participants]
        pool = sorted(winners + sitting_out)
        round_number += 1

    return [], confirmed + pool, eliminated, True, [], []


def _progress_group_playoff(
    format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult],
    source_groups: list[GroupStandings], own_advancement_count: int | None,
    team_of: dict[str, str], city_of: dict[str, str],
) -> StageProgress:
    """Schedules extra matches so it's always unambiguous WHICH entrants are among the top N
    finishers in each of a preceding stage's groups, instead of asking the admin to break every
    tie by hand. N (passed in as own_advancement_count - see compute_stage_progress) is split
    across groups the same way grouped_round_robin's own advancement into a next stage is (see
    _distribute_evenly).

    The job here is membership at the cutoff, not full internal order - a tied cluster only gets
    resolved if it actually STRADDLES the cutoff (some of its members would qualify, some
    wouldn't). A cluster entirely above the cutoff (e.g. 3 tied for 1st with N=8) is left tied -
    they're all through regardless of order, so there's nothing worth fighting over. A cluster
    entirely below the cutoff is likewise left alone - none of them are advancing either way. Only
    when the cutoff itself falls inside a cluster (e.g. 2 tied for the last spot of N=2, or 10 tied
    spanning positions 6-15 when N=8) does it matter, since some of those tied entrants advance
    and some don't and there's no way to tell which from the standings alone.

    A straddling cluster is resolved by _resolve_cluster's own adaptive, round-gated elimination
    process - preferring 3-way matches over 2-way (format_config["allow_three_way_matches"]),
    never running more matches in one round than the cluster actually needs, and never revealing a
    later round until the current one is fully decided (same incremental-reveal principle used
    elsewhere in this module). Once a cluster's membership is settled, it's spliced back into that
    group's real standings as two new tied groups - winners and losers - via
    _merge_playoff_membership; a cluster still mid-resolution keeps its original rows untouched in
    updated_group until then."""
    allow_three_way = bool(format_config.get("allow_three_way_matches"))
    count = own_advancement_count or len(entrant_ids)
    per_group_counts = _distribute_evenly(count, len(source_groups))
    results_by_key = _results_by_key(results_so_far)

    next_matches: list[tuple[str, str, str]] = []
    three_way_matches: list[tuple[str, str, str, str]] = []
    updated_groups: list[GroupStandings] = []

    for group, group_n in zip(source_groups, per_group_counts):
        label = group.group_label
        by_rank: dict[int, list[str]] = {}
        for row in group.standings:
            if row.tied_with:
                by_rank.setdefault(row.rank, []).append(row.entrant_id)
        # a cluster spans positions [rank, rank + len(ids) - 1] (rank is shared by every member -
        # see standings._rank_by_points) - it needs resolving only if the cutoff falls strictly
        # inside that span, i.e. some members are within the top N and some aren't. A cluster
        # entirely within N (rank + len(ids) - 1 <= group_n) or entirely past it (rank > group_n)
        # is left tied - either way membership is already unambiguous, so there's nothing to fight
        # over even though the cluster's own internal order stays undetermined.
        clusters = sorted((rank, ids) for rank, ids in by_rank.items() if rank <= group_n < rank + len(ids) - 1)

        if not clusters:
            updated_groups.append(group)
            continue

        updated_group = group
        for cluster_rank, tied in clusters:
            # how many of this cluster's members actually fall within the top N - a cluster
            # starting at rank 2 with N=2 only has 1 slot open (rank 1 already took the other),
            # even though all 3 members share that rank
            slots_needed = min(len(tied), group_n - (cluster_rank - 1))
            confirmed_through, still_contesting, eliminated_so_far, is_resolved, pending_2way, pending_3way = _resolve_cluster(
                tied, slots_needed, label, cluster_rank, allow_three_way, results_by_key, team_of, city_of,
            )
            if pending_2way or pending_3way:
                next_matches.extend(pending_2way)
                three_way_matches.extend(pending_3way)
            # always reflect whatever's been decided so far, even mid-resolution - a round that's
            # already fully decided permanently narrows the field (see _resolve_cluster), so the
            # standings shouldn't sit frozen at the original tie until every last round is done;
            # when nothing's been decided yet this is a no-op (still_contesting == tied, nothing
            # confirmed or eliminated), so no separate branch is needed for that case
            updated_group = _merge_playoff_membership(
                updated_group, cluster_rank, [confirmed_through, still_contesting, eliminated_so_far]
            )

        updated_groups.append(updated_group)

    history = _already_played(results_so_far)
    ordered = matchmaking.optimize_match_order(next_matches, history)
    annotated = matchmaking.annotate_rest(ordered, history)
    is_complete = not annotated and not three_way_matches
    return StageProgress(
        next_matches=annotated, standings=[], is_complete=is_complete,
        groups=updated_groups, three_way_matches=three_way_matches or None,
    )


def _progress_swiss(
    format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult],
    team_of: dict[str, str], city_of: dict[str, str],
) -> StageProgress:
    """Swiss system: a fixed number of rounds (format_config["rounds"]), each pairing entrants of
    similar running score (matchmaking.generate_next_swiss_round) rather than a full round robin's
    every-pair schedule - standard for large fields where a full round robin would need too many
    matches. Byes (odd entrant count) score as a win, same as any other decided match, since a bye
    is still a real result for standings purposes here (unlike an elimination bye, which just
    skips a round with nothing to tally). team_of/city_of apply the same avoidance rules
    grouped_round_robin uses (see assign_groups) to each round's pairing."""
    total_rounds = format_config.get("rounds", 5)
    results_by_key = _results_by_key(results_so_far)
    played_pairs: set[frozenset] = set()
    bye_history: set[str] = set()
    wins: dict[str, int] = {e: 0 for e in entrant_ids}
    losses: dict[str, int] = {e: 0 for e in entrant_ids}
    draws: dict[str, int] = {e: 0 for e in entrant_ids}
    points: dict[str, int] = {e: 0 for e in entrant_ids}

    decided_so_far = _already_played(results_so_far)
    for round_number in range(1, total_rounds + 1):
        round_label = f"Swiss Round {round_number}"
        pairing = matchmaking.generate_next_swiss_round(entrant_ids, points, played_pairs, bye_history, team_of, city_of)
        undecided: list[tuple[str, str, str]] = []
        for a, b in pairing.pairs:
            if a is None or b is None:
                real = a if a is not None else b
                wins[real] += 1
                points[real] += 2
                bye_history.add(real)
                continue
            played_pairs.add(frozenset({a, b}))
            result = results_by_key.get((frozenset({a, b}), round_label))
            if result is None:
                undecided.append((a, b, round_label))
                continue
            if result.winner is None:
                # a tie (format_config["allow_ties"] - see MatchResult's own docstring) - both
                # entrants draw rather than one winning and one losing
                draws[a] += 1
                draws[b] += 1
                points[a] += 1
                points[b] += 1
            else:
                loser = b if result.winner == a else a
                wins[result.winner] += 1
                points[result.winner] += 2
                losses[loser] += 1
            decided_so_far.append((a, b))  # counts toward rest even though it's this same round
        if undecided:
            ordered = matchmaking.optimize_match_order(undecided, decided_so_far)
            annotated = matchmaking.annotate_rest(ordered, decided_so_far)
            return StageProgress(
                next_matches=annotated, standings=_swiss_standings(entrant_ids, wins, losses, draws, points), is_complete=False,
            )

    return StageProgress(
        next_matches=[], standings=_swiss_standings(entrant_ids, wins, losses, draws, points), is_complete=True,
    )


def _swiss_standings(
    entrant_ids: list[str], wins: dict[str, int], losses: dict[str, int], draws: dict[str, int], points: dict[str, int],
) -> list[StandingsRow]:
    rows = [
        StandingsRow(entrant_id=e, wins=wins[e], losses=losses[e], draws=draws[e], points=points[e])
        for e in entrant_ids
    ]
    return _rank_by_points(rows)  # same points/wins/entrant_id ranking + tied_with fill as round robin


def _winner_of(a: str | None, b: str | None, round_label: str, results_by_key: dict) -> str | None:
    """None while undecided (this covers both "genuinely not yet known" and "known but not yet
    played" the same way, since both eventually resolve to a real name via a recorded result or
    a bye); a bye's real entrant always counts as decided (see _decide_round)."""
    if a is None or b is None:
        return a if a is not None else b
    result = results_by_key.get((frozenset({a, b}), round_label))
    return result.winner if result else None


def _loser_of(a: str | None, b: str | None, round_label: str, results_by_key: dict) -> str | None:
    """None unless this is a genuinely decided 2-real-entrant match - a bye has no loser."""
    if a is None or b is None:
        return None
    result = results_by_key.get((frozenset({a, b}), round_label))
    if result is None:
        return None
    return result.losers[0]


def _elimination_round_label(participant_count: int) -> str:
    if participant_count == 2:
        return "Final"
    if participant_count == 4:
        return "Semi Final"
    return f"Round of {participant_count}"


def _progress_single_elimination(format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult]) -> StageProgress:
    """Walks every round's pairs from Round 1 down toward the Final in one pass, rather than
    stopping at the first not-fully-decided round - a later round's pairing only actually depends
    on its own 2 feeder matches (winners are paired strictly by position: pairs[0]&pairs[1] feed
    the next round's match 0, pairs[2]&pairs[3] feed match 1, and so on - same positional rule
    matchmaking.generate_single_elimination_round1's seeding already establishes), so
    a next-round match can be known - and worth showing on the bracket and scheduling to be played
    - as soon as those 2 specific matches are decided, without waiting for unrelated pairs
    elsewhere in the same round. A round is only appended to the bracket at all once at least one
    of its pairs has a real entrant in it; a pair with neither side known yet is represented (to
    keep grid position stable - see weight_class_simulate.html's bracket_tree macro) but rendered
    as an empty slot rather than a match box in the template.

    Not applied to double_elimination - its losers-bracket pairing depends on which round a loser
    drops from, not just position, making the same one-pass approach a bigger rewrite than this
    single_elimination case; that format still advances one fully-decided round at a time."""
    results_by_key = _results_by_key(results_so_far)
    standings = compute_elimination_standings(entrant_ids, results_so_far)
    bronze_enabled = bool(format_config.get("bronze_match"))

    bracket_rounds: list[BracketRound] = []
    pending: list[tuple[str, str, str]] = []
    bronze_match: BracketMatch | None = None

    round1 = matchmaking.generate_single_elimination_round1(entrant_ids)
    current_pairs = round1.pairs
    # round 1's own label always comes from the generator ("Round of {bracket_size}", regardless
    # of size - e.g. a 4-entrant bracket's round 1 is "Round of 4", not "Semi Final") - only
    # rounds derived FROM it get the Final/Semi Final naming below.
    current_label = round1.round_label
    is_round1 = True

    while True:
        if all(a is None and b is None for a, b in current_pairs):
            break  # nothing determined this deep yet - nothing beyond it can be either

        label = current_label
        matches = []
        round_winners: list[str | None] = []
        for a, b in current_pairs:
            bye = is_round1 and (a is None or b is None)
            if bye:
                winner = a if a is not None else b
            elif a is None or b is None:
                # a TBD opponent (or neither side known yet) is never an instant win - unlike
                # round 1's real byes, this just means an earlier match hasn't been played yet
                winner = None
            else:
                winner = _winner_of(a, b, label, results_by_key)
                if winner is None:
                    pending.append((a, b, label))
            matches.append(BracketMatch(a, b, winner, bye=bye))
            round_winners.append(winner)
        bracket_rounds.append(BracketRound(round_label=label, matches=matches))

        if len(current_pairs) == 1:
            break  # this round WAS the Final - nothing further to derive

        if len(current_pairs) == 2 and bronze_enabled:
            # the semifinal round - each side of the bronze match becomes known independently, as
            # soon as THAT semifinal (not both) is decided, same "show it as soon as it's known"
            # rule as every other round here
            (sa, sb), (sc, sd) = current_pairs
            bronze_a = _loser_of(sa, sb, label, results_by_key)
            bronze_b = _loser_of(sc, sd, label, results_by_key)
            if bronze_a is not None and bronze_b is not None:
                bronze_label = "3rd Place Match"
                bronze_winner = _winner_of(bronze_a, bronze_b, bronze_label, results_by_key)
                bronze_match = BracketMatch(bronze_a, bronze_b, bronze_winner)
                if bronze_winner is None:
                    # listed before the final it runs alongside - real events traditionally run
                    # 3rd place before the grand final, and optimize_match_order leaves this order
                    # alone anyway (the two never share an entrant, so there's no rest gain from
                    # swapping) - appending it here, one loop iteration before the Final's own
                    # pending entry (added next), keeps it earlier in the list
                    pending.append((bronze_a, bronze_b, bronze_label))

        next_pairs = []
        for i in range(0, len(current_pairs), 2):
            w1 = round_winners[i]
            w2 = round_winners[i + 1] if i + 1 < len(round_winners) else None
            next_pairs.append((w1, w2))
        current_pairs = next_pairs
        current_label = _elimination_round_label(2 * len(current_pairs))
        is_round1 = False

    champion = bracket_rounds[-1].matches[0].winner if bracket_rounds and len(bracket_rounds[-1].matches) == 1 else None
    is_complete = champion is not None and (not bronze_enabled or (bronze_match is not None and bronze_match.winner is not None))
    bracket = BracketView(rounds=bracket_rounds, bronze=bronze_match)
    if is_complete:
        return StageProgress(next_matches=[], standings=standings, is_complete=True, bracket=bracket)
    history = _already_played(results_so_far)
    ordered = matchmaking.optimize_match_order(pending, history)
    annotated = matchmaking.annotate_rest(ordered, history)
    return StageProgress(next_matches=annotated, standings=standings, is_complete=False, bracket=bracket)


def _progress_double_elimination(format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult]) -> StageProgress:
    """Drives matchmaking.{start,advance}_double_elimination one step at a time. A step can carry
    a losers-bracket round and a winners-bracket round together (see DoubleEliminationStep) - both
    get shown and can be played in the same pass rather than forcing the whole winners bracket to
    finish before any losers-bracket match is scheduled. Pending matches are listed losers-round-
    first, then winners-round, so a step that has both surfaces "run the losers bracket, then the
    winners bracket" in that order; nothing here blocks the admin from actually deciding them in
    either order (optimize_match_order may reorder for rest anyway, same as every other format).

    Also tracks a vertical `row` for every match, purely for the losers bracket's own tree
    rendering (bracket_tree's winners-bracket half still uses the existing power-of-two CSS grid
    trick unchanged - see BracketMatch.row's own docstring). Every entrant's row starts fixed at
    their Round 1 SEED SLOT (whichever pair position they were drawn into, both members of a pair
    sharing that one slot); every match thereafter - winners or losers bracket alike - sits at the
    average of its own two participants' CURRENT row, and both participants then carry that row
    forward as their own (whether they won and stay in whichever bracket, or lost and are about to
    drop into the losers bracket for the first time). A losers-bracket entrant's row is therefore
    always wherever they last actually played, whichever bracket that was in - exactly where a
    reader's eye would expect their next match to line up. `bridge_from` (see BracketMatch) is
    computed separately: only whichever of a losers match's participants actually survived a match
    in the immediately preceding LOSERS round get a bridge back to it - a fresh winners-bracket
    drop-in has no losers-round match to draw a line back to, however you title-case its row."""
    results_by_key = _results_by_key(results_so_far)
    standings = compute_elimination_standings(entrant_ids, results_so_far)
    step, state = matchmaking.start_double_elimination(entrant_ids)
    winners_rounds: list[BracketRound] = []
    losers_rounds: list[BracketRound] = []
    grand_final: BracketMatch | None = None

    row_of: dict[str, float] = {}
    for i, (a, b) in enumerate(step.winners_round.pairs):  # round 1's own seeding - fixed forever
        if a is not None:
            row_of[a] = float(i)
        if b is not None:
            row_of[b] = float(i)
    prev_losers_winner_row: dict[str, float] = {}  # winner -> row, from the last FULLY decided losers round

    def _match_row(a: str | None, b: str | None) -> float:
        rows = [row_of[p] for p in (a, b) if p is not None]
        row = sum(rows) / len(rows) if rows else 0.0
        for p in (a, b):
            if p is not None:
                row_of[p] = row
        return row

    while True:
        pending: list[tuple[str, str, str]] = []
        all_decided = True
        winners_round_result: tuple[list[str], list[str]] | None = None
        losers_round_result: list[str] | None = None

        if step.losers_round is not None:
            label = step.losers_round.round_label
            decided, winners, _losers, undecided = _decide_round(step.losers_round.pairs, label, results_by_key)
            matches = [
                BracketMatch(
                    a, b, _winner_of(a, b, label, results_by_key), bye=(a is None or b is None),
                    row=_match_row(a, b),
                    bridge_from=tuple(prev_losers_winner_row[p] for p in (a, b) if p in prev_losers_winner_row),
                )
                for a, b in step.losers_round.pairs
            ]
            losers_rounds.append(BracketRound(round_label=label, matches=matches))
            pending.extend(undecided)
            if decided:
                losers_round_result = winners  # survivors only - this round's losers are simply out
                prev_losers_winner_row = {m.winner: m.row for m in matches if m.winner}
            else:
                all_decided = False

        if step.winners_round is not None:
            label = step.winners_round.round_label
            decided, winners, losers, undecided = _decide_round(step.winners_round.pairs, label, results_by_key)
            matches = [
                BracketMatch(a, b, _winner_of(a, b, label, results_by_key), bye=(a is None or b is None))
                for a, b in step.winners_round.pairs
            ]
            for m, (a, b) in zip(matches, step.winners_round.pairs):
                _match_row(a, b)  # winners-bracket matches don't render via `row` (bracket_tree's
                # own grid handles that column), but the losers bracket still needs every entrant's
                # row kept current for whenever THEY eventually drop into it
            winners_rounds.append(BracketRound(round_label=label, matches=matches))
            pending.extend(undecided)
            if decided:
                winners_round_result = (winners, losers)
            else:
                all_decided = False

        if step.grand_final is not None:
            a, b = step.grand_final.pairs[0]
            grand_final = BracketMatch(a, b, _winner_of(a, b, "Grand Final", results_by_key))
            if grand_final.winner is None:
                pending.append((a, b, "Grand Final"))
                all_decided = False

        if not all_decided:
            history = _already_played(results_so_far)
            ordered = matchmaking.optimize_match_order(pending, history)
            annotated = matchmaking.annotate_rest(ordered, history)
            bracket = BracketView(rounds=winners_rounds, losers_rounds=losers_rounds, grand_final=grand_final)
            return StageProgress(next_matches=annotated, standings=standings, is_complete=False, bracket=bracket)

        if step.grand_final is not None:
            bracket = BracketView(rounds=winners_rounds, losers_rounds=losers_rounds, grand_final=grand_final)
            return StageProgress(next_matches=[], standings=standings, is_complete=True, bracket=bracket)

        step, state = matchmaking.advance_double_elimination(state, winners_round_result, losers_round_result, row_of=row_of)
        if step is None:
            bracket = BracketView(rounds=winners_rounds, losers_rounds=losers_rounds, grand_final=grand_final)
            return StageProgress(next_matches=[], standings=standings, is_complete=True, bracket=bracket)


def _progress_rumble(played: bool) -> StageProgress:
    """A rumble is an open call, not a scheduled match between tracked entrants - any still-
    working robot at the event gets loaded in, with no participant list, no winner, and so no
    standings at all. Unlike every other format here, there's nothing to pick a winner of and
    nobody to enumerate - just a single "this happened" confirmation before the stage (typically
    the last, festival-style stage of an event) is done."""
    if not played:
        return StageProgress(next_matches=[], standings=[], is_complete=False, rumble_pending=True)
    return StageProgress(next_matches=[], standings=[], is_complete=True)


def compute_stage_progress(
    stage_format: str, format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult],
    team_of: dict[str, str] | None = None, city_of: dict[str, str] | None = None,
    source_groups: list[GroupStandings] | None = None, own_advancement_count: int | None = None,
    rumble_played: bool = False,
) -> StageProgress:
    """The dispatcher. Always recomputes everything from the raw fact list (results_so_far) from
    scratch on every call, replaying the relevant matchmaking.py generator round-by-round rather
    than round-tripping any derived/computed state (DoubleEliminationState included) - see
    app.services.simulation, whose hidden sim_state field only ever carries these raw facts plus
    the entrant list. At <=20 entrants this replay is computationally free.

    team_of/city_of are only used by grouped_round_robin and swiss (matchmaking.assign_groups /
    generate_next_swiss_round's avoidance rules) - deliberately kept as plain lookup dicts rather
    than DB relationships, so this stays decoupled from the ORM the same way every other format
    here is; callers source them however fits (app.services.simulation's synthetic maps today, a
    real Entry/Robot/Team join once live-event stage advancement is built).

    source_groups/own_advancement_count are group_playoff-only: that format needs the *previous*
    (grouped_round_robin) stage's finished groups to know who's tied, and a target N to know how
    many per group must end up tie-free (its own decided 3-way matches just flow through
    results_so_far like everything else - see MatchResult). That N is NOT read from the
    group_playoff Stage's own advancement_count column - a
    group_playoff never actually reduces the entrant count itself (see app.services.simulation's
    build_simulation_view), so its own field would just be a second place to keep in sync with
    whatever the real next stage needs; own_advancement_count here is that next stage's own
    advancement_count, derived by the caller.

    rumble_played is rumble-only: whether its one all-in match has been confirmed as fought."""
    if stage_format == "round_robin":
        return _progress_round_robin(format_config, entrant_ids, results_so_far)
    if stage_format == "grouped_round_robin":
        return _progress_grouped_round_robin(format_config, entrant_ids, results_so_far, team_of or {}, city_of or {})
    if stage_format == "group_playoff":
        return _progress_group_playoff(
            format_config, entrant_ids, results_so_far, source_groups or [], own_advancement_count,
            team_of or {}, city_of or {},
        )
    if stage_format == "swiss":
        return _progress_swiss(format_config, entrant_ids, results_so_far, team_of or {}, city_of or {})
    if stage_format == "single_elimination":
        return _progress_single_elimination(format_config, entrant_ids, results_so_far)
    if stage_format == "double_elimination":
        return _progress_double_elimination(format_config, entrant_ids, results_so_far)
    if stage_format == "rumble":
        return _progress_rumble(rumble_played)
    raise ValueError(f"unsupported stage format: {stage_format!r}")


async def get_stage_sequence(db: AsyncSession, weight_class_id: str) -> list[Stage]:
    """Walks the source_stage_id chain from the head to derive this weight class's stage order.
    Returns [] if it has no stages yet. Raises if the chain is broken (a fork, or an orphaned
    stage) - should never happen since set_stage_sequence is the only writer and always rewrites
    the whole chain atomically, but this is a defensive check rather than silently returning a
    wrong order."""
    result = await db.execute(select(Stage).where(Stage.weight_class_id == weight_class_id))
    stages = {s.id: s for s in result.scalars().all()}
    if not stages:
        return []
    by_source: dict[str | None, list[Stage]] = {}
    for stage in stages.values():
        by_source.setdefault(stage.source_stage_id, []).append(stage)
    heads = by_source.get(None, [])
    if len(heads) != 1:
        raise ValueError(f"weight class {weight_class_id} has {len(heads)} stage-chain heads, expected exactly 1")
    ordered = [heads[0]]
    while True:
        following = by_source.get(ordered[-1].id, [])
        if not following:
            break
        if len(following) > 1:
            raise ValueError(f"stage {ordered[-1].id} has {len(following)} stages forking from it, expected at most 1")
        ordered.append(following[0])
    if len(ordered) != len(stages):
        raise ValueError(
            f"weight class {weight_class_id} stage chain is broken - {len(stages)} stages but only "
            f"{len(ordered)} reachable from the head"
        )
    return ordered


async def set_stage_sequence(db: AsyncSession, weight_class_id: str, ordered_stage_ids: list[str]) -> None:
    """Rewrites the whole source_stage_id chain for a weight class from an explicit ordered list
    of stage IDs - the only way any add/reorder/delete action changes sequencing (see module
    docstring for why incremental pointer surgery is deliberately avoided)."""
    result = await db.execute(select(Stage).where(Stage.weight_class_id == weight_class_id))
    stages = {s.id: s for s in result.scalars().all()}
    previous_id = None
    for stage_id in ordered_stage_ids:
        stage = stages[stage_id]
        stage.source_stage_id = previous_id
        previous_id = stage_id
    await db.commit()
