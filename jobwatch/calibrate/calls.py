"""Run the calibration calls: resumable, off-hours, spread across 5-hour windows,
stopped by a usage-limit error, with progress in a file.

Every attempt is one line in `calls.jsonl`. A task is finished when one attempt
succeeded or two failed (a failure is data: it counts against the setup). A
usage-limit stop is not an attempt. Nothing here prints posting text.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .. import schedule
from ..config import Rulebook, Window
from ..paths import assert_not_synced
from ..screen import request
from ..util import atomic_write_text, fmt_local, iso, one_line, parse_iso
from . import batching
from .stages import Task

WINDOW_HOURS = 5
MAX_ATTEMPTS = 2
_EPOCH = re.compile(r"\|\s*(\d{9,11})\b")


class NotApproved(RuntimeError):
    pass


# ---- approvals: each is for exactly one stage and one call count

def _approval_path(folder: Path, stage: int) -> Path:
    return Path(folder) / f"stage{stage}.json"


def record_approval(folder: Path, *, stage: int, calls: int, usage_credits: str,
                    note: str = "") -> Path:
    """Your yes to one stage and its exact call count, with what you found when you
    checked your account's usage-credits setting: with credits on, calls past the
    plan's limits can cost money."""
    if not usage_credits.strip():
        raise ValueError("state your account's usage-credits setting, after checking it")
    path = _approval_path(folder, stage)
    atomic_write_text(path, json.dumps(
        {"stage": stage, "calls": calls, "usage_credits": usage_credits, "note": note,
         "recorded_at": iso(dt.datetime.now(dt.timezone.utc))}, indent=1))
    return path


