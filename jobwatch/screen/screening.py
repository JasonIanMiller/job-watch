"""Screen new candidates within the daily cap."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass

from .. import avoid, lifecycle, schedule
from ..config import Rulebook, Sources
from ..store import Store
from ..util import one_line
from . import labels, request

MAX_FAILED_RUNS = 2
# Postings failing back to back mean the screener is broken, not the postings.
BREAKER = 3
LIMIT_KEY = "screen_blocked_until"


@dataclass
class ScreenReport:
    screened: int = 0
    failed: int = 0
    gave_up: int = 0
    overflow: int = 0
    quote_failures: int = 0
    schema_failures: int = 0
    usage_limit: bool = False
    skipped: str = ""


def candidates(store: Store) -> list:
    """Open, new, and not in your tracker (a near match still screens).
    Oldest first, so overflow is never starved."""
    return store.rows(
        "SELECT * FROM matches WHERE watch_id IS NOT NULL AND state = 'Open' "
        "AND (pipeline_match IS NULL OR pipeline_match LIKE 'Possible%') "
        "AND screen_status IN ('pending', 'failed') AND failed_runs < ? "
        "ORDER BY first_seen, id", MAX_FAILED_RUNS)


def calls_today(store: Store, sources: Sources, now: dt.datetime) -> int:
    window = sources.window
    today = schedule.local(now, window).date()
    start = schedule.at(today, "00:00", window)
    return store.scalar("SELECT COUNT(*) FROM claude_calls WHERE at >= ?", start)


def _log_call(store, now, row, caller, result, rulebook, outcome):
    store.insert("claude_calls", at=now, match_id=row["id"], model=caller.model,
                 effort=caller.effort, outcome=outcome, input_tokens=result.input_tokens,
                 output_tokens=result.output_tokens, cost_usd=result.cost_usd,
                 duration_ms=result.duration_ms, rulebook=rulebook.stamp,
                 error=one_line(result.error, 300) or None)


def _decide_alert(store, row_id, sources, composed):
    row = store.match(row_id)
    wanted = lifecycle.alert_set(row, sources, store.query_ids(row_id))
    reason = lifecycle.no_alert_reason(row, composed["label"], wanted)
    if row["alerted_at"]:
        reason = "already alerted"           # a re-screen never alerts twice
    store.update_match(row_id, alert_due=int(not reason), no_alert_reason=reason or None)


def screen_pending(store: Store, sources: Sources, rulebook: Rulebook, caller,
                   now: dt.datetime, log=lambda text: None,
                   only: set[str] | None = None) -> ScreenReport:
    """`only` limits the run to those Watch IDs (the re-screen command)."""
    report = ScreenReport()
    waiting = candidates(store)
    if only is not None:
        waiting = [r for r in waiting if r["watch_id"] in only]
    if not waiting:
        return report
    if caller is None:
        report.skipped = "screener not configured: [screening] model and effort are unset"
        report.overflow = len(waiting)
        return report
    blocked = store.get_time(LIMIT_KEY)
    if blocked and now < blocked:
        report.skipped = "usage limit reached: screening resumes in the next window"
        report.overflow = len(waiting)
        return report
    ok, detail = caller.billing_check()
    store.set("billing_check", f"{'ok' if ok else 'REFUSED'}: {detail}")
    if not ok:
        report.skipped = f"billing-source check refused: {detail}"
        report.overflow = len(waiting)
        log(report.skipped)
        return report

    used = calls_today(store, sources, now)
    cap = sources.screening.daily_cap
    in_a_row = 0
    for position, row in enumerate(waiting):
        if used >= cap:
            report.overflow = len(waiting) - position
            log(f"daily screening cap {cap} reached; {report.overflow} wait")
            break
        if in_a_row >= BREAKER:
            report.overflow = len(waiting) - position
            report.skipped = f"{BREAKER} screens failed in a row; stopped for this run"
            log(report.skipped)
            break

        link = store.apply_link(row["id"])
        job = request.build(row, link, rulebook)
        data, last_error = None, ""
        for _ in range(2):                       # one retry
            if used >= cap:
                break
            result = caller.call(job.system, job.user, job.schema)
            used += 1
            if result.usage_limit:
                _log_call(store, now, row, caller, result, rulebook, "usage_limit")
                resume = schedule.next_window_start(now, sources.window)
                store.set(LIMIT_KEY, resume.astimezone(dt.timezone.utc).isoformat(
                    timespec="seconds"))
                store.event(now, "usage_limit", result.error)
                report.usage_limit = True
                break
            problems = request.validate(result.data, job.schema) if result.ok else []
            if result.ok and not problems:
                _log_call(store, now, row, caller, result, rulebook, "ok")
                data = result.data
                break
            last_error = result.error or "; ".join(problems[:3])
            if result.ok:
                report.schema_failures += 1
                result.error = last_error
            _log_call(store, now, row, caller, result, rulebook,
                      "invalid" if result.ok else "failed")
        store.commit()
        if report.usage_limit:
            report.overflow = len(waiting) - position
            log(f"usage limit: {report.overflow} postings wait for the next window")
            break

        if data is None:
            if not last_error:
                continue                         # the cap ran out before a try
            in_a_row += 1
            _record_failure(store, row, rulebook, caller, now, last_error, report)
            # The full error stays in the store: it can quote the posting.
            log(f"{row['watch_id']} screen failed: {one_line(last_error.split(':')[0], 80)}")
        else:
            in_a_row = 0
            _record_screen(store, row, data, job, sources, rulebook, caller, now, report)
            log(f"{row['watch_id']} screened: {store.match(row['id'])['label']} "
                f"({one_line(row['title'], 80)})")
        store.commit()
    return report


def _record_screen(store, row, data, job, sources, rulebook, caller, now, report):
    hits = avoid.listed(row["company"], rulebook.companies)
    composed = labels.compose(data, job.quote_source, rulebook, hits)
    report.screened += 1
    report.quote_failures += len(composed["errors"])
    for error in composed["errors"]:
        store.event(now, "screener_error", f"{row['watch_id']}: {error}")
    store.update_match(
        row["id"], screen_status="screened", label=composed["label"],
        screen={"data": data, "composed": composed, "companies": hits,
                "model": caller.model, "effort": caller.effort},
        screened_at=now, rulebook=rulebook.stamp, packet_dirty=1)
    _decide_alert(store, row["id"], sources, composed)


def _record_failure(store, row, rulebook, caller, now, error, report):
    runs = row["failed_runs"] + 1
    report.failed += 1
    if row["screen"] and json.loads(row["screen"]).get("composed"):
        # A failed re-screen never replaces a good screen; rescreen again to retry.
        store.update_match(row["id"], screen_status="screened", failed_runs=0)
        return
    changes = {"screen_status": "failed", "failed_runs": runs, "rulebook": rulebook.stamp}
    if runs >= MAX_FAILED_RUNS:
        # A broken screener must not hide a match: show it and alert it.
        report.gave_up += 1
        in_pipeline = lifecycle.is_in_pipeline(row)
        changes.update(
            label="Check", screened_at=now, packet_dirty=1,
            screen={"data": None, "composed": None, "companies": [],
                    "model": caller.model, "effort": caller.effort,
                    "error": one_line(error, 300)},
            alert_due=int(not in_pipeline),
            no_alert_reason="already in your tracker" if in_pipeline else None)
    store.update_match(row["id"], **changes)
