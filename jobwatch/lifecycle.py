"""Open → In Pipeline | Dismissed | Expired, alert sets, and decisions."""

from __future__ import annotations

import datetime as dt
import json

from . import schedule
from .config import Sources
from .store import Store
from .util import parse_iso
from .workbooks import Decision, PipelineRow, match_pipeline


def apply_decisions(store: Store, decisions: list[Decision], now: dt.datetime) -> None:
    """Take Dismiss values from the workbook. Only rows present in the workbook
    change anything, so a row that aged out of the feed keeps its decision."""
    for decision in decisions:
        row = store.by_watch_id(decision.watch_id)
        if row is None:
            continue
        reason = decision.dismiss or None
        if reason == row["dismiss_reason"]:
            continue
        changes = {"dismiss_reason": reason, "packet_dirty": int(bool(row["screened_at"]))}
        # The date of the first dismissal stands while the value only changes.
        changes["dismissed_at"] = (row["dismissed_at"] or now) if reason else None
        store.update_match(row["id"], **changes)
        store.insert("state_history", match_id=row["id"], at=now,
                     state="Dismiss set" if reason else "Dismiss cleared", reason=reason)


def apply_pipeline(store: Store, rows: list[PipelineRow] | None,
                   now: dt.datetime) -> None:
    """Link each match to your tracker's Pipeline sheet; `rows` None means the read
    failed."""
    if rows is None:
        return
    for match in store.rows("SELECT * FROM matches WHERE watch_id IS NOT NULL"):
        urls = [r["url"] for r in store.links(match["id"])]
        found = match_pipeline(rows, match["watch_id"], urls, match["company"],
                               match["title"])
        text = None
        if found is not None:
            text = (f"row {found.row} ({found.kind.replace('_', ' ')})" if found.linked
                    else f"Possible tracker match: row {found.row}")
        if text != match["pipeline_match"]:
            store.update_match(match["id"], pipeline_match=text,
                               packet_dirty=int(bool(match["screened_at"])))


def is_in_pipeline(row) -> bool:
    return bool(row["pipeline_match"]) and not row["pipeline_match"].startswith("Possible")


def update_states(store: Store, sources: Sources, now: dt.datetime) -> None:
    """In Pipeline beats Dismissed beats Expired beats Open."""
    window = sources.window
    today = schedule.local(now, window).date()
    for row in store.rows("SELECT * FROM matches WHERE watch_id IS NOT NULL"):
        first = schedule.local(parse_iso(row["first_seen"]), window).date()
        age = schedule.business_days_between(first, today, window)
        reason = None
        if is_in_pipeline(row):
            state = "In Pipeline"
        elif row["dismiss_reason"]:
            state, reason = "Dismissed", row["dismiss_reason"]
        elif age >= sources.alerts.expire_business_days:
            state = "Expired"        # so clearing a Dismiss reopens only before expiry
        else:
            state = "Open"
        if state != row["state"] or reason != row["state_reason"]:
            store.update_match(row["id"], state=state, state_reason=reason,
                               state_changed_at=now,
                               packet_dirty=int(bool(row["screened_at"])))
            store.insert("state_history", match_id=row["id"], at=now, state=state,
                         reason=reason)


def alert_set(row, sources: Sources, query_ids: list[str]) -> set[str]:
    """The union of the default, query, home-area, and referral alert labels."""
    labels = set(sources.alerts.alert_on)
    by_query = {q.id: q for q in sources.queries}
    for query_id in query_ids:
        if query_id in by_query:
            labels |= set(by_query[query_id].alert_on)
    if row["home_area"]:
        labels |= set(sources.home_area_alert_on)
    for entry in json.loads(row["referrals"] or "[]"):
        labels |= set(entry["alert_on"])
    return labels


def no_alert_reason(row, label: str, labels: set[str]) -> str:
    """'' when a new match should alert."""
    if is_in_pipeline(row):
        return "already in your tracker"
    if row["state"] != "Open":
        return f"state is {row['state']}"
    if label not in labels:
        return f"{label} is not in the alert set"
    return ""
