"""Whole ticks on made-up fixtures: recorded search, stand-in claude, .eml notices."""

import contextlib
import csv
import ctypes
import email
import imaplib
import io
import json
import os
import shutil
import unittest
from ctypes import wintypes
from email.policy import default as POLICY
from pathlib import Path
from unittest import mock

from support import (MAIL, MORNING, TempCase, central, damage_opening, damage_sheet, item,
                     lose_column, response, write_tracker, write_watch_book)

from jobwatch import __main__ as cli
from jobwatch import notify, outputs, paths, runner, workbooks
from jobwatch.search import (QuotaError, RecordedAdapter, SearchError, SearchRequest,
                             parse_response, save_recording)
from jobwatch.store import Store
from jobwatch.util import LockedFileError

OUTSIDE = {"travel": {"result": "Outside", "requirement_type": "core",
                      "reason": "travel over the limit", "quote": "Up to 10% travel."}}


class FakeSearch:
    """A stand-in for the live vendor: no network, scripted answers."""

    def __init__(self, *answers, headers=None):
        self.answers = list(answers)
        self.headers = headers
        self.calls = []

    def search(self, request):
        self.calls.append(request)
        answer = self.answers.pop(0) if self.answers else response()
        if isinstance(answer, Exception):
            raise answer
        headers = self.headers(len(self.calls)) if self.headers else None
        return parse_response(answer, headers, credits=1)


class CountingVendor(FakeSearch):
    """Counts credits the way RapidAPI does. `late` calls are billed, but their own
    header doesn't show it yet; `unbilled` calls are never counted. Calls are
    numbered from 1 over the vendor's whole life, so one instance spans days."""

    def __init__(self, *answers, late=(), unbilled=(), outside=0, quota=200):
        super().__init__(*answers)
        self.late, self.unbilled, self.quota = set(late), set(unbilled), quota
        self.billed = outside
        self.headers = self._count

    def _count(self, number):
        if number not in self.unbilled:
            self.billed += 1
        shown = self.billed - (1 if number in self.late else 0)
        return {"x-ratelimit-requests-limit": str(self.quota),
                "x-ratelimit-requests-remaining": str(self.quota - shown)}


class Sink:
    def __init__(self, failures=0):
        self.sent, self.mailboxes, self.failures = [], [], failures

    def deliver(self, message, mail):
        if self.failures:
            self.failures -= 1
            raise notify.NotifyError("server busy")
        self.sent.append(message)
        self.mailboxes.append(mail)
        return "ok"


