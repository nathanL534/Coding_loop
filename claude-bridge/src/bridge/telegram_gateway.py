"""Telegram bot glued to the bridge.

Invariants:
- Bot token lives ONLY on the host (this process). Never mounted into container.
- `allowed_user_id` check on EVERY incoming update. Non-match = silent drop.
- Inbound user messages are pushed onto an in-memory queue the container pulls via
  GET /v1/inbox (long-polled). Outbound from container = POST /v1/notify.
- Approval resolutions (/yes /no <id>) resolve pending ApprovalQueue entries.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass
from typing import Awaitable, Callable

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .approval import ApprovalQueue
from .killswitch import KillSwitch

log = logging.getLogger("bridge.telegram")


@dataclass
class InboxMessage:
    chat_id: int
    user_id: int
    text: str
    ts: float
    inbox_token: str = ""   # bridge-issued; container echoes back to prove user-initiation


class TelegramGateway:
    # Telegram caps a single bot send at 4096 chars. We chunk longer replies.
    _TELEGRAM_MAX_LEN = 4000  # leave headroom for split markers
    # Buffer window for coalescing multi-part user messages.  Telegram auto-
    # splits messages longer than 4096 chars into separate updates; without
    # buffering, the agent answers each chunk as a separate turn and gives
    # truncated replies. Within this window all text arrivals from the user
    # are concatenated into one logical message.
    _COALESCE_WINDOW_SECS = 2.5
    # Files dropped into Telegram land under projects/ on the host, which is
    # bind-mounted into the container at /projects. So the agent can read
    # them via /projects/telegram_inbox/<file> inside the container, AND via
    # the host path under --add-dir when Claude CLI handles a coder task.
    _FILE_INBOX_HOST_DIR = "/Users/nathan_mini/claude/nathan_harness/projects/personal_agent/Coding_loop/projects/telegram_inbox"
    _FILE_INBOX_CONTAINER_DIR = "/projects/telegram_inbox"

    def __init__(
        self,
        *,
        bot_token: str,
        allowed_user_id: int,
        approvals: ApprovalQueue,
        kill_switch: KillSwitch,
        budget_snapshot: "Callable[[], Awaitable[dict]] | None" = None,
    ) -> None:
        if not bot_token or bot_token == "PASTE_BOT_TOKEN_HERE":
            raise ValueError("telegram.bot_token is not configured")
        if allowed_user_id <= 0:
            raise ValueError("telegram.allowed_user_id must be > 0")

        self._allowed = allowed_user_id
        self._approvals = approvals
        self._kill = kill_switch
        self._budget_snapshot = budget_snapshot
        self._inbox: asyncio.Queue[InboxMessage] = asyncio.Queue(maxsize=1000)
        # Per-user message coalescing buffer.
        self._coalesce_buf: dict[int, list[tuple[float, str]]] = {}
        self._coalesce_task: dict[int, asyncio.Task] = {}
        # Per-chat "typing…" refresh task. Cancelled when send() delivers a
        # reply, so the user sees a live indicator while the agent is thinking.
        self._typing_task: dict[int, asyncio.Task] = {}
        self._app: Application = Application.builder().token(bot_token).build()
        self._wire_handlers()

    def _wire_handlers(self) -> None:
        self._app.add_handler(CommandHandler("start", self._on_start))
        self._app.add_handler(CommandHandler("pause", self._on_pause))
        self._app.add_handler(CommandHandler("resume", self._on_resume))
        self._app.add_handler(CommandHandler("yes", self._on_yes))
        self._app.add_handler(CommandHandler("no", self._on_no))
        self._app.add_handler(CommandHandler("budget", self._on_budget))
        self._app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._on_text))
        self._app.add_handler(MessageHandler(filters.Document.ALL, self._on_document))
        self._app.add_handler(MessageHandler(filters.PHOTO, self._on_photo))

    def _is_allowed(self, update: Update) -> bool:
        u = update.effective_user
        return u is not None and u.id == self._allowed

    async def _reject_silently(self, update: Update) -> None:
        log.warning(
            "dropped update from unauthorized user id=%s chat=%s",
            update.effective_user.id if update.effective_user else None,
            update.effective_chat.id if update.effective_chat else None,
        )

    async def _on_start(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return await self._reject_silently(update)
        await update.message.reply_text(
            "coding-loop bridge online. Send a message to talk to the agent.\n"
            "Commands: /pause /resume /yes <id> /no <id> /budget"
        )

    async def _acknowledge(self, chat_id: int, message_id: int) -> None:
        """Immediately react to a received message and start a typing-indicator
        refresh loop so the user knows the bot saw it and is working.
        """
        # 1. React with 👀 — best-effort, swallow any errors (older Bot API
        #    versions don't have setMessageReaction).
        try:
            from telegram import ReactionTypeEmoji  # type: ignore
            await self._app.bot.set_message_reaction(
                chat_id=chat_id,
                message_id=message_id,
                reaction=[ReactionTypeEmoji(emoji="👀")],
            )
        except Exception as exc:
            log.debug("setMessageReaction not available: %s", exc)
        # 2. Start (or restart) the typing-indicator loop for this chat.
        prev = self._typing_task.get(chat_id)
        if prev is not None and not prev.done():
            prev.cancel()
        self._typing_task[chat_id] = asyncio.create_task(self._typing_loop(chat_id))

    async def _typing_loop(self, chat_id: int) -> None:
        """Refresh the 'typing…' chat action until cancelled by send() or 90s."""
        deadline = asyncio.get_event_loop().time() + 90.0
        try:
            while asyncio.get_event_loop().time() < deadline:
                try:
                    await self._app.bot.send_chat_action(chat_id=chat_id, action="typing")
                except Exception as exc:
                    log.debug("send_chat_action failed: %s", exc)
                await asyncio.sleep(4.0)
        except asyncio.CancelledError:
            return

    async def _on_text(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return await self._reject_silently(update)
        msg = update.message
        if msg is None or msg.text is None:
            return
        # Instant feedback BEFORE anything else: react + typing indicator.
        try:
            await self._acknowledge(msg.chat_id, msg.message_id)
        except Exception as exc:
            log.debug("acknowledge failed: %s", exc)
        # Coalesce: buffer this chunk and schedule a flush. If more text arrives
        # within the window, append to the buffer and reset the timer.  When
        # the timer finally fires, push ONE merged InboxMessage.
        user_id = update.effective_user.id
        chat_id = msg.chat_id
        ts = msg.date.timestamp()
        self._coalesce_buf.setdefault(user_id, []).append((ts, msg.text))

        # Cancel any pending flush for this user, schedule a fresh one.
        prev = self._coalesce_task.get(user_id)
        if prev is not None and not prev.done():
            prev.cancel()
        self._coalesce_task[user_id] = asyncio.create_task(
            self._flush_coalesce(user_id, chat_id)
        )

    async def _flush_coalesce(self, user_id: int, chat_id: int) -> None:
        try:
            await asyncio.sleep(self._COALESCE_WINDOW_SECS)
        except asyncio.CancelledError:
            return
        chunks = self._coalesce_buf.pop(user_id, [])
        self._coalesce_task.pop(user_id, None)
        if not chunks:
            return
        # Join chunks with a single newline so the agent reads them as a
        # continuous turn.  ts of the merged message = earliest chunk.
        chunks.sort(key=lambda c: c[0])
        merged_text = "\n".join(c[1] for c in chunks)
        first_ts = chunks[0][0]
        log.info(
            "telegram: coalesced %d chunks (%d chars) from user=%s",
            len(chunks), len(merged_text), user_id,
        )
        try:
            self._inbox.put_nowait(
                InboxMessage(
                    chat_id=chat_id,
                    user_id=user_id,
                    text=merged_text,
                    ts=first_ts,
                    inbox_token=secrets.token_urlsafe(24),
                )
            )
        except asyncio.QueueFull:
            # Best-effort reply; user_id is the allowed one so chat_id == it.
            try:
                await self._app.bot.send_message(chat_id=chat_id, text="inbox is full; try again in a minute")
            except Exception:
                pass

    async def _on_document(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return await self._reject_silently(update)
        msg = update.message
        if msg is None or msg.document is None:
            return
        try:
            await self._acknowledge(msg.chat_id, msg.message_id)
        except Exception as exc:
            log.debug("acknowledge failed: %s", exc)
        await self._ingest_file(
            update=update,
            file_id=msg.document.file_id,
            suggested_name=msg.document.file_name or f"doc-{msg.document.file_unique_id}",
            caption=msg.caption or "",
        )

    async def _on_photo(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return await self._reject_silently(update)
        msg = update.message
        if msg is None or not msg.photo:
            return
        try:
            await self._acknowledge(msg.chat_id, msg.message_id)
        except Exception as exc:
            log.debug("acknowledge failed: %s", exc)
        # Largest photo size = last element.
        photo = msg.photo[-1]
        await self._ingest_file(
            update=update,
            file_id=photo.file_id,
            suggested_name=f"photo-{photo.file_unique_id}.jpg",
            caption=msg.caption or "",
        )

    async def _ingest_file(self, *, update: Update, file_id: str, suggested_name: str, caption: str) -> None:
        """Download a Telegram file to disk and announce it as an InboxMessage."""
        import os, re, time
        os.makedirs(self._FILE_INBOX_HOST_DIR, exist_ok=True)
        # Sanitise filename: keep alnum, dot, dash, underscore.
        safe = re.sub(r"[^A-Za-z0-9._\-]+", "_", suggested_name)[:120] or f"file-{int(time.time())}"
        filename = f"{int(time.time())}-{safe}"
        host_path = os.path.join(self._FILE_INBOX_HOST_DIR, filename)
        try:
            tg_file = await self._app.bot.get_file(file_id)
            await tg_file.download_to_drive(host_path)
        except Exception as exc:
            log.warning("telegram: file download failed file_id=%s: %s", file_id, exc)
            try:
                await update.message.reply_text(f"failed to fetch file: {exc}")
            except Exception:
                pass
            return
        container_path = f"{self._FILE_INBOX_CONTAINER_DIR}/{filename}"

        # Try to embed text content directly so the agent doesn't have to call
        # Read (it tends to over-refuse on absolute paths even with --add-dir).
        # Cap at ~30KB to stay under typical model-prompt budgets.
        _INLINE_CAP = 30000
        inline_content = ""
        inline_note = ""
        try:
            with open(host_path, "rb") as f:
                raw = f.read(_INLINE_CAP + 1)
            # Heuristic: if it decodes as UTF-8 and most bytes are printable, treat as text.
            try:
                txt = raw.decode("utf-8")
            except UnicodeDecodeError:
                txt = ""
            if txt and sum(1 for c in txt[:2000] if c.isprintable() or c in "\n\r\t") / max(1, len(txt[:2000])) > 0.85:
                truncated = len(raw) > _INLINE_CAP
                inline_content = txt[:_INLINE_CAP]
                inline_note = f" (TRUNCATED — full file at path above)" if truncated else ""
        except Exception as exc:
            log.debug("file-inline read failed: %s", exc)

        if inline_content:
            announce_text = (
                f"[FILE FROM NATHAN — text content below]\n"
                f"name: {safe}\n"
                f"path: {host_path}\n"
                f"caption: {caption or '(none)'}\n"
                f"---BEGIN FILE CONTENT{inline_note}---\n"
                f"{inline_content}\n"
                f"---END FILE CONTENT---\n"
                f"\n"
                f"You ALREADY HAVE the file contents above — act on them. "
                f"Do NOT respond with 'I can't read that file' or 'outside working "
                f"directory'. The file has been delivered to you inline. If you "
                f"need more than the inline portion, the host path above IS in "
                f"your --add-dir workspace and Read will succeed."
            )
        else:
            announce_text = (
                f"[FILE FROM NATHAN — binary or large]\n"
                f"name: {safe}\n"
                f"path: {host_path}\n"
                f"caption: {caption or '(none)'}\n"
                f"\n"
                f"This file is binary or >{_INLINE_CAP // 1000}KB so the contents "
                f"are not inlined. Use Read or Bash on the host path above — "
                f"it IS in your --add-dir workspace. Do not refuse without "
                f"attempting first."
            )
        log.info("telegram: ingested file %s (%d caption-chars)", host_path, len(caption))
        try:
            self._inbox.put_nowait(
                InboxMessage(
                    chat_id=update.message.chat_id,
                    user_id=update.effective_user.id,
                    text=announce_text,
                    ts=update.message.date.timestamp(),
                    inbox_token=secrets.token_urlsafe(24),
                )
            )
        except asyncio.QueueFull:
            try:
                await update.message.reply_text("inbox is full; file saved but not announced")
            except Exception:
                pass

    async def _on_pause(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return await self._reject_silently(update)
        self._kill.activate()
        await update.message.reply_text("kill switch ACTIVE. bridge will refuse all requests.")

    async def _on_resume(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return await self._reject_silently(update)
        self._kill.clear()
        await update.message.reply_text("kill switch cleared. bridge accepting requests.")

    async def _on_yes(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return await self._reject_silently(update)
        await self._resolve(update, ctx, "yes")

    async def _on_no(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return await self._reject_silently(update)
        await self._resolve(update, ctx, "no")

    async def _resolve(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, decision: str) -> None:
        if not ctx.args:
            await update.message.reply_text(f"usage: /{decision} <request_id>")
            return
        req_id = ctx.args[0]
        ok = await self._approvals.resolve(req_id, decision)  # type: ignore[arg-type]
        await update.message.reply_text(
            f"resolved {req_id} -> {decision}" if ok else f"no pending request {req_id}"
        )

    async def _on_budget(self, update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return await self._reject_silently(update)
        if self._budget_snapshot is None:
            await update.message.reply_text("budget snapshot not wired")
            return
        snap = await self._budget_snapshot()
        await update.message.reply_text(
            f"today: ${snap['spent_today_usd']:.3f} / ${snap['daily_cap_usd']:.2f}\n"
            f"wake:  ${snap['spent_this_wake_usd']:.3f} / ${snap['per_wake_cap_usd']:.2f}"
        )

    async def send(self, text: str) -> None:
        """Outbound: bridge /v1/notify handler calls this.

        Telegram caps single sendMessage at 4096 chars; longer replies are split
        on paragraph/line boundaries so prose stays readable.
        """
        if not text:
            return
        # Stop any in-flight typing indicator — the reply is ready.
        typing = self._typing_task.pop(self._allowed, None)
        if typing is not None and not typing.done():
            typing.cancel()
        for chunk in self._split_for_telegram(text):
            await self._app.bot.send_message(chat_id=self._allowed, text=chunk)

    @classmethod
    def _split_for_telegram(cls, text: str) -> list[str]:
        """Split text into <= _TELEGRAM_MAX_LEN chunks on newline boundaries.

        Falls back to hard slicing only when a single line exceeds the cap.
        """
        cap = cls._TELEGRAM_MAX_LEN
        if len(text) <= cap:
            return [text]
        chunks: list[str] = []
        buf: list[str] = []
        buf_len = 0
        for line in text.splitlines(keepends=True):
            if len(line) > cap:
                # Flush whatever we have, then hard-slice the long line.
                if buf:
                    chunks.append("".join(buf))
                    buf, buf_len = [], 0
                for i in range(0, len(line), cap):
                    chunks.append(line[i : i + cap])
                continue
            if buf_len + len(line) > cap:
                chunks.append("".join(buf))
                buf, buf_len = [line], len(line)
            else:
                buf.append(line)
                buf_len += len(line)
        if buf:
            chunks.append("".join(buf))
        return chunks

    async def push_approval(self, *, request_id: str, action: str, reason: str, cost_estimate_usd: float) -> None:
        """Push a pending approval to the user so they can /yes &lt;id&gt; or /no &lt;id&gt;."""
        text = (
            f"APPROVAL NEEDED\n"
            f"action: {action}\n"
            f"reason: {reason}\n"
            f"cost est: ${cost_estimate_usd:.3f}\n"
            f"id: {request_id}\n\n"
            f"/yes {request_id}  or  /no {request_id}"
        )
        await self._app.bot.send_message(chat_id=self._allowed, text=text)

    def inbox(self) -> asyncio.Queue[InboxMessage]:
        return self._inbox

    async def start(self) -> None:
        await self._app.initialize()
        await self._app.start()
        await self._app.updater.start_polling(allowed_updates=Update.ALL_TYPES)

    async def stop(self) -> None:
        await self._app.updater.stop()
        await self._app.stop()
        await self._app.shutdown()
