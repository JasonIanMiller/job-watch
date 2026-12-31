import unittest

from support import MORNING, ROOT, TempCase, item, response

from jobwatch import config, testplan
from jobwatch.config import ConfigError
from jobwatch.search import QuotaError, SearchError, parse_response, save_recording
from jobwatch.search.jsearch import request_params
from jobwatch.store import Store

PLAN = '''
[[call]]
id = "C01"
step = 1
query = "remote"
purpose = "as written"

[[call]]
id = "C02"
step = 2
text = 'garden manager "Placeholder Parks"'
date_posted = "month"

[[call]]
id = "C03"
step = 2
query = "remote"
date_posted = "week"

[[call]]
id = "C04"
step = 2
next_page_of = "C03"
'''

HEADERS = {"X-RateLimit-Requests-Limit": "200", "X-RateLimit-Requests-Reset": "3600"}


class FakeAdapter:
    """Answers with the next item; counts down the vendor's remaining quota."""

    def __init__(self, folder, *answers, headers=HEADERS, cursor="next-page"):
        self.folder, self.answers, self.calls = folder, list(answers), []
        self.headers, self.cursor, self.used = headers, cursor, 0

    def search(self, request):
        self.calls.append(request)
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        body = response(item(f"j{len(self.calls)}"), cursor=self.cursor)
        self.used += 1
        headers = dict(self.headers)
        if headers:
            headers["X-RateLimit-Requests-Remaining"] = str(200 - self.used)
        save_recording(self.folder, request, {}, body, headers)
        return parse_response(body, headers)


