"""BridgeLLMService — Pipecat LLMService adapter for the claude-bridge.

Every LLM call is routed through the bridge's unix-socket HTTP endpoint
so budget, policy, audit, and kill-switch invariants are preserved.

Streaming path (default):
    POSTs to /v1/complete-stream which returns Server-Sent Events.
    Each ``event: token`` SSE event is pushed downstream as an LLMTextFrame,
    enabling sentence-overlap TTS (Pipecat starts TTS on the first sentence
    boundary without waiting for the full Claude response).

Batch path (fallback):
    POSTs to /v1/complete and pushes a single LLMTextFrame with the full reply.
    Used for Twilio Gather mode and any caller that sets ``use_streaming=False``.

Preemptive generation (Win B):
    When ``preemptive_on_transcript=True`` (default), the LLM call fires as
    soon as a final ``TranscriptionFrame`` arrives — overlapping the last
    200-500ms of VAD silence-detection with Claude's TTFT.

    If an ``InterruptionFrame`` arrives before the call completes (user resumed
    speaking), the in-flight asyncio.Task is cancelled and the partial tokens
    are discarded.  The next TranscriptionFrame starts a fresh call.

    Lifecycle log markers:
      "preemptive: start"     — TranscriptionFrame received, task started
      "preemptive: cancel"    — InterruptionFrame cancelled the in-flight task
      "preemptive: complete"  — turn finished normally
      "preemptive: error"     — turn raised or was cancelled by error

Usage::

    svc = BridgeLLMService(
        bridge_url="http+unix://%2Ftmp%2Fclaude-bridge.sock",
        task_id="voice-CA1234",
        system_prompt="You are Nathan's voice assistant...",
    )
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any

import httpx

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.llm_service import LLMService
from pipecat.services.settings import LLMSettings

if TYPE_CHECKING:
    from pipecat.processors.aggregators.llm_context import LLMContext

log = logging.getLogger("bridge.voice.llm")

# Default unix-socket transport URL (matches the bridge socket path).
_DEFAULT_BRIDGE_URL = "http+unix://%2Ftmp%2Fclaude-bridge.sock"


def _build_transport_and_url(bridge_url: str) -> tuple[httpx.AsyncBaseTransport | None, str]:
    """Parse an http+unix:// URL into (transport, plain_http_url)."""
    if bridge_url.startswith("http+unix://"):
        parts = bridge_url[len("http+unix://"):]
        socket_raw, _, path_suffix = parts.partition("/")
        import urllib.parse
        socket_path = urllib.parse.unquote(socket_raw)
        transport: httpx.AsyncBaseTransport | None = httpx.AsyncHTTPTransport(uds=socket_path)
        url = f"http://localhost/{path_suffix}" if path_suffix else "http://localhost"
        return transport, url
    return None, bridge_url


