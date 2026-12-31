import datetime as dt
import io
import json
import unittest
import urllib.error

from support import MORNING, TempCase, item, response

from jobwatch import search
from jobwatch.search import jsearch


class _Response(io.BytesIO):
    def __init__(self, body, headers):
        super().__init__(body)
        self.headers = headers


class RequestTests(TempCase):
    def test_config_maps_to_vendor_parameters(self):
        sources, rulebook = self.load()
        query = sources.queries[1]
        request = search.build_request(query, sources, rulebook, MORNING.date())
        params = jsearch.request_params(request)
        self.assertEqual(params, {
            "query": "garden manager in Springfield, IL",
            "employment_types": "FULLTIME,CONTRACTOR", "work_from_home": "false",
            "date_posted": "today", "country": "us", "num_pages": "1", "radius": "60"})

    def test_direct_hire_only_asks_for_full_time(self):
        self.edit(self.rulebook_path, 'engagement_mode = "contract_ok"',
                  'engagement_mode = "direct_hire_only"')
        sources, rulebook = self.load()
        request = search.build_request(sources.queries[0], sources, rulebook, MORNING.date())
        self.assertEqual(request.employment_types, "FULLTIME")

    def test_rotate_fallback_takes_one_company_a_day_only_when_switched_on(self):
        sources, rulebook = self.load()
        plain = search.build_request(sources.queries[2], sources, rulebook, MORNING.date())
        self.assertIn(" OR ", plain.text)
        self.edit(self.sources_path, 'fallback = "rotate"',
                  'fallback = "rotate"\nuse_fallback = true')
        sources, rulebook = self.load()
        texts = [search.build_request(sources.queries[2], sources, rulebook,
                                      dt.date(2026, 12, d)).text for d in (3, 4, 7, 8)]
        self.assertEqual(len(set(texts[:3])), 3)
        self.assertEqual(texts[3], texts[0])
        self.assertEqual(set(texts[:3]), {"garden manager Examplia",
                                          'garden manager "Placeholder Parks"',
                                          "garden manager Madeupco"})


class JSearchTests(unittest.TestCase):
    def test_parses_documented_shape(self):
        result = search.parse_response(
            response(item(), item("job-2", job_min_salary=None, apply_options=None),
                     {"job_id": "bad"}),
            {"X-RateLimit-Requests-Limit": "200", "X-RateLimit-Requests-Remaining": "190"})
        self.assertEqual(len(result.postings), 2)
        self.assertEqual(result.malformed, 1)
        self.assertEqual((result.quota_limit, result.quota_remaining), (200, 190))
        first = result.postings[0]
        self.assertEqual(first.company, "Acme Gardens, Inc.")
        self.assertTrue(first.is_remote)
        self.assertEqual([link.is_apply for link in first.links], [True, False])
        self.assertIsNotNone(first.posted_at)
        self.assertFalse(result.full_page)

    def test_only_web_links_are_kept(self):
        posting = jsearch.parse_item(item(job_apply_link="file:///c:/x", apply_options=[
            {"apply_link": "javascript:alert(1)"}, {"apply_link": "https://ok.example/1"}]))
        self.assertEqual([link.url for link in posting.links], ["https://ok.example/1"])

    def test_the_envelope_the_cursor_and_full_state_names(self):
        result = search.parse_response(response(
            item(job_state="Illinois", job_employment_type=None,
                 job_employment_types=["CONTRACTOR"]), cursor="abc"))
        self.assertEqual(result.cursor, "abc")
        self.assertEqual(result.postings[0].employment_type, "CONTRACTOR")
        with self.assertRaises(search.SearchError):
            search.parse_response({"status": "OK", "data": [item()]})

    def test_a_next_page_sends_the_cursor(self):
        seen = []

        def opener(request, timeout):
            seen.append(request.full_url)
            return _Response(json.dumps(response(item())).encode(), {})

        search.JSearchAdapter(lambda: "k", opener=opener).search(search.SearchRequest(
            "q", "garden", "FULLTIME", True, "today", page=2, cursor="abc="))
        self.assertIn("/search-v2?", seen[0])
        self.assertIn("cursor=abc%3D", seen[0])
        self.assertNotIn("page=2", seen[0])

    def test_the_vendor_error_text_is_kept_without_the_key(self):
        def opener(request, timeout):
            raise urllib.error.HTTPError(
                request.full_url, 403, "x", {},
                io.BytesIO(b'{"message": "not subscribed SECRET"}'))

        with self.assertRaises(search.SearchError) as caught:
            search.JSearchAdapter(lambda: "SECRET", opener=opener).search(self.request())
        self.assertEqual(str(caught.exception), "HTTP 403: not subscribed [key]")

    def test_full_page_is_noticed(self):
        result = search.parse_response(response(*[item(f"j{n}") for n in range(10)]))
        self.assertTrue(result.full_page)

    def request(self):
        return search.SearchRequest("q", "garden", "FULLTIME", True, "today")

    def test_live_adapter_sends_the_key_only_in_a_header_and_records(self):
        seen, recorded = {}, []

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["key"] = request.headers["X-rapidapi-key"]
            return _Response(json.dumps(response(item())).encode(),
                             {"x-ratelimit-requests-remaining": "199"})

        adapter = search.JSearchAdapter(lambda: "SECRET", opener=opener,
                                        record=lambda *a: recorded.append(a))
        result = adapter.search(self.request())
        self.assertEqual(seen["key"], "SECRET")
        self.assertNotIn("SECRET", seen["url"])
        self.assertEqual(result.credits_used, 1)
        self.assertNotIn("SECRET", repr(recorded))

    def test_quota_and_server_errors(self):
        def failing(code):
            def opener(request, timeout):
                raise urllib.error.HTTPError(request.full_url, code, "x", {}, None)
            return search.JSearchAdapter(lambda: "k", opener=opener)

        with self.assertRaises(search.QuotaError) as quota:
            failing(429).search(self.request())
        self.assertFalse(quota.exception.retryable)
        self.assertEqual(quota.exception.credits, 1)
        with self.assertRaises(search.SearchError) as server:
            failing(503).search(self.request())
        self.assertTrue(server.exception.retryable)
        with self.assertRaises(search.SearchError) as client:
            failing(403).search(self.request())
        self.assertFalse(client.exception.retryable)


class RecordedTests(TempCase):
    def test_replays_the_newest_recording_for_the_query(self):
        request = search.SearchRequest("remote", "t", "FULLTIME", True, "today")
        search.save_recording(self.tmp, request, {}, response(item("old")), {})
        search.save_recording(self.tmp, request, {}, response(item("new")),
                              {"X-RateLimit-Requests-Remaining": "5", "Set-Cookie": "s"})
        result = search.RecordedAdapter(self.tmp).search(request)
        self.assertEqual([p.vendor_job_id for p in result.postings], ["new"])
        self.assertEqual(result.credits_used, 0)
        self.assertIsNone(result.quota_remaining)
        saved = "".join(p.read_text(encoding="utf-8") for p in self.tmp.glob("remote__*"))
        self.assertNotIn("set-cookie", saved.lower())

    def test_missing_recording_is_an_error(self):
        request = search.SearchRequest("nothing", "t", "FULLTIME", True, "today")
        with self.assertRaises(search.SearchError):
            search.RecordedAdapter(self.tmp).search(request)


if __name__ == "__main__":
    unittest.main()
