"""Export the test set to batches of 20 for whoever makes the reference labels.

`plan` builds the files in memory and writes nothing; `write` runs only on --yes.
The label files that come back (`reference_labels_batch_NN.json`) are never touched
here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .. import normalize as norm
from ..config import Rulebook
from ..screen import boilerplate, request
from ..util import atomic_write_text

BATCH_SIZE = 20
TODO = "TODO"


@dataclass(frozen=True)
class ExportFile:
    path: Path
    text: str


def batches(entries: list[dict], size: int = BATCH_SIZE) -> list[list[dict]]:
    return [entries[i:i + size] for i in range(0, len(entries), size)]


def render_posting(entry: dict, rulebook: Rulebook) -> str:
    """The whole posting as the screener would see it, boilerplate kept. No Watch
    ID, query, or referral information."""
    row = entry["row"]
    description = row["description"] or ""
    header = [
        f"Company: {row['company']}",
        f"Title: {row['title']}",
        f"Location: {request.location_line(row)}",
        f"Arrangement: {'Remote' if row['is_remote'] else 'Not marked remote'}",
        f"Employment type: {row['employment_type'] or 'Not stated'}",
        "Pay as posted: " + request.pay_as_posted(row["salary_min"], row["salary_max"],
                                                  row["salary_period"]),
        f"Apply link host: {norm.url_host(entry['apply_link']) or 'none'}",
    ]
    facts = [
        "Home area per the rulebook's place list: "
        + ("yes" if row["home_area"] else "no"),
        "Benefits mentioned anywhere in the posting: "
        + ("yes" if boilerplate.benefits_mentioned(description) else "no"),
    ]
    return "\n".join([
        f"## {entry['test_id']}: {row['title']}", "", *header, "", "Posting text:",
        "~~~~text", description or "(no description)", "~~~~", "",
        "Facts computed by the watch (not part of the posting):", *facts, ""])


def skeleton(spec: dict):
    """An unfilled value for a schema: enums and numbers become placeholders that
    fail validation, so a template left as it is can't be taken for a label."""
    kind = spec.get("type")
    kinds = kind if isinstance(kind, list) else [kind]
    if "enum" in spec:
        return TODO
    if "object" in kinds:
        return {k: skeleton(v) for k, v in spec["properties"].items()}
    if "array" in kinds:
        return []
    if "boolean" in kinds:
        return False
    if "number" in kinds:
        return None
    return ""


def template(batch: list[dict], rulebook: Rulebook, number: int) -> dict:
    schema = request.schema(rulebook)
    return {
        "batch": number,
        "rulebook": rulebook.stamp,
        "instructions": (
            "Label each posting exactly as the screener would, from the rulebook's "
            "sections 1-5. Replace every TODO. Every result that is not Pass, and every "
            "flag, quotes the triggering line character for character from the posting. "
            f"Save as reference_labels_batch_{number:02d}.json in this "
            'folder, in this shape: {"labels": {"T001": {...}}}.'),
        "labels": {e["test_id"]: skeleton(schema) for e in batch},
    }


def plan(entries: list[dict], dest: Path, rulebook: Rulebook,
         size: int = BATCH_SIZE) -> list[ExportFile]:
    files = []
    for number, batch in enumerate(batches(entries, size), start=1):
        first, last = batch[0]["test_id"], batch[-1]["test_id"]
        text = "\n".join([
            f"# Calibration postings, batch {number:02d} ({first} to {last})", "",
            f"Rulebook {rulebook.stamp}. Label each posting from the rulebook's sections "
            f"1-5 and write reference_labels_batch_{number:02d}.json (see "
            f"labels_template_batch_{number:02d}.json).", "",
            *(render_posting(e, rulebook) for e in batch)])
        files.append(ExportFile(Path(dest) / f"postings_batch_{number:02d}.md", text))
        files.append(ExportFile(
            Path(dest) / f"labels_template_batch_{number:02d}.json",
            json.dumps(template(batch, rulebook, number), ensure_ascii=False, indent=1)))
    return files


def write(files: list[ExportFile]) -> None:
    for item in files:
        atomic_write_text(item.path, item.text)
