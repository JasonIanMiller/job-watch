"""Load and validate the sources file and the rulebook.

Both are read at every run. A setting the code doesn't know is an error, so a
misspelled one can't be ignored without a word.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from . import normalize as norm
from .avoid import norm_company
from .util import use_zone

LABELS = ("Strong", "Check", "Outside")
DATE_POSTED = ("all", "today", "3days", "week", "month")
QUOTA_RESETS = ("unconfirmed", "calendar_month", "subscription_month")
ENGAGEMENT_MODES = ("contract_ok", "direct_hire_only")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# A full model ID, never an alias: aliases move to the latest model.
MODEL_ID_RE = re.compile(r"^claude-(haiku|sonnet|opus)-\d+(-\d+)?(-\d{8})?$")
DEFAULT_IMAP_PORT = 993
DEFAULT_SCREEN_TIMEOUT_S = 180
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class ConfigError(Exception):
    """A config file is missing or invalid: no paid calls."""


@dataclass(frozen=True)
class Plan:
    vendor: str
    tier: str
    monthly_quota: int
    quota_reset: str
    test_reserve: int
    page_cap: int
    paused: bool
    quota_reset_day: int | None = None
    quota_reset_time: str | None = None   # HH:MM, window timezone; else the vendor header


@dataclass(frozen=True)
class Window:
    timezone: str                 # '' only in the runner's fallback: the PC's own time
    days: tuple[str, ...]
    start: str
    end: str
    daily_summary: str

    @property
    def tz(self) -> dt.tzinfo:
        return ZoneInfo(self.timezone) if self.timezone \
            else dt.datetime.now().astimezone().tzinfo


@dataclass(frozen=True)
class Screening:
    daily_cap: int
    model: str | None = None
    effort: str | None = None
    timeout_s: int = DEFAULT_SCREEN_TIMEOUT_S
    reject_scraper_copies: bool = False   # see detect.scraper_copy


@dataclass(frozen=True)
class Alerts:
    """`alert_on`: the labels that alert. A query, the home area, or a referral can add
    more."""
    alert_on: tuple[str, ...]
    repost_dismissed_days: int
    expire_business_days: int


@dataclass(frozen=True)
class Mail:
    """The mailbox that gets the notices. Its password is in Credential Manager."""
    address: str
    host: str
    port: int = DEFAULT_IMAP_PORT


@dataclass(frozen=True)
class Query:
    id: str
    label: str
    text: str
    remote_only: bool
    date_posted: str
    runs: tuple[str, ...]
    alert_on: tuple[str, ...] = ()
    radius_km: int | None = None
    fallback: str | None = None
    use_fallback: bool = False


@dataclass(frozen=True)
class Referral:
    company: str
    names: tuple[str, ...]
    domains: tuple[str, ...]
    contacts: tuple[str, ...]
    contact_roles: tuple[str, ...]
    marks: tuple[str, ...]
    alert_on: tuple[str, ...]
    in_referral_query: bool


@dataclass(frozen=True)
class Sources:
    version: int
    sha256: str
    plan: Plan
    window: Window
    screening: Screening
    mail: Mail
    tracker: Path | None          # your job tracker workbook; None when you have none
    alerts: Alerts
    queries: tuple[Query, ...]
    referrals: tuple[Referral, ...]
    home_area_alert_on: tuple[str, ...]

    @property
    def short_hash(self) -> str:
        return self.sha256[:8]


@dataclass(frozen=True)
class Rulebook:
    version: str
    sha256: str
    screener_text: str            # sections 1-5, verbatim
    engagement_mode: str
    ambiguous_core_exclusion: str
    title_include: tuple[str, ...]
    title_exclude: tuple[str, ...]
    remote_words: tuple[str, ...]
    home_state: str
    home_counties: tuple[str, ...]
    home_places: tuple[str, ...]
    companies: dict = field(default_factory=dict)
    families: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def short_hash(self) -> str:
        return self.sha256[:8]

    @property
    def stamp(self) -> str:
        """What every screen, posting file, feed row, and alert records."""
        return f"v{self.version} {self.short_hash}"


def _require(table: dict, key: str, kind: type, where: str):
    if key not in table:
        raise ConfigError(f"{where}: missing key '{key}'")
    value = table[key]
    wrong_bool = kind is int and isinstance(value, bool)
    if not isinstance(value, kind) or wrong_bool:
        raise ConfigError(f"{where}: '{key}' must be {kind.__name__}")
    return value


def _known(table: dict, keys: tuple[str, ...], where: str) -> None:
    unknown = sorted(set(table) - set(keys))
    if unknown:
        raise ConfigError(f"{where}: unknown setting '{unknown[0]}'; the settings are "
                          + ", ".join(keys))


def _strings(value, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{where}: expected a list of strings")
    return tuple(value)


def _labels(value, where: str) -> tuple[str, ...]:
    labels = _strings(value, where)
    bad = [v for v in labels if v not in LABELS]
    if bad:
        raise ConfigError(f"{where}: unknown label(s) {bad}; use {list(LABELS)}")
    return labels


def _time(value: str, where: str) -> str:
    if not isinstance(value, str) or not _TIME_RE.match(value):
        raise ConfigError(f"{where}: '{value}' is not an HH:MM time")
    return value


def _split_people(value) -> tuple[str, ...]:
    return tuple(part.strip() for part in str(value or "").split(";") if part.strip())


def _read_bytes(path: Path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc


def load_sources(path: Path) -> Sources:
    raw = _read_bytes(path)
    try:
        data = tomllib.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    try:
        sources = _build_sources(data, hashlib.sha256(raw).hexdigest())
    except ConfigError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ConfigError(f"{path}: {type(exc).__name__}: {exc}") from exc
    use_zone(sources.window.tz)
    return sources


def _mail(table: dict) -> Mail:
    _known(table, ("address", "host", "port"), "[mail]")
    address = _require(table, "address", str, "[mail]").strip()
    host = _require(table, "host", str, "[mail]").strip()
    port = table.get("port", DEFAULT_IMAP_PORT)
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", address):
        raise ConfigError(f"[mail]: address '{address}' is not an email address")
    if not host or re.search(r"[\s/:]", host):
        raise ConfigError(f"[mail]: host '{host}' is not a server name, such as "
                          "mail.example.com")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ConfigError("[mail]: port must be a port number, usually 993")
    return Mail(address, host, port)


def _tracker(table: dict) -> Path | None:
    """Blank or missing: you have no tracker, so there's nothing to check."""
    if not isinstance(table, dict):
        raise ConfigError("[tracker] must be a table with the setting workbook")
    _known(table, ("workbook",), "[tracker]")
    text = table.get("workbook", "")
    if not isinstance(text, str):
        raise ConfigError("[tracker]: workbook must be a path in quotes")
    if not text.strip():
        return None
    path = Path(text.strip())
    if not path.is_absolute():
        raise ConfigError(f"[tracker]: workbook must be a full path, not '{text}'")
    return path