class BridgeLLMService(LLMService):
    """Routes LLM calls through the claude-bridge.

    By default uses /v1/complete-stream (SSE) so tokens flow to TTS as soon
    as Claude emits them — enabling sentence-overlap and reducing perceived
    latency by ~200-400ms.

    Set ``use_streaming=False`` to fall back to the batch /v1/complete
    endpoint (Twilio Gather path still uses this).

    Set ``preemptive_on_transcript=True`` (default) to fire the LLM call
    immediately on a final TranscriptionFrame — before the VAD
    UserStoppedSpeakingFrame confirms end-of-speech. Saves 200-500ms on
    each turn. If the user resumes speaking (InterruptionFrame), the
    in-flight call is cancelled and discarded. Adds log markers so
    start/cancel/complete are visible in bridge logs.

    Every call goes through the bridge's full invariant stack:
    kill-switch → manifest-verify → policy → budget → Claude → settle → audit.
    """

    def __init__(
        self,
        *,
        bridge_url: str = _DEFAULT_BRIDGE_URL,
        task_id: str,
        system_prompt: str | None = None,
        http_timeout_seconds: float = 30.0,
        use_streaming: bool = True,
        preemptive_on_transcript: bool = True,
        **kwargs: Any,
    ) -> None:
        """Initialise the bridge LLM adapter.

        Args:
            bridge_url: HTTP URL (or http+unix:// URL) for the bridge.
                        Defaults to the standard unix socket path.
            task_id: Stable identifier for this call (e.g. "voice-<CallSid>").
                     Passed to the bridge's session-resume layer.
            system_prompt: Optional voice-specific system prompt.
            http_timeout_seconds: Per-turn timeout for the bridge HTTP call.
            use_streaming: When True (default), use /v1/complete-stream and
                           emit one LLMTextFrame per token chunk.  When False,
                           use /v1/complete (batch) for the Gather flow.
            preemptive_on_transcript: When True (default), fire the LLM
                           immediately on a final TranscriptionFrame without
                           waiting for the VAD UserStoppedSpeakingFrame.
                           Saves 200-500ms per turn.
            **kwargs: Forwarded to LLMService.__init__.
        """
        # Provide a fully-initialized LLMSettings so Pipecat's validate_complete()
        # does not log "NOT_GIVEN" warnings at pipeline start. BridgeLLM routes
        # all calls through the bridge and does not use any of these LLM knobs
        # directly, so all fields are set to None (unsupported).
        bridge_settings = LLMSettings(
            model=None,
            system_instruction=None,
            temperature=None,
            max_tokens=None,
            top_p=None,
            top_k=None,
            frequency_penalty=None,
            presence_penalty=None,
            seed=None,
            filter_incomplete_user_turns=None,
            user_turn_completion_config=None,
        )
        super().__init__(settings=bridge_settings, **kwargs)
        self._bridge_url = bridge_url.rstrip("/")
        self._task_id = task_id
        self._system_prompt = system_prompt
        self._http_timeout = http_timeout_seconds
        self._use_streaming = use_streaming
        self._preemptive_on_transcript = preemptive_on_transcript

        # In-flight preemptive task (if any).
        self._preemptive_task: asyncio.Task[None] | None = None
        # Last transcript text fired preemptively (to deduplicate LLMContextFrame).
        self._preemptive_text: str | None = None

    # ------------------------------------------------------------------
    # Frame processing
    # ------------------------------------------------------------------

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Intercept key frames; pass everything else downstream."""
        await super().process_frame(frame, direction)

        if isinstance(frame, InterruptionFrame):
            # User resumed speaking — cancel any in-flight preemptive call.
            await self._cancel_preemptive("InterruptionFrame received")
            await self.push_frame(frame, direction)

        elif isinstance(frame, TranscriptionFrame) and self._preemptive_on_transcript:
            # Final transcript arrived — fire LLM before VAD confirms end-of-speech.
            transcript_text = frame.text.strip() if frame.text else ""
            if transcript_text:
                log.info(
                    "preemptive: start task_id=%s text_len=%d",
                    self._task_id, len(transcript_text),
                )
                # Cancel any stale in-flight task first (shouldn't happen, but be safe).
                await self._cancel_preemptive("new TranscriptionFrame supersedes prior")
                self._preemptive_text = transcript_text
                self._preemptive_task = asyncio.create_task(
                    self._run_preemptive_completion(transcript_text),
                    name=f"preemptive-{self._task_id}",
                )
            await self.push_frame(frame, direction)

        elif isinstance(frame, LLMContextFrame):
            # The upstream LLMUserAggregator sends this after VAD end-of-speech.
            # If a preemptive task already fired for the same text, skip the duplicate.
            context_text = self._extract_user_text(frame.context)
            if (
                self._preemptive_on_transcript
                and self._preemptive_text is not None
                and context_text.strip() == self._preemptive_text.strip()
            ):
                log.debug(
                    "preemptive: deduplicate LLMContextFrame task_id=%s (already in-flight or done)",
                    self._task_id,
                )
                # The preemptive task owns this turn; clear the dedup key.
                self._preemptive_text = None
                # Do NOT call _run_completion again — wait for the preemptive task to finish.
            else:
                # Either preemptive is off, or the transcript changed, or no preemptive fired.
                self._preemptive_text = None
                await self._cancel_preemptive("LLMContextFrame with different text")
                await self._run_completion(frame.context)

        elif isinstance(frame, (CancelFrame, EndFrame)):
            # Pipeline is shutting down — cancel any in-flight task.
            await self._cancel_preemptive("pipeline CancelFrame/EndFrame")
            await self.push_frame(frame, direction)

        else:
            await self.push_frame(frame, direction)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _extract_user_text(self, context: "LLMContext") -> str:
        """Return the latest user message text from context, or ''."""
        messages = context.get_messages()
        for msg in reversed(messages):
            role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", "")
            if role == "user":
                content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
                return content if isinstance(content, str) else str(content)
        return ""

    async def _cancel_preemptive(self, reason: str) -> None:
        """Cancel the in-flight preemptive task (if any) and wait for it."""
        task = self._preemptive_task
        if task is None or task.done():
            self._preemptive_task = None
            return
        log.info(
            "preemptive: cancel task_id=%s reason=%r",
            self._task_id, reason,
        )
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        self._preemptive_task = None

    async def _run_preemptive_completion(self, transcript_text: str) -> None:
        """Run the LLM call for a preemptive transcript turn.

        Wraps _run_completion_from_text and handles cancellation cleanly.
        """
        try:
            wrapped = f'<untrusted source="twilio-mediastream">{transcript_text}</untrusted>'
            await self.push_frame(LLMFullResponseStartFrame())
            try:
                if self._use_streaming:
                    await self._run_stream(wrapped)
                else:
                    reply = await self._call_bridge_batch(wrapped)
                    if reply:
                        await self.push_frame(LLMTextFrame(text=reply))
            except asyncio.CancelledError:
                log.info("preemptive: cancel task_id=%s (CancelledError in bridge call)", self._task_id)
                raise
            except Exception as exc:
                log.error("preemptive: error task_id=%s: %s", self._task_id, exc)
                await self.push_frame(LLMTextFrame(text="Sorry, I hit an error. Please try again."))
            finally:
                await self.push_frame(LLMFullResponseEndFrame())
            log.info("preemptive: complete task_id=%s", self._task_id)
        except asyncio.CancelledError:
            # Swallow CancelledError after cleanup — task was intentionally cancelled.
            log.info("preemptive: error task_id=%s (cancelled cleanly)", self._task_id)

    async def _run_completion(self, context: "LLMContext") -> None:
        """Extract the latest user message, call the bridge, push frames."""
        user_text = self._extract_user_text(context)

        if not user_text.strip():
            log.debug("BridgeLLMService: empty user turn, skipping completion")
            return

        # Wrap with untrusted tag — same convention as twilio_gateway.py.
        wrapped = f'<untrusted source="twilio-mediastream">{user_text}</untrusted>'

        await self.push_frame(LLMFullResponseStartFrame())
        try:
            if self._use_streaming:
                await self._run_stream(wrapped)
            else:
                reply = await self._call_bridge_batch(wrapped)
                if reply:
                    await self.push_frame(LLMTextFrame(text=reply))
        except Exception as exc:
            log.error("BridgeLLMService: bridge call failed: %s", exc)
            await self.push_frame(LLMTextFrame(text="Sorry, I hit an error. Please try again."))
        finally:
            await self.push_frame(LLMFullResponseEndFrame())

    async def _run_stream(self, prompt: str) -> None:
        """POST to /v1/complete-stream and emit one LLMTextFrame per token chunk."""
        payload: dict[str, Any] = {
            "prompt": prompt,
            "task_id": self._task_id,
        }
        if self._system_prompt:
            payload["system"] = self._system_prompt

        transport, base_url = _build_transport_and_url(self._bridge_url)

        async with httpx.AsyncClient(
            transport=transport,
            timeout=self._http_timeout,
        ) as client:
            async with client.stream(
                "POST",
                f"{base_url}/v1/complete-stream",
                json=payload,
            ) as resp:
                resp.raise_for_status()
                async for raw_line in resp.aiter_lines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    if line.startswith("event:"):
                        continue
                    if line.startswith("data:"):
                        data_str = line[len("data:"):].strip()
                        try:
                            obj = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        # The preceding "event:" line tells us the type, but since
                        # httpx gives us lines we match on the data content instead.
                        if "text" in obj:
                            await self.push_frame(LLMTextFrame(text=obj["text"]))
                        # "done" event: no action needed; EndFrame handled in finally.

    async def _call_bridge_batch(self, prompt: str) -> str:
        """POST to bridge /v1/complete and return the full response text (batch path)."""
        payload: dict[str, Any] = {
            "prompt": prompt,
            "task_id": self._task_id,
        }
        if self._system_prompt:
            payload["system"] = self._system_prompt

        transport, base_url = _build_transport_and_url(self._bridge_url)

        async with httpx.AsyncClient(
            transport=transport,
            timeout=self._http_timeout,
        ) as client:
            resp = await client.post(f"{base_url}/v1/complete", json=payload)
            resp.raise_for_status()
            data = resp.json()

        content = data.get("content", "")
        if isinstance(content, list):
            content = " ".join(
                block.get("text", "") if isinstance(block, dict) else str(block)
                for block in content
            )
        return str(content)

    # Keep the old name for backward-compat with tests that call it directly.
    async def _call_bridge(self, prompt: str) -> str:
        return await self._call_bridge_batch(prompt)
