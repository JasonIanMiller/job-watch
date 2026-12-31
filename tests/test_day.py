"""The day report on made-up data: what it shows, and that it changes nothing."""

import contextlib
import datetime as dt
import hashlib
import html
import io
import json
import os
import shutil
import sqlite3
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from support import TempCase, central, item, response, write_watch_book
from test_runner import CountingVendor, FakeSearch, Harness

from jobwatch import day, notify, outputs, paths, runner
from jobwatch.search import JSearchAdapter, QuotaError, SearchError
from jobwatch.screen import claude_cli
from jobwatch.store import Store
from jobwatch.util import iso

THURSDAY = dt.date(2026, 12, 3)
PRIVATE = "TEXT-FROM-A-POSTING"
READY = {"state": "Ready", "result": 0, "missed": 0,
         "last": "2026-12-03T20:00:01.0000000-06:00",
         "next": "2026-12-03T20:15:00.0000000-06:00"}
MISMATCH = "credit count mismatch: local count is 5, vendor counts only 1 (0 failed calls)"
SLOTS = (("remote", "07:00"), ("springfield", "07:00"), ("referral", "07:00"),
         ("remote", "12:00"), ("springfield", "12:00"))


def at(hhmm, date=THURSDAY, second=1):
    hour, minute = (int(part) for part in hhmm.split(":"))
    return central(date.year, date.month, date.day, hour, minute) + dt.timedelta(seconds=second)


class DayCase(TempCase):
    """The folders of a live watch: your files, the store, the log, and recordings."""

    def setUp(self):
        super().setUp()
        files = self.tmp / "files"
        files.mkdir()
        self.sources_path = Path(shutil.move(self.sources_path, files))
        self.paths = paths.build_paths(live=True, local_home=self.tmp / "home",
                                       files=files, check_sync=False)
        self.book()
        self.count = 0
        with self.store() as store:
            store.set("installed_at", iso(central(2026, 12, 1, 6)))
            store.set("pipeline_read", "2026-12-03 20:00 CST: 4 row(s)")

    @contextlib.contextmanager
    def store(self):
        store = Store(self.paths.store)
        try:
            yield store
        finally:
            store.close()

    def book(self, *rows):
        write_watch_book(self.paths.watch_workbook, list(rows))

    def log(self, moment, text, name="watch.log"):
        self.paths.log_dir.mkdir(parents=True, exist_ok=True)
        with open(self.paths.log_dir / name, "a", encoding="utf-8") as handle:
            handle.write(f"{iso(moment)} {text}\n")

    def ran(self, query, slot, start=None, date=THURSDAY, ok=True, error=None, log=True):
        """One search, as the runner stores and logs it."""
        start = at(start or slot, date)
        with self.store() as store:
            store.insert("runs", query_id=query, slot=at(slot, date, 0), started_at=start,
                         ok=ok, error=error, results=4 if ok else 0, new_matches=1 if ok else 0)
            store.insert("credits", at=start, query_id=query, credits=1, ok=ok, note=error)
        if log:
            self.log(start + dt.timedelta(seconds=5),
                     f"query {query}: 4 results, 1 new, 3 rejected" if ok
                     else f"query {query} failed: {error}")

    def header(self, moment, used, limit=200):
        folder = self.paths.recordings
        folder.mkdir(parents=True, exist_ok=True)
        moment = moment.astimezone(dt.timezone.utc)
        (folder / f"remote__{moment:%Y%m%dT%H%M%S}000000Z.json").write_text(json.dumps({
            "query_id": "remote", "recorded_at": moment.isoformat(),
            "headers": {"x-ratelimit-requests-limit": str(limit),
                        "x-ratelimit-requests-remaining": str(limit - used)},
            "response": {"data": {"jobs": [{"job_description": PRIVATE}]}}}), encoding="utf-8")

    def match(self, label="Check", company="Acme Gardens", title="Garden Manager", **extra):
        self.count += 1
        watch_id = f"W{self.count:04d}"
        values = {"city": "Springfield", "state_region": "Illinois", "country": "US",
                  "description": PRIVATE, "screened_at": at("07:00"),
                  "screen_status": "screened",
                  "screen": {"composed": {"items": [{"quote": PRIVATE}]}}, **extra}
        with self.store() as store:
            store.insert("matches", watch_id=watch_id, merge_key=watch_id, company=company,
                         title=title, first_seen=at("07:00"), last_seen=at("07:00"),
                         label=label, passed=1, **values)
        return watch_id

    def screened(self, label="Check", when="07:00", date=THURSDAY, log=True, **extra):
        watch_id = self.match(label, **extra)
        self.call(watch_id, "ok", when, date)
        if log:
            self.log(at(when, date) + dt.timedelta(seconds=30),
                     f"{watch_id} screened: {label} (Garden Manager)")
        return watch_id

    def call(self, watch_id, outcome, when="07:00", date=THURSDAY):
        with self.store() as store:
            store.insert("claude_calls", at=at(when, date), outcome=outcome,
                         match_id=store.by_watch_id(watch_id)["id"],
                         error=None if outcome == "ok" else PRIVATE)

    def message(self, kind, subject, when, date=THURSDAY, ok=True, ids="", error=None,
                delivered=None):
        with self.store() as store:
            store.insert("messages", at=at(when, date), kind=kind, subject=subject,
                         watch_ids=ids, ok=ok, error=error)
        self.log(at(delivered or when, date, 40),
                 f"{kind} message delivered: {subject}" if ok
                 else f"{kind} message not delivered; will retry: {error}")

    def history(self, watch_id, state, when, date=THURSDAY, reason=None):
        with self.store() as store:
            store.insert("state_history", match_id=store.by_watch_id(watch_id)["id"],
                         at=at(when, date), state=state, reason=reason)

    def dismiss(self, watch_id, when, reason="Other", date=THURSDAY):
        """The two rows one dismissal writes, and the reason it stores."""
        with self.store() as store:
            store.execute("UPDATE matches SET dismiss_reason = ? WHERE watch_id = ?",
                          reason, watch_id)
        self.history(watch_id, "Dismiss set", when, date, reason)
        self.history(watch_id, "Dismissed", when, date, reason)

    def summary(self, date=THURSDAY, when="19:00"):
        self.message("summary", "Job watch summary: ok, 2 new, 195 credits left", when, date)

    def searches(self, date=THURSDAY, skip=()):
        for query, slot in SLOTS:
            if (query, slot) not in skip:
                self.ran(query, slot, date=date)

    def clean_day(self):
        self.searches()
        self.header(at("12:00", second=10), used=5)
        self.screened("Check")
        self.screened("Outside", title="Garden Lead")
        self.message("alert", "Job watch: 1 new (W0001 Check)", "07:00", ids="W0001",
                     delivered="07:03")
        self.summary()

    def report(self, date=THURSDAY, now=None, task=READY):
        def read_task():
            if isinstance(task, Exception):
                raise task
            return task
        return day.build(self.paths, date, now or at("20:05", date), read_task=read_task)

    def statuses(self, report):
        """{(query, slot): result text}"""
        return {(row[1], row[0]): row[2] for row in report.section("Searches").rows}

    def only_problem(self, report):
        self.assertEqual(len(report.problems), 1, [p.what for p in report.problems])
        return report.problems[0]


