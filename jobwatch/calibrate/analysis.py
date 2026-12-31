"""Scoring, stage verdicts, and the pick rule.

Definitions used here (each is stated in the report):

- **Label** of a call = the label composed in code from the screener's answer,
  the same way a real screen's would be.
- **Miss** = the adjudicated label is Strong or Check and the call's label is Outside.
  A posting you waived from the miss rule (`miss_waivers.json`) is counted
  apart: it can't put a setup out as a miss, and it still counts against agreement.
- **Agreement** = calls whose label equals the adjudicated label / calls. A call
  that failed twice counts as a call and as a disagreement.
- **Quote fidelity** = calls with no quoted line missing from the posting.
- **Flip** = one posting whose run-1 and run-2 labels differ.
- **Cost** = mean `total_cost_usd` per successful call.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import grid

AGREEMENT_FLOOR = 0.90
FLIP_CEILING = 0.05
TIE_BAND = 0.20
SURVIVORS_TO_STAGE2 = 3


@dataclass
class Metrics:
    stage: int
    setup: str
    postings: set = field(default_factory=set)
    n_calls: int = 0
    failed: int = 0
    agree: int = 0
    misses: int = 0
    waived_misses: int = 0
    quote_fail: int = 0
    flips: int = 0
    flip_pairs: int = 0
    costs: list = field(default_factory=list)
    durations: list = field(default_factory=list)

    @property
    def agreement(self) -> float:
        return self.agree / self.n_calls if self.n_calls else 0.0

    @property
    def mean_cost(self):
        return sum(self.costs) / len(self.costs) if self.costs else None

    @property
    def p50(self):
        return percentile(self.durations, 50)

    @property
    def p95(self):
        return percentile(self.durations, 95)

    @property
    def flip_rate(self):
        return self.flips / self.flip_pairs if self.flip_pairs else None


def percentile(values, q: float):
    """Nearest rank."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q / 100 * len(ordered)) - 1)]


def rule_of_three(n: int):
    """0 misses in n postings bounds the miss rate at about 3/n (95% confidence)."""
    return 3 / n if n > 0 else None


def _finals(records: list[dict]) -> list[dict]:
    """One record per task: the successful attempt, else the last failed one once
    it has failed twice. Usage-limit stops and unfinished tasks are left out."""
    by_key: dict[str, list[dict]] = {}
    for r in records:
        if not r.get("usage_limit"):
            by_key.setdefault(r["key"], []).append(r)
    finals = []
    for attempts in by_key.values():
        good = [a for a in attempts if a["ok"]]
        if good:
            finals.append(good[-1])
        elif len(attempts) >= 2:
            finals.append(attempts[-1])
    return finals


def score(records: list[dict], adjudicated: dict[str, str], compose,
          waived: frozenset | set = frozenset()) -> dict:
    """Metrics by (stage, setup). `compose(test_id, data)` returns the composed
    label dict. `waived` is the test IDs left out of the miss count. Batched
    stage-3 records are scored by `batch_labels` instead."""
    out: dict[tuple, Metrics] = {}
    labels_by_run: dict[tuple, dict] = {}
    for rec in _finals(records):
        if rec["stage"] == 3:
            continue
        m = out.setdefault((rec["stage"], rec["setup"]), Metrics(rec["stage"], rec["setup"]))
        test_id = rec["ids"][0]
        if test_id not in adjudicated:
            continue
        m.postings.add(test_id)
        m.n_calls += 1
        if not rec["ok"]:
            m.failed += 1
            continue
        composed = compose(test_id, rec["results"][test_id])
        label = composed["label"]
        want = adjudicated[test_id]
        m.agree += label == want
        if want in ("Strong", "Check") and label == "Outside":
            if test_id in waived:
                m.waived_misses += 1
            else:
                m.misses += 1
        m.quote_fail += any(e.startswith("quote not found") for e in composed["errors"])
        if rec.get("cost_usd") is not None:
            m.costs.append(rec["cost_usd"])
        if rec.get("duration_ms") is not None:
            m.durations.append(rec["duration_ms"])
        labels_by_run.setdefault((rec["stage"], rec["setup"], test_id), {})[rec["run"]] = label
    for (stage, setup, _), runs in labels_by_run.items():
        if 1 in runs and 2 in runs:
            out[(stage, setup)].flip_pairs += 1
            out[(stage, setup)].flips += runs[1] != runs[2]
    return out


def labels_of(records: list[dict], compose, stage: int, setup: str, run: int = 1) -> dict:
    """{test_id: label} for one setup, stage, and run (batched or single)."""
    found = {}
    for rec in _finals(records):
        if rec["stage"] == stage and rec["setup"] == setup and rec["run"] == run and rec["ok"]:
            for test_id, data in rec["results"].items():
                found[test_id] = compose(test_id, data)["label"]
    return found


