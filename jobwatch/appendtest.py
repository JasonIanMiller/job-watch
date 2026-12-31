"""The mail test: one IMAP APPEND, which files a message in your own Inbox.

One notice is built and saved (`preview`); you approve exactly that file (its
SHA-256); `send` then makes exactly one IMAP APPEND of exactly those bytes.
Nothing is retried, and a marker written *before* the APPEND blocks a second
attempt, even after a crash or a refusal. The credential is read only inside
`send`, by the notifier, at the moment of the APPEND.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from . import notify
from .config import Mail
from .util import atomic_write_bytes, atomic_write_text, iso

NOTICE_NAME = "notice.eml"
MARKER_NAME = "sent.json"
MIN_HASH_CHARS = 8

SUBJECT = "Job watch: mail test (safe to delete)"
BODY = """\
This is Job Watch's one-time mail test.

The watch filed this message straight into your Inbox with IMAP APPEND, the
way it will file its real notices. It was not sent by SMTP, and nothing in
your mailbox was read, searched, flagged, or moved.

What to check: did your mail app show a new-mail alert for it? The message
arrives unread; whether the alert fires is the thing being tested, because some
mail apps alert only for mail that arrives the usual way.

Nothing here needs action. It is safe to delete.
"""


class AppendTestError(RuntimeError):
    pass


@dataclass(frozen=True)
class Preview:
    path: Path
    sha256: str
    text: str          # the exact headers and body, line endings as LF for display


def build_notice(now: dt.datetime, address: str):
    message = notify.build_message(SUBJECT, BODY, now, address)
    message["X-Job-Watch-Test"] = "append-test"
    return message


def _marker(folder: Path) -> Path:
    return Path(folder) / MARKER_NAME


def _notice(folder: Path) -> Path:
    return Path(folder) / NOTICE_NAME


def preview(folder: Path, now: dt.datetime, address: str) -> Preview:
    """Build the notice and save its exact bytes. Sends nothing, reads no credential."""
    if _marker(folder).exists():
        raise AppendTestError(f"{_marker(folder)} exists: the mail test was already "
                              "attempted; it is never repeated automatically")
    raw = notify.message_bytes(build_notice(now, address))
    atomic_write_bytes(_notice(folder), raw)
    return Preview(_notice(folder), hashlib.sha256(raw).hexdigest(),
                   raw.decode("utf-8").replace("\r\n", "\n"))


def _write_marker(folder: Path, record: dict) -> None:
    atomic_write_text(_marker(folder), json.dumps(record, indent=2) + "\n")


def send(folder: Path, notifier, expect: str, mail: Mail) -> str:
    """One APPEND of the previewed bytes, only if `expect` is the start of their
    SHA-256. Raises NotifyError when the server refuses (the attempt still counts)."""
    if _marker(folder).exists():
        raise AppendTestError("the mail test was already attempted "
                              f"(see {_marker(folder)}); one APPEND, no retry")
    path = _notice(folder)
    if not path.exists():
        raise AppendTestError(f"no previewed notice at {path}: run the preview first")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    expect = (expect or "").strip().lower()
    if len(expect) < MIN_HASH_CHARS or not digest.startswith(expect):
        raise AppendTestError(
            f"--expect must be the first {MIN_HASH_CHARS}+ characters of the notice's "
            f"SHA-256 as previewed; the file on disk is {digest[:12]}")
    record = {"sha256": digest, "started": iso(dt.datetime.now(dt.timezone.utc)),
              "outcome": "attempting"}
    _write_marker(folder, record)              # before the APPEND, so a crash blocks a retry
    try:
        mailbox = notifier.deliver_raw(raw, mail)
    except notify.NotifyError as exc:
        _write_marker(folder, {**record, "outcome": "failed", "error": str(exc)[:200]})
        raise
    _write_marker(folder, {**record, "outcome": "appended", "mailbox": mailbox,
                           "finished": iso(dt.datetime.now(dt.timezone.utc))})
    return mailbox