def _build_sources(data: dict, digest: str) -> Sources:
    _known(data, ("version", "plan", "window", "screening", "mail", "tracker", "alerts",
                  "query", "referral", "home_area"), "sources file")
    version = _require(data, "version", int, "sources file")

    p = _require(data, "plan", dict, "sources file")
    _known(p, ("vendor", "tier", "monthly_quota", "quota_reset", "quota_reset_day",
               "quota_reset_time", "test_reserve", "page_cap", "paused"), "[plan]")
    plan = Plan(
        vendor=_require(p, "vendor", str, "[plan]"),
        tier=_require(p, "tier", str, "[plan]"),
        monthly_quota=_require(p, "monthly_quota", int, "[plan]"),
        quota_reset=_require(p, "quota_reset", str, "[plan]"),
        test_reserve=_require(p, "test_reserve", int, "[plan]"),
        page_cap=_require(p, "page_cap", int, "[plan]"),
        paused=_require(p, "paused", bool, "[plan]"),
        quota_reset_day=p.get("quota_reset_day"),
        quota_reset_time=(_time(p["quota_reset_time"], "[plan].quota_reset_time")
                          if "quota_reset_time" in p else None),
    )
    if plan.quota_reset not in QUOTA_RESETS:
        raise ConfigError(f"[plan]: quota_reset must be one of {list(QUOTA_RESETS)}")
    if plan.page_cap < 1 or plan.monthly_quota < 1 or plan.test_reserve < 0:
        raise ConfigError("[plan]: page_cap and monthly_quota must be positive, "
                          "test_reserve not negative")
    day = plan.quota_reset_day
    if day is not None and (not isinstance(day, int) or not 1 <= day <= 31):
        raise ConfigError("[plan]: quota_reset_day must be a day of the month, 1-31")

    w = _require(data, "window", dict, "sources file")
    _known(w, ("timezone", "days", "start", "end", "daily_summary"), "[window]")
    days = _strings(_require(w, "days", list, "[window]"), "[window].days")
    if not days or any(d not in WEEKDAYS for d in days):
        raise ConfigError(f"[window]: days must come from {list(WEEKDAYS)}")
    window = Window(
        timezone=_require(w, "timezone", str, "[window]"),
        days=days,
        start=_time(_require(w, "start", str, "[window]"), "[window].start"),
        end=_time(_require(w, "end", str, "[window]"), "[window].end"),
        daily_summary=_time(_require(w, "daily_summary", str, "[window]"),
                            "[window].daily_summary"),
    )
    if window.start >= window.end:
        raise ConfigError("[window]: start must be before end")
    try:
        ZoneInfo(window.timezone)
    except Exception as exc:
        raise ConfigError(f"[window]: unknown timezone '{window.timezone}'. Use a name such "
                          "as America/Chicago. If the name is right, install tzdata (see "
                          "requirements.txt)") from exc

    s = _require(data, "screening", dict, "sources file")
    _known(s, ("daily_cap", "model", "effort", "timeout_s", "reject_scraper_copies"),
           "[screening]")
    screening = Screening(
        daily_cap=_require(s, "daily_cap", int, "[screening]"),
        model=s.get("model"),
        effort=s.get("effort"),
        timeout_s=s.get("timeout_s", DEFAULT_SCREEN_TIMEOUT_S),
        reject_scraper_copies=s.get("reject_scraper_copies", False),
    )
    if not isinstance(screening.reject_scraper_copies, bool):
        raise ConfigError("[screening]: reject_scraper_copies must be true or false")
    if screening.model is not None and not MODEL_ID_RE.match(str(screening.model)):
        raise ConfigError("[screening]: model must be a full model ID such as "
                          "claude-haiku-5-5, never an alias")
    if screening.effort is not None and screening.effort not in EFFORTS:
        raise ConfigError(f"[screening]: effort must be one of {list(EFFORTS)}")
    if not isinstance(screening.timeout_s, int) or screening.timeout_s < 1:
        raise ConfigError("[screening]: timeout_s must be a positive whole number")

    mail = _mail(_require(data, "mail", dict, "sources file"))
    tracker = _tracker(data.get("tracker", {}))

    a = _require(data, "alerts", dict, "sources file")
    _known(a, ("alert_on", "repost_dismissed_days", "expire_business_days"), "[alerts]")
    alerts = Alerts(
        alert_on=_labels(_require(a, "alert_on", list, "[alerts]"), "[alerts].alert_on"),
        repost_dismissed_days=_require(a, "repost_dismissed_days", int, "[alerts]"),
        expire_business_days=_require(a, "expire_business_days", int, "[alerts]"),
    )

    queries = []
    for index, q in enumerate(_require(data, "query", list, "sources file"), 1):
        where = f"[[query]] #{index}"
        _known(q, ("id", "label", "text", "remote_only", "radius_km", "date_posted",
                   "runs", "alert_on", "fallback", "use_fallback"), where)
        query = Query(
            id=_require(q, "id", str, where),
            label=_require(q, "label", str, where),
            text=_require(q, "text", str, where),
            remote_only=_require(q, "remote_only", bool, where),
            date_posted=_require(q, "date_posted", str, where),
            runs=tuple(_time(t, where + ".runs")
                       for t in _require(q, "runs", list, where)),
            alert_on=_labels(q.get("alert_on", []), where + ".alert_on"),
            radius_km=q.get("radius_km"),
            fallback=q.get("fallback"),
            use_fallback=bool(q.get("use_fallback", False)),
        )
        if query.date_posted not in DATE_POSTED:
            raise ConfigError(f"{where}: date_posted must be one of {list(DATE_POSTED)}")
        if query.fallback not in (None, "rotate"):
            raise ConfigError(f"{where}: the only fallback is 'rotate'")
        queries.append(query)
    ids = [q.id for q in queries]
    if len(ids) != len(set(ids)):
        raise ConfigError("[[query]]: ids must be unique")

    referrals = []
    for index, r in enumerate(data.get("referral", []), 1):
        where = f"[[referral]] #{index}"
        _known(r, ("company", "names", "domains", "contact", "contact_role", "marks",
                   "alert_on", "in_referral_query"), where)
        referrals.append(Referral(
            company=_require(r, "company", str, where),
            names=_strings(r.get("names", []), where + ".names"),
            domains=tuple(d.strip().lower() for d in
                          _strings(r.get("domains", []), where + ".domains")),
            contacts=_split_people(_require(r, "contact", str, where)),
            contact_roles=_split_people(r.get("contact_role", "")),
            marks=_split_people(r.get("marks", "")),
            alert_on=_labels(r.get("alert_on", []), where + ".alert_on"),
            in_referral_query=_require(r, "in_referral_query", bool, where),
        ))

    home = data.get("home_area", {})
    if not isinstance(home, dict):
        raise ConfigError("[home_area] must be a table with the setting alert_on")
    _known(home, ("alert_on",), "[home_area]")
    return Sources(
        version=version, sha256=digest, plan=plan, window=window,
        screening=screening, mail=mail, tracker=tracker, alerts=alerts,
        queries=tuple(queries), referrals=tuple(referrals),
        home_area_alert_on=_labels(home.get("alert_on", []), "[home_area].alert_on"),
    )


