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
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Stage
from app.services import matchmaking
from app.services.standings import MatchResult, StandingsRow, compute_elimination_standings, compute_round_robin_standings


@dataclass
class StageProgress:
    next_matches: list[tuple[str, str, str]]  # (entrant_a, entrant_b, round_label), still undecided, in play order
    standings: list[StandingsRow]
    is_complete: bool


def _results_by_key(results_so_far: list[MatchResult]) -> dict[tuple[frozenset, str], MatchResult]:
    return {(frozenset({r.entrant_a, r.entrant_b}), r.round_label): r for r in results_so_far}


def _decide_round(
    pairs: list[tuple[str | None, str | None]], round_label: str, results_by_key: dict
) -> tuple[bool, list[str], list[str], list[tuple[str, str, str]]]:
    """For one round's pairs: returns (fully decided?, winners, losers, still-undecided pairs).
    A bye (either side is None) auto-resolves in favor of the real entrant - there's no match to
    play, so no MatchResult is ever recorded for one (see MatchResult's own docstring)."""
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
        losers.append(result.entrant_b if result.winner == result.entrant_a else result.entrant_a)
    return not undecided, winners, losers, undecided


def _progress_round_robin(format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult]) -> StageProgress:
    scoring_method = format_config.get("scoring_method", "simple_points")
    results_by_key = _results_by_key(results_so_far)
    next_matches: list[tuple[str, str, str]] = []
    for rnd in matchmaking.generate_round_robin(entrant_ids):
        for a, b in rnd.pairs:
            if a is None or b is None:
                continue
            if (frozenset({a, b}), rnd.round_label) not in results_by_key:
                next_matches.append((a, b, rnd.round_label))
    standings = compute_round_robin_standings(entrant_ids, results_so_far, scoring_method)
    return StageProgress(next_matches=next_matches, standings=standings, is_complete=not next_matches)


def _progress_single_elimination(format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult]) -> StageProgress:
    results_by_key = _results_by_key(results_so_far)
    standings = compute_elimination_standings(entrant_ids, results_so_far)
    bronze_enabled = bool(format_config.get("bronze_match"))
    bronze_round = None
    current = matchmaking.generate_single_elimination_round1(entrant_ids)

    while True:
        decided, winners, losers, undecided = _decide_round(current.pairs, current.round_label, results_by_key)
        if not decided:
            pending = list(undecided)
            if bronze_round is not None and (frozenset(bronze_round.pairs[0]), bronze_round.round_label) not in results_by_key:
                a, b = bronze_round.pairs[0]
                pending.append((a, b, bronze_round.round_label))
            return StageProgress(next_matches=pending, standings=standings, is_complete=False)

        if len(winners) == 1:
            # this round WAS the Final - champion determined. Still waiting on the bronze match?
            if bronze_enabled and bronze_round is not None:
                a, b = bronze_round.pairs[0]
                if (frozenset({a, b}), bronze_round.round_label) not in results_by_key:
                    return StageProgress(next_matches=[(a, b, bronze_round.round_label)], standings=standings, is_complete=False)
            return StageProgress(next_matches=[], standings=standings, is_complete=True)

        if len(winners) == 2 and bronze_enabled and bronze_round is None:
            # this round WAS the semifinal (2 winners -> next round is the Final) - the bronze
            # match plays its two losers, generated now so it can run alongside the Final
            bronze_round = matchmaking.generate_bronze_match(losers)
            if bronze_round is None:
                bronze_enabled = False  # not enough real semifinalists (bye-heavy small bracket)

        current = matchmaking.advance_single_elimination(winners, round_number=0)
        if current is None:
            return StageProgress(next_matches=[], standings=standings, is_complete=True)


def _progress_double_elimination(format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult]) -> StageProgress:
    results_by_key = _results_by_key(results_so_far)
    standings = compute_elimination_standings(entrant_ids, results_so_far)
    current, state = matchmaking.start_double_elimination(entrant_ids)

    while True:
        decided, winners, losers, undecided = _decide_round(current.pairs, current.round_label, results_by_key)
        if not decided:
            return StageProgress(next_matches=undecided, standings=standings, is_complete=False)
        if current.round_label == "Grand Final":
            return StageProgress(next_matches=[], standings=standings, is_complete=True)
        from_losers_bracket = "Losers Bracket" in current.round_label
        current, state = matchmaking.advance_double_elimination(state, winners, losers, from_losers_bracket)
        if current is None:
            return StageProgress(next_matches=[], standings=standings, is_complete=True)


def compute_stage_progress(
    stage_format: str, format_config: dict, entrant_ids: list[str], results_so_far: list[MatchResult]
) -> StageProgress:
    """The dispatcher. Always recomputes everything from the raw fact list (results_so_far) from
    scratch on every call, replaying the relevant matchmaking.py generator round-by-round rather
    than round-tripping any derived/computed state (DoubleEliminationState included) - see
    app.services.simulation, whose hidden sim_state field only ever carries these raw facts plus
    the entrant list. At <=20 entrants this replay is computationally free."""
    if stage_format == "round_robin":
        return _progress_round_robin(format_config, entrant_ids, results_so_far)
    if stage_format == "single_elimination":
        return _progress_single_elimination(format_config, entrant_ids, results_so_far)
    if stage_format == "double_elimination":
        return _progress_double_elimination(format_config, entrant_ids, results_so_far)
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
