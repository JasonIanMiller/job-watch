"""Normalize, de-duplicate, merge, pre-filter, tag, assign Watch IDs."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass

from . import normalize as norm
from .config import Rulebook, Sources
from .search.base import Link, Posting
from .store import Store
from .util import iso, parse_iso

_NO_LOCATION = frozenset(("", "united states", "us", "usa", "united states of america"))


@dataclass
class Counts:
    results: int = 0
    new_matches: int = 0
    rejected: int = 0
    merged: int = 0
    reposts: int = 0
    contract_typed: int = 0
    unseen: int = 0            # vendor job IDs never returned before


def city_state(city: str, state: str, location_text: str) -> tuple[str, str]:
    """City and state, falling back to a 'City, ST 12345' location string."""
    if city or state:
        return city, state
    parts = [p.strip() for p in str(location_text or "").split(",") if p.strip()]
    if len(parts) < 2:
        return "", ""
    tokens = parts[1].split()
    while tokens and tokens[-1].isdigit():
        tokens.pop()
    code = norm.state_code(" ".join(tokens))
    if code in norm.US_STATES.values():
        return parts[0], code
    return "", ""


def in_home_area(city: str, state: str, location_text: str, rulebook: Rulebook) -> bool:
    """A listed place in the home state, or a listed county in it."""
    city, state = city_state(city, state, location_text)
    wanted = norm.state_code(rulebook.home_state)
    if norm.state_code(state) != wanted:
        return False
    places = {norm.place_key(p) for p in rulebook.home_places}
    if norm.place_key(city) in places:
        return True
    where = norm.place_key(f"{city} {location_text}")
    return any(norm.contains_phrase(where, norm.place_key(f"{county} County"))
               for county in rulebook.home_counties)


def title_passes(title: str, rulebook: Rulebook) -> str:
    """'' when the title passes, else why it failed."""
    text = norm.words(title)
    for entry in rulebook.title_exclude:
        if norm.contains_phrase(text, norm.words(entry)):
            return f"title: excluded word '{entry}'"
    if not any(norm.contains_phrase(text, norm.words(e)) for e in rulebook.title_include):
        return "title: no included word"
    return ""


def location_passes(posting: Posting, rulebook: Rulebook) -> str:
    """'' when the location passes, else why it failed."""
    if posting.is_remote:
        return ""
    if in_home_area(posting.city, posting.state, posting.location_text, rulebook):
        return ""
    known = posting.city or posting.state or \
        norm.words(posting.location_text) not in _NO_LOCATION
    if not known:
        return ""
    text = norm.words(f"{posting.title} {posting.location_text} {posting.description}")
    if any(norm.contains_phrase(text, norm.words(w)) for w in rulebook.remote_words):
        return ""
    where = ", ".join(p for p in (posting.city, posting.state) if p) or posting.location_text
    return f"location: outside the home area ({where})"


def scraper_copy(posting: Posting) -> str:
    """Why a posting is a scraper's copy, else ''. The sign: the site that lists the
    job gives its own name as the employer, on an address that doesn't carry that
    name. A company's own site or hiring system usually does carry it, so it passes."""
    name = norm.company_key(posting.company)
    if not name or name != norm.company_key(posting.publisher):
        return ""
    hosts = [h for h in (norm.url_host(link.url) for link in posting.links) if h]
    own = name.replace(" ", "")
    if not hosts or any(own in h.replace("-", "").replace(".", "") for h in hosts):
        return ""
    return f"scraper copy: {posting.publisher} ({hosts[0]})"


def prefilter(posting: Posting, rulebook: Rulebook, sources: Sources) -> str:
    scraped = scraper_copy(posting) if sources.screening.reject_scraper_copies else ""
    return (scraped or title_passes(posting.title, rulebook)
            or location_passes(posting, rulebook))


def tag_referrals(company: str, urls: list[str], sources: Sources) -> list[dict]:
    """Names match exactly after normalizing; domains match any link's host."""
    key = norm.company_key(company)
    hosts = [h for h in (norm.url_host(u) for u in urls) if h]
    tagged = []
    for entry in sources.referrals:
        by_name = key and any(key == norm.company_key(n) for n in entry.names)
        by_domain = any(norm.host_in_domain(h, d) for h in hosts for d in entry.domains)
        if by_name or by_domain:
            tagged.append({
                "company": entry.company,
                "contacts": list(entry.contacts),
                "roles": list(entry.contact_roles),
                "alert_on": list(entry.alert_on),
            })
    return tagged


def merge_key(posting: Posting) -> str:
    city, state = city_state(posting.city, posting.state, posting.location_text)
    return "|".join((
        norm.company_key(posting.company),
        norm.title_key(posting.title),
        norm.location_key(city, state, posting.location_text, posting.is_remote),
    ))


def _stored_posting(row, links) -> Posting:
    return Posting(
        vendor_job_id="", company=row["company"], title=row["title"],
        city=row["city"] or "", state=row["state_region"] or "",
        country=row["country"] or "", location_text=row["location_text"] or "",
        is_remote=None if row["is_remote"] is None else bool(row["is_remote"]),
        publisher=row["publisher"] or "", description=row["description"] or "",
        links=[Link(url=link["url"]) for link in links])


def _insert(store: Store, posting: Posting, key: str, now: dt.datetime,
            repost_of: str | None) -> int:
    return store.insert(
        "matches", merge_key=key, company=posting.company, title=posting.title,
        city=posting.city, state_region=posting.state, country=posting.country,
        location_text=posting.location_text, is_remote=posting.is_remote,
        employment_type=posting.employment_type, salary_min=posting.salary_min,
        salary_max=posting.salary_max, salary_period=posting.salary_period,
        publisher=posting.publisher, description=posting.description,
        posted_at=posting.posted_at, first_seen=now, last_seen=now, repost_of=repost_of)