class TestPlanTests(TempCase):
    def setUp(self):
        super().setUp()
        self.plan_path = self.tmp / "plan.toml"
        self.plan_path.write_text(PLAN, encoding="utf-8")
        self.recordings = self.tmp / "recordings"
        self.store = Store(self.tmp / "store.sqlite")
        self.addCleanup(self.store.close)
        self.said = []

    def run_plan(self, adapter, *ids, retry=False):
        sources, rulebook = self.load()
        calls = testplan.load_plan(self.plan_path)
        selected = [c for c in calls if not ids or c.id in ids]
        return testplan.run(calls, selected, store=self.store, adapter=adapter,
                            sources=sources, rulebook=rulebook,
                            recordings=self.recordings, now_fn=lambda: MORNING,
                            say=self.said.append, retry=retry)

    def spent(self):
        return self.store.scalar("SELECT COALESCE(SUM(credits), 0) FROM credits")

    def output(self):
        return "\n".join(self.said)

    def test_each_call_sends_what_the_plan_says_once(self):
        adapter = FakeAdapter(self.recordings)
        self.assertEqual(self.run_plan(adapter), 4)
        sent = [request_params(c) for c in adapter.calls]
        self.assertEqual([c.query_id for c in adapter.calls],
                         ["remote", "test-C02", "test-C03", "test-C03"])
        self.assertEqual(sent[0]["query"], "garden director")
        self.assertEqual(sent[0]["date_posted"], "today")
        self.assertEqual(sent[1]["query"], 'garden manager "Placeholder Parks"')
        self.assertEqual((sent[2]["date_posted"], sent[2]["work_from_home"]),
                         ("week", "true"))
        self.assertEqual((sent[3]["cursor"], adapter.calls[3].page), ("next-page", 2))
        self.assertEqual(self.spent(), 4)
        again = FakeAdapter(self.recordings)
        self.assertEqual(self.run_plan(again), 0)
        self.assertEqual(again.calls, [])

    def test_nothing_is_sent_while_the_reset_is_unconfirmed_or_paused(self):
        for old, new in (('quota_reset = "calendar_month"', 'quota_reset = "unconfirmed"'),
                         ("paused = false", "paused = true")):
            original = self.sources_path.read_text(encoding="utf-8")
            self.edit(self.sources_path, old, new)
            adapter = FakeAdapter(self.recordings)
            self.assertEqual(self.run_plan(adapter), 0)
            self.assertEqual(adapter.calls, [])
            self.sources_path.write_text(original, encoding="utf-8")

    def test_the_test_reserve_is_a_ceiling(self):
        self.edit(self.sources_path, "test_reserve = 8", "test_reserve = 2")
        adapter = FakeAdapter(self.recordings)
        self.assertEqual(self.run_plan(adapter), 2)
        self.assertEqual(len(adapter.calls), 2)
        self.assertIn("the test reserve (2) is spent", self.output())

    def test_a_failure_stops_counts_and_allows_one_retry(self):
        error = SearchError("HTTP 500")
        self.assertEqual(self.run_plan(FakeAdapter(self.recordings, error)), 0)
        self.assertEqual(self.spent(), 1)
        blocked = FakeAdapter(self.recordings)
        self.run_plan(blocked, "C01")
        self.assertEqual(blocked.calls, [])
        self.run_plan(FakeAdapter(self.recordings, error), "C01", retry=True)
        third = FakeAdapter(self.recordings)
        self.run_plan(third, "C01", retry=True)
        self.assertEqual(third.calls, [])
        self.assertEqual(self.spent(), 2)

    def test_a_quota_error_holds_the_vendor(self):
        self.run_plan(FakeAdapter(self.recordings, QuotaError("HTTP 429")))
        adapter = FakeAdapter(self.recordings)
        self.run_plan(adapter, "C02")
        self.assertEqual(adapter.calls, [])
        self.assertIn("vendor hold", self.output())

    def test_missing_quota_headers_stop_after_one_call(self):
        adapter = FakeAdapter(self.recordings, headers={})
        self.assertEqual(self.run_plan(adapter), 1)
        self.assertIn("NOT FOUND", self.output())

    def test_a_vendor_count_above_ours_stops(self):
        adapter = FakeAdapter(self.recordings)
        adapter.used = 5                       # spent outside the watch
        self.assertEqual(self.run_plan(adapter), 1)
        self.assertIn("credit count mismatch", self.output())

    def test_a_small_undercount_does_not_stop_the_step(self):
        self.store.insert("credits", at=MORNING, query_id="manual", credits=2, ok=True)
        self.run_plan(FakeAdapter(self.recordings))      # the vendor never counted those 2
        self.assertNotIn("credit count mismatch", self.output())
        self.assertIn("2 behind", self.output())

    def test_the_reset_date_is_reported(self):
        self.run_plan(FakeAdapter(self.recordings), "C01")
        self.assertIn("vendor reset: in 3600 s = 2026-12-03 08:00", self.output())

    def test_a_next_page_without_a_cursor_is_not_sent(self):
        adapter = FakeAdapter(self.recordings, cursor="")
        self.assertEqual(self.run_plan(adapter, "C03", "C04"), 1)
        self.assertEqual(len(adapter.calls), 1)

    def test_a_plan_with_a_misspelled_key_is_refused(self):
        self.plan_path.write_text(PLAN.replace("date_posted", "date_postd", 1),
                                  encoding="utf-8")
        with self.assertRaises(ConfigError):
            testplan.load_plan(self.plan_path)

    def test_the_shipped_plan_fits_the_example_settings(self):
        calls = testplan.load_plan(ROOT / "test_plan.toml")
        sources = config.load_sources(ROOT / "sources.example.toml")
        rulebook = config.load_rulebook(ROOT / "rulebook.example.md")
        self.assertLess(len(calls), sources.plan.test_reserve)      # one left for a retry
        self.assertEqual(sorted({c.step for c in calls}), [1, 2, 3, 4])
        self.assertEqual({c.query for c in calls if c.query}, {q.id for q in sources.queries})
        for call in calls:
            request = testplan.request_for(call, calls, sources, rulebook, MORNING.date(),
                                           self.recordings)
            self.assertTrue(request.text, call.id)


if __name__ == "__main__":
    unittest.main()
