"""The mail test, with a fake IMAP client only.

No test here opens a network connection or reads a real credential.
"""

import contextlib
import email
import hashlib
import imaplib
import io
import json
import unittest
from email.policy import default as POLICY
from unittest import mock

from support import MAIL, MORNING, TempCase

from jobwatch import __main__ as cli
from jobwatch import appendtest, notify, paths


class FakeImap:
    """Records every call. Anything but connect, login, append, logout fails."""

    instances = []
    append_status = "OK"

    def __init__(self, host, port, **kwargs):
        self.calls = [("connect", host, port)]
        FakeImap.instances.append(self)

    def login(self, user, secret):
        self.calls.append(("login", user))
        if secret == "wrong":
            raise imaplib.IMAP4.error("LOGIN failed for wrong")

    def append(self, mailbox, flags, date_time, message):
        self.calls.append(("append", mailbox, flags))
        self.message = message
        return FakeImap.append_status, [b"detail"]

    def logout(self):
        self.calls.append(("logout",))

    def __getattr__(self, name):
        raise AssertionError(f"the watch must never call IMAP {name}")


def reset_fake():
    FakeImap.instances.clear()
    FakeImap.append_status = "OK"


def appends():
    return [c for client in FakeImap.instances for c in client.calls if c[0] == "append"]


class NoticeTests(unittest.TestCase):
    def test_headers_and_body(self):
        message = appendtest.build_notice(MORNING, MAIL.address)
        parsed = email.message_from_bytes(message.as_bytes(), policy=POLICY)
        self.assertEqual(parsed["To"], MAIL.address)
        self.assertIn(MAIL.address, parsed["From"])
        self.assertIn("Job Watch", parsed["From"])
        self.assertTrue(parsed["Subject"].startswith("Job watch: "))
        self.assertIn("mail test", parsed["Subject"])
        self.assertTrue(parsed["Message-ID"].endswith("@example.com>"))
        self.assertTrue(parsed["Date"])
        self.assertEqual(parsed["X-Job-Watch-Test"], "append-test")
        self.assertEqual(parsed.get_content_type(), "text/plain")
        body = parsed.get_content()
        self.assertIn("safe to delete", body.lower())
        self.assertIn("alert", body.lower())

    def test_carries_no_posting_data_or_secret(self):
        text = appendtest.build_notice(MORNING, MAIL.address).as_string().lower()
        for banned in ("password", "secret", "apply", "http://", "https://"):
            self.assertNotIn(banned, text)