class CleanDayTests(DayCase):
    def test_a_clean_day_is_ok_and_complete(self):
        self.clean_day()
        report = self.report()
        self.assertEqual(report.problems, [])
        self.assertTrue(report.status.startswith("OK"))
        self.assertEqual([s.title for s in report.sections],
                         ["Searches", "Credits", "Postings screened", "Messages",
                          "Outcomes recorded", "Task"])
        self.assertEqual(set(self.statuses(report).values()), {"On time"})
        self.assertEqual(len(report.section("Searches").rows), 5)
        self.assertIn("5 searches ran", report.section("Searches").notes[0])
        self.assertEqual(report.section("Searches").rows[0][3], "4 results, 1 new")
        with self.store() as store:
            store.execute("UPDATE runs SET results = 1")
        self.assertEqual(self.report().section("Searches").rows[0][3], "1 result, 1 new")
        screened = report.section("Postings screened")
        self.assertIn("2 screened: 1 Check, 1 Outside", screened.notes[0])
        self.assertEqual(screened.rows[0], ("W0001", "Check", "Acme Gardens",
                                            "Garden Manager", "Springfield, Illinois"))

    def test_credits(self):
        self.clean_day()
        credits = dict(self.report().section("Credits").rows)
        self.assertEqual(credits["Used that day"], "5")
        self.assertIn("5 of 200", credits["Used this cycle"])
        self.assertEqual(credits["Left"], "195")
        # 20 weekdays remain in December 2026 after the 3rd, 5 searches each.
        self.assertIn("105 at cycle end", credits["Projected"])
        self.assertIn("113 of 200", credits["Projected"])
        self.assertIn("Agrees", credits["Newest vendor header"])

    def test_messages_show_when_they_were_delivered(self):
        self.clean_day()
        rows = self.report().section("Messages").rows
        self.assertEqual([(r[0], r[1], r[3]) for r in rows],
                         [("07:03", "Alert", "Yes"), ("19:00", "Summary", "Yes")])

    def test_the_day_runs_midnight_to_midnight_central(self):
        self.clean_day()
        self.summary(dt.date(2026, 12, 2))                      # 00:00 UTC on the 3rd
        self.assertEqual(len(self.report().section("Messages").rows), 2)
        self.assertIn("19:00", self.report().section("Messages").rows[-1][0])

    def test_before_a_run_time_the_search_is_not_due(self):
        self.ran("remote", "07:00")
        self.ran("springfield", "07:00")
        self.ran("referral", "07:00")
        report = self.report(now=at("09:00"))
        self.assertEqual(self.statuses(report)["remote", "12:00"], "Not due yet")
        self.assertEqual(report.problems, [])
        self.assertIn("so far", report.status)
        waiting = self.report(now=at("12:04"))                  # the run may be in progress
        self.assertIn("Due", self.statuses(waiting)["remote", "12:00"])
        self.assertEqual(waiting.problems, [])


