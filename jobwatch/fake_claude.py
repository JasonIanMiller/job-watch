"""A stand-in `claude` executable for tests and dry runs. It calls no model.

Behavior comes from the JSON file named by FAKE_CLAUDE_PLAN:
{"auth": {...auth status...},
 "rules": [{"match": "<text in the posting>", "set": {...result overrides...},
            "mode": "ok|fail|usage_limit|garbage|wrong_model|invalid", "times": n}]}
With no plan, every posting screens as all-Pass. A call with `<posting id="Txxx">`
blocks (the batching comparison) answers {"results": [{"id": ..., ...}]}.
FAKE_CLAUDE_LOG names a file that receives one JSON line per invocation.
"""

from __future__ import annotations

import json
import os
import re
import sys

PASS = {"result": "Pass", "requirement_type": "none", "reason": "stand-in", "quote": ""}


def default_result() -> dict:
    return {
        "level": dict(PASS), "comp": dict(PASS), "travel": dict(PASS),
        "location": dict(PASS), "engagement": dict(PASS), "known_gaps": [],
        "family": {"family": "Primary", "variant_flags": [], "reason": "stand-in",
                   "quote": ""},
        "level_class": "Director and above",
        "pay": {"posted": "Not listed", "annual_min": None, "annual_max": None,
                "contract_premium_flag": False},
        "arrangement": "Remote", "flags": [], "not_covered": [],
    }


def _plan() -> dict:
    path = os.environ.get("FAKE_CLAUDE_PLAN")
    if not path:
        return {}
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _count(rule_index: int) -> int:
    """How often this rule has fired before, kept beside the plan file."""
    path = os.environ["FAKE_CLAUDE_PLAN"] + f".count{rule_index}"
    try:
        with open(path, encoding="utf-8") as handle:
            seen = int(handle.read() or 0)
    except OSError:
        seen = 0
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(str(seen + 1))
    return seen


def main(argv: list[str]) -> int:
    plan = _plan()
    stdin = "" if argv[:2] == ["auth", "status"] else sys.stdin.buffer.read().decode("utf-8")
    log = os.environ.get("FAKE_CLAUDE_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            billing = {k: v for k, v in os.environ.items()
                       if k.upper().startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE"))}
            handle.write(json.dumps({"argv": argv, "env": billing, "stdin": stdin,
                                     "cwd": os.getcwd()}) + "\n")
    if argv[:2] == ["auth", "status"]:
        print(json.dumps(plan.get("auth", {"authMethod": "claude.ai",
                                           "apiProvider": "firstParty",
                                           "subscriptionType": "pro"})))
        return 0

    model = argv[argv.index("--model") + 1]
    result, mode = default_result(), "ok"
    for index, rule in enumerate(plan.get("rules", [])):
        if rule.get("match", "") not in stdin:
            continue
        if "times" in rule and _count(index) >= rule["times"]:
            continue
        result.update(rule.get("set", {}))
        mode = rule.get("mode", "ok")
        break

    batch_ids = re.findall(r'<posting id="([^"]+)">', stdin)
    if batch_ids:                       # a batched call: one entry per posting block
        result = {"results": [{"id": i, **result} for i in batch_ids]}
    envelope = {"type": "result", "subtype": "success", "is_error": False,
                "total_cost_usd": 0.0, "duration_ms": 5,
                "usage": {"input_tokens": len(stdin) // 4, "output_tokens": 200},
                "modelUsage": {model: {}}, "structured_output": result, "result": ""}
    if mode == "garbage":
        print("this is not JSON")
        return 0
    if mode == "fail":
        envelope.update(subtype="error_during_execution", is_error=True,
                        structured_output=None, result="something broke")
    elif mode == "usage_limit":
        envelope.update(subtype="success", is_error=True, structured_output=None,
                        result="Claude AI usage limit reached|1800000000")
    elif mode == "wrong_model":
        envelope["modelUsage"] = {"claude-opus-9-9": {}}
    elif mode == "invalid":
        envelope["structured_output"] = {"level": "nonsense"}
    sys.stdout.write(json.dumps(envelope))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
