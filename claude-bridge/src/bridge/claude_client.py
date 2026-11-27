"""Spawns `claude -p ...` subprocesses on the host and returns parsed JSON.

This is the ONLY path from bridge to Claude. OAuth tokens are read by the CLI
itself from the user's Keychain / ~/.claude/ — the bridge never sees them.

Session resume:
  When task_id is provided (and is not excluded — see _should_resume), the
  client tracks a stable session UUID in SessionStore and passes:
    - First call: `--session-id <uuid>` (we mint the UUID; CLI adopts it)
    - Subsequent calls: `--resume <uuid>` (CLI restores prior context)
  Excluded task_ids (never resumed): None, "", "smoke", "heartbeat-*"

Streaming:
  stream_complete() uses --output-format stream-json --verbose which emits
  NDJSON lines per event. Key event types:
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "..."}], ...}}
    {"type": "result", "subtype": "success", "result": "...",
     "total_cost_usd": ..., "session_id": "..."}

Persistent voice subprocess (Win A):
  Voice turns (task_id starting with "voice-") route through
  PersistentClaudeProcess — one long-lived subprocess per call-SID.
  Eliminates 660-900ms of CLI startup (MCP init, CLAUDE.md discovery,
  keychain reads) on turns 2+. Non-voice task_ids use one-shot spawns as
  before.  Pool keyed by session_id (the CallSid suffix after "voice-").
  Cleanup: call close_voice_session(session_id) when CallStatus=completed.
"""
from __future__ import annotations

import atexit
import asyncio
import json
import logging
import re
import shlex
import uuid
from dataclasses import dataclass
from typing import AsyncGenerator, AsyncIterator

from .sessions import SessionStore

log = logging.getLogger("bridge.claude_client")

# task_ids matching these patterns are never resumed.
_EXCLUDE_PREFIXES = ("heartbeat-",)
_EXCLUDE_EXACT = {"smoke", ""}

# Haiku model used for cheap no-op prewarms.
_PREWARM_MODEL = "claude-haiku-4-5-20251001"

# Coder-mode workspace root: when task_id starts with `tg-coder-`, the CLI
# gets --add-dir for this path so Bash/Read/Edit/Write can actually touch the
# project tree (Claude CLI defaults to its cwd, which is the bridge dir, so
# without this flag every coder request errors with "outside allowed working
# directory"). Scope is intentionally limited to the project root — does NOT
# include /etc, /Users/<other>, system files, ~/.ssh, or other Mac state.
_CODER_WORKSPACE_ROOT = "/Users/nathan_mini/claude/nathan_harness/projects/personal_agent/Coding_loop"


_CODER_PREFIXES = ("tg-coder-", "tg-dev-")


def _coder_extra_args(task_id: str | None) -> list[str]:
    """Extra CLI args for coder/dev task_ids: workspace access + auto-accept.

    Applied to both `tg-coder-` (manual `!coder` from Telegram) and `tg-dev-`
    (autonomous project work loop, self-improvement, etc.) so the agent can
    actually edit files, run shell, rebuild containers, etc. without the
    "outside allowed working directory" error from the Claude CLI.

    `bypassPermissions` is required because there's no human-approval UI in
    the Telegram path — the user can't see or respond to per-tool prompts,
    so we either bypass them entirely or the agent silently hangs.

    Returns empty list for any other task_id so non-coder paths are unchanged.
    """
    if not task_id or not task_id.startswith(_CODER_PREFIXES):
        return []
    return [
        "--add-dir", _CODER_WORKSPACE_ROOT,
        "--permission-mode", "bypassPermissions",
    ]

# Per-turn readline timeout for persistent subprocess stdout (seconds).
# Must be < the overall bridge timeout but long enough for a slow first token.
_PERSISTENT_LINE_TIMEOUT = 90


# ---------------------------------------------------------------------------
# Persistent subprocess — one process per voice session
# ---------------------------------------------------------------------------


