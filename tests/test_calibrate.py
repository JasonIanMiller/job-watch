"""The calibration harness, offline: every posting is made up, and every model call
goes to the stand-in claude. No test reaches the real one."""

import copy
import datetime as dt
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from support import TempCase, central, item, response

from jobwatch import fake_claude
from jobwatch.calibrate import (analysis, batching, calls, coverage, export, grid,
                                reference, stages, testset)
from jobwatch.calibrate import report as creport
from jobwatch.paths import SyncFolderError
from jobwatch.calibrate import smoke
from jobwatch.screen import claude_cli, request

FAKE = str(Path(fake_claude.__file__))
NATO = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel", "India",
        "Juliet", "Kilo", "Lima", "Mike", "November", "Oscar", "Papa", "Quebec", "Romeo",
        "Sierra", "Tango", "Uniform", "Victor", "Whiskey", "Xray", "Yankee", "Zulu"]
NIGHT = central(2026, 12, 8, 22, 0)        # Tuesday 22:00 CST: outside the window
NOON = central(2026, 12, 8, 12, 0)         # Tuesday 12:00 CST: inside the window


def write_recording(folder: Path, query_id: str, items: list, stamp="20261214T120000000000Z"):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{query_id}__{stamp}.json"
    path.write_text(json.dumps({"query_id": query_id, "page": 1,
                                "recorded_at": "2026-12-14T12:00:00+00:00",
                                "params": {}, "headers": {},
                                "response": response(*items)}), encoding="utf-8")
    return path


def items(count, start=0, **extra):
    names = [NATO[(start + i) % 26] for i in range(count)]
    return [item(job_id=f"job-{start + i}", company=f"Acme {name} {start + i // 26}",
                 title=f"Director, Garden Programs {name}", **extra)
            for i, name in enumerate(names)]


class CalibrateCase(TempCase):
    def setUp(self):
        super().setUp()
        self.sources, self.rulebook = self.load()
        self.rec = self.tmp / "recordings"
        self.calib = self.tmp / "calibration"

    def collect(self, count=5, **kw):
        write_recording(self.rec, "q1", items(count, **kw))
        return testset.collect(self.rec, self.sources, self.rulebook)

    def entries(self, count=5):
        found = self.collect(count)
        return testset.update_manifest(self.calib / "testset.json", found)


def label_data(label="Strong", quote_ok=True, **changes):
    """Screener output whose composed label is `label`."""
    data = fake_claude.default_result()
    quote = "Up to 10% travel." if quote_ok else "this line is not in the posting"
    if label == "Check":
        data["travel"] = {"result": "Check", "requirement_type": "core", "reason": "r",
                          "quote": quote}
    elif label == "Outside":
        data["travel"] = {"result": "Outside", "requirement_type": "core", "reason": "r",
                          "quote": quote}
    data.update(copy.deepcopy(changes))
    return data


# ----------------------------------------------------------------- the grid

class GridTests(unittest.TestCase):
    def test_thirteen_setups(self):
        ids = [(s.model, s.effort) for s in grid.SETUPS]
        self.assertEqual(len(ids), 13)
        self.assertEqual(len(set(ids)), 13)
        efforts = {}
        for model, effort in ids:
            efforts.setdefault(model, []).append(effort)
        self.assertEqual(efforts["claude-haiku-5-5"],
                         ["low", "medium", "high", "xhigh", "max"])
        self.assertEqual(efforts["claude-sonnet-5-5"], ["low", "medium", "high", "xhigh"])
        self.assertEqual(efforts["claude-opus-5-5"], ["low", "medium", "high", "xhigh"])

    def test_no_alias_no_fable_no_max_above_haiku(self):
        for setup in grid.SETUPS:
            self.assertRegex(setup.model, r"^claude-(haiku|sonnet|opus)-5-5$")
            if setup.model != "claude-haiku-5-5":
                self.assertNotEqual(setup.effort, "max")
        self.assertFalse(any("fable" in s.model for s in grid.SETUPS))

    def test_ids_are_unique_and_look_up(self):
        for setup in grid.SETUPS:
            self.assertIs(grid.by_id(setup.id), setup)
        with self.assertRaises(KeyError):
            grid.by_id("fable-5-2/low")


# ----------------------------------------------------------------- the test set

