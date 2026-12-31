"""Your company list: the rulebook's [companies] table.

Only the posting's company name is compared. A mention in the posting's text never
counts: "we work with ..." says nothing about who is hiring.
"""

from __future__ import annotations

import difflib
import re

_FUZZY_THRESHOLD = 0.90
_FUZZY_FIRST_TOKEN_THRESHOLD = 0.80


def _norm_text(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def norm_company(name: str) -> str:
    """Lowercase, without punctuation or an ending such as "Inc."."""
    text = _norm_text(name)
    text = re.sub(r"[^\w\s.&-]", " ", text)
    text = re.sub(
        r"\b(inc|incorporated|llc|ltd|limited|corp|corporation|co|company|plc|gmbh)\.?$",
        "", text,
    ).strip()
    return re.sub(r"\s+", " ", text)


def _without_endings(name: str) -> str:
    """norm_company drops one ending; "Acme Co., Inc." has two."""
    while (shorter := norm_company(name)) != name:
        name = shorter
    return name


def _word_pattern(variant: str) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)" + re.escape(variant) + r"(?!\w)", re.IGNORECASE)


def _fuzzy_match(variant: str, candidate: str) -> bool:
    if variant[0] != candidate[0]:
        return False
    if difflib.SequenceMatcher(None, variant, candidate).ratio() < _FUZZY_THRESHOLD:
        return False
    if " " in variant and " " in candidate:
        first_v, first_c = variant.split()[0], candidate.split()[0]
        if difflib.SequenceMatcher(None, first_v, first_c).ratio() \
                < _FUZZY_FIRST_TOKEN_THRESHOLD:
            return False
    return True


def _matches(company_norm: str, variant: str, allow_fuzzy: bool) -> bool:
    """_name_matches, for the company name as it is and without a leading number code.
    Some pages put one before the name ("020 Summit, Inc."). Two or more digits and a
    space are dropped if a letter is left after them. The name as given still counts, so
    "84 Lanterns, Inc." matches "84 Lanterns"."""
    uncoded = re.sub(r"^\d{2,}\s+(?=.*[^\W\d_])", "", company_norm)
    return any(_name_matches(name, variant, allow_fuzzy)
               for name in dict.fromkeys((company_norm, uncoded)))


def _name_matches(company_norm: str, variant: str, allow_fuzzy: bool) -> bool:
    if not company_norm or not variant:
        return False
    # The same name, whatever its case, punctuation, or ending.
    if norm_company(variant) == company_norm:
        return True
    if len(variant) == 1:
        return variant in company_norm.split()
    # A name listed with an ending ("Summit, Inc.") matches that whole name only, with
    # any ending or none, so it never catches a longer name ("Summit Dental"). Only the
    # added "inc" is dropped here, so the listed name keeps its own ending.
    full, bare = norm_company(f"{variant} inc"), _without_endings(variant)
    if bare and bare != full:
        company = _without_endings(company_norm)
        return company == bare or bool(
            allow_fuzzy and company and _fuzzy_match(bare, company))
    if _word_pattern(variant).search(company_norm):
        return True
    if not allow_fuzzy:
        return False
    tokens = company_norm.split()
    candidates = [company_norm] + tokens
    candidates += [" ".join(pair) for pair in zip(tokens, tokens[1:])]
    return any(_fuzzy_match(variant, cand) for cand in candidates if cand)


def listed(company: str, companies: dict) -> list[dict]:
    """One hit per entry that matches: {"entry", "reason", "quote"}."""
    company_norm = norm_company(company)
    hits = []
    for entry, variants in companies.items():
        for variant in dict.fromkeys(variants["names"] + variants["fuzzy"]):
            if _matches(company_norm, variant, allow_fuzzy=variant in variants["fuzzy"]):
                hits.append({"entry": entry, "quote": company,
                             "reason": f"company name matches '{variant}'"})
                break
    return hits