@dataclass
class Verdict:
    setup: str
    status: str                    # survivor | out | incomplete
    out: list[str]
    metrics: Metrics | None = None


def stage1_verdicts(metrics: dict, expected: int) -> dict[str, Verdict]:
    verdicts = {}
    for (stage, setup), m in metrics.items():
        if stage != 1:
            continue
        reasons = []
        if m.n_calls < expected:
            verdicts[setup] = Verdict(setup, "incomplete", [], m)
            continue
        if m.misses:
            reasons.append(f"{m.misses} miss(es)")
        if m.agreement < AGREEMENT_FLOOR:
            reasons.append(f"agreement {m.agreement:.0%} is under {AGREEMENT_FLOOR:.0%}")
        if m.quote_fail:
            reasons.append(f"{m.quote_fail} call(s) with a quote not found verbatim")
        verdicts[setup] = Verdict(setup, "out" if reasons else "survivor", reasons, m)
    return verdicts


def survivors(verdicts: dict) -> list[str]:
    return [s for s, v in verdicts.items() if v.status == "survivor"]


def stage2_setups(verdicts: dict, count: int = SURVIVORS_TO_STAGE2) -> list:
    order = {s.id: i for i, s in enumerate(grid.SETUPS)}
    alive = [v for v in verdicts.values() if v.status == "survivor"]
    alive.sort(key=lambda v: (v.metrics.mean_cost if v.metrics.mean_cost is not None
                              else math.inf, order[v.setup]))
    return [grid.by_id(v.setup) for v in alive[:count]]


def pooled(metrics: dict, setup: str) -> Metrics | None:
    parts = [m for (stage, s), m in metrics.items() if s == setup and stage in (1, 2)]
    if not parts:
        return None
    total = Metrics(0, setup)
    for m in parts:
        total.postings |= m.postings
        for name in ("n_calls", "failed", "agree", "misses", "waived_misses", "quote_fail",
                     "flips", "flip_pairs"):
            setattr(total, name, getattr(total, name) + getattr(m, name))
        total.costs += m.costs
        total.durations += m.durations
    return total


@dataclass
class Pick:
    pick: str | None = None
    runner_up: str | None = None
    within_20_percent: bool = False
    rejected: dict = field(default_factory=dict)
    ranking: list = field(default_factory=list)       # (setup, mean cost), cheapest first


def pick(metrics: dict, candidates: list[str]) -> Pick:
    """The cheapest setup with 0 misses across both stages and both runs, at least
    90% agreement, 100% quote fidelity, no failed calls, and run-to-run flips on
    at most 5% of postings."""
    result = Pick()
    eligible = []
    order = {s.id: i for i, s in enumerate(grid.SETUPS)}
    for setup in candidates:
        m = pooled(metrics, setup)
        why = []
        if m is None or not m.n_calls:
            why.append("no calls")
        else:
            if (2, setup) not in metrics or not m.flip_pairs:
                why.append("no Stage 2 run pairs, so label stability is unmeasured")
            if m.misses:
                why.append(f"{m.misses} miss(es)")
            if m.agreement < AGREEMENT_FLOOR:
                why.append(f"agreement {m.agreement:.0%} under {AGREEMENT_FLOOR:.0%}")
            if m.quote_fail:
                why.append(f"{m.quote_fail} call(s) with a quote not found verbatim")
            if m.failed:
                why.append(f"{m.failed} failed call(s)")
            if m.flip_rate is not None and m.flip_rate > FLIP_CEILING:
                why.append(f"flip rate {m.flip_rate:.1%} over {FLIP_CEILING:.0%}")
        if why:
            result.rejected[setup] = why
        else:
            eligible.append((m.mean_cost if m.mean_cost is not None else math.inf,
                             order.get(setup, 99), setup))
    eligible.sort()
    result.ranking = [(s, c) for c, _, s in eligible]
    if eligible:
        result.pick = eligible[0][2]
    if len(eligible) > 1:
        result.runner_up = eligible[1][2]
        cheap, next_ = eligible[0][0], eligible[1][0]
        result.within_20_percent = cheap > 0 and (next_ - cheap) / cheap <= TIE_BAND
    return result


@dataclass
class BatchComparison:
    adopt: bool
    differ: list[str]
    missing: list[str]


def compare_batching(batch: dict, single: dict, adjudicated: dict) -> BatchComparison:
    """Adopt 5 postings per call only if every label matches the single-call
    label and the adjudicated one."""
    missing = sorted(t for t in single if t not in batch)
    differ = sorted(t for t in single
                    if t in batch and (batch[t] != single[t] or batch[t] != adjudicated.get(t)))
    return BatchComparison(adopt=bool(single) and not missing and not differ,
                           differ=differ, missing=missing)
