"""Unit tests for BridgeLLMService.

All tests mock httpx so no real network calls are made.
Tests validate:
  - Frame handling: LLMContextFrame triggers a bridge POST and emits correct frames.
  - Non-LLMContextFrame frames are passed downstream unchanged.
  - Bridge errors produce a fallback LLMTextFrame (never raise into the pipeline).
  - Empty user turn is a no-op.
  - URL construction for http+unix:// endpoints.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Make src/bridge importable.
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_context(user_text: str = "Hello bridge", system: str = "You are helpful."):
    """Build a minimal LLMContext with one user message."""
    from pipecat.processors.aggregators.llm_context import LLMContext
    ctx = LLMContext(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user_text},
        ]
    )
    return ctx


def _make_service(bridge_url: str = "http://localhost:8765") -> "BridgeLLMService":
    """Build a BridgeLLMService using batch mode (use_streaming=False).

    The original tests mock httpx.AsyncClient.post() which is the batch path.
    Streaming tests use _make_streaming_service() instead.
    """
    from bridge.voice.bridge_llm_service import BridgeLLMService
    return BridgeLLMService(
        bridge_url=bridge_url,
        task_id="voice-CA_test",
        system_prompt="test system",
        use_streaming=False,
    )


class _FrameCollector:
    """Records frames pushed by a processor under test."""

    def __init__(self):
        self.frames: list[Any] = []

    async def push_frame(self, frame, direction=None):
        self.frames.append(frame)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bridge_llm_service_success():
    """Happy path: user utterance → bridge call → response frames emitted."""
    from pipecat.frames.frames import (
        LLMContextFrame,
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        LLMTextFrame,
    )
    from bridge.voice.bridge_llm_service import BridgeLLMService

    svc = _make_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(return_value={"content": "Hello back from Claude"})

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        ctx = _make_context(user_text="What time is it?")
        frame = LLMContextFrame(context=ctx)
        from pipecat.processors.frame_processor import FrameDirection
        await svc.process_frame(frame, FrameDirection.DOWNSTREAM)

    frame_types = [type(f).__name__ for f in collector.frames]
    assert "LLMFullResponseStartFrame" in frame_types
    assert "LLMTextFrame" in frame_types
    assert "LLMFullResponseEndFrame" in frame_types

    text_frames = [f for f in collector.frames if isinstance(f, LLMTextFrame)]
    assert text_frames
    assert text_frames[0].text == "Hello back from Claude"


@pytest.mark.asyncio
async def test_bridge_llm_service_passes_non_context_frames_downstream():
    """Non-LLMContextFrame frames are forwarded without modification."""
    from pipecat.frames.frames import LLMRunFrame
    from pipecat.processors.frame_processor import FrameDirection
    from bridge.voice.bridge_llm_service import BridgeLLMService

    svc = _make_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    run_frame = LLMRunFrame()
    await svc.process_frame(run_frame, FrameDirection.DOWNSTREAM)

    assert any(f is run_frame for f in collector.frames), "LLMRunFrame should be passed downstream"


@pytest.mark.asyncio
async def test_bridge_llm_service_error_produces_fallback():
    """HTTP error from bridge should not raise — emits a fallback text frame."""
    from pipecat.frames.frames import LLMContextFrame, LLMFullResponseEndFrame, LLMTextFrame
    from pipecat.processors.frame_processor import FrameDirection
    from bridge.voice.bridge_llm_service import BridgeLLMService

    svc = _make_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=Exception("bridge unavailable"))
        mock_client_cls.return_value = mock_client

        ctx = _make_context(user_text="Hello?")
        frame = LLMContextFrame(context=ctx)
        # Should NOT raise
        await svc.process_frame(frame, FrameDirection.DOWNSTREAM)

    assert any(isinstance(f, LLMFullResponseEndFrame) for f in collector.frames)
    text_frames = [f for f in collector.frames if isinstance(f, LLMTextFrame)]
    assert text_frames
    assert "error" in text_frames[0].text.lower() or "sorry" in text_frames[0].text.lower()


@pytest.mark.asyncio
async def test_bridge_llm_service_empty_user_turn_is_noop():
    """Empty user message: no bridge call, no response frames."""
    from pipecat.frames.frames import LLMContextFrame, LLMFullResponseStartFrame
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.frame_processor import FrameDirection
    from bridge.voice.bridge_llm_service import BridgeLLMService

    svc = _make_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    ctx = LLMContext(messages=[{"role": "user", "content": "   "}])
    frame = LLMContextFrame(context=ctx)

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client_cls.return_value = mock_client
        await svc.process_frame(frame, FrameDirection.DOWNSTREAM)
        mock_client.post.assert_not_called()

    assert not any(isinstance(f, LLMFullResponseStartFrame) for f in collector.frames)


@pytest.mark.asyncio
async def test_bridge_llm_service_content_block_list():
    """Bridge response with content-block list (Anthropic style) is flattened to text."""
    from pipecat.frames.frames import LLMContextFrame, LLMTextFrame
    from pipecat.processors.frame_processor import FrameDirection
    from bridge.voice.bridge_llm_service import BridgeLLMService

    svc = _make_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(
        return_value={"content": [{"type": "text", "text": "Block reply"}]}
    )

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        ctx = _make_context(user_text="Question?")
        frame = LLMContextFrame(context=ctx)
        await svc.process_frame(frame, FrameDirection.DOWNSTREAM)

    text_frames = [f for f in collector.frames if isinstance(f, LLMTextFrame)]
    assert text_frames
    assert "Block reply" in text_frames[0].text


@pytest.mark.asyncio
async def test_bridge_llm_service_task_id_passed_in_payload():
    """The task_id is included in the POST payload for session-resume."""
    from pipecat.frames.frames import LLMContextFrame
    from pipecat.processors.frame_processor import FrameDirection
    from bridge.voice.bridge_llm_service import BridgeLLMService

    svc = BridgeLLMService(
        bridge_url="http://localhost:8765",
        task_id="voice-CA_specific",
        system_prompt=None,
        use_streaming=False,
    )
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    captured_payload: dict = {}

    async def fake_post(url, json=None, **kwargs):
        nonlocal captured_payload
        captured_payload = json or {}
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json = MagicMock(return_value={"content": "ok"})
        return mock_resp

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=fake_post)
        mock_client_cls.return_value = mock_client

        ctx = _make_context(user_text="Hi")
        frame = LLMContextFrame(context=ctx)
        await svc.process_frame(frame, FrameDirection.DOWNSTREAM)

    assert captured_payload.get("task_id") == "voice-CA_specific"
    assert captured_payload.get("prompt", "").strip() != ""


# ---------------------------------------------------------------------------
# Streaming path tests (use_streaming=True, default)
# ---------------------------------------------------------------------------


def _make_streaming_service(bridge_url: str = "http://localhost:8765") -> "BridgeLLMService":
    from bridge.voice.bridge_llm_service import BridgeLLMService
    return BridgeLLMService(
        bridge_url=bridge_url,
        task_id="voice-CA_stream",
        system_prompt="test system",
        use_streaming=True,
    )


def _make_sse_lines(*events: tuple[str, dict]) -> list[str]:
    """Build SSE lines: [(event_name, data_dict), ...]."""
    lines = []
    for event_name, data in events:
        lines.append(f"event: {event_name}")
        lines.append(f"data: {__import__('json').dumps(data)}")
        lines.append("")
    return lines


class _FakeStreamResponse:
    """Mimics httpx's async streaming response for SSE."""

    def __init__(self, sse_lines: list[str], status_code: int = 200):
        self._lines = sse_lines
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass


