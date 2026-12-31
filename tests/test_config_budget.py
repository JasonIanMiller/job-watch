import dataclasses
import datetime as dt
import subprocess
import unittest

from support import MORNING, ROOT, TempCase, central

from jobwatch import budget, config, paths, runner, schedule, util
from jobwatch.screen import claude_cli, request
from jobwatch.search import SearchResult
from jobwatch.store import Store


class ConfigTests(TempCase):
    def test_loads_both_files(self):
        sources, rulebook = self.load()
        self.assertEqual(sources.version, 3)
        self.assertEqual([q.id for q in sources.queries], ["remote", "springfield", "referral"])
        self.assertEqual(sources.referrals[0].contacts, ("Pat Example", "Sam Sample"))
        self.assertEqual(sources.referrals[0].marks, ())          # marks is optional
        self.assertEqual(rulebook.version, "7")
        self.assertEqual(len(rulebook.short_hash), 8)
        self.assertEqual(rulebook.families, ("Primary", "Secondary", "Tertiary",
                                             "Opportunistic", "Deprioritized"))
        self.assertEqual(rulebook.warnings, ())

    def test_screener_gets_sections_1_to_5_verbatim_without_section_6(self):
        _, rulebook = self.load()
        text = rulebook.screener_text
        self.assertTrue(text.startswith("## 1. How to read a posting"))
        self.assertIn("## 5. Role families", text)
        self.assertNotIn("## 6.", text)
        self.assertNotIn("[companies", text)
        original = self.rulebook_path.read_text(encoding="utf-8")
        self.assertIn(text, original)

    def test_hash_changes_with_the_file(self):
        _, before = self.load()
        self.edit(self.rulebook_path, "Quote the trigger.", "Quote every trigger.")
        _, after = self.load()
        self.assertNotEqual(before.short_hash, after.short_hash)

    def test_parse_errors_are_config_errors(self):
        for path, old, new in (
                (self.sources_path, "version = 3", "version = "),
                (self.sources_path, 'quota_reset = "calendar_month"', 'quota_reset = "x"'),
                (self.sources_path, 'alert_on = ["Strong"]', 'alert_on = ["Great"]'),
                (self.sources_path, "daily_cap = 40", 'daily_cap = 40\nmodel = "sonnet"'),
                (self.rulebook_path, 'engagement_mode = "contract_ok"',
                 "engagement_mode = contract_ok"),
                (self.rulebook_path, "## 6. Settings", "## Settings")):
            original = path.read_text(encoding="utf-8")
            self.edit(path, old, new)
            with self.assertRaises(config.ConfigError, msg=new):
                self.load()
            path.write_text(original, encoding="utf-8")

    def test_model_must_be_a_full_id(self):
        for alias in ("sonnet", "opus", "claude-sonnet", "claude-fable-5-2"):
            self.assertIsNone(config.MODEL_ID_RE.match(alias), alias)
        for full in ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"):
            self.assertIsNotNone(config.MODEL_ID_RE.match(full), full)

    def test_local_data_may_not_sit_in_a_sync_folder(self):
        with self.assertRaises(paths.SyncFolderError):
            paths.assert_not_synced(self.tmp / "OneDrive" / "x", [self.tmp / "OneDrive"])
        paths.assert_not_synced(self.tmp / "local", [self.tmp / "OneDrive"])

    def test_dry_run_paths_never_touch_live_state_or_your_files(self):
        live = paths.build_paths(live=True, local_home=self.tmp / "home",
                                 files=self.tmp / "files", check_sync=False)
        dry = paths.build_paths(live=False, local_home=self.tmp / "home",
                                files=self.tmp / "files", check_sync=False)
        self.assertEqual(live.packets, self.tmp / "files" / "packets")
        self.assertFalse(paths.is_under(dry.packets, self.tmp / "files"))
        self.assertNotEqual(live.store, dry.store)
        self.assertEqual(live.feed, self.tmp / "home" / "feed" / "job_watch_feed.csv")


