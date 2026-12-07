"""Drop rules and flags. Every drop carries a reason code and a human-readable detail.

Rules run in the order of ``DropReason``; the first one that fires wins, so a
rouble-paid on-site job is logged as ``rub_payment``, not ``not_remote``.
Sanctions rules (``rub_payment``, ``ru_entity``) run before anything subjective.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from radar.config import FilterConfig
from radar.models import DropReason, Employment, Flag, Lead
from radar.text import find_keywords, keyword_pattern

log = logging.getLogger(__name__)

_DOMAIN = re.compile(r"(?<![\w@.-])(?:[\w-]+\.)*[\w-]+(?P<tld>\.[a-zа-я]{2,})(?![\w-])", re.I)
_EMAIL_DOMAIN = re.compile(r"@(?P<domain>(?:[\w-]+\.)+[a-zа-я]{2,})", re.I)
# Text right before a marker that negates it. "кроме РБ/РФ" and "except Belarus and
# Russia" negate every item of a short list joined by "/", "and", "or", "и", "или";
# commas do not continue the list ("Кроме того, ООО ..." means "moreover").
# A bare "no" negates only the word right after it.
_NEGATION = re.compile(
    r"(?<!\w)(?:"
    r"(?:кроме|за\s+исключением|не\s+из|except|excluding|not\s+from)\W*"
    r"(?:[\w-]+\s*(?:/|&|\band\b|\bor\b|\bи\b|\bили\b)\s*){0,3}"
    r"|(?:не\s+рассматриваем|no)\W*"
    r")$",
    re.I,
)
_NEGATION_WINDOW = 40


def dedupe_key(lead: Lead) -> str:
    """Cross-source identity: the same job posted on two boards has the same key."""

    def norm(s: str | None) -> str:
        return re.sub(r"\W+", " ", (s or "").lower()).strip()

    return f"{norm(lead.company)}|{norm(lead.title)}"


def _eur(amount: float) -> str:
    return f"{amount:.2f}".rstrip("0").rstrip(".")


def _text(lead: Lead) -> str:
    return "\n".join(p for p in (lead.title, lead.company or "", lead.raw_text) if p)


def _first_unnegated(text: str, markers: list[str]) -> str | None:
    """First marker found in ``text`` that is not preceded by 'except'/'кроме' etc."""
    for marker in markers:
        for m in keyword_pattern(marker).finditer(text):
            if not _NEGATION.search(text[max(0, m.start() - _NEGATION_WINDOW) : m.start()]):
                return marker
    return None


@dataclass
class FilterState:
    """Identities already seen: in earlier runs (from the store) and in this run."""

    seen_ids: set[str] = field(default_factory=set)
    seen_keys: set[str] = field(default_factory=set)
    run_ids: dict[str, str] = field(default_factory=dict)
    run_keys: dict[str, str] = field(default_factory=dict)


Rule = Callable[[Lead], str | None]


class LeadFilter:
    def __init__(
        self,
        cfg: FilterConfig,
        *,
        strong_stack: list[str] | None = None,
        state: FilterState | None = None,
    ) -> None:
        self.cfg = cfg
        self.state = state or FilterState()
        self._strong = {entry.split("|")[0].strip() for entry in strong_stack or []}
        self._rules: list[tuple[DropReason, Rule]] = [
            (DropReason.DUPLICATE, self._duplicate),
            (DropReason.RUB_PAYMENT, self._rub_payment),
            (DropReason.RU_ENTITY, self._ru_entity),
            (DropReason.NOT_REMOTE, self._not_remote),
            (DropReason.FULL_TIME_ONLY, self._full_time_only),
            (DropReason.OFF_TOPIC, self._off_topic),
            (DropReason.BELOW_FLOOR, self._below_floor),
        ]

    # --- drop rules: return a detail string to drop, None to keep -----------

    def _duplicate(self, lead: Lead) -> str | None:
        key = dedupe_key(lead)
        if lead.id in self.state.seen_ids or (lead.company and key in self.state.seen_keys):
            return "already seen in an earlier run"
        if lead.id in self.state.run_ids:
            return f"same URL as in {self.state.run_ids[lead.id]}"
        if lead.company and key in self.state.run_keys:
            return f"same company and title as in {self.state.run_keys[key]}"
        self.state.run_ids[lead.id] = lead.source
        if lead.company:
            self.state.run_keys[key] = lead.source
        return None

    def _rub_payment(self, lead: Lead) -> str | None:
        if lead.currency == "RUB":
            return "rate quoted in RUB"
        marker = _first_unnegated(_text(lead), self.cfg.rub_markers)
        return f"marker {marker!r}" if marker else None

    def _ru_entity(self, lead: Lead) -> str | None:
        domains: list[str] = []
        if lead.url:
            # hostname, not netloc: "example.ru:8443" must still end with ".ru"
            domains.append(urlsplit(lead.url).hostname or "")
        text = _text(lead)
        domains += [m.group(0).lower() for m in _DOMAIN.finditer(text)]
        domains += [m.group("domain").lower() for m in _EMAIL_DOMAIN.finditer(text)]
        for domain in domains:
            if any(domain.endswith(tld) for tld in self.cfg.ru_domains):
                return f"domain {domain}"
        marker = _first_unnegated(text, self.cfg.ru_entity_markers)
        return f"marker {marker!r}" if marker else None

    def _not_remote(self, lead: Lead) -> str | None:
        if lead.remote is False:
            return "on-site or hybrid"
        if self.cfg.allowed_regions and lead.location_restrictions:
            allowed = [
                r for r in lead.location_restrictions if find_keywords(r, self.cfg.allowed_regions)
            ]
            if not allowed:
                return f"remote only from {', '.join(lead.location_restrictions)}"
        return None

    def _full_time_only(self, lead: Lead) -> str | None:
        if set(lead.employment) == {Employment.FULL_TIME} and not self._part_time_hint(lead):
            return "full-time, no part-time or contract option"
        return None

    def _off_topic(self, lead: Lead) -> str | None:
        if find_keywords(lead.title, self.cfg.topic_title_keywords):
            return None
        if find_keywords(_text(lead), self.cfg.ai_training_keywords):
            return None
        strong = [s for s in lead.stack if s in self._strong]
        if len(strong) >= self.cfg.topic_text_min_strong_hits:
            return None
        return f"title {lead.title!r} is not DevOps/SRE/platform/infra"

    def _below_floor(self, lead: Lead) -> str | None:
        best = lead.eur_per_hour_max
        floor = self.cfg.floor_eur_per_hour
        if best is not None and best < floor:
            # Two decimals at most: 34.99 must not print as "35 €/h, floor 35 €/h".
            return f"≈ {_eur(best)} €/h at best, floor {_eur(floor)} €/h"
        return None

    # --- flags ----------------------------------------------------------------

    def _part_time_hint(self, lead: Lead) -> bool:
        return bool(find_keywords(_text(lead), self.cfg.part_time_hint_markers))

    def flags(self, lead: Lead) -> dict[Flag, str]:
        text = _text(lead)
        found: dict[Flag, str] = {}
        if telco := find_keywords(f"{lead.company or ''}\n{text}", self.cfg.telco_markers):
            found[Flag.TELCO_CONFLICT] = ", ".join(telco[:3])
        if oncall := find_keywords(text, self.cfg.oncall_markers):
            found[Flag.ONCALL_24_7] = oncall[0]
        if find_keywords(text, self.cfg.crypto_markers):
            unclear = find_keywords(
                f"{lead.company or ''}\n{text}", self.cfg.crypto_unclear_markers
            )
            if not lead.company:
                found[Flag.CRYPTO_UNCLEAR_ENTITY] = "crypto project without a named company"
            elif unclear:
                found[Flag.CRYPTO_UNCLEAR_ENTITY] = f"crypto project, {unclear[0]!r}"
        employment = set(lead.employment)
        if Employment.FULL_TIME in employment and (
            employment - {Employment.FULL_TIME} or self._part_time_hint(lead)
        ):
            found[Flag.FULL_TIME_MAYBE_PT] = "full-time, but part-time/contract is mentioned"
        return found

    # --- entry point ------------------------------------------------------------

    def recheck(self, lead: Lead) -> Lead:
        """Run the drop rules again, except ``duplicate``, after fields were filled in."""
        flags = self.flags(lead)
        update: dict[str, object] = {
            "flags": list(flags),
            "flag_details": {f.value: d for f, d in flags.items()},
        }
        for reason, rule in self._rules:
            if reason is DropReason.DUPLICATE:
                continue
            detail = rule(lead)
            if detail is not None:
                update |= {"drop_reason": reason, "drop_detail": f"{detail} (LLM extraction)"}
                break
        return lead.model_copy(update=update)

    def apply(self, lead: Lead) -> Lead:
        flags = self.flags(lead)
        update: dict[str, object] = {
            "flags": list(flags),
            "flag_details": {f.value: d for f, d in flags.items()},
        }
        for reason, rule in self._rules:
            detail = rule(lead)
            if detail is not None:
                update |= {"drop_reason": reason, "drop_detail": detail}
                if reason in (DropReason.RUB_PAYMENT, DropReason.RU_ENTITY):
                    log.info(
                        "sanctions drop %s: %s [%s] %s",
                        reason.value,
                        lead.short_id,
                        lead.source,
                        detail,
                    )
                break
        return lead.model_copy(update=update)