@pytest.mark.asyncio
async def test_streaming_emits_one_llm_text_frame_per_token():
    """Streaming path: each SSE token event becomes a separate LLMTextFrame."""
    from pipecat.frames.frames import (
        LLMContextFrame,
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        LLMTextFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection

    svc = _make_streaming_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    sse_lines = _make_sse_lines(
        ("token", {"text": "Hello "}),
        ("token", {"text": "world"}),
        ("done", {"cost_usd": 0.001, "duration_ms": 500, "model": "claude-sonnet-4-6"}),
    )
    fake_resp = _FakeStreamResponse(sse_lines)

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        # stream() is a context manager returning the fake response
        mock_stream_cm = MagicMock()
        mock_stream_cm.__aenter__ = AsyncMock(return_value=fake_resp)
        mock_stream_cm.__aexit__ = AsyncMock(return_value=False)
        mock_client.stream = MagicMock(return_value=mock_stream_cm)
        mock_client_cls.return_value = mock_client

        ctx = _make_context(user_text="Hello?")
        frame = LLMContextFrame(context=ctx)
        await svc.process_frame(frame, FrameDirection.DOWNSTREAM)

    frame_types = [type(f).__name__ for f in collector.frames]
    assert "LLMFullResponseStartFrame" in frame_types
    assert "LLMFullResponseEndFrame" in frame_types

    text_frames = [f for f in collector.frames if isinstance(f, LLMTextFrame)]
    assert len(text_frames) == 2
    assert text_frames[0].text == "Hello "
    assert text_frames[1].text == "world"


@pytest.mark.asyncio
async def test_streaming_token_order_matches_sse_order():
    """Tokens are pushed in SSE emission order."""
    from pipecat.frames.frames import LLMContextFrame, LLMTextFrame
    from pipecat.processors.frame_processor import FrameDirection

    svc = _make_streaming_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    tokens = ["one ", "two ", "three"]
    sse_lines = _make_sse_lines(
        *[("token", {"text": t}) for t in tokens],
        ("done", {"cost_usd": 0.002, "duration_ms": 800, "model": "claude-sonnet-4-6"}),
    )
    fake_resp = _FakeStreamResponse(sse_lines)

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_stream_cm = MagicMock()
        mock_stream_cm.__aenter__ = AsyncMock(return_value=fake_resp)
        mock_stream_cm.__aexit__ = AsyncMock(return_value=False)
        mock_client.stream = MagicMock(return_value=mock_stream_cm)
        mock_client_cls.return_value = mock_client

        ctx = _make_context(user_text="Count to three")
        frame = LLMContextFrame(context=ctx)
        await svc.process_frame(frame, FrameDirection.DOWNSTREAM)

    text_frames = [f for f in collector.frames if isinstance(f, LLMTextFrame)]
    assert [f.text for f in text_frames] == tokens


@pytest.mark.asyncio
async def test_streaming_error_produces_fallback_frame():
    """SSE stream HTTP error → fallback LLMTextFrame emitted."""
    from pipecat.frames.frames import LLMContextFrame, LLMTextFrame
    from pipecat.processors.frame_processor import FrameDirection

    svc = _make_streaming_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_stream_cm = MagicMock()
        mock_stream_cm.__aenter__ = AsyncMock(side_effect=Exception("connection refused"))
        mock_stream_cm.__aexit__ = AsyncMock(return_value=False)
        mock_client.stream = MagicMock(return_value=mock_stream_cm)
        mock_client_cls.return_value = mock_client

        ctx = _make_context(user_text="Will fail")
        frame = LLMContextFrame(context=ctx)
        await svc.process_frame(frame, FrameDirection.DOWNSTREAM)

    text_frames = [f for f in collector.frames if isinstance(f, LLMTextFrame)]
    assert text_frames
    assert "error" in text_frames[0].text.lower() or "sorry" in text_frames[0].text.lower()


@pytest.mark.asyncio
async def test_batch_path_still_works_when_streaming_disabled():
    """use_streaming=False falls back to POST /v1/complete (batch)."""
    from pipecat.frames.frames import LLMContextFrame, LLMTextFrame
    from pipecat.processors.frame_processor import FrameDirection
    from bridge.voice.bridge_llm_service import BridgeLLMService

    svc = BridgeLLMService(
        bridge_url="http://localhost:8765",
        task_id="voice-CA_batch",
        use_streaming=False,
    )
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(return_value={"content": "batch reply"})

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        ctx = _make_context(user_text="Batch question?")
        frame = LLMContextFrame(context=ctx)
        await svc.process_frame(frame, FrameDirection.DOWNSTREAM)

    text_frames = [f for f in collector.frames if isinstance(f, LLMTextFrame)]
    assert text_frames
    assert text_frames[0].text == "batch reply"


# ---------------------------------------------------------------------------
# Win B: Preemptive generation tests
# ---------------------------------------------------------------------------


def _make_preemptive_service() -> "BridgeLLMService":
    """Build a BridgeLLMService with preemptive_on_transcript=True (default)."""
    from bridge.voice.bridge_llm_service import BridgeLLMService
    return BridgeLLMService(
        bridge_url="http://localhost:8765",
        task_id="voice-CA_preemptive",
        system_prompt="test system",
        use_streaming=False,  # easier to test than streaming
        preemptive_on_transcript=True,
    )


@pytest.mark.asyncio
async def test_preemptive_fires_on_transcription_frame():
    """A final TranscriptionFrame starts the LLM call immediately (before UserStoppedSpeaking)."""
    from pipecat.frames.frames import (
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        LLMTextFrame,
        TranscriptionFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection

    svc = _make_preemptive_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(return_value={"content": "preemptive reply"})

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        # Send a TranscriptionFrame (final transcript) — should fire LLM.
        tf = TranscriptionFrame(text="What time is it?", user_id="user", timestamp="")
        await svc.process_frame(tf, FrameDirection.DOWNSTREAM)

        # Wait for the preemptive task to complete.
        if svc._preemptive_task and not svc._preemptive_task.done():
            await svc._preemptive_task

    # LLM should have been called.
    mock_client.post.assert_awaited_once()
    # Response frames should have been emitted.
    frame_types = [type(f).__name__ for f in collector.frames]
    assert "LLMFullResponseStartFrame" in frame_types
    assert "LLMTextFrame" in frame_types
    assert "LLMFullResponseEndFrame" in frame_types
    text_frames = [f for f in collector.frames if isinstance(f, LLMTextFrame)]
    assert text_frames[0].text == "preemptive reply"


@pytest.mark.asyncio
async def test_interruption_frame_cancels_inflight_preemptive():
    """InterruptionFrame while a preemptive task is running cancels that task."""
    import asyncio as _asyncio
    from pipecat.frames.frames import (
        InterruptionFrame,
        LLMFullResponseEndFrame,
        LLMTextFrame,
        TranscriptionFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection

    svc = _make_preemptive_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    # Build a "slow" bridge call that can be cancelled mid-flight.
    bridge_started = _asyncio.Event()
    bridge_cancelled = _asyncio.Event()

    async def slow_post(*args, **kwargs):
        bridge_started.set()
        try:
            await _asyncio.sleep(10)  # simulate slow bridge
        except _asyncio.CancelledError:
            bridge_cancelled.set()
            raise
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json = MagicMock(return_value={"content": "should not arrive"})
        return mock_resp

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=slow_post)
        mock_client_cls.return_value = mock_client

        # Fire a TranscriptionFrame — starts the preemptive task.
        tf = TranscriptionFrame(text="Cancel me please", user_id="user", timestamp="")
        await svc.process_frame(tf, FrameDirection.DOWNSTREAM)

        # Wait until the bridge call actually started.
        try:
            await _asyncio.wait_for(bridge_started.wait(), timeout=2.0)
        except _asyncio.TimeoutError:
            pass  # task may have been set up but bridge not yet called

        # Simulate user resumed speaking — InterruptionFrame cancels the call.
        interruption = InterruptionFrame()
        await svc.process_frame(interruption, FrameDirection.DOWNSTREAM)

        # After cancellation, no preemptive task should remain.
        assert svc._preemptive_task is None or svc._preemptive_task.done()

    # No "should not arrive" text frame should have been emitted.
    text_frames = [f for f in collector.frames if isinstance(f, LLMTextFrame)]
    bad_frames = [f for f in text_frames if "should not arrive" in f.text]
    assert not bad_frames, f"Cancelled text leaked through: {[f.text for f in bad_frames]}"


@pytest.mark.asyncio
async def test_llm_context_frame_deduplicated_after_preemptive():
    """LLMContextFrame with same text as preemptive turn is deduplicated (no double call)."""
    from pipecat.frames.frames import (
        LLMContextFrame,
        LLMTextFrame,
        TranscriptionFrame,
    )
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.frame_processor import FrameDirection

    svc = _make_preemptive_service()
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    call_count = 0

    async def counting_post(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json = MagicMock(return_value={"content": f"reply {call_count}"})
        return mock_resp

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=counting_post)
        mock_client_cls.return_value = mock_client

        # Fire preemptive on TranscriptionFrame.
        tf = TranscriptionFrame(text="What's the weather?", user_id="user", timestamp="")
        await svc.process_frame(tf, FrameDirection.DOWNSTREAM)

        # Wait for preemptive to finish.
        if svc._preemptive_task and not svc._preemptive_task.done():
            await svc._preemptive_task

        # Now the aggregator fires LLMContextFrame with the SAME text — must be deduplicated.
        ctx = LLMContext(messages=[
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "What's the weather?"},
        ])
        frame = LLMContextFrame(context=ctx)
        await svc.process_frame(frame, FrameDirection.DOWNSTREAM)

    # Bridge should have been called exactly ONCE (preemptive), not twice.
    assert call_count == 1, (
        f"Expected 1 bridge call (preemptive dedup), got {call_count}"
    )


@pytest.mark.asyncio
async def test_preemptive_disabled_uses_context_frame_path():
    """With preemptive_on_transcript=False, TranscriptionFrame does NOT fire LLM."""
    from pipecat.frames.frames import (
        LLMFullResponseStartFrame,
        TranscriptionFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection
    from bridge.voice.bridge_llm_service import BridgeLLMService

    svc = BridgeLLMService(
        bridge_url="http://localhost:8765",
        task_id="voice-CA_no_preemptive",
        use_streaming=False,
        preemptive_on_transcript=False,
    )
    collector = _FrameCollector()
    svc.push_frame = collector.push_frame  # type: ignore[method-assign]

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client_cls.return_value = mock_client

        tf = TranscriptionFrame(text="Hello there", user_id="user", timestamp="")
        await svc.process_frame(tf, FrameDirection.DOWNSTREAM)

    # No LLM call should have fired (no LLMFullResponseStartFrame).
    frame_types = [type(f).__name__ for f in collector.frames]
    assert "LLMFullResponseStartFrame" not in frame_types
    # No preemptive task created.
    assert svc._preemptive_task is None