class PersistentClaudeProcess:
    """Keeps one ``claude --input-format stream-json`` process alive per voice call.

    Each voice turn is written as a NDJSON user-turn message to stdin; per-token
    ``stream_event`` lines and the final ``result`` line are read from stdout.

    Lifecycle:
      - Created lazily on the first turn for a given session_id.
      - Stays alive across turns within the same call.
      - Replaced transparently if the process dies (crash recovery).
      - Closed explicitly by close() when the call ends, or at process exit via
        the atexit hook registered in _voice_pool_register().

    Thread safety: this class is NOT thread-safe.  All access must happen
    from the same asyncio event-loop task (Pipecat runs everything in one loop).
    """

    def __init__(
        self,
        cli_path: str,
        model: str,
        session_id: str,
        *,
        effort: str | None = "low",
    ) -> None:
        self._cli = cli_path
        self._model = model
        self._session_id = session_id
        self._effort = effort
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def send_turn(
        self,
        prompt: str,
        system: str | None = None,
    ) -> AsyncIterator[tuple[str, dict]]:
        """Write one turn to stdin; yield ``(event_type, payload)`` from stdout.

        Yields the same shape as ClaudeClient.stream_complete:
          ("text", {"text": str})
          ("usage", {"cost_usd": float, "model": str, "session_id": str|None})
          ("error", {"message": str})   — then generator ends

        On subprocess death, yields an ("error", ...) event and clears the
        internal reference so the next call spawns a fresh process.
        """
        async with self._lock:
            # Ensure subprocess is alive.
            try:
                await self._ensure_alive(system)
            except Exception as exc:
                log.error(
                    "persistent: failed to start subprocess session=%s: %s",
                    self._session_id, exc,
                )
                yield ("error", {"message": f"subprocess start failed: {exc}"})
                return

            proc = self._proc
            assert proc is not None

            # Build the turn payload.
            content: list[dict] = [{"type": "text", "text": prompt}]
            turn_msg: dict = {
                "type": "user",
                "message": {"role": "user", "content": content},
            }
            line = json.dumps(turn_msg, separators=(",", ":")) + "\n"

            # Write to stdin — if the pipe is broken, replace and error.
            try:
                assert proc.stdin is not None
                proc.stdin.write(line.encode())
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                log.warning(
                    "persistent: stdin write failed session=%s (subprocess died?): %s",
                    self._session_id, exc,
                )
                await self._kill_proc()
                yield ("error", {"message": f"stdin write failed: {exc}"})
                return

            # Read stdout until we get a "result" event.
            _streamed_deltas = False
            result_cost_usd: float = 0.0
            result_model: str = self._model
            cli_session_id: str | None = None

            try:
                while True:
                    assert proc.stdout is not None
                    try:
                        raw = await asyncio.wait_for(
                            proc.stdout.readline(),
                            timeout=_PERSISTENT_LINE_TIMEOUT,
                        )
                    except asyncio.TimeoutError:
                        log.warning(
                            "persistent: stdout readline timeout session=%s",
                            self._session_id,
                        )
                        await self._kill_proc()
                        yield ("error", {"message": "persistent subprocess timed out"})
                        return

                    if not raw:
                        # EOF — process exited.
                        log.warning(
                            "persistent: stdout EOF (process exited) session=%s",
                            self._session_id,
                        )
                        await self._kill_proc()
                        yield ("error", {"message": "persistent subprocess exited unexpectedly"})
                        return

                    text_line = raw.decode(errors="replace").strip()
                    if not text_line:
                        continue
                    try:
                        obj = json.loads(text_line)
                    except json.JSONDecodeError:
                        continue

                    etype = obj.get("type", "")

                    if etype == "stream_event":
                        event = obj.get("event") or {}
                        if event.get("type") == "content_block_delta":
                            delta = event.get("delta") or {}
                            if delta.get("type") == "text_delta":
                                token = delta.get("text", "")
                                if token:
                                    _streamed_deltas = True
                                    yield ("text", {"text": token})

                    elif etype == "assistant":
                        if _streamed_deltas:
                            continue
                        message = obj.get("message") or {}
                        for block in message.get("content") or []:
                            if isinstance(block, dict) and block.get("type") == "text":
                                t = block.get("text", "")
                                if t:
                                    yield ("text", {"text": t})

                    elif etype == "result":
                        result_cost_usd = float(obj.get("total_cost_usd", 0.0))
                        result_model = str(obj.get("model", self._model))
                        cli_session_id = obj.get("session_id")
                        # result event signals end of this turn's output.
                        break

            except Exception as exc:  # noqa: BLE001
                log.error(
                    "persistent: unexpected error reading stdout session=%s: %s",
                    self._session_id, exc,
                )
                await self._kill_proc()
                yield ("error", {"message": f"unexpected stdout error: {exc}"})
                return

        yield ("usage", {
            "cost_usd": result_cost_usd,
            "model": result_model,
            "session_id": cli_session_id,
        })
        log.debug(
            "persistent: turn complete session=%s cost=%.4f model=%s",
            self._session_id, result_cost_usd, result_model,
        )

    async def close(self) -> None:
        """Terminate the subprocess gracefully (SIGTERM then SIGKILL)."""
        await self._kill_proc()
        log.info("persistent: closed session=%s", self._session_id)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _ensure_alive(self, system: str | None = None) -> None:
        """Spawn a fresh persistent subprocess if not already running."""
        if self._proc is not None and self._proc.returncode is None:
            return  # still alive

        # Build argv for stream-json persistent mode.
        # --verbose is required by the CLI when --output-format=stream-json is set.
        argv = [
            self._cli,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--model", self._model,
            "--session-id", str(uuid.uuid4()),
        ]
        if self._effort:
            argv += ["--effort", self._effort]
        if system:
            argv += ["--append-system-prompt", system]

        log.info(
            "persistent: spawning subprocess session=%s argv_tail=%s",
            self._session_id, argv[-6:],
        )
        self._proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # Drain stderr in background to prevent buffer deadlock.
        asyncio.create_task(self._drain_stderr(), name=f"persistent-stderr-{self._session_id}")
        log.info(
            "persistent: subprocess running pid=%d session=%s",
            self._proc.pid,
            self._session_id,
        )

    async def _kill_proc(self) -> None:
        """Kill and wait for the subprocess; clear the reference."""
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
            except ProcessLookupError:
                pass

    async def _drain_stderr(self) -> None:
        """Continuously drain the subprocess's stderr to prevent buffer fill."""
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                decoded = chunk.decode(errors="replace").strip()
                if decoded:
                    log.debug("persistent stderr [%s]: %s", self._session_id, decoded[:200])
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Module-level voice pool — one PersistentClaudeProcess per CallSid
# ---------------------------------------------------------------------------

