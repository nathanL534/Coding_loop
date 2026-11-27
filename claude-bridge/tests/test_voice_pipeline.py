"""Unit tests for voice/pipeline.py — STT service selection and transport config.

No real OpenAI API calls are made; services are mocked.
Verifies that:
  - When OpenAIRealtimeSTTService is importable, _build_stt returns it.
  - The fallback path uses OpenAISTTService (whisper-1) when Realtime is absent.
  - build_voice_pipeline returns (Pipeline, PipelineTask) tuple.
  - audio_in_sample_rate is NOT set to 8000 (SmartTurn bug #3844 workaround).
  - audio_out_sample_rate is NOT set to 8000 (would misidentify TTS frame rate).
  - OpenAI TTS is constructed using the settings= keyword (not deprecated voice=).
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, call

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


# ---------------------------------------------------------------------------
# Tests for _build_stt() helper — unit-level, no pipeline construction
# ---------------------------------------------------------------------------


def test_build_stt_uses_realtime_when_available():
    """_build_stt returns an OpenAIRealtimeSTTService instance when available.

    model and noise_reduction are now passed via settings=Settings(...);
    turn_detection is still a direct kwarg (not a settings field).
    """
    from bridge.voice import pipeline as pipe_mod

    mock_instance = MagicMock(name="RealtimeInstance")
    mock_cls = MagicMock(return_value=mock_instance)

    with patch.object(pipe_mod, "_REALTIME_STT_AVAILABLE", True), \
         patch.object(pipe_mod, "_RealtimeSTT", mock_cls):
        result = pipe_mod._build_stt("sk-test")

    mock_cls.assert_called_once()
    call_kwargs = mock_cls.call_args[1]
    # turn_detection is a direct kwarg (not a Settings field).
    assert call_kwargs.get("turn_detection") is False
    # model and noise_reduction live in the settings= object.
    assert "settings" in call_kwargs, "_build_stt must pass settings= to OpenAIRealtimeSTTService"
    assert "model" not in call_kwargs, "model should be inside settings=, not a top-level kwarg"
    assert result is mock_instance


def test_build_stt_fallback_uses_whisper_when_realtime_unavailable():
    """_build_stt falls back to OpenAISTTService (whisper-1) when Realtime unavailable."""
    from bridge.voice import pipeline as pipe_mod

    mock_whisper_instance = MagicMock(name="WhisperInstance")
    mock_whisper_cls = MagicMock(return_value=mock_whisper_instance)

    with patch.object(pipe_mod, "_REALTIME_STT_AVAILABLE", False), \
         patch.object(pipe_mod, "_RealtimeSTT", None), \
         patch("pipecat.services.openai.stt.OpenAISTTService", mock_whisper_cls):
        result = pipe_mod._build_stt("sk-test")

    mock_whisper_cls.assert_called_once()
    call_kwargs = mock_whisper_cls.call_args[1]
    assert call_kwargs.get("model") == "whisper-1"
    assert result is mock_whisper_instance


# ---------------------------------------------------------------------------
# Tests for build_voice_pipeline — integration-level, pipeline is mocked
# ---------------------------------------------------------------------------


def _make_mock_transport():
    t = MagicMock()
    t.input.return_value = MagicMock()
    t.output.return_value = MagicMock()
    return t


def test_pipeline_returns_pipeline_and_task_tuple():
    """build_voice_pipeline always returns a 2-tuple (pipeline, task)."""
    from bridge.voice import pipeline as pipe_mod

    mock_stt = MagicMock(name="STTInstance")

    with patch.object(pipe_mod, "_build_stt", return_value=mock_stt), \
         patch("pipecat.pipeline.pipeline.Pipeline.__init__", return_value=None), \
         patch("pipecat.pipeline.task.PipelineTask.__init__", return_value=None):
        result = pipe_mod.build_voice_pipeline(
            transport=_make_mock_transport(),
            call_sid="CA_test_123",
            openai_api_key="sk-test",
            bridge_url="http://localhost:8765",
        )

    assert isinstance(result, tuple)
    assert len(result) == 2


def test_pipeline_does_not_set_audio_in_sample_rate_to_8000():
    """audio_in_sample_rate must NOT be 8000 (SmartTurn bug #3844).

    TwilioFrameSerializer.deserialize() upsamples 8kHz µ-law → pipeline rate.
    audio_out_sample_rate must also NOT be 8000 — setting it to 8000 causes
    the TTS to tag TTSAudioRawFrame with 8000Hz while actual PCM bytes are
    24kHz, which silences the caller.
    """
    from bridge.voice import pipeline as pipe_mod

    captured_params = {}

    def fake_task_init(self, pipeline, params=None, **kw):
        captured_params["params"] = params

    mock_stt = MagicMock(name="STTInstance")

    with patch.object(pipe_mod, "_build_stt", return_value=mock_stt), \
         patch("pipecat.pipeline.pipeline.Pipeline.__init__", return_value=None), \
         patch("pipecat.pipeline.task.PipelineTask.__init__", fake_task_init):
        pipe_mod.build_voice_pipeline(
            transport=_make_mock_transport(),
            call_sid="CA_test_789",
            openai_api_key="sk-test",
            bridge_url="http://localhost:8765",
        )

    params = captured_params.get("params")
    if params is not None:
        # audio_in_sample_rate should NOT be 8000 — breaks SmartTurn.
        assert getattr(params, "audio_in_sample_rate", 16000) != 8000, (
            "audio_in_sample_rate must not be 8000 — breaks SmartTurn (issue #3844)"
        )
        # audio_out_sample_rate should NOT be 8000 — TTS generates 24kHz PCM;
        # misidentifying it as 8000 silences the caller. The serializer handles
        # 24kHz→8kHz µ-law conversion internally via pcm_to_ulaw.
        assert getattr(params, "audio_out_sample_rate", 24000) != 8000, (
            "audio_out_sample_rate must not be 8000 — TTS outputs 24kHz PCM; "
            "TwilioFrameSerializer downsamples it to 8kHz µ-law automatically"
        )


def test_tts_constructed_with_settings_keyword():
    """OpenAI TTS must be constructed using settings=Settings(...), not deprecated voice=."""
    from bridge.voice import pipeline as pipe_mod
    from pipecat.services.openai.tts import OpenAITTSService

    captured_tts_kwargs: dict = {}

    def fake_tts_init(self, **kwargs):
        captured_tts_kwargs.update(kwargs)
        # Don't run the real init; just record kwargs.

    mock_stt = MagicMock(name="STTInstance")

    with patch.object(pipe_mod, "_build_stt", return_value=mock_stt), \
         patch("pipecat.pipeline.pipeline.Pipeline.__init__", return_value=None), \
         patch("pipecat.pipeline.task.PipelineTask.__init__", return_value=None), \
         patch("pipecat.services.openai.tts.OpenAITTSService.__init__", fake_tts_init):
        pipe_mod.build_voice_pipeline(
            transport=_make_mock_transport(),
            call_sid="CA_tts_test",
            openai_api_key="sk-test",
            bridge_url="http://localhost:8765",
            tts_voice="onyx",
        )

    # Must use the settings= keyword, not the deprecated voice= kwarg.
    assert "settings" in captured_tts_kwargs, (
        "OpenAITTSService must be constructed with settings=Settings(...)"
    )
    assert "voice" not in captured_tts_kwargs, (
        "voice= is deprecated — use settings=OpenAITTSService.Settings(voice=...)"
    )

    # Model must be gpt-4o-mini-tts (lowest-latency OpenAI TTS option).
    settings = captured_tts_kwargs["settings"]
    assert getattr(settings, "model", None) == "gpt-4o-mini-tts", (
        "TTS model must be gpt-4o-mini-tts for minimum latency"
    )

    # Voice must be onyx (unambiguously deep male — avoids gender mismatch with
    # Polly.Matthew-Generative in the TwiML greeting).
    assert getattr(settings, "voice", None) == "onyx", (
        "TTS voice must be onyx"
    )

    # instructions must be set (enables adaptive style steering on gpt-4o-mini-tts).
    instructions = getattr(settings, "instructions", None)
    assert instructions and len(instructions) > 0, (
        "TTS instructions must be set for gpt-4o-mini-tts to steer speaking style"
    )

    # text_aggregation_mode is intentionally NOT set to TOKEN — TOKEN mode caused
    # OpenAI TTS gpt-4o-mini-tts to emit silence (single tokens are too fragmentary
    # to synthesize).  Default (sentence-boundary) aggregation is used instead.


def test_build_stt_turn_detection_is_false():
    """_build_stt passes turn_detection=False to suppress OpenAI server VAD.

    Silero VAD handles endpointing; OpenAI's server VAD must be disabled.
    turn_detection=False sends 'turn_detection: null' in the session.update
    message to OpenAI, which disables server-side VAD.
    """
    from bridge.voice import pipeline as pipe_mod

    mock_instance = MagicMock(name="RealtimeInstance")
    mock_cls = MagicMock(return_value=mock_instance)

    with patch.object(pipe_mod, "_REALTIME_STT_AVAILABLE", True), \
         patch.object(pipe_mod, "_RealtimeSTT", mock_cls):
        pipe_mod._build_stt("sk-test")

    call_kwargs = mock_cls.call_args[1]
    assert call_kwargs.get("turn_detection") is False, (
        "turn_detection must be False to disable OpenAI server VAD"
    )


def test_silero_vad_params_tuned_for_telephony():
    """build_voice_pipeline uses phone-tuned Silero VAD params.

    Standard defaults (confidence=0.7, min_volume=0.6) are too strict for
    8kHz→16kHz upsampled Twilio audio, causing VAD to miss speech entirely.
    Tuned values: confidence=0.5, start_secs=0.15, stop_secs=0.4, min_volume=0.3.
    """
    from bridge.voice import pipeline as pipe_mod
    from pipecat.audio.vad.silero import SileroVADAnalyzer

    captured_silero_kwargs: dict = {}
    original_init = SileroVADAnalyzer.__init__

    def fake_silero_init(self, **kwargs):
        captured_silero_kwargs.update(kwargs)

    mock_stt = MagicMock(name="STTInstance")

    with patch.object(pipe_mod, "_build_stt", return_value=mock_stt), \
         patch("pipecat.pipeline.pipeline.Pipeline.__init__", return_value=None), \
         patch("pipecat.pipeline.task.PipelineTask.__init__", return_value=None), \
         patch("pipecat.audio.vad.silero.SileroVADAnalyzer.__init__", fake_silero_init):
        pipe_mod.build_voice_pipeline(
            transport=_make_mock_transport(),
            call_sid="CA_vad_test",
            openai_api_key="sk-test",
            bridge_url="http://localhost:8765",
        )

    params = captured_silero_kwargs.get("params")
    assert params is not None, "SileroVADAnalyzer must receive explicit VADParams for telephony"
    assert params.confidence == pytest.approx(0.5), (
        f"confidence must be 0.5 for telephony (got {params.confidence}) — "
        "default 0.7 is too strict for upsampled 8kHz Twilio audio"
    )
    assert params.min_volume == pytest.approx(0.3), (
        f"min_volume must be 0.3 for telephony (got {params.min_volume}) — "
        "default 0.6 misses quiet phone speech"
    )
    assert params.start_secs == pytest.approx(0.15), (
        f"start_secs must be 0.15 (got {params.start_secs})"
    )
    assert params.stop_secs == pytest.approx(0.4), (
        f"stop_secs must be 0.4 for telephony (got {params.stop_secs}) — "
        "longer than default to avoid cutting off mid-sentence pauses"
    )


def test_pipeline_build_stt_called_with_api_key():
    """build_voice_pipeline passes the openai_api_key to _build_stt."""
    from bridge.voice import pipeline as pipe_mod

    mock_stt = MagicMock(name="STTInstance")
    captured_args = {}

    def fake_build_stt(api_key):
        captured_args["api_key"] = api_key
        return mock_stt

    with patch.object(pipe_mod, "_build_stt", side_effect=fake_build_stt), \
         patch("pipecat.pipeline.pipeline.Pipeline.__init__", return_value=None), \
         patch("pipecat.pipeline.task.PipelineTask.__init__", return_value=None):
        pipe_mod.build_voice_pipeline(
            transport=_make_mock_transport(),
            call_sid="CA_test_key",
            openai_api_key="sk-real-key",
            bridge_url="http://localhost:8765",
        )

    assert captured_args.get("api_key") == "sk-real-key"


# ---------------------------------------------------------------------------
# Test: voice consistency — TwiML greeting and Pipecat TTS use the same gender
# ---------------------------------------------------------------------------


def test_voice_gender_consistency_twiml_greeting_and_pipecat_tts():
    """TwiML greeting (_VOICE) and Pipecat TTS default (tts_voice) must both be male.

    The TwiML greeting is rendered by Twilio Polly (Polly.Matthew-Generative — male).
    The Pipecat pipeline TTS uses OpenAI TTS (onyx — male).
    This test locks both to male voices so the caller never hears a gender switch.

    If either voice is changed, this test will catch the mismatch.
    """
    import inspect
    from bridge.twilio_gateway import _VOICE
    from bridge.voice import pipeline as pipe_mod

    # Polly male voices (Generative tier — the ones we'd ever use).
    _POLLY_MALE_GENERATIVE = {"Polly.Matthew-Generative", "Polly.Stephen-Generative", "Polly.Gregory-Generative"}
    # OpenAI TTS male voices.
    _OPENAI_MALE = {"onyx", "echo", "fable"}

    # 1. TwiML side: _VOICE must be a known male Polly voice.
    assert _VOICE in _POLLY_MALE_GENERATIVE, (
        f"_VOICE={_VOICE!r} is not in the known-male Polly Generative voice set "
        f"{_POLLY_MALE_GENERATIVE}. Update this set if you've added a new male voice, "
        f"or change _VOICE back to a male voice."
    )

    # 2. Pipeline side: the default tts_voice parameter must be a male OpenAI voice.
    sig = inspect.signature(pipe_mod.build_voice_pipeline)
    default_tts_voice = sig.parameters["tts_voice"].default
    assert default_tts_voice in _OPENAI_MALE, (
        f"build_voice_pipeline default tts_voice={default_tts_voice!r} is not in "
        f"the known-male OpenAI voice set {_OPENAI_MALE}. "
        f"Change it to 'onyx' (or another male voice) to avoid gender mismatch."
    )

    # 3. Websocket handler env-default must also be a male voice.
    import importlib, os
    from unittest.mock import patch
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("VOICE_TTS_VOICE", None)
        import bridge.voice.websocket_handler as ws_mod
        importlib.reload(ws_mod)
        ws_default = ws_mod._TTS_VOICE

    assert ws_default in _OPENAI_MALE, (
        f"websocket_handler._TTS_VOICE default={ws_default!r} is not in "
        f"the known-male OpenAI voice set {_OPENAI_MALE}. "
        f"Change VOICE_TTS_VOICE default to 'onyx'."
    )