class SearchTests(DayCase):
    def held_morning(self):
        """One search, a hold, then a catch-up at 12:45."""
        self.ran("remote", "07:00")
        self.log(at("07:00", second=20), "credit count mismatch, vendor calls held: "
                                         + MISMATCH.split(": ", 1)[1])
        for minute in ("07:15", "07:30", "12:00", "12:30"):
            self.log(at(minute), f"no paid calls: held: {MISMATCH}")

    def caught_up(self):
        for query, slot in (("remote", "12:00"), ("springfield", "12:00"),
                            ("referral", "07:00")):
            self.ran(query, slot, "12:45")
        self.header(at("12:45", second=10), used=4)
        self.summary()

    def test_a_hold_that_ended(self):
        self.held_morning()
        self.caught_up()
        report = self.report()
        self.assertTrue(report.status.startswith("ATTENTION"))
        problem = self.only_problem(report)
        self.assertFalse(problem.open)
        for part in ("07:00", "last held run 12:30", "4 held runs", "credit count mismatch"):
            self.assertIn(part, problem.what)
        self.assertIn("12:45", problem.over)
        self.assertNotIn("cleared", problem.what + problem.over)
        self.assertEqual(self.statuses(report), {
            ("remote", "07:00"): "On time",
            ("springfield", "07:00"): "Replaced by the 12:45 run",
            ("referral", "07:00"): "Late: ran 12:45",
            ("remote", "12:00"): "Late: ran 12:45",
            ("springfield", "12:00"): "Late: ran 12:45"})
        self.assertIn("0 still open", report.status)

    def test_an_active_hold_says_what_to_do(self):
        self.held_morning()
        with self.store() as store:
            store.set("vendor_hold", MISMATCH)
        report = self.report(now=at("12:35"))
        hold = next(p for p in report.problems if "held" in p.what)
        self.assertTrue(hold.open)
        self.assertIn("RapidAPI dashboard", hold.todo)
        self.assertIn("credits --live --clear-hold", hold.command)
        missed = next(p for p in report.problems if "didn't run" in p.what)
        self.assertTrue(missed.open)
        self.assertIn("Not run: held", self.statuses(report)["springfield", "12:00"])

    def test_a_hold_cleared_before_any_search_ran_is_over(self):
        self.held_morning()
        report = self.report(now=at("12:35"))                   # no hold is stored
        hold = next(p for p in report.problems if "last held run" in p.what)
        self.assertIn("No hold is in force now", hold.over)

    def test_a_past_hold_ended_on_a_later_day_is_labeled(self):
        self.held_morning()
        self.summary()
        friday = dt.date(2026, 12, 4)
        self.searches(friday)
        report = self.report(now=at("20:00", friday))
        self.assertIn("2026-12-04 07:00 (as of now)", report.problems[0].over)
        self.assertEqual(self.statuses(report)["remote", "12:00"],
                         "Not run: held (credit count mismatch)")

    def test_a_hold_carried_in_from_the_day_before(self):
        wednesday = dt.date(2026, 12, 2)
        self.log(at("18:45", wednesday), f"no paid calls: held: {MISMATCH}")
        self.log(at("00:00"), f"no paid calls: held: {MISMATCH}")
        self.log(at("07:00"), f"no paid calls: held: {MISMATCH}")
        with self.store() as store:
            store.set("vendor_hold", MISMATCH)
        hold = next(p for p in self.report(now=at("07:20")).problems if "held run" in p.what)
        self.assertIn("since an earlier day", hold.what)

    def test_a_hold_carried_in_while_the_pc_slept(self):
        """The hold's only line the day before is the one that started it."""
        wednesday = dt.date(2026, 12, 2)
        self.ran("remote", "12:00", date=wednesday)
        self.log(at("12:00", wednesday, 20), "credit count mismatch, vendor calls held: "
                                             + MISMATCH.split(": ", 1)[1])
        self.log(at("07:15"), f"no paid calls: held: {MISMATCH}")
        hold = next(p for p in self.report(now=at("07:20")).problems if "held run" in p.what)
        self.assertIn("since an earlier day", hold.what)

    def test_a_hold_that_lifts_by_itself(self):
        self.ran("remote", "07:00", ok=False, error="HTTP 429: quota or rate limit")
        reason = "vendor quota or rate limit (HTTP 429: quota or rate limit)"
        self.log(at("07:15"), f"no paid calls: held: {reason}")
        with self.store() as store:
            store.set("vendor_hold", reason)
            store.set("vendor_hold_until", iso(central(2026, 12, 4, 7)))
        hold = next(p for p in self.report(now=at("07:20")).problems if "held run" in p.what)
        self.assertTrue(hold.open)
        self.assertIn("Held from 07:00", hold.what)
        self.assertIn("lifts by itself 2026-12-04 07:00", hold.todo)
        self.assertEqual(hold.command, "")
        later = self.report(now=at("07:20", dt.date(2026, 12, 4)))      # the time has passed
        self.assertFalse(any(p.open for p in later.problems if "held run" in p.what))

    def test_a_late_catch_up(self):
        self.clean_day()
        with self.store() as store:
            store.execute("UPDATE runs SET started_at = ? WHERE query_id = 'referral'",
                          at("09:30"))
        report = self.report()
        self.assertEqual(self.statuses(report)["referral", "07:00"], "Late: ran 09:30")
        self.assertEqual(report.problems, [])                   # late alone is not a problem
        self.assertIn("1 late", report.section("Searches").notes[0])

    def test_a_catch_up_on_a_later_day(self):
        self.searches(skip=[("remote", "12:00")])
        self.summary()
        friday = dt.date(2026, 12, 4)
        with self.store() as store:
            store.insert("runs", query_id="remote", slot=at("12:00", second=0),
                         started_at=at("07:00", friday), ok=True, results=3, new_matches=0)
        report = self.report(now=at("08:00", friday))
        self.assertIn("Not run that day", self.statuses(report)["remote", "12:00"])
        self.assertIn("2026-12-04 07:00 (as of now)", self.only_problem(report).over)
        rows = self.report(friday, now=at("07:05", friday)).section("Searches").rows
        self.assertIn(("2026-12-03 12:00", "remote", "Catch-up: ran 07:00", "3 results, 0 new"),
                      rows)

    def test_no_runs_on_a_weekday(self):
        report = self.report()
        missed = next(p for p in report.problems if "didn't run" in p.what)
        self.assertIn("5 due searches didn't run", missed.what)
        self.assertIn("guess", missed.what)
        self.assertTrue(any("daily summary" in p.what for p in report.problems))
        self.assertEqual(report.section("Postings screened").rows, [])
        self.assertIn("(guess)", self.statuses(report)["remote", "07:00"])

    def test_a_weekend_has_nothing_due(self):
        saturday = dt.date(2026, 12, 5)
        report = self.report(saturday)
        self.assertTrue(report.status.startswith("OK"))
        self.assertIn("No searches are scheduled on a Saturday",
                      report.section("Searches").notes[0])
        self.assertEqual(report.section("Searches").rows, [])

    def test_a_day_before_the_watch_was_installed(self):
        report = self.report(dt.date(2026, 11, 30), now=at("20:00"))
        self.assertEqual(report.problems, [])
        self.assertIn("wasn't installed", report.section("Searches").notes[0])

    def test_a_search_added_later_is_a_guess_not_a_problem(self):
        self.searches(skip=[("referral", "07:00")])
        self.summary()
        friday = dt.date(2026, 12, 4)
        self.searches(friday)
        report = self.report(now=at("20:00", friday))
        self.assertIn("added later (guess)", self.statuses(report)["referral", "07:00"])
        self.assertEqual(report.problems, [])

    def test_a_search_no_longer_in_the_sources_file_still_shows(self):
        self.clean_day()
        self.ran("old-query", "09:00")
        self.assertEqual(self.statuses(self.report())["old-query", "09:00"],
                         "On time (not in today's sources file)")

    def test_paused_is_the_reason_it_did_not_run(self):
        for query, slot in SLOTS:
            self.log(at(slot), "no paid calls: paused")
        self.summary()
        report = self.report()
        self.assertEqual(self.statuses(report)["remote", "07:00"], "Not run: paused")
        self.assertIn("paused = false", self.only_problem(report).todo)

    def test_a_past_day_says_which_sources_file_it_used(self):
        self.clean_day()
        notes = " ".join(self.report(now=at("20:00", dt.date(2026, 12, 4)))
                         .section("Searches").notes)
        self.assertIn("v3", notes)
        self.assertIn("as it is now", notes)