class MistakeTests(TempCase):
    """A mistake in either file stops the run with a message that names it."""

    def fails(self, path, old, new, message):
        original = path.read_text(encoding="utf-8")
        self.edit(path, old, new)
        with self.assertRaisesRegex(config.ConfigError, message, msg=new):
            self.load()
        path.write_text(original, encoding="utf-8")

    def test_an_unknown_setting_is_an_error_in_every_table(self):
        for table in ("[plan]", "[window]", "[screening]", "[mail]", "[tracker]", "[alerts]",
                      "[home_area]", "[[query]]", "[[referral]]"):
            self.fails(self.sources_path, table + "\n", table + "\nmispelled = 1\n",
                       "unknown setting 'mispelled'")
        self.fails(self.sources_path, "version = 3\n", "version = 3\nmispelled = 1\n",
                   "sources file: unknown setting 'mispelled'")
        for old in ('engagement_mode = "contract_ok"\n', "[title_filter]\n",
                    "[location_filter]\n", '[companies."Example Widgets"]\n'):
            self.fails(self.rulebook_path, old, old + "mispelled = 1\n",
                       "unknown setting 'mispelled'")

    def test_the_message_lists_the_settings_that_exist(self):
        self.fails(self.sources_path, "test_reserve = 8", "test_reserv = 8",
                   "unknown setting 'test_reserv'; the settings are vendor, tier")

    def test_required_settings(self):
        for old in ("version = 3\n", "monthly_quota = 200\n", 'timezone = "America/Chicago"\n',
                    "daily_cap = 40\n", 'address = "you@example.com"\n',
                    'host = "mail.example.com"\n', 'alert_on = ["Strong"]\n'):
            self.fails(self.sources_path, old, "", f"missing key '{old.split(' ')[0]}'")
        for old in ('engagement_mode = "contract_ok"\n', 'ambiguous_core_exclusion = "Check"\n',
                    'home_state = "IL"\n'):
            self.fails(self.rulebook_path, old, "", f"missing key '{old.split(' ')[0]}'")

    def test_the_time_zone(self):
        for bad in ("Central", "America/Springfield", "", "../secrets"):
            self.fails(self.sources_path, '"America/Chicago"', f'"{bad}"', "unknown timezone")
        self.load()
        self.assertEqual(util.fmt_local(MORNING), "2026-12-03 07:00 CST")

    def test_the_mailbox(self):
        for old, new, message in (
                ("you@example.com", "you", "not an email address"),
                ("you@example.com", "", "not an email address"),
                ('"mail.example.com"', '"https://mail.example.com"', "not a server name"),
                ('"mail.example.com"', '"mail.example.com:993"', "not a server name"),
                ('"mail.example.com"', '"mail.example.com"\nport = "993"', "port number"),
                ('"mail.example.com"', '"mail.example.com"\nport = true', "port number"),
                ('"mail.example.com"', '"mail.example.com"\nport = 0', "port number")):
            self.fails(self.sources_path, old, new, message)
        self.assertEqual(self.load()[0].mail.port, 993)              # the default
        self.edit(self.sources_path, '"mail.example.com"', '"mail.example.com"\nport = 1993')
        self.assertEqual(self.load()[0].mail.port, 1993)

    def test_the_tracker(self):
        self.fails(self.sources_path, "workbook = ''", "workbook = 'tracker.xlsx'", "full path")
        self.fails(self.sources_path, "workbook = ''", "workbook = 1", "a path in quotes")
        self.assertIsNone(self.load()[0].tracker)                    # blank: none
        self.edit(self.sources_path, "[tracker]\nworkbook = ''\n", "")
        self.assertIsNone(self.load()[0].tracker)                    # no table: none
        path = self.tmp / "tracker.xlsx"                             # read later, not now
        self.edit(self.sources_path, "[alerts]", f"[tracker]\nworkbook = '{path}'\n\n[alerts]")
        self.assertEqual(self.load()[0].tracker, path)

    def test_the_company_list(self):
        entry = '[companies."Summit"]\nnames = ["summit, inc."]\n'
        for new, message in (
                ('[companies."Summit"]\n', "lists no names"),
                ('[companies."Summit"]\nnames = []\nfuzzy = [" "]\n', "lists no names"),
                ('[companies."Summit"]\nnames = ["Inc."]\n', "would never match"),
                ('[companies."Summit"]\nnames = "summit"\n', "list of strings"),
                ('[companies]\nSummit = "summit"\n', "not a table")):
            self.fails(self.rulebook_path, entry, new, message)
        text = self.rulebook_path.read_text(encoding="utf-8")
        start, end = text.index('[companies."Example'), text.rindex("```")
        self.rulebook_path.write_text(text[:start] + "[companies]\n" + text[end:],
                                      encoding="utf-8")
        self.assertEqual(self.load()[1].companies, {})               # empty: no list
        self.fails(self.rulebook_path, "[companies]\n", "", "missing key 'companies'")

    def test_the_home_area(self):
        self.fails(self.rulebook_path, 'home_state = "IL"', 'home_state = "Ontario"',
                   "not a US state")
        self.fails(self.rulebook_path, 'home_state = "IL"', 'home_state = ""',
                   "need a home_state")
        self.edit(self.rulebook_path, 'home_state = "IL"', 'home_state = "Illinois"')
        self.load()
        text = self.rulebook_path.read_text(encoding="utf-8")
        start, end = text.index("home_state"), text.index("remote_words")
        self.rulebook_path.write_text(
            text[:start] + 'home_state = ""\nhome_counties = []\nhome_places = []\n' + text[end:],
            encoding="utf-8")
        self.assertEqual(self.load()[1].home_state, "")              # remote jobs only


