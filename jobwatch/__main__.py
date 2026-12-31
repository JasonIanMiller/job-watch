"""Command line: python -B -m jobwatch <command>. Dry run is the default;
--live is the only way to spend a vendor credit, call a model, or reach IMAP."""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

from . import (appendtest, config, credentials, notify, outputs, report, runner, schedule,
               testplan)
from .paths import BUILD_DIR, build_paths, default_local_home
from .screen import claude_cli, screening
from .search import JSearchAdapter, RecordedAdapter, save_recording
from .search.jsearch import request_params
from .store import Store
from .util import fmt_local, utcnow, zone

FAKE_CLAUDE = str(BUILD_DIR / "jobwatch" / "fake_claude.py")
# Placeholders for the stand-in only; the live pick comes from calibration.
DRY_MODEL, DRY_EFFORT = "claude-haiku-5-5", "low"


def _say(text: str) -> None:
    if sys.stdout is None:                    # pythonw has no console
        return
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "replace").decode("ascii"))


def _paths(args):
    return build_paths(live=args.live, local_home=args.home, files=args.files)


def _caller_factory(paths, live: bool, exe: str | None):
    def factory(sources):
        screen = sources.screening
        if live:
            # No live screening until the sources file names a model and an effort.
            if not (screen.model and screen.effort):
                return None
            return claude_cli.ClaudeCaller(
                model=screen.model, effort=screen.effort, timeout_s=screen.timeout_s,
                cwd=paths.screen_cwd, exe=exe, live=True)
        return claude_cli.ClaudeCaller(
            model=screen.model or DRY_MODEL, effort=screen.effort or DRY_EFFORT,
            timeout_s=screen.timeout_s, cwd=paths.screen_cwd, exe=exe or FAKE_CLAUDE)
    return factory


def _services(args, paths) -> runner.Services:
    log = runner.file_logger(paths.log_dir, echo=_say)
    if args.live:
        def record(request, params, body, headers):
            try:
                save_recording(paths.recordings, request, params, body, headers)
            except OSError as exc:
                log(f"recording not saved: {exc}")
        search = JSearchAdapter(
            lambda: credentials.read_secret(credentials.JSEARCH_TARGET), record=record)
        notifier = notify.ImapNotifier(
            lambda: credentials.read_secret(credentials.IMAP_TARGET))
    else:
        folder = args.recordings or (args.home or default_local_home()) / "recordings"
        search = RecordedAdapter(folder)
        notifier = notify.EmlNotifier(paths.eml_dir)
    return runner.Services(search=search, notifier=notifier, live=args.live, log=log,
                           caller_factory=_caller_factory(paths, args.live, args.claude_exe))


def cmd_run(args) -> int:
    paths = _paths(args)
    now = None
    if args.now:
        if args.live:
            _say("--now is for dry runs only")
            return 2
        now = dt.datetime.fromisoformat(args.now)
        if not now.tzinfo:
            try:
                config.load_sources(paths.sources)      # sets your time zone
            except config.ConfigError as exc:
                _say(f"CONFIG ERROR: {exc}")
                return 1
            now = now.replace(tzinfo=zone())
    result = runner.tick(paths, _services(args, paths), now=now)
    if result.locked_out:
        _say("another tick holds the lock; nothing done")
        return 0
    report_ = result.screening
    _say(f"mode: {'LIVE' if args.live else 'dry run'}  data: {paths.data_dir}")
    _say(f"queries run: {', '.join(result.ran) or 'none'}; new matches: {result.new_matches}")
    if report_:
        _say(f"screened {report_.screened}, failed {report_.failed}, waiting "
             f"{report_.overflow}" + (f" ({report_.skipped})" if report_.skipped else ""))
    _say(f"alerted: {', '.join(result.alerted) or 'none'}; summary sent: "
         f"{'yes' if result.summary_sent else 'no'}")
    if result.skipped_paid:
        _say(f"no paid calls: {result.skipped_paid}")
    return 1 if result.config_errors else 0


