"""Telegram bot: status buttons, /stats, /trends, /draft. Long polling, one replica.

It serves one chat only, the owner's ``telegram.chat_id``; updates from anyone else
are ignored without a reply. A button changes the lead's status in the database,
and "draft" also replies with a draft for you to edit and send by hand. The bot
never contacts a client or a platform.

``BotService`` holds all the logic and is tested without a network;
``build_application`` only wires it to python-telegram-bot.
"""

from __future__ import annotations

import asyncio
import html
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, filters

import radar.http  # noqa: F401 - keeps httpx (which logs URLs with the token) quiet
from radar.config import Config
from radar.digest import funnel_table
from radar.drafts import render_draft
from radar.models import LeadStatus
from radar.notify.buttons import Keyboard, keyboard, parse_callback
from radar.store import LeadNotFoundError, Store
from radar.trends import missing_skills, window_start

log = logging.getLogger(__name__)

HELP = (
    "freelance-radar bot. Buttons under each lead change its status here, nothing "
    "is sent anywhere.\n\n"
    "/stats — funnel for 7 and 30 days by source\n"
    "/trends — skills asked for this week that are not in your stack\n"
    "/draft &lt;id&gt; — reply draft for a lead"
)


@dataclass(frozen=True)
class ButtonResult:
    toast: str
    keyboard: Keyboard | None = None
    draft: str | None = None


class BotService:
    def __init__(
        self, cfg: Config, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        if not cfg.telegram.chat_id:
            raise ValueError("RADAR_TELEGRAM_CHAT_ID must be set")
        self.cfg = cfg
        self.owner = int(cfg.telegram.chat_id)
        self._clock = clock

    def is_owner(self, chat_id: int | None) -> bool:
        return chat_id is not None and chat_id == self.owner

    def _store(self) -> Store:
        return Store(self.cfg.database)

    def press(self, data: str) -> ButtonResult:
        parsed = parse_callback(data)
        if parsed is None:
            return ButtonResult("Unknown button")
        status, prefix = parsed
        with self._store() as store:
            try:
                lead = store.set_status(prefix, status, self._clock(), note="telegram")
            except LeadNotFoundError as exc:
                return ButtonResult(str(exc))
        draft = render_draft(lead, self.cfg.drafts) if status is LeadStatus.DRAFT else None
        return ButtonResult(f"{lead.short_id} → {status.value}", keyboard(lead.id, status), draft)

    def draft(self, prefix: str) -> str:
        with self._store() as store:
            try:
                lead = store.lead(prefix)
            except LeadNotFoundError as exc:
                return html.escape(str(exc))
        return draft_html(render_draft(lead, self.cfg.drafts))

    def stats(self) -> str:
        now = self._clock()
        parts: list[str] = []
        with self._store() as store:
            for days in (7, 30):
                table = funnel_table(store.funnel(days, now), compact=True)
                parts.append(f"<b>Last {days} days</b>\n<pre>{html.escape(table)}</pre>")
        return "\n\n".join(parts)

    def trends(self) -> str:
        now = self._clock()
        with self._store() as store:
            leads = store.recent_leads(window_start(now, self.cfg))
        found = missing_skills(leads, self.cfg)
        if not found:
            return f"Nothing outside your stack in the last {self.cfg.trends.days} days."
        items = " · ".join(f"{html.escape(t.skill)} {t.count}" for t in found)
        return f"<b>What clients ask for</b> ({self.cfg.trends.days} days):\n{items}"


def draft_html(text: str) -> str:
    return f"<pre>{html.escape(text)}</pre>"


def markup(rows: Keyboard) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(b["text"], callback_data=b["callback_data"]) for b in row]
            for row in rows
        ]
    )


# --- python-telegram-bot wiring ---------------------------------------------------------


def _service(context: ContextTypes.DEFAULT_TYPE) -> BotService:
    service = context.bot_data["service"]
    if not isinstance(service, BotService):
        raise TypeError("bot_data['service'] is not a BotService")
    return service


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    service = _service(context)
    query = update.callback_query
    chat = update.effective_chat
    if query is None or not service.is_owner(chat.id if chat else None):
        return  # not the owner: no answer, no state change
    result = await asyncio.to_thread(service.press, query.data or "")
    await query.answer(result.toast)
    if result.keyboard is not None:
        try:
            await query.edit_message_reply_markup(markup(result.keyboard))
        except BadRequest as exc:  # "message is not modified" on a repeated press
            log.debug("keyboard not updated: %s", exc)
    if result.draft is not None:
        await context.bot.send_message(
            chat_id=service.owner, text=draft_html(result.draft), parse_mode=ParseMode.HTML
        )


async def _reply(update: Update, text: str) -> None:
    if update.effective_message is not None:
        await update.effective_message.reply_text(
            text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )


async def on_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply(update, HELP)


async def on_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply(update, await asyncio.to_thread(_service(context).stats))


async def on_trends(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply(update, await asyncio.to_thread(_service(context).trends))


async def on_draft(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await _reply(update, "Usage: /draft &lt;lead id&gt;")
        return
    await _reply(update, await asyncio.to_thread(_service(context).draft, context.args[0]))


def build_application(cfg: Config, service: BotService) -> Application:  # type: ignore[type-arg]
    token = cfg.telegram.token
    if token is None:
        raise ValueError("RADAR_TELEGRAM_TOKEN must be set")
    app = Application.builder().token(token.get_secret_value()).build()
    app.bot_data["service"] = service
    owner = filters.Chat(chat_id=service.owner)
    app.add_handler(CommandHandler(["start", "help"], on_help, filters=owner))
    app.add_handler(CommandHandler("stats", on_stats, filters=owner))
    app.add_handler(CommandHandler("trends", on_trends, filters=owner))
    app.add_handler(CommandHandler("draft", on_draft, filters=owner))
    # Callback queries cannot be filtered by chat here; on_button checks the owner.
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^st:"))
    return app


def run_bot(cfg: Config) -> None:
    service = BotService(cfg)
    app = build_application(cfg, service)
    log.info("bot: polling for chat %s", "configured" if service.owner else "missing")
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])
