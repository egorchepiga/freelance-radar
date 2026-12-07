"""Configuration: one YAML file for behaviour, environment variables for secrets.

Secrets (Telegram token, chat id, API keys) are never read from YAML in production;
``RADAR_*`` environment variables override the matching YAML values so the same
config file can live in a ConfigMap while secrets come from a Kubernetes Secret.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HttpConfig(_Strict):
    user_agent: str = "freelance-radar/0.2 (+https://github.com/your-account/freelance-radar)"
    min_interval_s: float = Field(default=2.0, ge=2.0)
    timeout_s: float = 20.0
    retries: int = Field(default=2, ge=0, le=5)
    respect_robots: bool = True


# --- sources ---------------------------------------------------------------


class _Source(_Strict):
    name: str
    enabled: bool = True


class RemoteOKSource(_Source):
    type: Literal["remoteok"]
    url: str = "https://remoteok.com/api?tag=devops"


class RssSource(_Source):
    """We Work Remotely and any other RSS feed with ``Company: Title`` items."""

    type: Literal["wwr"]
    url: str


class Web3CareerSource(_Source):
    type: Literal["web3career"]
    url: str = "https://web3.career/devops+remote-jobs"


class CryptoJobsListSource(_Source):
    type: Literal["cryptojobslist"]
    url: str = "https://api.cryptojobslist.com/jobs.rss"


class HabrSource(_Source):
    type: Literal["habr"]
    url: str = "https://career.habr.com/vacancies/rss?q=devops&remote=true&type=all"


class TelegramWebSource(_Source):
    type: Literal["telegram_web"]
    channel: str
    require_hashtag: str | None = "#вакансия"


class GmailSource(_Source):
    """Platform alert e-mails over IMAP, read-only (``EXAMINE``, ``BODY.PEEK``).

    Credentials come from the environment only: ``RADAR_IMAP_USER`` and
    ``RADAR_IMAP_PASSWORD`` (a Google app password; needs 2-step verification).
    """

    type: Literal["gmail"]
    host: str = "imap.gmail.com"
    port: int = 993
    user: str | None = None
    password: SecretStr | None = None
    # Gmail label exposed as an IMAP folder; every message in it is a lead.
    label: str | None = "Freelance/Leads"
    # Alert senders searched in All Mail (Gmail ``from:`` syntax, domain or address).
    senders: list[str] = Field(default_factory=list)
    max_messages: int = Field(default=200, ge=1, le=2000)
    timeout_s: float = 30.0


SourceConfig = Annotated[
    RemoteOKSource
    | RssSource
    | Web3CareerSource
    | CryptoJobsListSource
    | HabrSource
    | TelegramWebSource
    | GmailSource,
    Field(discriminator="type"),
]


# --- pipeline --------------------------------------------------------------


class FxConfig(_Strict):
    url: str = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
    cache_path: Path = Path("data/fx.json")
    ttl_hours: float = 24.0


class FilterConfig(_Strict):
    floor_eur_per_hour: float = 35.0
    topic_title_keywords: list[str] = Field(default_factory=list)
    topic_text_min_strong_hits: int = 2
    ai_training_keywords: list[str] = Field(default_factory=list)
    rub_markers: list[str] = Field(default_factory=list)
    ru_domains: list[str] = Field(default_factory=lambda: [".ru", ".su", ".рф", ".xn--p1ai"])
    ru_entity_markers: list[str] = Field(default_factory=list)
    telco_markers: list[str] = Field(default_factory=list)
    oncall_markers: list[str] = Field(default_factory=list)
    crypto_markers: list[str] = Field(default_factory=list)
    part_time_hint_markers: list[str] = Field(default_factory=list)
    # Remote jobs limited to a region are kept only if the region matches one of
    # these. An empty list disables the location check.
    allowed_regions: list[str] = Field(default_factory=list)
    crypto_unclear_markers: list[str] = Field(default_factory=list)


class Weights(_Strict):
    rate: float = 40
    stack: float = 30
    format: float = 15
    freshness: float = 10
    client: float = 5


class RateScoring(_Strict):
    floor: float = 35.0
    ceiling: float = 70.0
    unknown_points: float = 15.0
    fixed_floor_eur: float = 300.0
    fixed_ceiling_eur: float = 3000.0


class StackScoring(_Strict):
    strong: list[str] = Field(default_factory=list)
    medium: list[str] = Field(default_factory=list)
    weak: list[str] = Field(default_factory=list)
    strong_points: float = 10.0
    medium_points: float = 4.0
    weak_points: float = 1.0


class FormatScoring(_Strict):
    max_part_time_hours: float = 20.0
    part_time: float = 15.0
    part_time_over_hours: float = 8.0
    project: float = 10.0
    full_time: float = 3.0
    unknown: float = 5.0


class FreshnessScoring(_Strict):
    within_24h: float = 10.0
    within_48h: float = 5.0
    older: float = 0.0
    unknown: float = 0.0


class ClientScoring(_Strict):
    named_company: float = 2.0
    verified: float = 2.0
    concrete_scope: float = 1.0
    concrete_scope_min_chars: int = 600
    anonymous_names: list[str] = Field(
        default_factory=lambda: ["confidential", "stealth", "anonymous", "undisclosed"]
    )


class ScoringConfig(_Strict):
    weights: Weights = Field(default_factory=Weights)
    rate: RateScoring = Field(default_factory=RateScoring)
    stack: StackScoring = Field(default_factory=StackScoring)
    format: FormatScoring = Field(default_factory=FormatScoring)
    freshness: FreshnessScoring = Field(default_factory=FreshnessScoring)
    client: ClientScoring = Field(default_factory=ClientScoring)


class DigestConfig(_Strict):
    top_n: int = 10
    dropped_examples_per_reason: int = 3


class TelegramConfig(_Strict):
    enabled: bool = False
    chat_id: str | None = None
    token: SecretStr | None = None
    api_base: str = "https://api.telegram.org"
    # One message per top lead with status buttons (handled by `radar bot`).
    buttons: bool = True


class LlmConfig(_Strict):
    """Optional extraction step.

    ``claude_code``: the local ``claude`` CLI on your subscription login, one call per
    run for all pending leads. ``api``: the Anthropic API with ANTHROPIC_API_KEY, one
    call per lead.
    """

    enabled: bool = False
    backend: Literal["claude_code", "api"] = "claude_code"
    model: str = "claude-haiku-5-5"
    claude_command: str = "claude"
    effort: Literal["low", "medium", "high"] | None = "low"
    cli_timeout_s: float = Field(default=600.0, ge=30.0)
    # Input + output tokens per calendar day (config timezone), across runs.
    daily_token_limit: int = Field(default=200_000, ge=0)
    max_leads_per_run: int = Field(default=30, ge=0)
    max_input_chars: int = Field(default=6000, ge=500)
    max_output_tokens: int = Field(default=1024, ge=256)
    timeout_s: float = 60.0
    # USD per million tokens, used for the cost written to `runs`.
    price_input_per_mtok: float = 0.10
    price_output_per_mtok: float = 0.50


class ExperienceLine(_Strict):
    """A true sentence about your own work, chosen when its keywords match the lead."""

    keywords: list[str]
    line: str


class DraftsConfig(_Strict):
    max_words: int = Field(default=120, ge=40)
    signature: str = "George"
    # Optional neutral employer mention, e.g. "at Example Corp". Keep it out of git.
    employer_phrase: str = ""
    experience: list[ExperienceLine] = Field(default_factory=list)
    default_experience: str = "running Kubernetes for workloads that cannot go down"
    default_question: str = (
        "What does the current setup look like, and what is hurting most right now?"
    )
    forbidden_phrases: list[str] = Field(
        default_factory=lambda: [
            "highly motivated",
            "passionate",
            "I am excited",
            "I'm excited",
            "dear hiring manager",
            "to whom it may concern",
        ]
    )


class TrendsConfig(_Strict):
    """Weekly "what clients ask for that is not in my stack" block."""

    weekday: int = Field(default=4, ge=0, le=6)  # Monday = 0, Friday = 4
    days: int = 7
    top_n: int = 10
    vocabulary: list[str] = Field(default_factory=list)
    # Skills to leave out besides the scoring stack (things you have but do not score).
    ignore: list[str] = Field(default_factory=list)


class Config(_Strict):
    timezone: str = "Europe/Athens"
    lookback_hours: float = 72.0
    database: Path = Path("data/radar.db")
    http: HttpConfig = Field(default_factory=HttpConfig)
    sources: list[SourceConfig] = Field(default_factory=list)
    fx: FxConfig = Field(default_factory=FxConfig)
    filters: FilterConfig = Field(default_factory=FilterConfig)
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    digest: DigestConfig = Field(default_factory=DigestConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    drafts: DraftsConfig = Field(default_factory=DraftsConfig)
    trends: TrendsConfig = Field(default_factory=TrendsConfig)


ENV_PREFIX = "RADAR_"


def _apply_env(data: dict[str, object], env: dict[str, str]) -> dict[str, object]:
    """Overlay secrets and deployment-specific values from the environment."""

    def section(name: str) -> dict[str, object]:
        value = data.setdefault(name, {})
        if not isinstance(value, dict):
            raise ValueError(f"config section {name!r} must be a mapping")
        return value

    if token := env.get(f"{ENV_PREFIX}TELEGRAM_TOKEN"):
        section("telegram")["token"] = token
    if chat_id := env.get(f"{ENV_PREFIX}TELEGRAM_CHAT_ID"):
        section("telegram")["chat_id"] = chat_id
    if user_agent := env.get(f"{ENV_PREFIX}USER_AGENT"):
        section("http")["user_agent"] = user_agent
    if db := env.get(f"{ENV_PREFIX}DB_PATH"):
        data["database"] = db
    if fx_cache := env.get(f"{ENV_PREFIX}FX_CACHE_PATH"):
        section("fx")["cache_path"] = fx_cache
    if model := env.get(f"{ENV_PREFIX}LLM_MODEL"):
        section("llm")["model"] = model
    imap_user = env.get(f"{ENV_PREFIX}IMAP_USER")
    imap_password = env.get(f"{ENV_PREFIX}IMAP_PASSWORD")
    sources = data.get("sources")
    if (imap_user or imap_password) and isinstance(sources, list):
        for source in sources:
            if isinstance(source, dict) and source.get("type") == "gmail":
                if imap_user:
                    source["user"] = imap_user
                if imap_password:
                    source["password"] = imap_password
    return data


def load_config(path: Path, env: dict[str, str] | None = None) -> Config:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    return Config.model_validate(_apply_env(raw, dict(os.environ) if env is None else env))
