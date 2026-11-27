"""Tests for the ai_scan skill.

All external calls (bridge, Telegram) are mocked. No network access.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent.bridge_client import CompleteResult
from agent.memory.store import Layer, MemoryStore, TrustLevel
from agent.skills.ai_scan import (
    _parse_items,
    _recent_items,
    _store_item,
    _url_key,
    run_ai_scan,
)


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

_SAMPLE_DIGEST = """\
🧠 *AI scan · Apr 22 · 05:00AM CST*

1. *FlashAttention-3 lands on Hopper GPUs*  (_arXiv · high_)
   Cuts memory bandwidth by 40% on H100s — direct win for long-context inference.
   https://arxiv.org/abs/2407.08608

2. *Mistral releases Codestral Mamba*  (_GitHub · medium_)
   State-space model for code; 10x faster on long files than transformer baseline.
   https://github.com/mistralai/codestral-mamba

3. *LangGraph adds durable execution*  (_blog · medium_)
   Checkpoints mid-graph so agents survive container restarts — useful for prod.
   https://blog.langchain.dev/langgraph-durable

4. *DeepSeek-V3 beats GPT-4o on math*  (_Twitter/X · high_)
   Open-weights, Apache 2 — actually deployable. Replaces some expensive API calls.
   https://x.com/deepseek_ai/status/1234567890

5. *Sam Altman on AGI timelines*  (_contrarian · low_)
   "18 months" claim: reminder that similar predictions have failed every cycle.
   https://example.com/altman-agi
"""


@pytest.fixture
def mem(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path / "memory.sqlite")


class FakeBridge:
    """Fake BridgeClient that records calls and returns a canned digest."""

    def __init__(self, digest: str = _SAMPLE_DIGEST, raise_on_complete: bool = False):
        self.complete_calls: list[dict] = []
        self.notify_calls: list[str] = []
        self._digest = digest
        self._raise_on_complete = raise_on_complete

    async def complete(self, *, prompt: str, **kw: Any) -> CompleteResult:
        self.complete_calls.append({"prompt": prompt, **kw})
        if self._raise_on_complete:
            raise RuntimeError("bridge down")
        return CompleteResult(
            request_id="r1",
            content=self._digest,
            model="claude-3-5-sonnet",
            cost_usd=0.08,
            duration_ms=4200,
        )

    async def notify(self, text: str) -> None:
        self.notify_calls.append(text)


# ---------------------------------------------------------------------------
# Unit: _parse_items
# ---------------------------------------------------------------------------


def test_parse_items_extracts_five() -> None:
    items = _parse_items(_SAMPLE_DIGEST)
    assert len(items) == 5


def test_parse_items_correct_urls() -> None:
    items = _parse_items(_SAMPLE_DIGEST)
    urls = [u for u, _ in items]
    assert "https://arxiv.org/abs/2407.08608" in urls
    assert "https://github.com/mistralai/codestral-mamba" in urls


def test_parse_items_correct_titles() -> None:
    items = _parse_items(_SAMPLE_DIGEST)
    titles = [t for _, t in items]
    assert "FlashAttention-3 lands on Hopper GPUs" in titles


def test_parse_items_empty_string() -> None:
    assert _parse_items("") == []


def test_parse_items_no_urls() -> None:
    text = "1. *Cool paper*\n   No link here.\n"
    assert _parse_items(text) == []


# ---------------------------------------------------------------------------
# Unit: _recent_items / _store_item
# ---------------------------------------------------------------------------


def test_store_and_recall(mem: MemoryStore) -> None:
    _store_item(mem, "https://arxiv.org/abs/1234", "Great Paper", "Apr 22")
    recent = _recent_items(mem)
    assert any(url == "https://arxiv.org/abs/1234" for url, _ in recent)


def test_dedup_no_duplicate_keys(mem: MemoryStore) -> None:
    _store_item(mem, "https://example.com/a", "Title A", "Apr 22")
    _store_item(mem, "https://example.com/a", "Title A updated", "Apr 22")
    recent = _recent_items(mem)
    # Same URL — only one entry should exist.
    matching = [u for u, _ in recent if u == "https://example.com/a"]
    assert len(matching) == 1


def test_empty_store_returns_empty(mem: MemoryStore) -> None:
    assert _recent_items(mem) == []


# ---------------------------------------------------------------------------
# Integration: run_ai_scan
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_ai_scan_passes_web_tools(mem: MemoryStore) -> None:
    bc = FakeBridge()
    await run_ai_scan(bc, mem, slot="morning")
    assert bc.complete_calls, "complete() was not called"
    call = bc.complete_calls[0]
    tools = call.get("tools", [])
    tool_names = [t["name"] for t in tools]
    assert "WebSearch" in tool_names
    assert "WebFetch" in tool_names


@pytest.mark.asyncio
async def test_run_ai_scan_pushes_to_telegram(mem: MemoryStore) -> None:
    bc = FakeBridge()
    result = await run_ai_scan(bc, mem, slot="morning")
    assert result is not None
    assert bc.notify_calls, "notify() was not called"
    assert "AI scan" in bc.notify_calls[0]


@pytest.mark.asyncio
async def test_run_ai_scan_stores_items_for_dedup(mem: MemoryStore) -> None:
    bc = FakeBridge()
    await run_ai_scan(bc, mem, slot="morning")
    recent = _recent_items(mem)
    assert len(recent) > 0, "no items stored in L3 for dedup"


@pytest.mark.asyncio
async def test_run_ai_scan_includes_dedup_hints_in_prompt(mem: MemoryStore) -> None:
    # Seed some prior items.
    _store_item(mem, "https://seen.example.com/1", "Old Story", "Apr 21")
    bc = FakeBridge()
    await run_ai_scan(bc, mem, slot="morning")
    prompt = bc.complete_calls[0]["prompt"]
    assert "https://seen.example.com/1" in prompt, "dedup URL not in prompt"


@pytest.mark.asyncio
async def test_run_ai_scan_returns_none_on_bridge_failure(mem: MemoryStore) -> None:
    bc = FakeBridge(raise_on_complete=True)
    result = await run_ai_scan(bc, mem, slot="morning")
    assert result is None


@pytest.mark.asyncio
async def test_run_ai_scan_returns_none_on_empty_digest(mem: MemoryStore) -> None:
    bc = FakeBridge(digest="")
    result = await run_ai_scan(bc, mem, slot="evening")
    assert result is None


@pytest.mark.asyncio
async def test_run_ai_scan_uses_stable_task_id(mem: MemoryStore) -> None:
    bc = FakeBridge()
    await run_ai_scan(bc, mem, slot="morning")
    call = bc.complete_calls[0]
    assert call.get("task_id") == "ai-scan-morning"


@pytest.mark.asyncio
async def test_run_ai_scan_evening_slot(mem: MemoryStore) -> None:
    bc = FakeBridge()
    await run_ai_scan(bc, mem, slot="evening")
    call = bc.complete_calls[0]
    assert call.get("task_id") == "ai-scan-evening"
