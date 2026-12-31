"""One tick, the single-instance lock, and the log."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from . import (budget, config, detect, lifecycle, notify, outputs, schedule, summary,
               workbooks)
from .config import ConfigError, Mail, Rulebook, Sources, Window
from .paths import Paths
from .screen import screening
from .search import QuotaError, SearchError, VENDORS, build_request
from .store import Store
from .util import fmt_local, iso, one_line, use_zone, utcnow

# Used only when the sources file can't be read, so the error still reaches you. The blank
# time zone is the PC's own.
FALLBACK_WINDOW = Window("", ("Mon", "Tue", "Wed", "Thu", "Fri"), "07:00", "19:00", "19:00")
_LOG_LIMIT = 5_000_000


@contextlib.contextmanager
def single_instance(path: Path):
    """Yield True with the lock held, or False when another tick holds it. The
    OS drops the lock if the process dies."""
    import msvcrt
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        handle.close()


def file_logger(folder: Path, echo=None):
    """IDs and titles only: never posting text, never secrets."""
    folder = Path(folder)

    def log(text: str) -> None:
        line = f"{iso(utcnow())} {one_line(text, 500)}\n"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / "watch.log"
        with contextlib.suppress(OSError):
            if target.exists() and target.stat().st_size > _LOG_LIMIT:
                target.replace(folder / "watch.log.1")
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(line)
        if echo:
            echo(line.rstrip())

    return log


@dataclass
class Services:
    """What a tick talks to. Tests and dry runs pass stand-ins."""
    search: object                       # .search(request) -> SearchResult
    notifier: object                     # .deliver(message, mail) -> str
    caller_factory: object               # (sources) -> ClaudeCaller | None
    live: bool = False
    log: object = lambda text: None


@dataclass
class TickResult:
    locked_out: bool = False
    config_errors: list[str] = field(default_factory=list)
    ran: list[str] = field(default_factory=list)
    skipped_paid: str = ""
    new_matches: int = 0
    screening: screening.ScreenReport | None = None
    alerted: list[str] = field(default_factory=list)
    summary_sent: bool = False
    pipeline_skipped: bool = False


def tick(paths: Paths, services: Services, now: dt.datetime | None = None) -> TickResult:
    now = now or utcnow()
    result = TickResult()
    with single_instance(paths.lock_file) as held:
        if not held:
            result.locked_out = True
            return result
        store = Store(paths.store)
        try:
            _tick(paths, services, store, now, result)
        except Exception as exc:
            # Task Scheduler runs with no console: leave a trace. The type and
            # place only, since a message could quote posting text.
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            services.log(f"tick failed: {type(exc).__name__} at "
                         f"{Path(frame.filename).name}:{frame.lineno}")
            raise
        finally:
            store.close()
    return result


def _load(paths: Paths) -> tuple[Sources | None, Rulebook | None, list[str]]:
    errors, sources, rulebook = [], None, None
    try:
        sources = config.load_sources(paths.sources)
        if sources.plan.vendor not in VENDORS:
            raise ConfigError(f"unknown search vendor '{sources.plan.vendor}'")
    except ConfigError as exc:
        sources = None
        errors.append(f"sources file: {exc}")
    try:
        rulebook = config.load_rulebook(paths.rulebook)
    except ConfigError as exc:
        errors.append(f"rulebook: {exc}")
    return sources, rulebook, errors


MAX_RESET_SECONDS = 32 * 86400


def reset_time(store: Store | None, sources: Sources) -> str:
    """When in the reset day the quota resets (HH:MM, window timezone):
    [plan] quota_reset_time if set, else the time the vendor's last reset
    header pointed to, else 00:00."""
    if sources.plan.quota_reset_time:
        return sources.plan.quota_reset_time
    seen = store.get_time("vendor_reset_at") if store is not None else None
    if seen is None:
        return "00:00"
    return schedule.local(seen, sources.window).strftime("%H:%M")


def note_vendor_reset(store: Store, found, now: dt.datetime) -> None:
    """Keep the vendor's next reset instant (from its reset header)."""
    seconds = getattr(found, "quota_reset_seconds", None)
    if seconds is None or not 0 < seconds <= MAX_RESET_SECONDS:
        return
    moment = (now + dt.timedelta(seconds=seconds)).replace(second=0, microsecond=0)
    store.set("vendor_reset_at", iso(moment))


