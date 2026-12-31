"""How well the watch is doing, and a week's postings to compare by hand."""

from __future__ import annotations

import csv
import datetime as dt
import io
from pathlib import Path

from . import schedule
from .config import Sources
from .store import Store
from .util import atomic_write_bytes, fmt_local, parse_iso

# An assumption: shorter text is a truncated listing.
FULL_DESCRIPTION_CHARS = 600


def _share(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}% ({part} of {whole})" if whole else "no data yet"


def _scalar(store: Store, sql: str, *args) -> int:
    return store.scalar(sql, *args) or 0


def measures(store: Store, sources: Sources, budget_status, now: dt.datetime) -> str:
    window = sources.window
    total = _scalar(store, "SELECT COUNT(*) FROM matches")
    full = _scalar(store, "SELECT COUNT(*) FROM matches WHERE LENGTH(description) >= ?",
                   FULL_DESCRIPTION_CHARS)
    on_target = store.rows("SELECT posted_at, first_seen FROM matches WHERE label IN "
                           "('Strong', 'Check') AND posted_at IS NOT NULL")
    quick = sum(
        1 for row in on_target
        if schedule.business_days_between(
            schedule.local(parse_iso(row["posted_at"]), window).date(),
            schedule.local(parse_iso(row["first_seen"]), window).date(), window) <= 1)
    runs = _scalar(store, "SELECT COUNT(*) FROM runs WHERE ok = 1")
    full_pages = _scalar(store, "SELECT COUNT(*) FROM runs WHERE full_page = 1")
    promoted = _scalar(store, "SELECT COUNT(DISTINCT match_id) FROM state_history WHERE "
                              "state = 'In Pipeline'")
    seen_elsewhere = _scalar(store, "SELECT COUNT(*) FROM matches WHERE "
                                    "dismiss_reason = 'Seen elsewhere'")
    new = _scalar(store, "SELECT COUNT(*) FROM matches WHERE watch_id IS NOT NULL")
    good = _scalar(store, "SELECT COUNT(*) FROM matches WHERE label IN ('Strong', 'Check')")
    alerted_strong = _scalar(store, "SELECT COUNT(*) FROM matches WHERE alerted_at IS NOT "
                                    "NULL AND label = 'Strong'")
    promoted_strong = _scalar(
        store, "SELECT COUNT(*) FROM matches WHERE alerted_at IS NOT NULL AND "
               "label = 'Strong' AND state = 'In Pipeline'")
    usage = store.row("SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens),0) AS tin, "
                      "COALESCE(SUM(output_tokens),0) AS tout, "
                      "COALESCE(SUM(cost_usd),0) AS cost FROM claude_calls")
    credits = _scalar(store, "SELECT SUM(credits) FROM credits")
    lines = [
        f"Job watch report, {fmt_local(now)}", "",
        "Main measures, with a suggested target for each",
        f"  results with full descriptions (target 90%+): {_share(full, total)}"
        f"  [full = {FULL_DESCRIPTION_CHARS}+ characters, an assumption]",
        f"  on-target first seen within 1 business day (80%+): "
        f"{_share(quick, len(on_target))}",
        f"  credits: {credits} used in all; this cycle "
        + (f"{budget_status.used} used, {budget_status.projected_at_cycle_end} projected of "
           f"{budget_status.quota}" if budget_status.cycle else "unknown")
        + f"; budget check {'passes' if budget_status.ok else 'refuses'}",
        f"  Claude usage logged: {usage['calls']} calls, {usage['tin']} input and "
        f"{usage['tout']} output tokens, ${usage['cost']:.2f} estimated",
        "", "Other measures",
        f"  runs with a full first page (under 20%): {_share(full_pages, runs)}",
        f"  promoted minus 'Seen elsewhere' (3+): {promoted - seen_elsewhere} "
        f"({promoted} promoted, {seen_elsewhere} seen elsewhere)",
        f"  Strong or Check share of new matches: {_share(good, new)}",
        f"  Strong precision (promoted of alerted Strong): "
        f"{_share(promoted_strong, alerted_strong)}",
    ]
    return "\n".join(lines) + "\n"


def coverage_export(store: Store, week_of: dt.date, sources: Sources, path: Path) -> int:
    """Every posting seen in that Monday-to-Sunday week, rejects included, for
    a comparison by hand."""
    monday = week_of - dt.timedelta(days=week_of.weekday())
    start = schedule.at(monday, "00:00", sources.window)
    end = start + dt.timedelta(days=7)
    rows = store.rows(
        "SELECT * FROM matches WHERE id IN (SELECT match_id FROM sightings WHERE "
        "seen_at >= ? AND seen_at < ?) ORDER BY company, title", start, end)
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(["Company", "Title", "City", "State", "Remote", "Passed pre-filter",
                     "Reject reason", "Watch ID", "Label", "First seen", "Posted",
                     "Queries", "Link"])
    safe = lambda v: " " + v if str(v or "")[:1] in ("=", "@", "+", "-") else (v or "")
    for row in rows:
        writer.writerow([safe(v) for v in (
            row["company"], row["title"], row["city"], row["state_region"],
            "yes" if row["is_remote"] else "", "yes" if row["passed"] else "no",
            row["reject_reason"], row["watch_id"], row["label"],
            fmt_local(row["first_seen"]), fmt_local(row["posted_at"]),
            ", ".join(store.query_ids(row["id"])), store.apply_link(row["id"]))])
    atomic_write_bytes(path, buffer.getvalue().encode("utf-8-sig"))
    return len(rows)
