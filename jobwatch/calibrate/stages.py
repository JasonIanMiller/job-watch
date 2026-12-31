"""Stage selection and the task lists. Counts are exact:
Stage 1 is setups x 30; Stage 2 is survivors x held-out x 2; batching is
held-out / 5, rounded up."""

from __future__ import annotations

from dataclasses import dataclass

from . import coverage
from .grid import Setup

STAGE1_SIZE = 30
BATCH_COMPARE = 5
RUNS = 2


@dataclass(frozen=True)
class Task:
    stage: int
    setup: Setup
    ids: tuple[str, ...]
    run: int = 1

    @property
    def key(self) -> str:
        return f"s{self.stage}|{self.setup.id}|{'+'.join(self.ids)}|r{self.run}"


def select_stage1(ids: list[str], tags: dict[str, set], labels: dict[str, str],
                  n: int | None = None) -> list[str]:
    """Stratified: one of each label first, then whatever covers the most rules
    still under 2, then labels balanced. Deterministic (ties go to the lowest ID)."""
    ids = sorted(ids)
    n = n or STAGE1_SIZE
    if len(ids) <= n:
        return ids
    rules = lambda t: tags.get(t, set())
    chosen: list[str] = []

    def take(test_id: str):
        chosen.append(test_id)
        for cat in rules(test_id):
            need[cat] = need.get(cat, coverage.MIN_PER_RULE) - 1

    need: dict[str, int] = {}
    for label in coverage_labels(labels):
        pool = [t for t in ids if labels.get(t) == label and t not in chosen]
        if pool and len(chosen) < n:
            take(max(pool, key=lambda t: (len(rules(t)), -ids.index(t))))
    while len(chosen) < n:
        best, best_gain = None, 0
        for test_id in ids:
            if test_id in chosen:
                continue
            gain = sum(1 for c in rules(test_id) if need.get(c, coverage.MIN_PER_RULE) > 0)
            if gain > best_gain:
                best, best_gain = test_id, gain
        if best is None:
            break
        take(best)
    while len(chosen) < n:                      # balance the labels with what is left
        counts = {l: sum(labels.get(t) == l for t in chosen) for l in coverage_labels(labels)}
        for label in sorted(counts, key=lambda l: (counts[l], l)):
            pool = [t for t in ids if labels.get(t) == label and t not in chosen]
            if pool:
                take(pool[0])
                break
        else:
            break
    return sorted(chosen)


def coverage_labels(labels: dict[str, str]) -> list[str]:
    return [l for l in ("Strong", "Check", "Outside") if l in set(labels.values())]


def heldout(ids: list[str], stage1: list[str]) -> list[str]:
    taken = set(stage1)
    return [t for t in sorted(ids) if t not in taken]


def stage1_tasks(setups, ids: list[str]) -> list[Task]:
    return [Task(1, setup, (test_id,), 1) for setup in setups for test_id in ids]


def stage2_tasks(setups, ids: list[str]) -> list[Task]:
    return [Task(2, setup, (test_id,), run)
            for setup in setups for run in range(1, RUNS + 1) for test_id in ids]


def stage3_tasks(setup: Setup, ids: list[str], size: int = BATCH_COMPARE) -> list[Task]:
    return [Task(3, setup, tuple(ids[i:i + size]), 1) for i in range(0, len(ids), size)]
