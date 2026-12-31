import json
import unittest

import openpyxl

from support import (MORNING, TempCase, central, damage_opening, damage_sheet, item,
                     lose_column, write_tracker, write_watch_book)

from jobwatch import avoid, detect, lifecycle, workbooks
from jobwatch.search.jsearch import parse_item
from jobwatch.store import Store
from jobwatch.workbooks import Decision, PipelineRow


def row(number, company="", role="", notes="", url="", status="Applied"):
    return PipelineRow(number, company, role, status, notes, url)


class ReadTests(TempCase):
    def test_reads_pipeline_by_sheet_name_and_header(self):
        path = write_tracker(self.tmp / "t.xlsx", [
            {"Company": "Acme", "Role": "Garden Director", "Notes": "Watch: W0003",
             "Posting URL": "https://x.example/1", "Status": "Applied"}])
        found = workbooks.read_pipeline(path, self.tmp / "tmp")
        self.assertEqual(found, [row(2, "Acme", "Garden Director", "Watch: W0003",
                                     "https://x.example/1")])
        self.assertEqual(list((self.tmp / "tmp").iterdir()), [])     # copy removed

    def test_reading_does_not_change_the_file(self):
        path = write_tracker(self.tmp / "t.xlsx", [{"Company": "Acme"}])
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        workbooks.read_pipeline(path, self.tmp / "tmp")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_missing_sheet_or_file_is_a_read_error(self):
        path = write_tracker(self.tmp / "t.xlsx", [], sheet="Other")
        for bad in (path, self.tmp / "none.xlsx"):
            with self.assertRaises(workbooks.WorkbookReadError):
                workbooks.read_pipeline(bad, self.tmp / "tmp")

    def test_no_tracker_is_no_rows_not_an_error(self):
        self.assertEqual(workbooks.read_pipeline(None, self.tmp / "tmp"), [])

    def test_a_missing_column_is_named(self):
        path = write_watch_book(self.tmp / "w.xlsx", [])
        with self.assertRaisesRegex(workbooks.WorkbookReadError, "no sheet named 'Pipeline'"):
            workbooks.read_pipeline(path, self.tmp / "tmp")
        book = openpyxl.Workbook()
        book.active.title = "Pipeline"
        book.active.append(["Company", "Role", "Notes"])
        book.save(path)
        with self.assertRaisesRegex(workbooks.WorkbookReadError, "'Posting URL'"):
            workbooks.read_pipeline(path, self.tmp / "tmp")

    def assert_read_error(self, read, path, message):
        """The read fails with exactly this message and leaves no copy behind."""
        with self.assertRaises(workbooks.WorkbookReadError) as caught:
            read(path, self.tmp / "tmp")
        self.assertEqual(str(caught.exception), message)
        self.assertEqual(list((self.tmp / "tmp").iterdir()), [])

    def test_a_tracker_missing_a_column_is_a_read_error(self):
        path = write_tracker(self.tmp / "t.xlsx", [{"Company": "Acme"}])
        self.assert_read_error(workbooks.read_pipeline, lose_column(path, "Pipeline", "Notes"),
                               "Pipeline: missing column(s) ['Notes']")

    def test_a_watch_workbook_missing_a_column_is_a_read_error(self):
        path = write_watch_book(self.tmp / "w.xlsx", [("W0001", "Comp", "", "Open")])
        self.assert_read_error(workbooks.read_decisions, lose_column(path, "Watch", "Dismiss"),
                               "Watch: missing column(s) ['Dismiss']")

    def test_a_tracker_damaged_partway_is_a_read_error(self):
        path = write_tracker(self.tmp / "t.xlsx", [{"Company": "Acme"}, {"Company": "Globex"}])
        self.assert_read_error(workbooks.read_pipeline, damage_sheet(path, "Pipeline"),
                               "cannot read t.xlsx: ParseError")

    def test_a_watch_workbook_damaged_partway_is_a_read_error(self):
        path = write_watch_book(self.tmp / "w.xlsx", [("W0001", "Comp", "", "Open"),
                                                      ("W0002", "", "", "Open")])
        self.assert_read_error(workbooks.read_decisions, damage_sheet(path, "Watch"),
                               "cannot read w.xlsx: ParseError")

    def test_a_tracker_that_fails_while_opening_is_a_read_error(self):
        path = write_tracker(self.tmp / "t.xlsx", [{"Company": "Acme"}])
        self.assert_read_error(workbooks.read_pipeline, damage_opening(path),
                               "cannot open t.xlsx: ParseError")

    def test_a_watch_workbook_that_fails_while_opening_is_a_read_error(self):
        path = write_watch_book(self.tmp / "w.xlsx", [("W0001", "Comp", "", "Open")])
        self.assert_read_error(workbooks.read_decisions, damage_opening(path),
                               "cannot open w.xlsx: ParseError")

    def test_decisions(self):
        self.assertIsNone(workbooks.read_decisions(self.tmp / "none.xlsx", self.tmp / "tmp"))
        path = write_watch_book(self.tmp / "w.xlsx",
                                [("W0001", "Comp", "low", "Open"), ("W0002", None, None, "Open")])
        self.assertEqual(workbooks.read_decisions(path, self.tmp / "tmp"),
                         [Decision("W0001", "Comp", "low"), Decision("W0002", "", "")])


