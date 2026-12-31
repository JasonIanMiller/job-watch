"""The day report: what the watch did on one day, on one page.

    python -B -m jobwatch.day [--date YYYY-MM-DD] [--text] [--no-open]

Read-only. It works from copies: a snapshot of the store held in memory, the log, the
rate-limit headers of the newest recording, and a temp copy of the Watch workbook. It
writes one file, the page in the local `day` folder, and makes no vendor, Claude, or
mailbox call. The scheduled task never loads this module.

Every time shown is in your time zone. For a past day, anything known only from later
is labeled "as of now".
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import webbrowser
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import budget, config, runner, schedule, workbooks
from .paths import Paths, SyncFolderError, build_paths
from .screen.request import location_line
from .search.jsearch import H_LIMIT, H_REMAINING
from .store import SCHEMA_VERSION, Store
from .util import atomic_write_text, one_line, parse_iso, use_zone, utcnow, zone

GRACE = dt.timedelta(minutes=15)          # one task interval: later than this is late
RUN = '& "$env:LOCALAPPDATA\\job-watch\\venv\\Scripts\\python.exe" -B -m jobwatch'
CLEAR_HOLD_TODO = ("Read the used count on the RapidAPI dashboard. If it equals the local "
                   "count, or is 1 lower, clear the hold with the command below. Otherwise "
                   "see README, Troubleshooting.")
CLEAR_HOLD_COMMAND = f"{RUN} credits --live --clear-hold"
CHECK_COMMAND = f"{RUN} check --live"
GUESS = "no reason logged; the PC was probably off, asleep, or signed out (guess)"
ADDED_LATER = "Not run: this run time may have been added later (guess)"


class DayError(RuntimeError):
    """The report can't be made, or part of it can't be read."""


# --- what a report is ---------------------------------------------------------

@dataclass
class Problem:
    what: str
    over: str = ""                        # how it ended; '' while it is still open
    todo: str = ""
    command: str = ""

    @property
    def open(self) -> bool:
        return not self.over


@dataclass
class Section:
    title: str
    columns: tuple = ()
    rows: list[tuple] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Report:
    date: dt.date
    made_at: dt.datetime
    today: bool
    problems: list[Problem]
    other_log: list[str]                  # log warnings that are no reason for ATTENTION
    sections: list[Section]

    @property
    def status(self) -> str:
        if not self.problems:
            return "OK so far today: no problems found" if self.today \
                else "OK: no problems found that day"
        still = sum(p.open for p in self.problems)
        return f"ATTENTION: {_n(len(self.problems), 'problem')}, {still} still open"

    def section(self, title: str) -> Section:
        return next(s for s in self.sections if s.title == title)


def _n(count: int, noun: str, plural: str = "") -> str:
    return f"{count} {noun if count == 1 else plural or noun + 's'}"


# --- reading, never writing ---------------------------------------------------

def snapshot(path: Path) -> Store:
    """The store as it is now, copied into memory over a read-only connection. The
    live file is never opened with Store(), which writes to it."""
    path = Path(path)
    if not path.is_file():
        raise DayError(f"There is no database at {path}.")
    try:
        source = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            version = source.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise DayError(f"The database (version {version}) is newer than this report.")
            store = Store(":memory:")
            source.backup(store.db)
        finally:
            source.close()
        store.db.execute("PRAGMA query_only = ON")
    except sqlite3.Error as exc:
        raise DayError(f"The database couldn't be read ({exc}). Try again after the next "
                       "run, which repairs an unfinished write.") from exc
    return store


@dataclass(frozen=True)
class Entry:
    at: dt.datetime
    text: str


def read_log(folder: Path) -> tuple[list[Entry], bool]:
    """(every line, oldest first; whether the log has rolled over)."""
    entries, rolled = [], (Path(folder) / "watch.log.1").exists()
    for name in ("watch.log.1", "watch.log"):
        try:
            raw = (Path(folder) / name).read_bytes()
        except FileNotFoundError:
            continue
        for line in raw.decode("utf-8", errors="replace").splitlines():
            stamp, _, text = line.partition(" ")
            try:
                moment = parse_iso(stamp)
            except ValueError:
                continue
            if moment and text:
                entries.append(Entry(moment, text))
    entries.sort(key=lambda e: e.at)
    return entries, rolled


# Get- cmdlets only: this reads the task and never changes it.
_TASK_SCRIPT = (
    "$t = Get-ScheduledTask -TaskName job-watch -ErrorAction Stop; "
    "$i = $t | Get-ScheduledTaskInfo -ErrorAction Stop; "
    "$when = { param($d) if ($d) { $d.ToString('o') } }; "
    "[pscustomobject]@{ state = [string]$t.State; result = [int64]$i.LastTaskResult; "
    "missed = $i.NumberOfMissedRuns; last = (& $when $i.LastRunTime); "
    "next = (& $when $i.NextRunTime) } | ConvertTo-Json -Compress")


def read_task() -> dict:
    shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) \
        / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    # A PowerShell 7 module path, inherited, breaks Windows PowerShell's own modules.
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    try:
        done = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command",
                               _TASK_SCRIPT], capture_output=True, text=True, timeout=60,
                              env=env, creationflags=subprocess.CREATE_NO_WINDOW)
        if done.returncode:
            raise DayError(one_line(done.stderr, 200) or f"exit code {done.returncode}")
        return json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise DayError(f"{type(exc).__name__}: {one_line(exc, 200)}") from exc


# --- one day's facts ----------------------------------------------------------

class _Day:
    def __init__(self, paths: Paths, date: dt.date, now: dt.datetime, store: Store):
        self.paths, self.date, self.now, self.store = paths, date, now, store
        self.sources, self.sources_error = None, ""
        try:
            self.sources = config.load_sources(paths.sources)
        except config.ConfigError as exc:
            self.sources_error = one_line(exc, 300)
        self.window = self.sources.window if self.sources else runner.FALLBACK_WINDOW
        use_zone(self.window.tz)
        self.start = dt.datetime(date.year, date.month, date.day, tzinfo=zone())
        following = date + dt.timedelta(days=1)
        self.end = dt.datetime(following.year, following.month, following.day, tzinfo=zone())
        self.today = now < self.end
        self.moment = min(now, self.end)           # the day is judged as of this
        self.entries, self.rolled = read_log(paths.log_dir)
        self.lines = [e for e in self.entries if self.start <= e.at < self.end]
        self.installed = store.get_time("installed_at")
        self.runs = [dict(r) | {"slot": parse_iso(r["slot"]), "at": parse_iso(r["started_at"])}
                     for r in store.rows("SELECT * FROM runs ORDER BY id")]
        self.matches = {r["id"]: r for r in store.rows(
            "SELECT * FROM matches WHERE watch_id IS NOT NULL")}
        reason, until = store.get("vendor_hold", ""), store.get_time("vendor_hold_until")
        # runner.active_hold() would clear an expired hold; this only reads it.
        self.hold = "" if reason and until and now >= until else reason
        self.hold_until = until if self.hold else None

    def clock(self, moment: dt.datetime) -> str:
        """HH:MM on the report's own day, else with the date."""
        here = moment.astimezone(zone())
        return here.strftime("%H:%M" if here.date() == self.date else "%Y-%m-%d %H:%M")

    def later(self, moment: dt.datetime) -> str:
        return self.clock(moment) + self.as_of_now(moment)

    def as_of_now(self, moment: dt.datetime | None = None) -> str:
        known_later = not self.today if moment is None else moment >= self.end
        return " (as of now)" if known_later else ""

    def rows(self, table: str) -> list[sqlite3.Row]:
        """That table's rows stamped on this day."""
        return self.store.rows(f"SELECT * FROM {table} WHERE at >= ? AND at < ? ORDER BY id",
                               self.start, self.end)

    def ran_later(self, query_id: str, after: dt.datetime) -> dt.datetime | None:
        """The query's first good run after a moment."""
        return min((r["at"] for r in self.runs if r["query_id"] == query_id and r["ok"]
                    and r["at"] > after), default=None)

    def screened_later(self, after: dt.datetime, match_id: int | None = None):
        found = self.store.row(
            "SELECT MIN(at) FROM claude_calls WHERE outcome = 'ok' AND at > ?"
            + (" AND match_id = ?" if match_id else ""),
            after, *([match_id] if match_id else []))
        return parse_iso(found[0])

    def got_past(self, after: dt.datetime, task: dict | None) -> str:
        """Proof that a run after `after` got through, or ''. A run that hits a config
        error never reads the tracker, so a later read shows the config loads."""
        for entry in self.entries:
            if entry.at > after and (_RAN.match(entry.text) or _SCREENED.match(entry.text)):
                return f"A later run searched, {self.later(entry.at)}."
        read = self._tracker_read()
        if read and read > after and not any(
                e.at >= read and _BROKEN.match(e.text) for e in self.entries):
            return f"A later run got through, {self.later(read)}."
        last = parse_iso((task or {}).get("last"))
        if last and last > after and task["result"] == 0:
            return f"A later run finished normally, {self.later(last)}."
        return ""

    def _tracker_read(self) -> dt.datetime | None:
        stamp = str(self.store.get("pipeline_read", ""))[:16]      # "2026-12-03 14:15 CST: ..."
        try:
            return dt.datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=zone())
        except ValueError:
            return None


