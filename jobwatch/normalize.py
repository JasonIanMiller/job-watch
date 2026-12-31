"""Normalization for merging, referral names, tracker matching, and URLs."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit

_LEGAL_SUFFIXES = frozenset(
    "inc incorporated llc llp lp pllc ltd limited corp corporation co company plc gmbh "
    "ag ab sa nv".split())
_TITLE_ABBREVIATIONS = {"sr": "senior", "snr": "senior", "jr": "junior", "mgr": "manager",
                        "dir": "director", "svp": "senior vice president",
                        "vp": "vice president"}
_TRACKING_PARAMS = frozenset(
    "gclid fbclid msclkid mc_cid mc_eid ref referrer referer source src trk trackingid "
    "campaign cmpid sid iis iisn jr_id".split())

US_STATES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca",
    "colorado": "co", "connecticut": "ct", "delaware": "de", "district of columbia": "dc",
    "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id", "illinois": "il",
    "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la",
    "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi",
    "minnesota": "mn", "mississippi": "ms", "missouri": "mo", "montana": "mt",
    "nebraska": "ne", "nevada": "nv", "new hampshire": "nh", "new jersey": "nj",
    "new mexico": "nm", "new york": "ny", "north carolina": "nc", "north dakota": "nd",
    "ohio": "oh", "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa",
    "rhode island": "ri", "south carolina": "sc", "south dakota": "sd", "tennessee": "tn",
    "texas": "tx", "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa",
    "west virginia": "wv", "wisconsin": "wi", "wyoming": "wy",
}


def fold(text: object) -> str:
    """Lowercase, accent-free, single-spaced."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(plain.casefold().split())


def words(text: object) -> str:
    """Folded text with punctuation turned into spaces. '&' reads as 'and'."""
    folded = fold(text).replace("&", " and ").replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[^\w]+", " ", folded).split())


def company_key(name: object) -> str:
    # "L.L.C." and "S.A." collapse to one token before punctuation splits them.
    collapsed = re.sub(r"\b(?:[A-Za-z]\.){2,}", lambda m: m.group(0).replace(".", ""),
                       str(name or ""))
    tokens = words(collapsed).split()
    # "020 Sample Systems, Inc.": a zero-padded legal-entity code from a hiring system.
    if len(tokens) > 1 and re.fullmatch(r"0\d+", tokens[0]):
        tokens.pop(0)
    while len(tokens) > 1 and tokens[-1] in _LEGAL_SUFFIXES | {"and"}:
        tokens.pop()
    return " ".join(tokens)


def title_key(title: object) -> str:
    return " ".join(_TITLE_ABBREVIATIONS.get(token, token) for token in words(title).split())


def state_code(state: object) -> str:
    value = words(state)
    return US_STATES.get(value, value)


def place_key(place: object) -> str:
    tokens = words(place).split()
    return " ".join({"mt": "mount", "st": "saint", "ft": "fort"}.get(t, t) for t in tokens)


def location_key(city: object, state: object, location_text: object,
                 is_remote: bool | None) -> str:
    if is_remote:
        return "remote"
    if city or state:
        return f"{place_key(city)}|{state_code(state)}"
    text = place_key(location_text)
    if text in ("anywhere", "remote", "united states remote"):
        return "remote"
    return text


def url_key(url: object) -> str:
    """Comparable form of a posting link: no scheme, 'www.', fragment, tracking
    parameters, or trailing slash. Job-identifying parameters stay."""
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text.lstrip("/")
    parts = urlsplit(text)
    host = (parts.hostname or "").removeprefix("www.")
    path = parts.path.rstrip("/")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS]
    suffix = "?" + urlencode(sorted(query)) if query else ""
    return f"{host}{path}{suffix}"


def url_host(url: object) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text.lstrip("/")
    try:
        return (urlsplit(text).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def host_in_domain(host: str, domain: str) -> bool:
    return bool(host) and (host == domain or host.endswith("." + domain))


def contains_phrase(haystack_words: str, phrase: str) -> bool:
    """Whole-word match; both sides already passed through `words`."""
    return bool(phrase) and f" {phrase} " in f" {haystack_words} "
