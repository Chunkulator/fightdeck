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


def _seed_last_played(already_played: list[tuple[str, str]]) -> dict[str, int]:
    last_played: dict[str, int] = {}
    for offset, (a, b) in enumerate(already_played):
        position = offset - len(already_played)  # negative; more recent = closer to 0
        last_played[a] = position
        last_played[b] = position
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
    """Double-elimination tracker: the winners bracket plays out to a single champion first (a
    plain single_elimination bracket, its dropouts simply queuing up rather than being scheduled
    yet), then the accumulated losers run their own single-elim-shaped bracket, and finally the
    two brackets' champions meet in the Grand Final. If the losers-bracket champion (who already
    has one loss) wins that match, both finalists now have exactly one loss, so a single "Grand
    Final Reset" decider is played - see advance_after_grand_final. This is a simplified router
    (winners-bracket and losers-bracket rounds run fully sequentially rather than interleaved, and
    it does not mirror official major/minor-round seeding for non-power-of-2 counts) - good enough
    to run a real double-elim event, refine later."""

    losers_queue: list[str] = field(default_factory=list)
    winners_round: int = 1
    losers_round: int = 0
    winners_champion: str | None = None  # set once the winners bracket is down to one entrant
    losers_champion: str | None = None  # set once the losers bracket is down to one entrant


def start_double_elimination(entrant_ids: list[str]) -> tuple[PairingRound, DoubleEliminationState]:
    first = generate_single_elimination_round1(entrant_ids)
    return first, DoubleEliminationState()


def _pair_losers_queue(queue: list[str]) -> list[tuple[str, str | None]]:
    """Pairs up a losers-bracket queue positionally, same seeding shape as
    generate_single_elimination_round1 - an odd-sized queue (the common case: the winners bracket
    hands the losers bracket N-1 people total, which is odd whenever N is even) gets one bye
    (None opponent, auto-win - see _decide_round/_winner_of, which already treat a None side as an
    unconditional bye for any round, not just Round 1) instead of the previous plain zip(), which
    silently truncated to pairs and dropped whichever entrant landed last in the queue - often the
    winners-bracket runner-up, the very person a real double-elim bracket cares most about
    tracking correctly."""
    padded = list(queue)
    if len(padded) % 2 == 1:
        padded.append(None)
    return list(zip(padded[::2], padded[1::2]))


def advance_double_elimination(
    state: DoubleEliminationState,
    winners_from_last_round: list[str],
    losers_from_last_round: list[str],
    from_losers_bracket: bool,
) -> tuple[PairingRound | None, DoubleEliminationState]:
    """Given the outcome of the last round played, compute the next round's pairing: continue
    whichever bracket just played, or - once both brackets are down to a single champion - the
    Grand Final. Returns (None, state) only in the degenerate case where there's no Grand Final to
    play at all (a 0- or 1-entrant field)."""
    if not from_losers_bracket:
        # a winners-bracket round just finished - its losers simply join the queue; they aren't
        # paired into a losers-bracket round until the winners bracket itself is fully done (see
        # the class docstring's "simplified" note)
        state.losers_queue.extend(losers_from_last_round)
        if len(winners_from_last_round) > 1:
            state.winners_round += 1
            return (
                PairingRound(
                    round_label=f"Winners Bracket Round {state.winners_round}",
                    pairs=list(zip(winners_from_last_round[::2], winners_from_last_round[1::2])),
                ),
                state,
            )
        state.winners_champion = winners_from_last_round[0] if winners_from_last_round else None
    else:
        # a losers-bracket round just finished - only ITS winners (byes included) continue;
        # anyone it eliminated is out for good, same as a normal single-elim loss
        state.losers_queue = list(winners_from_last_round)

    if len(state.losers_queue) > 1:
        state.losers_round += 1
        return (
            PairingRound(
                round_label=f"Losers Bracket Round {state.losers_round}",
                pairs=_pair_losers_queue(state.losers_queue),
            ),
            state,
        )
    if state.losers_queue:
        state.losers_champion = state.losers_queue[0]

    if state.winners_champion is None or state.losers_champion is None:
        # degenerate field (<=1 real entrant reached the losers bracket at all, e.g. a 1- or
        # 2-entrant stage) - whichever champion exists, if any, has nobody left to play
        return None, state
    return (
        PairingRound(round_label="Grand Final", pairs=[(state.winners_champion, state.losers_champion)]),
        state,
    )


def advance_after_grand_final(state: DoubleEliminationState, grand_final_winner: str) -> PairingRound | None:
    """Called once the Grand Final's result is known. The winners-bracket finalist enters undefeated,
    so their win ends the tournament outright. The losers-bracket finalist enters with one loss
    already, so if THEY win, both finalists now have exactly one loss each - a single reset match
    decides the tournament instead of awarding it on a one-game upset."""
    if grand_final_winner == state.losers_champion:
        return PairingRound(round_label="Grand Final Reset", pairs=[(state.winners_champion, state.losers_champion)])
    return None