# --- the log's wording (tests/test_day.py checks it against the real runner) ----

_MISMATCH = "credit count mismatch, vendor calls held: "
_HELD = "no paid calls: held: "
_PAUSED = "no paid calls: paused"
_BUDGET = "no paid calls: budget check: "
_CONFIG = "config error: "
_CRASH = "tick failed: "
_RAN = re.compile(r"query .+?: \d+ results")
_FAILED = re.compile(r"query .+? failed: (.*)")
_SCREENED = re.compile(r"(W\d+) screened: (\w+) \(")
_SCREEN_FAILED = re.compile(r"(W\d+) screen failed: (.*)")
_USAGE = re.compile(r"usage limit: (\d+) postings wait")
_BROKEN = re.compile(f"{_CONFIG}|{_CRASH}")
_STOPPED = re.compile(r"screener unavailable: |billing-source check refused: "
                      r"|\d+ screens failed in a row")
_KNOWN = re.compile("|".join((
    r"query .+?: ", r"query .+? failed: ", _MISMATCH, r"no paid calls: ", _CONFIG, _CRASH,
    r"vendor count is ", r"W\d+ screened: ", r"W\d+ screen failed: ", r"usage limit: ",
    r"\w+ message (not )?delivered", r"testplan: ", _STOPPED.pattern)))


def _other_log(day: _Day) -> list[str]:
    """Lines nothing else on the page covers, so a new or reworded one still shows."""
    times: dict[str, list] = {}
    for entry in day.lines:
        if not _KNOWN.match(entry.text):
            times.setdefault(one_line(entry.text, 200), []).append(entry.at)
    return [f"{text} ({day.clock(at[0])})" if len(at) == 1 else
            f"{text} ({len(at)} times, last {day.clock(at[-1])})" for text, at in times.items()]


def _repeated(day: _Day, prefix: str) -> list[tuple[str, list[dt.datetime]]]:
    """The day's lines with that prefix, grouped by what follows it."""
    found: dict[str, list] = {}
    for entry in day.lines:
        if entry.text.startswith(prefix):
            found.setdefault(entry.text[len(prefix):], []).append(entry.at)
    return list(found.items())


def _span(day: _Day, times: list[dt.datetime]) -> str:
    """'2 runs, 12:00 to 12:15'"""
    text = f"{_n(len(times), 'run')}, {day.clock(times[0])}"
    return text + (f" to {day.clock(times[-1])}" if len(times) > 1 else "")


# --- holds --------------------------------------------------------------------

@dataclass
class _Hold:
    reason: str
    start: dt.datetime | None
    carried: bool = False
    ticks: list[dt.datetime] = field(default_factory=list)
    resumed: dt.datetime | None = None


def _holds(day: _Day) -> list[_Hold]:
    """Every stretch of held runs. A clearing isn't logged, so a stretch ends with its
    last held run, and the next search shows it was over by then."""
    found: list[_Hold] = []
    current, failed = None, {}
    for entry in day.lines:
        failure = _FAILED.match(entry.text)
        if entry.text.startswith(_MISMATCH):
            current = _Hold("credit count mismatch: " + entry.text[len(_MISMATCH):], entry.at)
            found.append(current)
        elif entry.text.startswith(_HELD):
            reason = entry.text[len(_HELD):]
            if current is None or current.resumed or current.reason != reason:
                carried = _held_before(day, reason)
                current = _Hold(reason, failed.get(reason, entry.at), carried and not found)
                found.append(current)
            current.ticks.append(entry.at)
        elif failure:                      # a quota error starts a hold without saying so
            failed[f"vendor quota or rate limit ({failure[1]})"] = entry.at
        elif _RAN.match(entry.text) and current and not current.resumed:
            current.resumed = entry.at
    if day.today and day.hold and not any(h.resumed is None for h in found):
        found.append(_Hold(day.hold, None))
    return found