def _is_new_episode(row, sources: Sources, now: dt.datetime) -> bool:
    """Whether a posting with the same key gets its own row."""
    if row["state"] == "Expired":
        return True
    if row["state"] == "Dismissed":
        dismissed = parse_iso(row["dismissed_at"] or row["state_changed_at"])
        days = sources.alerts.repost_dismissed_days
        return dismissed is not None and now - dismissed > dt.timedelta(days=days)
    return False            # Open or In Pipeline: merged into the existing row


def _add_links(store: Store, match_id: int, posting: Posting) -> bool:
    added = False
    for link in posting.links:
        key = norm.url_key(link.url)
        if not key:
            continue
        existing = store.row("SELECT * FROM links WHERE match_id = ? AND url_key = ?",
                             match_id, key)
        if existing is None:
            store.insert("links", match_id=match_id, url_key=key, url=link.url,
                         publisher=link.publisher, is_direct=link.is_direct,
                         is_apply=link.is_apply)
            added = True
        else:
            store.execute(
                "UPDATE links SET is_direct = MAX(is_direct, ?), is_apply = MAX(is_apply, ?) "
                "WHERE match_id = ? AND url_key = ?",
                link.is_direct, link.is_apply, match_id, key)
    return added


def _fill_gaps(store: Store, row, posting: Posting) -> None:
    """A later sighting may carry fields the first one lacked. Screened text is
    left alone, so the posting file matches what was screened."""
    changes = {}
    for column, value in (("employment_type", posting.employment_type),
                          ("salary_min", posting.salary_min),
                          ("salary_max", posting.salary_max),
                          ("salary_period", posting.salary_period),
                          ("posted_at", iso(posting.posted_at)),
                          ("location_text", posting.location_text)):
        if value and not row[column]:
            changes[column] = value
    if row["screen_status"] != "screened" and \
            len(posting.description) > len(row["description"] or ""):
        changes["description"] = posting.description
    store.update_match(row["id"], **changes)


def ingest(store: Store, postings: list[Posting], query_id: str, sources: Sources,
           rulebook: Rulebook, now: dt.datetime, vendor: str = "jsearch") -> Counts:
    counts = Counts(results=len(postings))
    for posting in postings:
        if "CONTRACT" in posting.employment_type.upper():
            counts.contract_typed += 1
        _ingest_one(store, posting, query_id, sources, rulebook, now, vendor, counts)
    return counts


def _ingest_one(store, posting, query_id, sources, rulebook, now, vendor, counts):
    known = store.row("SELECT match_id FROM vendor_ids WHERE vendor = ? AND vendor_job_id = ?",
                      vendor, posting.vendor_job_id)
    key = merge_key(posting)
    is_new_row = False
    if known:
        match_id = known["match_id"]
        counts.merged += 1
    else:
        counts.unseen += 1
        latest = store.row("SELECT * FROM matches WHERE merge_key = ? ORDER BY id DESC LIMIT 1",
                           key)
        if latest is None:
            match_id = _insert(store, posting, key, now, None)
            is_new_row = True
        elif latest["watch_id"] and _is_new_episode(latest, sources, now):
            match_id = _insert(store, posting, key, now, latest["watch_id"])
            counts.reposts += 1
            is_new_row = True
        else:
            match_id = latest["id"]
            counts.merged += 1
        store.insert("vendor_ids", vendor=vendor, vendor_job_id=posting.vendor_job_id,
                     match_id=match_id)

    row = store.match(match_id)
    if not is_new_row:
        _fill_gaps(store, row, posting)
    links_added = _add_links(store, match_id, posting)
    store.update_match(match_id, last_seen=now)
    store.insert("sightings", match_id=match_id, query_id=query_id, seen_at=now,
                 vendor_job_id=posting.vendor_job_id)

    row = store.match(match_id)
    if not row["passed"]:
        # Judged on the stored record plus this sighting, so a rule edit or a
        # fuller description can let an earlier reject through.
        reason = prefilter(posting, rulebook, sources)
        if reason:
            stored = _stored_posting(row, store.links(match_id))
            reason = prefilter(stored, rulebook, sources) and reason
        if reason:
            store.update_match(match_id, reject_reason=reason)
            if is_new_row:
                counts.rejected += 1
            return
        store.update_match(match_id, passed=True, reject_reason=None,
                           watch_id=store.next_watch_id())
        store.insert("state_history", match_id=match_id, at=now, state="Open", reason=None)
        counts.new_matches += 1
        row = store.match(match_id)
    tag(store, row, sources, rulebook, links_added)


def tag(store: Store, row, sources: Sources, rulebook: Rulebook,
        links_added: bool = False) -> None:
    """Referral and home-area tags; recomputed as links accumulate."""
    urls = [r["url"] for r in store.links(row["id"])]
    referrals = json.dumps(tag_referrals(row["company"], urls, sources), ensure_ascii=False)
    home_area = int(in_home_area(row["city"] or "", row["state_region"] or "",
                                 row["location_text"] or "", rulebook))
    changes = {}
    if referrals != row["referrals"]:
        changes["referrals"] = referrals
    if home_area != row["home_area"]:
        changes["home_area"] = home_area
    if (changes or links_added) and row["screen_status"] == "screened":
        changes["packet_dirty"] = 1
    store.update_match(row["id"], **changes)
