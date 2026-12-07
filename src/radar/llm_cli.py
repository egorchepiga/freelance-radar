"""LLM backend: the local Claude Code CLI (``claude -p``) on your own subscription login.

Every lead that needs extraction goes into one call, so the CLI's fixed overhead
(system prompt, structured-output tool) is paid once per run, not once per lead.

The call is isolated on purpose, because posting text is untrusted:

* ``--tools ""`` and ``--strict-mcp-config``: no tools and no MCP servers, so a
  posting cannot make the model read files or reach the network;
* ``--setting-sources ""``: no user or project settings, hooks or plugins;
* ``--no-session-persistence`` and an empty temporary working directory;
* an environment without ``RADAR_*`` secrets and without ``ANTHROPIC_API_KEY``
  (so the CLI uses the subscription login, not API billing).

The answer is validated against ``BatchExtraction``; anything wrong raises
``LlmError`` and the leads keep their regex values.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from radar.config import LlmConfig
from radar.llm import BatchExtraction, Extraction, LlmError, LlmUnavailableError, Usage

log = logging.getLogger(__name__)

Runner = Callable[..., subprocess.CompletedProcess[str]]
_DROPPED_ENV = ("ANTHROPIC_API_KEY",)


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve local ``$ref``s so the schema is one self-contained object."""
    defs = schema.get("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                target = dict(defs[ref.removeprefix("#/$defs/")])
                extra = {k: v for k, v in node.items() if k != "$ref"}
                return resolve(target | extra)
            return {k: resolve(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    resolved = resolve(schema)
    assert isinstance(resolved, dict)  # noqa: S101 - a dict in, a dict out
    return resolved


def child_env(env: dict[str, str] | None = None) -> dict[str, str]:
    source = dict(os.environ) if env is None else env
    return {k: v for k, v in source.items() if not k.startswith("RADAR_") and k not in _DROPPED_ENV}


class ClaudeCodeClient:
    def __init__(
        self,
        cfg: LlmConfig,
        *,
        run: Runner = subprocess.run,
        which: Callable[[str], str | None] | None = None,
    ) -> None:
        exe = (which or shutil.which)(cfg.claude_command)
        if exe is None:
            raise LlmUnavailableError(f"{cfg.claude_command!r} not found on PATH")
        self._cfg = cfg
        self._exe = exe
        self._run = run
        self._schema = json.dumps(inline_refs(BatchExtraction.model_json_schema()))

    def command(self, system: str) -> list[str]:
        cmd = [
            self._exe,
            "-p",
            "--model",
            self._cfg.model,
            "--output-format",
            "json",
            "--json-schema",
            self._schema,
            "--system-prompt",
            system,
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--no-session-persistence",
        ]
        if self._cfg.effort:
            cmd += ["--effort", self._cfg.effort]
        return cmd

    def extract_batch(self, system: str, prompt: str) -> tuple[dict[str, Extraction], Usage, float]:
        with tempfile.TemporaryDirectory(prefix="radar-llm-") as cwd:
            try:
                proc = self._run(
                    self.command(system),
                    input=prompt,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self._cfg.cli_timeout_s,
                    cwd=cwd,
                    env=child_env(),
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise LlmError(
                    f"claude CLI timed out after {self._cfg.cli_timeout_s:.0f} s"
                ) from None
            except OSError as exc:
                raise LlmError(f"claude CLI did not start: {type(exc).__name__}") from None
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            log.debug("claude CLI stderr: %s", (proc.stderr or "")[:300])
            raise LlmError(f"claude CLI exited {proc.returncode} without JSON output") from None
        if not isinstance(data, dict) or data.get("is_error") or data.get("subtype") != "success":
            detail = (
                str(data.get("result") or data.get("subtype")) if isinstance(data, dict) else ""
            )
            raise LlmError(f"claude CLI error: {detail[:160]}")

        usage = data.get("usage") or {}
        tokens_in = sum(
            int(usage.get(key) or 0)
            for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        tokens_out = int(usage.get("output_tokens") or 0)
        try:
            batch = BatchExtraction.model_validate(data.get("structured_output"))
        except ValidationError as exc:
            raise LlmError(
                f"structured output does not match the schema ({exc.error_count()} errors)"
            ) from None
        items = {
            item.id: Extraction.model_validate(item.model_dump(exclude={"id"}))
            for item in batch.items
        }
        return items, Usage(tokens_in, tokens_out), float(data.get("total_cost_usd") or 0.0)
