"""Tests that the listen() loop wires memory into /v1/complete calls.

Uses a fake BridgeClient and an in-memory MemoryStore so no network or disk
I/O is required.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from agent.bridge_client import CompleteResult
from agent.memory.store import Layer, MemoryStore, TrustLevel


# ---- helpers ----

@dataclass
class _FakeBridge:
    """Delivers one message then blocks forever (simulates long-poll)."""
    _messages: list[dict] = field(default_factory=list)
    complete_calls: list[dict] = field(default_factory=list)
    notify_calls: list[str] = field(default_factory=list)
    _delivered: int = 0

    def push(self, msg: dict) -> None:
        self._messages.append(msg)

    async def inbox(self, timeout: float = 25.0) -> dict | None:
        if self._delivered < len(self._messages):
            m = self._messages[self._delivered]
            self._delivered += 1
            return m
        # Raise CancelledError to let the test abort the loop cleanly.
        raise asyncio.CancelledError

    async def complete(self, *, prompt: str, system: str | None = None, **kw: Any) -> CompleteResult:
        self.complete_calls.append({"prompt": prompt, "system": system, **kw})
        return CompleteResult(
            request_id="r1",
            content="Hello from Claude",
            model="claude-test",
            cost_usd=0.01,
            duration_ms=10,
        )

    async def notify(self, text: str) -> None:
        self.notify_calls.append(text)

    async def close(self) -> None:
        pass


def _make_store(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path / "memory.db")


async def _run_one_message(
    tmp_path: Path, msg: dict, *, pre_seed: "callable[[MemoryStore], None] | None" = None
) -> tuple[_FakeBridge, MemoryStore]:
    """Run the listen loop for exactly one message.

    Returns the fake bridge (for assertions on calls) and a *fresh* MemoryStore
    re-opened from the same DB file (so the listen loop's close() doesn't affect it).
    """
    db_path = tmp_path / "memory.db"
    store = MemoryStore(db_path)
    if pre_seed is not None:
        pre_seed(store)
    store.close()  # close so listen() can open it without contention

    fb = _FakeBridge()
    fb.push(msg)

    import agent.main as main_mod

    def _open_fake_store() -> MemoryStore:
        return MemoryStore(db_path)

    with patch.object(main_mod, "BridgeClient", return_value=fb):
        with patch.object(main_mod, "_open_store", side_effect=_open_fake_store):
            try:
                await main_mod.listen()
            except asyncio.CancelledError:
                pass

    # Re-open for assertions (the listen loop closed its own handle).
    result_store = MemoryStore(db_path)
    return fb, result_store


# ---- tests ----

async def test_complete_called_with_user_tag(tmp_path: Path) -> None:
    msg = {"text": "What is my name?", "chat_id": "999", "ts": 1_700_000_000.0}
    fb, store = await _run_one_message(tmp_path, msg)
    store.close()

    assert len(fb.complete_calls) == 1
    assert "<user>What is my name?</user>" in fb.complete_calls[0]["prompt"]


async def test_task_id_uses_chat_id(tmp_path: Path) -> None:
    msg = {"text": "hello", "chat_id": "42", "ts": 1_700_000_000.0}
    fb, store = await _run_one_message(tmp_path, msg)
    store.close()

    assert fb.complete_calls[0]["task_id"] == "tg-42"


async def test_l2_entry_appears_in_system_segments(tmp_path: Path) -> None:
    # Pre-seed an L2 user fact. The FTS query must contain a word that actually
    # appears in the stored content (FTS5 phrase-match is literal).
    def seed(s: MemoryStore) -> None:
        s.put(
            layer=Layer.L2,
            trust=TrustLevel.SYSTEM,
            key="name",
            content="Nathan Lee",
        )

    # "Nathan" appears verbatim in the stored content, so FTS5 will match it.
    msg = {"text": "Nathan", "chat_id": "1", "ts": 1_700_000_000.0}
    fb, store = await _run_one_message(tmp_path, msg, pre_seed=seed)
    store.close()

    call = fb.complete_calls[0]
    system = call.get("system") or ""
    assert "Nathan Lee" in system


async def test_two_l4_entries_stored_after_turn(tmp_path: Path) -> None:
    msg = {"text": "remember this", "chat_id": "7", "ts": 1_700_000_000.0}
    fb, store = await _run_one_message(tmp_path, msg)

    l4_entries = store.list_layer(Layer.L4, limit=10)
    store.close()

    assert len(l4_entries) == 2
    all_tags = [tag for e in l4_entries for tag in e.tags]
    assert "role:user" in all_tags
    assert "role:assistant" in all_tags


async def test_user_l4_content_is_original_message(tmp_path: Path) -> None:
    msg = {"text": "original text here", "chat_id": "3", "ts": 1_700_000_000.0}
    fb, store = await _run_one_message(tmp_path, msg)

    l4_entries = store.list_layer(Layer.L4)
    store.close()

    user_entries = [e for e in l4_entries if e.trust == TrustLevel.USER]
    assert len(user_entries) == 1
    assert user_entries[0].content == "original text here"


async def test_assistant_l4_content_is_reply(tmp_path: Path) -> None:
    msg = {"text": "hi", "chat_id": "5", "ts": 1_700_000_000.0}
    fb, store = await _run_one_message(tmp_path, msg)

    l4_entries = store.list_layer(Layer.L4)
    store.close()

    asst_entries = [e for e in l4_entries if e.trust == TrustLevel.SYSTEM]
    assert len(asst_entries) == 1
    assert asst_entries[0].content == "Hello from Claude"