def cmd_check(args) -> int:
    paths = _paths(args)
    try:
        sources = config.load_sources(paths.sources)
        rulebook = config.load_rulebook(paths.rulebook)
    except config.ConfigError as exc:
        _say(f"CONFIG ERROR: {exc}")
        return 1
    store = Store(paths.store)
    try:
        status = runner.check_budget(store, sources, utcnow())
        hold = runner.active_hold(store, utcnow())
    finally:
        store.close()
    _say(f"rulebook {rulebook.stamp} ({paths.rulebook})")
    _say(f"engagement {rulebook.engagement_mode}; alerts on "
         f"{', '.join(sources.alerts.alert_on) or 'nothing'}; listed companies "
         f"{len(rulebook.companies)}; tracker {sources.tracker or 'none'}")
    _say(f"sources v{sources.version} {sources.short_hash} ({paths.sources})")
    for warning in rulebook.warnings:
        _say(f"warning: {warning}")
    _say(f"queries {len(sources.queries)}, runs a day "
         f"{sum(len(q.runs) for q in sources.queries)}, referrals {len(sources.referrals)}")
    _say(f"screener: model {sources.screening.model or 'unset'}, effort "
         f"{sources.screening.effort or 'unset'}"
         + ("" if sources.screening.model else " (nothing is screened until both are set)"))
    cycle = (f", cycle {status.cycle.start} to {status.cycle.end} "
             f"(resets {status.cycle.reset_time})" if status.cycle else "")
    _say(f"budget: {'PASS' if status.ok else 'REFUSE'}; used {status.used}, projected "
         f"{status.projected}, reserve {status.reserve}, quota {status.quota}{cycle}"
         + (f"; {status.reason}" if status.reason else ""))
    if sources.plan.paused:
        _say("paused = true")
    if hold:
        _say(f"vendor hold: {hold}")
    if args.billing:
        caller = claude_cli.ClaudeCaller(
            model=DRY_MODEL, effort=DRY_EFFORT, timeout_s=60, cwd=paths.screen_cwd,
            exe=args.claude_exe, live=True)
        ok, detail = caller.billing_check()
        _say(f"billing-source check: {'PASS' if ok else 'REFUSE'}; {detail}")
    return 0


def cmd_report(args) -> int:
    paths = _paths(args)
    sources = config.load_sources(paths.sources)
    store = Store(paths.store)
    try:
        now = utcnow()
        if args.week:
            target = paths.data_dir / f"coverage_{args.week}.csv"
            count = report.coverage_export(store, dt.date.fromisoformat(args.week),
                                           sources, target)
            _say(f"{count} postings written to {target}")
        else:
            _say(report.measures(store, sources,
                                 runner.check_budget(store, sources, now), now))
    finally:
        store.close()
    return 0


def cmd_rescreen(args) -> int:
    """A command, capped, and nothing runs without --yes."""
    paths = _paths(args)
    sources = config.load_sources(paths.sources)
    rulebook = config.load_rulebook(paths.rulebook)
    wanted = {w.strip().upper() for w in args.ids.split(",") if w.strip()}
    store = Store(paths.store)
    try:
        found = [r for r in (store.by_watch_id(w) for w in sorted(wanted))
                 if r is not None and r["state"] == "Open"]
        if len(found) > args.max:
            _say(f"{len(found)} postings exceed --max {args.max}; nothing done")
            return 2
        average = store.row("SELECT AVG(input_tokens + output_tokens) AS tokens, "
                            "AVG(cost_usd) AS cost FROM claude_calls WHERE outcome = 'ok'")
        estimate = (f"about {len(found) * average['tokens']:,.0f} tokens, "
                    f"${len(found) * (average['cost'] or 0):.2f} at list price"
                    if average["tokens"] else "no earlier calls to estimate from")
        _say(f"re-screen: {len(found)} Open postings "
             f"({', '.join(r['watch_id'] for r in found) or 'none'}); {estimate}")
        if not args.yes or not found:
            _say("nothing done; add --yes to run it")
            return 0
        if sources.plan.paused:
            _say("paused = true stops every paid call: nothing done")
            return 2
        caller = _caller_factory(paths, args.live, args.claude_exe)(sources)
        if caller is None:
            _say("screener not configured: nothing done")
            return 2
        with runner.single_instance(paths.lock_file) as held:
            if not held:
                _say("a tick is running; try again")
                return 2
            for row in found:
                store.update_match(row["id"], screen_status="pending", failed_runs=0)
            store.commit()
            log = runner.file_logger(paths.log_dir, echo=_say)
            done = screening.screen_pending(
                store, sources, rulebook, caller, utcnow(), log=log,
                only={r["watch_id"] for r in found})
            outputs.write_posting_files(store, paths.packets, utcnow(), log=log)
            outputs.write_feed(store, paths.feed, utcnow(), log=log)
            store.commit()
        _say(f"screened {done.screened}, failed {done.failed}, waiting {done.overflow}"
             + (f"; {done.skipped}" if done.skipped else ""))
    finally:
        store.close()
    return 0


