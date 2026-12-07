"""Command line: ``radar run | status | stats``."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from radar import __version__
from radar.config import Config, load_config
from radar.digest import funnel_table, render_telegram_messages, render_text
from radar.drafts import render_draft
from radar.http import PoliteClient
from radar.models import LeadStatus
from radar.notify.telegram import TelegramError, TelegramNotifier
from radar.pipeline import run, weekly_trends
from radar.store import LeadNotFoundError, Store
from radar.trends import is_trend_day

log = logging.getLogger("radar")

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_ALL_SOURCES_FAILED = 3
EXIT_NOTIFY_FAILED = 4


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="radar",
        description="Collect, filter and rank freelance DevOps leads. Read-only: "
        "it never applies, accepts or logs in anywhere.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=Path(os.environ.get("RADAR_CONFIG", "config.yaml")),
        help="YAML config (default: $RADAR_CONFIG or ./config.yaml)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="collect, score and print the digest")
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="print the digest only: no database writes, no Telegram",
    )
    p_run.add_argument(
        "--fixtures",
        type=Path,
        help="read saved responses from this directory instead of the network",
    )
    p_run.add_argument("--now", help="ISO timestamp to use as 'now' (default: real time)")
    p_run.add_argument("--no-telegram", action="store_true", help="skip Telegram even if enabled")
    p_run.add_argument("--no-llm", action="store_true", help="skip the LLM step even if enabled")
    p_run.add_argument(
        "--trends", action="store_true", help="add the weekly skills block whatever the weekday"
    )

    p_status = sub.add_parser("status", help="set a lead's status")
    p_status.add_argument("lead_id", help="lead id or its first 6+ characters")
    p_status.add_argument("status", choices=[s.value for s in LeadStatus])
    p_status.add_argument("--note", help="free-text note stored in the history")

    p_stats = sub.add_parser("stats", help="funnel per source for the last N days")
    p_stats.add_argument("--days", type=int, nargs="+", default=[7, 30])

    p_draft = sub.add_parser("draft", help="print a reply draft for a lead (sends nothing)")
    p_draft.add_argument("lead_id", help="lead id or its first 6+ characters")

    sub.add_parser("bot", help="run the Telegram bot (long polling, owner's chat only)")
    return parser


def _cmd_run(args: argparse.Namespace, cfg: Config) -> int:
    now = datetime.fromisoformat(args.now) if args.now else None
    if now is not None and now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    result = run(
        cfg, dry_run=args.dry_run, fixtures=args.fixtures, now=now, use_llm=not args.no_llm
    )
    if args.trends or is_trend_day(result.now, cfg):
        result.trends = weekly_trends(cfg, result)
    sys.stdout.write(render_text(result, cfg))

    code = EXIT_ALL_SOURCES_FAILED if result.all_sources_failed else EXIT_OK
    if args.dry_run or args.no_telegram or not cfg.telegram.enabled:
        return code
    try:
        with PoliteClient(cfg.http) as client:
            TelegramNotifier(cfg.telegram, client).send(render_telegram_messages(result, cfg))
    except TelegramError as exc:
        log.error("digest not delivered to Telegram: %s", exc)
        return code or EXIT_NOTIFY_FAILED
    return code


def _cmd_status(args: argparse.Namespace, cfg: Config) -> int:
    with Store(cfg.database) as store:
        try:
            lead = store.set_status(
                args.lead_id, LeadStatus(args.status), datetime.now(UTC), args.note
            )
        except LeadNotFoundError as exc:
            log.error("%s", exc)
            return EXIT_USAGE
    print(f"{lead.short_id} -> {args.status}: {lead.title} — {lead.company or 'n/a'}")
    return EXIT_OK


def _cmd_stats(args: argparse.Namespace, cfg: Config) -> int:
    now = datetime.now(UTC)
    with Store(cfg.database) as store:
        for days in args.days:
            print(f"\nLast {days} days")
            for line in funnel_table(store.funnel(days, now)).splitlines():
                print(f"  {line}")
    return EXIT_OK


def _cmd_draft(args: argparse.Namespace, cfg: Config) -> int:
    with Store(cfg.database) as store:
        try:
            lead = store.lead(args.lead_id)
        except LeadNotFoundError as exc:
            log.error("%s", exc)
            return EXIT_USAGE
    print(render_draft(lead, cfg.drafts))
    return EXIT_OK


def _cmd_bot(args: argparse.Namespace, cfg: Config) -> int:
    from radar.bot import run_bot  # python-telegram-bot is only needed here

    try:
        run_bot(cfg)
    except ValueError as exc:
        log.error("%s", exc)
        return EXIT_USAGE
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page; the digest is UTF-8.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")

    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        cfg = load_config(args.config)
    except FileNotFoundError:
        log.error("config %s not found; copy config.example.yaml to config.yaml", args.config)
        return EXIT_USAGE
    except (ValidationError, ValueError) as exc:
        log.error("invalid config %s: %s", args.config, exc)
        return EXIT_USAGE

    handlers = {
        "run": _cmd_run,
        "status": _cmd_status,
        "stats": _cmd_stats,
        "draft": _cmd_draft,
        "bot": _cmd_bot,
    }
    return handlers[args.command](args, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
