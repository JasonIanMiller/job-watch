"""JSearch (RapidAPI) adapter.

API v5. ENDPOINT, the response envelope, the field names, and the rate-limit
header names were confirmed by a live call in December 2026. Still unconfirmed:
what `date_posted=today` covers. Only search-vendor fields are used; no job page
or apply link is ever fetched.
"""

from __future__ import annotations

import datetime as dt
import json
import urllib.error
import urllib.parse
import urllib.request

from .base import (PAGE_SIZE, Link, Posting, QuotaError, SearchError, SearchRequest,
                   SearchResult)

HOST = "jsearch.p.rapidapi.com"
ENDPOINT = f"https://{HOST}/search-v2"
H_LIMIT = "x-ratelimit-requests-limit"
H_REMAINING = "x-ratelimit-requests-remaining"
H_RESET = "x-ratelimit-requests-reset"
TIMEOUT_S = 60
# Generic on purpose: no personal detail goes to the vendor beyond the key.
USER_AGENT = "job-watch/1.0"


def request_params(request: SearchRequest) -> dict[str, str]:
    params = {
        "query": request.text,
        "employment_types": request.employment_types,
        "work_from_home": "true" if request.remote_only else "false",
        "date_posted": request.date_posted,
        "country": request.country,
        "num_pages": str(request.num_pages),
    }
    if request.radius_km is not None:
        params["radius"] = str(request.radius_km)
    if request.cursor:
        params["cursor"] = request.cursor
    return params


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _posted_at(item: dict) -> dt.datetime | None:
    stamp = item.get("job_posted_at_timestamp")
    try:
        return dt.datetime.fromtimestamp(int(stamp), dt.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _web_link(value) -> str:
    """Only http(s) links are kept; they end up in files you click."""
    url = _text(value)
    return url if url.lower().startswith(("https://", "http://")) else ""


def _links(item: dict) -> list[Link]:
    found: dict[str, Link] = {}
    apply = _web_link(item.get("job_apply_link"))
    if apply:
        found[apply] = Link(url=apply, publisher=_text(item.get("job_publisher")),
                            is_direct=bool(item.get("job_apply_is_direct")),
                            is_apply=True)
    for option in item.get("apply_options") or []:
        if not isinstance(option, dict):
            continue
        url = _web_link(option.get("apply_link"))
        if not url:
            continue
        previous = found.get(url)
        found[url] = Link(url=url, publisher=_text(option.get("publisher")),
                          is_direct=bool(option.get("is_direct")),
                          is_apply=previous.is_apply if previous else False)
    return list(found.values())


def _employment(item: dict) -> str:
    """The display string; else the code list v5 also sends."""
    codes = item.get("job_employment_types")
    listed = ", ".join(_text(c) for c in codes if _text(c)) if isinstance(codes, list) else ""
    return _text(item.get("job_employment_type")) or listed


def parse_item(item: dict) -> Posting | None:
    """One result, or None when it lacks the fields that make it usable."""
    if not isinstance(item, dict):
        return None
    job_id = _text(item.get("job_id"))
    title = _text(item.get("job_title"))
    company = _text(item.get("employer_name"))
    if not (job_id and title and company):
        return None
    remote = item.get("job_is_remote")
    return Posting(
        vendor_job_id=job_id, company=company, title=title,
        city=_text(item.get("job_city")), state=_text(item.get("job_state")),
        country=_text(item.get("job_country")),
        location_text=_text(item.get("job_location")),
        is_remote=remote if isinstance(remote, bool) else None,
        employment_type=_employment(item),
        links=_links(item),
        salary_min=_number(item.get("job_min_salary")),
        salary_max=_number(item.get("job_max_salary")),
        salary_period=_text(item.get("job_salary_period")),
        publisher=_text(item.get("job_publisher")),
        description=_text(item.get("job_description")),
        posted_at=_posted_at(item),
    )


def _vendor_message(exc: urllib.error.HTTPError, key: str) -> str:
    """The vendor's own error text ("not subscribed", ...), so a failed call
    doesn't cost a second credit to diagnose. The key is removed if echoed."""
    try:
        text = str(json.loads(exc.read().decode("utf-8", errors="replace"))["message"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    return ": " + " ".join(text.replace(key, "[key]").split())[:200]


def _header_int(headers: dict, name: str) -> int | None:
    for key, value in headers.items():
        if key.lower() == name:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def parse_response(body: dict, headers: dict | None = None,
                   credits: int = 1) -> SearchResult:
    headers = headers or {}
    data = body.get("data") if isinstance(body, dict) else None
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise SearchError("response has no 'data.jobs' list", retryable=False,
                          credits=credits, headers=headers)
    postings, malformed = [], 0
    for item in jobs:
        posting = parse_item(item)
        if posting is None:
            malformed += 1
        else:
            postings.append(posting)
    return SearchResult(
        postings=postings, credits_used=credits,
        quota_limit=_header_int(headers, H_LIMIT),
        quota_remaining=_header_int(headers, H_REMAINING),
        quota_reset_seconds=_header_int(headers, H_RESET),
        full_page=len(jobs) >= PAGE_SIZE, malformed=malformed,
        cursor=_text(data.get("cursor")),
    )


class JSearchAdapter:
    """Live calls. Constructed only in live mode, after the budget check."""

    def __init__(self, key_provider, *, record=None, opener=None):
        self._key_provider = key_provider   # () -> str; the key is never stored
        self._record = record               # (request, params, body, headers) -> None
        self._opener = opener or urllib.request.urlopen

    def search(self, request: SearchRequest) -> SearchResult:
        params = request_params(request)
        url = ENDPOINT + "?" + urllib.parse.urlencode(params)
        key = self._key_provider()
        http = urllib.request.Request(url, headers={
            "X-RapidAPI-Key": key,
            "X-RapidAPI-Host": HOST,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        credits = max(1, request.num_pages)
        try:
            with self._opener(http, timeout=TIMEOUT_S) as response:
                headers = dict(response.headers.items())
                raw = response.read()
        except urllib.error.HTTPError as exc:
            headers = dict(exc.headers.items()) if exc.headers else {}
            if exc.code == 429:
                raise QuotaError("HTTP 429: quota or rate limit", credits=credits,
                                 headers=headers) from exc
            raise SearchError(f"HTTP {exc.code}{_vendor_message(exc, key)}",
                              retryable=exc.code >= 500,
                              credits=credits, headers=headers) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # The exception text carries no request headers, so no key.
            raise SearchError(f"network error: {type(exc).__name__}",
                              credits=credits) from exc
        try:
            body = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise SearchError("response is not JSON", credits=credits,
                              headers=headers) from exc
        if self._record:
            self._record(request, params, body, headers)
        return parse_response(body, headers, credits)