class ProblemTests(DayCase):
    def test_a_failed_search(self):
        self.searches(skip=[("remote", "12:00")])
        self.ran("remote", "12:00", ok=False, error="HTTP 503")
        self.summary()
        report = self.report()
        problem = self.only_problem(report)
        self.assertIn("remote", problem.what)
        self.assertIn("HTTP 503", problem.what)
        self.assertTrue(problem.open)
        self.assertIn("Failed", self.statuses(report)["remote", "12:00"])
        friday = dt.date(2026, 12, 4)
        self.searches(friday)
        self.assertIn("(as of now)",
                      self.only_problem(self.report(now=at("20:00", friday))).over)

    def test_a_retried_call_that_worked_is_not_a_failure(self):
        self.clean_day()
        self.call("W0001", "failed")                            # the first try, same run
        self.assertEqual(self.report().problems, [])

    def test_a_failed_screen(self):
        self.clean_day()
        watch_id = self.match(label=None, screen_status="failed", screened_at=None)
        self.call(watch_id, "failed", "12:00")
        self.call(watch_id, "failed", "12:00")
        self.log(at("12:01"), f"{watch_id} screen failed: timeout")
        report = self.report()
        problem = self.only_problem(report)
        self.assertIn(watch_id, problem.what)
        self.assertIn("timeout", problem.what)
        self.assertTrue(problem.open)
        self.assertIn("rescreen", problem.todo)
        screened = report.section("Postings screened")
        self.assertIn("2 screened: 1 Check, 1 Outside; 1 failed", screened.notes[0])
        self.assertEqual(screened.rows[-1][1], "Failed")
        self.call(watch_id, "ok", "15:00")
        self.assertIn("15:00", self.only_problem(self.report()).over)

    def test_a_stopped_screener(self):
        self.clean_day()
        self.log(at("12:01"), "billing-source check refused: authMethod=none")
        problem = self.only_problem(self.report())
        self.assertIn("Screening stopped", problem.what)
        self.assertIn("billing-source", problem.what)

    def test_a_failed_message_that_was_delivered_later(self):
        self.clean_day()
        self.message("alert", "Job watch: 1 new (W0002 Check)", "12:00", ok=False,
                     ids="W0002", error="NotifyError: server busy")
        self.message("alert", "Job watch: 1 new (W0002 Check)", "12:15", ids="W0002")
        report = self.report()
        problem = self.only_problem(report)
        self.assertIn("alert", problem.what)
        self.assertIn("server busy", problem.what)
        self.assertIn("12:15", problem.over)
        delivered = [row[3] for row in report.section("Messages").rows]
        self.assertEqual(len(delivered), 4)
        self.assertTrue(delivered[1].startswith("No"))

    def test_a_failed_message_still_waiting(self):
        self.clean_day()
        with self.store() as store:
            store.execute("UPDATE matches SET alert_due = 1 WHERE watch_id = 'W0002'")
        self.message("alert", "Job watch: 1 new (W0002 Check)", "12:00", ok=False,
                     ids="W0002", error="NotifyError: server busy")
        problem = self.only_problem(self.report())
        self.assertTrue(problem.open)
        self.assertIn("next run tries again", problem.todo)

    def test_a_missing_summary(self):
        self.searches()
        problem = self.only_problem(self.report())
        self.assertIn("19:00 daily summary", problem.what)
        self.assertTrue(problem.open)
        self.summary(dt.date(2026, 12, 4), "00:00")
        later = self.only_problem(self.report(now=at("08:00", dt.date(2026, 12, 4))))
        self.assertIn("2026-12-04 00:00 (as of now)", later.over)

    def test_a_summary_not_due_yet_is_not_missing(self):
        self.searches()
        report = self.report(now=at("18:00"))
        self.assertEqual(report.problems, [])
        self.assertIn("due 19:00", " ".join(report.section("Messages").notes))

    def test_a_failed_summary_is_one_problem_not_two(self):
        self.searches()
        self.message("summary", "Job watch summary: ok", "19:00", ok=False, error="busy")
        self.assertIn("summary message", self.only_problem(self.report()).what)

    def test_a_crash(self):
        self.clean_day()
        with self.store() as store:
            store.set("pipeline_read", "2026-12-03 07:15 CST: 4 row(s)")
        self.log(at("14:00"), "tick failed: KeyError at lifecycle.py:19")
        problem = self.only_problem(self.report(task={**READY, "last": None}))
        self.assertIn("KeyError at lifecycle.py:19", problem.what)
        self.assertTrue(problem.open)
        with self.store() as store:
            store.set("pipeline_read", "2026-12-03 14:15 CST: 4 row(s)")
        self.assertIn("14:15", self.only_problem(self.report()).over)

    def test_a_config_error(self):
        self.searches(skip=[("remote", "12:00"), ("springfield", "12:00")])
        for minute in ("12:00", "12:15"):
            self.log(at(minute), "config error: rulebook: no '**Version:**' line")
        with self.store() as store:
            store.set("pipeline_read", "2026-12-03 11:45 CST: 4 row(s)")
        self.summary()
        report = self.report(task={**READY, "result": 1})       # as every such run ends
        config = next(p for p in report.problems if "Config error" in p.what)
        self.assertIn("rulebook: no", config.what)
        self.assertIn("2 runs", config.what)
        self.assertTrue(config.open)
        self.assertEqual(self.statuses(report)["remote", "12:00"], "Not run: config error")

    def test_a_sources_file_that_cannot_be_read_now(self):
        self.clean_day()
        self.sources_path.write_text("version = ", encoding="utf-8")
        report = self.report()
        self.assertTrue(any("sources file" in p.what and p.open for p in report.problems))
        self.assertIn("can't be worked out", report.section("Searches").notes[0])
        self.assertEqual(len(report.section("Searches").rows), 5)       # what did run
        self.assertEqual(dict(report.section("Credits").rows)["Used that day"], "5")

    def test_a_budget_refusal(self):
        self.searches(skip=[("remote", "12:00"), ("springfield", "12:00")])
        self.log(at("12:00"), "no paid calls: budget check: over budget: 5 used + 190 "
                              "projected + 8 test reserve = 203 > 200")
        self.summary()
        report = self.report()
        self.assertTrue(any("budget check refused" in p.what for p in report.problems))
        self.assertEqual(self.statuses(report)["remote", "12:00"],
                         "Not run: budget check refused")

    def test_a_usage_limit_stop(self):
        self.clean_day()
        self.log(at("12:02"), "usage limit: 3 postings wait for the next window")
        problem = self.only_problem(self.report())
        self.assertIn("usage limit", problem.what)
        self.assertIn("3 postings", problem.what)
        self.assertTrue(problem.open)

    def test_a_bad_task_result(self):
        self.clean_day()
        self.assertIn("result 1", self.only_problem(self.report(task={**READY, "result": 1})).what)
        running = self.report(task={**READY, "state": "Running", "result": 267009})
        self.assertEqual(running.problems, [])
        off = self.only_problem(self.report(task={**READY, "state": "Disabled"}))
        self.assertIn("turned off", off.what)
        unread = self.only_problem(self.report(task=day.DayError("no task named job-watch")))
        self.assertIn("no task named job-watch", unread.what)

    def test_the_task_is_today_only(self):
        self.clean_day()
        def never():
            raise AssertionError("a past day must not read the task")
        report = day.build(self.paths, THURSDAY, at("08:00", dt.date(2026, 12, 4)),
                           read_task=never)
        self.assertEqual(report.section("Task").rows, [])
        self.assertIn("current state", report.section("Task").notes[0])

    def test_an_unknown_warning_is_shown_not_dropped(self):
        self.clean_day()
        self.log(at("13:00"), "feed not written; will retry next tick")
        self.log(at("13:15"), "feed not written; will retry next tick")
        report = self.report()
        self.assertEqual(report.problems, [])
        self.assertIn("feed not written; will retry next tick (2 times, last 13:15)",
                      report.other_log)