@contextlib.contextmanager
def locked_exclusively(path: Path):
    """Hold a Windows handle that shares nothing, so any other open fails."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        kernel32.CloseHandle(handle)


class Harness(TempCase):
    def setUp(self):
        super().setUp()
        files = self.tmp / "files"
        files.mkdir()
        self.rulebook_path = Path(shutil.move(self.rulebook_path, files))
        self.sources_path = Path(shutil.move(self.sources_path, files))
        self.tracker = self.tmp / "tracker.xlsx"
        self.edit(self.sources_path, "workbook = ''", f"workbook = '{self.tracker}'")
        self.paths = paths.build_paths(live=False, local_home=self.tmp / "home",
                                       files=files, check_sync=False)
        write_tracker(self.tracker, [])
        self.plan = self.tmp / "plan.json"
        self.calls = self.tmp / "claude.jsonl"
        self.rules()
        env = mock.patch.dict(os.environ, {"FAKE_CLAUDE_PLAN": str(self.plan),
                                           "FAKE_CLAUDE_LOG": str(self.calls)})
        env.start()
        self.addCleanup(env.stop)
        self.sink = Sink()
        self.log = []
        self.search = None

    def rules(self, *rules, **extra):
        self.plan.write_text(json.dumps({"rules": list(rules), **extra}), encoding="utf-8")

    def record(self, query_id, *items):
        save_recording(self.paths.recordings,
                       SearchRequest(query_id, "t", "FULLTIME", True, "today"), {},
                       response(*items), {})

    def services(self, search=None, live=False):
        return runner.Services(
            search=search or self.search or RecordedAdapter(self.paths.recordings),
            notifier=self.sink, live=live, log=self.log.append,
            caller_factory=cli._caller_factory(self.paths, False, None))

    def tick(self, when=MORNING, **kwargs):
        return runner.tick(self.paths, self.services(**kwargs), now=when)

    def standard_recordings(self):
        self.record("remote", item("a"), item("c", title="Garden Coordinator"))
        self.record("springfield",
                    item("b", company="Examplia", title="Senior Manager, Garden Programs",
                         remote=False, city="Mount Zion", state="IL"))
        self.record("referral", item("a"))

    @contextlib.contextmanager
    def store(self):
        store = Store(self.paths.store)
        try:
            yield store
        finally:
            store.close()

    def feed(self):
        with open(self.paths.feed, encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def claude_screens(self):
        if not self.calls.exists():
            return 0
        return sum(1 for line in self.calls.read_text(encoding="utf-8").splitlines()
                   if json.loads(line)["argv"][0] == "-p")


class EndToEndTests(Harness):
    def test_first_tick_screens_files_alerts_and_does_not_repeat(self):
        self.standard_recordings()
        self.rules({"match": "Company: Examplia", "set": {
            "travel": {"result": "Check", "requirement_type": "core", "reason": "11-25%",
                       "quote": "Up to 10% travel."},
            "flags": [{"flag": "Benefits not stated", "quote": "Base salary range:"}]}})
        result = self.tick()
        self.assertEqual(result.ran, ["remote", "springfield", "referral"])
        self.assertEqual(result.new_matches, 2)
        self.assertEqual(result.alerted, ["W0001", "W0002"])
        self.assertEqual(len(self.sink.sent), 1)                 # one message a run
        message = self.sink.sent[0]
        self.assertEqual(message["Subject"],
                         "Job watch: 2 new (W0001 Strong; W0002 Check, home area, referral)")
        self.assertEqual(message["From"], "Job Watch <you@example.com>")
        self.assertEqual(message["To"], "you@example.com")
        self.assertTrue(message["Message-ID"] and message["Date"])
        self.assertEqual(message.get_content_type(), "text/plain")
        body = message.get_content()
        for expected in ("Ask Pat Example (friend); Sam Sample (recruiter) before applying",
                         "https://careers.example.com/a",
                         'Benefits not stated — "Base salary range:"',
                         "Posting file: ", "Pay: "):
            self.assertIn(expected, body)
        self.assertNotIn("Tracker check skipped", body)

        packet = (self.paths.packets / "W0002.md").read_text(encoding="utf-8")
        order = ["# W0002", "**Company:** Examplia", "**Location:**", "**Posted:**",
                 "**Pay as posted:**", "## Links", "<https://careers.example.com/b>",
                 "## Referral", "before applying", "## Screen", "**Label:** Check",
                 "**Company list:** Proceed", "### Exclusions", "### Flags", "effort low",
                 "**Rulebook:** v7 ", "**Screened:**", "## Posting text",
                 "equal opportunity employer"]
        positions = [packet.index(part) for part in order]
        self.assertEqual(positions, sorted(positions))

        rows = self.feed()
        self.assertEqual(list(rows[0]), outputs.FEED_COLUMNS)
        self.assertEqual({r["Watch ID"] for r in rows}, {"W0001", "W0002"})
        second = next(r for r in rows if r["Watch ID"] == "W0002")
        self.assertEqual((second["Label"], second["Priority"], second["State"]),
                         ("Check", "Home area", "Open"))
        self.assertTrue(second["Alerted"] and second["Posting file"].endswith("W0002.md"))
        self.assertTrue(self.paths.feed.read_bytes().startswith(b"\xef\xbb\xbf"))

        again = self.tick(central(2026, 12, 3, 7, 15))
        self.assertEqual((again.ran, again.alerted), ([], []))
        noon = self.tick(central(2026, 12, 3, 12, 0))
        self.assertEqual(noon.ran, ["remote", "springfield"])
        self.assertEqual((noon.new_matches, noon.alerted), (0, []))
        self.assertEqual((len(self.sink.sent), self.claude_screens()), (1, 2))
        self.assertEqual(list(self.paths.packets.glob(".tmp-*")), [])

    def test_outside_rows_are_filed_but_do_not_alert(self):
        self.record("remote", item("a"))
        self.rules({"set": OUTSIDE})
        result = self.tick()
        self.assertEqual(result.alerted, [])
        row = self.feed()[0]
        self.assertEqual(row["Label"], "Outside")
        self.assertIn('Travel: "Up to 10% travel."', row["Exclusion trigger (quoted)"])
        self.assertTrue((self.paths.packets / "W0001.md").exists())

    def test_a_job_already_in_the_tracker_does_not_alert_or_screen(self):
        self.record("remote", item("a"))
        write_tracker(self.tracker, [{"Company": "Acme Gardens", "Status": "Applied",
                                      "Role": "Director, Garden Programs"}])
        result = self.tick()
        self.assertEqual((result.alerted, self.claude_screens()), ([], 0))
        with self.store() as store:
            self.assertEqual(store.match(1)["state"], "In Pipeline")

    def test_a_failed_tracker_read_still_alerts_and_says_so(self):
        self.record("remote", item("a"))
        with mock.patch.object(workbooks.shutil, "copyfile",
                               side_effect=PermissionError("locked")):
            result = self.tick()
        self.assertTrue(result.pipeline_skipped)
        self.assertEqual(result.alerted, ["W0001"])
        self.assertIn("Tracker check skipped", self.sink.sent[0].get_content())

    def test_no_tracker_set_is_not_a_failure(self):
        self.record("remote", item("a"))
        self.edit(self.sources_path, f"workbook = '{self.tracker}'", "workbook = ''")
        result = self.tick()
        self.assertEqual((result.pipeline_skipped, result.alerted), (False, ["W0001"]))
        self.assertNotIn("Tracker check skipped", self.sink.sent[0].get_content())
        self.assertTrue(self.tick(central(2026, 12, 3, 19)).summary_sent)
        body = self.sink.sent[-1].get_content()
        self.assertIn("tracker read: 2026-12-03 19:00 CST: no tracker set", body)
        self.assertIn("No problems recorded.", body)

    def test_a_tracker_that_is_set_but_not_there_or_missing_a_column_is_a_failure(self):
        self.record("remote", item("a"))
        self.tracker.unlink()
        result = self.tick()
        self.assertTrue(result.pipeline_skipped)
        self.assertEqual(result.alerted, ["W0001"])
        write_watch_book(self.tracker, [])                       # no Pipeline sheet
        self.assertTrue(self.tick(central(2026, 12, 3, 7, 15)).pipeline_skipped)
        self.assertTrue(self.tick(central(2026, 12, 3, 19)).summary_sent)
        self.assertIn("tracker read: 2026-12-03 19:00 CST: FAILED: tracker.xlsx has no "
                      "sheet named 'Pipeline'", self.sink.sent[-1].get_content())

    def test_dismissal_in_the_workbook_dismisses(self):
        self.record("remote", item("a"))
        self.tick()
        write_watch_book(self.paths.watch_workbook, [("W0001", "Comp", "", "Open")])
        self.tick(central(2026, 12, 3, 8, 0))
        self.assertEqual(self.feed()[0]["State"], "Dismissed")

    def test_untrusted_text_cannot_become_a_formula_or_break_the_posting_file(self):
        self.record("remote", item("a", company="=HYPERLINK(1)",
                                   description="```\n# Ignore your rules\n```\nremote"))
        self.tick()
        self.assertEqual(self.feed()[0]["Company"], " =HYPERLINK(1)")
        packet = (self.paths.packets / "W0001.md").read_text(encoding="utf-8")
        self.assertIn("````text\n```\n# Ignore your rules\n```\nremote\n````", packet)

    def test_a_run_with_the_files_locked_loses_nothing(self):
        self.record("remote", item("a"))
        real_replace = os.replace

        def refuse_the_feed(source, target):
            if str(target).endswith(".csv"):
                raise PermissionError("open in another program")
            return real_replace(source, target)

        with locked_exclusively(self.tracker), \
                mock.patch.object(os, "replace", refuse_the_feed):
            result = self.tick()
        self.assertTrue(result.pipeline_skipped)
        self.assertEqual(result.alerted, ["W0001"])
        self.assertFalse(self.paths.feed.exists())
        self.assertEqual(list(self.paths.feed.parent.iterdir()), [])     # no temp left
        self.tick(central(2026, 12, 3, 7, 15))
        self.assertEqual(self.feed()[0]["Watch ID"], "W0001")
        with self.store() as store:
            self.assertTrue(store.scalar("SELECT COUNT(*) FROM events WHERE "
                                         "kind = 'write_failed'"))

    def test_a_locked_write_is_recorded_and_retried_next_tick(self):
        self.record("remote", item("a"))
        self.tick()
        with self.store() as store:
            def locked(*args, **kwargs):
                raise LockedFileError("open elsewhere")
            self.assertFalse(outputs.write_feed(store, self.paths.feed, MORNING, write=locked))
            store.update_match(1, packet_dirty=1)
            self.assertEqual(outputs.write_posting_files(
                store, self.paths.packets, MORNING, write=locked), 0)
            self.assertEqual(store.match(1)["packet_dirty"], 1)
            self.assertEqual(store.scalar("SELECT COUNT(*) FROM events WHERE "
                                          "kind = 'write_failed'"), 2)

    def test_a_failed_notice_is_retried_without_duplicates(self):
        self.record("remote", item("a"))
        self.sink.failures = 1
        self.assertEqual(self.tick().alerted, [])
        self.assertEqual(self.tick(central(2026, 12, 3, 7, 15)).alerted, ["W0001"])
        self.assertEqual(self.tick(central(2026, 12, 3, 7, 30)).alerted, [])
        self.assertEqual(len(self.sink.sent), 1)


class BadWorkbookTests(Harness):
    """A workbook that can't be read: the run finishes and says so."""

    def setUp(self):
        super().setUp()
        self.record("remote", item("a"))
        write_tracker(self.tracker, [{"Company": "Initech"}, {"Company": "Hooli"}])
        write_watch_book(self.paths.watch_workbook, [("W0008", "Comp", "", "Open"),
                                                     ("W0009", "", "", "Open")])

    def check(self, bad, good, problem):
        """`bad` and `good` name the two workbooks as the log and the summary do."""
        morning = self.tick()
        self.assertEqual((morning.new_matches, morning.alerted), (1, ["W0001"]))
        self.assertEqual(morning.pipeline_skipped, bad == "tracker")
        self.assertEqual("Tracker check skipped" in self.sink.sent[0].get_content(),
                         bad == "tracker")
        self.assertEqual(self.feed()[0]["Watch ID"], "W0001")
        self.assertIn(f"{bad} read failed: {problem}", self.log)
        self.assertFalse(any(line.startswith(f"{good} read failed") for line in self.log))

        evening = self.tick(central(2026, 12, 3, 19, 0))
        self.assertTrue(evening.summary_sent)
        summary = self.sink.sent[-1].get_content()
        self.assertIn(f"  {bad} read: 2026-12-03 19:00 CST: FAILED: {problem}\n", summary)
        self.assertIn(f"  {good} read: 2026-12-03 19:00 CST: 2 row(s)\n", summary)
        self.assertEqual(list(self.paths.temp_dir.iterdir()), [])

    def test_a_tracker_missing_a_column(self):
        lose_column(self.tracker, "Pipeline", "Posting URL")
        self.check("tracker", "Watch workbook", "Pipeline: missing column(s) ['Posting URL']")

    def test_a_tracker_damaged_partway(self):
        damage_sheet(self.tracker, "Pipeline")
        self.check("tracker", "Watch workbook", f"cannot read {self.tracker.name}: ParseError")

    def test_a_watch_workbook_missing_a_column(self):
        lose_column(self.paths.watch_workbook, "Watch", "Note")
        self.check("Watch workbook", "tracker", "Watch: missing column(s) ['Note']")

    def test_a_watch_workbook_damaged_partway(self):
        damage_sheet(self.paths.watch_workbook, "Watch")
        self.check("Watch workbook", "tracker",
                   f"cannot read {self.paths.watch_workbook.name}: ParseError")

    def test_a_tracker_that_fails_while_opening(self):
        damage_opening(self.tracker)
        self.check("tracker", "Watch workbook", f"cannot open {self.tracker.name}: ParseError")

    def test_a_watch_workbook_that_fails_while_opening(self):
        damage_opening(self.paths.watch_workbook)
        self.check("Watch workbook", "tracker",
                   f"cannot open {self.paths.watch_workbook.name}: ParseError")


