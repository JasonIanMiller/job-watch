"""The headless Claude Code call, its child environment, and the billing check.

Every flag on a screening call is in Claude Code's CLI reference. `auth status --json`
isn't: the reference says plain `auth status` already prints JSON. The calibration smoke
calls (`calibrate smoke`) show whether your version still accepts the screening flags.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

EXE_OVERRIDE = "JOB_WATCH_CLAUDE_EXE"
PLANS = ("pro", "max", "ultra")
_NEEDS_EXE = ("this needs claude.exe, from the native Windows install of Claude Code. An npm "
              "install runs through a .cmd file, which drops most of a long prompt")
# Anything that could change who pays or where the call goes.
_STRIP_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "CLAUDECODE", "CLOUD_ML_", "VERTEX_",
                   "AWS_BEARER_TOKEN_BEDROCK")
_MAX_COMMAND_CHARS = 32_000
_USAGE_LIMIT = re.compile(
    r"(usage|session|weekly|5-hour|five-hour|rate)[ _-]?limit|limit reached"
    r"|hit your .{0,30}limit|out of (extra )?usage|credit balance is too low",
    re.IGNORECASE)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ClaudeError(RuntimeError):
    pass


@dataclass
class CallResult:
    ok: bool
    data: dict | None = None
    error: str = ""
    usage_limit: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    duration_ms: int | None = None
    models: tuple[str, ...] = field(default_factory=tuple)
    envelope: dict | None = None      # the parsed result object, for the smoke call


def find_claude() -> str:
    override = os.environ.get(EXE_OVERRIDE)
    if override:
        return override
    # Only ever claude.exe: Windows runs a .cmd file through cmd.exe, which cuts the
    # rules off at the first line break.
    found = shutil.which("claude.exe")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "claude.exe"
    if fallback.exists():
        return str(fallback)
    if shutil.which("claude"):
        raise ClaudeError(f"Claude Code is installed, but not as claude.exe: {_NEEDS_EXE}")
    raise ClaudeError(f"claude.exe not found: {_NEEDS_EXE}")


def child_env(effort: str | None, base: dict | None = None) -> dict:
    source = os.environ if base is None else base
    env = {k: v for k, v in source.items()
           if not k.upper().startswith(_STRIP_PREFIXES)}
    env["DISABLE_AUTOUPDATER"] = "1"        # a screen must never update the CLI
    if effort:
        env["CLAUDE_CODE_EFFORT_LEVEL"] = effort   # outranks --effort
    return env


def command(exe: str, model: str, system: str, schema: dict) -> list[str]:
    launcher = [sys.executable, "-B", exe] if exe.lower().endswith(".py") else [exe]
    cmd = launcher + [
        "-p",
        "--model", model,
        "--output-format", "json",
        "--json-schema", json.dumps(schema, separators=(",", ":")),
        "--system-prompt", system,
        "--tools", "",
        "--strict-mcp-config",
        "--safe-mode",                       # no CLAUDE.md, memory, hooks, or plugins
        "--setting-sources", "project,local",   # the working folder is empty
        "--disable-slash-commands",
        "--no-session-persistence",
        # 1 can fail with error_max_turns; 3 leaves room for the model to correct an
        # invalid structured answer.
        "--max-turns", "3",
    ]
    if len(subprocess.list2cmdline(cmd)) > _MAX_COMMAND_CHARS:
        raise ClaudeError("the command line is too long for Windows: the rulebook's "
                          "sections 1-5 have outgrown --system-prompt")
    return cmd


def _envelope(stdout: str) -> dict:
    body = json.loads(stdout)
    if isinstance(body, list):
        body = next((e for e in reversed(body)
                     if isinstance(e, dict) and e.get("type") == "result"), None)
    if not isinstance(body, dict):
        raise ValueError("no result object")
    return body


def _structured(envelope: dict) -> dict:
    found = envelope.get("structured_output")
    if isinstance(found, dict):
        return found
    text = re.sub(r"```(?:json)?", "", str(envelope.get("result") or ""))
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in the result")
    found = json.loads(text[start:end + 1])
    if not isinstance(found, dict):
        raise ValueError("the result is not an object")
    return found


def parse_output(returncode: int, stdout: str, stderr: str, model: str) -> CallResult:
    try:
        envelope = _envelope(stdout)
    except (ValueError, TypeError):
        message = f"{stderr or ''} {stdout or ''}".strip()[:300]
        return CallResult(ok=False, error=f"exit {returncode}: unreadable output: {message}",
                          usage_limit=returncode != 0 and bool(_USAGE_LIMIT.search(message)))

    usage = envelope.get("usage") or {}
    models = tuple(envelope.get("modelUsage") or ())
    tokens_in = [usage.get(k) for k in ("input_tokens", "cache_creation_input_tokens",
                                        "cache_read_input_tokens")]
    result = CallResult(
        ok=False, models=models,
        input_tokens=sum(t for t in tokens_in if t) if any(tokens_in) else None,
        output_tokens=usage.get("output_tokens"),
        cost_usd=envelope.get("total_cost_usd"),
        duration_ms=envelope.get("duration_ms"))
    result.envelope = envelope

    if returncode != 0 or envelope.get("is_error") or envelope.get("subtype") != "success":
        detail = f"{envelope.get('result') or ''} {stderr or ''}".strip()[:300]
        result.error = f"claude reported {envelope.get('subtype') or returncode}: {detail}"
        result.usage_limit = (envelope.get("api_error_status") == 429
                              or bool(_USAGE_LIMIT.search(detail)))
        return result
    # No alias drift: the pinned model must be what ran.
    if models and not any(m == model or m.startswith(model + "-") for m in models):
        result.error = f"asked for {model}, but {', '.join(models)} ran"
        return result
    try:
        result.data = _structured(envelope)
    except ValueError as exc:
        result.error = str(exc)
        return result
    result.ok = True
    return result


class ClaudeCaller:
    """One configured screener. `live` must be set to run anything but a .py
    stand-in, so a test or dry run can't reach the real CLI by accident."""

    def __init__(self, *, model: str, effort: str, timeout_s: int, cwd: Path,
                 exe: str | None = None, live: bool = False):
        self.exe = exe or find_claude()
        if not live and not self.exe.lower().endswith(".py"):
            raise ClaudeError("a real claude executable needs live mode")
        if not self.exe.lower().endswith((".exe", ".py")):
            raise ClaudeError(f"{self.exe} is not claude.exe: {_NEEDS_EXE}")
        self.model = model
        self.effort = effort
        self.timeout_s = timeout_s
        self.cwd = Path(cwd)

    def _run(self, cmd: list[str], *, stdin: str | None, effort: str | None,
             timeout: int) -> subprocess.CompletedProcess:
        self.cwd.mkdir(parents=True, exist_ok=True)
        extra = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, cwd=self.cwd,
                              env=child_env(effort), creationflags=_NO_WINDOW, **extra)

    def call(self, system: str, user: str, schema: dict) -> CallResult:
        try:
            cmd = command(self.exe, self.model, system, schema)
            done = self._run(cmd, stdin=user, effort=self.effort, timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            return CallResult(ok=False, error=f"timed out after {self.timeout_s}s")
        except (OSError, ClaudeError) as exc:
            return CallResult(ok=False, error=f"could not run claude: {exc}")
        return parse_output(done.returncode, done.stdout, done.stderr, self.model)

    def billing_check(self) -> tuple[bool, str]:
        """True only when calls bill a Claude Pro, Max, or Ultra sign-in with no API
        key. Uses `claude auth status --json`, which makes no model call. Account
        details in that output are never returned or logged."""
        launcher = ([sys.executable, "-B", self.exe]
                    if self.exe.lower().endswith(".py") else [self.exe])
        try:
            done = self._run(launcher + ["auth", "status", "--json"], stdin=None,
                             effort=None, timeout=60)
            status = json.loads(done.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            return False, f"auth status unavailable ({type(exc).__name__})"
        if not isinstance(status, dict):
            return False, "auth status unreadable"
        method = status.get("authMethod")
        provider = status.get("apiProvider")
        plan = str(status.get("subscriptionType") or "").lower()
        key_source = str(status.get("apiKeySource") or "none").lower()
        detail = f"authMethod={method}, apiProvider={provider}, subscriptionType={plan}"
        if self.exe.lower().endswith(".py"):
            detail = f"STAND-IN claude, not a real check; {detail}"
        if key_source != "none":
            return False, f"an API key source is present ({key_source}); {detail}"
        if method != "claude.ai" or provider != "firstParty" or plan not in PLANS:
            return False, f"not a Pro, Max, or Ultra sign-in: {detail}"
        return True, detail