class CreditTests(DayCase):
    def test_a_header_behind_within_the_allowance_is_not_a_problem(self):
        self.clean_day()
        self.header(at("12:00", second=30), used=4)
        self.log(at("12:00", second=31),
                 "vendor count is 1 behind (local 5, vendor 4; up to 2 allowed): continuing")
        report = self.report()
        text = dict(report.section("Credits").rows)["Newest vendor header"]
        self.assertIn("1 behind", text)
        self.assertIn("allowed", text)
        self.assertEqual(report.problems, [])

    def test_a_header_that_disagrees_is_a_problem(self):
        self.clean_day()
        self.header(at("12:00", second=30), used=9)
        report = self.report()
        self.assertIn("DISAGREES", dict(report.section("Credits").rows)["Newest vendor header"])
        self.assertIn("vendor counts 9", self.only_problem(report).what)

    def test_a_past_day_uses_the_header_and_counts_of_that_day(self):
        self.clean_day()
        friday = dt.date(2026, 12, 4)
        self.searches(friday)
        self.header(at("12:00", friday, 10), used=10)
        credits = dict(self.report(now=at("20:00", friday)).section("Credits").rows)
        self.assertIn("5 of 200", credits["Used this cycle"])
        self.assertIn("vendor 5, local 5", credits["Newest vendor header"])
        self.assertIn("105 at cycle end", credits["Projected"])

    def test_no_header_saved(self):
        self.searches()
        credits = dict(self.report().section("Credits").rows)
        self.assertIn("None saved", credits["Newest vendor header"])


