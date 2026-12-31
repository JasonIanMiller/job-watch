"""The vendor test plan.

Each call in test_plan.toml is one page (1 credit), runs once, and counts against
[plan] test_reserve. Responses are recorded; nothing is ingested, so no Watch ID,
posting file, or alert comes out of it. Run one step at a time and read the
result before the next.

A test call is not a scheduled run, so the budget check's projection of future
runs does not apply to it; the reserve and the monthly quota do.
"""

from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import json
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import detect, runner, schedule
from .config import DATE_POSTED, ConfigError, Query, Rulebook, Sources
from .search import QuotaError, SearchError, SearchRequest, build_request
from .store import Store
from .util import fmt_local, one_line

_OVERRIDES = ("text", "remote_only", "date_posted", "radius_km")
_KEYS = frozenset(("id", "step", "purpose", "query", "next_page_of") + _OVERRIDES)


@dataclass(frozen=True)
class Call:
    id: str
    step: int
    purpose: str
    query: str = ""               # a query from the sources file
    next_page_of: str = ""        # an earlier call whose cursor this one follows
    overrides: tuple = ()         # ((key, value), ...)


def load_plan(path: Path) -> list[Call]:
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    calls, seen = [], set()
    for index, raw in enumerate(data.get("call", []), 1):
        where = f"{path}: [[call]] #{index}"
        unknown = sorted(set(raw) - _KEYS)
        if unknown:
            raise ConfigError(f"{where}: unknown key(s) {unknown}")
        call = Call(
            id=str(raw.get("id", "")), step=raw.get("step", 0),
            purpose=str(raw.get("purpose", "")), query=str(raw.get("query", "")),
            next_page_of=str(raw.get("next_page_of", "")),
            overrides=tuple((k, raw[k]) for k in _OVERRIDES if k in raw))
        if not call.id or call.id in seen:
            raise ConfigError(f"{where}: needs a unique id")
        if not isinstance(call.step, int) or call.step < 1:
            raise ConfigError(f"{where}: step must be a positive whole number")
        if call.next_page_of:
            if call.next_page_of not in seen or call.query or call.overrides:
                raise ConfigError(f"{where}: next_page_of names an earlier call and "
                                  "takes no query settings of its own")
        elif not (call.query or dict(call.overrides).get("text")):
            raise ConfigError(f"{where}: needs query, text, or next_page_of")
        if dict(call.overrides).get("date_posted", "today") not in DATE_POSTED:
            raise ConfigError(f"{where}: date_posted must be one of {list(DATE_POSTED)}")
        seen.add(call.id)
        calls.append(call)
    if not calls:
        raise ConfigError(f"{path}: no [[call]] blocks")
    return calls


def _recorded_cursor(folder: Path, query_id: str) -> str:
    """The cursor in the newest first-page recording for a query, or ''."""
    for path in sorted(Path(folder).glob(f"{query_id}__*.json"), reverse=True):
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("page", 1) != 1:
                continue
            return str(saved["response"]["data"].get("cursor") or "")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return ""


def request_for(call: Call, calls: list[Call], sources: Sources, rulebook: Rulebook,
                day: dt.date, recordings: Path) -> SearchRequest:
    """The exact request a call sends. A next page without its cursor yet has
    cursor == ''."""
    if call.next_page_of:
        first = next(c for c in calls if c.id == call.next_page_of)
        base = request_for(first, calls, sources, rulebook, day, recordings)
        return dataclasses.replace(base, page=base.page + 1,
                                   cursor=_recorded_cursor(recordings, base.query_id))
    if call.query:
        query = next((q for q in sources.queries if q.id == call.query), None)
        if query is None:
            raise ConfigError(f"test plan {call.id}: no query '{call.query}' in the "
                              "sources file")
    else:
        query = Query(id="", label="", text="", remote_only=False,
                      date_posted="today", runs=())
    if call.overrides:
        # An overridden call is not that query: its own recording name.
        query = dataclasses.replace(query, id=f"test-{call.id}", **dict(call.overrides))
        if "text" in dict(call.overrides):
            query = dataclasses.replace(query, fallback=None, use_fallback=False)
    return build_request(query, sources, rulebook, day)


def _ledger(store: Store, sources: Sources, now: dt.datetime) -> int:
    """Test-plan credits spent in the current quota cycle."""
    cycle = runner.current_cycle(store, sources, now)
    return store.scalar("SELECT COALESCE(SUM(credits), 0) FROM credits "
                        "WHERE query_id LIKE 'test:%' AND at >= ? AND at < ?",
                        cycle.start_at, cycle.end_at) or 0


def status_of(store: Store | None, call: Call) -> str:
    if store is None:
        return "not run"
    rows = store.rows("SELECT ok FROM credits WHERE query_id = ?", f"test:{call.id}")
    if any(r["ok"] for r in rows):
        return "done"
    return f"failed {len(rows)}x" if rows else "not run"


