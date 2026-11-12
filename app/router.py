"""Model selection. Given a task and the size of its input, return every usable
model in the order it should be tried, each with the reason it was chosen.

Rules (documented in docs/MODEL_SELECTION.md):
  extract  - cheapest model of quality >= 2 that fits; latency breaks ties.
  verify   - highest quality, and a DIFFERENT provider from the extractor so the
             second opinion is independent; the extractor's provider is kept
             only as a last resort, and the pipeline marks that as degraded.
  arbiter  - highest quality, different from both earlier providers.
  qa       - cheapest model that fits (short, factual lookups).
  any task - a model whose safe context (80 % of its window) cannot hold the
             input plus the output budget is never selected.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import ProviderSpec

MAX_OUTPUT = {"extract": 1500, "verify": 1800, "arbiter": 1500, "qa": 400}
SAFE_CONTEXT = 0.8


@dataclass
class Choice:
    spec: ProviderSpec
    reason: str


def fits(spec: ProviderSpec, tokens_in: int, task: str) -> bool:
    return tokens_in + MAX_OUTPUT[task] <= int(spec.context_window * SAFE_CONTEXT)


def largest_safe_input(specs: list[ProviderSpec], task: str) -> int:
    return max((int(s.context_window * SAFE_CONTEXT) - MAX_OUTPUT[task] for s in specs), default=0)


def plan(task: str, specs: list[ProviderSpec], tokens_in: int, *,
         avoid: tuple[str, ...] = (), unavailable: tuple[str, ...] = ()) -> list[Choice]:
    usable = [s for s in specs if s.available() and s.name not in unavailable and fits(s, tokens_in, task)]
    cost = lambda s: s.estimate_cost(tokens_in, MAX_OUTPUT[task])  # noqa: E731
    if task == "extract":
        pool = [s for s in usable if s.quality >= 2] or usable
        ordered = sorted(pool, key=lambda s: (cost(s), s.latency, -s.quality))
        why = "cheapest model of quality>=2 that fits"
    elif task in ("verify", "arbiter"):
        ordered = sorted(usable, key=lambda s: (s.name in avoid, -s.quality, cost(s)))
        why = "highest quality, independent of the earlier model(s)"
    else:
        ordered = sorted(usable, key=lambda s: (cost(s), s.latency))
        why = "cheapest model that fits"
    choices = []
    for rank, s in enumerate(ordered):
        tag = "primary" if rank == 0 else f"fallback #{rank}"
        notes = [why if rank == 0 else "next best when the earlier choice is unavailable"]
        if s.name in avoid:
            notes.append("NOT independent: same provider as an earlier stage")
        if s.open_weight:
            notes.append("open-weight")
        choices.append(Choice(s, f"{task} {tag}: {s.name}/{s.model} - {'; '.join(notes)}; "
                                 f"~{tokens_in} input tokens fit its {s.context_window}-token window; "
                                 f"worst-case cost ${cost(s):.6f}"))
    return choices