def current_cycle(store: Store | None, sources: Sources,
                  now: dt.datetime) -> budget.Cycle | None:
    return budget.cycle_at(now, sources, reset_time(store, sources))


def cycle_usage(store: Store, sources: Sources, now: dt.datetime) -> tuple[int, int]:
    """(credits used, credits on failed calls) in the current quota cycle."""
    cycle = current_cycle(store, sources, now)
    if cycle is None:
        return store.credits_between(now - dt.timedelta(days=31), now + dt.timedelta(days=1))
    return store.credits_between(cycle.start_at, cycle.end_at)


def check_budget(store: Store, sources: Sources, now: dt.datetime) -> budget.Budget:
    used, _ = cycle_usage(store, sources, now)
    return budget.check(now, sources, used, store.last_attempts(),
                        reset_time(store, sources))


def set_hold(store: Store, reason: str, until: dt.datetime | None = None) -> None:
    """Stop vendor calls and screening until `until`, or until you clear it."""
    store.set("vendor_hold", reason)
    store.set("vendor_hold_until", iso(until))
    store.set("vendor_hold_notified", None)


def clear_hold(store: Store) -> None:
    for key in ("vendor_hold", "vendor_hold_until", "vendor_hold_notified"):
        store.set(key, None)


def active_hold(store: Store, now: dt.datetime) -> str:
    reason = store.get("vendor_hold", "")
    until = store.get_time("vendor_hold_until")
    if reason and until and now >= until:
        clear_hold(store)
        return ""
    return reason


def last_mail(store: Store) -> Mail | None:
    """The mailbox from the last sources file that loaded, so an error in that file can
    still be reported. Its password is never in the store."""
    saved = store.get("mail")
    return Mail(**json.loads(saved)) if saved else None


def _send(store: Store, services: Services, kind: str, subject: str, body: str,
          watch_ids: list[str], now: dt.datetime) -> bool:
    mail = last_mail(store)
    if mail is None:
        services.log(f"{kind} message not delivered: no sources file has loaded yet, so "
                     "there is no mailbox to use")
        return False
    message = notify.build_message(subject, body, now, mail.address)
    try:
        services.notifier.deliver(message, mail)
    except (notify.NotifyError, OSError) as exc:
        store.insert("messages", at=now, kind=kind, subject=subject,
                     message_id=message["Message-ID"], watch_ids=",".join(watch_ids),
                     ok=False, error=one_line(str(exc), 200))
        services.log(f"{kind} message not delivered; will retry: {exc}")
        return False
    store.insert("messages", at=now, kind=kind, subject=subject,
                 message_id=message["Message-ID"], watch_ids=",".join(watch_ids), ok=True)
    services.log(f"{kind} message delivered: {subject}")
    return True


def _notify_hold(store: Store, services: Services, now: dt.datetime) -> None:
    """One notice per hold. A failed delivery is tried again at the next tick."""
    reason = active_hold(store, now)
    if not reason or store.get("vendor_hold_notified"):
        return
    subject, body = outputs.hold_notice(reason, store.get_time("vendor_hold_until"))
    if _send(store, services, "hold", subject, body, [], now):
        store.set("vendor_hold_notified", iso(now))
    store.commit()


def _read_workbooks(paths: Paths, sources: Sources, store: Store, services: Services,
                    now: dt.datetime):
    """(tracker rows or None, Watch decisions); both from temp copies. The time in
    `pipeline_read` also shows the day report that this run got through."""
    rows, decisions = None, []
    stamp = fmt_local(now)
    try:
        rows = workbooks.read_pipeline(sources.tracker, paths.temp_dir)
        store.set("pipeline_read", f"{stamp}: {len(rows)} row(s)" if sources.tracker
                  else f"{stamp}: no tracker set")
    except workbooks.WorkbookReadError as exc:
        store.set("pipeline_read", f"{stamp}: FAILED: {one_line(str(exc), 200)}")
        services.log(f"tracker read failed: {exc}")
    try:
        found = workbooks.read_decisions(paths.watch_workbook, paths.temp_dir)
        if found is None:
            store.set("workbook_read", f"{stamp}: no workbook yet")
        else:
            decisions = found
            store.set("workbook_read", f"{stamp}: {len(found)} row(s)")
    except workbooks.WorkbookReadError as exc:
        store.set("workbook_read", f"{stamp}: FAILED: {one_line(str(exc), 200)}")
        services.log(f"Watch workbook read failed: {exc}")
    return rows, decisions