def _held_before(day: _Day, reason: str) -> bool:
    """Whether the last word before this day was that same hold. It can be the line that
    started it, if the PC slept until morning."""
    start = "credit count mismatch: "
    same = {_HELD + reason}
    if reason.startswith(start):
        same.add(_MISMATCH + reason[len(start):])
    for entry in reversed(day.entries):
        if entry.at < day.start:
            if entry.text in same:
                return True
            if _RAN.match(entry.text):
                return False
    return False


def _hold_problems(day: _Day, holds: list[_Hold]) -> list[Problem]:
    problems = []
    for hold in holds:
        since = "since an earlier day" if hold.carried else \
            f"from {day.clock(hold.start)}" if hold.start else "now"
        runs = (f"{_n(len(hold.ticks), 'held run')}, last held run {day.clock(hold.ticks[-1])}"
                if hold.ticks else "no held run logged yet")
        problem = Problem(f"Held {since}: {hold.reason}. {runs}.")
        problems.append(problem)
        again = hold.resumed or next((e.at for e in day.entries
                                      if e.at >= day.end and _RAN.match(e.text)), None)
        if again:
            problem.over = f"Searches ran again {day.later(again)}."
        elif hold is not holds[-1]:
            problem.over = "A different hold followed it."
        elif not day.hold:
            problem.over = f"No hold is in force now{day.as_of_now()}."
        elif day.hold_until:
            problem.todo = (f"Nothing for now: it lifts by itself "
                            f"{day.clock(day.hold_until)}.")
        else:
            problem.todo, problem.command = CLEAR_HOLD_TODO, CLEAR_HOLD_COMMAND
    return problems


# --- searches -----------------------------------------------------------------

def _hold_kind(reason: str) -> str:
    return re.split(r"\s*[:(]", reason, maxsplit=1)[0]


def _why(day: _Day, slot: dt.datetime, until: dt.datetime) -> str:
    """Why nothing ran between a due time and the next one, from the log."""
    for entry in day.lines:
        if not slot <= entry.at < until:
            continue
        text = entry.text
        if text.startswith(_HELD):
            return f"held ({_hold_kind(text[len(_HELD):])})"
        if text.startswith(_MISMATCH):
            return "held (credit count mismatch)"
        for prefix, reason in ((_PAUSED, "paused"), (_BUDGET, "budget check refused"),
                               (_CONFIG, "config error"), (_CRASH, "the run crashed")):
            if text.startswith(prefix):
                return reason
    if day.rolled and day.entries[0].at > slot:
        return "the log no longer covers that time"
    return GUESS


_MISSED_TODO = {
    "held": "The next run after the hold ends catches up.",
    "paused": "If you didn't mean to pause, set paused = false in the sources file.",
    "budget": "See the budget refusal above.",
    "config": "Fix the config error above.",
    "the run": "See the crash above.",
}


def _outcome(day: _Day, run: dict) -> str:
    """How one search that did run went, against its scheduled time."""
    when = day.clock(run["at"])
    if run["slot"] < day.start:
        return f"Failed catch-up {when}" if not run["ok"] else f"Catch-up: ran {when}"
    late = run["at"] - run["slot"] >= GRACE
    if not run["ok"]:
        return f"Failed {when}" + (" (late)" if late else "")
    return f"Late: ran {when}" if late else "On time"


def _searches(day: _Day) -> tuple[Section, list[Problem]]:
    section = Section("Searches", ("Scheduled", "Search", "Result", "Found"))
    ran = [r for r in day.runs if day.start <= r["at"] < day.end]
    if day.installed is None or day.installed >= day.end:
        section.notes.append("The watch wasn't installed yet that day.")
        return section, []

    rows, shown, missed, counts = [], set(), [], Counter()

    def add(slot, query_id, result, found=""):
        rows.append((slot, len(rows), (day.clock(slot), query_id, result, found)))

    def found_text(run):
        return one_line(run["error"], 200) if not run["ok"] else \
            f"{_n(run['results'], 'result')}, {run['new_matches']} new" \
            + (f"; {one_line(run['error'], 200)}" if run["error"] else "")

    queries = day.sources.queries if day.sources else ()
    if not schedule.is_window_day(day.date, day.window):
        queries = ()
    for query in queries:
        slots = sorted(schedule.at(day.date, hhmm, day.window) for hhmm in query.runs)
        mine = [r for r in day.runs if r["query_id"] == query.id]
        for index, slot in enumerate(slots):
            if slot < day.installed:
                continue
            counts["scheduled"] += 1
            run = next((r for r in mine if r["slot"] == slot), None)
            if run and run["at"] < day.end:
                shown.add(run["id"])
                add(slot, query.id, _outcome(day, run), found_text(run))
                continue
            if slot > day.now:
                counts["not due yet"] += 1
                add(slot, query.id, "Not due yet")
                continue
            newer = next((r for r in mine if slot < r["at"] < day.end and r["slot"] > slot),
                         None)
            if newer:
                counts["replaced by a later run"] += 1
                add(slot, query.id, f"Replaced by the {day.clock(newer['at'])} run")
                continue
            if day.now - slot < GRACE:
                counts["waiting for the next run"] += 1
                add(slot, query.id, "Due, waiting for the next run")
                continue
            why = _why(day, slot, slots[index + 1] if index + 1 < len(slots) else day.moment)
            if run:                                        # caught up on a later day
                counts["not run"] += 1
                missed.append((query.id, slot, why, run["at"]))
                add(slot, query.id, f"Not run that day: {why}; ran {day.later(run['at'])}")
                continue
            first = min((r["slot"] for r in mine
                         if schedule.local(r["slot"], day.window).strftime("%H:%M")
                         == schedule.local(slot, day.window).strftime("%H:%M")), default=None)
            if why == GUESS and first and first >= day.end:
                counts["possibly added later"] += 1
                add(slot, query.id, ADDED_LATER)
                continue
            counts["not run"] += 1
            missed.append((query.id, slot, why, day.ran_later(query.id, slot)))
            add(slot, query.id, f"Not run: {why}")

    for run in ran:                                 # catch-ups, and queries since removed
        if run["id"] not in shown:
            known = run["slot"] < day.start or not day.sources
            add(run["slot"], run["query_id"],
                _outcome(day, run) + ("" if known else " (not in today's sources file)"),
                found_text(run))
    section.rows = [row for _, _, row in sorted(rows)]

    late = sum(r["ok"] and r["at"] - r["slot"] >= GRACE for r in ran)
    bad = sum(not r["ok"] for r in ran)
    line = f"{_n(len(ran), 'search', 'searches')} ran"
    if ran:
        line += f": {len(ran) - late - bad} on time, {late} late" \
                + (f", {bad} failed" if bad else "")
    if counts["scheduled"]:
        rest = [f"{counts[k]} {k}" for k in ("replaced by a later run", "not run",
                "waiting for the next run", "not due yet", "possibly added later") if counts[k]]
        line += f". {_n(counts['scheduled'], 'time was', 'times were')} scheduled" \
                + (f": {', '.join(rest)}" if rest else "")
    if day.sources_error:
        section.notes.append("What was due can't be worked out, because the sources file "
                             "can't be read now. These are the searches that ran.")
    elif not schedule.is_window_day(day.date, day.window):
        section.notes.append(f"No searches are scheduled on a {day.date:%A}.")
    if ran or not section.notes:
        section.notes.append(line + ".")
    if not day.today and queries:
        section.notes.append(f"Run times come from the sources file as it is now "
                             f"(v{day.sources.version}), not as it was that day.")
    if day.rolled and day.entries and day.entries[0].at > day.start:
        section.notes.append(f"The log starts {day.clock(day.entries[0].at)}; anything "
                             "earlier is gone.")

    problems = []
    for run in ran:
        if run["error"]:
            again = day.ran_later(run["query_id"], run["at"])
            problems.append(Problem(
                f"Search failed: {run['query_id']}, {day.clock(run['at'])}: "
                f"{one_line(run['error'], 200)}.",
                over=f"It worked {day.later(again)}." if again else "",
                todo="The next scheduled time tries again."))
    for why in dict.fromkeys(m[2] for m in missed):
        mine = [m for m in missed if m[2] == why]
        names = ", ".join(f"{query_id} {day.clock(slot)}" for query_id, slot, _, _ in mine)
        again = [m[3] for m in mine]
        problems.append(Problem(
            f"{_n(len(mine), 'due search', 'due searches')} didn't run ({names}): {why}.",
            over=f"Every one has run since, the last {day.later(max(again))}."
            if all(again) else "",
            todo=next((text for start, text in _MISSED_TODO.items() if why.startswith(start)),
                      "Make sure the PC is on, you're signed in, and the job-watch task is "
                      "Ready. The next run inside the window catches up.")))
    return section, problems