class TestSetTests(CalibrateCase):
    def test_collects_distinct_postings_that_pass_the_prefilter(self):
        good = items(3)
        bad = [item(job_id="bad-1", company="Zed Corp", title="Software Engineer"),
               item(job_id="bad-2", company="Yarn Inc", title="Intern, garden office")]
        write_recording(self.rec, "q1", good + bad)
        write_recording(self.rec, "q2", good[:2], stamp="20261214T130000000000Z")
        found = testset.collect(self.rec, self.sources, self.rulebook)
        self.assertEqual(len(found.entries), 3)
        self.assertEqual((found.files, found.results), (2, 7))
        self.assertEqual(found.rejected, 2)

    def test_reads_every_recording_not_only_the_newest_per_query(self):
        write_recording(self.rec, "q1", items(2, start=0))
        write_recording(self.rec, "q1", items(2, start=10), stamp="20261214T140000000000Z")
        self.assertEqual(len(testset.collect(self.rec, self.sources, self.rulebook).entries), 4)

    def test_nothing_is_invented_and_an_empty_folder_gives_an_empty_set(self):
        self.rec.mkdir()
        self.assertEqual(testset.collect(self.rec, self.sources, self.rulebook).entries, [])

    def test_entry_carries_what_the_screener_and_the_review_need(self):
        entry = self.collect(1).entries[0]
        for key in ("key", "row", "apply_link", "links", "referrals", "home_area", "queries"):
            self.assertIn(key, entry)
        for column in ("company", "title", "description", "is_remote", "salary_min",
                       "location_text", "home_area"):
            self.assertIn(column, entry["row"])
        self.assertNotIn("watch_id", entry["row"])

    def test_ids_are_stable_across_rebuilds_and_new_postings_append(self):
        first = self.entries(3)
        self.assertEqual([e["test_id"] for e in first], ["T001", "T002", "T003"])
        write_recording(self.rec, "q9", items(2, start=20), stamp="20261215T090000000000Z")
        again = testset.update_manifest(self.calib / "testset.json",
                                        testset.collect(self.rec, self.sources, self.rulebook))
        self.assertEqual([e["test_id"] for e in again[:3]], ["T001", "T002", "T003"])
        self.assertEqual([e["test_id"] for e in again[3:]], ["T004", "T005"])
        self.assertEqual([e["key"] for e in again[:3]], [e["key"] for e in first])

    def test_a_posting_that_left_the_recordings_keeps_its_id(self):
        self.entries(3)
        for path in self.rec.glob("*.json"):
            path.unlink()
        write_recording(self.rec, "q1", items(1, start=0))
        kept = testset.update_manifest(self.calib / "testset.json",
                                       testset.collect(self.rec, self.sources, self.rulebook))
        self.assertEqual([e["test_id"] for e in kept], ["T001", "T002", "T003"])

    def test_manifest_round_trips(self):
        entries = self.entries(2)
        self.assertEqual(testset.load_manifest(self.calib / "testset.json"), entries)
        self.assertEqual(testset.load_manifest(self.calib / "missing.json"), [])


# ----------------------------------------------------------------- export

class ExportTests(CalibrateCase):
    def test_batches_of_twenty(self):
        entries = self.entries(45)
        parts = export.batches(entries)
        self.assertEqual([len(p) for p in parts], [20, 20, 5])
        self.assertEqual(parts[2][0]["test_id"], "T041")

    def test_posting_text_has_the_whole_posting_and_no_watch_internals(self):
        entry = self.entries(1)[0]
        text = export.render_posting(entry, self.rulebook)
        self.assertIn("T001", text)
        self.assertIn("equal opportunity employer", text.lower())     # boilerplate kept
        self.assertIn("Up to 10% travel.", text)
        self.assertIn("Home area per the rulebook", text)
        self.assertNotRegex(text, r"\bW\d{4}\b")
        self.assertNotIn("Ask ", text)                                 # no referral hints

    def test_template_is_in_the_screeners_schema_and_unfilled_means_invalid(self):
        entries = self.entries(3)
        template = export.template(entries, self.rulebook, 1)
        self.assertEqual(sorted(template["labels"]), ["T001", "T002", "T003"])
        schema = request.schema(self.rulebook)
        problems = request.validate(template["labels"]["T001"], schema)
        self.assertTrue(problems, "an unfilled template must not validate")
        filled = fake_claude.default_result()
        self.assertEqual(request.validate(filled, schema), [])
        self.assertEqual(set(template["labels"]["T001"]), set(filled))

    def test_plan_names_files_and_writes_nothing(self):
        entries = self.entries(25)
        dest = self.tmp / "files" / "calibration"
        files = export.plan(entries, dest, self.rulebook)
        names = sorted(f.path.name for f in files)
        self.assertEqual(names, ["labels_template_batch_01.json", "labels_template_batch_02.json",
                                 "postings_batch_01.md", "postings_batch_02.md"])
        self.assertFalse(dest.exists())

    def test_write_creates_the_files_and_never_touches_reference_labels(self):
        entries = self.entries(25)
        dest = self.tmp / "files" / "calibration"
        dest.mkdir(parents=True)
        mine = dest / "reference_labels_batch_01.json"
        mine.write_text('{"labels": {}}', encoding="utf-8")
        export.write(export.plan(entries, dest, self.rulebook))
        self.assertEqual(mine.read_text(encoding="utf-8"), '{"labels": {}}')
        self.assertTrue((dest / "postings_batch_02.md").is_file())
        text = (dest / "postings_batch_01.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("## T0"), 20)


# ----------------------------------------------------------------- reference labels

class ReferenceTests(CalibrateCase):
    def write(self, folder, batch, labels):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"reference_labels_batch_{batch:02d}.json").write_text(
            json.dumps({"labels": labels}), encoding="utf-8")

    def test_loads_valid_labels_and_reports_every_problem(self):
        folder = self.tmp / "ref"
        self.write(folder, 1, {"T001": label_data("Outside"), "T002": {"level": "x"},
                               "T099": label_data("Strong")})
        self.write(folder, 2, {"T003": label_data("Strong")})
        loaded = reference.load_labels(folder, self.rulebook,
                                       {"T001", "T002", "T003", "T004"})
        self.assertEqual(sorted(loaded.labels), ["T001", "T003"])
        text = " | ".join(loaded.problems)
        self.assertIn("T002", text)
        self.assertIn("T099", text)                 # unknown test ID
        self.assertEqual(loaded.missing, ["T004"])

    def test_the_first_copy_of_a_duplicate_is_not_silently_preferred(self):
        folder = self.tmp / "ref"
        self.write(folder, 1, {"T001": label_data("Outside")})
        self.write(folder, 2, {"T001": label_data("Strong")})
        loaded = reference.load_labels(folder, self.rulebook, {"T001"})
        self.assertNotIn("T001", loaded.labels)

    def test_unfilled_template_is_rejected(self):
        folder = self.tmp / "ref"
        template = export.template(self.entries(2), self.rulebook, 1)
        self.write(folder, 1, template["labels"])
        loaded = reference.load_labels(folder, self.rulebook, {"T001", "T002"})
        self.assertEqual(loaded.labels, {})
        self.assertEqual(len(loaded.problems), 2)

    def test_composed_label_drops_an_unverifiable_outside_to_check(self):
        entry = self.entries(1)[0]
        composed = reference.compose_entry(entry, label_data("Outside", quote_ok=False),
                                           self.rulebook)
        self.assertEqual(composed["label"], "Check")
        composed = reference.compose_entry(entry, label_data("Outside"), self.rulebook)
        self.assertEqual(composed["label"], "Outside")


