"""Pipeline factory — wires Silero VAD + OpenAI Realtime STT + BridgeLLM + OpenAI TTS.

STT uses OpenAI Realtime WebSocket (gpt-4o-transcribe) for sub-300ms transcript
latency. Falls back to Whisper batch if the Realtime class is unavailable.
The LLM slot is filled by BridgeLLMService so every turn goes through the
claude-bridge policy/budget/audit stack.

Usage::

    pipeline, task = build_voice_pipeline(
        transport=transport,
        call_sid="CA1234",
        openai_api_key=os.environ["OPENAI_API_KEY"],
        bridge_url="http+unix://%2Ftmp%2Fclaude-bridge.sock",
        tts_voice="onyx",
    )
    runner = PipelineRunner(handle_sigint=False, force_gc=True)
    await runner.run(task)
"""
from __future__ import annotations

import logging
import os
from typing import Any

log = logging.getLogger("bridge.voice.pipeline")

_VOICE_SYSTEM_PROMPT = (
    "You are Nathan's personal AI agent reached via a phone call. "
    "Respond in one or two short sentences, under 40 words. "
    "Do not use markdown, bullet points, or code. "
    "Keep answers warm and conversational. "
    "If you cannot answer, say so briefly and offer to help another way."
)

# Attempt to import Realtime STT; fall back to batch Whisper if unavailable.
try:
    from pipecat.services.openai.stt import OpenAIRealtimeSTTService as _RealtimeSTT
    _REALTIME_STT_AVAILABLE = True
except ImportError:
    _RealtimeSTT = None  # type: ignore[assignment,misc]
    _REALTIME_STT_AVAILABLE = False
    log.warning(
        "OpenAIRealtimeSTTService not available in installed pipecat — "
        "falling back to Whisper batch STT."
    )


def _build_stt(api_key: str) -> Any:
    """Return the best available STT service for the installed pipecat version.

    Prefers OpenAIRealtimeSTTService (gpt-4o-transcribe, WebSocket, ~300ms
    latency). Falls back to OpenAISTTService (whisper-1, HTTP batch, ~400-800ms)
    if the Realtime class is not importable.

    turn_detection=False keeps local Silero VAD in the loop — the Realtime
    WebSocket streams audio and emits transcripts but does NOT drive
    endpointing. Only final TranscriptionFrame events (not InterimTranscriptionFrame)
    trigger an LLM call, which is the default Pipecat behaviour.
    """
    if _REALTIME_STT_AVAILABLE:
        log.info("STT: using OpenAIRealtimeSTTService (gpt-4o-transcribe)")
        return _RealtimeSTT(
            api_key=api_key,
            # Disable the Realtime API's own VAD — Silero handles endpointing.
            turn_detection=False,
            settings=_RealtimeSTT.Settings(
                model="gpt-4o-transcribe",
                # Far-field noise reduction suits telephony microphones.
                noise_reduction="far_field",
            ),
        )
    else:
        from pipecat.services.openai.stt import OpenAISTTService
        log.info("STT: using OpenAISTTService (whisper-1) — Realtime class unavailable")
        return OpenAISTTService(
            api_key=api_key,
            model="whisper-1",
        )


def build_voice_pipeline(
    *,
    transport: Any,
    call_sid: str,
    openai_api_key: str,
    bridge_url: str,
    tts_voice: str = "onyx",
    system_prompt: str | None = None,
) -> tuple[Any, Any]:
    """Build and return a (Pipeline, PipelineTask) for a single call.

    Args:
        transport: FastAPIWebsocketTransport instance for this connection.
        call_sid: Twilio CallSid — used as the session key in the bridge.
        openai_api_key: OpenAI API key for STT and TTS.
        bridge_url: Bridge endpoint (http+unix:// or plain http://).
        tts_voice: OpenAI TTS voice name.
        system_prompt: Override the default voice system prompt.

    Returns:
        (pipeline, task) — pass task to PipelineRunner.run().
    """
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.task import PipelineParams, PipelineTask
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.services.openai.tts import OpenAITTSService
    from pipecat.services.tts_service import TextAggregationMode

    from .bridge_llm_service import BridgeLLMService

    system = system_prompt or _VOICE_SYSTEM_PROMPT
    task_id = f"voice-{call_sid}"

    stt = _build_stt(openai_api_key)

    llm = BridgeLLMService(
        bridge_url=bridge_url,
        task_id=task_id,
        system_prompt=system,
    )

    # gpt-4o-mini-tts: the default model in this Pipecat version and the lowest-
    # latency OpenAI TTS option.  onyx is a deep, unambiguously male voice that
    # matches the Polly.Matthew-Generative TwiML greeting for a consistent sound.
    # instructions: steers the model toward a faster, phone-call speaking style.
    # Default sentence-boundary aggregation — TOKEN mode caused OpenAI TTS to
    # emit silence (single tokens are too fragmentary to synthesize).
    tts = OpenAITTSService(
        api_key=openai_api_key,
        settings=OpenAITTSService.Settings(
            model="gpt-4o-mini-tts",
            voice=tts_voice,
            instructions=(
                "Speak in a warm, conversational tone like a friend on a phone call. "
                "Keep a natural pace — clear but not slow."
            ),
        ),
    )

    context = LLMContext(
        messages=[{"role": "system", "content": system}],
    )
    from pipecat.audio.vad.vad_analyzer import VADParams

    # Tuned for 8kHz→16kHz upsampled telephony audio (Twilio µ-law).
    # Lower confidence + min_volume catches quieter phone speech;
    # longer stop_secs avoids cutting off mid-sentence pauses.
    _telephony_vad_params = VADParams(
        confidence=0.5,
        start_secs=0.15,
        stop_secs=0.4,
        min_volume=0.3,
    )
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(params=_telephony_vad_params),
        ),
    )

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            user_aggregator,
            llm,
            tts,
            transport.output(),
            assistant_aggregator,
        ]
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            # audio_in_sample_rate: intentionally left at default (16000).
            # Setting it to 8000 breaks SmartTurn (pipecat issue #3844).
            # TwilioFrameSerializer.deserialize() upsamples Twilio's 8kHz µ-law
            # to the pipeline input rate automatically via ulaw_to_pcm.
            #
            # audio_out_sample_rate: left at default (24000) so OpenAI TTS
            # generates correctly tagged 24kHz PCM frames. TwilioFrameSerializer
            # .serialize() then downsamples 24kHz PCM → 8kHz µ-law for Twilio
            # via pcm_to_ulaw with its internal stream resampler. Setting this
            # to 8000 caused TTS to tag frames as 8kHz while the actual PCM
            # bytes were 24kHz — the rate mismatch silenced the caller.
            enable_metrics=True,
        ),
    )

    return pipeline, task
