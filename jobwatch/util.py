"""Small shared helpers: time, atomic writes with backoff, file hashing."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import os
import tempfile
import time
from pathlib import Path

UTC = dt.timezone.utc
_zone: dt.tzinfo = UTC


class LockedFileError(OSError):
    """A target stayed locked through every retry; the next tick rewrites it."""


def use_zone(zone: dt.tzinfo) -> None:
    """Every time shown to you is in this zone. Loading the sources file sets it to
    [window] timezone; until then it is UTC."""
    global _zone
    _zone = zone


def zone() -> dt.tzinfo:
    return _zone


def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)


def iso(moment: dt.datetime | None) -> str | None:
    if moment is None:
        return None
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(text: str | None) -> dt.datetime | None:
    if not text:
        return None
    moment = dt.datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def fmt_local(moment: dt.datetime | str | None) -> str:
    """'2026-12-03 07:00 CST' for people; '' when unknown."""
    if isinstance(moment, str):
        moment = parse_iso(moment)
    if moment is None:
        return ""
    here = moment.astimezone(_zone)
    return here.strftime("%Y-%m-%d %H:%M ") + (here.tzname() or "")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def atomic_write_bytes(path: Path, data: bytes, *, attempts: int = 4,
                       delay: float = 0.5, sleep=time.sleep) -> int:
    """Write to a temp file beside the target, then replace. A locked target
    (Excel, a sync app) is retried with backoff, then raises LockedFileError.
    Returns how many retries it took."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=".tmp-", suffix=path.suffix,
                                         dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        for attempt in range(attempts):
            try:
                os.replace(temp_name, path)
                return attempt
            except PermissionError as exc:
                if attempt == attempts - 1:
                    raise LockedFileError(f"{path} is locked: {exc}") from exc
                sleep(delay * (2 ** attempt))
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8",
                      **kwargs) -> int:
    return atomic_write_bytes(path, text.encode(encoding), **kwargs)


def one_line(value: object, limit: int | None = None) -> str:
    """Collapse whitespace; optionally trim with an ellipsis."""
    text = " ".join(str(value or "").split())
    if limit and len(text) > limit:
        return text[:limit - 1].rstrip() + "…"
    return text
