import unittest

from support import MORNING, TempCase, item, posting

from jobwatch import detect, summary
from jobwatch.config import ConfigError
from jobwatch.search.jsearch import parse_item
from jobwatch.store import Store


def copy(job_id="s-1", site="Jobcopy", host="1812.x.pages.example", **extra):
    """A scraper's listing: the site is the "employer", on an unrelated address."""
    return item(job_id, company=site, job_publisher=site, apply_options=None,
                job_apply_link=f"https://{host}/{job_id}", **extra)


class SignTests(unittest.TestCase):
    def test_flags_a_site_that_names_itself_as_the_employer(self):
        self.assertTrue(detect.scraper_copy(parse_item(copy())))

    def test_leaves_real_listings_alone(self):
        for name, host in (("Samplejobs", "www.samplejobs.example"),
                           ("Sample Board", "sampleboard.example"),
                           ("Acme Gardens, Inc.", "acme-gardens.hiring.example")):
            self.assertEqual(detect.scraper_copy(parse_item(copy(site=name, host=host))), "",
                             name)
        self.assertEqual(detect.scraper_copy(posting()), "")          # another publisher
        self.assertEqual(detect.scraper_copy(                         # no link to judge
            parse_item(copy() | {"job_apply_link": None})), "")

    def test_a_blank_employer_or_publisher_is_not_a_copy(self):
        for blank in ({"employer_name": None}, {"job_publisher": None},
                      {"employer_name": "", "job_publisher": ""}):
            parsed = parse_item(copy() | blank)
            if parsed is not None:
                self.assertEqual(detect.scraper_copy(parsed), "", blank)


class SwitchTests(TempCase):
    def ingest(self, store, *items):
        sources, rulebook = self.load()
        return detect.ingest(store, [parse_item(i) for i in items], "remote", sources,
                             rulebook, MORNING)

    def on(self):
        self.edit(self.sources_path, "daily_cap = 40",
                  "daily_cap = 40\nreject_scraper_copies = true")

    def store(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        return store

    def summary(self, store):
        store.insert("runs", query_id="remote", slot="x", started_at=MORNING, ok=True,
                     results=2)
        store.set("last_summary_at", MORNING)
        sources, rulebook = self.load()
        return summary.build(store, summary.SummaryInput(sources, rulebook, [], None),
                             MORNING)[1]

    def test_off_unless_the_settings_turn_it_on(self):
        store = self.store()
        self.assertEqual(self.ingest(store, copy()).new_matches, 1)
        self.assertNotIn("scraper copies", self.summary(store))

    def test_rejected_on_every_sighting_and_counted_in_the_summary(self):
        self.on()
        store = self.store()
        for job_id in ("s-1", "s-2"):           # JSearch changes IDs between searches
            self.assertEqual(self.ingest(store, copy(job_id)).new_matches, 0)
        row = store.row("SELECT * FROM matches")
        self.assertIsNone(row["watch_id"])
        self.assertTrue(row["reject_reason"].startswith("scraper copy: Jobcopy"))
        self.assertIn("scraper copies 2 of 2 results, not screened: Jobcopy 2",
                      self.summary(store))

    def test_the_real_listing_still_gets_its_own_id(self):
        self.on()
        self.assertEqual(self.ingest(self.store(), copy(), item("a")).new_matches, 1)

    def test_switch_must_be_true_or_false(self):
        for wrong in ('"yes"', "1"):
            original = self.sources_path.read_text(encoding="utf-8")
            self.edit(self.sources_path, "daily_cap = 40",
                      f"daily_cap = 40\nreject_scraper_copies = {wrong}")
            self.assertRaises(ConfigError, self.load)
            self.sources_path.write_text(original, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