class PreviewAndSendTests(TempCase):
    def setUp(self):
        super().setUp()
        reset_fake()
        self.home = self.tmp / "appendtest"
        self.notifier = notify.ImapNotifier(lambda: "secret", factory=FakeImap)

    def preview(self):
        return appendtest.preview(self.home, MORNING, MAIL.address)

    def test_preview_saves_the_exact_bytes_and_touches_nothing_else(self):
        shown = self.preview()
        raw = (self.home / "notice.eml").read_bytes()
        self.assertEqual(shown.sha256, hashlib.sha256(raw).hexdigest())
        self.assertIn(b"Subject: Job watch: mail test", raw)
        self.assertEqual(shown.text, raw.decode("utf-8").replace("\r\n", "\n"))
        self.assertEqual(FakeImap.instances, [])
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), ["notice.eml"])

    def test_preview_again_replaces_the_notice_before_any_send(self):
        first = self.preview()
        second = appendtest.preview(self.home, MORNING.replace(minute=5), MAIL.address)
        self.assertNotEqual(first.sha256, second.sha256)

    def test_send_makes_exactly_one_append_of_the_previewed_bytes(self):
        shown = self.preview()
        result = appendtest.send(self.home, self.notifier, shown.sha256[:12], MAIL)
        self.assertEqual(result, "INBOX")
        (client,) = FakeImap.instances
        self.assertEqual([c[0] for c in client.calls],
                         ["connect", "login", "append", "logout"])
        self.assertEqual(client.calls[0], ("connect", MAIL.host, MAIL.port))
        self.assertEqual(client.calls[1], ("login", MAIL.address))
        self.assertEqual(client.calls[2], ("append", "INBOX", None))   # no \Seen
        self.assertEqual(client.message, (self.home / "notice.eml").read_bytes())
        self.assertIn(b"\r\n", client.message)

    def test_send_needs_a_preview(self):
        with self.assertRaises(appendtest.AppendTestError):
            appendtest.send(self.home, self.notifier, "abc", MAIL)
        self.assertEqual(FakeImap.instances, [])

    def test_send_refuses_a_wrong_or_empty_hash(self):
        self.preview()
        for wrong in ("", "0" * 12, "zz"):
            with self.assertRaises(appendtest.AppendTestError):
                appendtest.send(self.home, self.notifier, wrong, MAIL)
        self.assertEqual(FakeImap.instances, [])

    def test_send_refuses_a_notice_changed_after_the_preview(self):
        shown = self.preview()
        path = self.home / "notice.eml"
        path.write_bytes(path.read_bytes().replace(b"mail test", b"mail tesT"))
        with self.assertRaises(appendtest.AppendTestError):
            appendtest.send(self.home, self.notifier, shown.sha256[:12], MAIL)
        self.assertEqual(FakeImap.instances, [])

    def test_secret_is_read_only_at_send(self):
        calls = []
        notifier = notify.ImapNotifier(lambda: calls.append(1) or "secret", factory=FakeImap)
        shown = self.preview()
        self.assertEqual(calls, [])
        appendtest.send(self.home, notifier, shown.sha256[:12], MAIL)
        self.assertEqual(calls, [1])

    def test_a_second_send_is_refused_after_success(self):
        shown = self.preview()
        appendtest.send(self.home, self.notifier, shown.sha256[:12], MAIL)
        with self.assertRaises(appendtest.AppendTestError) as failure:
            appendtest.send(self.home, self.notifier, shown.sha256[:12], MAIL)
        self.assertIn("already", str(failure.exception))
        self.assertEqual(len(appends()), 1)
        self.assertEqual(len(FakeImap.instances), 1)

    def test_no_preview_over_a_sent_notice(self):
        shown = self.preview()
        appendtest.send(self.home, self.notifier, shown.sha256[:12], MAIL)
        with self.assertRaises(appendtest.AppendTestError):
            self.preview()

    def test_a_refused_append_is_not_retried(self):
        FakeImap.append_status = "NO"
        shown = self.preview()
        with self.assertRaises(notify.NotifyError):
            appendtest.send(self.home, self.notifier, shown.sha256[:12], MAIL)
        with self.assertRaises(appendtest.AppendTestError):
            appendtest.send(self.home, self.notifier, shown.sha256[:12], MAIL)
        self.assertEqual(len(appends()), 1)
        record = json.loads((self.home / "sent.json").read_text(encoding="utf-8"))
        self.assertEqual(record["outcome"], "failed")
        self.assertEqual(record["sha256"], shown.sha256)

    def test_a_login_failure_is_not_retried_and_never_carries_the_secret(self):
        notifier = notify.ImapNotifier(lambda: "wrong", factory=FakeImap)
        shown = self.preview()
        with self.assertRaises(notify.NotifyError) as failure:
            appendtest.send(self.home, notifier, shown.sha256[:12], MAIL)
        self.assertNotIn("wrong", str(failure.exception))
        with self.assertRaises(appendtest.AppendTestError):
            appendtest.send(self.home, notifier, shown.sha256[:12], MAIL)
        self.assertEqual(len(FakeImap.instances), 1)
        self.assertEqual(appends(), [])
        record = (self.home / "sent.json").read_text(encoding="utf-8")
        self.assertNotIn("wrong", record)

    def test_the_attempt_is_recorded_before_the_append(self):
        """A crash mid-APPEND must still block a second one."""
        seen = {}

        class Peek(FakeImap):
            def append(inner, *args):
                seen["record"] = json.loads(
                    (self.home / "sent.json").read_text(encoding="utf-8"))
                return super().append(*args)

        notifier = notify.ImapNotifier(lambda: "secret", factory=Peek)
        shown = self.preview()
        appendtest.send(self.home, notifier, shown.sha256[:12], MAIL)
        self.assertEqual(seen["record"]["outcome"], "attempting")
        done = json.loads((self.home / "sent.json").read_text(encoding="utf-8"))
        self.assertEqual(done["outcome"], "appended")

    def test_a_unreadable_marker_blocks_a_send(self):
        shown = self.preview()
        (self.home / "sent.json").write_text("not json", encoding="utf-8")
        with self.assertRaises(appendtest.AppendTestError):
            appendtest.send(self.home, self.notifier, shown.sha256[:12], MAIL)
        self.assertEqual(FakeImap.instances, [])