_SECTION_RE = re.compile(r"^## (\d+)\.", re.MULTILINE)
_VERSION_RE = re.compile(r"^\*\*Version:\*\*\s*([0-9][\w.]*)", re.MULTILINE)
_TOML_BLOCK_RE = re.compile(r"^```toml[ \t]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
_FAMILY_RE = re.compile(r"^\|\s*\*\*([A-Za-z][A-Za-z -]*?)(?::\*\*|\*\*\s*\|)", re.MULTILINE)


def _companies(raw: dict, where: str) -> dict:
    """The company list. An empty table is fine: you have no list. An entry that could
    never match is an error, because it would look like a working check."""
    companies = {}
    for entry, body in raw.items():
        at = f"{where}: [companies.\"{entry}\"]"
        if not isinstance(body, dict):
            raise ConfigError(f"{at} is not a table")
        _known(body, ("names", "fuzzy"), at)
        found = {key: [v.strip().lower() for v in _strings(body.get(key, []), f"{at}.{key}")
                       if v.strip()] for key in ("names", "fuzzy")}
        if not (found["names"] or found["fuzzy"]):
            raise ConfigError(f"{at} lists no names")
        never = [v for v in found["names"] + found["fuzzy"] if not norm_company(v)]
        if never:
            raise ConfigError(f"{at}: '{never[0]}' would never match a company")
        companies[entry] = found
    return companies


def _home_state(state: str, places: tuple[str, ...], where: str) -> str:
    """Blank when you have no home area; otherwise a US state."""
    if not state.strip():
        if places:
            raise ConfigError(f"{where}: home_places and home_counties need a home_state")
        return ""
    if norm.state_code(state) not in norm.US_STATES.values():
        raise ConfigError(f"{where}: home_state '{state}' is not a US state")
    return state


def load_rulebook(path: Path) -> Rulebook:
    raw = _read_bytes(path)
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    version = _VERSION_RE.search(text)
    if not version:
        raise ConfigError("rulebook: no '**Version:**' line")
    starts = {int(m.group(1)): m.start() for m in _SECTION_RE.finditer(text)}
    missing = [n for n in range(1, 7) if n not in starts]
    if missing:
        raise ConfigError(f"rulebook: missing section heading(s) {missing}")
    if not starts[1] < starts[5] < starts[6]:
        raise ConfigError("rulebook: sections 1-6 are out of order")

    screener_text = text[starts[1]:starts[6]].rstrip()
    screener_text = re.sub(r"\n-{3,}$", "", screener_text).rstrip()

    block = _TOML_BLOCK_RE.search(text, starts[6])
    if not block:
        raise ConfigError("rulebook: section 6 has no ```toml block")
    try:
        settings = tomllib.loads(block.group(1))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"rulebook section 6: {exc}") from exc

    where = "rulebook section 6"
    _known(settings, ("engagement_mode", "ambiguous_core_exclusion", "title_filter",
                      "location_filter", "companies"), where)
    mode = _require(settings, "engagement_mode", str, where)
    ambiguous = _require(settings, "ambiguous_core_exclusion", str, where)
    if mode not in ENGAGEMENT_MODES:
        raise ConfigError(f"{where}: engagement_mode must be one of {list(ENGAGEMENT_MODES)}")
    if ambiguous not in LABELS:
        raise ConfigError(f"{where}: ambiguous_core_exclusion must be one of {list(LABELS)}")
    title = _require(settings, "title_filter", dict, where)
    _known(title, ("include", "exclude"), f"{where}: [title_filter]")
    location = _require(settings, "location_filter", dict, where)
    _known(location, ("home_state", "home_counties", "home_places", "remote_words"),
           f"{where}: [location_filter]")
    counties = _strings(location.get("home_counties", []), "location_filter.home_counties")
    places = _strings(_require(location, "home_places", list, where),
                      "location_filter.home_places")
    companies = _companies(_require(settings, "companies", dict, where), where)

    warnings = []
    section5 = text[starts[5]:starts[6]]
    families = tuple(dict.fromkeys(m.strip() for m in _FAMILY_RE.findall(section5)))
    if "Deprioritized" not in families:
        warnings.append("rulebook section 5: family table not recognized; "
                        "the family field is free text")
        families = ()

    return Rulebook(
        version=version.group(1),
        sha256=hashlib.sha256(raw).hexdigest(),
        screener_text=screener_text,
        engagement_mode=mode,
        ambiguous_core_exclusion=ambiguous,
        title_include=_strings(_require(title, "include", list, where), "title_filter.include"),
        title_exclude=_strings(title.get("exclude", []), "title_filter.exclude"),
        remote_words=_strings(location.get("remote_words", []), "location_filter.remote_words"),
        home_state=_home_state(_require(location, "home_state", str, where),
                               counties + places, where),
        home_counties=counties,
        home_places=places,
        companies=companies,
        families=families,
        warnings=tuple(warnings),
    )