# --- crashes, config errors, budget refusals ----------------------------------

def _log_problems(day: _Day, task: dict | None) -> list[Problem]:
    problems = []
    for text, times in _repeated(day, _CRASH):
        problems.append(Problem(
            f"A run crashed ({_span(day, times)}): {text}.", day.got_past(times[-1], task),
            "See README, Troubleshooting. The log has the same line and no more."))
    for text, times in _repeated(day, _CONFIG):
        problems.append(Problem(
            f"Config error ({_span(day, times)}): {text}.", day.got_past(times[-1], task),
            "Fix the file it names, then run the check below.", CHECK_COMMAND))
    if day.today and day.sources_error and not any("sources file" in p.what for p in problems):
        problems.append(Problem(f"The sources file can't be read now: {day.sources_error}.",
                                "", "Fix the file, then run the check below.", CHECK_COMMAND))
    return problems


def _budget_problems(day: _Day, passes_now: bool | None) -> list[Problem]:
    refused = _repeated(day, _BUDGET)
    over = ""
    if refused:
        last = max(times[-1] for _, times in refused)
        again = next((e.at for e in day.entries if e.at > last and _RAN.match(e.text)), None)
        over = f"Searches ran again {day.later(again)}." if again else \
            f"The check passes now{day.as_of_now()}." if passes_now else ""
        spans = [t for _, times in refused for t in times]
        what = (f"The budget check refused paid calls ({_span(day, sorted(spans))}): "
                f"{refused[-1][0]}.")
    elif day.today and passes_now is False:
        what = "The budget check refuses paid calls now. See Credits."
    else:
        return []
    return [Problem(what, over, "Extra run times are the usual cause. Compare the sources "
                    "file with the check below.", CHECK_COMMAND)]


# --- credits ------------------------------------------------------------------

def _newest_header(day: _Day, before: dt.datetime):
    """(saved at, limit, remaining) from the newest recording that has both. Nothing
    else in a recording is used: the rest is posting text."""
    found = []
    for path in day.paths.recordings.glob("*.json"):
        try:
            moment = dt.datetime.strptime(path.stem.rsplit("__", 1)[-1], "%Y%m%dT%H%M%S%fZ")
        except ValueError:
            continue
        moment = moment.replace(tzinfo=dt.timezone.utc)
        if moment < before:
            found.append((moment, path))
    for moment, path in sorted(found, reverse=True):
        try:
            headers = json.loads(path.read_text(encoding="utf-8"))["headers"]
            return moment, int(headers[H_LIMIT]), int(headers[H_REMAINING])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def _compare_header(day: _Day, header, reset: str) -> tuple[str, str]:
    """(what the page says, the mismatch or ''), counted as of that header."""
    moment, limit, remaining = header
    cycle = budget.cycle_at(moment, day.sources, reset)
    if cycle is None:
        return "Can't be compared: the quota cycle is unknown", ""
    used, failed = day.store.credits_between(cycle.start_at, moment + dt.timedelta(seconds=1))
    counts = f"vendor {limit - remaining}, local {used}, at {day.clock(moment)}"
    mismatch = budget.reconcile(used, failed, limit, remaining, day.sources.plan.monthly_quota)
    if mismatch:
        return f"DISAGREES: {mismatch} ({counts})", mismatch
    behind = budget.vendor_behind(used, limit, remaining)
    if behind:
        return (f"{behind} behind, which is allowed up to {failed + budget.LAG_ALLOWANCE} "
                f"({counts})"), ""
    return f"Agrees ({counts})", ""


