"""
Matchmaking engine. Pure, stateless functions: given entrants (+ prior results for
elimination formats), compute the next set of pairings. The same functions back both live
Stage progression and the EO simulation/dry-run tool, so there is only one implementation of
each bracket algorithm.

v1 formats: round_robin, grouped_round_robin, single_elimination, double_elimination, swiss.
2-way matches only for now (participants_per_match=2) - the schema (MatchParticipant) already
supports N-way for future rumble/3-4-way support; the generators below just don't produce
N>2 groupings yet.
"""
import random
from dataclasses import dataclass, field


@dataclass
class PairingRound:
    round_label: str
    pairs: list[tuple[str | None, str | None]]  # (entrant_id, entrant_id) - None = bye


def generate_round_robin(entrant_ids: list[str]) -> list[PairingRound]:
    """Circle method. Handles odd counts with a bye slot (None)."""
    entrants = list(entrant_ids)
    if len(entrants) % 2 == 1:
        entrants.append(None)  # bye
    n = len(entrants)
    rounds: list[PairingRound] = []
    fixed = entrants[0]
    rotating = entrants[1:]
    for r in range(n - 1):
        arranged = [fixed] + rotating
        pairs = []
        for i in range(n // 2):
            a, b = arranged[i], arranged[n - 1 - i]
            if a is not None and b is not None:
                pairs.append((a, b))
        rounds.append(PairingRound(round_label=f"Round Robin - Round {r + 1}", pairs=pairs))
        rotating = [rotating[-1]] + rotating[:-1]
    return rounds


def _seed_last_played(already_played: list[tuple[str, ...]]) -> dict[str, int]:
    """Each entry's participants (2 for an ordinary match, 3 for a group_playoff 3-way one - see
    stage_progression._already_played) all share the exact same position - a 3-way match's 3
    entrants played it at the same moment, so none of them should look more or less
    recently-played than the other two just because of how they happen to be listed."""
    last_played: dict[str, int] = {}
    for offset, entrants in enumerate(already_played):
        position = offset - len(already_played)  # negative; more recent = closer to 0
        for entrant in entrants:
            last_played[entrant] = position
    return last_played


def _schedule_min_gap(schedule: list[tuple[str, str, str]], already_played: list[tuple[str, str]]) -> int:
    """The metric optimize_match_order actually optimizes for: the smallest gap, anywhere in the
    schedule (including against already_played's tail), between two matches sharing an entrant.
    Bigger is better; this is what decides whether a reordering is worth using at all."""
    last_played = _seed_last_played(already_played)
    smallest = None
    for position, (a, b, _label) in enumerate(schedule):
        for entrant in (a, b):
            if entrant in last_played:
                gap = position - last_played[entrant]
                smallest = gap if smallest is None else min(smallest, gap)
            last_played[entrant] = position
    return smallest if smallest is not None else len(schedule)  # no repeats at all - nothing to compare


def _greedy_rest_schedule(matches: list[tuple[str, str, str]], already_played: list[tuple[str, str]]) -> list[tuple[str, str, str]]:
    """Fills successive batches, each one a maximal set of remaining matches with no repeated
    entrant (mirroring what a clean round-robin round already looks like) - within each batch,
    slots are filled by whichever eligible match's worse-off entrant has rested longest, so
    entrants needing rest most are prioritized batch by batch. A batch only runs out early (fewer
    slots than half the entrant count) when the remaining matches genuinely have no better option
    left - not from a bad tie-break."""
    last_played = _seed_last_played(already_played)
    remaining = list(matches)
    schedule: list[tuple[str, str, str]] = []
    position = 0
    very_unrested = -(len(matches) + len(already_played) + 1)

    while remaining:
        batch_entrants: set[str] = set()
        while True:
            candidates = [m for m in remaining if m[0] not in batch_entrants and m[1] not in batch_entrants]
            if not candidates:
                break
            best = max(candidates, key=lambda m: min(
                position - last_played.get(m[0], very_unrested), position - last_played.get(m[1], very_unrested),
            ))
            schedule.append(best)
            batch_entrants.add(best[0])
            batch_entrants.add(best[1])
            last_played[best[0]] = position
            last_played[best[1]] = position
            remaining.remove(best)
            position += 1

    return schedule


def optimize_match_order(
    matches: list[tuple[str, str, str]],
    already_played: list[tuple[str, str]] | None = None,
) -> list[tuple[str, str, str]]:
    """Reorders an already-decided list of (entrant_a, entrant_b, round_label) matches to
    maximize how much "rest" (other matches run in between) each entrant gets between its own
    fights - real robots need time to repair/rearm between bouts, so back-to-back matches for the
    same robot are worth avoiding wherever the match list allows it. Pure scheduling/ordering
    pass: WHO plays whom is decided entirely by the caller (matchmaking's pairing generators);
    this only ever changes the sequence matches are run in.

    `already_played` (chronological, oldest first) seeds each entrant's "last played" position
    from matches that already happened before this list starts - without it, the very first
    newly-scheduled match could put an entrant who just fought back in immediately, since nothing
    would otherwise remember they'd just played. Every format's stage_progression caller passes
    its real match history here so rest is respected across that boundary too, not just within
    the newly-ordered list.

    The greedy batch-filler (_greedy_rest_schedule) reliably turns an arbitrary/unordered match
    list into a well-spaced one, but a generator like round_robin's circle method already produces
    a near-perfectly-spaced order on its own for a clean, from-scratch stage - blindly re-greeding
    that would only make it worse. So this always computes both the input order and the greedy
    reordering and keeps whichever actually has the larger minimum gap (ties keep the input order,
    since there's nothing to gain from reshuffling it)."""
    already_played = already_played or []
    if len(matches) < 2:
        return list(matches)
    greedy = _greedy_rest_schedule(matches, already_played)
    if _schedule_min_gap(greedy, already_played) > _schedule_min_gap(matches, already_played):
        return greedy
    return list(matches)


def annotate_rest(
    schedule: list[tuple[str, str, str]],
    already_played: list[tuple[str, str]] | None = None,
) -> list[tuple[str, str, str, int | None, int | None]]:
    """Extends each (entrant_a, entrant_b, round_label) match with how many OTHER matches will
    have run since each entrant's previous fight by the time this one starts (None if it would be
    their first fight in the visible history) - so the UI can show this rest count right next to
    each pending match, the same thing optimize_match_order is already trying to maximize.
    `already_played` is the same chronological history passed to optimize_match_order, so an
    entrant's count is correct across that boundary too, not just within this list."""
    last_played = _seed_last_played(already_played or [])
    annotated: list[tuple[str, str, str, int | None, int | None]] = []
    for position, (a, b, round_label) in enumerate(schedule):
        rest_a = position - last_played[a] - 1 if a in last_played else None
        rest_b = position - last_played[b] - 1 if b in last_played else None
        annotated.append((a, b, round_label, rest_a, rest_b))
        last_played[a] = position
        last_played[b] = position
    return annotated


def assign_groups(
    entrant_ids: list[str],
    group_size: int,
    team_of: dict[str, str] | None = None,
    city_of: dict[str, str] | None = None,
    rng: random.Random | None = None,
) -> list[list[str]]:
    """FIFA-World-Cup-style group split for grouped_round_robin: divides entrant_ids into as few
    groups as fit within group_size each (so nobody plays more round-robin matches than the
    configured group size implies), with sizes as even as possible - e.g. 20 entrants at
    group_size 4 gives 5 groups of 4; 18 entrants at group_size 4 gives 5 groups of [4,4,4,3,3].

    Two constraints, applied in this priority order:
      1. Same-team entrants (team_of: entrant_id -> team key) are kept apart whenever any valid
         arrangement allows it - only violated if some team has more entrants than there are
         groups, where a collision is mathematically unavoidable (pigeonhole). Teams are placed
         largest-first so the hardest-to-spread teams get first pick of the still-mostly-empty
         groups, rather than being forced together after smaller teams have already filled seats.
      2. Same-city entrants (city_of: entrant_id -> city key) are *discouraged*, not blocked,
         from sharing a group - a low but non-zero weight in the random group choice, so it's
         still possible (e.g. two local teams draw the same group) but unlikely.
    Entrants missing from team_of/city_of are only ever constrained against others who share
    their exact value, never against each other - a plain `None` isn't a "team" of its own.
    """
    rng = rng or random.Random()
    team_of = team_of or {}
    city_of = city_of or {}

    entrant_count = len(entrant_ids)
    num_groups = max(1, -(-entrant_count // group_size))  # ceil division - no group exceeds group_size
    base, extra = divmod(entrant_count, num_groups)
    capacities = [base + (1 if i < extra else 0) for i in range(num_groups)]
    rng.shuffle(capacities)  # so the "+1" seats aren't always in the same physical group slot

    groups: list[list[str]] = [[] for _ in range(num_groups)]

    by_team: dict[str, list[str]] = {}
    for entrant_id in entrant_ids:
        by_team.setdefault(team_of.get(entrant_id, entrant_id), []).append(entrant_id)
    ordered_teams = sorted(by_team.values(), key=len, reverse=True)
    for members in ordered_teams:
        rng.shuffle(members)

    for members in ordered_teams:
        for entrant_id in members:
            team = team_of.get(entrant_id)
            city = city_of.get(entrant_id)
            candidates = [g for g in range(num_groups) if len(groups[g]) < capacities[g]]
            team_clear = [g for g in candidates if team is None or not any(team_of.get(e) == team for e in groups[g])]
            pool = team_clear or candidates  # fall back to a team collision only if truly unavoidable
            weights = [0.12 if city is not None and any(city_of.get(e) == city for e in groups[g]) else 1.0 for g in pool]
            chosen = rng.choices(pool, weights=weights, k=1)[0]
            groups[chosen].append(entrant_id)

    return groups


def _next_power_of_two(n: int) -> int:
    p = 1
    while p < n:
        p *= 2
    return p


def generate_single_elimination_round1(entrant_ids: list[str]) -> PairingRound:
    """Seeded bracket, byes given to top seeds when entrant count isn't a power of 2."""
    entrants = list(entrant_ids)
    bracket_size = _next_power_of_two(len(entrants))
    byes_needed = bracket_size - len(entrants)
    padded = entrants + [None] * byes_needed
    # standard seeding pairs: 1 vs N, 2 vs N-1, ... byes (None) land against top seeds
    pairs = []
    for i in range(bracket_size // 2):
        pairs.append((padded[i], padded[bracket_size - 1 - i]))
    return PairingRound(round_label="Round of {}".format(bracket_size), pairs=pairs)


def generate_next_swiss_round(
    entrant_ids: list[str],
    points: dict[str, int],
    played_pairs: set[frozenset],
    bye_history: set[str],
    team_of: dict[str, str] | None = None,
    city_of: dict[str, str] | None = None,
) -> PairingRound:
    """One round of Swiss pairing. Ranks entrants by current points (ties broken by entrant_id,
    not randomly - so replaying the same history from scratch always reconstructs the identical
    pairing, matching this module's pure-function contract), then pairs adjacent ranks top-down.
    An odd field gives a bye to the lowest-ranked entrant who hasn't had one yet this stage (byes
    score as a win - see _progress_swiss); if every remaining entrant has already had one (only
    possible in a stage with more rounds than entrants), the lowest-ranked entrant overall gets a
    second.

    Each entrant's opponent is picked from the remaining field by scanning outward from the
    nearest rank and comparing a (rematch, same_team, same_city) cost tuple - lexicographically
    smallest wins, ties broken toward the nearer rank. Rematches and same-team pairings (team_of)
    are both avoided whenever any alternative exists, only accepted if literally everyone left in
    the field would violate one of those two ("violate only when there's no other solution", same
    fallback as assign_groups's team-avoidance rule); same-city pairings (city_of) are only ever a
    tie-breaker between two otherwise-equal candidates, never a reason on their own to skip the
    nearer-ranked opponent - a soft, not hard, preference."""
    team_of = team_of or {}
    city_of = city_of or {}
    ranked = sorted(entrant_ids, key=lambda e: (-points.get(e, 0), e))

    bye_entrant = None
    if len(ranked) % 2 == 1:
        without_bye = [e for e in reversed(ranked) if e not in bye_history]
        bye_entrant = without_bye[0] if without_bye else ranked[-1]
        ranked = [e for e in ranked if e != bye_entrant]

    def cost(a: str, b: str) -> tuple[bool, bool, bool]:
        return (
            frozenset({a, b}) in played_pairs,
            team_of.get(a) is not None and team_of.get(a) == team_of.get(b),
            city_of.get(a) is not None and city_of.get(a) == city_of.get(b),
        )

    pairs: list[tuple[str | None, str | None]] = []
    unpaired = list(ranked)
    while unpaired:
        a = unpaired.pop(0)
        best_index = min(range(len(unpaired)), key=lambda i: cost(a, unpaired[i]))
        b = unpaired.pop(best_index)
        pairs.append((a, b))
    if bye_entrant is not None:
        pairs.append((bye_entrant, None))
    return PairingRound(round_label="Swiss", pairs=pairs)


@dataclass
class DoubleEliminationState:
    """Double-elimination tracker: a winners-bracket pool and a losers-bracket pool, each holding
    whoever is currently alive in that bracket and not yet paired for the round in flight.
    Losers of the winners bracket drop into the losers-bracket pool; losers-bracket losers are
    eliminated outright (dropped, not tracked further). Grand final is
    winners-bracket-champion vs losers-bracket-champion."""

    winners_pool: list[str] = field(default_factory=list)
    losers_pool: list[str] = field(default_factory=list)
    winners_round: int = 1  # round1's own label comes from generate_single_elimination_round1, not this counter - it only numbers "Winners Bracket Round N" labels from round 2 on
    losers_round: int = 0


@dataclass
class DoubleEliminationStep:
    """One unit of forward progress: whichever bracket round(s) are actually playable right now.
    Both a losers_round and a winners_round can be set at once - they never share an entrant (the
    winners pool and losers pool are always disjoint), so there's no reason to force one to
    finish before the other starts; see advance_double_elimination for why they end up ready
    together in the classic "major round" pattern. grand_final is only ever set on its own, once
    both brackets are down to a single champion each."""

    losers_round: PairingRound | None = None
    winners_round: PairingRound | None = None
    grand_final: PairingRound | None = None


def start_double_elimination(entrant_ids: list[str]) -> tuple[DoubleEliminationStep, DoubleEliminationState]:
    first = generate_single_elimination_round1(entrant_ids)
    state = DoubleEliminationState(winners_pool=[], losers_pool=[])
    return DoubleEliminationStep(winners_round=first), state


def _pair_losers_pool(pool: list[str]) -> list[tuple[str, str | None]]:
    """Pairs off a losers-bracket pool for its next round, consecutively (no reseeding within the
    losers bracket - good enough to run a real double-elim event, refine later). An odd pool
    gives the last entrant a bye into the next round rather than silently dropping them - the
    slice split below always leaves exactly the same entrant (index -1) out of pool[::2]/
    pool[1::2] when the pool is odd-length, so appending it as its own (entrant, None) pair
    covers it without double-counting."""
    pairs: list[tuple[str, str | None]] = list(zip(pool[::2], pool[1::2]))
    if len(pool) % 2 == 1:
        pairs.append((pool[-1], None))
    return pairs


def advance_double_elimination(
    state: DoubleEliminationState,
    winners_round_result: tuple[list[str], list[str]] | None,
    losers_round_result: list[str] | None,
    row_of: dict[str, float] | None = None,
) -> tuple[DoubleEliminationStep | None, DoubleEliminationState]:
    """Given the outcome of whichever round(s) the last step played, compute the next step - the
    heart of interleaving the two brackets correctly. `winners_round_result` is (winners, losers)
    of the winners-bracket round just played, if one was part of that step; `losers_round_result`
    is just the survivors of the losers-bracket round just played, if one was. Either or both can
    be set (a step can play a losers round and a winners round together - see DoubleEliminationStep).

    Order matters here: the losers pool is first REPLACED by this round's own losers-bracket
    survivors (if any losers round was just played - the pool that was paired for it is fully
    consumed either way, win or lose), and only THEN extended with the winners bracket's freshly-
    eliminated entrants. That merge is what reproduces the standard double-elimination bracket's
    alternating minor/major losers rounds without having to track which kind of round is next
    explicitly: a "minor" round (losers bracket survivors only, nobody new dropping in yet) and a
    "major" round (last round's survivors merged with this round's new drop-ins) fall out of pool
    sizes alone.

    `row_of` (stage_progression._progress_double_elimination's per-entrant vertical position,
    passed through unchanged - see its own docstring) is used only to SORT the losers pool before
    pairing, purely so a merged pool pairs its nearest-positioned entrants together instead of
    whatever order survivors and fresh drop-ins happened to land in - without it, a round mixing
    both (a "major" round) would zig-zag rather than reading top-to-bottom, since survivors keep
    their old list position while drop-ins get appended at the end regardless of where either
    group actually sits. Omitting it (None) falls back to the pool's own existing order - still
    correct, just not reliably sorted top-to-bottom for rendering.

    This is a simplified router (consecutive losers-bracket pairing, not full reseeding) - good
    enough to run a real double-elim event, refine later."""
    if losers_round_result is not None:
        state.losers_pool = list(losers_round_result)
    if winners_round_result is not None:
        winners, losers = winners_round_result
        state.winners_pool = winners
        state.losers_pool.extend(losers)
    if row_of is not None:
        state.losers_pool.sort(key=lambda e: row_of.get(e, 0.0))

    winners_champion = state.winners_pool[0] if len(state.winners_pool) == 1 else None

    next_winners_round = None
    if winners_champion is None and len(state.winners_pool) >= 2:
        state.winners_round += 1
        next_winners_round = PairingRound(
            round_label=f"Winners Bracket Round {state.winners_round}",
            pairs=list(zip(state.winners_pool[::2], state.winners_pool[1::2])),
        )

    grand_final = None
    next_losers_round = None
    if winners_champion is not None and len(state.losers_pool) == 1:
        # both brackets are down to their own single champion - the last thing left to play
        grand_final = PairingRound(round_label="Grand Final", pairs=[(winners_champion, state.losers_pool[0])])
    elif len(state.losers_pool) >= 2:
        state.losers_round += 1
        next_losers_round = PairingRound(
            round_label=f"Losers Bracket Round {state.losers_round}", pairs=_pair_losers_pool(state.losers_pool),
        )
    elif winners_champion is not None and not state.losers_pool:
        # degenerate: winners bracket resolved and nobody ever reached the losers bracket at all
        # (e.g. a 1-entrant field) - there's no losers-bracket champion to play a grand final
        # against, so the winners champion is simply the outright champion
        return None, state
    # else: winners bracket still running and the losers pool is too small (0 or 1) to pair yet -
    # it just waits for the next winners-bracket round's losers to merge in

    if next_winners_round is None and next_losers_round is None and grand_final is None:
        return None, state  # nothing left to schedule - fully resolved
    return DoubleEliminationStep(losers_round=next_losers_round, winners_round=next_winners_round, grand_final=grand_final), state
