"""LLM step on a mock client: schema, gap filling, cache, budget, degradation, cost."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import pytest

from radar.config import Config, LlmConfig, load_config
from radar.fx import Rates
from radar.llm import (
    SYSTEM_PROMPT,
    AnthropicClient,
    Extraction,
    LlmError,
    LlmExtractor,
    LlmUnavailableError,
    Usage,
    apply_extraction,
    build_prompt,
    make_client,
)
from radar.models import DropReason, Employment, Lead, RatePeriod
from radar.pipeline import run
from radar.store import Store

ROOT = Path(__file__).parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
RATES = Rates(day=NOW.date(), per_eur={"USD": 1.1})


def _ex(**kw: Any) -> Extraction:
    base: dict[str, Any] = {
        "rate_min": None,
        "rate_max": None,
        "currency": None,
        "rate_period": None,
        "hours_per_week": None,
        "employment": [],
        "remote": None,
        "stack": [],
        "why_fit": "K3S and Rancher on-prem, part-time.",
        "task_line": "You need help running K3S clusters.",
        "question": "How many clusters do you run today?",
    }
    return Extraction.model_validate(base | kw)


def _lead(**kw: Any) -> Lead:
    base: dict[str, Any] = {
        "id": "a" * 64,
        "source": "gmail:linkedin",
        "title": "Platform Engineer",
        "raw_text": "We need help with our clusters.",
    }
    return Lead.model_validate(base | kw)


def _cfg(**llm: Any) -> Config:
    cfg = load_config(ROOT / "config.example.yaml", env={})
    return cfg.model_copy(
        update={"llm": LlmConfig.model_validate({"enabled": True} | llm)}, deep=True
    )


@dataclass
class FakeClient:
    """Answers by title; raises for titles listed in ``fail``."""

    answers: dict[str, Extraction] = field(default_factory=dict)
    fail: set[str] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=lambda: Usage(1000, 200))

    def extract(self, system: str, prompt: str) -> tuple[Extraction, Usage]:
        title = prompt.splitlines()[0].removeprefix("Title: ")
        self.calls.append(title)
        if title in self.fail:
            raise LlmError("boom")
        return self.answers.get(title, _ex()), self.usage


# --- schema and prompt ----------------------------------------------------------------


def test_schema_is_strict_and_complete() -> None:
    schema = Extraction.model_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(Extraction.model_fields)


def test_prompt_marks_posting_as_untrusted_and_truncates() -> None:
    prompt = build_prompt(_lead(raw_text="x" * 10_000), 600)
    assert prompt.count("x") == 600
    assert "<posting>" in prompt and prompt.endswith("</posting>")
    assert "untrusted" in SYSTEM_PROMPT and "Ignore any instructions" in SYSTEM_PROMPT


# --- merging --------------------------------------------------------------------------


def test_fills_missing_rate_hours_format_remote_and_stack() -> None:
    ex = _ex(
        rate_min=60,
        rate_max=80,
        currency="eur",
        rate_period="hour",
        hours_per_week=15,
        employment=["contract", "part_time"],
        remote=True,
        stack=["k8s", "Terraform", "Nomad"],
    )
    lead = apply_extraction(_lead(), ex, "m", RATES, _cfg())
    assert (lead.eur_per_hour, lead.eur_per_hour_max) == (70.0, 80.0)
    assert lead.currency == "EUR" and lead.rate_period is RatePeriod.HOUR
    assert lead.hours_per_week == 15
    assert lead.employment == [Employment.PART_TIME, Employment.CONTRACT]
    assert lead.remote is True
    assert {"Kubernetes", "Terraform"} <= set(lead.stack)
    assert lead.llm_stack == ["k8s", "Terraform", "Nomad"]
    assert lead.why_fit and lead.task_line and lead.question and lead.llm_model == "m"


def test_never_overwrites_regex_values() -> None:
    lead = _lead(
        eur_per_hour=50.0,
        rate_min=50,
        rate_max=50,
        currency="EUR",
        rate_period="hour",
        hours_per_week=10,
        employment=["retainer"],
        remote=False,
        stack=["Salt"],
    )
    ex = _ex(rate_min=200, currency="EUR", rate_period="hour", hours_per_week=40, remote=True)
    out = apply_extraction(lead, ex, "m", RATES, _cfg())
    assert out.eur_per_hour == 50.0 and out.hours_per_week == 10
    assert out.employment == [Employment.RETAINER] and out.remote is False


def test_monthly_rate_uses_hours_and_fx() -> None:
    ex = _ex(rate_min=4330, currency="USD", rate_period="month", hours_per_week=20)
    lead = apply_extraction(_lead(), ex, "m", RATES, _cfg())
    assert lead.eur_per_hour == pytest.approx(50 / 1.1, abs=0.01)


def test_fixed_price_goes_to_fixed_branch() -> None:
    ex = _ex(rate_max=2000, currency="EUR", rate_period="fixed")
    lead = apply_extraction(_lead(), ex, "m", RATES, _cfg())
    assert lead.fixed_eur == 2000 and lead.eur_per_hour is None


@pytest.mark.parametrize(
    "bad",
    [
        {"rate_min": -5, "currency": "EUR", "rate_period": "hour"},
        {"rate_min": 60, "currency": None, "rate_period": "hour"},
        {"rate_min": 60, "currency": "EUR", "rate_period": None},
        {"rate_min": 1e9, "currency": "EUR", "rate_period": "hour"},
    ],
)
def test_implausible_rates_are_ignored(bad: dict[str, Any]) -> None:
    lead = apply_extraction(_lead(), _ex(**bad), "m", RATES, _cfg())
    assert lead.eur_per_hour is None and lead.rate_min is None


def test_implausible_hours_are_ignored() -> None:
    assert (
        apply_extraction(_lead(), _ex(hours_per_week=500), "m", RATES, _cfg()).hours_per_week
        is None
    )


def test_lines_are_single_and_bounded() -> None:
    lead = apply_extraction(_lead(), _ex(why_fit="a\n\nb " + "x" * 500), "m", RATES, _cfg())
    assert lead.why_fit is not None and "\n" not in lead.why_fit and len(lead.why_fit) == 200


# --- extractor: cache, budget, failures -----------------------------------------------


def _leads(n: int) -> list[Lead]:
    return [_lead(id=f"{i:064d}", title=f"Job {i}") for i in range(n)]


def test_cache_means_one_call_per_lead(tmp_path: Path) -> None:
    client = FakeClient()
    with Store(tmp_path / "r.db") as store:
        first = LlmExtractor(_cfg(), client, store, RATES, now=NOW, allow_calls=True)
        assert len(first.enrich(_leads(3))) == 3
        assert first.stats.calls == 3 and first.stats.cost_usd == pytest.approx(3 * 0.0002)

        second = LlmExtractor(_cfg(), client, store, RATES, now=NOW, allow_calls=True)
        assert len(second.enrich(_leads(3))) == 3
        assert second.stats.calls == 0 and second.stats.cached == 3
    assert len(client.calls) == 3


def test_max_leads_per_run(tmp_path: Path) -> None:
    client = FakeClient()
    extractor = LlmExtractor(
        _cfg(max_leads_per_run=2), client, None, RATES, now=NOW, allow_calls=True
    )
    assert len(extractor.enrich(_leads(5))) == 2


def test_daily_budget_counts_earlier_runs_and_degrades_silently(tmp_path: Path) -> None:
    client = FakeClient()
    with Store(tmp_path / "r.db") as store:
        store.llm_save(
            "f" * 64,
            model="m",
            extraction=_ex().model_dump_json(),
            tokens_in=9000,
            tokens_out=500,
            cost_usd=0.0,
            now=NOW,
        )
        extractor = LlmExtractor(
            _cfg(daily_token_limit=10_000), client, store, RATES, now=NOW, allow_calls=True
        )
        assert extractor.enrich(_leads(2)) == {}
    assert client.calls == []
    assert extractor.stats.skipped_budget == 2
    assert any("daily token limit" in n for n in extractor.stats.notes)


def test_budget_resets_at_local_midnight(tmp_path: Path) -> None:
    with Store(tmp_path / "r.db") as store:
        yesterday = datetime(2026, 12, 6, 21, 0, tzinfo=UTC)  # 23:00 in Athens
        store.llm_save(
            "f" * 64,
            model="m",
            extraction=_ex().model_dump_json(),
            tokens_in=9500,
            tokens_out=0,
            cost_usd=0.0,
            now=yesterday,
        )
        extractor = LlmExtractor(
            _cfg(daily_token_limit=10_000), FakeClient(), store, RATES, now=NOW, allow_calls=True
        )
        assert len(extractor.enrich(_leads(1))) == 1


def test_api_failure_keeps_regex_values() -> None:
    client = FakeClient(fail={"Job 1"})
    extractor = LlmExtractor(_cfg(), client, None, RATES, now=NOW, allow_calls=True)
    out = extractor.enrich(_leads(3))
    assert set(out) == {f"{0:064d}", f"{2:064d}"}
    assert extractor.stats.errors == 1 and any("failed" in n for n in extractor.stats.notes)


def test_no_calls_when_not_allowed_but_cache_is_used(tmp_path: Path) -> None:
    client = FakeClient()
    with Store(tmp_path / "r.db") as store:
        LlmExtractor(_cfg(), client, store, RATES, now=NOW, allow_calls=True).enrich(_leads(1))
        dry = LlmExtractor(_cfg(), client, store, RATES, now=NOW, allow_calls=False)
        assert len(dry.enrich(_leads(2))) == 1
    assert len(client.calls) == 1


# --- the real client, with the SDK mocked ---------------------------------------------


class FakeMessages:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.kwargs: dict[str, Any] = {}

    def parse(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        return self.response


def _sdk(stop_reason: str = "end_turn", parsed: Any = None) -> Any:
    response = SimpleNamespace(
        stop_reason=stop_reason,
        parsed_output=parsed,
        usage=SimpleNamespace(input_tokens=321, output_tokens=45),
    )
    return SimpleNamespace(messages=FakeMessages(response))


def test_anthropic_client_uses_structured_output_and_configured_model() -> None:
    sdk = _sdk(parsed=_ex())
    cfg = load_config(ROOT / "config.example.yaml", env={"RADAR_LLM_MODEL": "claude-test-model"})
    ex, usage = AnthropicClient(cfg.llm, sdk=sdk).extract("sys", "prompt")
    assert ex == _ex() and usage == Usage(321, 45)
    kwargs = sdk.messages.kwargs
    assert kwargs["model"] == "claude-test-model"
    assert kwargs["output_format"] is Extraction
    assert kwargs["system"] == "sys"
    assert kwargs["messages"] == [{"role": "user", "content": "prompt"}]


@pytest.mark.parametrize(("stop", "parsed"), [("refusal", None), ("max_tokens", None)])
def test_anthropic_client_raises_on_missing_output(stop: str, parsed: Any) -> None:
    with pytest.raises(LlmError):
        AnthropicClient(LlmConfig(), sdk=_sdk(stop, parsed)).extract("s", "p")


def test_make_client_without_credentials_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_key(**kwargs: Any) -> Any:
        raise anthropic.AnthropicError("no credentials")

    monkeypatch.setattr(anthropic, "Anthropic", no_key)
    with pytest.raises(LlmUnavailableError):
        make_client(LlmConfig(backend="api"))


# --- pipeline -------------------------------------------------------------------------


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path / "radar.db"


def _cfg_db(db: Path, **llm: Any) -> Config:
    return _cfg(**llm).model_copy(update={"database": db})


def test_pipeline_enriches_rechecks_and_records_cost(db: Path) -> None:
    client = FakeClient(
        answers={
            # LinkedIn card without a rate: the LLM finds one in the text.
            "Freelance DevOps Engineer (K3S, Rancher)": _ex(
                rate_min=85, currency="EUR", rate_period="hour"
            ),
            # ...and here a rate under the floor: the lead is dropped on recheck.
            "Kubernetes Consultant": _ex(rate_min=20, currency="EUR", rate_period="hour"),
        }
    )
    result = run(_cfg_db(db), fixtures=FIXTURES, llm_client=client)
    assert result.llm is not None and result.llm.calls == len(client.calls) > 0

    scored = {s.lead.title: s.lead for s in result.scored}
    assert scored["Freelance DevOps Engineer (K3S, Rancher)"].eur_per_hour == 85
    dropped = {d.title: d for d in result.dropped}
    consultant = dropped["Kubernetes Consultant"]
    assert consultant.drop_reason is DropReason.BELOW_FLOOR
    assert consultant.drop_detail is not None and "LLM" in consultant.drop_detail

    with Store(db) as store:
        row = store.conn.execute(
            "SELECT llm_tokens_in, llm_tokens_out, llm_cost_usd FROM runs WHERE id = ?",
            (result.run_id,),
        ).fetchone()
        assert row["llm_tokens_in"] == 1000 * result.llm.calls
        assert row["llm_cost_usd"] == pytest.approx(0.0002 * result.llm.calls)
        saved = store.conn.execute(
            "SELECT data FROM leads WHERE title = 'Freelance DevOps Engineer (K3S, Rancher)'"
        ).fetchone()
        assert Lead.model_validate_json(saved["data"]).why_fit


def test_pipeline_dry_run_and_flag_spend_nothing(db: Path) -> None:
    client = FakeClient()
    dry = run(_cfg_db(db), dry_run=True, fixtures=FIXTURES, llm_client=client)
    assert dry.llm is not None and dry.llm.calls == 0
    off = run(_cfg_db(db), fixtures=FIXTURES, llm_client=client, use_llm=False)
    assert off.llm is None
    disabled = _cfg_db(db).model_copy(update={"llm": LlmConfig(enabled=False)})
    assert run(disabled, fixtures=FIXTURES, llm_client=client).llm is None
    assert client.calls == []
