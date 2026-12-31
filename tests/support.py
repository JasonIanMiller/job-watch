"""Shared fixtures. Every company, person, and posting here is made up; the posting
dicts follow JSearch's documented response shape."""

from __future__ import annotations

import datetime as dt
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

import openpyxl  # noqa: E402

from jobwatch import config  # noqa: E402
from jobwatch.search.jsearch import parse_item  # noqa: E402

UTC = dt.timezone.utc
CENTRAL = ZoneInfo("America/Chicago")         # the time zone in SOURCES


def central(year, month, day, hour=0, minute=0):
    return dt.datetime(year, month, day, hour, minute, tzinfo=CENTRAL).astimezone(UTC)


# Thursday 2026-12-03, 07:00 in Chicago.
MORNING = central(2026, 12, 3, 7, 0)

MAIL = config.Mail("you@example.com", "mail.example.com", 993)

RULEBOOK = '''# Job Screening Rules

**Version:** 7 · 2026-01-01

**Governs** the tests.

---

## 1. How to read a posting

- Quote the trigger.

## 2. Labels

Strong, Check, Outside.

## 3. Fit items

- **Comp:** midpoint at or above $60,000.

## 4. Company list

The program checks it.

## 5. Role families

| Family | Titles and notes |
|---|---|
| **Primary:** garden leadership | Garden Director |
| **Secondary:** community programs | Program Director |
| **Tertiary:** plant care | Head of Plant Care |
| **Opportunistic** | Arborist |
| **Deprioritized** | everything else |

---

## 6. Settings (read by the program)

```toml
engagement_mode = "contract_ok"
ambiguous_core_exclusion = "Check"

[title_filter]
include = ["garden", "gardens", "horticulture", "grounds", "plant care", "arborist"]
exclude = ["intern", "coordinator", "assistant", "jr", "entry level", "seasonal"]

[location_filter]
home_state = "IL"
home_counties = ["Sangamon", "Logan"]
home_places = ["Springfield", "Chatham", "Mt. Zion", "St. Jacob"]
remote_words = ["remote", "work from home", "telecommute"]

[companies."Example Widgets"]
names = ["example widgets", "trelliswork", "ew holdings"]
fuzzy = ["example widgets", "trelliswork"]

[companies."Kettle Garden Supply"]
names = ["kettle garden supply", "kettle group", "k"]
fuzzy = ["kettle garden supply"]

[companies."Summit"]
names = ["summit, inc."]
```
'''

SOURCES = '''version = 3

[plan]
vendor = "jsearch"
tier = "free"
monthly_quota = 200
quota_reset = "calendar_month"
test_reserve = 8
page_cap = 1
paused = false

[window]
timezone = "America/Chicago"
days = ["Mon", "Tue", "Wed", "Thu", "Fri"]
start = "07:00"
end = "19:00"
daily_summary = "19:00"

[screening]
daily_cap = 40

[mail]
address = "you@example.com"
host = "mail.example.com"

[tracker]
workbook = ''

[alerts]
alert_on = ["Strong"]
repost_dismissed_days = 90
expire_business_days = 5

[home_area]
alert_on = ["Strong", "Check"]

[[query]]
id = "remote"
label = "Remote gardens"
text = "garden director"
remote_only = true
date_posted = "today"
runs = ["07:00", "12:00"]

[[query]]
id = "springfield"
label = "Springfield"
text = "garden manager in Springfield, IL"
remote_only = false
radius_km = 60
date_posted = "today"
runs = ["07:00", "12:00"]
alert_on = ["Strong", "Check"]

[[query]]
id = "referral"
label = "Referral companies"
text = "garden manager Examplia OR \\"Placeholder Parks\\" OR Madeupco"
remote_only = false
date_posted = "today"
runs = ["07:00"]
alert_on = ["Strong", "Check"]
fallback = "rotate"

[[referral]]
company = "Examplia"
in_referral_query = true
names = ["Examplia", "Examplia Systems"]
domains = ["examplia.example"]
contact = "Pat Example; Sam Sample"
contact_role = "friend; recruiter"
alert_on = ["Strong", "Check"]

[[referral]]
company = "Placeholder Parks"
in_referral_query = true
names = ["Placeholder Parks", "Placeholder"]
domains = []
contact = "Lee Placeholder"
contact_role = "neighbor"
alert_on = ["Strong"]

[[referral]]
company = "Madeupco"
in_referral_query = true
names = []
domains = ["madeupco.example"]
contact = "Kim Fictional"
contact_role = "manager"
alert_on = ["Strong", "Check"]
'''

