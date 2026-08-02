"""
Matchmaking engine. Pure, stateless functions: given entrants (+ prior results for
elimination formats), compute the next set of pairings. The same functions back both live
Stage progression and the (not-yet-built) EO simulation/dry-run tool, so there is only one
implementation of each bracket algorithm.

v1 formats: round_robin, single_elimination, double_elimination. Swiss is deferred.
2-way matches only for now (participants_per_match=2) - the schema (MatchParticipant) already
supports N-way for future rumble/3-4-way support; the generators below just don't produce
N>2 groupings yet.
"""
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


def advance_single_elimination(prev_round_winners: list[str], round_number: int) -> PairingRound | None:
    """Pair up winners from the previous round. None when only one winner remains (stage done)."""
    if len(prev_round_winners) <= 1:
        return None
    pairs = []
    winners = list(prev_round_winners)
    for i in range(0, len(winners), 2):
        a = winners[i]
        b = winners[i + 1] if i + 1 < len(winners) else None
        pairs.append((a, b))
    size = len(winners)
    label = "Final" if size == 2 else ("Semi Final" if size == 4 else f"Round of {size}")
    return PairingRound(round_label=label, pairs=pairs)


def generate_bronze_match(semifinal_losers: list[str]) -> PairingRound | None:
    """3rd-place playoff for a single_elimination stage with format_config["bronze_match"] set -
    whoever lost the semifinal round plays for 3rd/4th, alongside (not gating) the Final. The
    caller is responsible for spotting the semifinal->final boundary (prev_round_winners dropping
    to 2, see advance_single_elimination) and passing that same round's losers here - this
    function doesn't track bracket state itself. Not used for double_elimination: that format's
    bracket structure already yields an unambiguous 3rd/4th (loser of the losers-bracket final /
    semifinal) without needing an extra match. Returns None if fewer than 2 real (non-bye)
    semifinalists were actually eliminated - nothing meaningful to play."""
    losers = [entrant_id for entrant_id in semifinal_losers if entrant_id is not None]
    if len(losers) != 2:
        return None
    return PairingRound(round_label="3rd Place Match", pairs=[(losers[0], losers[1])])


@dataclass
class DoubleEliminationState:
    """Simplified double-elimination tracker: a winners bracket and a losers bracket.
    Losers of the winners bracket drop into the losers bracket; losers bracket losers are
    eliminated. Grand final is winners-bracket-winner vs losers-bracket-winner."""

    winners_queue: list[str] = field(default_factory=list)
    losers_queue: list[str] = field(default_factory=list)
    winners_round: int = 1
    losers_round: int = 1
    grand_final_ready: bool = False


def start_double_elimination(entrant_ids: list[str]) -> tuple[PairingRound, DoubleEliminationState]:
    first = generate_single_elimination_round1(entrant_ids)
    state = DoubleEliminationState(winners_queue=[], losers_queue=[])
    return first, state


def advance_double_elimination(
    state: DoubleEliminationState,
    winners_from_last_round: list[str],
    losers_from_last_round: list[str],
    from_losers_bracket: bool,
) -> tuple[PairingRound | None, DoubleEliminationState]:
    """Given the outcome of the last round played, compute the next round's pairing.
    This is a simplified router (does not perfectly mirror official seeding rules for
    non-power-of-2 counts) - good enough to run a real double-elim event, refine later."""
    state.losers_queue.extend(losers_from_last_round)

    if not from_losers_bracket:
        # a winners-bracket round just finished
        if len(winners_from_last_round) <= 1 and not state.losers_queue and state.grand_final_ready:
            return None, state  # everything resolved
        if len(winners_from_last_round) > 1:
            state.winners_round += 1
            return (
                PairingRound(
                    round_label=f"Winners Bracket Round {state.winners_round}",
                    pairs=list(zip(winners_from_last_round[::2], winners_from_last_round[1::2])),
                ),
                state,
            )
        # winners bracket down to a single champion - feed losers bracket, set up grand final later
        state.grand_final_ready = True
        if len(state.losers_queue) > 1:
            pairs = list(zip(state.losers_queue[::2], state.losers_queue[1::2]))
            state.losers_queue = []
            state.losers_round += 1
            return (
                PairingRound(round_label=f"Losers Bracket Round {state.losers_round}", pairs=pairs),
                state,
            )
        if len(state.losers_queue) == 1:
            return (
                PairingRound(round_label="Grand Final", pairs=[(winners_from_last_round[0], state.losers_queue[0])]),
                state,
            )
        return None, state
    else:
        # a losers-bracket round just finished
        state.losers_queue = [w for w in winners_from_last_round]
        if len(state.losers_queue) > 1:
            state.losers_round += 1
            pairs = list(zip(state.losers_queue[::2], state.losers_queue[1::2]))
            return (
                PairingRound(round_label=f"Losers Bracket Round {state.losers_round}", pairs=pairs),
                state,
            )
        return None, state
