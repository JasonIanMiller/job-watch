import datetime as dt
import json
import unittest

from support import MORNING, TempCase, item, posting

from jobwatch import detect, normalize
from jobwatch.store import Store

ONSITE = "This role works from our Denver office five days a week."


class NormalizeTests(unittest.TestCase):
    def test_company(self):
        for a, b in (("Acme Gardens, Inc.", "acme gardens"), ("Examplia AB", "Examplia"),
                     ("Madeupco, Inc.", "MADEUPCO"), ("Sàmple Gardens", "Sample Gardens"),
                     ("ExampLe Widgets, LLC", "example widgets"),
                     ("Examplia L.L.C.", "Examplia")):
            self.assertEqual(normalize.company_key(a), normalize.company_key(b), (a, b))
        self.assertNotEqual(normalize.company_key("Sample Companies"),
                            normalize.company_key("Sample"))

    def test_company_drops_a_zero_padded_entity_code_only(self):
        self.assertEqual(normalize.company_key("020 Examplia Systems, Inc."),
                         normalize.company_key("Examplia Systems"))
        for name, key in (("12 Gardens", "12 gardens"), ("3-Leaf", "3 leaf"), ("020", "020")):
            self.assertEqual(normalize.company_key(name), key)

    def test_url(self):
        self.assertEqual(
            normalize.url_key("HTTPS://www.Example.com/jobs/1/?utm_source=x&gh_jid=7#top"),
            normalize.url_key("http://example.com/jobs/1?gh_jid=7"))
        self.assertNotEqual(normalize.url_key("https://example.com/j?gh_jid=7"),
                            normalize.url_key("https://example.com/j?gh_jid=8"))


class FilterTests(TempCase):
    def setUp(self):
        super().setUp()
        self.sources, self.rulebook = self.load()

    def test_title_needs_an_include_word_and_no_exclude_word(self):
        passes = lambda title: detect.title_passes(title, self.rulebook) == ""
        self.assertTrue(passes("Sr. Garden Director"))
        self.assertTrue(passes("Head of Plant-Care"))
        self.assertFalse(passes("Garden Coordinator"))
        self.assertFalse(passes("Entry-Level Garden Manager"))
        self.assertFalse(passes("Jr. Garden Manager"))
        self.assertFalse(passes("Director of Marketing"))
        self.assertFalse(passes("Gardenia Specialist"))            # whole words only
        self.assertTrue(passes("Internal Garden Communications Lead"))   # not "intern"

    def test_location(self):
        passes = lambda **kw: detect.location_passes(posting(**kw), self.rulebook) == ""
        self.assertTrue(passes(remote=True, city="Denver", state="CO"))
        self.assertTrue(passes(remote=False, city="Mt. Zion", state="Illinois",
                               description=ONSITE))
        self.assertTrue(passes(remote=False, city="Saint Jacob", state="IL",
                               description=ONSITE))
        self.assertTrue(passes(remote=False, city="Sangamon County", state="IL",
                               description=ONSITE))
        self.assertTrue(passes(remote=False, job_location="Chatham, IL 62629",
                               description=ONSITE))
        self.assertTrue(passes(remote=False, description=ONSITE))  # no location
        self.assertTrue(passes(remote=False, job_location="United States",
                               description=ONSITE))
        self.assertTrue(passes(remote=False, city="Denver", state="CO",
                               description="Remote candidates welcome."))
        self.assertFalse(passes(remote=False, city="Denver", state="CO", description=ONSITE))
        self.assertFalse(passes(remote=False, city="Springfield", state="MO",
                                description=ONSITE))
        self.assertFalse(passes(remote=False, city="Peoria", state="IL",
                                description=ONSITE))

    def test_referral_names_exact_and_domains_on_any_link(self):
        tag = lambda company, urls=(): [e["company"] for e in detect.tag_referrals(
            company, list(urls), self.sources)]
        self.assertEqual(tag("Examplia Systems, Inc."), ["Examplia"])
        self.assertEqual(tag("Examplia Holdings"), [])
        self.assertEqual(tag("Other", ["https://jobs.examplia.example/1"]), ["Examplia"])
        self.assertEqual(tag("Other", ["https://notexamplia.example/1"]), [])
        self.assertEqual(tag("Madeupco"), [])                          # domain only
        self.assertEqual(tag("Madeupco", ["https://madeupco.example/careers"]), ["Madeupco"])


class NoHomeAreaTests(TempCase):
    def test_a_blank_home_area_matches_no_job_not_even_one_without_a_state(self):
        text = self.rulebook_path.read_text(encoding="utf-8")
        start, end = text.index("home_state"), text.index("remote_words")
        self.rulebook_path.write_text(
            text[:start] + 'home_state = ""\nhome_counties = []\nhome_places = []\n' + text[end:],
            encoding="utf-8")
        rulebook = self.load()[1]
        for city, state in (("Springfield", "IL"), ("Springfield", ""), ("", "")):
            self.assertFalse(detect.in_home_area(city, state, "", rulebook), (city, state))
        self.assertTrue(detect.location_passes(
            posting(remote=False, city="Springfield", state="IL", description=ONSITE), rulebook))
        self.assertEqual(detect.location_passes(posting(remote=True), rulebook), "")