def _credits(day: _Day, holds: list[_Hold]) -> tuple[Section, list[Problem], bool | None]:
    """(section, problems, whether the budget check passes now)."""
    section = Section("Credits", ("Measure", "Value"))
    used, failed = day.store.credits_between(day.start, day.end)
    section.rows.append(("Used that day",
                         str(used) + (f" ({failed} on failed calls)" if failed else "")))
    if day.sources is None:
        section.notes.append("The rest needs the sources file, which can't be read now.")
        return section, [], None

    reset = runner.reset_time(day.store, day.sources)

    def check(moment):
        cycle = budget.cycle_at(moment, day.sources, reset)
        spent = day.store.credits_between(cycle.start_at, moment)[0] if cycle else 0
        attempts: dict[str, dt.datetime] = {}
        for run in day.runs:
            if run["at"] < moment:
                attempts[run["query_id"]] = max(run["at"], attempts.get(run["query_id"],
                                                                       run["at"]))
        return budget.check(moment, day.sources, spent, attempts, reset)

    status, problems = check(day.moment), []
    if status.cycle:
        cycle = status.cycle
        section.rows += [
            ("Used this cycle", f"{status.used} of {status.quota} (cycle {cycle.start} to "
                                f"{cycle.end}, resets {cycle.reset_time})"),
            ("Left", str(status.left)),
            ("Projected", f"{status.projected_at_cycle_end} at cycle end ({status.projected} "
                          f"more scheduled); {status.projected_at_cycle_end + status.reserve} "
                          f"of {status.quota} with the {status.reserve}-credit reserve")]
    if not status.ok:
        section.rows.append(("Budget check", f"REFUSES: {status.reason}"))
    if not day.today:
        section.notes.append("Cycle figures are as of the end of that day.")

    header = _newest_header(day, day.moment)
    if header is None:
        section.rows.append(("Newest vendor header", "None saved"))
    else:
        text, mismatch = _compare_header(day, header, reset)
        section.rows.append(("Newest vendor header", text))
        already = any("mismatch" in h.reason and not h.resumed for h in holds)
        if mismatch and not already:
            newest = _newest_header(day, day.now)
            now_ok = not day.today and not _compare_header(day, newest, reset)[1]
            problems.append(Problem(
                f"Credit mismatch in the newest vendor header: {mismatch}.",
                "The newest header agrees (as of now)." if now_ok else "",
                "Compare the used count on the RapidAPI dashboard with the local count. See "
                "README, Troubleshooting."))
    late = sum(r["kind"] == "vendor_undercount" for r in day.rows("events"))
    if late:
        section.notes.append(f"The vendor's count ran behind on {_n(late, 'call')} that day, "
                             "within the allowance. Nothing stopped.")
    return section, problems, status.ok if day.today else check(day.now).ok


# --- postings screened --------------------------------------------------------

def _screened(day: _Day) -> tuple[Section, list[Problem]]:
    section = Section("Postings screened", ("Watch ID", "Label", "Company", "Title", "Location"))
    said = {}                                       # the label given that day, from the log
    for entry in day.lines:
        match = _SCREENED.match(entry.text)
        if match:
            said[match[1]] = match[2]
    calls: dict[int, dict] = {}
    for call in day.rows("claude_calls"):
        calls.setdefault(call["match_id"], {}).setdefault(call["at"], []).append(call["outcome"])

    problems, counts, failures = [], Counter(), 0
    for match_id, ticks in calls.items():
        row = day.matches.get(match_id)
        if row is None:
            continue
        watch_id = row["watch_id"]
        good = any("ok" in outcomes for outcomes in ticks.values())
        # Both tries of one run share its time: a retry that worked is no failure.
        bad = [at for at, outcomes in ticks.items()
               if "ok" not in outcomes and set(outcomes) != {"usage_limit"}]
        if good:
            label = said.get(watch_id) or row["label"] or "Unlabeled"
            text = label
            if watch_id in said:
                if row["label"] and row["label"] != label:
                    text += f" (now {row['label']})"
            elif not day.start <= (parse_iso(row["screened_at"]) or day.end) < day.end:
                text += " (as of now)"
            counts[label] += 1
        elif bad:
            text = "Failed"
            failures += 1
        else:
            continue                                # only a usage limit: it still waits
        section.rows.append((watch_id, text, row["company"], row["title"],
                             location_line(row)))
        if bad:
            problems.append(_failed_screen(day, row, parse_iso(bad[-1])))

    order = [*config.LABELS, *(k for k in counts if k not in config.LABELS)]
    line = f"{sum(counts.values())} screened"
    if counts:
        line += ": " + ", ".join(f"{counts[k]} {k}" for k in order if counts[k])
    section.notes.append(line + (f"; {failures} failed" if failures else "") + ".")
    if day.today:
        waiting = sum(r["screen_status"] == "pending" and r["state"] == "Open"
                      and not r["pipeline_match"] for r in day.matches.values())
        if waiting:
            section.notes.append(f"{_n(waiting, 'posting')} waiting to be screened.")
    quotes = sum(r["kind"] == "screener_error" for r in day.rows("events"))
    if quotes:
        section.notes.append(f"{_n(quotes, 'quote')} not found in the posting it came from.")
    return section, problems + _stopped_screens(day)


def _failed_screen(day: _Day, row, moment: dt.datetime) -> Problem:
    """The log's short category only: the stored error can quote the posting."""
    category = ""
    for entry in day.lines:
        match = _SCREEN_FAILED.match(entry.text)
        if match and match[1] == row["watch_id"] and entry.at >= moment:
            category = f": {one_line(match[2], 80)}"
            break
    again = day.screened_later(moment, row["id"])
    over = f"Screened {day.later(again)}." if again else \
        f"The posting is no longer open{day.as_of_now()}." if row["state"] != "Open" else ""
    return Problem(f"Screen failed: {row['watch_id']}, {day.clock(moment)}{category}.", over,
                   "The next run that searches tries it again. After 2 failed runs it alerts "
                   "as Check, and only rescreen tries again.")


def _stopped_screens(day: _Day) -> list[Problem]:
    problems = []
    for entry in day.lines:
        limit = _USAGE.match(entry.text)
        if not limit and not _STOPPED.match(entry.text):
            continue
        again = day.screened_later(entry.at)
        over = f"Screening worked again {day.later(again)}." if again else ""
        if limit:
            problems.append(Problem(
                f"The Claude usage limit stopped screening at {day.clock(entry.at)}; "
                f"{_n(int(limit[1]), 'posting')} had to wait.", over,
                "Nothing: screening resumes by itself in the next window."))
        else:
            problems.append(Problem(
                f"Screening stopped at {day.clock(entry.at)}: {one_line(entry.text, 200)}.",
                over, "See README, Troubleshooting. Check that Claude Code is signed in."))
    return problems


