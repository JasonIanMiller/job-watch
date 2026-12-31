"""The calibrate command, end to end in dry mode: stand-in claude, made-up postings,
and a made-up files folder. The real one is never reached."""

import contextlib
import io
import json
import unittest
from unittest import mock

from support import RULEBOOK, SOURCES, TempCase

from jobwatch.__main__ import main
from jobwatch.calibrate import grid, stages

from test_calibrate import items, label_data, write_recording

NIGHT = "2026-12-08T22:00"


class CliCase(TempCase):
    def setUp(self):
        super().setUp()
        self.files = self.tmp / "files"
        self.files.mkdir()
        (self.files / "rulebook.md").write_text(RULEBOOK, encoding="utf-8")
        (self.files / "sources.toml").write_text(SOURCES, encoding="utf-8")
        self.home = self.tmp / "home"
        self.calib = self.home / "calibration"
        self.labels = self.tmp / "my_labels"
        write_recording(self.home / "recordings", "q1", items(10))
        patches = [mock.patch.object(grid, "SETUPS", grid.SETUPS[:3]),
                   mock.patch.object(stages, "STAGE1_SIZE", 6)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def cal(self, *argv, live=False):
        base = ["calibrate", "--home", str(self.home), "--files", str(self.files)]
        if live:
            base.append("--live")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(base + list(argv))
        return code, out.getvalue()

    def label_everything(self, labeler=lambda i: "Strong"):
        entries = json.loads((self.calib / "testset.json").read_text(encoding="utf-8"))
        self.labels.mkdir(exist_ok=True)
        postings = entries["postings"]
        (self.labels / "reference_labels_batch_01.json").write_text(json.dumps(
            {"labels": {e["test_id"]: label_data(labeler(i)) for i, e in enumerate(postings)}}),
            encoding="utf-8")


class SetupFlowTests(CliCase):
    def test_testset_plan_export_and_import(self):
        code, out = self.cal("testset")
        self.assertEqual(code, 0)
        self.assertIn("test set: 10 postings", out)
        code, out = self.cal("plan")
        self.assertIn("Test set: 10 postings. Stage 1: 6. Held out: 4.", out)
        self.assertIn("NOT estimable", out)

        code, out = self.cal("export", "--dest", str(self.labels))
        self.assertIn("Nothing written", out)
        self.assertFalse(self.labels.exists())
        self.cal("export", "--dest", str(self.labels), "--yes")
        self.assertTrue((self.labels / "postings_batch_01.md").is_file())

        template = (self.labels / "labels_template_batch_01.json").read_text(encoding="utf-8")
        (self.labels / "reference_labels_batch_01.json").write_text(template, encoding="utf-8")
        code, out = self.cal("import-labels", "--from", str(self.labels))
        self.assertEqual(code, 1)                      # the unfilled template is rejected
        self.assertIn("problem", out)

        self.label_everything()
        code, out = self.cal("import-labels", "--from", str(self.labels))
        self.assertEqual(code, 0)
        self.assertIn("on file now: 10 of 10", out)

    def test_the_export_default_is_the_calibration_folder_in_your_files(self):
        self.cal("testset")
        code, out = self.cal("export")
        self.assertIn(str(self.files / "calibration"), out)
        self.assertFalse((self.files / "calibration").exists())

    def test_select_waits_for_every_label_and_every_outside_review(self):
        self.cal("testset")
        code, out = self.cal("select")
        self.assertEqual(code, 2)
        self.assertIn("no reference label", out)
        self.label_everything(lambda i: "Outside" if i == 0 else "Strong")
        self.cal("import-labels", "--from", str(self.labels))
        code, out = self.cal("select")
        self.assertEqual(code, 2)
        self.assertIn("lack your review", out)
        self.cal("review")
        self.assertIn("T001", (self.calib / "review_reference.md").read_text(encoding="utf-8"))
        self.cal("adjudicate", "--review", "T001", "--decision", "override", "--label", "Check")
        code, out = self.cal("select")
        self.assertEqual(code, 0)
        self.assertIn("Stage 1: 6 postings; held out: 4", out)
        code, _ = self.cal("select")
        self.assertEqual(code, 2)                      # no silent re-selection

    def test_coverage_reports_gaps(self):
        self.cal("testset")
        self.label_everything()
        self.cal("import-labels", "--from", str(self.labels))
        code, out = self.cal("coverage")
        self.assertIn("GAP", out)
        self.assertIn("never filled", out)


class RunFlowTests(CliCase):
    def prepare(self):
        self.cal("testset")
        self.label_everything()
        self.cal("import-labels", "--from", str(self.labels))
        self.cal("select")

    def run_stage(self, stage, *extra):
        return self.cal("run", "--stage", str(stage), "--yes", "--calls-per-window", "500",
                        "--now", NIGHT, *extra)

    def test_run_without_yes_changes_nothing(self):
        self.prepare()
        code, out = self.cal("run", "--stage", "1")
        self.assertIn("Stage 1: 18 calls in all, 0 done, 18 to go", out)
        self.assertIn("Nothing run", out)
        self.assertFalse((self.calib / "runs").exists())

    def test_a_window_cap_is_required(self):
        self.prepare()
        code, out = self.cal("run", "--stage", "1", "--yes", "--now", NIGHT)
        self.assertEqual(code, 2)
        self.assertIn("--calls-per-window is required", out)

    def test_a_live_run_is_refused_without_the_matching_approval(self):
        self.prepare()
        args = ("run", "--stage", "1", "--yes", "--calls-per-window", "5")
        code, out = self.cal(*args, live=True)
        self.assertEqual(code, 2)
        self.assertIn("no approval on file", out)
        self.cal("approve", "--stage", "1", "--calls", "17", "--usage-credits", "off")
        code, out = self.cal(*args, live=True)
        self.assertIn("approved for 17 calls, not 18", out)
        self.assertFalse((self.calib / "runs" / "live").exists())

    def test_stage_two_waits_for_stage_one_then_runs_the_survivors(self):
        self.prepare()
        code, out = self.run_stage(1, "--setups", "haiku-low")
        code, out = self.cal("run", "--stage", "2")
        self.assertEqual(code, 2)
        self.assertIn("Stage 1 is not finished", out)

        code, out = self.run_stage(1)
        self.assertEqual(code, 0)
        self.assertIn("0 task(s) remain", out)
        code, out = self.cal("run", "--stage", "2")
        self.assertIn("Stage 2: 24 calls in all", out)          # 3 survivors x 4 held out x 2
        self.run_stage(2)
        code, out = self.cal("run", "--stage", "3")
        self.assertIn("Batching: 1 calls in all", out)
        self.run_stage(3)

        code, out = self.cal("report")
        self.assertEqual(code, 0)
        text = (self.calib / "report_dry.md").read_text(encoding="utf-8")
        self.assertIn("Pick: haiku-low", text)
        self.assertIn("Adopt 5 per call", text)
        self.assertIn("rule of three", text)
        code, out = self.cal("status")
        self.assertIn("finished tasks: 43", out)

    def test_named_survivors_reach_stage_two_without_the_setups_never_run(self):
        self.prepare()
        self.run_stage(1, "--setups", "haiku-low")
        code, out = self.cal("run", "--stage", "2", "--setups", "haiku-low")
        self.assertEqual(code, 0)
        self.assertIn("Stage 2: 8 calls in all", out)           # 1 survivor x 4 held out x 2
        self.assertIn("Stage 1 setups not run: haiku-medium, haiku-high", out)
        code, out = self.run_stage(2, "--setups", "haiku-low")
        self.assertIn("made 8 call(s); 0 task(s) remain", out)
        code, out = self.run_stage(3, "--setups", "haiku-low")
        self.assertIn("Batching: 1 calls in all", out)
        self.cal("report")
        text = (self.calib / "report_dry.md").read_text(encoding="utf-8")
        self.assertIn("Pick: haiku-low", text)
        self.assertIn("Stage 1 setups not run: haiku-medium, haiku-high", text)

    def test_a_setup_that_never_ran_cannot_be_named_for_stage_two(self):
        self.prepare()
        self.run_stage(1, "--setups", "haiku-low")
        code, out = self.cal("run", "--stage", "2", "--setups", "haiku-low,haiku-high")
        self.assertEqual(code, 2)
        self.assertIn("haiku-high has not run Stage 1", out)

    def test_a_setup_that_failed_stage_one_cannot_be_named_for_stage_two(self):
        self.cal("testset")
        self.label_everything(lambda i: "Check")        # the stand-in answers Strong
        self.cal("import-labels", "--from", str(self.labels))
        self.cal("select")
        self.run_stage(1, "--setups", "haiku-low")
        code, out = self.cal("run", "--stage", "2", "--setups", "haiku-low")
        self.assertEqual(code, 2)
        self.assertIn("haiku-low is not a Stage 1 survivor", out)

    def test_a_half_run_setup_still_blocks_stage_two(self):
        self.prepare()
        self.run_stage(1, "--setups", "haiku-low")
        self.run_stage(1, "--setups", "haiku-medium", "--max-calls", "2")
        code, out = self.cal("run", "--stage", "2", "--setups", "haiku-low")
        self.assertEqual(code, 2)
        self.assertIn("Stage 1 is not finished: haiku-medium", out)

    def test_the_report_names_each_miss_waiver(self):
        self.prepare()
        self.run_stage(1)
        (self.calib / "miss_waivers.json").write_text(
            json.dumps({"T001": "known rulebook gap"}), encoding="utf-8")
        code, _ = self.cal("report")
        self.assertEqual(code, 0)
        text = (self.calib / "report_dry.md").read_text(encoding="utf-8")
        self.assertIn("Miss waived for T001: known rulebook gap", text)

    def test_disagreements_are_listed_and_a_ruling_updates_the_reference(self):
        self.cal("testset")
        self.label_everything(lambda i: "Check" if i == 0 else "Strong")
        self.cal("import-labels", "--from", str(self.labels))
        self.cal("select")
        self.run_stage(1)
        code, out = self.cal("review", "--stage", "1")
        self.assertIn("1 posting(s) with a disagreement", out)
        text = (self.calib / "review_disagreements_stage1.md").read_text(encoding="utf-8")
        self.assertIn("T001", text)
        self.cal("adjudicate", "--test-id", "T001", "--label", "Strong", "--note", "ruled")
        code, out = self.cal("review", "--stage", "1")
        self.assertIn("0 posting(s) with a disagreement", out)

    def test_a_rerun_after_completion_makes_no_calls(self):
        self.prepare()
        self.run_stage(1)
        code, out = self.run_stage(1)
        self.assertIn("made 0 call(s)", out)

    def test_smoke_needs_the_exact_call_count(self):
        self.cal("testset")
        code, out = self.cal("smoke", "--setups", "haiku-low,haiku-high")
        self.assertIn("Nothing run", out)
        code, out = self.cal("smoke", "--setups", "haiku-low,haiku-high", "--yes",
                             "--expect-calls", "1")
        self.assertEqual(code, 2)
        code, out = self.cal("smoke", "--setups", "haiku-low,haiku-high", "--yes",
                             "--expect-calls", "2")
        self.assertEqual(code, 0)
        saved = list((self.calib / "smoke").glob("smoke_dry_*.json"))
        self.assertEqual(len(saved), 1)
        summary = json.loads(saved[0].read_text(encoding="utf-8"))
        self.assertEqual([s["setup"] for s in summary], ["haiku-low", "haiku-high"])
        self.assertTrue(summary[0]["structured_output_present"])
        self.assertTrue(summary[0]["model_matches_pin"])


if __name__ == "__main__":
    unittest.main()