class OutcomeTests(DayCase):
    def outcomes(self, report):
        return [(r[1].split(" ")[0], r[2], r[3], r[4])
                for r in report.section("Outcomes recorded").rows]

    def test_one_dismissal_with_two_rows_counts_once_and_keeps_the_note(self):
        self.clean_day()
        self.book(("W0001", "Other", "Not on employer site", "Dismissed"))
        self.dismiss("W0001", "15:00")
        report = self.report()
        self.assertEqual(self.outcomes(report),
                         [("W0001", "Dismissed", "Other", "Not on employer site")])
        self.assertIn("1 dismissed (Other 1), 0 promoted, 0 expired",
                      report.section("Outcomes recorded").notes[0])

    def test_promotions_and_expirations(self):
        self.clean_day()
        self.history("W0001", "In Pipeline", "10:30")
        self.history("W0002", "Expired", "07:00")
        self.assertEqual([r[:2] for r in self.outcomes(self.report())],
                         [("W0002", "Expired"), ("W0001", "Promoted")])

    def test_a_reason_changed_on_a_later_day_is_not_a_second_dismissal(self):
        self.clean_day()
        self.dismiss("W0001", "15:00", "Other")
        friday = dt.date(2026, 12, 4)
        self.dismiss("W0001", "09:00", "Level", friday)
        thursday = self.report(now=at("20:00", friday))
        self.assertEqual(self.outcomes(thursday)[0][1:3], ("Dismissed", "Other (now Level)"))
        later = self.report(friday)
        self.assertEqual(self.outcomes(later)[0][1:3], ("Reason changed", "Level"))
        self.assertIn("0 dismissed", later.section("Outcomes recorded").notes[0])

    def test_a_dismissal_cleared_the_same_day(self):
        self.clean_day()
        self.dismiss("W0001", "15:00")
        self.history("W0001", "Dismiss cleared", "15:15")
        self.history("W0001", "Open", "15:15")
        self.assertEqual(self.outcomes(self.report())[0][1], "Dismissed, then cleared")

    def test_a_note_that_left_the_workbook(self):
        self.clean_day()
        self.dismiss("W0001", "15:00")
        self.assertIn("not in the workbook now", self.outcomes(self.report())[0][3])

    def test_an_unreadable_workbook_is_said_and_stops_nothing(self):
        self.clean_day()
        self.dismiss("W0001", "15:00")
        self.paths.watch_workbook.write_bytes(b"not a workbook")
        section = self.report().section("Outcomes recorded")
        self.assertEqual(len(section.rows), 1)
        self.assertIn("couldn't be read", " ".join(section.notes))


class PastDayTests(DayCase):
    def test_a_later_rescreen_does_not_rewrite_the_day(self):
        self.clean_day()
        friday = dt.date(2026, 12, 4)
        self.call("W0001", "ok", "09:00", friday)
        with self.store() as store:
            store.execute("UPDATE matches SET label = 'Strong', screened_at = ? "
                          "WHERE watch_id = 'W0001'", at("09:00", friday))
        report = self.report(now=at("20:00", friday))
        self.assertEqual(report.section("Postings screened").rows[0][1], "Check (now Strong)")
        self.assertIn("2 screened: 1 Check, 1 Outside",
                      report.section("Postings screened").notes[0])

    def test_a_label_known_only_as_of_now_says_so(self):
        self.screened("Check", log=False)
        friday = dt.date(2026, 12, 4)
        with self.store() as store:
            store.execute("UPDATE matches SET screened_at = ?", at("09:00", friday))
        row = self.report(now=at("20:00", friday)).section("Postings screened").rows[0]
        self.assertEqual(row[1], "Check (as of now)")

    def test_the_log_reads_across_the_rollover(self):
        self.searches(skip=[("remote", "12:00"), ("springfield", "12:00")])
        self.summary()
        (self.paths.log_dir / "watch.log").rename(self.paths.log_dir / "watch.log.1")
        self.log(at("12:00"), "no paid calls: paused")
        self.assertEqual(self.statuses(self.report())["remote", "12:00"], "Not run: paused")

    def test_a_day_the_log_no_longer_covers(self):
        friday = dt.date(2026, 12, 4)
        self.log(at("07:00", friday), "no paid calls: paused", "watch.log.1")
        self.log(at("08:00", friday), "no paid calls: paused")
        report = self.report(now=at("20:00", friday))
        self.assertIn("log no longer covers", self.statuses(report)["remote", "07:00"])
        self.assertIn("log starts 2026-12-04 07:00", " ".join(report.section("Searches").notes))


