"""Reference labels, your review of every reference Outside, and your rulings.

The adjudicated reference for a posting is, in order: your ruling on a later
disagreement, else your override at the reference review, else the reference
label itself. Labels are composed in code exactly as a real screen's would be.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .. import avoid
from ..config import Rulebook
from ..screen import labels, request
from ..util import atomic_write_text, one_line

LABELS = ("Strong", "Check", "Outside")
DECISIONS = ("agree", "override")


@dataclass
class Loaded:
    labels: dict = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)


BATCH_PATTERN = "reference_labels_batch_*.json"


def load_labels(folder: Path, rulebook: Rulebook, known_ids) -> Loaded:
    """Read the label files. A duplicate ID is excluded from both copies: neither is
    silently preferred."""
    out = Loaded()
    schema = request.schema(rulebook)
    seen: dict[str, list[tuple[str, dict]]] = {}
    for path in sorted(Path(folder).glob(BATCH_PATTERN)):
        out.files.append(path.name)
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            given = body["labels"]
            if not isinstance(given, dict):
                raise TypeError("labels is not an object")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            out.problems.append(f"{path.name}: unreadable ({type(exc).__name__}: {exc})")
            continue
        for test_id, data in given.items():
            seen.setdefault(test_id, []).append((path.name, data))
    known = set(known_ids)
    for test_id, copies in sorted(seen.items()):
        if test_id not in known:
            out.problems.append(f"{test_id}: not a test ID in the test set ({copies[0][0]})")
        elif len(copies) > 1:
            out.problems.append(f"{test_id}: in {len(copies)} files "
                                f"({', '.join(c[0] for c in copies)}); excluded until one remains")
        else:
            given_label = copies[0][1]
            problems = request.validate(given_label, schema, test_id)
            if problems:
                out.problems.append(f"{test_id}: {copies[0][0]}: "
                                    + one_line("; ".join(problems[:3]), 220))
            else:
                out.labels[test_id] = given_label
    out.missing = sorted(known - set(seen))
    return out


def compose_entry(entry: dict, data: dict, rulebook: Rulebook) -> dict:
    """Compose the label as the watch does for a real screen."""
    row = entry["row"]
    job = request.build(row, entry["apply_link"], rulebook)
    hits = avoid.listed(row["company"], rulebook.companies)
    return labels.compose(data, job.quote_source, rulebook, hits)


class Adjudication:
    """`adjudication.json`: {"reviews": {id: {decision, label, note}},
    "rulings": {id: {label, note}}}. `calibrate adjudicate` writes it."""

    def __init__(self, path: Path, reviews: dict | None = None, rulings: dict | None = None):
        self.path = Path(path)
        self.reviews = reviews or {}
        self.rulings = rulings or {}

    @classmethod
    def load(cls, path: Path) -> "Adjudication":
        try:
            body = json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls(path)
        return cls(path, body.get("reviews", {}), body.get("rulings", {}))

    def save(self) -> None:
        atomic_write_text(self.path, json.dumps(
            {"reviews": self.reviews, "rulings": self.rulings}, ensure_ascii=False, indent=1))

    def set_review(self, test_id: str, decision: str, label: str = "", note: str = ""):
        if decision not in DECISIONS:
            raise ValueError(f"decision must be one of {DECISIONS}")
        if label and label not in LABELS:
            raise ValueError(f"label must be one of {LABELS}")
        self.reviews[test_id] = {"decision": decision, "label": label, "note": note}

    def set_ruling(self, test_id: str, label: str, note: str = ""):
        if label not in LABELS:
            raise ValueError(f"label must be one of {LABELS}")
        self.rulings[test_id] = {"label": label, "note": note}

    def review_pending(self, reference_labels: dict) -> list[str]:
        """Reference Outsides without a usable decision."""
        pending = []
        for test_id, label in sorted(reference_labels.items()):
            if label != "Outside":
                continue
            review = self.reviews.get(test_id) or {}
            decision = review.get("decision")
            if decision == "agree" or (decision == "override" and review.get("label")):
                continue
            pending.append(test_id)
        return pending

    def label_for(self, test_id: str, reference_label: str) -> str:
        ruling = self.rulings.get(test_id)
        if ruling and ruling.get("label"):
            return ruling["label"]
        review = self.reviews.get(test_id) or {}
        if review.get("decision") == "override" and review.get("label"):
            return review["label"]
        return reference_label


def review_text(entries: list[dict], reference_data: dict, composed: dict,
                adj: Adjudication) -> str:
    """One section per reference Outside: the quote and the reason, for you to mark
    agree or override."""
    lines = ["# Reference Outsides for review", "",
             "Each posting below was labeled Outside by the reference labeler. Agree "
             "with each, or override it with Strong or Check: "
             "`calibrate adjudicate --review Txxx --decision agree|override [--label ...]`.",
             ""]
    shown = 0
    for entry in entries:
        test_id = entry["test_id"]
        got = composed.get(test_id)
        if not got or got["label"] != "Outside":
            continue
        shown += 1
        row = entry["row"]
        lines += [f"## {test_id}: {row['title']} ({row['company']})", ""]
        link = entry.get("apply_link")
        if link:
            lines += [f"- Link (for you to open; the watch never fetches it): {link}"]
        for item in got["exclusions"]:
            verified = {True: "found in the posting", False: "NOT found in the posting",
                        None: "n/a"}[item.get("verified")]
            lines += [f"- **{item['item']}**: {one_line(item['reason'])}",
                      f"  - quote ({verified}): {one_line(item['quote'])}"]
        for reason in got["company_reasons"]:
            lines.append(f"- **Company list**: {one_line(reason)}")
        current = adj.reviews.get(test_id) or {}
        lines += [f"- Current decision: {current.get('decision') or 'none yet'}", ""]
    if not shown:
        lines.append("No reference Outsides.")
    return "\n".join(lines) + "\n"