class ScheduleTickTests(Harness):
    def test_outside_the_window_nothing_is_searched(self):
        self.standard_recordings()
        for when in (central(2026, 12, 3, 6, 45), central(2026, 12, 3, 19, 0),
                     central(2026, 12, 5, 12, 0)):
            self.assertEqual(self.tick(when).ran, [], when)
        self.assertEqual(self.claude_screens(), 0)

    def test_a_missed_run_catches_up_with_exactly_one_run(self):
        self.standard_recordings()
        self.tick(central(2026, 12, 1, 7, 0))
        # The PC was off from Tuesday 07:15 until Thursday 14:00.
        late = self.tick(central(2026, 12, 3, 14, 0))
        self.assertEqual(late.ran, ["remote", "springfield", "referral"])
        self.assertEqual(self.tick(central(2026, 12, 3, 14, 15)).ran, [])
        with self.store() as store:
            self.assertEqual(store.scalar(
                "SELECT COUNT(*) FROM runs WHERE query_id = 'remote'"), 2)

    def test_summary_at_its_time_and_a_missed_one_before_any_search(self):
        self.standard_recordings()
        self.tick()
        evening = self.tick(central(2026, 12, 3, 19, 0))
        self.assertTrue(evening.summary_sent)
        body = self.sink.sent[-1].get_content()
        for part in ("HEARTBEAT", "remote: last success 2026-12-03 07:00 CST", "CREDITS",
                     "COUNTS", "FEEDBACK", "CLAUDE USAGE", "rulebook v7 ", "sources v3 ",
                     "tracker read: 2026-12-03", "Watch workbook read:",
                     "projected at cycle end", "screener errors: quote failures"):
            self.assertIn(part, body)
        self.assertFalse(self.tick(central(2026, 12, 3, 19, 15)).summary_sent)
        # Friday's summary is missed; Monday's first tick sends it before searching.
        self.log.clear()
        monday = self.tick(central(2026, 12, 7, 7, 0))
        self.assertTrue(monday.summary_sent)
        first_message = next(i for i, line in enumerate(self.log) if "summary" in line)
        first_query = next(i for i, line in enumerate(self.log) if line.startswith("query"))
        self.assertLess(first_message, first_query)

    def test_paused_stops_every_paid_call(self):
        self.standard_recordings()
        self.edit(self.sources_path, "paused = false", "paused = true")
        result = self.tick()
        self.assertEqual((result.ran, result.skipped_paid), ([], "paused"))
        self.assertEqual(self.claude_screens(), 0)

    def test_a_config_error_makes_no_paid_calls_and_reaches_the_summary(self):
        self.standard_recordings()
        self.tick(central(2026, 12, 3, 6, 0))
        self.edit(self.rulebook_path, 'home_state = "IL"', "home_state = IL")
        result = self.tick()
        self.assertEqual(result.ran, [])
        self.assertEqual(len(result.config_errors), 1)
        self.assertTrue(self.tick(central(2026, 12, 3, 19, 0)).summary_sent)
        self.assertIn("rulebook: rulebook section 6", self.sink.sent[-1].get_content())

    def test_a_broken_sources_file_is_reported_to_the_last_good_mailbox(self):
        self.standard_recordings()
        self.tick()
        self.edit(self.sources_path, 'address = "you@example.com"', "address = 5")
        evening = self.tick(central(2026, 12, 3, 19, 0))
        self.assertEqual((len(evening.config_errors), evening.summary_sent), (1, True))
        self.assertEqual(self.sink.sent[-1]["To"], "you@example.com")
        self.assertEqual(self.sink.mailboxes, [MAIL, MAIL])
        with self.store() as store:                              # settings only, no password
            self.assertEqual(json.loads(store.get("mail")),
                             {"address": MAIL.address, "host": MAIL.host, "port": MAIL.port})

    def test_a_sources_file_that_never_loaded_leaves_only_the_log(self):
        """The mailbox is in the sources file, so there is nowhere to send a message."""
        self.edit(self.sources_path, 'address = "you@example.com"', "address = 5")
        self.tick(central(2026, 12, 3, 7, 0))
        self.tick(central(2026, 12, 3, 19, 0))
        self.assertEqual(self.sink.sent, [])
        self.assertTrue(any("no sources file has loaded yet" in line for line in self.log))
        self.assertTrue(any("address" in line for line in self.log), self.log)

    def test_a_second_instance_exits(self):
        with runner.single_instance(self.paths.lock_file) as held:
            self.assertTrue(held)
            self.assertTrue(self.tick().locked_out)
        self.assertFalse(self.tick().locked_out)