class OutputTests(DayCase):
    def nasty_day(self):
        self.clean_day()
        self.screened("Check", company="Evil | Co </textarea>",
                      title="<script>alert(1)</script> `x`\n# Boss")
        self.message("alert", "a | b <b>", "12:00", ok=False, error="x <i>")

    def test_outside_text_is_escaped(self):
        self.nasty_day()
        report = self.report()
        page = day.to_html(report)
        own = f"<script>{day.COPY_SCRIPT}</script>"             # the copy button's, only
        self.assertEqual(page.count(own), 1)
        self.assertNotIn("<script", page.replace(own, ""))
        self.assertEqual(page.count("</textarea>"), 1)
        self.assertNotIn("<i>", page)
        self.assertIn("&lt;script&gt;", page)
        text = day.to_markdown(report)
        self.assertIn(r"Evil \| Co", text)
        self.assertNotIn("\n# Boss", text)
        self.assertNotIn("<script>", text.replace(r"\<", ""))

    def test_copy_for_claude_copies_what_text_prints(self):
        self.nasty_day()
        page = day.to_html(self.report())
        self.assertIn(">Copy for Claude</button>", page)
        copied = page.split("<textarea", 1)[1].split(">", 1)[1].split("</textarea>", 1)[0]
        printed = self.run_main("--text")[1]
        self.assertEqual(html.unescape(copied), printed.rstrip("\n"))

    def test_posting_text_is_never_shown(self):
        self.nasty_day()
        failed = self.match(label=None, screen_status="failed", screened_at=None)
        self.call(failed, "invalid", "12:00")
        with self.store() as store:
            store.event(at("07:00"), "screener_error", f"W0001: quote not found: {PRIVATE}")
        report = self.report()
        self.assertIn("1 quote", " ".join(report.section("Postings screened").notes))
        for output in (day.to_html(report), day.to_markdown(report)):
            self.assertIn("Acme Gardens", output)
            self.assertNotIn(PRIVATE, output)

    def test_both_outputs_carry_the_same_report(self):
        self.nasty_day()
        report = self.report()
        page, text = day.to_html(report), day.to_markdown(report)
        for section in report.sections:
            self.assertIn(section.title, page)
            self.assertIn(section.title, text)
        self.assertIn(report.status, text)
        self.assertIn("Thursday, December 3, 2026", page)
        self.assertNotIn("http", page)                          # nothing loaded from outside

    def run_main(self, *args, now=None):
        out = io.StringIO()
        with mock.patch.object(paths, "sync_roots", return_value=[]), \
                mock.patch.object(day, "utcnow", return_value=now or at("20:05")), \
                mock.patch.object(day, "read_task", return_value=READY), \
                mock.patch.object(day.webbrowser, "open") as browser, \
                contextlib.redirect_stdout(out):
            code = day.main(["--home", str(self.tmp / "home"),
                             "--files", str(self.tmp / "files"), *args])
        return code, out.getvalue(), browser

    def test_the_default_saves_todays_page_and_opens_it(self):
        self.clean_day()
        code, out, browser = self.run_main()
        page = self.tmp / "home" / "day" / "2026-12-03.html"
        self.assertEqual(code, 0, out)
        self.assertTrue(page.exists())
        browser.assert_called_once_with(page.as_uri())
        self.assertFalse(self.run_main("--no-open")[2].called)

    def test_text_prints_and_saves_nothing(self):
        self.clean_day()
        code, out, browser = self.run_main("--text", "--date", "2026-12-03")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("# Job Watch: Thursday, December 3, 2026"))
        self.assertFalse((self.tmp / "home" / "day").exists())
        self.assertFalse(browser.called)

    def test_bad_dates_and_a_missing_database(self):
        self.assertEqual(self.run_main("--date", "2026-12-04")[0], 2)       # not yet
        self.assertEqual(self.run_main("--date", "yesterday")[0], 2)
        self.paths.store.unlink()
        code, out, browser = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("database", out)
        self.assertFalse(self.paths.store.exists())             # not created either
        self.assertFalse(browser.called)


