"""`calibration\\report.md`: n per stage with the rule-of-three bound, the per-setup
table, coverage gaps, the pick and the runner-up."""

from __future__ import annotations

import math

from . import analysis, coverage


def timeout_seconds(metrics: analysis.Metrics) -> int | None:
    """Default timeout = 2 x the measured 95th-percentile duration."""
    return math.ceil(2 * metrics.p95 / 1000) if metrics.p95 is not None else None


def _money(value) -> str:
    return "n/a" if value is None else f"${value:.4f}"


def _seconds(ms) -> str:
    return "n/a" if ms is None else f"{ms / 1000:.1f}s"


def render(*, metrics: dict, stage_n: dict, coverage_report, pick, batching,
           notes: list[str]) -> str:
    lines = ["# Calibration report", "", "## Sample sizes and the rule of three", ""]
    for stage, n in sorted(stage_n.items()):
        bound = analysis.rule_of_three(n)
        lines.append(
            f"- Stage {stage}: n = {n} postings. The rule of three: 0 misses in {n} "
            f"postings bounds the miss rate at about {bound:.0%} (95% confidence)."
            if bound else f"- Stage {stage}: no postings.")
    lines += ["", "## Per-setup results", "",
              "| Setup | Stage | Postings | Calls | Failed | Misses | Agreement | Quote fails "
              "| Flips | Mean cost | p50 | p95 |", "|" + "---|" * 12]
    for (stage, setup), m in sorted(metrics.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        flips = f"{m.flips}/{m.flip_pairs}" if m.flip_pairs else "n/a"
        lines.append(f"| {setup} | {stage} | {len(m.postings)} | {m.n_calls} | {m.failed} | "
                     f"{m.misses} | {m.agreement:.0%} | {m.quote_fail} | {flips} | "
                     f"{_money(m.mean_cost)} | {_seconds(m.p50)} | {_seconds(m.p95)} |")
    lines += ["", "## Coverage gaps", ""]
    if coverage_report is None:
        lines.append("Not computed (no reference labels).")
    else:
        gaps = [f"{coverage.CATEGORIES[c]}: {coverage_report.counts[c]} posting(s)"
                for c in coverage_report.gaps]
        lines += [f"- {g}" for g in gaps] or ["None: every rule has at least "
                                              f"{coverage.MIN_PER_RULE} postings."]
        lines.append("")
        lines.append("Gaps are reported, never filled.")
    lines += ["", "## Pick", ""]
    if pick is None or pick.pick is None:
        lines.append("**No setup qualifies.** Review the rulebook, then the bar.")
    else:
        pooled = analysis.pooled(metrics, pick.pick)
        lines.append(f"- **Pick: {pick.pick}** (mean cost {_money(pooled.mean_cost)} per call).")
        if pick.runner_up:
            lines.append(f"- Runner-up: {pick.runner_up}.")
        if pick.within_20_percent:
            lines.append("- The top two are within about 20% on list-price cost: compare "
                         "what each does to your plan usage. The more accurate one wins a "
                         "tie.")
        seconds = timeout_seconds(pooled)
        if seconds is not None:
            lines.append(f"- Timeout (2 x the pick's p95 of {_seconds(pooled.p95)}): "
                         f"{seconds} s.")
    if pick is not None:
        for setup, why in pick.rejected.items():
            lines.append(f"- Not eligible: {setup}: {'; '.join(why)}.")
    lines += ["", "## Batching (1 vs. 5 postings per call)", ""]
    if batching is None:
        lines.append("Not run.")
    else:
        lines.append(("Adopt 5 per call: every label matched." if batching.adopt else
                      "Keep 1 per call: "
                      f"{len(batching.differ)} label(s) differ, {len(batching.missing)} "
                      "missing."))
        if batching.differ:
            lines.append("Differ: " + ", ".join(batching.differ))
    lines += ["", "## Definitions and caveats", "",
              "- Miss: adjudicated Strong or Check, screened Outside. Agreement: composed "
              "label equals the adjudicated label; a call that failed twice counts as a "
              "disagreement. Flip: a posting whose run-1 and run-2 labels differ.",
              "- Cost is `total_cost_usd`, a client-side list-price estimate and only a "
              "proxy for plan usage (unverified)."]
    lines += [f"- {n}" for n in notes]
    return "\n".join(lines) + "\n"
