"""One run: collect -> normalize -> filter -> score -> store -> (notify in cli)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from pydantic import BaseModel

from radar.collectors import FixtureFetcher, build_collectors
from radar.collectors.gmail import FixtureMailbox, Mailbox
from radar.config import Config, GmailSource, SourceConfig
from radar.filters import FilterState, LeadFilter, dedupe_key
from radar.fx import FxProvider, Rates
from radar.http import Fetcher, FetchError, PoliteClient
from radar.llm import (
    BatchLlmClient,
    LlmClient,
    LlmExtractor,
    LlmStats,
    LlmUnavailableError,
    make_client,
)
from radar.models import Lead, RawLead, Score, ScoredLead
from radar.normalize import normalize
from radar.score import Scorer
from radar.store import Store
from radar.trends import Trend, missing_skills, window_start

log = logging.getLogger(__name__)


class FixtureManifest(BaseModel):
    """``tests/fixtures/manifest.yaml``: which saved response stands in for which source."""

    captured_at: datetime
    fx: str
    sources: dict[str, str]


@dataclass
class SourceResult:
    name: str
    count: int = 0
    error: str | None = None


@dataclass
class RunResult:
    now: datetime
    dry_run: bool
    scored: list[ScoredLead] = field(default_factory=list)
    dropped: list[Lead] = field(default_factory=list)
    sources: list[SourceResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    run_id: int | None = None
    llm: LlmStats | None = None
    trends: list[Trend] = field(default_factory=list)

    @property
    def collected(self) -> int:
        return len(self.scored) + len(self.dropped)

    @property
    def all_sources_failed(self) -> bool:
        return bool(self.sources) and all(s.error for s in self.sources)


class _MissingFixture:
    def __init__(self, name: str) -> None:
        self._name = name

    def get_bytes(self, url: str) -> bytes:
        raise FetchError(f"no fixture for source {self._name!r}")


def load_manifest(fixtures: Path) -> FixtureManifest:
    data = yaml.safe_load((fixtures / "manifest.yaml").read_text(encoding="utf-8"))
    return FixtureManifest.model_validate(data)


@contextmanager
def _open_store(path: Path, dry_run: bool) -> Iterator[Store | None]:
    if dry_run and not path.exists():
        yield None
        return
    store = Store(path, read_only=dry_run)
    try:
        yield store
    finally:
        store.close()


def _collect(
    cfg: Config,
    fetcher_for: dict[str, Fetcher],
    since: datetime,
    mailbox_for: dict[str, Mailbox] | None = None,
) -> tuple[list[RawLead], list[SourceResult]]:
    raws: list[RawLead] = []
    results: list[SourceResult] = []
    sources = {s.name: s for s in cfg.sources}
    mailboxes = mailbox_for or {}

    def pick(source: SourceConfig) -> Fetcher:
        return fetcher_for[source.name]

    def pick_mailbox(source: SourceConfig) -> Mailbox | None:
        return mailboxes.get(source.name)

    for collector in build_collectors(list(sources.values()), pick, pick_mailbox):
        result = SourceResult(collector.name)
        try:
            found = collector.collect(since)
        except Exception as exc:  # a broken source must never break the run
            result.error = f"{type(exc).__name__}: {exc}"[:200]
            log.warning("source %s failed: %s", collector.name, result.error)
        else:
            result.count = len(found)
            raws.extend(found)
        results.append(result)
    return raws, results


def run(
    cfg: Config,
    *,
    dry_run: bool = False,
    fixtures: Path | None = None,
    now: datetime | None = None,
    use_llm: bool = True,
    llm_client: LlmClient | BatchLlmClient | None = None,
) -> RunResult:
    manifest = load_manifest(fixtures) if fixtures else None
    if now is None:
        now = manifest.captured_at if manifest else datetime.now(UTC)
    since = now - timedelta(hours=cfg.lookback_hours)
    result = RunResult(now=now, dry_run=dry_run)

    with PoliteClient(cfg.http) as client:
        fetchers: dict[str, Fetcher] = {}
        mailboxes: dict[str, Mailbox] = {}
        for source in cfg.sources:
            if fixtures and manifest:
                file = manifest.sources.get(source.name)
                fetchers[source.name] = (
                    FixtureFetcher(fixtures / file) if file else _MissingFixture(source.name)
                )
                if isinstance(source, GmailSource):
                    # A directory of saved .eml files; a missing one fails the source.
                    mailboxes[source.name] = FixtureMailbox(fixtures / (file or "missing-gmail"))
            else:
                fetchers[source.name] = client
        fx_fetcher: Fetcher = (
            FixtureFetcher(fixtures / manifest.fx) if fixtures and manifest else client
        )
        fx = FxProvider(cfg.fx, fx_fetcher, now=now)
        rates: Rates = fx.get(use_cache=fixtures is None, write_cache=not dry_run and not fixtures)
        if fx.warning:
            result.warnings.append(fx.warning)

        raws, result.sources = _collect(cfg, fetchers, since, mailboxes)

    with _open_store(cfg.database, dry_run) as store:
        state = FilterState()
        if store is not None:
            state.seen_ids, state.seen_keys = store.known_identities()
        lead_filter = LeadFilter(cfg.filters, strong_stack=cfg.scoring.stack.strong, state=state)
        scorer = Scorer(cfg.scoring, now=now)

        processed: list[tuple[Lead, str]] = []
        passed: list[Lead] = []
        scores: dict[str, Score] = {}
        for raw in raws:
            try:
                lead = lead_filter.apply(normalize(raw, rates, cfg))
            except Exception as exc:
                log.warning("lead skipped (%s): %s: %s", raw.source, type(exc).__name__, exc)
                continue
            processed.append((lead, dedupe_key(lead)))
            if lead.dropped:
                result.dropped.append(lead)
            else:
                passed.append(lead)

        if cfg.llm.enabled and use_llm and passed:
            # Dry runs and fixture runs never spend tokens unless a client is injected.
            llm = llm_client
            if llm is None and not dry_run and fixtures is None:
                try:
                    llm = make_client(cfg.llm)
                except LlmUnavailableError as exc:
                    log.warning("llm: %s", exc)
                    result.warnings.append(f"llm: unavailable ({exc}), regex values only")
            extractor = LlmExtractor(cfg, llm, store, rates, now=now, allow_calls=not dry_run)
            # Best regex score first, so a tight budget goes to the leads that matter.
            ranked = sorted(passed, key=lambda item: scorer.score(item).total, reverse=True)
            final = {i: lead_filter.recheck(e) for i, e in extractor.enrich(ranked).items()}
            passed = [final.get(lead.id, lead) for lead in passed]
            processed = [
                (lead if lead.dropped else final.get(lead.id, lead), key) for lead, key in processed
            ]
            result.llm = extractor.stats
            result.warnings.extend(extractor.stats.notes)

        for lead in passed:
            if lead.dropped:
                result.dropped.append(lead)
                continue
            score = scorer.score(lead)
            scores[lead.id] = score
            result.scored.append(ScoredLead(lead=lead, score=score))

        result.scored.sort(
            key=lambda s: (s.score.total, s.lead.posted_at or datetime.min.replace(tzinfo=UTC)),
            reverse=True,
        )

        if not dry_run and store is not None:
            run_id = store.start_run(now)
            # Within-run duplicates share an id with the lead they duplicate.
            unique = list({lead.id: (lead, key) for lead, key in reversed(processed)}.values())
            store.save_leads(run_id, unique, scores, now)
            store.finish_run(
                run_id,
                now=datetime.now(UTC),
                collected=result.collected,
                passed=len(result.scored),
                dropped=len(result.dropped),
                source_stats={s.name: {"count": s.count, "error": s.error} for s in result.sources},
                llm_tokens_in=result.llm.tokens_in if result.llm else 0,
                llm_tokens_out=result.llm.tokens_out if result.llm else 0,
                llm_cost_usd=result.llm.cost_usd if result.llm else 0.0,
            )
            result.run_id = run_id
    return result


def weekly_trends(cfg: Config, result: RunResult) -> list[Trend]:
    """Skills asked for in the trend window: stored leads plus this run's (dry runs too)."""
    leads: list[Lead] = [*(s.lead for s in result.scored), *result.dropped]
    if cfg.database.exists():
        with Store(cfg.database, read_only=True) as store:
            leads = [*store.recent_leads(window_start(result.now, cfg)), *leads]
    return missing_skills(leads, cfg)
