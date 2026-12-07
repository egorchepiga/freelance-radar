"""RawLead -> Lead: rate, currency, period, hours, employment, remote, location, stack.

Everything here is deterministic regex work. Structured fields from the source win
over anything parsed from free text. Conversion to €/h follows one rule set:

* hour  -> as is
* day   -> / 8
* month -> / (hours_per_week × 4.33), or / 160 without hours
* year  -> / (hours_per_week × 52), or / 2080 without hours (40 h × 52)
* fixed -> not converted; scored on its own branch
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from radar.config import Config
from radar.fx import Rates
from radar.models import Employment, Lead, RatePeriod, RawLead, lead_id
from radar.text import keyword_pattern

# --- money -----------------------------------------------------------------

_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP", "₽": "RUB"}
_CODES = (
    r"EUR|USD|GBP|CHF|PLN|RUB|USDT|USDC|euros?|dollars?"
    r"|руб(?:лей|ля|ль)?\.?|рублей|р\.|евро|долл(?:аров)?\.?"
)
_NUM = r"\d{1,3}(?:[  .,]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?"
_K = r"(?:\s?(?:k|K|к|К|тыс\.?)(?![\w]))"
_MONEY = re.compile(
    rf"""
    (?:от\s+|from\s+)?
    (?P<cur1>[€$£₽]|(?:{_CODES})(?=\s?\d))?\s*
    (?P<a>{_NUM})(?P<ka>{_K})?
    (?:\s*(?:-|–|—|to|до)\s*
        (?P<cur2>[€$£₽])?\s*(?P<b>{_NUM})(?P<kb>{_K})?)?
    \s*(?P<cur3>[€$£₽]|\b(?:{_CODES})(?![\w]))?
    """,
    re.VERBOSE | re.IGNORECASE,
)

_PERIODS: tuple[tuple[RatePeriod, re.Pattern[str]], ...] = (
    (
        RatePeriod.HOUR,
        re.compile(
            r"^\s*(?:/\s*(?:h|hr|hour|ч|час)\b|per\s+hour|an\s+hour|hourly|в\s+час|за\s+час)",
            re.I,
        ),
    ),
    (
        RatePeriod.DAY,
        re.compile(
            r"^\s*(?:/\s*(?:d|day|день)\b|per\s+day|a\s+day|daily|в\s+день|за\s+день)", re.I
        ),
    ),
    (
        RatePeriod.MONTH,
        re.compile(
            r"^\s*(?:/\s*(?:mo|month|мес)\w*|per\s+month|a\s+month|monthly|в\s+месяц|на\s+руки)",
            re.I,
        ),
    ),
    (
        RatePeriod.YEAR,
        re.compile(
            r"^\s*(?:/\s*(?:y|yr|year|год)\b|per\s+(?:year|annum)|a\s+year|annual\w*|p\.?a\.?(?!\w)|в\s+год)",
            re.I,
        ),
    ),
)
_BIG_NUMBER = re.compile(r"^\s*(?:million|billion|mln|bn|m|b|млн|млрд)(?![\w])", re.I)
_HOURLY_CONTEXT = re.compile(r"hourly\s+rate|rate\s+per\s+hour|ставка\s+в\s+час", re.I)
_FIXED_CONTEXT = re.compile(r"fixed[\s-]+(?:price|budget|fee)|budget\s*[:\-]|бюджет\s*[:\-]", re.I)


def _to_float(raw: str) -> float:
    s = raw.replace(" ", " ").strip()
    if re.fullmatch(r"\d{1,3}(?:[ .,]\d{3})+", s):
        return float(re.sub(r"[ .,]", "", s))
    s = s.replace(" ", "")
    if "," in s and "." in s:
        s = (
            s.replace(",", "")
            if s.rfind(".") > s.rfind(",")
            else s.replace(".", "").replace(",", ".")
        )
    elif "," in s:
        s = s.replace(",", ".")
    return float(s)


def _currency(token: str | None) -> str | None:
    if not token:
        return None
    t = token.strip().lower().rstrip(".")
    if t in _SYMBOLS:
        return _SYMBOLS[t]
    if t.startswith(("eur", "евро")):
        return "EUR"
    if t.startswith(("usdt", "usdc")):
        return t.upper()
    if t.startswith(("usd", "dollar", "долл")):
        return "USD"
    if t.startswith(("руб", "рубл")) or t in {"р", "rub"}:
        return "RUB"
    return t.upper()


@dataclass(frozen=True)
class Money:
    low: float
    high: float
    currency: str
    period: RatePeriod | None


def find_money(text: str) -> list[Money]:
    """All amounts with an explicit currency, with the period that follows them."""
    found: list[Money] = []
    for m in _MONEY.finditer(text):
        currency = _currency(m.group("cur1") or m.group("cur2") or m.group("cur3"))
        if currency is None:
            continue
        low = _to_float(m.group("a")) * (1000 if m.group("ka") else 1)
        high_raw = m.group("b")
        high = (
            _to_float(high_raw) * (1000 if (m.group("kb") or m.group("ka")) else 1)
            if high_raw
            else low
        )
        if high_raw and m.group("kb") and not m.group("ka") and low < 1000 <= high:
            low *= 1000  # "120-150k"
        if low <= 0:
            continue
        tail = text[m.end() : m.end() + 30]
        if _BIG_NUMBER.match(tail):
            continue  # "$170 million in funding" is not a rate
        period = next((p for p, rx in _PERIODS if rx.search(tail)), None)
        found.append(Money(min(low, high), max(low, high), currency, period))
    return found


def _guess_period(amount: float, currency: str) -> RatePeriod:
    if currency == "RUB":
        return RatePeriod.YEAR if amount >= 1_500_000 else RatePeriod.MONTH
    if amount >= 20_000:
        return RatePeriod.YEAR
    if amount >= 1_500:
        return RatePeriod.MONTH
    if amount >= 200:
        return RatePeriod.DAY
    return RatePeriod.HOUR


def hourly(amount: float, period: RatePeriod, hours_per_week: float | None) -> float | None:
    match period:
        case RatePeriod.HOUR:
            return amount
        case RatePeriod.DAY:
            return amount / 8
        case RatePeriod.MONTH:
            return amount / (hours_per_week * 4.33) if hours_per_week else amount / 160
        case RatePeriod.YEAR:
            return amount / (hours_per_week * 52) if hours_per_week else amount / 2080
        case RatePeriod.FIXED:
            return None


# --- hours, employment, remote, location ------------------------------------

_HOURS = re.compile(
    r"(?:(?P<a>\d{1,2})\s*(?:-|–|—|to|до)\s*)?(?P<b>\d{1,2})\s*\+?\s*"
    r"(?:h|hrs?|hours?|ч|час\w*)\.?\s*(?:/|per|a|в|за)\s*(?:w|wk|week|нед\w*)",
    re.I,
)

# Every alternative starts on a word boundary: "Неполный рабочий день" must not
# also read as "полный рабочий день", "образование" is not "разовая", and
# "counterpart time zone" is not part-time.
_EMPLOYMENT: tuple[tuple[Employment, re.Pattern[str]], ...] = (
    (
        Employment.PART_TIME,
        re.compile(
            r"\bpart[\s-]?time|\bfractional|(?<!\w)неполн\w*\s+(?:рабоч\w*\s+)?(?:день|занятост\w*)"
            r"|(?<!\w)частичн\w*\s+занятост\w*|(?<!\w)занятость\s*:\s*частичн",
            re.I,
        ),
    ),
    (
        Employment.CONTRACT,
        re.compile(
            r"(?<!smart[\s-])\bcontract(?:or)?s?\b(?!\s+(?:audit|develop|engineer))"
            r"|\bfreelanc|(?<!\w)фриланс|\bB2B\b|(?<!смарт[\s-])(?<!\w)контракт",
            re.I,
        ),
    ),
    (
        Employment.RETAINER,
        re.compile(r"\bretainer|(?<!\w)(?:ретейнер|ретайнер|абонентск)", re.I),
    ),
    (
        Employment.PROJECT,
        re.compile(
            r"\bproject[\s-]based|\bone[\s-]off\b|\bfixed[\s-]price"
            r"|(?<!\w)проектн\w*\s+работ|(?<!\w)разов\w+",
            re.I,
        ),
    ),
    (
        Employment.FULL_TIME,
        re.compile(
            r"\bfull[\s-]?time|\bpermanent\s+(?:role|position)"
            r"|(?<!\w)полн\w*\s+(?:рабоч\w*\s+)?(?:день|занятост\w*)|(?<!\w)занятость\s*:\s*полн",
            re.I,
        ),
    ),
)

_EMPLOYMENT_ORDER = tuple(kind for kind, _ in _EMPLOYMENT)
_PART_TIME = dict(_EMPLOYMENT)[Employment.PART_TIME]

# In a long description a bare "contract" is usually boilerplate ("employment
# contract", "smart contract audits"); there CONTRACT needs employment context.
_CONTRACT_CONTEXT = re.compile(
    r"(?<!smart[\s-])\bcontract(?:or)?s?\s+"
    r"(?:role|position|basis|engagement|work|job|gig|assignment|opportunity)s?\b"
    r"|\b\d{1,2}(?:\s*[-–]\s*\d{1,2})?\+?[\s-]*months?\s+contract\b"
    r"|\bcontract\s*[(,:–-]?\s*\d{1,2}\+?\s*months?\b"
    r"|\bcontract[\s-]to[\s-]hire\b|\bcontractors?\s+(?:welcome|preferred|only)\b"
    r"|\bopen\s+to\s+contractors?\b|\bfreelanc"
    r"|\bB2B\s+(?:contract|agreement|basis|cooperation|engagement)"
    r"|(?:\b(?:via|on|through|type|form|as)|(?<!\w)(?:по|договор\w*))\W{1,3}B2B\b"
    r"|(?<!\w)фриланс|(?<!смарт[\s-])(?<!\w)контракт",
    re.I,
)

_REMOTE_YES = re.compile(
    r"\bremote\b|work\s+from\s+anywhere|anywhere\s+in\s+the\s+world|\bWFH\b"
    r"|удал[её]нн?\w*|удаленк\w*",
    re.I,
)
_REMOTE_NO = re.compile(
    r"\bno\s+remote|\bnot\s+remote|office[\s-]only|on[\s-]?site\s+only|only\s+on[\s-]?site"
    r"|без\s+удал[её]нк\w*|только\s+(?:в\s+)?офис\w*|удал[её]нка\s+не\s+рассматрива\w*",
    re.I,
)
_ONSITE = re.compile(
    r"\bon[\s-]?site\b|\bhybrid\b|in\s+(?:the\s+)?office|гибрид\w*|в\s+офисе", re.I
)
_NO_RESTRICTION = re.compile(
    r"^\s*(?:remote|anywhere|worldwide|global(?:ly)?|world|any\s+location|"
    r"anywhere\s+in\s+the\s+world|remote\s*[,/-]?\s*(?:worldwide|anywhere|global))\s*$",
    re.I,
)
_WORLDWIDE = re.compile(r"worldwide|anywhere\s+in\s+the\s+world|work\s+from\s+anywhere", re.I)
# Abbreviations are case-sensitive so that "contact us only via the form" is not
# read as a US-only restriction.
_TEXT_RESTRICTION = re.compile(
    r"\b(?P<region>(?-i:US|USA|U\.S\.|UK|LATAM|LatAm|APAC|EU|EMEA)"
    r"|Canada|North America|India|Europe)"
    r"[\s-]only\b",
    re.I,
)


def detect_employment(text: str) -> list[Employment]:
    """Kinds named in a short, employment-specific text: a structured hint, a title, tags."""
    return [kind for kind, rx in _EMPLOYMENT if rx.search(text)]


def _detect_in_description(text: str) -> list[Employment]:
    """Like ``detect_employment``, but CONTRACT needs employment context."""
    return [
        kind
        for kind, rx in _EMPLOYMENT
        if (_CONTRACT_CONTEXT if kind is Employment.CONTRACT else rx).search(text)
    ]


def classify_employment(hint: str | None, headline: str, description: str) -> list[Employment]:
    """Employment kinds of a lead, in ``_EMPLOYMENT`` order.

    A structured hint from the source (WWR ``<type>``, JSON-LD ``employmentType``)
    is the base set; free text may only add an explicit part-time mention, never
    CONTRACT/RETAINER/PROJECT. A hint naming no known kind is ignored. Without a
    hint, ``headline`` (title and tags) is read loosely and ``description`` strictly.
    """
    found = set(detect_employment(hint.replace("_", " "))) if hint else set()
    if found:
        if _PART_TIME.search(f"{headline}\n{description}"):
            found.add(Employment.PART_TIME)
    else:
        found = {*detect_employment(headline), *_detect_in_description(description)}
    return [kind for kind in _EMPLOYMENT_ORDER if kind in found]


def detect_remote(text: str, hint: bool | None) -> bool | None:
    if _REMOTE_NO.search(text):
        return False
    if hint is True or _REMOTE_YES.search(text):
        return True
    if _ONSITE.search(text):
        return False
    return hint


def detect_restrictions(location: str | None, text: str) -> list[str]:
    restrictions: list[str] = []
    if location and not _NO_RESTRICTION.match(location) and not _WORLDWIDE.search(text):
        restrictions.append(location.strip())
    for m in _TEXT_RESTRICTION.finditer(text):
        label = f"{m.group('region')} only"
        if label.lower() not in (r.lower() for r in restrictions):
            restrictions.append(label)
    return restrictions


def detect_stack(text: str, keywords: list[str]) -> list[str]:
    """Match ``Kubernetes|K8s`` style entries; return the first alias of each hit."""
    hits: list[str] = []
    for entry in keywords:
        aliases = [a.strip() for a in entry.split("|") if a.strip()]
        if aliases and any(keyword_pattern(a).search(text) for a in aliases):
            hits.append(aliases[0])
    return hits


# --- main ------------------------------------------------------------------


def _pick_money(raw: RawLead, text: str) -> Money | None:
    if raw.salary_currency and (raw.salary_min or raw.salary_max):
        low = raw.salary_min or raw.salary_max or 0.0
        high = raw.salary_max or raw.salary_min or 0.0
        return Money(low, high, raw.salary_currency.upper(), raw.salary_period)
    candidates = find_money(text)
    if not candidates:
        return None
    with_period = [m for m in candidates if m.period is not None]
    return with_period[0] if with_period else candidates[0]


def normalize(raw: RawLead, rates: Rates, cfg: Config) -> Lead:
    text = "\n".join(p for p in (raw.title, raw.employment_hint or "", raw.text) if p)
    tags_text = " ".join(raw.tags)
    full_text = f"{text}\n{tags_text}"

    hours_match = _HOURS.search(full_text)
    hours = float(hours_match.group("b")) if hours_match else None

    money = _pick_money(raw, text)
    period: RatePeriod | None = None
    eur_mid = eur_max = fixed_eur = None
    if money is not None:
        period = money.period
        if period is None:
            if _FIXED_CONTEXT.search(text):
                period = RatePeriod.FIXED
            elif _HOURLY_CONTEXT.search(text):
                period = RatePeriod.HOUR
            else:
                period = _guess_period(money.high, money.currency)
        if period is RatePeriod.FIXED:
            fixed_eur = rates.to_eur(money.high, money.currency)
        else:
            lo_h, hi_h = hourly(money.low, period, hours), hourly(money.high, period, hours)
            lo = rates.to_eur(lo_h, money.currency) if lo_h is not None else None
            hi = rates.to_eur(hi_h, money.currency) if hi_h is not None else None
            if lo is not None and hi is not None:
                eur_mid, eur_max = round((lo + hi) / 2, 2), round(hi, 2)

    employment = classify_employment(raw.employment_hint, f"{raw.title}\n{tags_text}", raw.text)
    if period is RatePeriod.FIXED and Employment.PROJECT not in employment:
        employment = [k for k in _EMPLOYMENT_ORDER if k in {*employment, Employment.PROJECT}]

    stack_cfg = cfg.scoring.stack
    stack = detect_stack(full_text, [*stack_cfg.strong, *stack_cfg.medium, *stack_cfg.weak])

    return Lead(
        id=lead_id(raw.url, company=raw.company, title=raw.title, source=raw.source),
        source=raw.source,
        title=raw.title,
        company=raw.company,
        url=raw.url,
        posted_at=raw.posted_at,
        rate_min=money.low if money else None,
        rate_max=money.high if money else None,
        currency=money.currency if money else None,
        rate_period=period,
        hours_per_week=hours,
        eur_per_hour=eur_mid,
        eur_per_hour_max=eur_max,
        fixed_eur=round(fixed_eur, 2) if fixed_eur is not None else None,
        employment=employment,
        remote=detect_remote(f"{raw.location or ''}\n{full_text}", raw.remote_hint),
        location_restrictions=detect_restrictions(raw.location, text),
        stack=stack,
        verified=raw.verified,
        raw_text=raw.text,
    )
