"""Compose the label in code: the fit label, then the company list, then the family cap."""

from __future__ import annotations

import re

from ..config import Rulebook

SEVERITY = {"Pass": 0, "Strong": 0, "Check": 1, "Outside": 2}
LABEL_OF = ("Strong", "Check", "Outside")
_FIT_ITEMS = (("level", "Level"), ("comp", "Comp"), ("travel", "Travel"),
              ("location", "Location"), ("engagement", "Engagement"))

_QUOTES = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"', "«": '"', "»": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-",
    "―": "-", "−": "-",
})
_BULLETS = "•·▪●◦*-"


def normalize_quote(text: str) -> str:
    return " ".join(str(text or "").translate(_QUOTES).split())


def quote_found(quote: str, source_norm: str) -> bool:
    """Verbatim after normalizing whitespace, curly quotes, and dashes. The first
    letter alone may differ in case."""
    wanted = normalize_quote(quote)
    if len(wanted) < 3:
        return False
    if wanted in source_norm:
        return True
    # A copied bullet glyph or wrapping quotation marks are not part of the line.
    trimmed = wanted.lstrip(_BULLETS + " ")
    if len(trimmed) >= 2 and trimmed[0] == trimmed[-1] == '"':
        trimmed = trimmed[1:-1].strip()
    if len(trimmed) < 3:
        return False
    if trimmed in source_norm:
        return True
    if not trimmed[0].isalpha():
        return False
    # A fragment copied from mid-sentence gets capitalized. That match must start a
    # word, so "Able to obtain" can't be found inside "unable to obtain".
    other = trimmed[0].swapcase() + trimmed[1:]
    return re.search(r"(?<!\w)" + re.escape(other), source_norm) is not None


def compose(data: dict, quote_source: str, rulebook: Rulebook,
            company_hits: list[dict]) -> dict:
    """fit label → company list → family cap."""
    source = normalize_quote(quote_source)
    errors: list[str] = []
    items: list[dict] = []
    flags: list[dict] = []
    exclusions: list[dict] = []

    def verify(name: str, quote: str) -> bool:
        if quote_found(quote, source):
            return True
        errors.append(f"quote not found: {name}" if quote.strip()
                      else f"quote missing: {name}")
        return False

    # 1 and 2: quote check, then the worst fit item.
    entries = [(label, data[key]) for key, label in _FIT_ITEMS]
    entries += [(f"Known gap: {g['gap']}", g) for g in data["known_gaps"]]
    fit = 0
    for name, entry in entries:
        result = entry["result"]
        verified = None
        note = ""
        if result != "Pass":
            verified = verify(name, entry["quote"])
            if result == "Outside" and not verified:
                result, note = "Check", "quote not verified; Outside dropped to Check"
            elif result == "Outside" and entry["requirement_type"] == "ambiguous":
                result = rulebook.ambiguous_core_exclusion
                note = "ambiguous requirement"
        elif entry["quote"].strip():      # none is required on a Pass; a given one is checked
            verified = verify(name, entry["quote"])
        item = {"item": name, "result": result, "screener_result": entry["result"],
                "requirement_type": entry["requirement_type"], "reason": entry["reason"],
                "quote": entry["quote"], "verified": verified, "note": note}
        items.append(item)
        fit = max(fit, SEVERITY[result])
        if entry["result"] == "Outside":
            exclusions.append(item)

    for entry in data["not_covered"]:
        fit = max(fit, SEVERITY["Check"])
        verified = verify(f"Not covered: {entry['item']}", entry["quote"]) \
            if entry["quote"].strip() else None
        flags.append({"flag": f"Not covered by the rules: {entry['item']} - {entry['reason']}",
                      "quote": entry["quote"], "verified": verified})
    severity = fit

    # 3: the company list. A listed company is Outside.
    company_reasons = [f"{h['entry']}: {h['reason']}" for h in company_hits]
    if company_hits:
        severity = SEVERITY["Outside"]
        exclusions.append({"item": "Company list", "result": "Outside",
                           "quote": company_hits[0]["quote"],
                           "reason": "; ".join(company_reasons), "verified": None, "note": ""})

    # 4: family cap.
    family = data["family"]
    family_verified = verify("Role family", family["quote"]) if family["quote"].strip() else None
    if family["family"].strip().casefold().startswith("deprioritized"):
        severity = max(severity, SEVERITY["Check"])
        flags.append({"flag": f"Deprioritized family: {family['reason']}",
                      "quote": family["quote"], "verified": family_verified})

    for flag in data["flags"]:
        flags.append({"flag": flag["flag"], "quote": flag["quote"],
                      "verified": verify(f"flag: {flag['flag']}", flag["quote"])})
    for variant in family["variant_flags"]:
        flags.append({"flag": variant, "quote": family["quote"], "verified": family_verified})
    pay = data["pay"]
    if pay["contract_premium_flag"]:
        flags.append({"flag": "Contract rate is lower than your rules ask for",
                      "quote": "", "verified": None})

    return {
        "label": LABEL_OF[severity],
        "fit_label": LABEL_OF[fit],
        "company_list": "Flagged" if company_hits else "Proceed",
        "company_reasons": company_reasons,
        "items": items,
        "exclusions": exclusions,
        "flags": flags,
        "errors": errors,
        "family": family["family"],
        "level_class": data["level_class"],
        "annual_min": pay["annual_min"],
        "annual_max": pay["annual_max"],
        "pay_posted": re.sub(r"\s+", " ", pay["posted"]).strip() or "Not listed",
        "arrangement": data["arrangement"],
    }