def _maybe_summary(store, services, sources, rulebook, errors, now, result):
    window = sources.window if sources else FALLBACK_WINDOW
    use_zone(window.tz)
    slot = summary.due(store, window, now)
    if slot is None:
        return
    data = summary.SummaryInput(
        sources=sources, rulebook=rulebook, config_errors=errors,
        budget=check_budget(store, sources, now) if sources else None,
        hold=active_hold(store, now), live=services.live)
    subject, body = summary.build(store, data, now)
    if _send(store, services, "summary", subject, body, [], now):
        store.set("last_summary_slot", iso(slot))
        store.set("last_summary_at", iso(now))
        result.summary_sent = True


def _call_vendor(store, services, sources, query, request, now):
    """One page: at most 1 retry, every call counted. Returns (result or None,
    error text, whether more vendor calls may be made this tick)."""
    found, error, keep_going = None, "", True
    for attempt in range(2):
        if services.live:
            used, _ = cycle_usage(store, sources, now)
            if used + request.num_pages > sources.plan.monthly_quota:
                error = "monthly quota reached"
                keep_going = False
                break
        try:
            found = services.search.search(request)
        except QuotaError as exc:
            _count_credits(store, query.id, exc.credits, False, str(exc), now)
            error, keep_going = str(exc), False
            until = schedule.next_window_start(now, sources.window)
            set_hold(store, f"vendor quota or rate limit ({exc})", until)
            break
        except SearchError as exc:
            _count_credits(store, query.id, exc.credits, False, str(exc), now)
            error = str(exc)
            if exc.retryable and attempt == 0:
                continue
            break
        except Exception as exc:       # e.g. the key is missing: no call was made
            error = f"{type(exc).__name__}: {one_line(str(exc), 200)}"
            break
        _count_credits(store, query.id, found.credits_used, True, None, now)
        error = ""
        break
    store.commit()            # the credits stay counted even if parsing later fails
    return found, error, keep_going


def _reconcile(store, services, sources, found, now) -> bool:
    """False on a mismatch: vendor calls stop until you clear it.
    A small undercount is logged and kept for the summary, and nothing stops. The
    vendor's reset header is noted first, so this call's own header sets the cycle
    boundary the count is taken over."""
    if not services.live:
        return True
    note_vendor_reset(store, found, now)
    used, failed = cycle_usage(store, sources, now)
    mismatch = budget.reconcile(used, failed, found.quota_limit, found.quota_remaining,
                                sources.plan.monthly_quota)
    if found.quota_limit is not None and found.quota_remaining is not None:
        store.set("vendor_count", f"({fmt_local(now)}): "
                  f"{found.quota_limit - found.quota_remaining}, local {used}")
    if mismatch:
        set_hold(store, f"credit count mismatch: {mismatch}")
        services.log(f"credit count mismatch, vendor calls held: {mismatch}")
        return False
    behind = budget.vendor_behind(used, found.quota_limit, found.quota_remaining)
    if behind:
        detail = (f"{behind} behind (local {used}, vendor {used - behind}; up to "
                  f"{failed + budget.LAG_ALLOWANCE} allowed)")
        store.event(now, "vendor_undercount", detail)
        services.log(f"vendor count is {detail}: continuing")
    return True


def _search_query(store, services, sources, rulebook, query, slot, now, result) -> bool:
    """One scheduled run. A further page is fetched only when the last one came
    back full of results never seen before and `page_cap` allows it.
    Returns False when no more vendor calls may be made this tick."""
    day = schedule.local(now, sources.window).date()
    run = dict(query_id=query.id, slot=slot, started_at=now, ok=False, error=None)
    totals = dict.fromkeys(("results", "new_matches", "rejected", "merged", "reposts",
                            "contract_typed", "malformed"), 0)
    keep_going, cursor = True, ""
    for page in range(1, max(1, sources.plan.page_cap) + 1):
        request = build_request(query, sources, rulebook, day, page=page, cursor=cursor)
        found, error, keep_going = _call_vendor(store, services, sources, query, request, now)
        label = f"query {query.id}" + (f" page {page}" if page > 1 else "")
        if found is None:
            run["error"] = error if page == 1 else f"page {page}: {error}"
            services.log(f"{label} failed: {error}")
            break
        counts = detect.ingest(store, found.postings, query.id, sources, rulebook, now,
                               vendor=sources.plan.vendor)
        run["ok"] = True
        for key in totals:
            totals[key] += found.malformed if key == "malformed" else getattr(counts, key)
        result.new_matches += counts.new_matches
        services.log(f"{label}: {counts.results} results, {counts.new_matches} new, "
                     f"{counts.rejected} rejected")
        if page == 1:
            run["full_page"] = found.full_page
            if found.full_page:
                services.log(f"query {query.id}: first page came back full")
        keep_going = _reconcile(store, services, sources, found, now) and keep_going
        full_of_new = found.full_page and counts.unseen == len(found.postings) > 0
        cursor = found.cursor
        if not (keep_going and full_of_new and cursor):
            break
    store.insert("runs", **run, **totals)
    store.commit()
    result.ran.append(query.id)
    return keep_going