def cmd_credits(args) -> int:
    paths = _paths(args)
    store = Store(paths.store)
    try:
        if args.add:
            store.insert("credits", at=utcnow(), query_id="manual", credits=args.add,
                         ok=True, note=args.note)
            _say(f"added {args.add} credit(s) to the local count")
        if args.clear_hold:
            _say(f"cleared hold: {store.get('vendor_hold', 'none')}")
            runner.clear_hold(store)
        for row in store.rows("SELECT * FROM credits ORDER BY id DESC LIMIT 10"):
            _say(f"{fmt_local(row['at'])} {row['query_id']} {row['credits']} "
                 f"{'ok' if row['ok'] else 'failed'} {row['note'] or ''}")
    finally:
        store.close()
    return 0


def cmd_testplan(args) -> int:
    """List the test plan (default), or with --live make one step's calls."""
    live = build_paths(live=True, local_home=args.home, files=args.files)
    sources = config.load_sources(live.sources)
    rulebook = config.load_rulebook(live.rulebook)
    calls = testplan.load_plan(args.plan)
    wanted = {w.strip().upper() for w in (args.only or "").split(",") if w.strip()}
    unknown = wanted - {c.id for c in calls}
    if unknown:
        _say(f"not in the plan: {', '.join(sorted(unknown))}")
        return 2
    selected = [c for c in calls
                if (not args.step or c.step == args.step) and (not wanted or c.id in wanted)]
    today = schedule.local(utcnow(), sources.window).date()

    if not args.live:
        store = Store(live.store) if live.store.exists() else None
        try:
            for call in selected:
                request = testplan.request_for(call, calls, sources, rulebook, today,
                                               live.recordings)
                _say(f"{call.id} step {call.step} [{testplan.status_of(store, call)}] "
                     f"{call.purpose}\n    "
                     + testplan.describe(request, request_params(request)))
        finally:
            if store:
                store.close()
        _say(f"{len(selected)} call(s), {len(selected)} credit(s). Nothing was sent.")
        return 0

    if not (args.step or wanted):
        _say("--live needs --step or --only: one step at a time")
        return 2
    log = runner.file_logger(live.log_dir)

    def record(request, params, body, headers):
        try:
            path = save_recording(live.recordings, request, params, body, headers)
        except OSError as exc:
            _say(f"  recording NOT saved: {exc}")
        else:
            _say(f"  recorded {path.name}")

    def say(text):
        _say(text)
        if not text.startswith("  "):          # titles stay on screen only
            log(f"testplan: {text.strip()}")

    adapter = JSearchAdapter(
        lambda: credentials.read_secret(credentials.JSEARCH_TARGET), record=record)
    with runner.single_instance(live.lock_file) as held:
        if not held:
            _say("a tick is running; try again")
            return 2
        store = Store(live.store)
        try:
            testplan.run(calls, selected, store=store, adapter=adapter, sources=sources,
                         rulebook=rulebook, recordings=live.recordings, now_fn=utcnow,
                         say=say, retry=args.retry)
        except credentials.CredentialError as exc:
            _say(f"no call made: {exc}")
            return 1
        finally:
            store.close()
    return 0


