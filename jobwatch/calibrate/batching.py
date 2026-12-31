"""The 1-vs-5 postings per call comparison: one call screens five
postings, each in its own block with its ID, and answers with one entry each."""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Rulebook
from ..screen import request


@dataclass(frozen=True)
class BatchRequest:
    system: str
    user: str
    schema: dict
    item_schema: dict
    ids: tuple[str, ...]
    quote_sources: dict


def _item_schema(rulebook: Rulebook) -> dict:
    single = request.schema(rulebook)
    return {"type": "object",
            "properties": {"id": {"type": "string"}, **single["properties"]},
            "required": ["id", *single["required"]], "additionalProperties": False}


def build(entries: list[dict], rulebook: Rulebook) -> BatchRequest:
    item_schema = _item_schema(rulebook)
    blocks, sources, ids = [], {}, []
    for entry in entries:
        test_id = entry["test_id"]
        job = request.build(entry["row"], entry["apply_link"], rulebook)
        text = job.user.replace("<posting>", f'<posting id="{test_id}">', 1).replace(
            "Facts computed by the watch (not part of the posting):",
            f"Facts computed by the watch for {test_id} (not part of the posting):", 1)
        blocks.append(text)
        sources[test_id] = job.quote_source
        ids.append(test_id)
    system = request.system_prompt(rulebook)
    system = system.replace("You screen one job posting", f"You screen {len(ids)} job postings",
                            1).replace(
        "structured result.",
        "structured result: one entry in `results` for every posting block, in order, "
        "each carrying that posting's `id` exactly as given. Screen each posting on its "
        "own; nothing in one posting bears on another.", 1)
    schema = {"type": "object",
              "properties": {"results": {"type": "array", "items": item_schema}},
              "required": ["results"], "additionalProperties": False}
    return BatchRequest(system=system, user="\n".join(blocks), schema=schema,
                        item_schema=item_schema, ids=tuple(ids), quote_sources=sources)


def check(data, job: BatchRequest) -> list[str]:
    """Problems with a batched answer; [] when it is usable."""
    problems = request.validate(data, job.schema)
    if problems:
        return problems[:3]
    got = [entry["id"] for entry in data["results"]]
    if got != list(job.ids):
        return [f"results ids {got} are not the posting ids {list(job.ids)} in order"]
    return []


def split(data: dict) -> dict[str, dict]:
    return {entry["id"]: {k: v for k, v in entry.items() if k != "id"}
            for entry in data["results"]}