def blocked(store: Store, sources: Sources, now: dt.datetime, call: Call,
            retry: bool) -> str:
    """'' when the call may be made, else why not."""
    plan = sources.plan
    if plan.paused:
        return "paused = true"
    if runner.current_cycle(store, sources, now) is None:
        return ("set [plan] quota_reset (and quota_reset_day for a subscription month) "
                "in the sources file")
    hold = runner.active_hold(store, now)
    if hold:
        return f"vendor hold: {hold}"
    state = status_of(store, call)
    if state == "done":
        return "already done"
    if state == "failed 1x" and not retry:
        return "failed once; --only " + call.id + " --retry allows the 1 retry"
    if state.startswith("failed") and state != "failed 1x":
        return "failed twice: no more attempts"
    if _ledger(store, sources, now) + 1 > plan.test_reserve:
        return f"the test reserve ({plan.test_reserve}) is spent"
    used, _ = runner.cycle_usage(store, sources, now)
    if used + 1 > plan.monthly_quota:
        return "monthly quota reached"
    return ""


def describe(request: SearchRequest, params: dict) -> str:
    shown = dict(params)
    if request.page > 1:
        shown["cursor"] = "<from the earlier page>"
    return "  ".join(f"{k}={v!r}" for k, v in shown.items())


def report_result(found, sources: Sources, rulebook: Rulebook, now: dt.datetime) -> list[str]:
    """What the smoke and OR tests need to see. Vendor text is untrusted: one
    line each, printed only."""
    posted = sorted(p.posted_at for p in found.postings if p.posted_at)
    passing = [p for p in found.postings if not detect.prefilter(p, rulebook, sources)]
    full_text = sum(1 for p in found.postings if len(p.description) >= 600)
    hits = collections.Counter(
        tag["company"] for p in found.postings
        for tag in detect.tag_referrals(p.company, [link.url for link in p.links], sources))
    lines = [
        f"results {len(found.postings)} (malformed {found.malformed}); full page "
        f"{'yes' if found.full_page else 'no'}; cursor {'yes' if found.cursor else 'no'}",
        f"full descriptions {full_text}/{len(found.postings)}; pass the pre-filter "
        f"{len(passing)}/{len(found.postings)}; with a posted time {len(posted)}",
    ]
    if posted:
        lines.append(f"posted {fmt_local(posted[0])} to {fmt_local(posted[-1])}")
    lines.append("referral matches: "
                 + (", ".join(f"{k} {v}" for k, v in sorted(hits.items())) or "none"))
    for p in found.postings:
        where = ", ".join(x for x in (p.city, p.state) if x) or p.location_text or "no location"
        lines.append("  " + one_line(
            f"{'pass' if p in passing else 'drop'} | {p.title} | {p.company} | {where}"
            f"{' | remote' if p.is_remote else ''}", 160))
    if found.quota_limit is None or found.quota_remaining is None:
        lines.append("quota headers: NOT FOUND under the expected names")
    else:
        lines.append(f"vendor quota: {found.quota_remaining} of {found.quota_limit} left")
    if found.quota_reset_seconds is not None:
        reset = now + dt.timedelta(seconds=found.quota_reset_seconds)
        lines.append(f"vendor reset: in {found.quota_reset_seconds} s = {fmt_local(reset)}")
    return lines


def run(calls: list[Call], selected: list[Call], *, store: Store, adapter,
        sources: Sources, rulebook: Rulebook, recordings: Path, now_fn, say,
        retry: bool = False) -> int:
    """Make the selected calls in order. Stops at the first refusal, failure, or
    surprise. Returns the number of calls made."""
    services = runner.Services(search=adapter, notifier=None, caller_factory=None,
                               live=True, log=say)
    made = 0
    for call in selected:
        now = now_fn()
        if status_of(store, call) == "done":
            say(f"{call.id}: already done, skipped")
            continue
        reason = blocked(store, sources, now, call, retry)
        if reason:
            say(f"{call.id}: not made: {reason}")
            break
        day = schedule.local(now, sources.window).date()
        request = request_for(call, calls, sources, rulebook, day, recordings)
        if call.next_page_of and not request.cursor:
            say(f"{call.id}: not made: {call.next_page_of} left no cursor")
            continue
        say(f"\n{call.id} (step {call.step}): {call.purpose}")
        say(f"  query={request.text!r}")
        ledger_id = f"test:{call.id}"
        try:
            found = adapter.search(request)
        except SearchError as exc:
            runner._count_credits(store, ledger_id, exc.credits, False, str(exc), now)
            if isinstance(exc, QuotaError):
                until = schedule.next_window_start(now, sources.window)
                runner.set_hold(store, f"vendor quota or rate limit ({exc})", until)
            store.commit()
            say(f"{call.id}: FAILED: {one_line(str(exc), 300)}. Stopped.")
            break
        runner._count_credits(store, ledger_id, found.credits_used, True, None, now)
        made += 1
        store.commit()
        for line in report_result(found, sources, rulebook, now):
            say("  " + line)
        if not runner._reconcile(store, services, sources, found, now):
            store.commit()
            say("Stopped: fix the credit count before the next call.")
            break
        if found.quota_limit is None or found.quota_remaining is None:
            say("Stopped: the rate-limit header names need checking (see the recording).")
            break
        if found.malformed and not found.postings:
            say("Stopped: no result could be parsed; check the field names.")
            break
    say(f"\n{made} call(s) made; test reserve used this cycle: "
        + (f"{_ledger(store, sources, now_fn())} of {sources.plan.test_reserve}"
           if sources.plan.quota_reset != "unconfirmed" else "unknown (reset unconfirmed)"))
    return made
