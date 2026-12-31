"""Vendor-neutral request, posting, and result types."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from ..config import Query, Rulebook, Sources
from .. import schedule

PAGE_SIZE = 10


class SearchError(Exception):
    """A failed call. It still counts a credit."""

    def __init__(self, message: str, *, retryable: bool = True, credits: int = 1,
                 headers: dict | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.credits = credits
        self.headers = headers or {}


class QuotaError(SearchError):
    """The vendor refused for quota or rate reasons: never retried."""

    def __init__(self, message: str, **kwargs):
        kwargs["retryable"] = False
        super().__init__(message, **kwargs)


@dataclass(frozen=True)
class Link:
    url: str
    publisher: str = ""
    is_direct: bool = False
    is_apply: bool = False


@dataclass
class Posting:
    vendor_job_id: str
    company: str
    title: str
    city: str = ""
    state: str = ""
    country: str = ""
    location_text: str = ""
    is_remote: bool | None = None
    employment_type: str = ""
    links: list[Link] = field(default_factory=list)
    salary_min: float | None = None
    salary_max: float | None = None
    salary_period: str = ""
    publisher: str = ""
    description: str = ""
    posted_at: dt.datetime | None = None


@dataclass(frozen=True)
class SearchRequest:
    query_id: str
    text: str
    employment_types: str
    remote_only: bool
    date_posted: str
    radius_km: int | None = None
    page: int = 1
    num_pages: int = 1
    country: str = "us"
    cursor: str = ""          # from the previous page's result; "" = first page


@dataclass
class SearchResult:
    postings: list[Posting]
    credits_used: int
    quota_limit: int | None = None
    quota_remaining: int | None = None
    quota_reset_seconds: int | None = None
    full_page: bool = False
    malformed: int = 0
    cursor: str = ""          # pass back to get the next page


def rotation_text(query: Query, sources: Sources, day: dt.date) -> str:
    """The 'rotate' fallback: 1 referral company a day, in turn, behind the
    query's own leading words (the text before the first company named)."""
    entries = [r for r in sources.referrals if r.in_referral_query]
    if not entries:
        return query.text
    positions = []
    lowered = query.text.lower()
    for entry in entries:
        for name in (entry.company,) + entry.names:
            found = re.search(r"(?<!\w)" + re.escape(name.lower()) + r"(?!\w)", lowered)
            if found:
                positions.append(found.start())
    prefix = query.text[:min(positions)].rstrip(' "(') if positions else ""
    # One step per window day, counted from a fixed Monday.
    epoch = dt.date(2026, 1, 5)
    step = schedule.business_days_between(epoch, day, sources.window) if day > epoch else 0
    entry = entries[step % len(entries)]
    name = entry.names[0] if entry.names else entry.company
    if " " in name:
        name = f'"{name}"'
    return f"{prefix} {name}".strip()


def build_request(query: Query, sources: Sources, rulebook: Rulebook,
                  day: dt.date, page: int = 1, cursor: str = "") -> SearchRequest:
    """One page per call, so each credit is counted and checked on its own."""
    text = query.text
    if query.fallback == "rotate" and query.use_fallback:
        text = rotation_text(query, sources, day)
    employment = ("FULLTIME,CONTRACTOR" if rulebook.engagement_mode == "contract_ok"
                  else "FULLTIME")
    return SearchRequest(
        query_id=query.id, text=text, employment_types=employment,
        remote_only=query.remote_only, date_posted=query.date_posted,
        radius_km=query.radius_km, page=page, num_pages=1, cursor=cursor,
    )