class CliAppendTests(TempCase):
    def setUp(self):
        super().setUp()
        reset_fake()
        self.reads = []

        def read_secret(target):
            self.reads.append(target)
            return "secret"

        for patcher in (
                mock.patch.object(paths, "sync_roots", return_value=[]),
                mock.patch("jobwatch.credentials.read_secret", read_secret),
                mock.patch("jobwatch.notify.imaplib.IMAP4_SSL", FakeImap)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.home = self.tmp / "home"          # self.tmp holds sources.toml, so it's --files

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["appendtest", "--home", str(self.home),
                             "--files", str(self.tmp), *args])
        return code, out.getvalue()

    def sha_from(self, out):
        for line in out.splitlines():
            if line.startswith("sha256"):
                return line.split()[-1]
        self.fail(out)

    def test_default_is_a_preview_with_no_network_and_no_credential(self):
        code, out = self.run_cli()
        self.assertEqual(code, 0, out)
        self.assertIn("Subject: Job watch: mail test", out)
        self.assertIn("To: you@example.com", out)
        self.assertIn("X-Job-Watch-Test: append-test", out)
        self.assertIn("nothing was sent", out.lower())
        self.assertEqual(self.reads, [])
        self.assertEqual(FakeImap.instances, [])
        self.assertTrue((self.home / "appendtest" / "notice.eml").exists())

    def test_live_without_yes_still_sends_nothing(self):
        code, out = self.run_cli("--live")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.reads, [])
        self.assertEqual(FakeImap.instances, [])

    def test_yes_without_live_is_refused(self):
        self.run_cli()
        code, out = self.run_cli("--yes", "--expect", "abc")
        self.assertEqual(code, 2, out)
        self.assertEqual(FakeImap.instances, [])

    def test_yes_needs_the_expected_hash(self):
        self.run_cli("--live")
        code, out = self.run_cli("--live", "--yes")
        self.assertEqual(code, 2, out)
        code, out = self.run_cli("--live", "--yes", "--expect", "000000000000")
        self.assertEqual(code, 2, out)
        self.assertEqual(self.reads, [])
        self.assertEqual(FakeImap.instances, [])

    def test_live_yes_with_the_hash_makes_one_append_then_refuses_more(self):
        code, out = self.run_cli("--live")
        sha = self.sha_from(out)
        code, out = self.run_cli("--live", "--yes", "--expect", sha[:12])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.reads, ["job-watch-mail"])
        self.assertEqual(len(appends()), 1)
        self.assertIn("APPEND", out)
        code, out = self.run_cli("--live", "--yes", "--expect", sha[:12])
        self.assertEqual(code, 2, out)
        self.assertEqual(len(appends()), 1)

    def test_live_yes_failure_reports_and_does_not_retry(self):
        FakeImap.append_status = "NO"
        code, out = self.run_cli("--live")
        sha = self.sha_from(out)
        code, out = self.run_cli("--live", "--yes", "--expect", sha[:12])
        self.assertEqual(code, 1, out)
        self.assertEqual(len(appends()), 1)
        self.assertNotIn("secret", out)

    def test_a_sources_file_with_a_mistake_sends_nothing(self):
        self.edit(self.sources_path, 'host = "mail.example.com"', "")
        code, out = self.run_cli("--live")
        self.assertEqual(code, 1, out)
        self.assertIn("missing key 'host'", out)
        self.assertFalse((self.home / "appendtest").exists())

    def test_the_live_notice_never_sits_in_a_sync_folder(self):
        with mock.patch.object(paths, "sync_roots", return_value=[self.tmp]):
            with self.assertRaises(paths.SyncFolderError):
                self.run_cli("--live")


if __name__ == "__main__":
    unittest.main()