def require_approval(folder: Path, *, stage: int, calls: int) -> dict:
    try:
        saved = json.loads(_approval_path(folder, stage).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise NotApproved(f"stage {stage} has no approval on file: see `calibrate approve`") \
            from None
    if saved.get("calls") != calls:
        raise NotApproved(f"stage {stage} was approved for {saved.get('calls')} calls, "
                          f"not {calls}")
    return saved


# ---- the run folder

class RunDir:
    def __init__(self, path: Path):
        self.path = Path(path)

    @property
    def calls_path(self) -> Path:
        return self.path / "calls.jsonl"

    @property
    def progress_path(self) -> Path:
        return self.path / "progress.json"

    @property
    def state_path(self) -> Path:
        return self.path / "state.json"

    def check_local(self) -> None:
        assert_not_synced(self.path)

    def records(self) -> list[dict]:
        try:
            lines = self.calls_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in lines if line.strip()]

    def append(self, record: dict) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        with open(self.calls_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def progress(self) -> dict:
        return self._read(self.progress_path)

    def state(self) -> dict:
        return self._read(self.state_path)

    def save_state(self, state: dict) -> None:
        atomic_write_text(self.state_path, json.dumps(state, indent=1))

    def save_progress(self, progress: dict) -> None:
        atomic_write_text(self.progress_path, json.dumps(progress, indent=1))

    @staticmethod
    def _read(path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}


def limit_until(message: str, now: dt.datetime) -> dt.datetime:
    """When a usage limit clears: the epoch after a '|' in the message, else one
    5-hour window from now. The message's real form is unverified."""
    found = _EPOCH.search(message or "")
    if found:
        return dt.datetime.fromtimestamp(int(found.group(1)), dt.timezone.utc)
    return now + dt.timedelta(hours=WINDOW_HOURS)


@dataclass
class Outcome:
    made: int = 0
    remaining: int = 0
    stopped_by: str = ""
    usage_limit: bool = False
    next_window: str = ""


def finished_keys(records: list[dict]) -> set[str]:
    ok, failed = set(), {}
    for r in records:
        if r.get("usage_limit"):
            continue
        if r["ok"]:
            ok.add(r["key"])
        else:
            failed[r["key"]] = failed.get(r["key"], 0) + 1
    return ok | {k for k, n in failed.items() if n >= MAX_ATTEMPTS}


def _job(task: Task, entries: dict, rulebook: Rulebook):
    if len(task.ids) == 1:
        entry = entries[task.ids[0]]
        return request.build(entry["row"], entry["apply_link"], rulebook)
    return batching.build([entries[t] for t in task.ids], rulebook)


def _answer(task: Task, job, result) -> tuple[dict, str]:
    """(results by test ID, problem). A problem means the attempt failed."""
    if len(task.ids) == 1:
        problems = request.validate(result.data, job.schema)
        return ({task.ids[0]: result.data}, "") if not problems else \
            ({}, "invalid answer: " + one_line("; ".join(problems[:3]), 240))
    problems = batching.check(result.data, job)
    return (batching.split(result.data), "") if not problems else \
        ({}, "invalid answer: " + one_line("; ".join(problems), 240))


def execute(tasks: list[Task], *, run_dir: RunDir, entries: dict, rulebook: Rulebook,
            build_caller, now_fn, window: Window, calls_per_window: int,
            max_calls: int | None = None, retry_delay: float = 2.0,
            log=lambda text: None, sleep=time.sleep) -> Outcome:
    run_dir.check_local()
    done = finished_keys(run_dir.records())
    pending = [t for t in tasks if t.key not in done]
    outcome = Outcome()
    by_setup: dict[str, dict] = {}
    for task in tasks:
        slot = by_setup.setdefault(task.setup.id, {"done": 0, "total": 0})
        slot["total"] += 1
        slot["done"] += task.key in done
    total = len(tasks)
    finished = sum(t.key in done for t in tasks)

    def write_progress(stopped: str = ""):
        state = run_dir.state()
        run_dir.save_progress({
            "updated": iso(now_fn()), "stage": tasks[0].stage if tasks else None,
            "done": finished, "total": total, "by_setup": by_setup,
            "stopped_by": stopped, "blocked_until": state.get("blocked_until"),
            "window_start": state.get("window_start"),
            "window_calls": state.get("window_calls", 0)})

    def gate() -> str:
        """Why not to make another call right now, or ''."""
        now = now_fn()
        if max_calls is not None and outcome.made >= max_calls:
            return "max_calls"
        if schedule.in_window(now, window):
            return "watch_window"
        state = run_dir.state()
        blocked = parse_iso(state.get("blocked_until"))
        if blocked and now < blocked:
            outcome.next_window = fmt_local(blocked)
            return "usage_limit"
        if blocked:
            state.pop("blocked_until", None)
            run_dir.save_state(state)
        start = parse_iso(state.get("window_start"))
        if start and now >= start + dt.timedelta(hours=WINDOW_HOURS):
            state.update(window_start=None, window_calls=0)
            run_dir.save_state(state)
            start = None
        if start and state.get("window_calls", 0) >= calls_per_window:
            outcome.next_window = fmt_local(start + dt.timedelta(hours=WINDOW_HOURS))
            return "window_cap"
        return ""

    def count_call():
        state = run_dir.state()
        now = now_fn()
        if not state.get("window_start"):
            state.update(window_start=iso(now), window_calls=0)
        state["window_calls"] = state.get("window_calls", 0) + 1
        run_dir.save_state(state)

    callers: dict[str, object] = {}
    stop = ""
    for task in pending:
        job = _job(task, entries, rulebook)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            stop = gate()
            if stop:
                break
            caller = callers.setdefault(task.setup.id, build_caller(task.setup))
            count_call()
            outcome.made += 1
            result = caller.call(job.system, job.user, job.schema)
            now = now_fn()
            record = {
                "key": task.key, "stage": task.stage, "setup": task.setup.id,
                "model": task.setup.model, "effort": task.setup.effort,
                "ids": list(task.ids), "run": task.run, "attempt": attempt,
                "at": iso(now), "ok": False, "usage_limit": bool(result.usage_limit),
                "error": one_line(result.error, 300), "results": {},
                "cost_usd": result.cost_usd, "duration_ms": result.duration_ms,
                "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                "models": list(result.models)}
            if result.usage_limit:
                state = run_dir.state()
                until = limit_until(result.error, now)
                state["blocked_until"] = iso(until)
                run_dir.save_state(state)
                outcome.usage_limit = True
                outcome.next_window = fmt_local(until)
                run_dir.append(record)
                stop = "usage_limit"
                log(f"usage limit at {task.setup.id}; resumes after {outcome.next_window}")
                break
            if result.ok:
                answer, problem = _answer(task, job, result)
                if problem:
                    record["error"] = problem
                else:
                    record.update(ok=True, results=answer)
            run_dir.append(record)
            log(f"{task.setup.id} {','.join(task.ids)} run {task.run}: "
                f"{'ok' if record['ok'] else 'failed'}")
            if record["ok"]:
                break
            if attempt < MAX_ATTEMPTS and retry_delay:
                sleep(retry_delay)
        else:
            stop = ""
        if stop:
            break
        if task.key in finished_keys(run_dir.records()):
            finished += 1
            by_setup[task.setup.id]["done"] += 1
        write_progress()
    outcome.stopped_by = stop
    outcome.remaining = total - finished
    write_progress(stop)
    return outcome
