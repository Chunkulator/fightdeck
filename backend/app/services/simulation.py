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
from app.services.stage_progression import StageProgress, compute_stage_progress
from app.services.standings import MatchResult, TieBreakInfo, derive_advancement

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


@dataclass
class SimState:
    entrant_ids: list[str]
    stage_index: int = 0  # unused by build_simulation_view (which derives position itself) - kept only as a display hint for "which stage did I last look at"
    results_by_stage: list[list[dict]] = field(default_factory=list)
    # once a round-robin stage's advancement hits a tie at the cutoff, the admin's manual pick of
    # which tied entrants advance is recorded here (str(stage_index) -> chosen entrant_ids) so
    # re-computation doesn't re-ask once resolved
    tie_break_choices: dict[str, list[str]] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps({
            "entrant_ids": self.entrant_ids,
            "stage_index": self.stage_index,
            "results_by_stage": self.results_by_stage,
            "tie_break_choices": self.tie_break_choices,
        })

    @staticmethod
    def from_json(raw: str) -> "SimState":
        data = json.loads(raw)
        return SimState(
            entrant_ids=data["entrant_ids"],
            stage_index=data.get("stage_index", 0),
            results_by_stage=data.get("results_by_stage", []),
            tie_break_choices=data.get("tie_break_choices", {}),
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


@dataclass
class SimulationView:
    stage_index: int  # the stage currently needing attention, or len(stages) if the whole sequence is done
    entrant_ids: list[str] | None  # that stage's entrant field - None once the whole sequence is done
    progress: StageProgress | None  # that stage's progress - None once the whole sequence is done
    tie_break: TieBreakInfo | None  # set instead of progress when blocked on a round-robin advancement tie feeding this stage
    final_standings: StageProgress | None = None  # the last stage's completed StageProgress, so the "sequence finished" view can still show where everyone placed


def build_simulation_view(sim_state: SimState, stages: list[Stage]) -> SimulationView:
    """Walks the stage sequence from the start, threading each stage's advancement into the
    next, and stops at the first stage that still needs something from the admin: either match
    results to decide, or a tied advancement cutoff to resolve. Recomputes everything from
    sim_state's raw results every call - see module docstring."""
    entrants = list(sim_state.entrant_ids)
    for i, stage in enumerate(stages):
        results = sim_state.results_for_stage(i)
        progress = compute_stage_progress(stage.format, stage.format_config, entrants, results)
        if not progress.is_complete:
            return SimulationView(stage_index=i, entrant_ids=entrants, progress=progress, tie_break=None)

        if i + 1 >= len(stages):
            return SimulationView(stage_index=i + 1, entrant_ids=None, progress=None, tie_break=None, final_standings=progress)

        next_stage = stages[i + 1]
        count = next_stage.advancement_count or len(entrants)
        if stage.format == "round_robin":
            chosen = sim_state.tie_break_choices.get(str(i))
            advancement = derive_advancement(progress.standings, count)
            if advancement.tie_break and not chosen:
                return SimulationView(stage_index=i, entrant_ids=entrants, progress=None, tie_break=advancement.tie_break)
            entrants = advancement.ranked_entrant_ids + (chosen or [])
        else:
            # elimination-stage advancement is always just "the stage's outright winner(s)" -
            # unambiguous by construction, no tie-break possible (see the plan's rationale)
            entrants = [row.entrant_id for row in progress.standings[:count]]

    return SimulationView(stage_index=len(stages), entrant_ids=None, progress=None, tie_break=None)


def auto_play_current_stage(sim_state: SimState, stages: list[Stage]) -> None:
    """Randomly picks a winner for every remaining match in whichever stage
    build_simulation_view says still needs attention, looping until that stage completes or a
    tie-break needs the admin's input - never crosses into a later stage or resolves a tie-break
    automatically, since that's always the admin's call by design."""
    while True:
        view = build_simulation_view(sim_state, stages)
        if view.progress is None or not view.progress.next_matches:
            return
        for entrant_a, entrant_b, round_label in view.progress.next_matches:
            winner = random.choice([entrant_a, entrant_b])
            sim_state.record_result(view.stage_index, entrant_a, entrant_b, winner, round_label)