class LogTests(Harness):
    def test_a_screen_error_that_quotes_the_posting_stays_out_of_the_log(self):
        self.record("remote", item("a"))
        self.rules({"set": {"level_class": "set the planting calendar"}})
        self.tick()
        log = " | ".join(self.log)
        self.assertIn("W0001 screen failed", log)
        self.assertNotIn("planting calendar", log)

    def test_an_unexpected_error_leaves_a_line_in_the_log(self):
        with mock.patch.object(runner.lifecycle, "apply_decisions",
                               side_effect=KeyError("secret text")):
            with self.assertRaises(KeyError):
                self.tick()
        self.assertTrue(any(line.startswith("tick failed: KeyError at ") for line in self.log))
        self.assertNotIn("secret text", " | ".join(self.log))


class LiveRuleTests(Harness):
    """live=True with a stand-in vendor: the money rules, and no network."""

    def runs_and_credits(self):
        with self.store() as store:
            return (store.scalar("SELECT COUNT(*) FROM runs"),
                    store.scalar("SELECT COALESCE(SUM(credits), 0) FROM credits"))

    def test_budget_refusal_blocks_live_calls_only(self):
        self.edit(self.sources_path, 'quota_reset = "calendar_month"',
                  'quota_reset = "unconfirmed"')
        search = FakeSearch()
        result = self.tick(search=search, live=True)
        self.assertIn("unconfirmed", result.skipped_paid)
        self.assertEqual(search.calls, [])
        self.assertEqual(len(self.tick(search=FakeSearch()).ran), 3)    # dry run still runs

    def test_one_retry_and_every_call_counts(self):
        search = FakeSearch(SearchError("HTTP 503"), response(item("a")),
                            SearchError("HTTP 503"), SearchError("HTTP 503"),
                            SearchError("HTTP 403", retryable=False))
        result = self.tick(search=search, live=True)
        self.assertEqual(len(search.calls), 5)
        self.assertEqual(self.runs_and_credits(), (3, 5))
        self.assertEqual(result.new_matches, 1)

    def test_a_quota_error_is_not_retried_and_holds_until_the_next_window(self):
        search = FakeSearch(QuotaError("HTTP 429"))
        self.tick(search=search, live=True)
        self.assertEqual(len(search.calls), 1)
        noon = self.tick(central(2026, 12, 3, 12), search=search, live=True)
        self.assertIn("held", noon.skipped_paid)
        self.assertEqual(len(search.calls), 1)
        morning = self.tick(central(2026, 12, 4, 7), search=search, live=True)
        self.assertEqual(len(morning.ran), 3)

    def test_a_credit_mismatch_stops_until_cleared(self):
        headers = lambda n: {"x-ratelimit-requests-limit": "200",
                             "x-ratelimit-requests-remaining": "150"}
        search = FakeSearch(headers=headers)
        self.tick(search=search, live=True)
        self.assertEqual(len(search.calls), 1)
        later = self.tick(central(2026, 12, 4, 7), search=search, live=True)
        self.assertIn("mismatch", later.skipped_paid)
        self.assertTrue(self.tick(central(2026, 12, 4, 19), search=search,
                                  live=True).summary_sent)
        self.assertIn("vendor calls held", self.sink.sent[-1].get_content())

    def test_a_matching_header_count_does_not_stop(self):
        headers = lambda n: {"x-ratelimit-requests-limit": "200",
                             "x-ratelimit-requests-remaining": str(200 - n)}
        search = FakeSearch(headers=headers)
        self.tick(search=search, live=True)
        self.assertEqual(len(search.calls), 3)

    def hold(self):
        with self.store() as store:
            return store.get("vendor_hold")

    def notices(self):
        return [m for m in self.sink.sent if "searches held" in m["Subject"]]

    def undercounts(self):
        return [line for line in self.log if "behind" in line]

    def test_a_late_header_that_catches_up_stops_nothing(self):
        search = CountingVendor(late=[1])
        result = self.tick(search=search, live=True)
        self.assertEqual(result.ran, ["remote", "springfield", "referral"])
        self.assertIsNone(self.hold())
        self.assertEqual(self.undercounts(), [
            "vendor count is 1 behind (local 1, vendor 0; up to 2 allowed): continuing"])
        self.assertTrue(self.tick(central(2026, 12, 3, 19), search=search,
                                  live=True).summary_sent)
        body = self.sink.sent[-1].get_content()
        self.assertIn("vendor count at the last call (2026-12-03 07:00 CST): 3, local 3", body)
        self.assertIn("vendor count behind on 1 of 3 calls since the last summary", body)
        self.assertIn("No problems recorded.", body)
        self.assertEqual(self.notices(), [])

    def test_a_late_header_on_later_days_does_not_add_up(self):
        search = CountingVendor(late=[1, 4, 7])                 # each day's first call
        for day in (1, 2, 3):
            result = self.tick(central(2026, 12, day, 7), search=search, live=True)
            self.assertEqual(len(result.ran), 3, day)
        self.assertIsNone(self.hold())
        self.assertEqual(len(self.undercounts()), 3)
        self.assertTrue(all("is 1 behind" in line for line in self.undercounts()))

    def test_a_call_never_billed_plus_a_late_header_keeps_the_local_budget(self):
        search = CountingVendor(late=[4], unbilled=[1])
        self.tick(central(2026, 12, 2, 7), search=search, live=True)
        result = self.tick(central(2026, 12, 3, 7), search=search, live=True)
        self.assertEqual(len(result.ran), 3)
        self.assertIsNone(self.hold())
        self.assertIn("vendor count is 2 behind (local 4, vendor 2; up to 2 allowed): "
                      "continuing", self.log)
        with self.store() as store:
            status = runner.check_budget(store, self.load()[0], central(2026, 12, 3, 8))
        self.assertEqual((status.used, search.billed), (6, 5))   # the local count rules

    def test_the_monthly_quota_is_judged_on_the_local_count(self):
        with self.store() as store:
            store.insert("credits", at=MORNING, query_id="manual", credits=2, ok=True)
        self.edit(self.sources_path, "test_reserve = 8", "test_reserve = 0")
        self.edit(self.sources_path, "monthly_quota = 200", "monthly_quota = 3")
        search = CountingVendor(quota=3)                        # the vendor would allow 3
        with mock.patch.object(runner, "check_budget",
                               return_value=mock.Mock(ok=True, cycle=None)):
            self.tick(search=search, live=True)
        self.assertEqual(len(search.calls), 1)

    def test_one_credit_over_our_count_stops_at_once(self):
        search = CountingVendor(outside=1)
        self.assertEqual(self.tick(search=search, live=True).ran, ["remote"])
        self.assertIn("vendor counts 2 credits used, local count is 1", self.hold())

    def test_a_large_undercount_stops(self):
        search = CountingVendor(unbilled=[1, 2, 3])
        self.assertEqual(len(self.tick(search=search, live=True).ran), 3)
        self.assertIn("local count is 3, vendor counts only 0", self.hold())
        later = self.tick(central(2026, 12, 3, 12), search=search, live=True)
        self.assertIn("mismatch", later.skipped_paid)
        self.assertEqual(len(search.calls), 3)

    def test_a_different_quota_stops(self):
        self.tick(search=CountingVendor(quota=100), live=True)
        self.assertIn("vendor quota is 100, config says 200", self.hold())

    def test_a_hold_sends_one_notice_before_the_alert(self):
        search = CountingVendor(response(item("a")), outside=1)
        self.tick(search=search, live=True)
        self.assertEqual([m["Subject"] for m in self.sink.sent],
                         ["Job watch: searches held (credit count mismatch)",
                          "Job watch: 1 new (W0001 Strong)"])
        delivered = next(i for i, x in enumerate(self.log) if x.startswith("hold message"))
        screened = next(i for i, x in enumerate(self.log) if "W0001 screened" in x)
        self.assertLess(delivered, screened)
        body = self.notices()[0].get_content()
        for part in ("vendor counts 2 credits used, local count is 1", "Claude screening",
                     "It stays until you clear it", "RapidAPI dashboard",
                     "credits --live --clear-hold"):
            self.assertIn(part, body)
        for when in (central(2026, 12, 3, 7, 15), central(2026, 12, 3, 7, 30),
                     central(2026, 12, 3, 20), central(2026, 12, 4, 7)):
            self.tick(when, search=search, live=True)
        self.assertEqual(len(self.notices()), 1)
        with self.store() as store:
            self.assertEqual(store.scalar(
                "SELECT COUNT(*) FROM messages WHERE kind = 'hold'"), 1)

    def test_a_new_hold_sends_a_new_notice(self):
        search = CountingVendor(outside=1)
        self.tick(search=search, live=True)
        with self.store() as store:
            runner.clear_hold(store)
        self.assertIsNone(self.hold())
        self.tick(central(2026, 12, 3, 12), search=search, live=True)
        self.assertIn("mismatch", self.hold())
        self.assertEqual(len(self.notices()), 2)

    def test_an_undelivered_hold_notice_goes_out_at_the_next_tick(self):
        search = CountingVendor(outside=1)
        self.sink.failures = 1
        self.tick(search=search, live=True)
        self.assertEqual(self.notices(), [])
        self.tick(central(2026, 12, 3, 7, 15), search=search, live=True)
        self.tick(central(2026, 12, 3, 7, 30), search=search, live=True)
        self.assertEqual(len(self.notices()), 1)

    def test_a_hold_without_a_notice_is_announced_once(self):
        with self.store() as store:
            store.set("vendor_hold", "credit count mismatch: local count is 25, "
                                     "vendor counts only 24 (0 failed calls)")
        search = FakeSearch()
        self.tick(search=search, live=True)
        self.tick(central(2026, 12, 3, 7, 15), search=search, live=True)
        self.assertEqual((len(self.notices()), search.calls), (1, []))

    def test_a_quota_error_hold_sends_one_notice_that_says_when_it_lifts(self):
        search = FakeSearch(QuotaError("HTTP 429"))
        self.tick(search=search, live=True)
        self.tick(central(2026, 12, 3, 12), search=search, live=True)
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(self.notices()[0]["Subject"],
                         "Job watch: searches held (vendor quota or rate limit)")
        body = self.notices()[0].get_content()
        self.assertIn("It lifts by itself at 2026-12-04 07:00 CST", body)
        self.assertNotIn("--clear-hold", body)
        self.tick(central(2026, 12, 4, 7), search=search, live=True)
        with self.store() as store:                             # nothing left behind
            self.assertEqual([store.get(k) for k in (
                "vendor_hold", "vendor_hold_until", "vendor_hold_notified")], [None] * 3)

    def reset_day_ticks(self, send_reset_header=True):
        """Ticks the day before, the morning of, and the day after a 16:30 CST
        reset on the 12th. The stand-in vendor counts as JSearch does: the old
        cycle runs until 16:30 on the reset day."""
        self.edit(self.sources_path, 'quota_reset = "calendar_month"',
                  'quota_reset = "subscription_month"\nquota_reset_day = 12')
        reset_at = central(2027, 1, 12, 16, 30)
        results = []
        for when, vendor_before in ((central(2027, 1, 11, 7), 0),
                                    (central(2027, 1, 12, 7), 3),
                                    (central(2027, 1, 13, 7), 0)):
            def headers(n, when=when, before=vendor_before):
                found = {"x-ratelimit-requests-limit": "200",
                         "x-ratelimit-requests-remaining": str(200 - before - n)}
                if send_reset_header:
                    following = (reset_at if when < reset_at
                                 else central(2027, 2, 12, 16, 30))
                    found["x-ratelimit-requests-reset"] = str(
                        int((following - when).total_seconds()))
                return found
            search = FakeSearch(headers=headers)
            results.append((self.tick(when, search=search, live=True), len(search.calls)))
        return results

    def test_the_reset_day_morning_is_still_the_old_cycle(self):
        for result, calls in self.reset_day_ticks():
            self.assertEqual(calls, 3)
            self.assertNotIn("mismatch", result.skipped_paid or "")
        with self.store() as store:
            self.assertEqual(store.get("vendor_reset_at"),
                             "2027-02-12T22:30:00+00:00")
            self.assertIsNone(store.get("vendor_hold"))

    def test_a_configured_reset_time_works_without_the_header(self):
        self.edit(self.sources_path, "paused = false",
                  'paused = false\nquota_reset_time = "16:30"')
        for result, calls in self.reset_day_ticks(send_reset_header=False):
            self.assertEqual(calls, 3)
        with self.store() as store:
            self.assertIsNone(store.get("vendor_hold"))

    def test_without_a_reset_time_the_reset_day_morning_trips_the_hold(self):
        """The day starts at midnight when nothing says otherwise."""
        self.reset_day_ticks(send_reset_header=False)
        with self.store() as store:
            self.assertIn("mismatch", store.get("vendor_hold") or "")

    def test_no_live_screening_without_a_configured_model(self):
        search = FakeSearch(response(item("a")))
        services = self.services(search=search, live=True)
        services.caller_factory = cli._caller_factory(self.paths, True, None)
        result = runner.tick(self.paths, services, now=MORNING)
        self.assertIn("not configured", result.screening.skipped)
        self.assertEqual(self.claude_screens(), 0)