class IngestTests(TempCase):
    def setUp(self):
        super().setUp()
        self.sources, self.rulebook = self.load()
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)

    def ingest(self, *items, query="remote", now=MORNING):
        from jobwatch.search.jsearch import parse_item
        return detect.ingest(self.store, [parse_item(i) for i in items], query,
                             self.sources, self.rulebook, now)

    def matches(self):
        return self.store.rows("SELECT * FROM matches ORDER BY id")

    def test_watch_ids_go_to_passing_postings_only(self):
        counts = self.ingest(
            item("a"), item("b", title="Garden Coordinator"),
            item("c", company="Other Co", remote=False, city="Denver", state="CO",
                 description=ONSITE),
            item("d", company="Third", title="Garden Director"))
        self.assertEqual((counts.new_matches, counts.rejected), (2, 2))
        self.assertEqual([m["watch_id"] for m in self.matches()],
                         ["W0001", None, None, "W0002"])
        self.assertIn("excluded word", self.matches()[1]["reject_reason"])
        self.assertIn("outside the home area", self.matches()[2]["reject_reason"])

    def test_dedupe_by_vendor_id_and_merge_before_screening(self):
        self.ingest(item("a"))
        counts = self.ingest(item("a"), item("b", company="ACME Gardens",
                                             title="Director,  Garden Programs"),
                             query="springfield")
        self.assertEqual((counts.new_matches, counts.merged), (0, 2))
        self.assertEqual(len(self.matches()), 1)
        row = self.matches()[0]
        self.assertEqual(self.store.query_ids(row["id"]), ["remote", "springfield"])
        self.assertEqual(len(self.store.links(row["id"])), 4)       # every link kept
        self.assertTrue(self.store.apply_link(row["id"]).startswith("https://careers."))

    def test_different_location_is_a_different_match(self):
        self.ingest(item("a", remote=False, city="Springfield", state="IL"),
                    item("b", remote=False, city="Chatham", state="IL"))
        self.assertEqual([m["watch_id"] for m in self.matches()], ["W0001", "W0002"])
        self.assertTrue(all(m["home_area"] for m in self.matches()))

    def test_tags_and_counts(self):
        counts = self.ingest(item("a", company="Examplia", job_employment_type="CONTRACTOR"))
        self.assertEqual(counts.contract_typed, 1)
        tags = json.loads(self.matches()[0]["referrals"])
        self.assertEqual(tags[0]["contacts"], ["Pat Example", "Sam Sample"])
        self.assertEqual(tags[0]["roles"], ["friend", "recruiter"])

    def test_a_rejected_posting_passes_once_the_rules_allow_it(self):
        self.ingest(item("a", title="Operations Director"))
        self.assertIsNone(self.matches()[0]["watch_id"])
        self.edit(self.rulebook_path, '"arborist"]', '"arborist", "operations"]')
        self.sources, self.rulebook = self.load()
        counts = self.ingest(item("a", title="Operations Director"))
        self.assertEqual(counts.new_matches, 1)
        self.assertEqual(self.matches()[0]["watch_id"], "W0001")

    def repost(self, state, **changes):
        self.ingest(item("a"))
        self.store.update_match(1, state=state, state_changed_at=MORNING, **changes)
        later = MORNING + dt.timedelta(days=10)
        return self.ingest(item("a2"), now=later)

    def test_repost_of_open_merges(self):
        self.assertEqual(self.repost("Open").new_matches, 0)
        self.assertEqual(len(self.matches()), 1)

    def test_repost_of_in_pipeline_merges(self):
        self.assertEqual(self.repost("In Pipeline").new_matches, 0)

    def test_repost_of_recently_dismissed_stays_on_the_old_row(self):
        counts = self.repost("Dismissed", dismissed_at=MORNING, dismiss_reason="Comp")
        self.assertEqual(counts.new_matches, 0)
        self.assertEqual(len(self.matches()), 1)

    def test_repost_of_long_dismissed_gets_a_new_id(self):
        counts = self.repost("Dismissed", dismissed_at=MORNING - dt.timedelta(days=120))
        self.assertEqual((counts.new_matches, counts.reposts), (1, 1))
        self.assertEqual(self.matches()[1]["repost_of"], "W0001")
        self.assertEqual(self.matches()[1]["watch_id"], "W0002")

    def test_repost_of_expired_gets_a_new_id_but_a_resighting_does_not(self):
        counts = self.repost("Expired")
        self.assertEqual((counts.new_matches, counts.reposts), (1, 1))
        again = self.ingest(item("a"))                  # the old vendor ID again
        self.assertEqual(again.new_matches, 0)
        self.assertEqual(len(self.matches()), 2)

    def test_watch_ids_grow_past_four_digits(self):
        self.store.set("last_watch_number", 9999)
        self.assertEqual(self.store.next_watch_id(), "W10000")


if __name__ == "__main__":
    unittest.main()