# --- messages -----------------------------------------------------------------

def _messages(day: _Day) -> tuple[Section, list[Problem]]:
    section = Section("Messages", ("Time", "Type", "Subject", "Delivered"))
    everything = day.store.rows("SELECT * FROM messages ORDER BY id")
    todays = [m for m in everything if day.start <= parse_iso(m["at"]) < day.end]
    used, shown, failed = set(), [], {}
    for message in todays:
        # The store has when the run started; the log has when the message went out.
        text = one_line(f"{message['kind']} message delivered: {message['subject']}"
                        if message["ok"] else
                        f"{message['kind']} message not delivered; will retry: "
                        f"{message['error']}", 500)
        started = parse_iso(message["at"])
        logged = next((e for e in day.entries if id(e) not in used and e.at >= started
                       and e.at - started < dt.timedelta(hours=3)
                       and e.text[:60] == text[:60]), None)
        when = started
        if logged:
            used.add(id(logged))
            when = logged.at
        if message["ok"]:
            state = "Yes"
        else:
            state = f"No: {one_line(message['error'], 200)}"
            failed.setdefault((message["kind"], message["watch_ids"]), []).append(
                (when, message))
        shown.append((when, message["id"], (day.clock(when), message["kind"].capitalize(),
                                            message["subject"], state)))
    section.rows = [row for _, _, row in sorted(shown, key=lambda s: s[:2])]
    good = sum(bool(m["ok"]) for m in todays)
    section.notes.append(f"{good} delivered, {len(todays) - good} not." if todays
                         else "No messages that day.")

    problems = []
    for (kind, ids), tries in failed.items():
        when, last = tries[-1]
        over = _delivered_later(day, everything, last)
        problems.append(Problem(
            f"The {kind} message at {day.clock(tries[0][0])} wasn't delivered"
            + (f" ({len(tries)} tries)" if len(tries) > 1 else "")
            + f": {one_line(last['error'], 200)}.", over, "The next run tries again."))
    note, problem = _summary(day, everything, any(kind == "summary" for kind, _ in failed))
    if note:
        section.notes.append(note)
    return section, problems + ([problem] if problem else [])


def _delivered_later(day: _Day, messages: list, failed) -> str:
    wanted = {w for w in (failed["watch_ids"] or "").split(",") if w}
    for message in messages:
        if message["ok"] and message["kind"] == failed["kind"] and message["id"] > failed["id"] \
                and wanted <= set((message["watch_ids"] or "").split(",")):
            return f"Delivered {day.later(parse_iso(message['at']))}."
    waiting = any(r["alert_due"] and not r["alerted_at"] for r in day.matches.values()
                  if r["watch_id"] in wanted)
    if wanted and not waiting:
        return f"Those postings are no longer waiting to alert{day.as_of_now()}."
    return ""


def _summary(day: _Day, messages: list, tried: bool) -> tuple[str, Problem | None]:
    """(a note, or a problem when the day's summary never went out that day)."""
    if not schedule.is_window_day(day.date, day.window):
        return "", None
    hhmm = day.window.daily_summary
    slot = schedule.at(day.date, hhmm, day.window)
    if day.installed is None or slot < day.installed:
        return "", None
    sent = min((parse_iso(m["at"]) for m in messages if m["kind"] == "summary" and m["ok"]
                and parse_iso(m["at"]) >= slot), default=None)
    if sent and sent < day.end:
        late = sent - slot >= GRACE
        return (f"The {day.clock(slot)} daily summary went out late, {day.clock(sent)}."
                if late else ""), None
    if day.now < slot + GRACE:
        return f"The daily summary is due {day.clock(slot)}.", None
    if tried:
        return "", None                             # the failed message already says it
    return "", Problem(
        f"The {day.clock(slot)} daily summary didn't go out that day.",
        f"One went out {day.later(sent)}." if sent else "",
        "Make sure the PC is on, you're signed in, and the job-watch task is Ready. The next "
        "run sends it.")


# --- outcomes -----------------------------------------------------------------

def _outcomes(day: _Day) -> Section:
    section = Section("Outcomes recorded",
                      ("Time", "Posting", "Outcome", "Reason", "Your note (as of now)"))
    notes, unreadable = {}, ""
    try:
        with tempfile.TemporaryDirectory(prefix="jobwatch-day-") as folder:
            decisions = workbooks.read_decisions(day.paths.watch_workbook, Path(folder))
        if decisions is None:
            unreadable = "The Watch workbook wasn't found, so your notes aren't shown."
        else:
            notes = {d.watch_id: d.note for d in decisions}
    except workbooks.WorkbookReadError as exc:
        unreadable = f"Your notes couldn't be read: {one_line(exc, 200)}."

    history: dict[int, list] = {}
    for event in day.store.rows("SELECT * FROM state_history ORDER BY id"):
        history.setdefault(event["match_id"], []).append(event)
    found, counts, reasons = [], Counter(), Counter()
    for match_id, events in history.items():
        row = day.matches.get(match_id)
        if row is None:
            continue
        for moment, outcome, reason in _day_outcomes(day, events):
            dismissal = outcome in ("Dismissed", "Reason changed")
            if outcome.startswith("Dismissed"):
                counts["dismissed"] += 1
                reasons[reason] += 1
            counts[outcome] += 1
            if dismissal and row["dismiss_reason"] != reason:
                reason += f" (now {row['dismiss_reason']})" if row["dismiss_reason"] \
                    else " (since cleared)"
            note = notes.get(row["watch_id"], "")
            if dismissal and not unreadable and row["watch_id"] not in notes:
                note = "(not in the workbook now)"
            found.append((moment, row["watch_id"], (
                day.clock(moment), f"{row['watch_id']} {row['company']}: {row['title']}",
                outcome, reason, note)))
    section.rows = [row for _, _, row in sorted(found, key=lambda f: f[:2])]
    why = ", ".join(f"{k} {v}" for k, v in reasons.most_common())
    section.notes.append(f"{counts['dismissed']} dismissed" + (f" ({why})" if why else "")
                         + f", {counts['Promoted']} promoted, {counts['Expired']} expired.")
    if unreadable:
        section.notes.append(unreadable)
    return section


