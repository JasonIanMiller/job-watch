"""Helpers for test_workbook.ps1: write a made-up feed, or read decisions.

    wbtest_helper.py feed <path> empty|first|second|extra
    wbtest_helper.py read <workbook> <temp folder>
    wbtest_helper.py header <path>          (an empty feed, only if none exists)
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from jobwatch import outputs, workbooks  # noqa: E402
from jobwatch.util import atomic_write_bytes  # noqa: E402


def row(number: int, company: str, state: str = "Open") -> dict:
    values = {name: "" for name in outputs.FEED_COLUMNS}
    values.update({"Watch ID": f"W{number:04d}", "State": state, "Label": "Strong",
                   "Company": company, "Title": "Garden Manager (SAMPLE)",
                   "Pay as posted": "$70,000 - $85,000 per year",
                   "First seen": "2026-12-02 07:00 CST"})
    return values


def feed(path: Path, stage: str) -> None:
    rows = [row(3, "Sample Cove"), row(2, "Sample Birch"), row(1, "Sample Delta")]
    if stage == "empty":
        rows = []
    if stage in ("second", "extra"):
        rows = [row(4, "Sample Aspen"), rows[0], row(2, "Sample Birch", "Dismissed"), rows[2]]
    data = outputs.feed_bytes(rows)
    if stage == "extra":
        lines = data.decode("utf-8-sig").splitlines()
        lines = [lines[0] + ",Added Later"] + [line + ",new" for line in lines[1:]]
        data = ("\r\n".join(lines) + "\r\n").encode("utf-8-sig")
    atomic_write_bytes(path, data)


def main(argv: list[str]) -> int:
    if argv[0] == "feed":
        feed(Path(argv[1]), argv[2])
    elif argv[0] == "header":
        if not Path(argv[1]).exists():
            atomic_write_bytes(Path(argv[1]), outputs.feed_bytes([]))
    else:
        found = workbooks.read_decisions(Path(argv[1]), Path(argv[2]) / "tmp")
        print(" ".join(f"{d.watch_id}={d.dismiss}" for d in found))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