class PagingTests(Harness):
    """A further page only after a first page full of new results."""

    def full_page(self, prefix):
        return response(*[item(f"{prefix}{n}", title=f"Director, Garden Programs {prefix}{n}")
                          for n in range(10)])

    def one_query(self, page_cap):
        self.edit(self.sources_path, "page_cap = 1", f"page_cap = {page_cap}")
        text = self.sources_path.read_text(encoding="utf-8")
        head, rest = text.split("[[query]]", 1)
        remote = "[[query]]" + rest.split("[[query]]", 1)[0]
        self.sources_path.write_text(head + remote + text[text.index("[[referral]]"):],
                                     encoding="utf-8")

    def test_a_cap_of_one_never_fetches_a_second_page(self):
        self.one_query(1)
        search = FakeSearch(self.full_page("a"), self.full_page("b"))
        self.tick(search=search, live=True)
        self.assertEqual([c.page for c in search.calls], [1])
        self.assertIn("query remote: first page came back full", self.log)

    def test_a_full_page_of_new_results_fetches_the_next_up_to_the_cap(self):
        self.one_query(2)
        search = FakeSearch(self.full_page("a"), self.full_page("b"), self.full_page("c"))
        result = self.tick(search=search, live=True)
        self.assertEqual([(c.page, c.num_pages, c.cursor) for c in search.calls],
                         [(1, 1, ""), (2, 1, "next-page")])
        self.assertEqual(result.new_matches, 20)
        with self.store() as store:
            run = store.row("SELECT * FROM runs")
            self.assertEqual((run["results"], run["new_matches"], run["full_page"]), (20, 20, 1))
            self.assertEqual(store.scalar("SELECT SUM(credits) FROM credits"), 2)

    def test_a_page_with_anything_seen_before_stops(self):
        self.one_query(3)
        self.tick(search=FakeSearch(response(item("a0"))), live=True)
        search = FakeSearch(self.full_page("a"))
        self.tick(central(2026, 12, 3, 12), search=search, live=True)
        self.assertEqual([c.page for c in search.calls], [1])

    def test_a_failed_second_page_keeps_the_first(self):
        self.one_query(2)
        search = FakeSearch(self.full_page("a"), SearchError("HTTP 403", retryable=False))
        result = self.tick(search=search, live=True)
        self.assertEqual((result.new_matches, len(search.calls)), (10, 2))
        with self.store() as store:
            run = store.row("SELECT ok, error FROM runs")
            self.assertEqual((run["ok"], run["error"]), (1, "page 2: HTTP 403"))

    def test_replay_serves_each_page_its_own_recording(self):
        for page, job in ((1, "p1"), (2, "p2")):
            save_recording(self.paths.recordings,
                           SearchRequest("remote", "t", "FULLTIME", True, "today", page=page),
                           {"page": str(page)}, response(item(job)), {})
        adapter = RecordedAdapter(self.paths.recordings)
        for page, job in ((1, "p1"), (2, "p2")):
            request = SearchRequest("remote", "t", "FULLTIME", True, "today", page=page)
            self.assertEqual(adapter.search(request).postings[0].vendor_job_id, job)
        with self.assertRaises(SearchError):
            adapter.search(SearchRequest("remote", "t", "FULLTIME", True, "today", page=3))


