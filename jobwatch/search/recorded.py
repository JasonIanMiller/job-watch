"""Replay saved responses (no network), and save live ones.

A recording is `<query_id>__<UTC stamp>.json`:
{"query_id", "page", "recorded_at", "params", "headers", "response": <vendor JSON>}.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..util import atomic_write_text, utcnow
from .base import SearchError, SearchRequest, SearchResult
from .jsearch import parse_response


def save_recording(folder: Path, request: SearchRequest, params: dict, body: dict,
                   headers: dict) -> Path:
    moment = utcnow()
    path = Path(folder) / f"{request.query_id}__{moment:%Y%m%dT%H%M%S%fZ}.json"
    # Every rate-limit header, so a name the docs didn't give is still on file.
    kept = {k.lower(): v for k, v in headers.items() if "ratelimit" in k.lower()}
    atomic_write_text(path, json.dumps(
        {"query_id": request.query_id, "page": request.page,
         "recorded_at": moment.isoformat(),
         "params": params, "headers": kept, "response": body},
        ensure_ascii=False, indent=1))
    return path


def _page_of(path: Path) -> int:
    """The page a recording holds; 1 when it doesn't say, or can't be read (so
    the read below reports it)."""
    try:
        return int(json.loads(path.read_text(encoding="utf-8"))["page"])
    except (OSError, ValueError, KeyError, TypeError):
        return 1


class RecordedAdapter:
    """Returns the newest recording for a query and page. Uses no credits."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def search(self, request: SearchRequest) -> SearchResult:
        files = [f for f in sorted(self.folder.glob(f"{request.query_id}__*.json"))
                 if _page_of(f) == request.page]
        if not files:
            raise SearchError(f"no recording for query '{request.query_id}'"
                              + (f" page {request.page}" if request.page > 1 else ""),
                              retryable=False, credits=0)
        try:
            saved = json.loads(files[-1].read_text(encoding="utf-8"))
            result = parse_response(saved["response"], saved.get("headers"), credits=0)
        except (OSError, ValueError, KeyError) as exc:
            raise SearchError(f"unreadable recording {files[-1].name}: {exc}",
                              retryable=False, credits=0) from exc
        # A replay says nothing about today's quota.
        result.quota_limit = result.quota_remaining = result.quota_reset_seconds = None
        return result
