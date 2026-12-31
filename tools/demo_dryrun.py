"""A dry run from end to end, on made-up postings and the example settings.

It needs no key, no password, and no Claude plan, and it uses no network: searches are
answered from recordings written here, a stand-in answers for Claude, and messages are
saved as .eml files. Everything goes in the `demo` folder under your local data folder,
which is rebuilt each time. Your own settings aren't read.

    python -B tools\\demo_dryrun.py
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

import openpyxl  # noqa: E402

from jobwatch import __main__ as cli  # noqa: E402
from jobwatch import config, paths, schedule  # noqa: E402
from jobwatch.search import SearchRequest, save_recording  # noqa: E402
from jobwatch.util import utcnow  # noqa: E402

SAMPLE = " (SAMPLE)"
BODY = """This is made-up text for trying out Job Watch. It is not a real posting.
Lead the garden team and plan each season's planting.
5+ years of garden management experience is required.
Travel up to 10%.
{where}
Base salary range: $68,000 - $82,000.
We offer medical, dental, vision and a 401(k) match.
We are an equal opportunity employer and consider all qualified applicants without regard to race.
"""
REMOTE = "This is a fully remote position within the United States."
ONSITE = "On site five days a week."
NO_REPORTS = "This role has no direct reports."


def item(job_id, company, title, when, *, remote=True, city=None, state=None, extra=""):
    return {
        "job_id": "sample-" + job_id, "employer_name": company, "job_title": title + SAMPLE,
        "job_city": city, "job_state": state, "job_country": "US", "job_is_remote": remote,
        "job_employment_type": "FULLTIME",
        "job_apply_link": f"https://jobs.sample.invalid/{job_id}",
        "apply_options": [], "job_min_salary": 68000, "job_max_salary": 82000,
        "job_salary_period": "YEAR", "job_publisher": "Sample Board",
        "job_description": BODY.format(where=REMOTE if remote else ONSITE) + extra,
        "job_posted_at_timestamp": int(when.timestamp()) - 7200,
    }


def screen(result, quote, reason):
    return {"result": result, "requirement_type": "core", "reason": reason, "quote": quote}


def settings(files: Path) -> None:
    """Copies of the example files, with the two blanks filled in."""
    files.mkdir(parents=True)
    shutil.copyfile(ROOT / "rulebook.example.md", files / "rulebook.md")
    tracker = files / "sample_tracker.xlsx"
    text = (ROOT / "sources.example.toml").read_text(encoding="utf-8")
    for old, new in (('quota_reset = "unconfirmed"', 'quota_reset = "calendar_month"'),
                     ("workbook = ''", f"workbook = '{tracker}'")):
        if old not in text:
            raise SystemExit(f"sources.example.toml no longer has: {old}")
        text = text.replace(old, new, 1)
    (files / "sources.toml").write_text(text, encoding="utf-8")

    book = openpyxl.Workbook()
    book.active.title = "Pipeline"
    book.active.append(["Company", "Role", "Status", "Notes", "Posting URL"])
    book.active.append(["Sample City Parks", "Garden Manager" + SAMPLE, "Applied", "", ""])
    book.save(tracker)


def main() -> int:
    home = paths.default_local_home() / "demo"
    paths.assert_not_synced(home)
    if home.exists():
        shutil.rmtree(home)
    files = home / "files"
    settings(files)
    sources = config.load_sources(files / "sources.toml")
    window = sources.window

    today = schedule.local(utcnow(), window).date()
    while config.WEEKDAYS[today.weekday()] not in window.days:
        today += dt.timedelta(days=1)
    morning = schedule.at(today, window.start, window)
    evening = schedule.at(today, window.daily_summary, window)

    lead = item("a", "Sample Botanical Society", "Director of Horticulture", morning)
    results = {
        "remote": [
            lead,
            item("b", "Sample Arboretum", "Garden Program Manager", morning),
            item("c", "Sample Nursery", "Garden Assistant", morning),      # title: excluded
            item("d", "Sample City Parks", "Garden Manager", morning),     # in the tracker
            item("e", "Example Widgets, Inc.", "Garden Manager", morning), # a listed company
        ],
        "springfield": [
            item("f", "Sample Community Garden", "Senior Gardener", morning,
                 remote=False, city="Chatham", state="IL", extra=NO_REPORTS),
            item("g", "Sample Prairie Garden", "Garden Manager", morning,
                 remote=False, city="Peoria", state="IL"),                 # not in the area
        ],
        "referral-companies": [
            item("h", "Example Gardens", "Garden Manager", morning),
            lead,                                                          # found twice
        ],
    }
    recordings = home / "recordings"
    for query in sources.queries:
        save_recording(recordings,
                       SearchRequest(query.id, query.text, "FULLTIME", True, "today"), {},
                       {"status": "OK", "data": {"jobs": results.get(query.id, [])}}, {})

    # What the stand-in answers. With no rule for a posting, every item is Pass.
    plan = home / "fake_plan.json"
    plan.write_text(json.dumps({"rules": [
        {"match": "Sample Arboretum", "set": {"travel": screen(
            "Outside", "Travel 60% of the time.", "a made-up quote, on purpose")}},
        {"match": "Sample Community Garden", "set": {"level": screen(
            "Check", NO_REPORTS, "leads no one"), "level_class": "IC",
                "arrangement": "On site"}},
    ]}), encoding="utf-8")
    os.environ["FAKE_CLAUDE_PLAN"] = str(plan)

    common = ["--home", str(home), "--files", str(files)]
    for label, moment in (("First run of the day", morning), ("Daily summary", evening)):
        print(f"\n=== {label}: {schedule.local(moment, window):%Y-%m-%d %H:%M} ===")
        code = cli.main(["run", *common, "--recordings", str(recordings),
                         "--now", moment.isoformat()])
        if code:
            return code
    print(f"\nLook in {home / 'dryrun'}: the messages are in eml, the posting files are in "
          "packets,\nand the list the workbook reads is feed\\job_watch_feed.csv.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