class MatchTests(unittest.TestCase):
    urls = ["https://careers.example.com/job/1"]

    def match(self, rows):
        return workbooks.match_pipeline(rows, "W0007", self.urls, "Acme Gardens, Inc.",
                                        "Sr. Director, Garden Programs")

    def test_each_link_path_in_order(self):
        by_company = row(2, "Acme Gardens", "Senior Director, Garden Programs")
        by_url = row(3, "x", "y", url="http://www.careers.example.com/job/1/?utm_medium=z")
        by_token = row(4, "x", "y", notes="referred; Watch: W0007, resume sent")
        self.assertEqual(self.match([by_company, by_url, by_token]).kind, "watch_id")
        self.assertEqual(self.match([by_company, by_url]).kind, "url")
        self.assertEqual(self.match([by_company]).kind, "company_role")

    def test_token_must_be_this_id(self):
        self.assertIsNone(self.match([row(2, "x", "y", notes="Watch: W00071")]))
        self.assertIsNone(self.match([row(2, "x", "y", notes="Watch: W0008")]))

    def test_near_match_is_reported_but_not_linked(self):
        found = self.match([row(5, "Acme Garden", "Director, Garden Programs")])
        self.assertEqual((found.kind, found.row, found.linked), ("near", 5, False))
        self.assertIsNone(self.match([row(5, "Placeholder", "Director, Garden Programs")]))
        self.assertIsNone(self.match([row(5, "Acme Gardens", "Chief Financial Officer")]))


class LifecycleTests(TempCase):
    def setUp(self):
        super().setUp()
        self.sources, self.rulebook = self.load()
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        detect.ingest(self.store, [parse_item(item("a"))], "remote", self.sources,
                      self.rulebook, MORNING)

    def step(self, now=MORNING, pipeline=None, decisions=()):
        lifecycle.apply_decisions(self.store, list(decisions), now)
        lifecycle.apply_pipeline(self.store, pipeline, now)
        lifecycle.update_states(self.store, self.sources, now)
        return self.store.match(1)

    def test_dismiss_and_reopen_before_expiry(self):
        dismissed = self.step(decisions=[Decision("W0001", "Comp", "")])
        self.assertEqual((dismissed["state"], dismissed["state_reason"]), ("Dismissed", "Comp"))
        changed = self.step(decisions=[Decision("W0001", "Travel", "")])
        self.assertEqual(changed["state_reason"], "Travel")
        self.assertEqual(changed["dismissed_at"], dismissed["dismissed_at"])
        reopened = self.step(decisions=[Decision("W0001", "", "")])
        self.assertEqual((reopened["state"], reopened["dismissed_at"]), ("Open", None))
        history = self.store.rows("SELECT state FROM state_history ORDER BY id")
        self.assertIn("Dismiss cleared", [h["state"] for h in history])

    def test_a_row_absent_from_the_workbook_keeps_its_decision(self):
        self.step(decisions=[Decision("W0001", "Comp", "")])
        self.assertEqual(self.step(decisions=[])["state"], "Dismissed")

    def test_expires_after_five_business_days(self):
        self.assertEqual(self.step(central(2026, 12, 9, 12))["state"], "Open")
        self.assertEqual(self.step(central(2026, 12, 10, 7))["state"], "Expired")

    def test_clearing_a_dismiss_after_expiry_stays_expired(self):
        self.step(decisions=[Decision("W0001", "Comp", "")])
        late = self.step(central(2026, 12, 14, 9), decisions=[Decision("W0001", "", "")])
        self.assertEqual(late["state"], "Expired")

    def test_pipeline_wins_and_a_failed_read_keeps_the_link(self):
        found = self.step(pipeline=[row(9, notes="Watch: W0001")],
                          decisions=[Decision("W0001", "Comp", "")])
        self.assertEqual((found["state"], found["pipeline_match"]),
                         ("In Pipeline", "row 9 (watch id)"))
        self.assertEqual(self.step(pipeline=None)["state"], "In Pipeline")
        self.assertEqual(self.step(central(2026, 12, 21, 9), pipeline=None)["state"],
                         "In Pipeline")

    def test_near_match_does_not_promote(self):
        found = self.step(pipeline=[row(3, "Acme Garden", "Garden Programs Director, Sr.")])
        self.assertEqual(found["state"], "Open")


