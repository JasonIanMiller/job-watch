"""The test set: every distinct posting in the recorded vendor responses that passes
the pre-filter. Nothing is invented: a posting is in the set only
because a recording holds it.

Postings go through the watch's own ingest (merge, pre-filter, referral and
home-area tags) into a throwaway in-memory store, so the set matches what the
watch itself would have screened. Test IDs (T001, ...) are stable: the manifest is
the record, and a rebuild only appends.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from .. import detect
from ..config import Rulebook, Sources
from ..search.jsearch import parse_response
from ..store import Store
from ..util import atomic_write_text, parse_iso

FALLBACK_TIME = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
ROW_COLUMNS = ("company", "title", "city", "state_region", "country", "location_text",
               "is_remote", "employment_type", "salary_min", "salary_max",
               "salary_period", "publisher", "description", "home_area", "posted_at")
MANIFEST_VERSION = 1


@dataclass
class Collected:
    entries: list[dict] = field(default_factory=list)
    files: int = 0
    results: int = 0
    rejected: int = 0
    problems: list[str] = field(default_factory=list)


def _recordings(folder: Path) -> list[tuple[dt.datetime, str, dict]]:
    found, problems = [], []
    for path in sorted(Path(folder).glob("*.json")):
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            saved["response"]["data"]["jobs"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            problems.append(f"{path.name}: unreadable ({type(exc).__name__})")
            continue
        when = parse_iso(saved.get("recorded_at")) or FALLBACK_TIME
        found.append((when, path.name, saved))
    found.sort(key=lambda f: (f[0], f[1]))
    return found, problems


def collect(recordings: Path, sources: Sources, rulebook: Rulebook) -> Collected:
    """Every recording in the folder, not only the newest per query."""
    out = Collected()
    if not Path(recordings).is_dir():
        return out
    store = Store(":memory:")
    try:
        files, out.problems = _recordings(recordings)
        for when, name, saved in files:
            result = parse_response(saved["response"], saved.get("headers"), credits=0)
            query = saved.get("query_id") or name.split("__")[0]
            detect.ingest(store, result.postings, query, sources, rulebook, when)
            out.files += 1
            out.results += len(result.postings)
        out.rejected = store.scalar("SELECT COUNT(*) FROM matches WHERE passed = 0") or 0
        for row in store.rows("SELECT * FROM matches WHERE passed = 1 ORDER BY id"):
            links = [{"url": r["url"], "url_key": r["url_key"]}
                     for r in store.links(row["id"])]
            out.entries.append({
                "key": hashlib.sha1(row["merge_key"].encode("utf-8")).hexdigest()[:12],
                "row": {c: row[c] for c in ROW_COLUMNS},
                "apply_link": store.apply_link(row["id"]),
                "links": links,
                "referrals": json.loads(row["referrals"] or "[]"),
                "home_area": bool(row["home_area"]),
                "queries": store.query_ids(row["id"]),
                "vendor_ids": [r[0] for r in store.rows(
                    "SELECT vendor_job_id FROM vendor_ids WHERE match_id = ? "
                    "ORDER BY vendor_job_id", row["id"])],
            })
    finally:
        store.close()
    return out


def load_manifest(path: Path) -> list[dict]:
    try:
        saved = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    return list(saved["postings"])


def update_manifest(path: Path, collected: Collected) -> list[dict]:
    """Keep every ID ever assigned; append new postings; never edit a stored one
    (its labels were made against that text)."""
    existing = load_manifest(path)
    known = {e["key"] for e in existing}
    number = max((int(e["test_id"][1:]) for e in existing), default=0)
    merged = list(existing)
    for entry in collected.entries:
        if entry["key"] in known:
            continue
        number += 1
        known.add(entry["key"])
        merged.append({"test_id": f"T{number:03d}", **entry})
    atomic_write_text(Path(path), json.dumps(
        {"version": MANIFEST_VERSION, "postings": merged}, ensure_ascii=False, indent=1))
    return merged