def _count_credits(store, query_id, credits, ok, note, now):
    if credits:
        store.insert("credits", at=now, query_id=query_id, credits=credits, ok=ok,
                     note=note)


def _tick(paths: Paths, services: Services, store: Store, now: dt.datetime,
          result: TickResult) -> None:
    if store.get("installed_at") is None:
        store.set("installed_at", iso(now))

    sources, rulebook, errors = _load(paths)
    result.config_errors = errors
    for error in errors:
        services.log(f"config error: {error}")
    if sources:
        store.set("mail", json.dumps(dataclasses.asdict(sources.mail)))
    _notify_hold(store, services, now)          # one set or left undelivered before now
    if errors:                                  # no paid calls; say so in the summary
        _maybe_summary(store, services, sources, rulebook, errors, now, result)
        return

    plan = sources.plan
    hold = active_hold(store, now)
    status = check_budget(store, sources, now)
    if plan.paused:
        result.skipped_paid = "paused"
    elif services.live and hold:
        result.skipped_paid = f"held: {hold}"
    elif services.live and not status.ok:
        result.skipped_paid = f"budget check: {status.reason}"
    if result.skipped_paid:
        services.log(f"no paid calls: {result.skipped_paid}")

    # Housekeeping: tracker and Watch decisions, then lifecycle.
    rows, decisions = _read_workbooks(paths, sources, store, services, now)
    result.pipeline_skipped = rows is None
    lifecycle.apply_decisions(store, decisions, now)
    lifecycle.apply_pipeline(store, rows, now)
    lifecycle.update_states(store, sources, now)
    store.commit()

    # A summary that is due goes out before any search.
    _maybe_summary(store, services, sources, rulebook, errors, now, result)
    store.commit()

    open_window = schedule.in_window(now, sources.window)
    if open_window and not result.skipped_paid:
        attempts = store.last_attempts()
        for query in sources.queries:
            slot = schedule.due_slot(now, query.runs, sources.window, attempts.get(query.id))
            if slot is None:
                continue
            if not _search_query(store, services, sources, rulebook, query, slot,
                                 now, result):
                break
        _notify_hold(store, services, now)      # before screening, which takes minutes

    if result.ran:
        lifecycle.apply_pipeline(store, rows, now)        # pre-alert check
        lifecycle.update_states(store, sources, now)
        caller = None
        try:
            caller = services.caller_factory(sources)
        except Exception as exc:
            services.log(f"screener unavailable: {exc}")
        report = screening.screen_pending(store, sources, rulebook, caller, now,
                                          log=services.log)
        result.screening = report
        store.set("screen_status", f"{fmt_local(now)}: screened {report.screened}, failed "
                  f"{report.failed}, waiting {report.overflow}"
                  + (f"; {report.skipped}" if report.skipped else "")
                  + ("; usage limit reached" if report.usage_limit else ""))
        lifecycle.update_states(store, sources, now)
    store.commit()

    outputs.write_posting_files(store, paths.packets, now, log=services.log)
    outputs.write_feed(store, paths.feed, now, log=services.log)
    store.commit()

    if open_window:
        due = outputs.due_alerts(store)
        if due:
            ids = [r["watch_id"] for r in due]
            body = outputs.alert_body(store, due, paths.packets, result.pipeline_skipped)
            if _send(store, services, "alert", outputs.alert_subject(due), body, ids, now):
                for row in due:
                    store.update_match(row["id"], alerted_at=now, alert_due=0,
                                       packet_dirty=1)
                result.alerted = ids
                store.commit()
                outputs.write_posting_files(store, paths.packets, now, log=services.log)
                outputs.write_feed(store, paths.feed, now, log=services.log)
