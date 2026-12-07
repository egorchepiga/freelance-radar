"""Status buttons under a lead in Telegram.

A button only changes the lead's status in the database; "draft" also makes the
bot reply with the draft text. Nothing is ever sent to a client or a platform.
"""

from __future__ import annotations

from dataclasses import dataclass

from radar.models import LeadStatus

PREFIX = "st"
ID_CHARS = 16  # callback_data is limited to 64 bytes; 16 hex chars are unique enough

STATUS_BUTTONS: tuple[tuple[LeadStatus, str], ...] = (
    (LeadStatus.DRAFT, "✍ Черновик"),
    (LeadStatus.APPLIED, "📨 Откликнулся"),
    (LeadStatus.INTERVIEW, "🗣 Интервью"),
    (LeadStatus.WON, "🏆 Взял"),
    (LeadStatus.SKIPPED, "✖ Пропустить"),
)
ROWS = (3, 2)

Keyboard = list[list[dict[str, str]]]


@dataclass(frozen=True)
class TelegramMessage:
    """HTML text plus an optional inline keyboard (Bot API JSON)."""

    text: str
    keyboard: Keyboard | None = None


def callback_data(status: LeadStatus, lead_id: str) -> str:
    return f"{PREFIX}:{status.value}:{lead_id[:ID_CHARS]}"


def parse_callback(data: str) -> tuple[LeadStatus, str] | None:
    """(status, id prefix) from callback data, or None if it is not ours."""
    prefix, _, rest = data.partition(":")
    status, _, lead_id = rest.partition(":")
    if prefix != PREFIX or not lead_id.isalnum() or len(lead_id) < 6:
        return None
    try:
        return LeadStatus(status), lead_id.lower()
    except ValueError:
        return None


def keyboard(lead_id: str, current: LeadStatus | None = None) -> Keyboard:
    """Bot API ``inline_keyboard``; the current status is marked with a dot."""
    buttons = [
        {
            "text": f"● {label}" if status is current else label,
            "callback_data": callback_data(status, lead_id),
        }
        for status, label in STATUS_BUTTONS
    ]
    rows: Keyboard = []
    start = 0
    for size in ROWS:
        rows.append(buttons[start : start + size])
        start += size
    return rows
