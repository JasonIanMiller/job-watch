"""The daily summary: heartbeat, credits, counts, feedback, usage."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from . import schedule
from .budget import Budget
from .config import Rulebook, Sources
from .store import Store
from .util import fmt_local, parse_iso

RULE_EDIT_THRESHOLD = 3


@dataclass
class SummaryInput:
    sources: Sources | None
    rulebook: Rulebook | None
    config_errors: list[str]
    budget: Budget | None
    hold: str = ""
    live: bool = False


def _count(store: Store, sql: str, *args) -> int:
    return store.scalar(sql, *args) or 0


def _queries(store: Store, sources: Sources, since: dt.datetime,
             cycle_start: dt.datetime | None) -> list[str]:
    lines = []
    for query in sources.queries:
        success = store.scalar("SELECT MAX(started_at) FROM runs WHERE query_id = ? AND ok = 1",
                               query.id)
        errors = store.rows("SELECT error FROM runs WHERE query_id = ? AND ok = 0 AND "
                            "started_at >= ? ORDER BY id DESC", query.id, since)
        used = _count(store, "SELECT SUM(credits) FROM credits WHERE query_id = ? AND at >= ?",
                      query.id, cycle_start or since)
        line = (f"  {query.id}: last success {fmt_local(success) or 'never'}; "
                f"{len(errors)} error(s); {used} credit(s) this cycle")
        if errors:
            line += f"; latest error: {errors[0]['error']}"
        lines.append(line)
    return lines


def _feedback(store: Store, since: dt.datetime, now: dt.datetime) -> list[str]:
    lines = []
    promoted = _count(store, "SELECT COUNT(DISTINCT match_id) FROM state_history WHERE "
                             "state = 'In Pipeline' AND at >= ?", since)
    expired = _count(store, "SELECT COUNT(DISTINCT match_id) FROM state_history WHERE "
                            "state = 'Expired' AND at >= ?", since)
    dismissed = store.rows("SELECT dismiss_reason AS reason, COUNT(*) AS n FROM matches "
                           "WHERE dismissed_at >= ? GROUP BY dismiss_reason", since)
    reasons = ", ".join(f"{r['reason']} {r['n']}" for r in dismissed) or "none"
    lines.append(f"  promoted {promoted}; dismissed: {reasons}; expired {expired}")
    week = store.rows("SELECT dismiss_reason AS reason, COUNT(*) AS n FROM matches "
                      "WHERE dismissed_at >= ? GROUP BY dismiss_reason HAVING n >= ?",
                      now - dt.timedelta(days=7), RULE_EDIT_THRESHOLD)
    for row in week:
        lines.append(f"  Rule-edit candidate: '{row['reason']}' dismissed {row['n']} times "
                     "in 7 days (nothing changes until you edit the rulebook)")
    return lines


def build(store: Store, data: SummaryInput, now: dt.datetime) -> tuple[str, str]:
    """(subject, body)."""
    since = store.get_time("last_summary_at") or now - dt.timedelta(days=1)
    sources, rulebook, budget = data.sources, data.rulebook, data.budget
    problems = list(data.config_errors)
    if data.hold:
        problems.append(f"vendor calls held: {data.hold}")
    if sources and sources.plan.paused:
        problems.append("paused = true: no vendor or Claude calls")
    if budget and not budget.ok and data.live:
        problems.append(f"budget check refused: {budget.reason}")
    billing = store.get("billing_check", "")
    if billing.startswith("REFUSED"):
        problems.append(f"billing-source check: {billing}")
    failed_writes = _count(store, "SELECT COUNT(*) FROM events WHERE kind = 'write_failed' "
                                  "AND at >= ?", since)
    failed_alerts = _count(store, "SELECT COUNT(*) FROM messages WHERE ok = 0 AND at >= ?",
                           since)
    if failed_writes or failed_alerts:
        problems.append(f"{failed_writes} failed write(s), {failed_alerts} failed message(s)")

    here = fmt_local(now)
    out = [f"Job watch daily summary, {here}", f"Covers since {fmt_local(since)}", ""]
    out += ["PROBLEMS"] if problems else ["No problems recorded."]
    out += [f"  - {p}" for p in problems]

    out += ["", "HEARTBEAT"]
    if sources:
        cycle_start = None
        if budget and budget.cycle:
            cycle_start = budget.cycle.start_at
        out += _queries(store, sources, since, cycle_start)
    last_error = store.row("SELECT at, error FROM claude_calls WHERE outcome != 'ok' "
                           "ORDER BY id DESC LIMIT 1")
    out.append(f"  screener: {store.get('screen_status', 'no screening yet')}")
    if last_error:
        out.append(f"  last screener error: {fmt_local(last_error['at'])} "
                   f"{last_error['error']}")
    out.append(f"  billing-source check: {billing or 'not run'}")
    out.append(f"  tracker read: {store.get('pipeline_read', 'never')}")
    out.append(f"  Watch workbook read: {store.get('workbook_read', 'never')}")
    if rulebook:
        out.append(f"  rulebook {rulebook.stamp}")
        out += [f"  rulebook warning: {w}" for w in rulebook.warnings]
    if sources:
        out.append(f"  sources v{sources.version} {sources.short_hash}")
    out.append(f"  failed writes {failed_writes}; retried writes "
               + str(_count(store, "SELECT COUNT(*) FROM events WHERE kind = 'write_retried' "
                                   "AND at >= ?", since)))

    out += ["", "CREDITS"]
    if budget and budget.cycle:
        out.append(f"  used {budget.used}, left {budget.left}, projected at cycle end "
                   f"{budget.projected_at_cycle_end} of {budget.quota}")
        out.append(f"  cycle {budget.cycle.start} to {budget.cycle.end}, resets "
                   f"{budget.cycle.reset_time} ({budget.cycle.reset}); "
                   f"test reserve {budget.reserve}")
    elif budget:
        out.append(f"  used {budget.used} of {budget.quota}; cycle unknown: {budget.reason}")
    vendor_count = store.get("vendor_count")
    if vendor_count:
        out.append(f"  vendor count at the last call {vendor_count}")
    behind = _count(store, "SELECT COUNT(*) FROM events WHERE kind = 'vendor_undercount' "
                           "AND at >= ?", since)
    if behind:
        calls = _count(store, "SELECT COUNT(*) FROM credits WHERE ok = 1 AND "
                              "query_id != 'manual' AND at >= ?", since)
        out.append(f"  vendor count behind on {behind} of {calls} calls since the last "
                   "summary (within the allowance; nothing stopped)")

    runs = store.row(
        "SELECT COALESCE(SUM(new_matches),0) AS new, COALESCE(SUM(rejected),0) AS rejected, "
        "COALESCE(SUM(merged),0) AS merged, COALESCE(SUM(reposts),0) AS reposts, "
        "COALESCE(SUM(contract_typed),0) AS contract, COALESCE(SUM(full_page),0) AS full, "
        "COALESCE(SUM(malformed),0) AS malformed, COUNT(*) AS runs FROM runs "
        "WHERE started_at >= ?", since)
    screened = _count(store, "SELECT COUNT(*) FROM matches WHERE screened_at >= ? AND "
                             "screen_status = 'screened'", since)
    waiting = _count(store, "SELECT COUNT(*) FROM matches WHERE watch_id IS NOT NULL AND "
                            "state = 'Open' AND screen_status = 'pending'")
    unscreened = _count(store, "SELECT COUNT(*) FROM matches WHERE screen_status = 'failed' "
                               "AND state = 'Open'")
    alerted = {r["label"]: r["n"] for r in store.rows(
        "SELECT label, COUNT(*) AS n FROM matches WHERE alerted_at >= ? GROUP BY label",
        since)}
    out += ["", "COUNTS",
            f"  query runs {runs['runs']}; new matches {runs['new']}; pre-filter rejects "
            f"{runs['rejected']}; merged {runs['merged']}",
            f"  screened {screened}; waiting to screen {waiting}; unscreened after a failure "
            f"{unscreened}",
            f"  alerted: Strong {alerted.get('Strong', 0)}, Check {alerted.get('Check', 0)}, "
            f"Outside {alerted.get('Outside', 0)}",
            f"  reposts {runs['reposts']}; contract-typed postings {runs['contract']}; "
            f"full first pages {runs['full']}; unusable results {runs['malformed']}"]
    copies = store.rows(
        "SELECT m.publisher AS name, COUNT(*) AS n FROM sightings s JOIN matches m ON "
        "m.id = s.match_id WHERE s.seen_at >= ? AND m.reject_reason LIKE 'scraper copy:%' "
        "GROUP BY m.publisher ORDER BY n DESC", since)
    if copies:
        results = _count(store, "SELECT SUM(results) FROM runs WHERE started_at >= ?", since)
        out.append(f"  scraper copies {sum(r['n'] for r in copies)} of {results} results, "
                   "not screened: " + ", ".join(f"{r['name']} {r['n']}" for r in copies))
    quote_failures = _count(store, "SELECT COUNT(*) FROM events WHERE kind = 'screener_error' "
                                   "AND at >= ?", since)
    invalid = _count(store, "SELECT COUNT(*) FROM claude_calls WHERE outcome = 'invalid' "
                            "AND at >= ?", since)
    out.append(f"  screener errors: quote failures {quote_failures}, schema failures {invalid}")

    out += ["", "FEEDBACK"]
    out += _feedback(store, since, now)

    usage = store.row(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens),0) AS tin, "
        "COALESCE(SUM(output_tokens),0) AS tout, COALESCE(SUM(cost_usd),0) AS cost "
        "FROM claude_calls WHERE at >= ?", since)
    out += ["", "CLAUDE USAGE",
            f"  {usage['calls']} call(s); {usage['tin']} input and {usage['tout']} output "
            f"tokens; ${usage['cost']:.2f} estimated at list price (a proxy for plan usage)"]

    new = runs["new"]
    status = f"{len(problems)} problem(s)" if problems else "ok"
    credits = f", {budget.left} credits left" if budget else ""
    subject = f"Job watch summary: {status}, {new} new{credits}"
    return subject, "\n".join(out) + "\n"


def due(store: Store, sources_window, now: dt.datetime) -> dt.datetime | None:
    """The summary slot to send now, if any. Several missed days make one."""
    slot = schedule.latest_slot(now, (sources_window.daily_summary,), sources_window)
    if slot is None:
        return None
    installed = parse_iso(store.get("installed_at"))
    if installed is None or slot < installed:
        return None
    last = parse_iso(store.get("last_summary_slot"))
    if last is not None and last >= slot:
        return None
    return slot