class SafetyTests(DayCase):
    def files(self):
        return {str(p.relative_to(self.tmp)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.tmp.rglob("*") if p.is_file()}

    def test_nothing_changes_but_the_day_folder(self):
        self.clean_day()
        self.dismiss("W0001", "15:00")
        with self.store() as store:                             # active_hold would clear this
            store.set("vendor_hold", MISMATCH)
            store.set("vendor_hold_until", iso(at("08:00")))
        before = self.files()
        opened = []
        real = Store.__init__

        def watched(self, path):
            opened.append(str(path))
            real(self, path)

        refuse = mock.Mock(side_effect=AssertionError("no outside call is allowed"))
        with mock.patch.object(paths, "sync_roots", return_value=[]), \
                mock.patch.object(day, "utcnow", return_value=at("20:05")), \
                mock.patch.object(day, "read_task", return_value=READY), \
                mock.patch.object(Store, "__init__", watched), \
                mock.patch.object(runner, "active_hold", refuse), \
                mock.patch.object(notify.ImapNotifier, "deliver_raw", refuse), \
                mock.patch.object(JSearchAdapter, "search", refuse), \
                mock.patch.object(claude_cli.ClaudeCaller, "call", refuse), \
                mock.patch.object(claude_cli.ClaudeCaller, "billing_check", refuse), \
                mock.patch.object(subprocess, "run", refuse), \
                contextlib.redirect_stdout(io.StringIO()):
            code = day.main(["--home", str(self.tmp / "home"),
                             "--files", str(self.tmp / "files"), "--no-open"])
        self.assertEqual(code, 0)
        after = self.files()
        added = set(after) - set(before)
        self.assertEqual(added, {os.path.join("home", "day", "2026-12-03.html")})
        self.assertEqual({k: after[k] for k in before}, before)
        self.assertEqual(opened, [":memory:"])                  # never the live file

    def test_the_snapshot_refuses_writes(self):
        store = day.snapshot(self.paths.store)
        self.addCleanup(store.close)
        with self.assertRaises(sqlite3.OperationalError):
            store.set("vendor_hold", "x")

    def test_the_watch_never_loads_the_report(self):
        package = Path(day.__file__).parent
        for path in package.rglob("*.py"):
            if path.name != "day.py":
                source = path.read_text(encoding="utf-8")
                self.assertNotIn("import day", source, path.name)
                self.assertNotIn("jobwatch.day", source, path.name)

    def test_the_task_is_only_read(self):
        with mock.patch.object(day.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout=json.dumps(READY), stderr="")
            self.assertEqual(day.read_task(), READY)
        script = " ".join(run.call_args.args[0])
        self.assertIn("Get-ScheduledTaskInfo", script)
        for verb in ("Start-", "Stop-", "Enable-", "Disable-", "Set-", "Register-"):
            self.assertNotIn(verb, script)


class RealLogWordingTests(Harness):
    """The real runner, with stand-in services, writes the log the report reads. A
    reworded log line fails here instead of hiding a hold on the page."""

    def services(self, search=None, live=False):
        services = super().services(search=search, live=live)
        services.log = self.write
        return services

    def write(self, text):
        self.log.append(text)
        self.paths.log_dir.mkdir(parents=True, exist_ok=True)
        with open(self.paths.log_dir / "watch.log", "a", encoding="utf-8") as handle:
            handle.write(f"{iso(self.when)} {text}\n")

    def tick_at(self, hhmm, **kwargs):
        self.when = at(hhmm)
        return self.tick(self.when, live=True, **kwargs)

    def report(self, hhmm="18:00"):
        with self.store() as store:
            store.set("installed_at", iso(central(2026, 12, 1, 6)))
        return day.build(self.paths, THURSDAY, at(hhmm), read_task=lambda: READY)

    def whats(self, report):
        self.assertEqual(report.other_log, [])                  # every line was recognized
        return " | ".join(p.what for p in report.problems)

    def test_a_hold_and_its_end(self):
        search = CountingVendor(response(item("a")), outside=1)
        for when in ("07:00", "07:15", "07:30"):
            self.tick_at(when, search=search)
        with self.store() as store:
            runner.clear_hold(store)
        self.tick_at("07:45", search=FakeSearch())
        report = self.report("08:00")
        self.assertIn("Held from 07:00", self.whats(report))
        self.assertIn("2 held runs, last held run 07:30", self.whats(report))
        self.assertEqual({r[1]: r[2] for r in report.section("Searches").rows
                          if r[0] == "07:00"},
                         {"remote": "On time", "springfield": "Late: ran 07:45",
                          "referral": "Late: ran 07:45"})
        self.assertIn("1 screened: 1 Strong", report.section("Postings screened").notes[0])

    def test_a_quota_error(self):
        search = FakeSearch(QuotaError("HTTP 429: quota or rate limit"))
        self.tick_at("07:00", search=search)
        self.tick_at("07:15", search=search)
        found = self.whats(self.report("07:20"))
        self.assertIn("Held from 07:00", found)
        self.assertIn("HTTP 429", found)

    def test_paused_budget_and_config(self):
        self.edit(self.sources_path, "paused = false", "paused = true")
        self.tick_at("07:00")
        self.edit(self.sources_path, "paused = true", "paused = false")
        self.edit(self.sources_path, "monthly_quota = 200", "monthly_quota = 20")
        self.tick_at("12:00")
        report = self.report("13:00")
        self.assertIn("budget check refused", self.whats(report))
        found = {(r[1], r[0]): r[2] for r in report.section("Searches").rows}
        self.assertEqual(found["remote", "07:00"], "Not run: paused")
        self.assertEqual(found["remote", "12:00"], "Not run: budget check refused")
        self.edit(self.rulebook_path, 'home_state = "IL"', "home_state = IL")
        self.tick_at("13:15")
        self.assertIn("Config error", self.whats(self.report("13:20")))

    def test_a_crash(self):
        with mock.patch.object(runner.lifecycle, "apply_decisions", side_effect=KeyError("x")):
            with self.assertRaises(KeyError):
                self.tick_at("07:00")
        self.assertIn("crashed", self.whats(self.report("07:20")))

    def test_failures(self):
        self.sink.failures = 1
        self.rules({"match": "Acme", "mode": "fail"})
        self.tick_at("07:00", search=FakeSearch(
            response(item("a")), SearchError("HTTP 403", retryable=False),
            response(item("b", company="Second Co"))))
        found = self.whats(self.report("07:20"))
        self.assertIn("HTTP 403", found)
        self.assertIn("W0001", found)
        self.assertIn("alert message", found)

    def test_a_usage_limit_and_a_late_header(self):
        self.rules({"mode": "usage_limit"})
        self.tick_at("07:00", search=CountingVendor(response(item("a")), late=[1]))
        self.assertIn("usage limit", self.whats(self.report("07:20")))

    def test_the_hold_instructions_match_the_notice(self):
        _, body = outputs.hold_notice(MISMATCH, None)
        for part in ("RapidAPI dashboard", "credits --live --clear-hold"):
            self.assertIn(part, body)
            self.assertIn(part, day.CLEAR_HOLD_TODO + day.CLEAR_HOLD_COMMAND)


if __name__ == "__main__":
    unittest.main()
