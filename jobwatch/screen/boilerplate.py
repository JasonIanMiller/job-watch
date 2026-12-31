"""Strip EEO, affirmative action, VEVRAA, E-Verify, pay-transparency, and
benefits blurbs before screening. Works sentence by sentence so a
description with no line breaks isn't emptied, and keeps any sentence that could
carry a requirement, pay, travel, location, or engagement term. The full text is
still what the quote check and the posting file use.
"""

from __future__ import annotations

import re

_LEGAL = re.compile(
    r"equal[\s-]+(employment[\s-]+)?opportunity|affirmative[\s-]+action|without regard (to|of)"
    r"|protected veteran|\bvevraa\b|\be-?verify\b|pay transparency (nondiscrimination|policy)"
    r"|discharge or in any other manner discriminate|reasonable accommodations?"
    r"|qualified applicants will (be )?receive|arrest (and|or) conviction records?"
    r"|fair chance (ordinance|act)|sexual orientation,? gender identity", re.IGNORECASE)

_BENEFIT_TERMS = [re.compile(p, re.IGNORECASE) for p in (
    r"\bmedical\b", r"\bdental\b", r"\bvision (insurance|coverage|plan)|, vision\b",
    r"401\s*\(?k\)?", r"paid time off|\bPTO\b", r"parental leave", r"life insurance",
    r"wellness", r"tuition", r"\bHSA\b|\bFSA\b", r"disability insurance",
    r"paid holidays", r"health insurance|health benefits", r"employee stock|\bESPP\b")]

_KEEP_LEGAL = re.compile(r"\$\s?\d|\bclearance\b|\btravel\b|years of|\d+\s?%", re.IGNORECASE)
_KEEP_BENEFITS = re.compile(
    r"\$\s?\d|\bclearance\b|\bcitizen|\btravel\b|\bremote\b|\bhybrid\b|on-?site|in[ -]office"
    r"|years of|\brequired\b|\bmust\b|\bcontract|\b1099\b|\bW-?2\b|\bC2C\b|per hour|hourly"
    r"|\bsalary\b|base pay|P&L|\bbudget\b|\bnot (eligible|offered|provided)|\bno benefits\b",
    re.IGNORECASE)

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")


def benefits_mentioned(text: str) -> bool:
    return any(term.search(text or "") for term in _BENEFIT_TERMS) or \
        bool(re.search(r"\bbenefits package\b|\bcomprehensive benefits\b", text or "",
                       re.IGNORECASE))


def _is_boilerplate(sentence: str) -> bool:
    if _LEGAL.search(sentence):
        return not _KEEP_LEGAL.search(sentence)
    if sum(1 for term in _BENEFIT_TERMS if term.search(sentence)) >= 2:
        return not _KEEP_BENEFITS.search(sentence)
    return False


def strip(text: str) -> str:
    kept_lines = []
    for line in str(text or "").replace("\r\n", "\n").split("\n"):
        if not line.strip():
            kept_lines.append("")
            continue
        sentences = _SENTENCE_END.split(line)
        kept = [s for s in sentences if not _is_boilerplate(s)]
        if kept:
            kept_lines.append(" ".join(kept) if len(kept) < len(sentences) else line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept_lines)).strip()