class AdjudicationTests(CalibrateCase):
    def adj(self):
        return reference.Adjudication.load(self.calib / "adjudication.json")

    def test_every_reference_outside_needs_a_decision(self):
        adj = self.adj()
        labels = {"T001": "Outside", "T002": "Check", "T003": "Outside"}
        self.assertEqual(adj.review_pending(labels), ["T001", "T003"])
        adj.set_review("T001", "agree")
        adj.set_review("T003", "override", "Check", "comp is a range")
        self.assertEqual(adj.review_pending(labels), [])

    def test_an_override_without_a_label_is_still_pending(self):
        adj = self.adj()
        adj.set_review("T001", "override")
        self.assertEqual(adj.review_pending({"T001": "Outside"}), ["T001"])

    def test_precedence_ruling_then_override_then_reference(self):
        adj = self.adj()
        adj.set_review("T001", "override", "Check")
        self.assertEqual(adj.label_for("T001", "Outside"), "Check")
        adj.set_ruling("T001", "Strong", "my call")
        self.assertEqual(adj.label_for("T001", "Outside"), "Strong")
        self.assertEqual(adj.label_for("T002", "Check"), "Check")

    def test_saves_and_reloads_and_rejects_bad_labels(self):
        adj = self.adj()
        adj.set_ruling("T005", "Check", "n")
        adj.save()
        self.assertEqual(self.adj().label_for("T005", "Outside"), "Check")
        with self.assertRaises(ValueError):
            adj.set_ruling("T005", "Maybe")
        with self.assertRaises(ValueError):
            adj.set_review("T005", "shrug")

    def test_review_file_lists_each_reference_outside_with_quote_and_reason(self):
        entries = self.entries(2)
        data = label_data("Outside")
        data["travel"]["reason"] = "Firm 60% travel"
        reference_data = {"T001": data, "T002": label_data("Strong")}
        composed = {t: reference.compose_entry(e, reference_data[t], self.rulebook)
                    for t, e in zip(("T001", "T002"), entries)}
        adj = self.adj()
        text = reference.review_text(entries, reference_data, composed, adj)
        self.assertIn("T001", text)
        self.assertIn("Firm 60% travel", text)
        self.assertIn("Up to 10% travel.", text)
        self.assertNotIn("## T002", text)


# ----------------------------------------------------------------- coverage

class CoverageTests(CalibrateCase):
    def tags_for(self, **changes):
        entry = self.entries(1)[0]
        data = label_data("Strong", **changes)
        return coverage.tags(entry, data)

    def test_each_rule_is_derived_from_the_label(self):
        out = lambda r="Outside": {"result": r, "requirement_type": "core", "reason": "r",
                                   "quote": "Up to 10% travel."}
        self.assertIn("comp", self.tags_for(comp=out("Check")))
        self.assertIn("travel", self.tags_for(travel=out()))
        self.assertIn("location", self.tags_for(location=out()))
        self.assertIn("engagement_check", self.tags_for(engagement=out("Check")))
        self.assertIn("engagement_outside", self.tags_for(engagement=out()))
        self.assertIn("ic_title", self.tags_for(level_class="IC"))
        self.assertIn("senior_level", self.tags_for(level=out("Check")))
        self.assertIn("known_gap", self.tags_for(known_gaps=[{"gap": "Grants", **out()}]))
        self.assertIn("known_gap_check",
                      self.tags_for(known_gaps=[{"gap": "Grants", **out("Check")}]))
        self.assertIn("tertiary_family", self.tags_for(family={
            "family": "Tertiary", "variant_flags": [], "reason": "r",
            "quote": ""}))
        self.assertIn("family_cap", self.tags_for(family={
            "family": "Deprioritized", "variant_flags": [], "reason": "r", "quote": ""}))
        self.assertEqual(self.tags_for(), set())

    def test_referral_and_home_area_come_from_the_posting_not_the_label(self):
        entry = copy.deepcopy(self.entries(1)[0])
        entry["referrals"] = [{"company": "Examplia"}]
        entry["row"]["home_area"] = 1
        tagged = coverage.tags(entry, label_data("Strong"))
        self.assertEqual(tagged, {"referral", "home_area"})

    def test_check_reports_gaps_and_never_fills_them(self):
        tag_map = {"T001": {"comp", "travel"}, "T002": {"comp"}, "T003": {"travel"}, "T004": set()}
        report = coverage.check(tag_map)
        self.assertEqual(report.counts["comp"], 2)
        self.assertEqual(report.counts["travel"], 2)
        self.assertEqual(report.counts["location"], 0)
        self.assertIn("location", report.gaps)
        self.assertNotIn("comp", report.gaps)
        self.assertEqual(sorted(tag_map), ["T001", "T002", "T003", "T004"])


