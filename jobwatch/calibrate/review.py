"""Review file for disagreements (Stage 1 and 2): every one goes to you, and your
rulings update the adjudicated reference."""

from __future__ import annotations

from ..util import one_line
from . import analysis


def disagreements(records: list[dict], adjudicated: dict, compose, stage: int) -> dict:
    """{test_id: {setup: [(run, label)]}} for every call whose label differs from the
    adjudicated one."""
    found: dict[str, dict] = {}
    for rec in analysis._finals(records):
        if rec["stage"] != stage or not rec["ok"]:
            continue
        for test_id, data in rec["results"].items():
            if test_id not in adjudicated:
                continue
            label = compose(test_id, data)["label"]
            if label != adjudicated[test_id]:
                found.setdefault(test_id, {}).setdefault(rec["setup"], []).append(
                    (rec["run"], label))
    return found


def text(stage: int, found: dict, adjudicated: dict, entries_by_id: dict, compose,
         records: list[dict]) -> str:
    lines = [f"# Stage {stage} disagreements", "",
             "For each posting, give a ruling with `calibrate adjudicate --test-id Txxx --label "
             "Strong|Check|Outside` (or edit `rulings` in adjudication.json). A ruling "
             "updates the adjudicated reference for every setup; then recompute.", ""]
    if not found:
        return "\n".join(lines + ["No disagreements."]) + "\n"
    finals = {(r["stage"], r["setup"], r["run"], i): r
              for r in analysis._finals(records) for i in r["ids"]}
    for test_id in sorted(found):
        entry = entries_by_id[test_id]
        row = entry["row"]
        lines += [f"## {test_id}: {row['title']} ({row['company']})", "",
                  f"- Adjudicated label: **{adjudicated[test_id]}**"]
        for setup, calls in sorted(found[test_id].items()):
            labels = ", ".join(f"run {run}: {label}" for run, label in sorted(calls))
            lines.append(f"- {setup}: {labels}")
        setup = sorted(found[test_id])[0]
        run = sorted(found[test_id][setup])[0][0]
        rec = finals.get((stage, setup, run, test_id))
        if rec:
            composed = compose(test_id, rec["results"][test_id])
            lines.append(f"- Example ({setup}, run {run}), items not Pass:")
            for item in composed["items"]:
                if item["result"] != "Pass":
                    lines.append(f"  - {item['item']}: {item['result']}: "
                                 f"{one_line(item['reason'], 200)} | quote: "
                                 f"{one_line(item['quote'], 200)}"
                                 + ("" if item["verified"] is not False
                                    else " (NOT in the posting)"))
            for reason in composed["company_reasons"]:
                lines.append(f"  - Company list: {one_line(reason, 200)}")
        lines.append("")
    return "\n".join(lines) + "\n"