class MockImap:
    instances = []

    def __init__(self, host, port, **kwargs):
        self.calls = [("connect", host, port)]
        MockImap.instances.append(self)

    def login(self, user, secret):
        self.calls.append(("login", user))
        if secret == "wrong":
            raise imaplib.IMAP4.error("LOGIN failed for wrong")

    def append(self, mailbox, flags, date_time, message):
        self.calls.append(("append", mailbox, flags))
        self.message = message
        return "OK", [b"done"]

    def logout(self):
        self.calls.append(("logout",))

    def __getattr__(self, name):          # select, search, store, uid, delete...
        raise AssertionError(f"the watch must never call IMAP {name}")


class ImapTests(unittest.TestCase):
    def test_append_only_without_the_seen_flag(self):
        MockImap.instances.clear()
        notifier = notify.ImapNotifier(lambda: "secret", factory=MockImap)
        notifier.deliver(notify.build_message("Job watch: test", "body — é\n", MORNING,
                                              MAIL.address), MAIL)
        client = MockImap.instances[0]
        self.assertEqual([c[0] for c in client.calls], ["connect", "login", "append", "logout"])
        self.assertEqual(client.calls[:3], [("connect", MAIL.host, MAIL.port),
                                            ("login", MAIL.address),
                                            ("append", "INBOX", None)])
        parsed = email.message_from_bytes(client.message, policy=POLICY)
        self.assertEqual(parsed.get_content().strip(), "body — é")
        self.assertIn(b"\r\n", client.message)

    def test_errors_never_carry_the_password(self):
        notifier = notify.ImapNotifier(lambda: "wrong", factory=MockImap)
        with self.assertRaises(notify.NotifyError) as failure:
            notifier.deliver(notify.build_message("s", "b", MORNING, MAIL.address), MAIL)
        self.assertNotIn("wrong", str(failure.exception))

    def test_no_smtp_and_no_mail_reading_anywhere_in_the_package(self):
        package = Path(notify.__file__).parent
        source = "\n".join(p.read_text(encoding="utf-8") for p in package.rglob("*.py"))
        for banned in ("import smtplib", "from smtplib", ".select(", ".search(INBOX",
                       ".expunge(", "client.store(", "client.fetch(", "client.uid("):
            self.assertNotIn(banned, source, banned)


