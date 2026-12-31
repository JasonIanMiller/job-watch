"""`python -B -m jobwatch calibrate <action>`: the calibration harness commands.

Nothing here reaches a real model unless `--live --yes` is given on `run` or
`smoke`, and then only with an approval on file for exactly that stage and call
count, or exactly that many smoke calls. Without --live, every call goes to the
stand-in claude.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from pathlib import Path

from .. import config, runner
from ..paths import BUILD_DIR, assert_not_synced, build_paths
from ..screen import claude_cli, request
from ..util import atomic_write_text, fmt_local, utcnow, zone
from . import (analysis, calls, coverage, export, grid, reference, review, smoke, stages,
               testset)
from . import report as creport

FAKE_CLAUDE = str(BUILD_DIR / "jobwatch" / "fake_claude.py")
DEFAULT_TIMEOUT_S = 600          # generous: the test measures duration, it shouldn't cut it
FILES_DEST = "calibration"       # in the folder that holds your settings


class CalibrationError(Exception):
    pass


def say(text: str) -> None:
    print(text)


@dataclass
class Ctx:
    args: object
    paths: object
    sources: object
    rulebook: object
    calib: Path
    live: bool

    @property
    def run_dir(self) -> calls.RunDir:
        return calls.RunDir(self.calib / "runs" / ("live" if self.live else "dry"))

    @property
    def recordings(self) -> Path:
        return Path(self.args.recordings) if getattr(self.args, "recordings", None) \
            else self.paths.recordings

    def file(self, name: str) -> Path:
        return self.calib / name


def context(args) -> Ctx:
    paths = build_paths(live=True, local_home=args.home, files=args.files)
    calib = assert_not_synced(paths.data_dir / "calibration")
    return Ctx(args=args, paths=paths, sources=config.load_sources(paths.sources),
               rulebook=config.load_rulebook(paths.rulebook), calib=calib,
               live=bool(getattr(args, "live", False)))


# ---- shared state

def entries_of(ctx: Ctx) -> list[dict]:
    found = testset.load_manifest(ctx.file("testset.json"))
    if not found:
        raise CalibrationError("no test set yet: run `calibrate testset`")
    return found


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def miss_waivers(ctx: Ctx) -> dict:
    """{test_id: why} that you waived from the miss rule. No file, no waiver."""
    return _read_json(ctx.file("miss_waivers.json"), {})


def reference_data(ctx: Ctx) -> dict:
    return _read_json(ctx.file("reference_labels.json"), {})


def composer(ctx: Ctx, entries: list[dict]):
    by_id = {e["test_id"]: e for e in entries}
    return lambda test_id, data: reference.compose_entry(by_id[test_id], data, ctx.rulebook)


def adjudicated_labels(ctx: Ctx, entries: list[dict]) -> tuple[dict, dict]:
    """(adjudicated label by ID, reference label by ID), for IDs with a reference."""
    compose = composer(ctx, entries)
    adj = reference.Adjudication.load(ctx.file("adjudication.json"))
    ref = {t: compose(t, d)["label"] for t, d in reference_data(ctx).items()}
    return {t: adj.label_for(t, label) for t, label in ref.items()}, ref


def ready_for_stages(ctx: Ctx, entries: list[dict]) -> dict:
    """Refuse to start Stage 1 until every posting has a reference label and every
    reference Outside has your decision."""
    adjudicated, ref = adjudicated_labels(ctx, entries)
    unlabeled = [e["test_id"] for e in entries if e["test_id"] not in ref]
    if unlabeled:
        raise CalibrationError(f"{len(unlabeled)} postings have no reference label yet "
                               f"({', '.join(unlabeled[:5])}...): run `calibrate import-labels`")
    adj = reference.Adjudication.load(ctx.file("adjudication.json"))
    pending = adj.review_pending(ref)
    if pending:
        raise CalibrationError(f"{len(pending)} reference Outsides lack your review "
                               f"({', '.join(pending[:5])}...): see review_reference.md")
    return adjudicated


def stage1_ids(ctx: Ctx) -> list[str]:
    saved = _read_json(ctx.file("stage1_set.json"), None)
    if not saved:
        raise CalibrationError("Stage 1 set not chosen: run `calibrate select`")
    return saved["ids"]


# ---- commands

def cmd_testset(ctx: Ctx) -> int:
    found = testset.collect(ctx.recordings, ctx.sources, ctx.rulebook)
    manifest = testset.update_manifest(ctx.file("testset.json"), found)
    say(f"recordings read: {found.files}; results: {found.results}; distinct postings that "
        f"fail the pre-filter: {found.rejected}; pass: {len(found.entries)}")
    last = manifest[-1]["test_id"] if manifest else "-"
    say(f"test set: {len(manifest)} postings (T001..{last}) in {ctx.file('testset.json')}")
    for problem in found.problems:
        say(f"warning: {problem}")
    return 0


def _estimate(ctx: Ctx, entries: list[dict]) -> dict:
    sizes = []
    for entry in entries:
        job = request.build(entry["row"], entry["apply_link"], ctx.rulebook)
        sizes.append(len(job.system) + len(job.user) + len(json.dumps(job.schema)))
    from .. import fake_claude
    answer = len(json.dumps(fake_claude.default_result()))
    return {"avg_input_chars": sum(sizes) // max(len(sizes), 1),
            "answer_chars_floor": answer}


def cmd_plan(ctx: Ctx) -> int:
    entries = entries_of(ctx)
    n = len(entries)
    s1 = min(stages.STAGE1_SIZE, n)
    held = n - s1
    setups = grid.SETUPS
    say(f"Test set: {n} postings. Stage 1: {s1}. Held out: {held}.")
    say("")
    say(f"Stage 1: {len(setups)} setups x {s1} postings x 1 run = {len(setups) * s1} calls")
    for model in (grid.HAIKU, grid.SONNET, grid.OPUS):
        row = [s for s in setups if s.model == model]
        say(f"  {model}: efforts {', '.join(s.effort for s in row)} -> {len(row) * s1} calls")
    say(f"Stage 2: 3 cheapest survivors x {held} held-out x 2 runs = {6 * held} calls "
        f"(fewer survivors: {2 * held} per survivor)")
    say(f"Batching: pick x {-(-held // stages.BATCH_COMPARE)} calls of 5 postings")
    say(f"Total at most {len(setups) * s1 + 6 * held + -(-held // stages.BATCH_COMPARE)} "
        "calls, plus the smoke calls.")
    est = _estimate(ctx, entries)
    tokens = est["avg_input_chars"] // 4
    say("")
    say(f"Input per call: about {est['avg_input_chars']:,} characters, about {tokens:,} "
        "tokens (characters / 4: an assumption, unverified)")
    say(f"Input tokens, Stage 1: about {tokens * len(setups) * s1:,}; Stage 2 (3 setups): "
        f"about {tokens * 6 * held:,}")
    say(f"Output per call: at least {est['answer_chars_floor'] // 4:,} tokens for the "
        "answer alone; thinking tokens at higher efforts are NOT estimated")
    say("Cost in dollars and the share of your plan's limits: NOT estimable here (the "
        "harness knows neither). The Stage 1 run measures cost per call.")
    return 0


def cmd_export(ctx: Ctx) -> int:
    entries = entries_of(ctx)
    dest = Path(ctx.args.dest) if ctx.args.dest else ctx.paths.rulebook.parent / FILES_DEST
    files = export.plan(entries, dest, ctx.rulebook)
    say(f"{len(entries)} postings -> {len(files)} files in {dest}"
        + ("" if dest.exists() else " (the folder does not exist yet)"))
    for item in files:
        say(f"  {item.path.name}  {len(item.text.encode('utf-8')):,} bytes")
    if not ctx.args.yes:
        say("Nothing written. Add --yes to create that folder and these files.")
        return 0
    export.write(files)
    say("Written.")
    return 0


def cmd_import_labels(ctx: Ctx) -> int:
    entries = entries_of(ctx)
    source = Path(ctx.args.source) if ctx.args.source else \
        ctx.paths.rulebook.parent / FILES_DEST
    loaded = reference.load_labels(source, ctx.rulebook, {e["test_id"] for e in entries})
    merged = {**reference_data(ctx), **loaded.labels}
    atomic_write_text(ctx.file("reference_labels.json"),
                      json.dumps(merged, ensure_ascii=False, indent=1))
    say(f"read {len(loaded.files)} file(s); valid labels this read: {len(loaded.labels)}; "
        f"on file now: {len(merged)} of {len(entries)}")
    for problem in loaded.problems:
        say(f"problem: {problem}")
    if loaded.missing:
        say(f"no label yet: {len(loaded.missing)} ({', '.join(loaded.missing[:8])}...)")
    return 0 if not loaded.problems else 1


def _tag_map(ctx: Ctx, entries: list[dict]) -> dict:
    data = reference_data(ctx)
    return {e["test_id"]: coverage.tags(e, data[e["test_id"]]) for e in entries
            if e["test_id"] in data}


def cmd_coverage(ctx: Ctx) -> int:
    entries = entries_of(ctx)
    tag_map = _tag_map(ctx, entries)
    report = coverage.check(tag_map)
    say(f"{len(tag_map)} of {len(entries)} postings have a reference label")
    for cat, label in coverage.CATEGORIES.items():
        mark = "GAP" if cat in report.gaps else "ok "
        say(f"  {mark} {report.counts[cat]:3d}  {label}")
    say("Gaps are reported, never filled.")
    return 0


def cmd_review(ctx: Ctx) -> int:
    entries = entries_of(ctx)
    compose = composer(ctx, entries)
    data = reference_data(ctx)
    adj = reference.Adjudication.load(ctx.file("adjudication.json"))
    composed = {t: compose(t, d) for t, d in data.items()}
    atomic_write_text(ctx.file("review_reference.md"),
                      reference.review_text(entries, data, composed, adj))
    pending = adj.review_pending({t: c["label"] for t, c in composed.items()})
    say(f"review_reference.md: {sum(c['label'] == 'Outside' for c in composed.values())} "
        f"reference Outsides, {len(pending)} awaiting a decision")
    if ctx.args.stage:
        records = ctx.run_dir.records()
        adjudicated, _ = adjudicated_labels(ctx, entries)
        found = review.disagreements(records, adjudicated, compose, ctx.args.stage)
        path = ctx.file(f"review_disagreements_stage{ctx.args.stage}.md")
        atomic_write_text(path, review.text(ctx.args.stage, found, adjudicated,
                                            {e["test_id"]: e for e in entries}, compose,
                                            records))
        say(f"{path.name}: {len(found)} posting(s) with a disagreement")
    return 0


def cmd_adjudicate(ctx: Ctx) -> int:
    adj = reference.Adjudication.load(ctx.file("adjudication.json"))
    a = ctx.args
    try:
        if a.review:
            adj.set_review(a.review, a.decision, a.label or "", a.note or "")
        else:
            adj.set_ruling(a.test_id, a.label, a.note or "")
    except (ValueError, TypeError) as exc:
        say(f"not recorded: {exc}")
        return 2
    adj.save()
    say("recorded in adjudication.json")
    return 0


def cmd_select(ctx: Ctx) -> int:
    entries = entries_of(ctx)
    adjudicated = ready_for_stages(ctx, entries)
    if ctx.file("stage1_set.json").exists() and not ctx.args.force:
        say("Stage 1 set already chosen (stage1_set.json); --force to choose again")
        return 2
    if ctx.run_dir.records() and ctx.file("stage1_set.json").exists():
        say("calls exist: the Stage 1 set can't change")
        return 2
    tags = _tag_map(ctx, entries)
    ids = [e["test_id"] for e in entries]
    picked = stages.select_stage1(ids, tags, adjudicated)
    atomic_write_text(ctx.file("stage1_set.json"), json.dumps({"ids": picked}, indent=1))
    held = stages.heldout(ids, picked)
    say(f"Stage 1: {len(picked)} postings; held out: {len(held)}")
    counts = {l: sum(adjudicated[t] == l for t in picked) for l in ("Strong", "Check", "Outside")}
    say(f"Stage 1 labels: {counts}")
    covered = coverage.check({t: tags[t] for t in picked})
    say("Stage 1 rule coverage under 2: " + (", ".join(covered.gaps) or "none"))
    return 0


def _stage_tasks(ctx: Ctx, stage: int) -> tuple[list, str]:
    entries = entries_of(ctx)
    adjudicated = ready_for_stages(ctx, entries)
    ids = [e["test_id"] for e in entries]
    first = stage1_ids(ctx)
    held = stages.heldout(ids, first)
    only = [grid.by_id(s) for s in ctx.args.setups.split(",")] if getattr(
        ctx.args, "setups", None) else None
    if stage == 1:
        return stages.stage1_tasks(only or grid.SETUPS, first), "Stage 1"
    compose = composer(ctx, entries)
    metrics = analysis.score(ctx.run_dir.records(), adjudicated, compose,
                             waived=set(miss_waivers(ctx)))
    verdicts = analysis.stage1_verdicts(metrics, expected=len(first))
    open_ = [s for s, v in verdicts.items() if v.status == "incomplete"]
    missing = [s.id for s in grid.SETUPS if s.id not in verdicts]
    # --setups names the survivors to test and lets Stage 1 stop before every setup has
    # run. A half-run setup still blocks.
    unfinished = open_ if only else open_ + missing
    if unfinished:
        raise CalibrationError("Stage 1 is not finished: " + ", ".join(sorted(unfinished)))
    if only:
        for setup in only:
            verdict = verdicts.get(setup.id)
            if verdict is None:
                raise CalibrationError(f"{setup.id} has not run Stage 1")
            if verdict.status != "survivor":
                raise CalibrationError(f"{setup.id} is not a Stage 1 survivor: "
                                       + "; ".join(verdict.out))
        if missing:
            say("Stage 1 setups not run: " + ", ".join(missing))
        untested = [s for s in analysis.survivors(verdicts) if grid.by_id(s) not in only]
        if untested:
            say("Stage 1 survivors not tested: " + ", ".join(sorted(untested)))
        verdicts = {setup.id: verdicts[setup.id] for setup in only}
    chosen = analysis.stage2_setups(verdicts)
    if not chosen:
        raise CalibrationError("no Stage 1 survivor: stop, and review the rulebook and "
                               "the bar")
    if stage == 2:
        return stages.stage2_tasks(chosen, held), "Stage 2"
    picked = analysis.pick(metrics, [s.id for s in chosen])
    if not picked.pick:
        raise CalibrationError("no pick yet: finish and review Stage 2 first")
    return stages.stage3_tasks(grid.by_id(picked.pick), held), "Batching"


def cmd_run(ctx: Ctx) -> int:
    a = ctx.args
    try:
        tasks, name = _stage_tasks(ctx, a.stage)
    except CalibrationError as exc:
        say(f"not started: {exc}")
        return 2
    run_dir = ctx.run_dir
    done = calls.finished_keys(run_dir.records())
    left = [t for t in tasks if t.key not in done]
    say(f"{name}: {len(tasks)} calls in all, {len(tasks) - len(left)} done, "
        f"{len(left)} to go. Mode: {'LIVE' if ctx.live else 'dry run (stand-in claude)'}")
    say("Setups: " + ", ".join(sorted({t.setup.id for t in tasks}, key=lambda s: [
        x.id for x in grid.SETUPS].index(s))))
    if not a.yes:
        say("Nothing run. Add --yes (live also needs the approval on file).")
        return 0
    if a.calls_per_window is None:
        say("--calls-per-window is required: the cap for each 5-hour window")
        return 2
    now_fn, window = utcnow, ctx.sources.window
    if a.now:
        if ctx.live:
            say("--now is for dry runs only")
            return 2
        fixed = dt.datetime.fromisoformat(a.now)
        fixed = fixed if fixed.tzinfo else fixed.replace(tzinfo=zone())
        now_fn = lambda: fixed
    exe = None
    if ctx.live:
        try:
            calls.require_approval(ctx.calib / "approvals", stage=a.stage, calls=len(tasks))
        except calls.NotApproved as exc:
            say(f"refused: {exc}")
            return 2
        exe = claude_cli.find_claude()
        ok, detail = claude_cli.ClaudeCaller(
            model=grid.HAIKU, effort="low", timeout_s=60, cwd=ctx.paths.screen_cwd,
            exe=exe, live=True).billing_check()
        say(f"billing-source check: {'PASS' if ok else 'REFUSE'}; {detail}")
        if not ok:
            return 2

    def build_caller(setup):
        return claude_cli.ClaudeCaller(
            model=setup.model, effort=setup.effort, timeout_s=a.timeout,
            cwd=ctx.paths.screen_cwd, exe=exe or FAKE_CLAUDE, live=ctx.live)

    entries = {e["test_id"]: e for e in entries_of(ctx)}
    with runner.single_instance(ctx.paths.lock_file) as held:
        if not held:
            say("a tick holds the lock; try again")
            return 2
        outcome = calls.execute(
            tasks, run_dir=run_dir, entries=entries, rulebook=ctx.rulebook,
            build_caller=build_caller, now_fn=now_fn, window=window,
            calls_per_window=a.calls_per_window, max_calls=a.max_calls, log=say)
    say(f"made {outcome.made} call(s); {outcome.remaining} task(s) remain"
        + (f"; stopped: {outcome.stopped_by}" if outcome.stopped_by else "")
        + (f"; next window: {outcome.next_window}" if outcome.next_window else ""))
    return 0


def cmd_approve(ctx: Ctx) -> int:
    """Records your yes to one stage and its exact call count (`calibrate plan` and
    `calibrate run` show it)."""
    a = ctx.args
    try:
        path = calls.record_approval(ctx.calib / "approvals", stage=a.stage, calls=a.calls,
                                     usage_credits=a.usage_credits, note=a.note or "")
    except ValueError as exc:
        say(f"not recorded: {exc}")
        return 2
    say(f"approval recorded: stage {a.stage}, {a.calls} calls ({path})")
    return 0


def cmd_smoke(ctx: Ctx) -> int:
    """One call per setup listed, on one test-set posting."""
    a = ctx.args
    wanted = [grid.by_id(s) for s in a.setups.split(",")]
    entries = entries_of(ctx)
    entry = next((e for e in entries if e["test_id"] == a.test_id), None)
    if entry is None:
        say(f"{a.test_id} is not in the test set")
        return 2
    say(f"smoke: {len(wanted)} call(s) on {entry['test_id']}: "
        + ", ".join(f"{s.model} {s.effort}" for s in wanted))
    if not a.yes:
        say("Nothing run. To make exactly these calls, add --live --yes --expect-calls "
            f"{len(wanted)}.")
        return 0
    if a.expect_calls != len(wanted):
        say(f"--expect-calls must equal the number of calls ({len(wanted)}): nothing run")
        return 2
    exe = claude_cli.find_claude() if ctx.live else FAKE_CLAUDE
    job = request.build(entry["row"], entry["apply_link"], ctx.rulebook)
    out_dir = ctx.calib / "smoke"
    results = []
    for setup in wanted:
        caller = claude_cli.ClaudeCaller(model=setup.model, effort=setup.effort,
                                         timeout_s=a.timeout, cwd=ctx.paths.screen_cwd,
                                         exe=exe, live=ctx.live)
        ok, detail = caller.billing_check()
        if not ok:
            say(f"billing-source check refused: {detail}")
            return 2
        result = caller.call(job.system, job.user, job.schema)
        summary = smoke.summarize(setup, result, job)
        results.append(summary)
        say(f"{setup.id}: ok={summary['ok']} models={summary['models_ran']} "
            f"structured_output={summary['structured_output_present']} "
            f"turns={summary['num_turns']} cost={summary['cost_usd']} "
            f"duration_ms={summary['duration_ms']} output_tokens={summary['output_tokens']}"
            + (f" error={summary['error']}" if summary["error"] else ""))
        if result.usage_limit:
            say("usage limit hit: stopping")
            break
    stamp = utcnow().strftime("%Y%m%dT%H%M%SZ")
    path = out_dir / f"smoke_{'live' if ctx.live else 'dry'}_{stamp}.json"
    atomic_write_text(path, json.dumps(results, indent=1))
    say(f"summary saved: {path}")
    return 0


def cmd_status(ctx: Ctx) -> int:
    run_dir = ctx.run_dir
    records = run_dir.records()
    say(f"{'live' if ctx.live else 'dry'} run folder: {run_dir.path}")
    say(f"attempts logged: {len(records)}; finished tasks: "
        f"{len(calls.finished_keys(records))}")
    progress, state = run_dir.progress(), run_dir.state()
    if progress:
        say(f"last run: stage {progress.get('stage')}, {progress.get('done')} of "
            f"{progress.get('total')} done, stopped_by '{progress.get('stopped_by')}' "
            f"at {fmt_local(progress.get('updated'))}")
    if state.get("blocked_until"):
        say(f"usage limit: blocked until {fmt_local(state['blocked_until'])}")
    if state.get("window_start"):
        say(f"5-hour window started {fmt_local(state['window_start'])}: "
            f"{state.get('window_calls', 0)} call(s)")
    return 0


def cmd_report(ctx: Ctx) -> int:
    entries = entries_of(ctx)
    adjudicated, _ = adjudicated_labels(ctx, entries)
    compose = composer(ctx, entries)
    records = ctx.run_dir.records()
    waivers = miss_waivers(ctx)
    metrics = analysis.score(records, adjudicated, compose, waived=set(waivers))
    first = stage1_ids(ctx) if ctx.file("stage1_set.json").exists() else []
    held = stages.heldout([e["test_id"] for e in entries], first) if first else []
    verdicts = analysis.stage1_verdicts(metrics, expected=len(first)) if first else {}
    chosen = analysis.stage2_setups(verdicts) if verdicts else []
    picked = analysis.pick(metrics, [s.id for s in chosen]) if chosen else None
    comparison = None
    if picked and picked.pick:
        batch_records = [r for r in records if r["stage"] == 3]
        if batch_records:
            single = analysis.labels_of(records, compose, 2, picked.pick, 1)
            batch = analysis.labels_of(records, compose, 3, picked.pick, 1)
            comparison = analysis.compare_batching(batch, single, adjudicated)
    notes = [f"Stage 1 verdict {s}: {v.status}" + (": " + "; ".join(v.out) if v.out else "")
             for s, v in sorted(verdicts.items())]
    not_run = [s.id for s in grid.SETUPS if s.id not in verdicts] if verdicts else []
    if not_run:
        notes.append("Stage 1 setups not run: " + ", ".join(not_run))
    notes += [f"Miss waived for {t}: {why}" for t, why in sorted(waivers.items())]
    notes += [f"Stage {stage} {s}: {m.waived_misses} waived miss(es)"
              for (stage, s), m in sorted(metrics.items()) if m.waived_misses]
    text = creport.render(
        metrics=metrics, stage_n={1: len(first), 2: len(held)} if first else {},
        coverage_report=coverage.check(_tag_map(ctx, entries)), pick=picked,
        batching=comparison, notes=notes)
    name = "report.md" if ctx.live else "report_dry.md"
    atomic_write_text(ctx.file(name), text)
    say(f"{ctx.file(name)} written")
    if picked and picked.pick:
        say(f"pick: {picked.pick}; runner-up: {picked.runner_up}")
    return 0


ACTIONS = {"testset": cmd_testset, "plan": cmd_plan, "export": cmd_export,
           "import-labels": cmd_import_labels, "coverage": cmd_coverage,
           "review": cmd_review, "adjudicate": cmd_adjudicate, "select": cmd_select,
           "run": cmd_run, "approve": cmd_approve, "smoke": cmd_smoke,
           "status": cmd_status, "report": cmd_report}


def add_parser(commands, common) -> None:
    cal = commands.add_parser("calibrate", parents=[common],
                              help="choose the screener's model and effort")
    cal.add_argument("--recordings", type=Path, help="recorded responses (default: the "
                                                      "local store's recordings)")
    sub = cal.add_subparsers(dest="action", required=True)
    sub.add_parser("testset", help="build or extend the test set from the recordings")
    sub.add_parser("plan", help="call counts and estimates; no calls")
    ex = sub.add_parser("export", help="batches of 20 and label templates; --yes to write")
    ex.add_argument("--dest", type=Path)
    ex.add_argument("--yes", action="store_true")
    imp = sub.add_parser("import-labels", help="read the reference labels")
    imp.add_argument("--from", dest="source", type=Path)
    sub.add_parser("coverage", help="at least 2 postings per rule; gaps reported")
    rv = sub.add_parser("review", help="write the review files")
    rv.add_argument("--stage", type=int, choices=(1, 2),
                    help="also list that stage's disagreements")
    aj = sub.add_parser("adjudicate", help="record your review decision or ruling")
    aj.add_argument("--review", help="a reference Outside's test ID")
    aj.add_argument("--decision", choices=("agree", "override"))
    aj.add_argument("--test-id", help="a ruling on a disagreement")
    aj.add_argument("--label", choices=("Strong", "Check", "Outside"))
    aj.add_argument("--note")
    sel = sub.add_parser("select", help="choose the 30 Stage 1 postings")
    sel.add_argument("--force", action="store_true")
    run = sub.add_parser("run", help="run a stage (live needs the approval on file)")
    run.add_argument("--stage", type=int, choices=(1, 2, 3), required=True)
    run.add_argument("--yes", action="store_true")
    run.add_argument("--calls-per-window", type=int)
    run.add_argument("--max-calls", type=int)
    run.add_argument("--setups", help="stage 1: a subset to run, e.g. haiku-low,haiku-high. "
                                      "Stages 2 and 3: the survivors to test, without waiting "
                                      "for the setups never run")
    run.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)
    run.add_argument("--now", help="dry run only: pretend it is this time (your time zone)")
    ap = sub.add_parser("approve", help="record your yes to a stage and its call count")
    ap.add_argument("--stage", type=int, choices=(1, 2, 3), required=True)
    ap.add_argument("--calls", type=int, required=True)
    ap.add_argument("--usage-credits", required=True,
                    help="your account's usage-credits setting, after checking it: "
                         "with credits on, calls past your limits can cost money")
    ap.add_argument("--note")
    sm = sub.add_parser("smoke", help="one call per setup, on one real posting")
    sm.add_argument("--setups", required=True, help="e.g. haiku-low,haiku-max")
    sm.add_argument("--test-id", default="T001")
    sm.add_argument("--yes", action="store_true")
    sm.add_argument("--expect-calls", type=int)
    sm.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)
    sub.add_parser("status", help="progress of the current run folder")
    sub.add_parser("report", help="write report.md")
    cal.set_defaults(func=dispatch)


def dispatch(args) -> int:
    try:
        ctx = context(args)
        return ACTIONS[args.action](ctx)
    except CalibrationError as exc:
        say(f"not done: {exc}")
        return 2
