"""The smoke call: whether your Claude Code still takes the flags this uses.

One call per setup listed, each on a real test-set posting. The summary keeps the
shape of the answer (field names, counts, the model that ran), not posting text.
For a failed call it keeps the CLI's own reasons, cut to 300 characters each.
"""

from __future__ import annotations

from ..screen import request

CHECKS = (
    "--max-turns 3 with --json-schema and no tools returns a success result",
    "the structured_output field carries the answer",
    "CLAUDE_CODE_EFFORT_LEVEL is honored (inferred from the effort contrast; not shown "
    "directly)",
    "the model that ran appears in modelUsage and matches the pinned ID",
    "the usage-limit message (only if a limit happens to be hit)",
)


def summarize(setup, result, job) -> dict:
    envelope = result.envelope or {}
    structured = envelope.get("structured_output")
    problems = request.validate(structured, job.schema) if isinstance(structured, dict) else \
        ["no structured_output object"]
    usage = envelope.get("usage") or {}
    return {
        "setup": setup.id, "model_asked": setup.model,
        "effort_sent": setup.effort,
        "ok": result.ok, "error": result.error[:300],
        "usage_limit_text": result.error[:300] if result.usage_limit else "",
        "models_ran": list(result.models),
        "model_matches_pin": bool(result.models) and all(
            m == setup.model or m.startswith(setup.model + "-") for m in result.models),
        "subtype": envelope.get("subtype"), "is_error": envelope.get("is_error"),
        "num_turns": envelope.get("num_turns"),
        "stop_reason": envelope.get("stop_reason"),
        "terminal_reason": envelope.get("terminal_reason"),
        "errors": [str(e)[:300] for e in (envelope.get("errors") or [])[:5]],
        "permission_denials": len(envelope.get("permission_denials") or []),
        "structured_output_present": isinstance(structured, dict),
        "structured_output_problems": problems[:5],
        "envelope_keys": sorted(envelope),
        "usage": {k: v for k, v in usage.items() if isinstance(v, (int, float))},
        "cost_usd": result.cost_usd, "duration_ms": result.duration_ms,
        "output_tokens": result.output_tokens,
        "result_chars": len(str(envelope.get("result") or "")),
    }
