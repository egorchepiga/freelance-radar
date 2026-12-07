"""Reply drafts: a short, specific first message for a human to edit and send.

Nothing here sends anything. The structure is fixed by the template:

1. one line restating the client's task;
2. "I've dealt with exactly this on production K3S/Rancher clusters: <line>",
   where the line is picked from your own experience list in the config;
3. "How I'd start:" with three steps: diagnose, fix, document and monitor;
4. one clarifying question;
5. the signature.

Lines 1 and 4 may come from the LLM step; everything else is template and config.
The draft stays under ``drafts.max_words`` words and never contains a phrase from
``drafts.forbidden_phrases``.
"""

from __future__ import annotations

import re

from jinja2 import Environment, PackageLoader, StrictUndefined

from radar.config import DraftsConfig
from radar.models import Lead
from radar.text import find_keywords, keyword_pattern

_WORD = re.compile(r"\S+")
_TITLE_NOISE = re.compile(r"\s*[\(\[][^)\]]*[\)\]]\s*")


def word_count(text: str) -> int:
    return len(_WORD.findall(text))


def _truncate_words(text: str, limit: int) -> str:
    words = text.split()
    if len(words) <= limit:
        return text
    return " ".join(words[:limit]).rstrip(",;:") + "…"


def _sentence(text: str) -> str:
    text = text.strip()
    return text if text.endswith((".", "?", "!", "…")) else f"{text}."


def _clean(text: str | None, forbidden: list[str]) -> str | None:
    """An LLM-provided line, or None if it is empty or uses a forbidden phrase."""
    if not text or not text.strip():
        return None
    if any(keyword_pattern(p).search(text) for p in forbidden if p.strip()):
        return None
    return " ".join(text.split())


def task_line(lead: Lead, cfg: DraftsConfig) -> str:
    if line := _clean(lead.task_line, cfg.forbidden_phrases):
        return _sentence(_truncate_words(line, 25))
    title = _TITLE_NOISE.sub(" ", lead.title).strip() or lead.title
    focus = ", ".join(lead.stack[:2])
    tail = f", mostly around {focus}" if focus else ""
    return f'You need someone to take on "{title}"{tail}.'


def experience_line(lead: Lead, cfg: DraftsConfig) -> str:
    """The configured experience line whose keywords match the lead best."""
    haystack = "\n".join([lead.title, *lead.stack, *lead.llm_stack, lead.raw_text])
    best, best_hits = cfg.default_experience, 0
    for item in cfg.experience:
        hits = len(find_keywords(haystack, item.keywords))
        if hits > best_hits:
            best, best_hits = item.line, hits
    return best.strip().rstrip(".")


def question_line(lead: Lead, cfg: DraftsConfig) -> str:
    if line := _clean(lead.question, cfg.forbidden_phrases):
        line = _truncate_words(line, 20)
        return line if line.endswith("?") else f"{line.rstrip('.…')}?"
    return cfg.default_question


def _env() -> Environment:
    return Environment(
        loader=PackageLoader("radar", "templates"),
        autoescape=False,  # noqa: S701 - plain text for Telegram <pre> and the terminal
        undefined=StrictUndefined,
        keep_trailing_newline=False,
    )


def render_draft(lead: Lead, cfg: DraftsConfig) -> str:
    employer = f" {cfg.employer_phrase.strip()}" if cfg.employer_phrase.strip() else ""
    context = {
        "task_line": task_line(lead, cfg),
        "employer": employer,
        "experience": experience_line(lead, cfg),
        "focus": " / ".join(lead.stack[:2]) or "infrastructure",
        "question": question_line(lead, cfg),
        "signature": cfg.signature,
    }
    template = _env().get_template("draft.txt.j2")
    text = template.render(**context).strip()
    # Over the limit: shorten the free-form lines, never the structure.
    for limit in (18, 12, 8):
        if word_count(text) <= cfg.max_words:
            break
        context["task_line"] = _sentence(_truncate_words(str(context["task_line"]), limit))
        context["question"] = _truncate_words(str(context["question"]), limit)
        context["experience"] = _truncate_words(str(context["experience"]), limit)
        text = template.render(**context).strip()
    return text
