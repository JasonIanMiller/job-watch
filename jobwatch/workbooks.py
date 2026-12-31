"""Read the tracker and the Watch workbook, always from a temp copy.

Nothing here writes a workbook. openpyxl is only ever used read-only on a copy.
"""

from __future__ import annotations

import contextlib
import difflib
import io
import re
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import openpyxl

from . import normalize as norm

PIPELINE_SHEET = "Pipeline"
WATCH_SHEET = "Watch"
_TOKEN_RE = re.compile(r"\bWatch:\s*W0*(\d+)\b", re.IGNORECASE)
_NEAR = 0.85


class WorkbookReadError(Exception):
    pass


@contextmanager
def _sheet_copy(source: Path, sheet: str, temp_dir: Path):
    """Yield the named sheet's rows from a private copy of the workbook."""
    temp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp_dir) as folder:
        copy = Path(folder) / "copy.xlsx"
        try:
            shutil.copyfile(source, copy)
        except OSError as exc:
            raise WorkbookReadError(f"cannot copy {source.name}: {exc}") from exc
        try:
            # From memory: openpyxl keeps a file open when it fails partway through
            # opening it, and then the copy can't be deleted.
            book = openpyxl.load_workbook(io.BytesIO(copy.read_bytes()), read_only=True,
                                          data_only=True)
        except Exception as exc:
            raise WorkbookReadError(f"cannot open {source.name}: {type(exc).__name__}") from exc
        try:
            # By name, never by position or the active tab.
            names = [n for n in book.sheetnames if n.strip().lower() == sheet.lower()]
            if not names:
                raise WorkbookReadError(f"{source.name} has no sheet named '{sheet}'")
            rows = book[names[0]].iter_rows(values_only=True)
            try:
                yield rows          # read only as asked for, so damage shows up here
            except WorkbookReadError:
                raise
            except Exception as exc:
                raise WorkbookReadError(
                    f"cannot read {source.name}: {type(exc).__name__}") from exc
            finally:
                rows.close()        # even when only half read
        finally:
            with contextlib.suppress(Exception):
                book.close()


def _records(rows, required: tuple[str, ...], where: str):
    header = next(rows, None) or ()
    columns = {" ".join(str(v).split()).lower(): i
               for i, v in enumerate(header) if v is not None and str(v).strip()}
    missing = [name for name in required if name.lower() not in columns]
    if missing:
        raise WorkbookReadError(f"{where}: missing column(s) {missing}")

    for number, row in enumerate(rows, start=2):
        record = {}
        for name, index in columns.items():
            value = row[index] if index < len(row) else None
            record[name] = "" if value is None else str(value).strip()
        if any(record.values()):
            yield number, record


@dataclass(frozen=True)
class PipelineRow:
    number: int
    company: str
    role: str
    status: str
    notes: str
    url: str


def read_pipeline(path: Path | None, temp_dir: Path) -> list[PipelineRow]:
    """The tracker's Pipeline sheet; no rows when you have no tracker."""
    if path is None:
        return []
    path = Path(path)
    with _sheet_copy(path, PIPELINE_SHEET, Path(temp_dir)) as rows:
        return [PipelineRow(number=n, company=r.get("company", ""), role=r.get("role", ""),
                            status=r.get("status", ""), notes=r.get("notes", ""),
                            url=r.get("posting url", ""))
                for n, r in _records(rows, ("Company", "Role", "Notes", "Posting URL"),
                                     "Pipeline")]


@dataclass(frozen=True)
class Decision:
    watch_id: str
    dismiss: str
    note: str


def read_decisions(path: Path, temp_dir: Path) -> list[Decision] | None:
    """Watch ID, Dismiss, and Note per row; None when the workbook isn't built."""
    path = Path(path)
    if not path.exists():
        return None
    with _sheet_copy(path, WATCH_SHEET, Path(temp_dir)) as rows:
        return [Decision(r["watch id"].upper(), r["dismiss"], r["note"])
                for _, r in _records(rows, ("Watch ID", "Dismiss", "Note"), "Watch")
                if r["watch id"]]


@dataclass(frozen=True)
class MatchResult:
    kind: str           # "watch_id" | "url" | "company_role" | "near"
    row: int

    @property
    def linked(self) -> bool:
        return self.kind != "near"


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def _near(company: str, role: str, row_company: str, row_role: str) -> bool:
    if not (company and role and row_company and row_role):
        return False
    company_close = company == row_company or _ratio(company, row_company) >= _NEAR \
        or norm.contains_phrase(company, row_company) \
        or norm.contains_phrase(row_company, company)
    if not company_close:
        return False
    return _ratio(role, row_role) >= 0.75 or norm.contains_phrase(role, row_role) \
        or norm.contains_phrase(row_role, role)


def match_pipeline(rows: list[PipelineRow], watch_id: str, urls: list[str],
                   company: str, role: str) -> MatchResult | None:
    """First rule that hits wins: Watch token, Posting URL, Company + Role.
    A near match is reported but never linked."""
    number = int(watch_id[1:])
    for row in rows:
        if any(int(found) == number for found in _TOKEN_RE.findall(row.notes)):
            return MatchResult("watch_id", row.number)
    keys = {k for k in (norm.url_key(u) for u in urls) if k}
    for row in rows:
        if row.url and norm.url_key(row.url) in keys:
            return MatchResult("url", row.number)
    company_key, role_key = norm.company_key(company), norm.title_key(role)
    for row in rows:
        if company_key and role_key and norm.company_key(row.company) == company_key \
                and norm.title_key(row.role) == role_key:
            return MatchResult("company_role", row.number)
    for row in rows:
        if _near(company_key, role_key, norm.company_key(row.company),
                 norm.title_key(row.role)):
            return MatchResult("near", row.number)
    return None
