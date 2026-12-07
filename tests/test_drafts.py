"""Reply drafts: structure, word limit, experience choice, LLM lines and their guards."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from radar.config import DraftsConfig, load_config
from radar.drafts import experience_line, render_draft, word_count
from radar.models import Lead
from radar.pipeline import run

ROOT = Path(__file__).parent.parent
CONFIG = load_config(ROOT / "config.example.yaml", env={})
DRAFTS = CONFIG.drafts


def _lead(**kw: Any) -> Lead:
    base: dict[str, Any] = {
        "id": "b" * 64,
        "source": "remoteok",
        "title": "Part-time Kubernetes Platform Engineer (K3S, Rancher)",
        "stack": ["Kubernetes", "K3S", "Rancher"],
        "raw_text": "We run K3S at the edge and need help.",
    }
    return Lead.model_validate(base | kw)


def _structure(text: str) -> None:
    lines = text.splitlines()
    assert lines[-1] == "George"
    assert "I've dealt with exactly this on production K3S/Rancher clusters" in text
    assert "How I'd start:" in text
    steps = [line for line in lines if re.match(r"^\d\. ", line)]
    assert [s.split(":")[0] for s in steps] == ["1. Diagnose", "2. Fix", "3. Document and monitor"]
    assert word_count(text) <= DRAFTS.max_words
    lowered = text.lower()
    assert not any(p.lower() in lowered for p in DRAFTS.forbidden_phrases)


def test_every_fixture_lead_gets_a_valid_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = run(CONFIG, dry_run=True, fixtures=ROOT / "tests" / "fixtures")
    assert result.scored
    for item in result.scored:
        _structure(render_draft(item.lead, DRAFTS))


def test_template_draft_without_llm() -> None:
    text = render_draft(_lead(), DRAFTS)
    _structure(text)
    assert text.startswith('You need someone to take on "Part-time Kubernetes Platform Engineer"')
    assert "a fleet of small K3S clusters at edge sites" in text
    assert DRAFTS.default_question in text
    # No numbers of our own: only the step numbers.
    assert re.findall(r"\d+", text.replace("K3S", "")) == ["1", "2", "3"]


def test_llm_lines_fill_task_and_question() -> None:
    lead = _lead(
        task_line="You need your HAProxy routing moved into a K3S ingress without downtime",
        question="Which ingress controller, if any, have you tried so far",
    )
    text = render_draft(lead, DRAFTS)
    _structure(text)
    assert text.splitlines()[0].startswith("You need your HAProxy routing")
    assert "Which ingress controller, if any, have you tried so far?" in text


def test_forbidden_llm_line_falls_back_to_template() -> None:
    lead = _lead(task_line="I am a highly motivated engineer who loves K8s", question="")
    text = render_draft(lead, DRAFTS)
    assert "motivated" not in text and text.startswith("You need someone to take on")
    assert DRAFTS.default_question in text


def test_long_lines_are_shortened_under_the_limit() -> None:
    long = " ".join(["word"] * 80)
    lead = _lead(task_line=long, question=long)
    cfg = DRAFTS.model_copy(update={"max_words": 90})
    assert word_count(render_draft(lead, DRAFTS)) <= DRAFTS.max_words
    text = render_draft(lead, cfg)
    assert word_count(text) <= 90
    assert "How I'd start:" in text and text.splitlines()[-1] == "George"


@pytest.mark.parametrize(
    ("stack", "text", "expected"),
    [
        (["K3S", "Rancher"], "", "a fleet of small K3S clusters at edge sites"),
        (["HAProxy"], "ingress rework", "HAProxy in front of on-prem clusters"),
        (["Salt"], "SUSE hosts", "node configuration and OS patching with Salt"),
        ([], "Something unrelated", DraftsConfig().default_experience),
    ],
)
def test_experience_line_matches_the_lead(stack: list[str], text: str, expected: str) -> None:
    lead = _lead(title="Engineer", stack=stack, raw_text=text)
    cfg = (
        DRAFTS
        if expected != DraftsConfig().default_experience
        else DRAFTS.model_copy(update={"default_experience": expected})
    )
    assert experience_line(lead, cfg).startswith(expected)


def test_employer_phrase_is_optional() -> None:
    assert "clusters: " in render_draft(_lead(), DRAFTS)
    cfg = DRAFTS.model_copy(update={"employer_phrase": "at Example Corp"})
    assert "clusters at Example Corp: " in render_draft(_lead(), cfg)