# ----------------------------------------------------------------- stages and plan

class SmokeSummaryTests(unittest.TestCase):
    def test_keeps_why_a_call_failed_without_the_answer(self):
        envelope = {"type": "result", "subtype": "error_max_turns", "is_error": True,
                    "num_turns": 4, "stop_reason": "tool_use",
                    "terminal_reason": "max_turns",
                    "errors": ["Reached maximum number of turns (3)", "x" * 900],
                    "permission_denials": [{"tool_input": {"quote": "POSTING TEXT"}}]}
        result = claude_cli.CallResult(ok=False, error="claude reported error_max_turns",
                                       envelope=envelope)
        job = mock.Mock(schema={"type": "object"})
        found = smoke.summarize(grid.by_id("haiku-low"), result, job)
        self.assertEqual(found["stop_reason"], "tool_use")
        self.assertEqual(found["terminal_reason"], "max_turns")
        self.assertEqual(found["errors"][0], "Reached maximum number of turns (3)")
        self.assertEqual(len(found["errors"][1]), 300)
        self.assertEqual(found["permission_denials"], 1)
        self.assertNotIn("POSTING TEXT", json.dumps(found))


class StageTests(unittest.TestCase):
    def world(self, n=60):
        ids = [f"T{i:03d}" for i in range(1, n + 1)]
        labels = {t: ("Strong", "Check", "Outside")[i % 3] for i, t in enumerate(ids)}
        cats = list(coverage.CATEGORIES)
        tags = {t: {cats[i % len(cats)]} for i, t in enumerate(ids)}
        return ids, labels, tags

    def test_select_is_deterministic_sized_and_covers_before_filling(self):
        ids, labels, tags = self.world()
        picked = stages.select_stage1(ids, tags, labels, n=30)
        self.assertEqual(len(picked), 30)
        self.assertEqual(picked, stages.select_stage1(ids, tags, labels, n=30))
        covered = {c for t in picked for c in tags[t]}
        self.assertEqual(covered, set(coverage.CATEGORIES))
        self.assertEqual({labels[t] for t in picked}, {"Strong", "Check", "Outside"})

    def test_two_per_category_where_the_set_has_them(self):
        # Each posting here has one category, so 13 categories need 26 postings.
        ids, labels, tags = self.world(120)
        picked = stages.select_stage1(ids, tags, labels, n=2 * len(coverage.CATEGORIES))
        for cat in coverage.CATEGORIES:
            self.assertGreaterEqual(sum(cat in tags[t] for t in picked), 2, cat)

    def test_small_set_takes_everything_and_heldout_is_the_rest(self):
        ids, labels, tags = self.world(12)
        picked = stages.select_stage1(ids, tags, labels, n=30)
        self.assertEqual(sorted(picked), ids)
        ids, labels, tags = self.world(60)
        picked = stages.select_stage1(ids, tags, labels, n=30)
        held = stages.heldout(ids, picked)
        self.assertEqual(len(held), 30)
        self.assertFalse(set(held) & set(picked))

    def test_call_counts(self):
        ids = [f"T{i:03d}" for i in range(1, 82)]
        s1 = ids[:30]
        held = ids[30:]
        self.assertEqual(len(stages.stage1_tasks(grid.SETUPS, s1)), 390)
        three = list(grid.SETUPS[:3])
        self.assertEqual(len(stages.stage2_tasks(three, held)), 6 * len(held))
        self.assertEqual(len(stages.stage2_tasks(three[:2], held)), 4 * len(held))
        batch = stages.stage3_tasks(grid.SETUPS[0], held)
        self.assertEqual(len(batch), -(-len(held) // 5))
        self.assertEqual([len(t.ids) for t in batch][:-1], [5] * (len(batch) - 1))

    def test_task_keys_are_unique(self):
        ids = [f"T{i:03d}" for i in range(1, 40)]
        tasks = stages.stage1_tasks(grid.SETUPS, ids[:30]) + \
            stages.stage2_tasks(grid.SETUPS[:3], ids[30:]) + \
            stages.stage3_tasks(grid.SETUPS[0], ids[30:])
        self.assertEqual(len({t.key for t in tasks}), len(tasks))


# ----------------------------------------------------------------- the runner

class RunnerCase(CalibrateCase):
    def setUp(self):
        super().setUp()
        self.entries_ = self.entries(8)
        self.by_id = {e["test_id"]: e for e in self.entries_}
        self.run_dir = calls.RunDir(self.calib / "runs" / "dry")
        self.window = self.sources.window
        self.plan_file = self.tmp / "fake_plan.json"
        self.log_file = self.tmp / "fake.log"
        self.envs = {"FAKE_CLAUDE_PLAN": str(self.plan_file), "FAKE_CLAUDE_LOG": str(self.log_file)}
        self.set_plan({})

    def set_plan(self, plan):
        self.plan_file.write_text(json.dumps(plan), encoding="utf-8")
        for stale in self.tmp.glob("fake_plan.json.count*"):
            stale.unlink()

    def go(self, tasks, now=NIGHT, **kwargs):
        made = {}

        def build_caller(setup):
            if setup.id not in made:
                made[setup.id] = claude_cli.ClaudeCaller(
                    model=setup.model, effort=setup.effort, timeout_s=30,
                    cwd=self.tmp / "cwd", exe=FAKE)
            return made[setup.id]

        clock = kwargs.pop("clock", None) or (lambda: now)
        options = dict(calls_per_window=1000, max_calls=None, retry_delay=0)
        options.update(kwargs)
        with mock.patch.dict(os.environ, self.envs):
            return calls.execute(tasks, run_dir=self.run_dir, entries=self.by_id,
                                 rulebook=self.rulebook, build_caller=build_caller,
                                 now_fn=clock, window=self.window, **options)

    def tasks(self, count=6, setups=None):
        return stages.stage1_tasks(setups or grid.SETUPS[:2], list(self.by_id)[:count])


class RunnerTests(RunnerCase):
    def test_runs_every_task_once_and_records_each_call(self):
        tasks = self.tasks(6)
        outcome = self.go(tasks)
        self.assertEqual((outcome.made, outcome.remaining, outcome.stopped_by), (12, 0, ""))
        records = self.run_dir.records()
        self.assertEqual(len(records), 12)
        first = records[0]
        for field in ("key", "stage", "setup", "model", "effort", "ids", "run", "ok", "at",
                      "results", "cost_usd", "duration_ms", "input_tokens", "output_tokens"):
            self.assertIn(field, first)
        self.assertEqual(set(first["results"]), {first["ids"][0]})
        self.assertEqual(self.run_dir.progress()["done"], 12)

    def test_the_call_is_pinned_clean_and_unbilled_to_a_key(self):
        self.go(self.tasks(1, setups=[grid.by_id("sonnet-high")]))
        logged = json.loads(self.log_file.read_text(encoding="utf-8").splitlines()[0])
        argv = logged["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(logged["env"].get("CLAUDE_CODE_EFFORT_LEVEL"), "high")
        self.assertNotIn("ANTHROPIC_API_KEY", logged["env"])
        self.assertIn("<posting>", logged["stdin"])

    def test_resumes_without_repeating_finished_calls(self):
        tasks = self.tasks(6)
        part = self.go(tasks, max_calls=5)
        self.assertEqual((part.made, part.remaining, part.stopped_by), (5, 7, "max_calls"))
        rest = self.go(tasks)
        self.assertEqual((rest.made, rest.remaining), (7, 0))
        self.assertEqual(len(self.run_dir.records()), 12)
        again = self.go(tasks)
        self.assertEqual(again.made, 0)

    def test_stops_inside_the_watch_window(self):
        out = self.go(self.tasks(2), now=NOON)
        self.assertEqual((out.made, out.stopped_by), (0, "watch_window"))
        self.assertEqual(self.run_dir.records(), [])

    def test_stops_when_the_window_opens_mid_run(self):
        clock = lambda: NOON if len(self.run_dir.records()) >= 2 else NIGHT
        out = self.go(self.tasks(3), clock=clock)
        self.assertEqual(out.stopped_by, "watch_window")
        self.assertLess(out.made, 6)

    def test_a_five_hour_window_cap_stops_then_the_next_window_resumes(self):
        tasks = self.tasks(6)
        first = self.go(tasks, calls_per_window=5)
        self.assertEqual((first.made, first.stopped_by), (5, "window_cap"))
        self.assertIn("2026-12-09", first.next_window)       # 5 h after the first call
        same = self.go(tasks, now=NIGHT + dt.timedelta(hours=2), calls_per_window=5)
        self.assertEqual((same.made, same.stopped_by), (0, "window_cap"))
        later = self.go(tasks, now=NIGHT + dt.timedelta(hours=5, minutes=1), calls_per_window=5)
        self.assertEqual(later.made, 5)

    def test_a_usage_limit_stops_everything_and_blocks_until_it_clears(self):
        self.set_plan({"rules": [{"match": "Acme Charlie", "mode": "usage_limit"}]})
        tasks = self.tasks(6)
        out = self.go(tasks)
        self.assertTrue(out.usage_limit)
        self.assertEqual(out.stopped_by, "usage_limit")
        made_before = len(self.run_dir.records())
        blocked = self.go(tasks, now=NIGHT + dt.timedelta(minutes=30))
        self.assertEqual((blocked.made, blocked.stopped_by), (0, "usage_limit"))
        self.assertEqual(len(self.run_dir.records()), made_before)
        # the stand-in's message names epoch 1800000000 (2027-01-15): after it, resume
        self.set_plan({})
        after = central(2027, 1, 15, 22, 0)          # a Friday evening after the epoch
        resumed = self.go(tasks, now=after)
        self.assertEqual(resumed.stopped_by, "")
        self.assertEqual(resumed.remaining, 0)

    def test_a_usage_limit_without_a_time_blocks_for_one_window(self):
        message = "You've hit your session limit"
        parsed = calls.limit_until(message, NIGHT)
        self.assertEqual(parsed, NIGHT + dt.timedelta(hours=5))
        self.assertEqual(calls.limit_until("limit reached|1800000000", NIGHT).timestamp(),
                         1800000000)

    def test_a_failed_call_gets_one_retry_then_is_recorded_and_not_repeated(self):
        self.set_plan({"rules": [{"match": "Acme Bravo", "mode": "fail"}]})
        tasks = self.tasks(2, setups=[grid.SETUPS[0]])
        out = self.go(tasks)
        self.assertEqual(out.remaining, 0)
        bravo = [r for r in self.run_dir.records() if r["ids"] == ["T002"]]
        self.assertEqual([r["ok"] for r in bravo], [False, False])
        self.assertEqual(self.go(tasks).made, 0)

    def test_a_transient_failure_is_retried_into_a_success(self):
        self.set_plan({"rules": [{"match": "Acme Bravo", "mode": "fail", "times": 1}]})
        out = self.go(self.tasks(2, setups=[grid.SETUPS[0]]))
        bravo = [r for r in self.run_dir.records() if r["ids"] == ["T002"]]
        self.assertEqual([r["ok"] for r in bravo], [False, True])
        self.assertEqual(out.remaining, 0)

    def test_an_invalid_answer_is_a_failed_attempt_not_a_result(self):
        self.set_plan({"rules": [{"match": "Acme Alpha", "mode": "invalid"}]})
        self.go(self.tasks(1, setups=[grid.SETUPS[0]]))
        records = self.run_dir.records()
        self.assertFalse(any(r["ok"] for r in records))
        self.assertIn("invalid", records[0]["error"])

    def test_the_wrong_model_is_never_accepted(self):
        self.set_plan({"rules": [{"match": "Acme Alpha", "mode": "wrong_model"}]})
        self.go(self.tasks(1, setups=[grid.SETUPS[0]]))
        self.assertFalse(any(r["ok"] for r in self.run_dir.records()))

    def test_progress_file_tracks_the_run(self):
        self.go(self.tasks(3), max_calls=4)
        progress = self.run_dir.progress()
        self.assertEqual((progress["done"], progress["total"]), (4, 6))
        self.assertIn("haiku-low", progress["by_setup"])
        self.assertTrue(self.run_dir.progress_path.is_file())

    def test_a_posting_text_never_reaches_the_log_lines(self):
        lines = []
        self.go(self.tasks(1, setups=[grid.SETUPS[0]]), log=lines.append)
        self.assertTrue(lines)
        self.assertFalse(any("planting calendar" in l.lower() for l in lines))

    def test_the_calibration_folder_may_not_sit_in_a_sync_folder(self):
        with self.assertRaises(SyncFolderError):
            calls.RunDir(Path.home() / "OneDrive" / "calib").check_local()


class ApprovalTests(CalibrateCase):
    def test_a_live_stage_needs_an_approval_for_exactly_that_count(self):
        folder = self.calib / "approvals"
        with self.assertRaises(calls.NotApproved):
            calls.require_approval(folder, stage=1, calls=390)
        calls.record_approval(folder, stage=1, calls=390, usage_credits="off",
                              note="yes")
        calls.require_approval(folder, stage=1, calls=390)
        with self.assertRaises(calls.NotApproved):
            calls.require_approval(folder, stage=1, calls=391)
        with self.assertRaises(calls.NotApproved):
            calls.require_approval(folder, stage=2, calls=390)

    def test_an_approval_needs_what_you_found_about_usage_credits(self):
        with self.assertRaises(ValueError):
            calls.record_approval(self.calib / "approvals", stage=1, calls=390,
                                  usage_credits="", note="")


# ----------------------------------------------------------------- batching

class BatchingTests(RunnerCase):
    def test_batch_request_wraps_each_posting_with_its_id(self):
        job = batching.build([self.by_id["T001"], self.by_id["T002"]], self.rulebook)
        self.assertIn('<posting id="T001">', job.user)
        self.assertIn('<posting id="T002">', job.user)
        self.assertEqual(job.user.count("<posting"), 2)
        self.assertIn("results", job.schema["properties"])
        self.assertEqual(set(job.quote_sources), {"T001", "T002"})

    def test_batch_answer_must_match_ids_and_schema(self):
        job = batching.build([self.by_id["T001"], self.by_id["T002"]], self.rulebook)
        good = {"results": [{"id": "T001", **label_data()}, {"id": "T002", **label_data()}]}
        self.assertEqual(batching.check(good, job), [])
        self.assertEqual(sorted(batching.split(good)), ["T001", "T002"])
        short = {"results": [{"id": "T001", **label_data()}]}
        self.assertTrue(batching.check(short, job))
        wrong = {"results": [{"id": "T001", **label_data()}, {"id": "T009", **label_data()}]}
        self.assertTrue(batching.check(wrong, job))
        broken = {"results": [{"id": "T001", **label_data()}, {"id": "T002", "level": 1}]}
        self.assertTrue(batching.check(broken, job))


# ----------------------------------------------------------------- analysis

def record(stage, setup, tid, run, label="Strong", cost=0.01, duration=1000, ok=True,
           quote_ok=True, key=None):
    data = label_data(label, quote_ok=quote_ok)
    return {"key": key or f"s{stage}|{setup}|{tid}|r{run}", "stage": stage, "setup": setup,
            "model": grid.by_id(setup).model, "effort": grid.by_id(setup).effort,
            "ids": [tid], "run": run, "ok": ok, "usage_limit": False, "error": "",
            "results": {tid: data} if ok else {}, "cost_usd": cost, "duration_ms": duration,
            "input_tokens": 100, "output_tokens": 50, "at": "2026-12-08T22:00:00+00:00"}


def composer(rulebook, entry):
    def compose(tid, data):
        return reference.compose_entry(entry, data, rulebook)
    return compose


class AnalysisTests(CalibrateCase):
    def setUp(self):
        super().setUp()
        self.entry = self.entries(1)[0]
        self.compose = composer(self.rulebook, self.entry)

    def score(self, records, adjudicated):
        return analysis.score(records, adjudicated, self.compose)

    def test_a_miss_is_an_adjudicated_strong_or_check_screened_outside(self):
        adjudicated = {f"T{i:03d}": "Check" for i in range(1, 11)}
        records = [record(1, "haiku-low", f"T{i:03d}", 1, "Outside" if i == 1 else "Check")
                   for i in range(1, 11)]
        m = self.score(records, adjudicated)[(1, "haiku-low")]
        self.assertEqual((m.misses, m.n_calls, m.agree), (1, 10, 9))
        self.assertAlmostEqual(m.agreement, 0.9)

    def test_a_waived_posting_is_not_a_miss_but_is_still_a_disagreement(self):
        adjudicated = {f"T{i:03d}": "Check" for i in range(1, 11)}
        records = [record(1, "haiku-low", f"T{i:03d}", 1, "Outside" if i <= 2 else "Check")
                   for i in range(1, 11)]
        m = analysis.score(records, adjudicated, self.compose,
                           waived={"T001"})[(1, "haiku-low")]
        self.assertEqual((m.misses, m.waived_misses), (1, 1))     # T002 is still a miss
        self.assertEqual((m.n_calls, m.agree), (10, 8))           # T001 still disagrees

    def test_a_waiver_does_not_excuse_a_bad_quote(self):
        records = [record(1, "haiku-low", "T001", 1, "Outside", quote_ok=False)]
        m = analysis.score(records, {"T001": "Check"}, self.compose,
                           waived={"T001"})[(1, "haiku-low")]
        self.assertEqual(m.quote_fail, 1)

    def test_over_screening_is_not_a_miss_but_it_is_a_disagreement(self):
        adjudicated = {"T001": "Outside"}
        m = self.score([record(1, "haiku-low", "T001", 1, "Check")], adjudicated)[(1, "haiku-low")]
        self.assertEqual((m.misses, m.agree), (0, 0))

    def test_quote_failures_and_failed_calls_are_counted(self):
        adjudicated = {"T001": "Check", "T002": "Check", "T003": "Check"}
        records = [record(1, "haiku-low", "T001", 1, "Outside", quote_ok=False),
                   record(1, "haiku-low", "T002", 1, ok=False),
                   record(1, "haiku-low", "T002", 1, ok=False),      # failed twice: final
                   record(1, "haiku-low", "T003", 1, "Check")]
        m = self.score(records, adjudicated)[(1, "haiku-low")]
        self.assertEqual(m.quote_fail, 1)
        self.assertEqual(m.failed, 1)
        self.assertEqual(m.agree, 2)           # the dropped Outside is Check: it agrees
        self.assertEqual(m.n_calls, 3)

    def test_a_failed_attempt_followed_by_a_success_is_one_call(self):
        records = [record(1, "haiku-low", "T001", 1, ok=False),
                   record(1, "haiku-low", "T001", 1, "Check")]
        m = self.score(records, {"T001": "Check"})[(1, "haiku-low")]
        self.assertEqual((m.n_calls, m.failed, m.agree), (1, 0, 1))

    def test_flips_compare_run_one_with_run_two(self):
        adjudicated = {f"T{i:03d}": "Check" for i in range(1, 5)}
        records = []
        for i in range(1, 5):
            tid = f"T{i:03d}"
            records += [record(2, "haiku-low", tid, 1, "Check"),
                        record(2, "haiku-low", tid, 2, "Strong" if i == 1 else "Check")]
        m = self.score(records, adjudicated)[(2, "haiku-low")]
        self.assertEqual((m.flips, m.flip_pairs), (1, 4))

    def test_mean_cost_and_duration_percentiles(self):
        records = [record(1, "haiku-low", f"T{i:03d}", 1, "Check", cost=i / 100,
                          duration=i * 1000) for i in range(1, 21)]
        m = self.score(records, {r["ids"][0]: "Check" for r in records})[(1, "haiku-low")]
        self.assertAlmostEqual(m.mean_cost, 0.105)
        self.assertEqual(m.p50, 10000)
        self.assertEqual(m.p95, 19000)

    def test_stage1_out_reasons(self):
        ids = [f"T{i:03d}" for i in range(1, 11)]
        adjudicated = {t: "Check" for t in ids}
        records = []
        for t in ids:
            records.append(record(1, "haiku-low", t, 1, "Check"))              # clean
            records.append(record(1, "haiku-medium", t, 1,
                                  "Outside" if t == "T001" else "Check"))       # one miss
            records.append(record(1, "haiku-high", t, 1,
                                  "Strong" if t in ("T001", "T002") else "Check"))  # 80%
            records.append(record(1, "haiku-xhigh", t, 1, "Check",
                                  quote_ok=t != "T001"))                        # one bad quote
        metrics = self.score(records, adjudicated)
        verdicts = analysis.stage1_verdicts(metrics, expected=10)
        self.assertEqual(verdicts["haiku-low"].out, [])
        self.assertTrue(any("miss" in r for r in verdicts["haiku-medium"].out))
        self.assertTrue(any("agreement" in r for r in verdicts["haiku-high"].out))
        self.assertTrue(any("quote" in r for r in verdicts["haiku-xhigh"].out))

    def test_an_unfinished_setup_is_undecided_not_a_survivor(self):
        records = [record(1, "haiku-low", "T001", 1, "Check")]
        v = analysis.stage1_verdicts(self.score(records, {"T001": "Check"}), expected=10)
        self.assertEqual(v["haiku-low"].status, "incomplete")
        self.assertEqual(analysis.survivors(v), [])

    def test_stage2_takes_the_three_cheapest_survivors_by_measured_cost(self):
        ids = ["T001", "T002"]
        adjudicated = {t: "Check" for t in ids}
        costs = {"haiku-low": 0.01, "haiku-medium": 0.05, "haiku-high": 0.03,
                 "sonnet-low": 0.02, "opus-low": 0.4}
        records = [record(1, s, t, 1, "Check", cost=c) for s, c in costs.items() for t in ids]
        v = analysis.stage1_verdicts(self.score(records, adjudicated), expected=2)
        picked = [s.id for s in analysis.stage2_setups(v, count=3)]
        self.assertEqual(picked, ["haiku-low", "sonnet-low", "haiku-high"])

    def test_pick_rule_cheapest_with_zero_misses_quotes_and_stable_labels(self):
        ids = [f"T{i:03d}" for i in range(1, 41)]
        adjudicated = {t: "Check" for t in ids}
        records = []
        costs = {"haiku-low": 0.01, "sonnet-low": 0.03, "opus-low": 0.30}
        for setup, cost in costs.items():
            for t in ids:
                for run in (1, 2):
                    label = "Check"
                    if setup == "haiku-low" and run == 2 and t in ids[:4]:
                        label = "Strong"                  # 4 of 40 flips = 10% > 5%
                    records.append(record(2, setup, t, run, label, cost=cost))
        metrics = self.score(records, adjudicated)
        result = analysis.pick(metrics, candidates=["haiku-low", "sonnet-low", "opus-low"])
        self.assertEqual(result.pick, "sonnet-low")
        self.assertEqual(result.runner_up, "opus-low")
        self.assertFalse(result.within_20_percent)
        self.assertIn("flip", " ".join(result.rejected["haiku-low"]))

    def test_pick_pools_stage_one_and_two_and_flags_a_close_cost_call(self):
        ids1, ids2 = ["T001", "T002"], ["T003", "T004"]
        adjudicated = {t: "Check" for t in ids1 + ids2}
        records = []
        for setup, cost in {"haiku-low": 0.010, "haiku-high": 0.011}.items():
            records += [record(1, setup, t, 1, "Check", cost=cost) for t in ids1]
            records += [record(2, setup, t, r, "Check", cost=cost) for t in ids2 for r in (1, 2)]
        result = analysis.pick(self.score(records, adjudicated),
                               candidates=["haiku-low", "haiku-high"])
        self.assertEqual((result.pick, result.runner_up), ("haiku-low", "haiku-high"))
        self.assertTrue(result.within_20_percent)

    def test_no_eligible_setup_means_no_pick(self):
        records = [record(2, "haiku-low", "T001", r, "Outside") for r in (1, 2)]
        result = analysis.pick(self.score(records, {"T001": "Check"}),
                               candidates=["haiku-low"])
        self.assertIsNone(result.pick)

    def test_rule_of_three(self):
        self.assertAlmostEqual(analysis.rule_of_three(30), 0.10)
        self.assertAlmostEqual(analysis.rule_of_three(100), 0.03)
        self.assertIsNone(analysis.rule_of_three(0))

    def test_batching_adopted_only_when_every_label_matches(self):
        single = {"T001": "Check", "T002": "Outside"}
        same = analysis.compare_batching({"T001": "Check", "T002": "Outside"}, single, single)
        self.assertTrue(same.adopt)
        diff = analysis.compare_batching({"T001": "Check", "T002": "Check"}, single, single)
        self.assertFalse(diff.adopt)
        self.assertEqual(diff.differ, ["T002"])
        missing = analysis.compare_batching({"T001": "Check"}, single, single)
        self.assertFalse(missing.adopt)


# ----------------------------------------------------------------- the report

class ReportTests(CalibrateCase):
    def test_report_has_the_required_sections(self):
        entry = self.entries(1)[0]
        compose = composer(self.rulebook, entry)
        ids = ["T001", "T002"]
        adjudicated = {t: "Check" for t in ids}
        records = [record(1, "haiku-low", t, 1, "Check") for t in ids] + \
                  [record(2, "haiku-low", t, r, "Check") for t in ids for r in (1, 2)]
        metrics = analysis.score(records, adjudicated, compose)
        text = creport.render(metrics=metrics, stage_n={1: 2, 2: 2},
                              coverage_report=coverage.check({"T001": {"comp"}}),
                              pick=analysis.pick(metrics, ["haiku-low"]),
                              batching=None, notes=["a note"])
        for needle in ("rule of three", "haiku-low", "Coverage gaps", "Location",
                       "Pick", "p50", "p95", "a note"):
            self.assertIn(needle, text)
        self.assertIn("Timeout", text)            # 2 x the pick's p95

    def test_timeout_is_twice_the_picks_p95_in_seconds(self):
        records = [record(2, "haiku-low", "T001", r, "Check", duration=40_000) for r in (1, 2)]
        metrics = analysis.score(records, {"T001": "Check"},
                                 composer(self.rulebook, self.entries(1)[0]))
        self.assertEqual(creport.timeout_seconds(metrics[(2, "haiku-low")]), 80)


if __name__ == "__main__":
    unittest.main()