class ExampleFileTests(unittest.TestCase):
    """The two files you copy load as they are."""

    def setUp(self):
        self.sources = config.load_sources(ROOT / "sources.example.toml")
        self.rulebook = config.load_rulebook(ROOT / "rulebook.example.md")

    def test_they_load_without_a_warning(self):
        self.assertEqual(self.rulebook.warnings, ())
        self.assertEqual(self.rulebook.families,
                         ("Primary", "Secondary", "Tertiary", "Deprioritized"))
        self.assertIsNone(self.sources.tracker)
        self.assertIsNone(self.sources.screening.model)              # nothing screens yet

    def test_searches_are_refused_until_the_quota_reset_is_set(self):
        start = central(2026, 12, 1)
        self.assertIn("unconfirmed", budget.check(start, self.sources, 0).reason)
        for reset in (dict(quota_reset="calendar_month"),
                      dict(quota_reset="subscription_month", quota_reset_day=9)):
            plan = dataclasses.replace(self.sources.plan, **reset)
            status = budget.check(start, dataclasses.replace(self.sources, plan=plan), 0)
            self.assertTrue(status.ok, status.reason)

    def test_the_rules_leave_room_on_the_windows_command_line(self):
        cmd = claude_cli.command("claude.exe", "claude-haiku-5-5",
                                 request.system_prompt(self.rulebook),
                                 request.schema(self.rulebook))
        used = len(subprocess.list2cmdline(cmd)) - len(self.rulebook.screener_text)
        # The example tells you to keep sections 1-5 under about 20,000 characters.
        self.assertLess(used + 20_000, claude_cli._MAX_COMMAND_CHARS)


class ScheduleTests(TempCase):
    def setUp(self):
        super().setUp()
        self.window = self.load()[0].window

    def test_window(self):
        self.assertTrue(schedule.in_window(MORNING, self.window))
        self.assertFalse(schedule.in_window(central(2026, 12, 3, 6, 59), self.window))
        self.assertFalse(schedule.in_window(central(2026, 12, 3, 19, 0), self.window))
        self.assertFalse(schedule.in_window(central(2026, 12, 5, 12, 0), self.window))  # Sat

    def test_any_number_of_missed_slots_make_one_run(self):
        times = ("07:00", "12:00")
        last = central(2026, 11, 30, 7, 0)                     # Monday morning
        now = central(2026, 12, 3, 14, 30)                     # Thursday afternoon
        slot = schedule.due_slot(now, times, self.window, last)
        self.assertEqual(slot, central(2026, 12, 3, 12, 0))
        self.assertIsNone(schedule.due_slot(now + dt.timedelta(minutes=15), times,
                                            self.window, now))

    def test_slot_not_yet_due(self):
        last = central(2026, 12, 3, 7, 1)
        self.assertIsNone(schedule.due_slot(central(2026, 12, 3, 11, 59), ("07:00", "12:00"),
                                            self.window, last))

    def test_weekend_is_skipped(self):
        slot = schedule.latest_slot(central(2026, 12, 6, 9, 0), ("12:00",), self.window)
        self.assertEqual(slot, central(2026, 12, 4, 12, 0))    # Friday

    def test_next_window_start_and_business_days(self):
        self.assertEqual(schedule.next_window_start(central(2026, 12, 4, 9, 0), self.window),
                         central(2026, 12, 7, 7, 0))
        self.assertEqual(schedule.business_days_between(
            dt.date(2026, 12, 3), dt.date(2026, 12, 10), self.window), 5)