class AlertSetTests(TempCase):
    def setUp(self):
        super().setUp()
        self.sources, self.rulebook = self.load()

    def labels(self, queries=("remote",), home_area=0, referral=()):
        record = {"home_area": home_area,
                  "referrals": json.dumps([{"alert_on": list(referral)}] if referral else [])}
        return lifecycle.alert_set(record, self.sources, list(queries))

    def test_union_of_sources(self):
        self.assertEqual(self.labels(), {"Strong"})
        self.assertEqual(self.labels(queries=("remote", "springfield")), {"Strong", "Check"})
        self.assertEqual(self.labels(home_area=1), {"Strong", "Check"})
        self.assertEqual(self.labels(referral=("Strong", "Check")), {"Strong", "Check"})
        self.assertEqual(self.labels(referral=("Strong",)), {"Strong"})
        self.assertEqual(self.labels(queries=("no-longer-there",)), {"Strong"})

    def test_an_empty_alert_list_alerts_on_nothing(self):
        self.edit(self.sources_path, 'alert_on = ["Strong"]', "alert_on = []")
        self.sources = self.load()[0]
        self.assertEqual(self.labels(), set())


class CompanyListTests(TempCase):
    """Only the posting's company name is compared."""

    def hits(self, company):
        return [h["entry"] for h in avoid.listed(company, self.load()[1].companies)]

    def test_the_company_name_matches(self):
        for company in ("Example Widgets", "EXAMPLE WIDGETS, Inc.", "Example Widgets Garden Co.",
                        "Trelliswork, LLC", "EW Holdings"):
            self.assertEqual(self.hits(company), ["Example Widgets"], company)
        for company in ("Kettle Garden Supply", "The Kettle Group", "K"):
            self.assertEqual(self.hits(company), ["Kettle Garden Supply"], company)

    def test_only_a_fuzzy_name_matches_a_misspelling(self):
        self.assertEqual(self.hits("Exampel Widgets"), ["Example Widgets"])
        self.assertEqual(self.hits("Treliswork"), ["Example Widgets"])
        self.assertEqual(self.hits("EW Holdngs"), [])

    def test_look_alikes_do_not_match(self):
        for company in ("Trellisworkshop Inc", "K-garden", "Kite Works", "Example Gardens",
                        "Sample Widgets", ""):
            self.assertEqual(self.hits(company), [], company)

    def test_a_name_listed_with_its_ending_matches_that_company_only(self):
        for company in ("Summit, Inc.", "Summit", "summit LLC", "Summit Co., Inc."):
            self.assertEqual(self.hits(company), ["Summit"], company)
        for company in ("Summit Dental", "The Summit Group", "Summit Dental, Inc.", "Summits Inc."):
            self.assertEqual(self.hits(company), [], company)

    def test_a_name_listed_with_any_ending_or_two_matches_the_same(self):
        for name in ("summit inc", "summit corp", "summit co., inc."):
            for key, misspelled in (("names", False), ("fuzzy", True)):
                companies = {"Entry": {"names": [], "fuzzy": [], key: [name]}}
                for company, expected in (
                        ("Summit", True), ("Summit LLC", True), ("Summit Co., Inc.", True),
                        ("Summits Inc.", misspelled), ("Summit Dental", False),
                        ("North Summit LLC", False)):
                    self.assertEqual(bool(avoid.listed(company, companies)), expected,
                                     (name, key, company))

    def test_a_fuzzy_name_listed_with_its_ending_does_not_match_a_longer_name(self):
        companies = {"Entry": {"names": [], "fuzzy": ["example widgets co"]}}
        self.assertTrue(avoid.listed("Exampel Widgets LLC", companies))
        self.assertEqual(avoid.listed("Example Widgets Dental", companies), [])

    def test_a_number_code_before_the_company_name_does_not_hide_it(self):
        for name, company, expected in (
                ("summit, inc.", "020 Summit, Inc.", True),
                ("summit, inc.", "020 Summit Dental, Inc.", False),
                ("summit, inc.", "7 Summit, Inc.", False),          # one digit isn't a code
                ("birch, oak and pine", "020 Birch Oak and Pine LLC", True),
                ("84 lanterns, inc.", "84 Lanterns", True),
                ("84 lanterns, inc.", "020 84 Lanterns, Inc.", True),
                ("84 lanterns, inc.", "Lanterns, Inc.", False),
                ("lanterns, inc.", "84 Lanterns", True),            # a limit: it looks like a code
                ("360, inc.", "020 360, Inc.", False),              # no letter is left
                ("summit, inc.", "020", False)):
            companies = {"Entry": {"names": [name], "fuzzy": []}}
            self.assertEqual(bool(avoid.listed(company, companies)), expected, (name, company))
        companies = {"Entry": {"names": [], "fuzzy": ["example widgets co"]}}
        self.assertTrue(avoid.listed("020 Exampel Widgets LLC", companies))

    def test_punctuation_in_a_listed_name_does_not_matter(self):
        companies = {"Entry": {"names": ["birch, oak and pine"], "fuzzy": []}}
        self.assertTrue(avoid.listed("Birch Oak and Pine LLC", companies))

    def test_each_entry_is_reported_once_with_the_name_that_matched(self):
        (hit,) = avoid.listed("Example Widgets, Inc.", self.load()[1].companies)
        self.assertEqual(hit, {"entry": "Example Widgets", "quote": "Example Widgets, Inc.",
                               "reason": "company name matches 'example widgets'"})

    def test_an_empty_list_matches_nothing(self):
        self.assertEqual(avoid.listed("Example Widgets", {}), [])


if __name__ == "__main__":
    unittest.main()