DESCRIPTION = """About the role
You will lead the garden team and set the planting calendar.
Requirements
- 10+ years of garden management experience is required.
- Up to 10% travel.
This is a fully remote position within the United States.
Base salary range: $70,000 - $85,000.
Benefits
We offer medical, dental, vision, 401(k) match, paid time off and parental leave.
Equal opportunity
Acme Gardens is an equal opportunity employer. All qualified applicants will receive
consideration without regard to race, color, religion, sex, or protected veteran status.
"""


def item(job_id="job-1", company="Acme Gardens, Inc.", title="Director, Garden Programs",
         city=None, state=None, remote=True, description=DESCRIPTION, **extra):
    """One result in JSearch's documented shape."""
    data = {
        "job_id": job_id, "employer_name": company, "job_title": title,
        "job_city": city, "job_state": state, "job_country": "US",
        "job_is_remote": remote, "job_employment_type": "FULLTIME",
        "job_apply_link": f"https://boards.example.com/jobs/{job_id}?utm_source=g",
        "apply_options": [
            {"publisher": "Example Careers", "is_direct": True,
             "apply_link": f"https://careers.example.com/{job_id}"}],
        "job_min_salary": 70000, "job_max_salary": 85000, "job_salary_period": "YEAR",
        "job_publisher": "Example Board", "job_description": description,
        "job_posted_at_timestamp": int(MORNING.timestamp()) - 3600,
    }
    data.update(extra)
    return data


def posting(*args, **kwargs):
    return parse_item(item(*args, **kwargs))


def response(*items, cursor="next-page"):
    return {"status": "OK", "data": {"jobs": list(items), "cursor": cursor}}


PIPELINE_HEADER = ["Company", "Role", "Date Applied", "Status", "Notes", "Posting URL",
                   "Location"]


def write_tracker(path: Path, rows: list[dict], sheet: str = "Pipeline") -> Path:
    """A made-up tracker. The Pipeline sheet is deliberately not first, so reading by
    position would fail."""
    book = openpyxl.Workbook()
    book.active.title = "Contacts"
    book.active.append(["Name"])
    ws = book.create_sheet(sheet)
    ws.append(PIPELINE_HEADER)
    for row in rows:
        ws.append([row.get(column) for column in PIPELINE_HEADER])
    book.save(path)
    return path


def write_watch_book(path: Path, rows: list[tuple]) -> Path:
    book = openpyxl.Workbook()
    ws = book.active
    ws.title = "Watch"
    ws.append(["Watch ID", "Dismiss", "Note", "State"])
    for row in rows:
        ws.append(list(row))
    book.save(path)
    return path


def lose_column(path: Path, sheet: str, column: str) -> Path:
    """Rename one header, so the reader finds that column missing."""
    book = openpyxl.load_workbook(path)
    header = next(cell for cell in book[sheet][1] if cell.value == column)
    header.value = "Renamed"
    book.save(path)
    return path


def _change_part(path: Path, part: str, change) -> Path:
    """Rewrite one file inside the workbook's zip."""
    with zipfile.ZipFile(path) as book:
        parts = {name: book.read(name) for name in book.namelist()}
    parts[part] = change(parts[part])
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as book:
        for name, data in parts.items():
            book.writestr(name, data)
    return path


def damage_sheet(path: Path, sheet: str) -> Path:
    """Break the sheet's last row. The workbook still opens and its first rows still
    read; the ParseError comes only when the reader gets that far."""
    def change(data):
        before, _, after = data.rpartition(b"</row>")
        assert b"</row>" in before, "needs a good row before the damaged one"
        return before + b"</damaged>" + after

    number = openpyxl.load_workbook(path).sheetnames.index(sheet) + 1
    return _change_part(path, f"xl/worksheets/sheet{number}.xml", change)


def damage_opening(path: Path) -> Path:
    """Cut the workbook's sheet list in half. The zip is sound, so openpyxl starts on
    it and fails partway through opening."""
    return _change_part(path, "xl/workbook.xml", lambda data: data[:len(data) // 2])


class TempCase(unittest.TestCase):
    """A private folder holding a rulebook and a sources file."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.rulebook_path = self.tmp / "rulebook.md"
        self.sources_path = self.tmp / "sources.toml"
        self.rulebook_path.write_text(RULEBOOK, encoding="utf-8")
        self.sources_path.write_text(SOURCES, encoding="utf-8")

    def load(self):
        return (config.load_sources(self.sources_path),
                config.load_rulebook(self.rulebook_path))

    def edit(self, path: Path, old: str, new: str):
        text = path.read_text(encoding="utf-8")
        assert old in text, old
        path.write_text(text.replace(old, new, 1), encoding="utf-8")