# Keyed by the session_id portion of the task_id (i.e. the raw CallSid string,
# NOT "voice-<CallSid>").
_VOICE_PERSISTENT_POOL: dict[str, PersistentClaudeProcess] = {}


def _get_or_create_persistent(
    session_id: str,
    cli_path: str,
    model: str,
) -> PersistentClaudeProcess:
    """Return existing PersistentClaudeProcess for session_id, or create one."""
    if session_id not in _VOICE_PERSISTENT_POOL:
        _VOICE_PERSISTENT_POOL[session_id] = PersistentClaudeProcess(
            cli_path=cli_path,
            model=model,
            session_id=session_id,
            effort="low",
        )
        log.info("persistent: created pool entry for session=%s", session_id)
    return _VOICE_PERSISTENT_POOL[session_id]


async def close_voice_session(session_id: str) -> None:
    """Close and remove the persistent process for a completed call.

    Call this from the voice_status handler when CallStatus == "completed".
    Accepts both "voice-<CallSid>" and raw "<CallSid>" forms for session_id.
    """
    # Strip the "voice-" prefix if the caller passes the full task_id.
    key = session_id.removeprefix("voice-")
    proc = _VOICE_PERSISTENT_POOL.pop(key, None)
    if proc is not None:
        await proc.close()
        log.info("persistent: pool entry closed for session=%s", key)
    else:
        log.debug("persistent: no pool entry for session=%s (already closed?)", key)


def _atexit_cleanup() -> None:
    """Best-effort SIGTERM of all live persistent processes on bridge shutdown."""
    import signal
    for session_id, proc in list(_VOICE_PERSISTENT_POOL.items()):
        p = proc._proc  # noqa: SLF001
        if p is not None and p.returncode is None:
            try:
                p.terminate()
            except Exception:  # noqa: BLE001
                pass
    _VOICE_PERSISTENT_POOL.clear()


atexit.register(_atexit_cleanup)