def _day_outcomes(day: _Day, events: list) -> list[tuple[dt.datetime, str, str]]:
    """One posting's outcomes on this day. A dismissal writes 'Dismiss set' and then
    'Dismissed': it is one dismissal. A new reason on a dismissed posting is a change."""
    found, state = [], None
    is_set, reason = False, None                    # the Dismiss value in force
    first = change = cleared = None
    last_reason = ""                                # the last one set on this day
    for event in events:
        moment = parse_iso(event["at"])
        here = day.start <= moment < day.end
        kind = event["state"]
        if kind == "Dismiss cleared":
            is_set, reason = False, None
            cleared = moment if here else cleared
        elif kind == "Dismiss set" or (kind == "Dismissed" and not is_set):
            if here and not is_set:
                first, cleared = first or moment, None
            elif here and event["reason"] != reason:
                change = moment
            is_set, reason = True, event["reason"]
            if here:
                last_reason = reason
        if kind in ("Dismiss set", "Dismiss cleared"):
            continue
        if here and kind != state and kind in ("In Pipeline", "Expired"):
            label = "Promoted" if kind == "In Pipeline" else kind
            if label not in (f[1] for f in found):
                found.append((moment, label, ""))
        state = kind
    if first:
        found.append((first, "Dismissed, then cleared" if cleared else "Dismissed",
                      last_reason or ""))
    elif cleared:
        found.append((cleared, "Dismissal cleared", ""))
    elif change:
        found.append((change, "Reason changed", last_reason or ""))
    return found


# --- the task -----------------------------------------------------------------

_RESULTS = {0: "finished normally", 1: "a config error or a crash", 267009: "running now",
            267011: "has never run", 267014: "was stopped before it finished"}


def _task(day: _Day, task: dict | None, unread: str) -> tuple[Section, list[Problem]]:
    section = Section("Task", ("Measure", "Value"))
    if not day.today:
        section.notes.append("Not shown for a past day: Windows gives only the current state.")
        return section, []
    if task is None:
        section.notes.append("The task couldn't be read.")
        return section, [Problem(f"The job-watch task couldn't be read: {unread}.", "",
                                 "Open Task Scheduler and look for job-watch.")]
    result = task["result"]
    meaning = _RESULTS.get(result, f"error {result & 0xFFFFFFFF:#x}")

    def when(key):
        moment = parse_iso(task.get(key))
        return day.clock(moment) if moment else "None"

    section.rows = [("State", task["state"]), ("Last run", when("last")),
                    ("Last result", f"{result} ({meaning})"),
                    ("Missed runs", str(task["missed"])), ("Next run", when("next"))]
    problems = []
    if result not in (0, 267009):
        problems.append(Problem(f"The task's last run ended with result {result} ({meaning}).",
                                "", "See any config error or crash above, then the end of "
                                    "logs\\watch.log."))
    if task["state"] == "Disabled":
        problems.append(Problem("The job-watch task is turned off, so nothing runs.", "",
                                "If you didn't mean to turn it off, turn it on with the "
                                "command below.", "Enable-ScheduledTask -TaskName job-watch"))
    return section, problems


# --- putting it together ------------------------------------------------------

def build(paths: Paths, date: dt.date, now: dt.datetime, read_task=None) -> Report:
    store = snapshot(paths.store)
    try:
        day = _Day(paths, date, now, store)
        task, unread = None, ""
        if day.today:
            try:
                task = (read_task or globals()["read_task"])()
            except DayError as exc:
                unread = str(exc)
        holds = _holds(day)
        searches, search_problems = _searches(day)
        credits, credit_problems, passes_now = _credits(day, holds)
        screened, screen_problems = _screened(day)
        messages, message_problems = _messages(day)
        task_section, task_problems = _task(day, task, unread)
        return Report(
            date=date, made_at=now, today=day.today, other_log=_other_log(day),
            problems=[*_hold_problems(day, holds), *_log_problems(day, task),
                      *_budget_problems(day, passes_now), *search_problems, *screen_problems,
                      *message_problems, *credit_problems, *task_problems],
            sections=[searches, credits, screened, messages, _outcomes(day), task_section])
    finally:
        store.close()


def _title(report: Report) -> str:
    return f"Job Watch: {report.date:%A, %B} {report.date.day}, {report.date.year}"


def _made(report: Report) -> str:
    return (f"Made {report.made_at.astimezone(zone()):%Y-%m-%d %H:%M %Z}. "
            "Read-only: nothing was changed, searched, or sent.")


def _md(value: object) -> str:
    """One line that can't start Markdown structure: titles come from strangers."""
    return re.sub(r"([\\`*_\[\]<>|#])", r"\\\1", one_line(value))


def to_markdown(report: Report) -> str:
    out = [f"# {_title(report)}", "", _made(report), "", f"**{report.status}**", ""]
    for problem in report.problems:
        if problem.open:
            out.append(f"- **OPEN:** {_md(problem.what)} **To do:** {_md(problem.todo)}")
            if problem.command:
                out += ["", "  ```powershell", f"  {problem.command}", "  ```", ""]
        else:
            out.append(f"- **Over:** {_md(problem.what)} {_md(problem.over)} Nothing to do.")
    if report.other_log:
        out += ["", "Other log warnings, not counted as problems:", ""]
        out += [f"- {_md(line)}" for line in report.other_log]
    for section in report.sections:
        out += ["", f"## {section.title}", ""]
        out += [f"{_md(note)}  " for note in section.notes]
        if section.rows:
            out += ["", "| " + " | ".join(section.columns) + " |",
                    "|" + "---|" * len(section.columns)]
            out += ["| " + " | ".join(_md(cell) for cell in row) + " |"
                    for row in section.rows]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip() + "\n"