def cmd_appendtest(args) -> int:
    """Default: save and show the one test notice, send nothing.
    `--live --yes --expect <hash>` makes exactly one APPEND of it."""
    if args.yes and not args.live:
        _say("--yes needs --live: nothing done")
        return 2
    paths = build_paths(live=True, local_home=args.home, files=args.files)
    folder = paths.data_dir / "appendtest"
    try:
        mail = config.load_sources(paths.sources).mail
    except config.ConfigError as exc:
        _say(f"CONFIG ERROR: {exc}")
        return 1
    if args.yes:
        if not args.expect:
            _say("--yes needs --expect <first 8+ characters of the sha256 shown>: "
                 "nothing done")
            return 2
        notifier = notify.ImapNotifier(lambda: credentials.read_secret(credentials.IMAP_TARGET))
        try:
            mailbox = appendtest.send(folder, notifier, args.expect, mail)
        except appendtest.AppendTestError as exc:
            _say(f"nothing sent: {exc}")
            return 2
        except (notify.NotifyError, credentials.CredentialError) as exc:
            _say(f"APPEND failed (one attempt, no retry): {exc}")
            return 1
        _say(f"APPEND made: 1 message into {mailbox} (unread). Now check whether "
             "your mail app alerted.")
        return 0
    try:
        shown = appendtest.preview(folder, utcnow(), mail.address)
    except appendtest.AppendTestError as exc:
        _say(f"nothing done: {exc}")
        return 2
    _say(f"--- {shown.path} ---")
    _say(shown.text.rstrip("\n"))
    _say("--- end ---")
    _say(f"sha256  {shown.sha256}")
    _say("Nothing was sent. To file exactly this in your Inbox: "
         f"python -B -m jobwatch appendtest --live --yes --expect {shown.sha256[:12]}")
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="jobwatch", description=__doc__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--live", action="store_true",
                        help="use live state and live services: see the README")
    common.add_argument("--home", type=Path, help="local store folder")
    common.add_argument("--files", type=Path,
                        help="the folder with sources.toml and rulebook.md")
    common.add_argument("--claude-exe", help="claude executable (a .py is a stand-in)")
    commands = top.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", parents=[common], help="one tick")
    run.add_argument("--recordings", type=Path, help="recorded responses to replay")
    run.add_argument("--now", help="dry run only: pretend it is this time (your time zone)")
    run.set_defaults(func=cmd_run)

    check = commands.add_parser("check", parents=[common], help="config and budget")
    check.add_argument("--billing", action="store_true",
                       help="also run the billing-source check (no model call)")
    check.set_defaults(func=cmd_check)

    rep = commands.add_parser("report", parents=[common], help="how well the watch is doing")
    rep.add_argument("--week", help="export every posting seen that week (YYYY-MM-DD)")
    rep.set_defaults(func=cmd_report)

    again = commands.add_parser("rescreen", parents=[common], help="re-screen by Watch ID")
    again.add_argument("--ids", required=True, help="W0001,W0002")
    again.add_argument("--max", type=int, required=True, help="refuse above this many")
    again.add_argument("--yes", action="store_true", help="actually run it")
    again.set_defaults(func=cmd_rescreen)

    plan = commands.add_parser("testplan", parents=[common],
                               help="list the vendor test plan, or run a step of it")
    plan.add_argument("--plan", type=Path, default=BUILD_DIR / "test_plan.toml")
    plan.add_argument("--step", type=int, help="only this step")
    plan.add_argument("--only", help="only these calls: C01,C02")
    plan.add_argument("--retry", action="store_true",
                      help="allow the 1 retry of a call that failed")
    plan.set_defaults(func=cmd_testplan)

    mail = commands.add_parser("appendtest", parents=[common],
                               help="mail test: preview one notice, then file it in your Inbox")
    mail.add_argument("--yes", action="store_true",
                      help="make the one APPEND (needs --live and --expect)")
    mail.add_argument("--expect", help="start of the sha256 of the previewed notice")
    mail.set_defaults(func=cmd_appendtest)

    money = commands.add_parser("credits", parents=[common],
                                help="show, correct, or unblock the credit count")
    money.add_argument("--add", type=int, help="credits used outside the watch")
    money.add_argument("--note", default="")
    money.add_argument("--clear-hold", action="store_true")
    money.set_defaults(func=cmd_credits)

    from .calibrate import cli as calibrate_cli
    calibrate_cli.add_parser(commands, common)
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except config.ConfigError as exc:
        _say(f"CONFIG ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