async def prewarm_session(
    session_id: str,
    cli_path: str,
    session_store: SessionStore,
    model: str = _PREWARM_MODEL,
) -> None:
    """Spawn a no-op claude -p subprocess to warm the session cache.

    Writes the session_id into the store under the canonical task_id so the
    first real call (stream_complete / complete) uses --resume instead of
    --session-id and skips subprocess startup.

    Failures are logged and silently swallowed — a prewarm miss is benign;
    the first real call will start a fresh session as normal.
    """
    task_id = f"voice-{session_id}"
    # Only prewarm if no session exists yet for this call.
    existing = await session_store.get(task_id)
    if existing:
        log.debug("prewarm: session already warm for task_id=%s", task_id)
        return

    # Mint a stable UUID and adopt it via --session-id.
    prewarm_uuid = str(uuid.uuid4())
    argv = [
        cli_path,
        "-p", "noop",
        "--output-format", "json",
        "--model", model,
        "--session-id", prewarm_uuid,
        "--max-turns", "1",
        "--allowed-tools", "NONE",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode != 0:
            log.warning(
                "prewarm: subprocess exited %d for task_id=%s: %s",
                proc.returncode,
                task_id,
                stderr.decode(errors="replace")[:200],
            )
            return
        # Try to read back the CLI-authoritative session_id from stdout.
        cli_sid: str | None = None
        try:
            parsed = json.loads(stdout.decode())
            cli_sid = parsed.get("session_id")
        except (json.JSONDecodeError, AttributeError):
            pass
        authoritative = cli_sid or prewarm_uuid
        await session_store.set(task_id, authoritative)
        log.info("prewarm: session warmed for task_id=%s session=%s", task_id, authoritative)
    except asyncio.TimeoutError:
        log.warning("prewarm: subprocess timed out for task_id=%s", task_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("prewarm: unexpected error for task_id=%s: %s", task_id, exc)


class ClaudeSubprocessError(Exception):
    pass


@dataclass
class ClaudeResult:
    content: str
    model: str
    cost_usd: float
    duration_ms: int
    raw: dict


def _should_resume(task_id: str | None) -> bool:
    """Return True if this task_id is eligible for session resume."""
    if task_id is None:
        return False
    if task_id in _EXCLUDE_EXACT:
        return False
    for prefix in _EXCLUDE_PREFIXES:
        if task_id.startswith(prefix):
            return False
    return True


class ClaudeClient:
    def __init__(
        self,
        cli_path: str,
        timeout_seconds: int,
        session_store: SessionStore | None = None,
    ) -> None:
        self._cli = cli_path
        self._timeout = timeout_seconds
        self._sessions = session_store or SessionStore()

    async def complete(
        self,
        *,
        prompt: str,
        model: str,
        system: str | None = None,
        max_turns: int | None = None,
        allowed_tool_names: list[str] | None = None,
        task_id: str | None = None,
    ) -> ClaudeResult:
        """Invoke `claude -p` with --output-format=json. Returns parsed result.

        Notes on system prompt authority: `--append-system-prompt` does NOT
        replace the CLI's default system prompt. If a malicious/bogus
        CLAUDE.md is discoverable in the working dir it could outrank META.
        The bridge subprocess runs with cwd=$BRIDGE_WORKDIR (a dir we control)
        so nothing lower wins the ancestor-walk. Document this in OPERATIONS.

        Session resume: when task_id is resumable (see _should_resume), we
        maintain a stable session UUID in SessionStore. First call uses
        --session-id to adopt our UUID; subsequent calls use --resume to
        restore context. Falls back to a fresh session on CLI error.
        """
        resuming = _should_resume(task_id)
        existing_session_id: str | None = None
        new_session_id: str | None = None

        if resuming:
            assert task_id is not None  # guaranteed by _should_resume
            existing_session_id = await self._sessions.get(task_id)

        argv = [self._cli, "-p", prompt, "--output-format", "json", "--model", model]
        argv += _coder_extra_args(task_id)
        if system:
            argv += ["--append-system-prompt", system]
        if max_turns is not None:
            argv += ["--max-turns", str(int(max_turns))]
        if allowed_tool_names is not None:
            # Empty list = no tools at all (tightest). The CLI may ignore this
            # flag depending on version; verify with `claude -p --help`.
            argv += ["--allowed-tools", ",".join(allowed_tool_names) or "NONE"]

        if resuming:
            if existing_session_id:
                # Resume existing session.
                argv += ["--resume", existing_session_id]
                log.info("sessions: resuming task_id=%s session=%s", task_id, existing_session_id)
            else:
                # First turn: mint a UUID and tell the CLI to adopt it.
                new_session_id = str(uuid.uuid4())
                argv += ["--session-id", new_session_id]
                log.info("sessions: new session for task_id=%s session=%s", task_id, new_session_id)

        result = await self._run_subprocess(argv, prompt, model)

        if resuming and task_id is not None:
            # Prefer the session_id echoed back by the CLI (it's authoritative).
            cli_session_id = result.raw.get("session_id")
            authoritative_id = cli_session_id or new_session_id or existing_session_id
            if authoritative_id:
                await self._sessions.set(task_id, authoritative_id)
                await self._sessions.touch(task_id)

        return result

    async def stream_complete(
        self,
        *,
        prompt: str,
        model: str,
        system: str | None = None,
        max_turns: int | None = None,
        allowed_tool_names: list[str] | None = None,
        task_id: str | None = None,
    ) -> AsyncGenerator[tuple[str, dict], None]:
        """Invoke ``claude -p --output-format stream-json --verbose`` and yield events.

        Yields ``(event_type, payload)`` tuples where ``event_type`` is one of:

        - ``"text"`` — payload: ``{"text": str}``
        - ``"usage"`` — payload: ``{"cost_usd": float, "model": str, "session_id": str | None}``
        - ``"error"`` — payload: ``{"message": str}``  (then generator ends)

        The ``"usage"`` event is always the last yielded item on success.
        ``ClaudeSubprocessError`` is raised on non-zero exit with stderr attached.

        Voice routing (Win A):
          task_id starting with "voice-" routes through the persistent subprocess
          pool (one long-lived process per call-SID).  Non-voice task_ids use the
          one-shot spawn path unchanged.

        Session resume logic mirrors :meth:`complete` (one-shot path only).
        """
        # ------------------------------------------------------------------
        # Voice path: persistent subprocess (eliminates 660-900ms startup cost)
        # ------------------------------------------------------------------
        if task_id and task_id.startswith("voice-"):
            session_id = task_id.removeprefix("voice-")
            persistent = _get_or_create_persistent(
                session_id=session_id,
                cli_path=self._cli,
                model=model,
            )
            log.debug(
                "stream_complete: routing to persistent pool task_id=%s session=%s",
                task_id, session_id,
            )
            async for event in persistent.send_turn(prompt, system=system):
                yield event
            return

        # ------------------------------------------------------------------
        # Non-voice path: one-shot subprocess (unchanged)
        # ------------------------------------------------------------------
        resuming = _should_resume(task_id)
        existing_session_id: str | None = None
        new_session_id: str | None = None

        if resuming:
            assert task_id is not None
            existing_session_id = await self._sessions.get(task_id)

        argv = [
            self._cli,
            "-p", prompt,
            "--output-format", "stream-json",
            "--verbose",
            # Emit per-token stream_event lines so TTS can start early.
            "--include-partial-messages",
            "--model", model,
        ]
        argv += _coder_extra_args(task_id)
        if system:
            argv += ["--append-system-prompt", system]
        if max_turns is not None:
            argv += ["--max-turns", str(int(max_turns))]
        if allowed_tool_names is not None:
            argv += ["--allowed-tools", ",".join(allowed_tool_names) or "NONE"]

        if resuming:
            if existing_session_id:
                argv += ["--resume", existing_session_id]
                log.info("sessions(stream): resuming task_id=%s session=%s", task_id, existing_session_id)
            else:
                new_session_id = str(uuid.uuid4())
                argv += ["--session-id", new_session_id]
                log.info("sessions(stream): new session for task_id=%s session=%s", task_id, new_session_id)

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        cli_session_id: str | None = None
        result_cost_usd: float = 0.0
        result_model: str = model
        stderr_chunks: list[bytes] = []
        # Track whether any per-token stream_event deltas were emitted so we
        # can suppress the final batched "assistant" event (deduplication).
        _streamed_deltas: bool = False

        try:
            async for line_bytes in _read_lines_with_timeout(proc, self._timeout):
                line = line_bytes.decode(errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                etype = obj.get("type", "")

                if etype == "stream_event":
                    # Per-token delta from --include-partial-messages.
                    # Shape: {"type": "stream_event", "event": {"type": "content_block_delta",
                    #          "delta": {"type": "text_delta", "text": "..."}}}
                    event = obj.get("event") or {}
                    if event.get("type") == "content_block_delta":
                        delta = event.get("delta") or {}
                        if delta.get("type") == "text_delta":
                            text = delta.get("text", "")
                            if text:
                                _streamed_deltas = True
                                yield ("text", {"text": text})

                elif etype == "assistant":
                    # Batched full-text event emitted AFTER all stream_event deltas.
                    # Suppress it when incremental deltas were already yielded to
                    # avoid sending the same text twice to the caller.
                    if _streamed_deltas:
                        continue
                    message = obj.get("message") or {}
                    content_blocks = message.get("content") or []
                    for block in content_blocks:
                        if isinstance(block, dict) and block.get("type") == "text":
                            text = block.get("text", "")
                            if text:
                                yield ("text", {"text": text})

                elif etype == "result":
                    # Final summary — capture cost/model/session then break.
                    result_cost_usd = float(obj.get("total_cost_usd", 0.0))
                    result_model = str(obj.get("model", model))
                    cli_session_id = obj.get("session_id")

        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise ClaudeSubprocessError(
                f"claude streaming subprocess timed out after {self._timeout}s"
            ) from None

        # Drain stderr and wait for process exit.
        _, stderr_raw = await proc.communicate()
        stderr_chunks.append(stderr_raw)

        if proc.returncode not in (0, None):
            stderr_text = b"".join(stderr_chunks).decode(errors="replace")
            raise ClaudeSubprocessError(
                f"claude streaming exited {proc.returncode}: {stderr_text[:500]}"
            )

        # Update session store on success.
        if resuming and task_id is not None:
            authoritative_id = cli_session_id or new_session_id or existing_session_id
            if authoritative_id:
                await self._sessions.set(task_id, authoritative_id)
                await self._sessions.touch(task_id)

        yield ("usage", {
            "cost_usd": result_cost_usd,
            "model": result_model,
            "session_id": cli_session_id,
        })

    async def _run_subprocess(
        self,
        argv: list[str],
        prompt: str,
        model: str,
        *,
        is_retry: bool = False,
    ) -> ClaudeResult:
        """Spawn the Claude CLI subprocess and parse its JSON output.

        On 'session not found' errors, retries once with a fresh session
        (no session flags) so the caller never surfaces a transient resume error.
        """
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=self._timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise ClaudeSubprocessError(
                f"claude subprocess timed out after {self._timeout}s: {shlex.join(argv)}"
            ) from None

        if proc.returncode != 0:
            stderr_text = stderr.decode(errors="replace")
            # Detect "session not found" — fall back to a fresh invocation once.
            if not is_retry and _looks_like_session_not_found(stderr_text):
                log.warning(
                    "sessions: resume failed (%s); falling back to fresh session",
                    stderr_text[:120],
                )
                fresh_argv = _strip_session_flags(argv)
                return await self._run_subprocess(
                    fresh_argv, prompt, model, is_retry=True
                )
            raise ClaudeSubprocessError(
                f"claude exited {proc.returncode}: {stderr_text[:500]}"
            )

        try:
            parsed = json.loads(stdout.decode())
        except json.JSONDecodeError as e:
            raise ClaudeSubprocessError(
                f"could not parse claude output as JSON: {e}; first 200 chars: "
                f"{stdout.decode(errors='replace')[:200]}"
            ) from e

        return ClaudeResult(
            content=str(parsed.get("result", "")),
            model=str(parsed.get("model", model)),
            cost_usd=float(parsed.get("total_cost_usd", 0.0)),
            duration_ms=int(parsed.get("duration_ms", 0)),
            raw=parsed,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _looks_like_session_not_found(stderr: str) -> bool:
    """Heuristic: detect session-not-found errors from the CLI."""
    lower = stderr.lower()
    return (
        "session not found" in lower
        or "no session" in lower
        or "invalid session" in lower
        or "session id" in lower
    )


def _strip_session_flags(argv: list[str]) -> list[str]:
    """Remove --resume / --session-id (and their arguments) from argv."""
    result: list[str] = []
    skip_next = False
    for tok in argv:
        if skip_next:
            skip_next = False
            continue
        if tok in ("--resume", "--session-id"):
            skip_next = True
            continue
        result.append(tok)
    return result


async def _read_lines_with_timeout(
    proc: asyncio.subprocess.Process,
    timeout_seconds: int,
) -> AsyncGenerator[bytes, None]:
    """Yield stdout lines from *proc* with an overall deadline.

    Raises ``asyncio.TimeoutError`` if the total wall-clock time exceeds
    *timeout_seconds* before the stream ends.
    """
    import time
    deadline = time.monotonic() + timeout_seconds
    assert proc.stdout is not None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError()
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
        except asyncio.TimeoutError:
            raise
        if not line:
            break
        yield line