_CSS = """
:root { color-scheme: light dark; --ink: #1d2530; --soft: #5a6675; --page: #ffffff;
  --line: #d9dfe6; --head: #f3f5f8; --ok: #1c7a43; --over: #8a5a00; --open: #b3261e; }
@media (prefers-color-scheme: dark) { :root { --ink: #e6eaf0; --soft: #9daab9;
  --page: #14181e; --line: #303842; --head: #1c222a; --ok: #5fca8b; --over: #e0a93f;
  --open: #ff8a80; } }
* { box-sizing: border-box; }
body { margin: 0 auto; max-width: 68rem; padding: 2rem 1.25rem 4rem; color: var(--ink);
  background: var(--page); font: 15px/1.5 "Segoe UI", system-ui, sans-serif; }
.top { display: flex; flex-wrap: wrap; gap: .5rem 1rem; align-items: center;
  justify-content: space-between; margin: 0 0 .25rem; }
h1 { font-size: 1.6rem; margin: 0; }
#copy { font: inherit; font-weight: 600; color: var(--page); background: var(--ink);
  border: 0; border-radius: 4px; padding: .4rem .9rem; cursor: pointer; }
#copy:focus-visible { outline: 2px solid var(--over); outline-offset: 2px; }
#text { display: block; width: 100%; height: 14rem; margin: .6rem 0; color: var(--ink);
  background: var(--head); border: 1px solid var(--line); font: 13px/1.45 Consolas, monospace; }
#text[hidden] { display: none; }
h2 { font-size: 1.15rem; margin: 2.25rem 0 .5rem; }
p { margin: .25rem 0; }
.soft { color: var(--soft); }
.status { margin: 1.25rem 0 0; padding: .9rem 1.1rem; border: 1px solid var(--line);
  border-left: 6px solid var(--tone); border-radius: 6px; }
.status > strong { color: var(--tone); font-size: 1.15rem; }
.status ul { margin: .6rem 0 0; padding-left: 1.2rem; }
.status li { margin: .5rem 0; }
.tag { font-weight: 600; }
.tag.open { color: var(--open); } .tag.over { color: var(--over); }
pre { margin: .35rem 0; padding: .5rem .7rem; background: var(--head); border-radius: 4px;
  white-space: pre-wrap; overflow-wrap: anywhere; font: 13px/1.45 Consolas, monospace; }
table { width: 100%; margin-top: .6rem; border-collapse: collapse;
  font-variant-numeric: tabular-nums; }
th, td { padding: .4rem .6rem; border-bottom: 1px solid var(--line); text-align: left;
  vertical-align: top; overflow-wrap: break-word; }
th { background: var(--head); font-weight: 600; }
td:first-child { white-space: nowrap; }
"""


# The page's only script. If the browser refuses to copy, the text appears, already
# selected, to copy by hand.
COPY_SCRIPT = """
(function () {
  var b = document.getElementById('copy'), t = document.getElementById('text');
  var was = b.textContent;
  function say(s) { b.textContent = s; setTimeout(function () { b.textContent = was; }, 2500); }
  function old() {
    var ok = false;
    t.hidden = false; t.focus(); t.setSelectionRange(0, t.value.length);
    try { ok = document.execCommand('copy'); } catch (e) {}
    if (ok) { t.hidden = true; say('Copied'); } else { b.textContent = 'Press Ctrl+C to copy'; }
  }
  b.onclick = function () {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(t.value).then(function () { say('Copied'); }, old);
    } else { old(); }
  };
})();
"""


def to_html(report: Report) -> str:
    def text(value):
        return html.escape(one_line(value))

    tone = "ok" if not report.problems else \
        "open" if any(p.open for p in report.problems) else "over"
    out = ["<!DOCTYPE html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">',
           f"<title>{text(_title(report))}</title>", f"<style>{_CSS}</style>", "</head>",
           "<body>", f'<div class="top"><h1>{text(_title(report))}</h1>'
           '<button id="copy" type="button" aria-live="polite">Copy for Claude</button></div>',
           '<textarea id="text" readonly hidden aria-label="This report as text for Claude">'
           + html.escape(to_markdown(report).rstrip("\n")) + "</textarea>",
           f'<p class="soft">{text(_made(report))}</p>',
           f'<div class="status" style="--tone: var(--{tone})">',
           f"<strong>{text(report.status)}</strong>"]
    if report.problems:
        out.append("<ul>")
        for problem in report.problems:
            if problem.open:
                out.append(f'<li><span class="tag open">Open:</span> {text(problem.what)}'
                           f"<br><b>To do:</b> {text(problem.todo)}"
                           + (f"<pre>{html.escape(problem.command)}</pre>"
                              if problem.command else "") + "</li>")
            else:
                out.append(f'<li><span class="tag over">Over:</span> {text(problem.what)}'
                           f"<br>{text(problem.over)} Nothing to do.</li>")
        out.append("</ul>")
    out.append("</div>")
    if report.other_log:
        out.append('<p class="soft">Other log warnings, not counted as problems:</p><ul>')
        out += [f"<li>{text(line)}</li>" for line in report.other_log]
        out.append("</ul>")
    for section in report.sections:
        out.append(f"<h2>{text(section.title)}</h2>")
        out += [f"<p>{text(note)}</p>" for note in section.notes]
        if section.rows:
            out.append("<table><thead><tr>"
                       + "".join(f"<th>{text(c)}</th>" for c in section.columns)
                       + "</tr></thead><tbody>")
            out += ["<tr>" + "".join(f"<td>{text(cell)}</td>" for cell in row) + "</tr>"
                    for row in section.rows]
            out.append("</tbody></table>")
    return "\n".join([*out, f"<script>{COPY_SCRIPT}</script>", "</body>", "</html>"]) + "\n"


# --- command line -------------------------------------------------------------

def _say(text: str) -> None:
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "replace").decode("ascii"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="jobwatch.day", description="What the watch did on one day. Read-only.")
    parser.add_argument("--date", help="YYYY-MM-DD (default: today)")
    parser.add_argument("--text", action="store_true",
                        help="print the report as Markdown; save and open nothing")
    parser.add_argument("--no-open", action="store_true",
                        help="save the page without opening the browser")
    parser.add_argument("--home", type=Path, help="local store folder")
    parser.add_argument("--files", type=Path,
                        help="the folder with sources.toml and rulebook.md")
    args = parser.parse_args(argv)

    try:
        paths = build_paths(live=True, local_home=args.home, files=args.files)
    except SyncFolderError as exc:
        _say(f"The report couldn't be made. {exc}")
        return 1
    try:
        use_zone(config.load_sources(paths.sources).window.tz)
    except config.ConfigError:                      # the report itself says what's wrong
        use_zone(runner.FALLBACK_WINDOW.tz)
    now = utcnow()
    today = now.astimezone(zone()).date()
    try:
        date = dt.date.fromisoformat(args.date) if args.date else today
    except ValueError:
        _say(f"'{args.date}' is not a date. Use YYYY-MM-DD.")
        return 2
    if date > today:
        _say(f"{date} hasn't happened yet.")
        return 2
    try:
        report = build(paths, date, now)
        if args.text:
            _say(to_markdown(report).rstrip("\n"))
            return 0
        page = paths.data_dir / "day" / f"{date}.html"
        atomic_write_text(page, to_html(report))
    except (DayError, OSError) as exc:
        _say(f"The report couldn't be made. {exc}")
        return 1
    _say(f"{report.status}\nSaved: {page}")
    if not args.no_open:
        webbrowser.open(page.as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
