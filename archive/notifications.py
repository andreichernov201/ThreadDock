"""Render and deliver the legacy archive's outbox notices."""

import asyncio
import html
import json
import os
import time

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from archive.outbox import OutboxTask
from archive.repository import ArchiveRepository, NotificationEvent
from core import texts as T

_DELETIONS = {"deleted", "unknown_deleted"}


def archive_button(
    public_url: str, text: str | None = None, *, chat_id: int | None = None, message_id: int | None = None
) -> InlineKeyboardMarkup | None:
    if not public_url:
        return None
    path = "/" if chat_id is None else f"/?chat={chat_id}"
    if message_id:
        path += f"&message={message_id}"
    button = InlineKeyboardButton(
        text=text or T.text("ARCHIVE_SERVICE_OPEN_ARCHIVE"), web_app=WebAppInfo(url=public_url + path)
    )
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


class ArchiveNotifications:
    def __init__(self, repository: ArchiveRepository, bot: Bot):
        self.repository, self.bot = repository, bot

    async def send(self, task: OutboxTask, owner: dict, *, public_url: str) -> None:
        if not owner["notify_enabled"] or owner["paused"]:
            return
        owner_id = owner["owner_id"]
        notices = {
            "edited": ("notify_edits", T.text("ARCHIVE_SERVICE_MESSAGE_EDITED")),
            "deleted": ("notify_deletes", T.text("ARCHIVE_SERVICE_MESSAGE_DELETED")),
            "unknown_deleted": ("notify_deletes", T.text("ARCHIVE_SERVICE_UNKNOWN_DELETION")),
            "keyword": ("notify_keywords", T.text("ARCHIVE_SERVICE_KEYWORD_MATCH")),
            "reply_media": ("notify_enabled", T.text("ARCHIVE_SERVICE_EPHEMERAL")),
            "view_once": ("notify_enabled", T.text("ARCHIVE_SERVICE_VIEW_ONCE")),
            "protected_media": ("notify_enabled", T.text("ARCHIVE_SERVICE_PROTECTED_ATTACHMENT")),
        }
        rows = [
            event
            for event in self.repository.notification_events(owner_id, task["payload"]["event_ids"])
            if event and not event.muted and event.kind in notices and owner[notices[event.kind][0]]
        ]
        if not rows:
            return

        first = rows[0]
        batch_ids = [task["id"]]
        if first.kind in _DELETIONS:
            for pending in self.repository.pending_notifications(owner_id, through=time.time() + 1):
                candidates = [
                    event
                    for event in self.repository.notification_events(owner_id, pending.event_ids)
                    if event and event.chat_id == first.chat_id and event.kind in _DELETIONS
                ]
                if candidates and len(candidates) == len(pending.event_ids):
                    rows.extend(candidates)
                    batch_ids.append(pending.id)

        kind = first.kind
        title = notices[kind][1]
        if len(rows) > 1:
            title = T.text("ARCHIVE_SERVICE_DELETED_COUNT").format(value1=len(rows))
        elif kind in {"reply_media", "view_once"} and not self.repository.has_ephemeral_attachment(
            owner_id, first.message_id
        ):
            title = T.text(
                "ARCHIVE_SERVICE_VIEW_ONCE_UNAVAILABLE"
                if kind == "view_once"
                else "ARCHIVE_SERVICE_EPHEMERAL_UNAVAILABLE"
            )
        text = T.text("ARCHIVE_SERVICE_NOTIFICATION_HEADER").format(
            title=html.escape(title), chat=html.escape(first.title)
        )
        if not owner["hide_content"]:
            if kind == "edited":
                text += self._edit_notice(first, owner_id)
            else:
                previews = [html.escape(event.body.strip()[:500]) for event in rows[:4] if (event.body or "").strip()]
                if previews:
                    text += "\n\n" + "\n\n".join(previews)
        if kind == "keyword":
            text += "\n" + html.escape(
                T.text("ARCHIVE_REASON_MATCHES").format(words=", ".join(json.loads(first.payload)["matches"]))
            )
        markup = (
            archive_button(public_url, chat_id=first.chat_id, message_id=first.message_id if len(rows) == 1 else None)
            if kind != "keyword"
            else None
        )
        for job_id in batch_ids:
            self.repository.task_status(job_id, "sending")
        try:
            await self.bot.send_message(owner_id, text, parse_mode="HTML", reply_markup=markup)
        except TelegramRetryAfter as error:
            for job_id in batch_ids:
                self.repository.task_status(job_id, "pending", code="rate_limit", delay=error.retry_after + 1)
            raise
        except (TelegramNetworkError, TelegramServerError, TimeoutError, asyncio.CancelledError):
            for job_id in batch_ids:
                self.repository.task_status(job_id, "uncertain", code="notification_uncertain")
            raise
        except TelegramAPIError:
            for job_id in batch_ids:
                self.repository.task_status(job_id, "failed", code="notification_rejected")
            raise
        for job_id in batch_ids[1:]:
            self.repository.task_status(job_id, "done")

    def _edit_notice(self, event: NotificationEvent, owner_id: int) -> str:
        previous = self.repository.previous_version(owner_id, event.message_id, event.version_id)
        current_payload = json.loads(event.version_payload or "{}")
        previous_payload = json.loads(previous["payload"]) if previous else {}
        before = previous["body"] if previous else ""
        after = event.body or ""
        prefix = tail = 0
        if previous and before != after:
            prefix = len(os.path.commonprefix((before, after)))
            tail = len(os.path.commonprefix((before[prefix:][::-1], after[prefix:][::-1])))
        start = max(0, prefix - 80)
        before_span = (prefix, len(before) - tail) if previous and before != after else (0, 0)
        after_span = (prefix, len(after) - tail) if previous and before != after else (0, 0)
        return T.text("ARCHIVE_SERVICE_EDIT_COMPARISON").format(
            before=self._edit_preview(before, previous_payload, start, before_span)
            if previous
            else html.escape(T.text("ARCHIVE_SERVICE_PREVIOUS_MISSING")),
            after=self._edit_preview(after, current_payload, start, after_span),
        )

    @staticmethod
    def _edit_preview(body: str, payload: dict, start: int, changed: tuple[int, int]) -> str:
        end = min(len(body), start + 320)
        left, right = max(start, changed[0]), min(end, changed[1])
        excerpt = html.escape(body[start:end])
        if left < right:
            excerpt = (
                html.escape(body[start:left])
                + "<b>"
                + html.escape(body[left:right])
                + "</b>"
                + html.escape(body[right:end])
            )
        if start:
            excerpt = "…" + excerpt
        if end < len(body):
            excerpt += "…"
        names = ", ".join(item["filename"] for item in payload.get("media", []))
        return "\n".join(filter(None, (excerpt, html.escape(names[:120])))) or T.text("ARCHIVE_SERVICE_EMPTY_PREVIEW")
