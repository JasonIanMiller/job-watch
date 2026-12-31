"""Coverage check: at least 2 postings per rule. Gaps are reported, never filled:
nothing here adds or invents a posting.

Every category is derived from the reference label and the posting.
"""

from __future__ import annotations

from dataclasses import dataclass, field

MIN_PER_RULE = 2

CATEGORIES = {
    "comp": "Comp",
    "travel": "Travel",
    "location": "Location",
    "engagement_check": "Engagement: Check",
    "engagement_outside": "Engagement: Outside",
    "ic_title": "Individual contributor title",
    "senior_level": "Director or above, and Level isn't Pass",
    "tertiary_family": "Tertiary family",
    "family_cap": "Deprioritized family (cap at Check)",
    "known_gap": "Known gap",
    "known_gap_check": "Known gap: Check",
    "referral": "Referral company",
    "home_area": "Home area",
}


def tags(entry: dict, data: dict) -> set[str]:
    """The rules this posting exercises, from its label and its own metadata."""
    found = set()
    for key in ("comp", "travel", "location"):
        if data[key]["result"] != "Pass":
            found.add(key)
    engagement = data["engagement"]["result"]
    if engagement == "Check":
        found.add("engagement_check")
    elif engagement == "Outside":
        found.add("engagement_outside")
    if data["level_class"] == "IC":
        found.add("ic_title")
    if data["level_class"] == "Director and above" and data["level"]["result"] != "Pass":
        found.add("senior_level")
    family = str(data["family"]["family"]).strip().casefold()
    if family.startswith("tertiary"):
        found.add("tertiary_family")
    if family.startswith("deprioritized"):
        found.add("family_cap")
    gaps = [g for g in data["known_gaps"] if g["result"] != "Pass"]
    if gaps:
        found.add("known_gap")
    if any(g["result"] == "Check" for g in gaps):
        found.add("known_gap_check")
    if entry.get("referrals"):
        found.add("referral")
    if entry["row"].get("home_area"):
        found.add("home_area")
    return found


@dataclass
class Report:
    counts: dict = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)


def check(tag_map: dict[str, set]) -> Report:
    counts = {cat: sum(cat in found for found in tag_map.values()) for cat in CATEGORIES}
    return Report(counts=counts,
                  gaps=[cat for cat, n in counts.items() if n < MIN_PER_RULE])
