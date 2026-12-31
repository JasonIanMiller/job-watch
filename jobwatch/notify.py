"""Deliver the watch's own notices.

Live: IMAP APPEND into INBOX, and nothing else — this module never selects a
folder, searches, fetches, flags, moves, or deletes, and there is no SMTP.
Dry run: .eml files in the local store.
"""

from __future__ import annotations

import datetime as dt
import imaplib
import ssl
import time
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formataddr, format_datetime, make_msgid
from pathlib import Path

from .config import Mail
from .util import atomic_write_bytes

DISPLAY_NAME = "Job Watch"


class NotifyError(RuntimeError):
    pass


def build_message(subject: str, body: str, now: dt.datetime, address: str) -> EmailMessage:
    """From you, to you: the watch files it in your own Inbox."""
    message = EmailMessage()
    message["From"] = formataddr((DISPLAY_NAME, address))
    message["To"] = address
    message["Date"] = format_datetime(now.astimezone())
    message["Message-ID"] = make_msgid(idstring="jobwatch",
                                       domain=address.split("@")[1])
    message["Subject"] = " ".join(subject.split())
    message.set_content(body, subtype="plain", charset="utf-8")
    return message


def message_bytes(message: EmailMessage) -> bytes:
    """The exact bytes that go on the wire (CRLF line endings)."""
    return message.as_bytes(policy=SMTP)


class EmlNotifier:
    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def deliver(self, message: EmailMessage, mail: Mail) -> str:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        path = self.folder / f"{stamp}.eml"
        atomic_write_bytes(path, message.as_bytes(policy=SMTP))
        return str(path)


class ImapNotifier:
    """APPEND without the \\Seen flag, so the notice arrives unread."""

    def __init__(self, secret_provider, *, factory=None):
        self._secret_provider = secret_provider    # () -> str, read when needed
        self._factory = factory or imaplib.IMAP4_SSL

    def deliver(self, message: EmailMessage, mail: Mail) -> str:
        return self.deliver_raw(message_bytes(message), mail)

    def deliver_raw(self, raw: bytes, mail: Mail) -> str:
        """One APPEND of these exact bytes. No retry, no other IMAP command."""
        secret = ""
        try:
            secret = self._secret_provider()
            client = self._factory(mail.host, mail.port,
                                   ssl_context=ssl.create_default_context(), timeout=60)
            try:
                client.login(mail.address, secret)
                status, detail = client.append(
                    "INBOX", None, imaplib.Time2Internaldate(time.time()), raw)
                if status != "OK":
                    raise NotifyError(f"APPEND answered {status}: {detail!r}"[:200])
            finally:
                try:
                    client.logout()
                except Exception:
                    pass
        except NotifyError:
            raise
        except Exception as exc:
            reason = str(exc).replace(secret, "***") if secret else str(exc)
            raise NotifyError(f"{type(exc).__name__}: {reason}"[:200]) from None
        return "INBOX"