class BudgetTests(TempCase):
    def sources(self, **changes):
        for old, new in changes.get("edits", []):
            self.edit(self.sources_path, old, new)
        return self.load()[0]

    def eight_a_day(self, reserve=24, reset="calendar_month"):
        """Two more searches, 3 runs between them: 8 runs a day in all."""
        extra = "".join(
            f'[[query]]\nid = "q{n}"\nlabel = "q"\ntext = "t"\nremote_only = true\n'
            f'date_posted = "today"\nruns = {runs}\n\n'
            for n, runs in enumerate(('["07:00", "12:00"]', '["07:00"]')))
        return self.sources(edits=[
            ("test_reserve = 8", f"test_reserve = {reserve}"),
            ('quota_reset = "calendar_month"', f'quota_reset = "{reset}"'),
            ("[[referral]]", extra + "[[referral]]")])

    def test_23_weekday_cycle_is_refused_with_reserve_24_and_passes_with_8(self):
        sources = self.eight_a_day()
        self.assertEqual(sum(len(q.runs) for q in sources.queries), 8)
        start = central(2026, 12, 1, 0, 0)      # December 2026 has 23 weekdays
        result = budget.check(start, sources, used=0)
        self.assertEqual(result.projected, 8 * 23)
        self.assertFalse(result.ok)
        self.assertIn("208 > 200", result.reason)
        self.edit(self.sources_path, "test_reserve = 24", "test_reserve = 8")
        self.assertTrue(budget.check(start, self.load()[0], used=0).ok)

    def test_refused_while_unconfirmed(self):
        sources = self.eight_a_day(reserve=0, reset="unconfirmed")
        result = budget.check(MORNING, sources, used=0)
        self.assertFalse(result.ok)
        self.assertIn("unconfirmed", result.reason)

    def test_subscription_month_needs_a_reset_day(self):
        sources = self.sources(edits=[('quota_reset = "calendar_month"',
                                       'quota_reset = "subscription_month"')])
        self.assertIn("quota_reset_day", budget.check(MORNING, sources, 0).reason)
        self.edit(self.sources_path, "test_reserve = 8",
                  "test_reserve = 8\nquota_reset_day = 17")
        result = budget.check(MORNING, self.load()[0], 0)
        self.assertEqual((result.cycle.start, result.cycle.end),
                         (dt.date(2026, 11, 17), dt.date(2026, 12, 16)))

    def test_cycle_clamps_short_months(self):
        cycle = budget.quota_cycle(dt.date(2027, 3, 1), "subscription_month", 31)
        self.assertEqual((cycle.start, cycle.end), (dt.date(2027, 2, 28), dt.date(2027, 3, 30)))

    def subscription(self, reset_time=None):
        extra = f'\nquota_reset_time = "{reset_time}"' if reset_time else ""
        return self.sources(edits=[('quota_reset = "calendar_month"',
                                    'quota_reset = "subscription_month"\n'
                                    'quota_reset_day = 12' + extra)])

    def test_a_cycle_turns_at_the_reset_time_not_midnight(self):
        sources = self.subscription()
        morning = central(2027, 1, 12, 7, 0)
        old = budget.cycle_at(morning, sources, "16:30")
        self.assertEqual((old.start, old.end), (dt.date(2026, 12, 12), dt.date(2027, 1, 12)))
        self.assertEqual((old.start_at, old.end_at),
                         (central(2026, 12, 12, 16, 30), central(2027, 1, 12, 16, 30)))
        new = budget.cycle_at(central(2027, 1, 12, 16, 30), sources, "16:30")
        self.assertEqual((new.start, new.start_at), (dt.date(2027, 1, 12),
                                                     central(2027, 1, 12, 16, 30)))
        midnight = budget.cycle_at(morning, sources)          # the fallback
        self.assertEqual((midnight.start, midnight.end),
                         (dt.date(2027, 1, 12), dt.date(2027, 2, 11)))
        self.assertEqual(midnight.end_at, central(2027, 2, 12))

    def test_calendar_month_reset_time(self):
        sources = self.load()[0]
        cycle = budget.cycle_at(central(2027, 1, 1, 6, 0), sources, "07:30")
        self.assertEqual((cycle.start, cycle.end), (dt.date(2026, 12, 1), dt.date(2027, 1, 1)))

    def test_runs_after_the_reset_on_the_last_day_are_the_next_cycle(self):
        sources = self.subscription()                   # 5 runs a day, all before 16:30
        early = central(2027, 1, 12, 6, 0)              # Tuesday, the reset day
        late = budget.cycle_at(early, sources, "16:30")
        self.assertEqual(budget.remaining_slots(early, late, sources, {}), 5)
        evening = budget.cycle_at(early, sources, "11:00")   # only 07:00 runs fall before
        runs_at_seven = sum(q.runs.count("07:00") for q in sources.queries)
        self.assertEqual(budget.remaining_slots(early, evening, sources, {}), runs_at_seven)

    def test_check_uses_the_reset_time(self):
        sources = self.subscription()
        result = budget.check(central(2027, 1, 12, 7, 0), sources, 0, reset_time="16:30")
        self.assertEqual(result.cycle.start, dt.date(2026, 12, 12))

    def test_reset_time_comes_from_config_then_the_vendor_header(self):
        sources = self.subscription()
        store = Store(self.tmp / "store.db")
        self.addCleanup(store.close)
        self.assertEqual(runner.reset_time(store, sources), "00:00")
        now = central(2026, 12, 13, 7, 0)
        seconds = 30 * 86400 + 34200                # 30 days and 9.5 hours: 16:30
        runner.note_vendor_reset(store, SearchResult([], 1, quota_reset_seconds=seconds), now)
        self.assertEqual(runner.reset_time(store, sources), "16:30")
        for bad in (0, -5, 40 * 86400):
            runner.note_vendor_reset(store, SearchResult([], 1, quota_reset_seconds=bad),
                                     central(2026, 12, 13, 9, 0))
        self.assertEqual(runner.reset_time(store, sources), "16:30")
        configured = dataclasses.replace(
            sources, plan=dataclasses.replace(sources.plan, quota_reset_time="15:00"))
        self.assertEqual(runner.reset_time(store, configured), "15:00")
        self.assertEqual(self.subscription_with_time().plan.quota_reset_time, "15:00")

    def subscription_with_time(self):
        return self.sources(edits=[("paused = false",
                                    'paused = false\nquota_reset_time = "15:00"')])

    def test_a_bad_reset_time_is_a_config_error(self):
        self.edit(self.sources_path, "paused = false", 'paused = false\nquota_reset_time = "5pm"')
        with self.assertRaises(config.ConfigError):
            self.load()

    def test_projection_counts_remaining_runs_and_a_pending_catch_up(self):
        sources = self.load()[0]                     # 5 runs a day
        noon = central(2026, 12, 31, 12, 30)         # last day of the cycle
        done = {"remote": noon, "springfield": noon, "referral": noon}
        self.assertEqual(budget.remaining_slots(
            noon, budget.quota_cycle(noon.date(), "calendar_month"), sources, done), 0)
        self.assertEqual(budget.remaining_slots(
            noon, budget.quota_cycle(noon.date(), "calendar_month"), sources, {}), 3)
        early = central(2026, 12, 31, 6, 0)
        yesterday = central(2026, 12, 30, 12, 1)
        self.assertEqual(budget.remaining_slots(
            early, budget.quota_cycle(early.date(), "calendar_month"), sources,
            {"remote": yesterday, "springfield": yesterday, "referral": yesterday}), 5)

    def test_used_credits_count(self):
        sources = self.load()[0]
        self.assertTrue(budget.check(MORNING, sources, used=0).ok)
        self.assertFalse(budget.check(MORNING, sources, used=150).ok)

    def test_reconcile(self):
        self.assertEqual(budget.reconcile(5, 0, 200, 195, 200), "")
        self.assertEqual(budget.reconcile(5, 1, 200, 196, 200), "")   # unbilled failure
        self.assertEqual(budget.reconcile(5, 0, None, None, 200), "")
        self.assertIn("vendor counts 9", budget.reconcile(5, 0, 200, 191, 200))
        self.assertIn("only 2", budget.reconcile(5, 0, 200, 198, 200))
        self.assertIn("config says 200", budget.reconcile(5, 0, 500, 495, 200))

    def test_reconcile_allows_failed_calls_plus_two_and_no_overcount(self):
        for behind in (1, 2):
            self.assertEqual(budget.reconcile(30, 0, 200, 170 + behind, 200), "", behind)
        self.assertIn("only 27", budget.reconcile(30, 0, 200, 173, 200))        # 3 behind
        self.assertEqual(budget.reconcile(30, 1, 200, 173, 200), "")            # 1 failed
        self.assertIn("only 26", budget.reconcile(30, 1, 200, 174, 200))
        self.assertIn("vendor counts 31", budget.reconcile(30, 0, 200, 169, 200))
        self.assertIn("vendor counts 31", budget.reconcile(30, 5, 200, 169, 200))
        # A different quota stops even when the counts would agree.
        self.assertIn("config says 200", budget.reconcile(30, 0, 100, 70, 200))

    def test_vendor_behind(self):
        self.assertEqual(budget.vendor_behind(30, 200, 171), 1)
        self.assertEqual(budget.vendor_behind(30, 200, 170), 0)
        self.assertEqual(budget.vendor_behind(30, 200, 169), 0)                 # ahead
        self.assertEqual(budget.vendor_behind(30, None, None), 0)


if __name__ == "__main__":
    unittest.main()