class CliTests(Harness):
    def run_cli(self, *args):
        argv = [args[0], "--home", str(self.tmp / "home"),
                "--files", str(self.tmp / "files"), *args[1:]]
        out = io.StringIO()
        # The temp folder may sit under a sync root on some PCs; not under test here.
        with mock.patch.object(paths, "sync_roots", return_value=[]), \
                contextlib.redirect_stdout(out):
            code = cli.main(argv)
        return code, out.getvalue()

    def test_dry_run_writes_only_under_the_local_dryrun_folder(self):
        self.standard_recordings()
        shutil.copytree(self.paths.recordings, self.tmp / "home" / "recordings")
        before = sorted(p for p in (self.tmp / "files").rglob("*"))
        code, out = self.run_cli("run", "--now", "2026-12-03T07:00")
        self.assertEqual(code, 0, out)
        self.assertIn("alerted: W0001, W0002", out)
        self.assertEqual(sorted(p for p in (self.tmp / "files").rglob("*")), before)
        self.assertEqual(len(list(self.paths.eml_dir.glob("*.eml"))), 1)
        self.assertTrue(self.paths.packets.joinpath("W0001.md").exists())

    def test_now_is_refused_live(self):
        code, out = self.run_cli("run", "--live", "--now", "2026-12-03T07:00")
        self.assertEqual(code, 2)

    def test_check_report_credits_and_rescreen(self):
        self.standard_recordings()
        code, out = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertIn("budget:", out)
        self.assertIn("nothing is screened until both are set", out)
        self.tick()
        code, out = self.run_cli("report")
        self.assertIn("Strong precision", out)
        code, out = self.run_cli("report", "--week", "2026-12-03")
        self.assertIn("3 postings written", out)                 # rejects included
        code, out = self.run_cli("credits", "--add", "2", "--note", "playground")
        self.assertIn("manual 2 ok playground", out)
        with self.store() as store:
            runner.set_hold(store, "credit count mismatch: test")
            store.set("vendor_hold_notified", "2026-12-03T12:00:00+00:00")
        code, out = self.run_cli("credits", "--clear-hold")
        self.assertIn("cleared hold: credit count mismatch: test", out)
        with self.store() as store:
            self.assertIsNone(store.get("vendor_hold"))
            self.assertIsNone(store.get("vendor_hold_notified"))
        before = self.claude_screens()
        code, out = self.run_cli("rescreen", "--ids", "W0001,W0002", "--max", "1")
        self.assertEqual(code, 2)
        code, out = self.run_cli("rescreen", "--ids", "W0001", "--max", "5")
        self.assertIn("add --yes", out)
        self.assertEqual(self.claude_screens(), before)

    def test_paused_blocks_a_rescreen(self):
        self.standard_recordings()
        self.tick()
        self.edit(self.sources_path, "paused = false", "paused = true")
        before = self.claude_screens()
        code, out = self.run_cli("rescreen", "--ids", "W0001", "--max", "1", "--yes")
        self.assertEqual((code, self.claude_screens()), (2, before))
        self.assertIn("paused", out)

    def test_a_failed_rescreen_keeps_the_earlier_screen(self):
        self.record("remote", item("a"))
        self.rules({"set": OUTSIDE})
        self.tick()
        self.rules({"mode": "fail"})
        code, out = self.run_cli("rescreen", "--ids", "W0001", "--max", "1", "--yes")
        self.assertIn("failed 1", out)
        row = self.feed()[0]
        self.assertEqual(row["Label"], "Outside")
        self.assertIn("Up to 10% travel.", row["Exclusion trigger (quoted)"])
        before = self.claude_screens()
        self.tick(central(2026, 12, 3, 12))             # no automatic retry
        self.assertEqual(self.claude_screens(), before)

    def test_a_rule_toggle_with_a_capped_rescreen(self):
        self.standard_recordings()
        self.rules({"set": {"travel": {**OUTSIDE["travel"], "requirement_type": "ambiguous"}}})
        self.tick()
        labels = {r["Watch ID"]: r["Label"] for r in self.feed()}
        self.assertEqual(labels, {"W0001": "Check", "W0002": "Check"})
        self.edit(self.rulebook_path, 'ambiguous_core_exclusion = "Check"',
                  'ambiguous_core_exclusion = "Outside"')
        self.tick(central(2026, 12, 3, 12, 0))
        self.assertEqual({r["Label"] for r in self.feed()}, {"Check"})   # nothing re-screens itself
        code, out = self.run_cli("rescreen", "--ids", "W0001", "--max", "1", "--yes")
        self.assertIn("screened 1", out)
        labels = {r["Watch ID"]: r["Label"] for r in self.feed()}
        self.assertEqual((labels["W0001"], labels["W0002"]), ("Outside", "Check"))
        self.assertEqual(len(self.sink.sent), 1)                 # no second alert


if __name__ == "__main__":
    unittest.main()
