"""Tests for bridge.claude_client.ClaudeClient session-resume behaviour.

All subprocess spawns are mocked — no real CLI invocations.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bridge.claude_client import ClaudeClient, ClaudeSubprocessError, _should_resume
from bridge.sessions import SessionStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fake_proc(stdout: bytes, returncode: int = 0, stderr: bytes = b"") -> MagicMock:
    """Build a mock asyncio subprocess that returns canned stdout/stderr."""
    proc = MagicMock()
    proc.returncode = returncode
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.kill = MagicMock()
    proc.wait = AsyncMock(return_value=None)
    return proc


def _ok_json(session_id: str = "test-session-id", content: str = "hello") -> bytes:
    """Minimal valid claude -p --output-format json response."""
    return json.dumps({
        "type": "result",
        "result": content,
        "model": "claude-haiku-4-5",
        "total_cost_usd": 0.001,
        "duration_ms": 500,
        "session_id": session_id,
    }).encode()


def _make_client(tmp_path: Path) -> ClaudeClient:
    store = SessionStore(path=tmp_path / "sessions.json")
    return ClaudeClient(cli_path="/fake/claude", timeout_seconds=30, session_store=store)


# ---------------------------------------------------------------------------
# _should_resume unit tests
# ---------------------------------------------------------------------------


def test_should_resume_none_returns_false() -> None:
    assert _should_resume(None) is False


def test_should_resume_empty_string_returns_false() -> None:
    assert _should_resume("") is False


def test_should_resume_smoke_returns_false() -> None:
    assert _should_resume("smoke") is False


def test_should_resume_heartbeat_returns_false() -> None:
    assert _should_resume("heartbeat-42") is False
    assert _should_resume("heartbeat-0") is False


def test_should_resume_tg_chat_id_returns_true() -> None:
    assert _should_resume("tg-12345678") is True


def test_should_resume_voice_call_sid_returns_true() -> None:
    assert _should_resume("voice-CAabc123") is True


# ---------------------------------------------------------------------------
# Test: first call with resumable task_id creates a new session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_call_creates_session(tmp_path: Path) -> None:
    """complete(task_id='tg-123') on first call mints a session_id and stores it."""
    client = _make_client(tmp_path)
    session_id = "aaaaaaaa-1111-1111-1111-aaaaaaaaaaaa"
    proc = _fake_proc(_ok_json(session_id=session_id))

    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        result = await client.complete(
            prompt="hello",
            model="claude-haiku-4-5",
            task_id="tg-123",
        )

    # --session-id must have been passed (first turn).
    call_argv = list(mock_exec.call_args[0])
    assert "--session-id" in call_argv
    assert "--resume" not in call_argv

    # Session stored under task_id.
    stored = await client._sessions.get("tg-123")
    assert stored == session_id

    assert result.content == "hello"


# ---------------------------------------------------------------------------
# Test: second call with same task_id uses --resume
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_second_call_resumes_session(tmp_path: Path) -> None:
    """complete(task_id='tg-123') on second call passes --resume <session_id>."""
    client = _make_client(tmp_path)
    session_id = "bbbbbbbb-2222-2222-2222-bbbbbbbbbbbb"

    # Pre-populate the session store as if a prior call already ran.
    await client._sessions.set("tg-123", session_id)

    proc = _fake_proc(_ok_json(session_id=session_id))
    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        await client.complete(
            prompt="follow up",
            model="claude-haiku-4-5",
            task_id="tg-123",
        )

    call_argv = list(mock_exec.call_args[0])
    assert "--resume" in call_argv
    idx = call_argv.index("--resume")
    assert call_argv[idx + 1] == session_id
    assert "--session-id" not in call_argv


# ---------------------------------------------------------------------------
# Test: smoke task_id never resumes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_smoke_task_id_never_resumes(tmp_path: Path) -> None:
    """complete(task_id='smoke') never adds --session-id or --resume flags."""
    client = _make_client(tmp_path)
    proc = _fake_proc(_ok_json())

    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        await client.complete(
            prompt="health check",
            model="claude-haiku-4-5",
            task_id="smoke",
        )

    call_argv = list(mock_exec.call_args[0])
    assert "--session-id" not in call_argv
    assert "--resume" not in call_argv

    # Nothing stored.
    assert await client._sessions.get("smoke") is None


# ---------------------------------------------------------------------------
# Test: heartbeat-* task_id never resumes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_heartbeat_task_id_never_resumes(tmp_path: Path) -> None:
    """complete(task_id='heartbeat-42') never passes session flags."""
    client = _make_client(tmp_path)
    proc = _fake_proc(_ok_json())

    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        await client.complete(
            prompt="wake",
            model="claude-haiku-4-5",
            task_id="heartbeat-42",
        )

    call_argv = list(mock_exec.call_args[0])
    assert "--session-id" not in call_argv
    assert "--resume" not in call_argv
    assert await client._sessions.get("heartbeat-42") is None


# ---------------------------------------------------------------------------
# Test: None task_id never resumes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_none_task_id_never_resumes(tmp_path: Path) -> None:
    """complete() with no task_id spawns a fresh session."""
    client = _make_client(tmp_path)
    proc = _fake_proc(_ok_json())

    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        await client.complete(prompt="plain", model="claude-haiku-4-5")

    call_argv = list(mock_exec.call_args[0])
    assert "--session-id" not in call_argv
    assert "--resume" not in call_argv


# ---------------------------------------------------------------------------
# Test: fallback to fresh session on "session not found" error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_falls_back_on_session_not_found(tmp_path: Path) -> None:
    """When CLI returns 'session not found', retries with a fresh argv."""
    client = _make_client(tmp_path)
    old_session_id = "cccccccc-3333-3333-3333-cccccccccccc"
    await client._sessions.set("tg-789", old_session_id)

    fail_proc = _fake_proc(
        stdout=b"",
        returncode=1,
        stderr=b"Error: session not found: cccccccc-3333-3333-3333-cccccccccccc",
    )
    fresh_session_id = "dddddddd-4444-4444-4444-dddddddddddd"
    ok_proc = _fake_proc(_ok_json(session_id=fresh_session_id))

    call_count = 0

    async def fake_exec(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return fail_proc
        return ok_proc

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = await client.complete(
            prompt="retry me",
            model="claude-haiku-4-5",
            task_id="tg-789",
        )

    assert call_count == 2
    # After fallback, the new session replaces the old one.
    stored = await client._sessions.get("tg-789")
    assert stored == fresh_session_id
    assert result.content == "hello"


# ---------------------------------------------------------------------------
# Test: non-session error does NOT retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_session_error_raises_immediately(tmp_path: Path) -> None:
    """A subprocess error unrelated to sessions raises ClaudeSubprocessError directly."""
    client = _make_client(tmp_path)
    proc = _fake_proc(
        stdout=b"",
        returncode=1,
        stderr=b"Error: model not found",
    )

    call_count = 0

    async def fake_exec(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return proc

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        with pytest.raises(ClaudeSubprocessError, match="model not found"):
            await client.complete(
                prompt="oops",
                model="bad-model",
                task_id="tg-999",
            )

    # No retry for a non-session error.
    assert call_count == 1


# ---------------------------------------------------------------------------
# Test: ClaudeResult fields are correctly populated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_result_fields_populated(tmp_path: Path) -> None:
    """ClaudeResult.content/model/cost_usd/duration_ms are read from JSON."""
    client = _make_client(tmp_path)
    payload = json.dumps({
        "result": "the answer",
        "model": "claude-sonnet-4-6",
        "total_cost_usd": 0.042,
        "duration_ms": 1234,
        "session_id": "eeeeeeee-5555-5555-5555-eeeeeeeeeeee",
    }).encode()
    proc = _fake_proc(payload)

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        result = await client.complete(prompt="q", model="claude-sonnet-4-6")

    assert result.content == "the answer"
    assert result.model == "claude-sonnet-4-6"
    assert result.cost_usd == pytest.approx(0.042)
    assert result.duration_ms == 1234


# ---------------------------------------------------------------------------
# stream_complete tests
# ---------------------------------------------------------------------------


def _stream_lines(*json_objs) -> bytes:
    """Build a fake stream-json stdout: one JSON object per line."""
    return b"\n".join(json.dumps(o).encode() for o in json_objs) + b"\n"


def _fake_stream_proc(lines: bytes, returncode: int = 0, stderr: bytes = b"") -> MagicMock:
    """Return a mock process whose stdout yields lines one at a time."""
    import io

    class _FakeStreamReader:
        def __init__(self, data: bytes):
            self._lines = data.splitlines(keepends=True)
            self._idx = 0

        async def readline(self):
            if self._idx >= len(self._lines):
                return b""
            line = self._lines[self._idx]
            self._idx += 1
            return line

    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = _FakeStreamReader(lines)
    proc.communicate = AsyncMock(return_value=(b"", stderr))
    proc.kill = MagicMock()
    proc.wait = AsyncMock(return_value=None)
    return proc


@pytest.mark.asyncio
async def test_stream_complete_yields_text_then_usage(tmp_path: Path) -> None:
    """stream_complete yields per-token stream_event deltas (not assistant batches), then usage.

    With --include-partial-messages the CLI emits stream_event lines per token.
    The batched assistant event is suppressed when deltas were already yielded.
    """
    client = _make_client(tmp_path)

    stdout = _stream_lines(
        {"type": "system", "subtype": "init", "session_id": "s1"},
        # Per-token stream_event deltas (emitted as tokens generate).
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "Hello "},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "world"},
            },
        },
        # Batched assistant event — must be SUPPRESSED because deltas came first.
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "text", "text": "Hello world"}],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "result": "Hello world",
            "total_cost_usd": 0.003,
            "model": "claude-sonnet-4-6",
            "session_id": "s1",
        },
    )

    proc = _fake_stream_proc(stdout, returncode=0)
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        events = []
        async for event_type, payload in client.stream_complete(
            prompt="hi",
            model="claude-sonnet-4-6",
            task_id=None,
        ):
            events.append((event_type, payload))

    text_events = [(t, p) for t, p in events if t == "text"]
    usage_events = [(t, p) for t, p in events if t == "usage"]

    # Must have MULTIPLE token events (per-token streaming, not one big batch).
    assert len(text_events) == 2, (
        f"Expected 2 per-token text events, got {len(text_events)}: {text_events}"
    )
    assert text_events[0][1]["text"] == "Hello "
    assert text_events[1][1]["text"] == "world"

    assert len(usage_events) == 1
    assert usage_events[0][1]["cost_usd"] == pytest.approx(0.003)
    assert usage_events[0][1]["model"] == "claude-sonnet-4-6"
    # usage is always last
    assert events[-1][0] == "usage"


@pytest.mark.asyncio
async def test_stream_complete_falls_back_to_assistant_event_when_no_deltas(tmp_path: Path) -> None:
    """When no stream_event deltas arrive, assistant batch event text IS emitted."""
    client = _make_client(tmp_path)

    stdout = _stream_lines(
        # No stream_event lines — only the batched assistant event.
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "text", "text": "Hello world"}],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "result": "Hello world",
            "total_cost_usd": 0.001,
            "model": "claude-sonnet-4-6",
            "session_id": None,
        },
    )

    proc = _fake_stream_proc(stdout, returncode=0)
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        events = []
        async for event_type, payload in client.stream_complete(
            prompt="hi",
            model="claude-sonnet-4-6",
            task_id=None,
        ):
            events.append((event_type, payload))

    text_events = [(t, p) for t, p in events if t == "text"]
    assert len(text_events) == 1
    assert text_events[0][1]["text"] == "Hello world"


@pytest.mark.asyncio
async def test_stream_complete_raises_on_nonzero_exit(tmp_path: Path) -> None:
    """stream_complete raises ClaudeSubprocessError when exit code != 0."""
    client = _make_client(tmp_path)

    proc = _fake_stream_proc(b"", returncode=1, stderr=b"Error: something broke")
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        with pytest.raises(ClaudeSubprocessError, match="something broke"):
            async for _ in client.stream_complete(
                prompt="bad",
                model="claude-sonnet-4-6",
                task_id=None,
            ):
                pass


@pytest.mark.asyncio
async def test_stream_complete_session_resume(tmp_path: Path) -> None:
    """stream_complete passes --resume on the second call for a resumable non-voice task_id.

    Note: voice-* task_ids now route to the persistent subprocess pool and no
    longer use --resume flags.  Session resume via --resume is only relevant for
    non-voice resumable task_ids (e.g. tg-* Telegram sessions).
    """
    client = _make_client(tmp_path)
    existing = "ffffffff-0000-0000-0000-ffffffffffff"
    # Use a Telegram task_id — non-voice path still uses --resume.
    await client._sessions.set("tg-CAxyz", existing)

    stdout = _stream_lines(
        {
            "type": "result",
            "subtype": "success",
            "result": "ok",
            "total_cost_usd": 0.001,
            "model": "claude-sonnet-4-6",
            "session_id": existing,
        }
    )
    proc = _fake_stream_proc(stdout, returncode=0)

    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        async for _ in client.stream_complete(
            prompt="test",
            model="claude-sonnet-4-6",
            task_id="tg-CAxyz",
        ):
            pass

    argv = list(mock_exec.call_args[0])
    assert "--resume" in argv
    idx = argv.index("--resume")
    assert argv[idx + 1] == existing
    assert "--output-format" in argv
    assert "stream-json" in argv


# ---------------------------------------------------------------------------
# prewarm_session tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prewarm_session_creates_session(tmp_path: Path) -> None:
    """prewarm_session spawns a subprocess and stores the session_id."""
    store = SessionStore(path=tmp_path / "sessions.json")
    prewarm_uuid = "pppppppp-0000-0000-0000-pppppppppppp"
    payload = json.dumps({
        "type": "result",
        "result": "",
        "model": "claude-haiku-4-5-20251001",
        "total_cost_usd": 0.0,
        "duration_ms": 200,
        "session_id": prewarm_uuid,
    }).encode()
    proc = _fake_proc(payload, returncode=0)

    from bridge.claude_client import prewarm_session

    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        await prewarm_session(
            session_id="CAtest123",
            cli_path="/fake/claude",
            session_store=store,
        )

    # Subprocess must have been called.
    assert mock_exec.called
    argv = list(mock_exec.call_args[0])
    assert "--session-id" in argv
    assert "--max-turns" in argv
    assert "--allowed-tools" in argv

    # Session stored under the canonical task_id.
    stored = await store.get("voice-CAtest123")
    assert stored == prewarm_uuid


@pytest.mark.asyncio
async def test_prewarm_session_subprocess_failure_does_not_raise(tmp_path: Path) -> None:
    """prewarm_session swallows subprocess failures and logs a warning."""
    store = SessionStore(path=tmp_path / "sessions.json")
    proc = _fake_proc(b"", returncode=1, stderr=b"Error: model not found")

    from bridge.claude_client import prewarm_session

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        # Must not raise.
        await prewarm_session(
            session_id="CAfailtest",
            cli_path="/fake/claude",
            session_store=store,
        )

    # No session should be stored.
    stored = await store.get("voice-CAfailtest")
    assert stored is None


@pytest.mark.asyncio
async def test_prewarm_session_skips_if_already_warm(tmp_path: Path) -> None:
    """prewarm_session is a no-op when the session already exists."""
    store = SessionStore(path=tmp_path / "sessions.json")
    await store.set("voice-CAalready", "existing-session-id")

    from bridge.claude_client import prewarm_session

    with patch("asyncio.create_subprocess_exec") as mock_exec:
        await prewarm_session(
            session_id="CAalready",
            cli_path="/fake/claude",
            session_store=store,
        )

    # No subprocess should have been spawned.
    assert not mock_exec.called


@pytest.mark.asyncio
async def test_prewarm_session_timeout_does_not_raise(tmp_path: Path) -> None:
    """prewarm_session swallows TimeoutError and logs a warning."""
    store = SessionStore(path=tmp_path / "sessions.json")

    async def _hang(*args, **kwargs):
        proc = _fake_proc(b"", returncode=0)
        # Override communicate to time out.
        proc.communicate = AsyncMock(side_effect=asyncio.TimeoutError())
        return proc

    from bridge.claude_client import prewarm_session

    with patch("asyncio.create_subprocess_exec", side_effect=_hang):
        with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError()):
            await prewarm_session(
                session_id="CAtimeout",
                cli_path="/fake/claude",
                session_store=store,
            )

    stored = await store.get("voice-CAtimeout")
    assert stored is None


@pytest.mark.asyncio
async def test_stream_complete_uses_verbose_flag(tmp_path: Path) -> None:
    """stream_complete passes --verbose and --include-partial-messages for stream-json mode."""
    client = _make_client(tmp_path)

    stdout = _stream_lines(
        {
            "type": "result",
            "subtype": "success",
            "result": "hi",
            "total_cost_usd": 0.001,
            "model": "claude-sonnet-4-6",
            "session_id": None,
        }
    )
    proc = _fake_stream_proc(stdout, returncode=0)

    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        async for _ in client.stream_complete(
            prompt="hi",
            model="claude-sonnet-4-6",
            task_id=None,
        ):
            pass

    argv = list(mock_exec.call_args[0])
    assert "--verbose" in argv
    assert "--output-format" in argv
    assert "stream-json" in argv
    assert "--include-partial-messages" in argv


# ---------------------------------------------------------------------------
# Bug 2: voice task_id passes --effort low; non-voice does NOT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_complete_voice_task_id_passes_effort_low(tmp_path: Path) -> None:
    """PersistentClaudeProcess spawned for voice- task_id passes --effort low.

    Voice task_ids now route through PersistentClaudeProcess (one subprocess per
    call-SID).  The persistent subprocess is spawned with --effort low to suppress
    extended thinking.  We verify the argv at subprocess spawn time.
    """
    from bridge.claude_client import _VOICE_PERSISTENT_POOL

    client = _make_client(tmp_path)
    session_id = "CAeffort_test"
    task_id = f"voice-{session_id}"

    turn_stdout = _persistent_turn_lines(
        {
            "type": "result",
            "subtype": "success",
            "result": "hi",
            "total_cost_usd": 0.001,
            "model": "claude-haiku-4-5-20251001",
            "session_id": None,
        },
    )
    fake_proc = _fake_persistent_proc([turn_stdout])

    with patch("asyncio.create_subprocess_exec", return_value=fake_proc) as mock_exec:
        async for _ in client.stream_complete(
            prompt="say hi in 5 words",
            model="claude-haiku-4-5-20251001",
            task_id=task_id,
        ):
            pass

    argv = list(mock_exec.call_args[0])
    assert "--effort" in argv, "persistent voice subprocess must include --effort flag"
    idx = argv.index("--effort")
    assert argv[idx + 1] == "low", f"effort must be 'low' for voice, got {argv[idx + 1]!r}"
    # Also verify persistent mode flags.
    assert "--input-format" in argv
    assert argv[argv.index("--input-format") + 1] == "stream-json"

    _VOICE_PERSISTENT_POOL.pop(session_id, None)


@pytest.mark.asyncio
async def test_stream_complete_non_voice_task_id_omits_effort_flag(tmp_path: Path) -> None:
    """stream_complete with non-voice task_id must NOT pass --effort (keep thinking enabled)."""
    client = _make_client(tmp_path)

    stdout = _stream_lines(
        {
            "type": "result",
            "subtype": "success",
            "result": "hello",
            "total_cost_usd": 0.002,
            "model": "claude-sonnet-4-6",
            "session_id": None,
        }
    )
    proc = _fake_stream_proc(stdout, returncode=0)

    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        async for _ in client.stream_complete(
            prompt="explain quantum entanglement",
            model="claude-sonnet-4-6",
            task_id="tg-12345678",
        ):
            pass

    argv = list(mock_exec.call_args[0])
    assert "--effort" not in argv, "non-voice task_id must not include --effort flag"


@pytest.mark.asyncio
async def test_stream_complete_none_task_id_omits_effort_flag(tmp_path: Path) -> None:
    """stream_complete with task_id=None must NOT pass --effort."""
    client = _make_client(tmp_path)

    stdout = _stream_lines(
        {
            "type": "result",
            "subtype": "success",
            "result": "hello",
            "total_cost_usd": 0.001,
            "model": "claude-sonnet-4-6",
            "session_id": None,
        }
    )
    proc = _fake_stream_proc(stdout, returncode=0)

    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        async for _ in client.stream_complete(
            prompt="hi",
            model="claude-sonnet-4-6",
            task_id=None,
        ):
            pass

    argv = list(mock_exec.call_args[0])
    assert "--effort" not in argv


# ---------------------------------------------------------------------------
# Win A: Persistent subprocess tests
# ---------------------------------------------------------------------------


def _fake_persistent_proc(turn_outputs: list[bytes]) -> MagicMock:
    """Build a mock persistent subprocess that handles multiple turns via stdin/stdout.

    turn_outputs: list of NDJSON bytes for each turn's stdout response.
    """

    class _MultiTurnReader:
        """Yields lines for successive turns."""
        def __init__(self, turns: list[bytes]) -> None:
            self._turn_idx = 0
            self._line_idx = 0
            # Pre-split each turn into lines.
            self._turns = [t.splitlines(keepends=True) for t in turns]

        async def readline(self) -> bytes:
            if self._turn_idx >= len(self._turns):
                return b""  # EOF
            lines = self._turns[self._turn_idx]
            if self._line_idx >= len(lines):
                # Move to next turn when all lines of current turn are consumed.
                self._turn_idx += 1
                self._line_idx = 0
                if self._turn_idx >= len(self._turns):
                    return b""
                lines = self._turns[self._turn_idx]
            line = lines[self._line_idx]
            self._line_idx += 1
            return line

    proc = MagicMock()
    proc.returncode = None  # still running
    proc.pid = 12345
    proc.stdout = _MultiTurnReader(turn_outputs)
    proc.stdin = MagicMock()
    proc.stdin.write = MagicMock()
    proc.stdin.drain = AsyncMock()
    proc.stderr = MagicMock()
    proc.stderr.read = AsyncMock(return_value=b"")
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    proc.wait = AsyncMock(return_value=None)
    return proc


def _persistent_turn_lines(*json_objs) -> bytes:
    """Build NDJSON stdout for one persistent turn."""
    return b"\n".join(json.dumps(o).encode() for o in json_objs) + b"\n"


@pytest.mark.asyncio
async def test_stream_complete_voice_uses_persistent_subprocess(tmp_path: Path) -> None:
    """stream_complete with voice- task_id routes through the persistent pool,
    NOT via one-shot asyncio.create_subprocess_exec with -p flag.
    """
    from bridge.claude_client import _VOICE_PERSISTENT_POOL, PersistentClaudeProcess

    client = _make_client(tmp_path)
    session_id = "CAtest_persistent"
    task_id = f"voice-{session_id}"

    turn1_stdout = _persistent_turn_lines(
        {
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello "}},
        },
        {
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "world"}},
        },
        {
            "type": "result",
            "subtype": "success",
            "result": "Hello world",
            "total_cost_usd": 0.002,
            "model": "claude-haiku-4-5-20251001",
            "session_id": "persistent-session-001",
        },
    )
    fake_proc = _fake_persistent_proc([turn1_stdout])

    # Patch create_subprocess_exec so the persistent subprocess uses our mock.
    with patch("asyncio.create_subprocess_exec", return_value=fake_proc) as mock_exec:
        events = []
        async for etype, payload in client.stream_complete(
            prompt="say hi",
            model="claude-haiku-4-5-20251001",
            task_id=task_id,
        ):
            events.append((etype, payload))

    # Should have gotten text tokens + usage.
    text_events = [p for t, p in events if t == "text"]
    usage_events = [p for t, p in events if t == "usage"]
    assert len(text_events) == 2
    assert text_events[0]["text"] == "Hello "
    assert text_events[1]["text"] == "world"
    assert len(usage_events) == 1
    assert usage_events[0]["cost_usd"] == pytest.approx(0.002)

    # The subprocess was spawned with --input-format stream-json (not -p).
    argv = list(mock_exec.call_args[0])
    assert "--input-format" in argv
    idx = argv.index("--input-format")
    assert argv[idx + 1] == "stream-json"
    assert "-p" not in argv, "persistent mode must NOT pass -p flag"

    # Pool entry exists for this session.
    assert session_id in _VOICE_PERSISTENT_POOL

    # Cleanup.
    _VOICE_PERSISTENT_POOL.pop(session_id, None)


@pytest.mark.asyncio
async def test_stream_complete_voice_reuses_persistent_subprocess_across_turns(tmp_path: Path) -> None:
    """Two stream_complete calls with the same voice- task_id reuse the SAME subprocess.

    The second call must NOT spawn a new process.
    """
    from bridge.claude_client import _VOICE_PERSISTENT_POOL, PersistentClaudeProcess

    client = _make_client(tmp_path)
    session_id = "CAtest_reuse"
    task_id = f"voice-{session_id}"

    turn_stdout = _persistent_turn_lines(
        {
            "type": "result",
            "subtype": "success",
            "result": "ok",
            "total_cost_usd": 0.001,
            "model": "claude-haiku-4-5-20251001",
            "session_id": "reuse-session-001",
        },
    )
    # Two turns with the same mock proc.
    fake_proc = _fake_persistent_proc([turn_stdout, turn_stdout])

    with patch("asyncio.create_subprocess_exec", return_value=fake_proc) as mock_exec:
        # First turn.
        async for _ in client.stream_complete(
            prompt="turn one",
            model="claude-haiku-4-5-20251001",
            task_id=task_id,
        ):
            pass
        # Second turn (same task_id).
        async for _ in client.stream_complete(
            prompt="turn two",
            model="claude-haiku-4-5-20251001",
            task_id=task_id,
        ):
            pass

    # Subprocess spawned exactly ONCE across two turns.
    assert mock_exec.call_count == 1, (
        f"Expected 1 subprocess spawn for reuse, got {mock_exec.call_count}"
    )

    # Cleanup.
    _VOICE_PERSISTENT_POOL.pop(session_id, None)


@pytest.mark.asyncio
async def test_stream_complete_non_voice_spawns_fresh_subprocess(tmp_path: Path) -> None:
    """Non-voice task_id uses one-shot subprocess (no persistent pool entry)."""
    from bridge.claude_client import _VOICE_PERSISTENT_POOL

    client = _make_client(tmp_path)

    stdout = _stream_lines(
        {
            "type": "result",
            "subtype": "success",
            "result": "telegram reply",
            "total_cost_usd": 0.001,
            "model": "claude-sonnet-4-6",
            "session_id": None,
        }
    )
    proc = _fake_stream_proc(stdout, returncode=0)

    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        async for _ in client.stream_complete(
            prompt="hello from telegram",
            model="claude-sonnet-4-6",
            task_id="tg-99999",
        ):
            pass
        # Second call — should spawn again (one-shot, no reuse).
        proc2 = _fake_stream_proc(stdout, returncode=0)
        with patch("asyncio.create_subprocess_exec", return_value=proc2) as mock_exec2:
            async for _ in client.stream_complete(
                prompt="second telegram turn",
                model="claude-sonnet-4-6",
                task_id="tg-99999",
            ):
                pass

    # Non-voice task_id should NOT create a persistent pool entry.
    assert "tg-99999" not in _VOICE_PERSISTENT_POOL
    # First call spawned a subprocess via create_subprocess_exec.
    assert mock_exec.call_count == 1
    # The argv should use -p (one-shot mode), not --input-format stream-json.
    argv = list(mock_exec.call_args[0])
    assert "-p" in argv
    assert "--input-format" not in argv
