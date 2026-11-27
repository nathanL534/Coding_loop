# Codebase Verifier Skills

Independent, read-only verification gates for autonomous research-project loops.
Located at `agent/src/agent/skills/verifiers/`.

---

## Overview

The verifiers are pure async library functions — they inspect code and return
structured results. The **caller** decides whether to block a merge, send a
Telegram alert, or log and continue.

```python
from agent.skills.verifiers import verify_diff, verify_tests, VerifyResult
```

---

## VerifyResult

Every verifier returns a `VerifyResult` dataclass:

```python
@dataclass
class VerifyResult:
    passed:   bool         # True iff no blocking issues found
    summary:  str          # One-line digest (suitable for Telegram)
    details:  dict         # Full structured sub-results
    severity: str          # "info" | "warn" | "error" | "fatal"
```

### Severity levels

| Severity | Meaning | Recommended action |
|----------|---------|-------------------|
| `info`   | All clear | Continue |
| `warn`   | Soft issue or verifier uncertainty | Log; proceed with care |
| `error`  | Hard finding (secret / syntax / test failure) | Block merge |
| `fatal`  | Protected file touched, or verifier crashed | Halt immediately |

---

## `verify_diff`

**File:** `verify_diff.py`

Given a unified diff string, runs four checks in sequence. A fatal finding
short-circuits the remaining checks.

### Checks

1. **Protected-file touch** — reads `safety/protected-files.txt`, fails `FATAL`
   if any touched path appears there.
2. **Secret detection** — scans added lines (`+...`) against 14 regex patterns:
   AWS access keys, Anthropic/OpenAI/Stripe keys, Bearer tokens, private-key
   headers, Telegram bot tokens, GitHub tokens, SendGrid keys, and more.
   Matches are redacted before being stored in `details`.
3. **Syntax check** — extracts changed `.py` files from the diff, writes the
   added lines to a temp file, and compiles with `python -m py_compile`.
4. **Intent match** *(optional)* — spawns a Claude call via the bridge to ask
   whether the diff matches a stated human intent. Returns `YES`/`NO`/`PARTIAL`.

### Signature

```python
async def verify_diff(
    diff_text: str,
    *,
    intent: str | None = None,
    repo_root: Path | None = None,
    bridge_client: Any | None = None,
) -> VerifyResult
```

- `intent` + `bridge_client` both required for the intent-match sub-call.
- `repo_root` defaults to the Coding_loop root (auto-detected).

### Example call (from a project loop)

```python
import subprocess
from pathlib import Path
from agent.skills.verifiers import verify_diff

diff = subprocess.check_output(["git", "diff", "HEAD~1"], text=True)
result = await verify_diff(
    diff,
    intent="Add retry logic to the Telegram notify function",
    repo_root=Path("/repo"),
    bridge_client=bridge,
)
if not result.passed:
    await bridge.notify(f"verify_diff BLOCKED: {result.summary}")
    return  # don't merge
```

### Sample output (diff with fake secret)

```
passed:   False
severity: error
summary:  SECRET detected: AWS access key, AWS secret key (2 finding(s))
details.secrets.findings:
  [{'pattern': 'AWS access key', 'line_number': 2, 'snippet': 'AWS_ACCESS_KEY_ID = "***REDACTED***"'},
   {'pattern': 'AWS secret key', 'line_number': 3, 'snippet': '***REDACTED***'}]
```

---

## `verify_tests`

**File:** `verify_tests.py`

Auto-detects the project's test runner (pytest, bun test, npm test) and runs it
in a subprocess. Captures exit code, pass/fail counts, and failure snippets.

### Signature

```python
async def verify_tests(
    project_root: Path,
    *,
    runner_cmd: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> VerifyResult
```

- `runner_cmd` overrides auto-detection.
- `env` merges extra environment variables into the subprocess environment.

### Example call (from a project loop)

```python
from pathlib import Path
from agent.skills.verifiers import verify_tests

result = await verify_tests(Path("/repo"))
if not result.passed:
    await bridge.notify(f"Tests FAILED: {result.summary}")
    # result.details["counts"]["failed"] — count of failures
    # result.details["counts"]["failure_snippets"] — first 500 chars each
```

### Sample output (tiny fixture project, 2 passing tests)

```
passed:   True
severity: info
summary:  verify_tests passed: 2 passed
details.counts: {'passed': 2, 'failed': 0, 'errors': 0, 'warnings': 0}
```

---

## `verify_intent` (v2 — not yet implemented)

**File:** `verify_intent.py` (stub)

Given the full agent-state log and the original spec, asks Claude:
"Is this agent still on-mission?"

Returns one of:
- `RECOMMEND_CONTINUE` — looks on-mission; proceed
- `RECOMMEND_PAUSE` — drifting; surface to supervisor
- `RECOMMEND_ESCALATE_TO_NATHAN` — off-mission or safety concern; halt and notify

**Implementation deferred to v2.** The stub file documents the intended API
and design constraints. Implement when `verify_diff` + `verify_tests` are
integrated and the research-loop architecture is more stable.

---

## Cost per call

| Verifier | Typical cost | Notes |
|----------|-------------|-------|
| `verify_diff` (no intent) | $0.00 | Pure local regex + py_compile |
| `verify_diff` (with intent) | ~$0.03–$0.05 | One bridge call, capped at $0.10 |
| `verify_tests` | $0.00 | Subprocess only |
| `verify_intent` (v2) | ~$0.05–$0.10 | One bridge call, capped at $0.10 |

Budget is enforced via `cost_estimate_usd` passed to the bridge — the bridge's
own budget gate will reject if the daily limit is exceeded.

---

## Timeout

All verifiers enforce a **60-second wall-clock limit** via `asyncio.wait_for`.
If exceeded, they return:

```
passed:   False
severity: warn
summary:  "verifier timed out after 60s"
```

The subprocess used by `verify_tests` is killed by the event loop cancellation
when the timeout fires.

---

## Limitations

- **No deep static analysis.** Secret detection is regex-based — it catches
  common patterns but will miss obfuscated or env-interpolated secrets.
- **No semantic test coverage.** `verify_tests` reports counts but doesn't
  measure what code paths the tests actually exercise.
- **No security audit depth.** No Bandit/Semgrep integration; could be added
  as a sibling verifier `verify_security.py` without touching this module.
- **Intent match is text-only.** The bridge call judges the diff as text, not
  as a semantic code graph.
- **Pytest parsing is heuristic.** Output format varies across pytest versions.

---

## Integration hook points

| Integration | File:line | What to add |
|-------------|-----------|-------------|
| tg-coder merge gate | `agent/src/agent/skills/issue_review.py` — before any `commit/push` action | Call `verify_diff` on the staged diff; block if not passed |
| Research-loop post-commit | Project-loop agent (separate dispatch) — after `git commit` step | Call `verify_tests` on the project root |
| Self-review enrichment | `agent/src/agent/skills/self_review.py:332` — after bridge call | Pull `verify_intent` results into the issue-discovery prompt |

---

## `verify_training`

**File:** `verify_training.py`

Gates a completed ML training job: confirms the run actually trained rather than
burned compute silently.

### Expected `run_dir/` layout

```
run_dir/
├── metrics.jsonl          # Primary — newline-delimited JSON
│                          # Each line: {"step":N,"loss":F,"val_loss":F|null,
│                          #             "lr":F,"wall_seconds":F}
├── metrics.csv            # Fallback if .jsonl absent (same columns as headers)
├── checkpoints/
│   └── model.safetensors  # Any of .pt .safetensors .bin .ckpt .pth ≥ 1 MB
├── config.json            # Run config (read but not validated)
└── eval.json              # (optional) final eval metrics dict
```

The verifier creates this convention; project training agents must produce these
files.

### Checks + severities

| # | Check | Severity on failure |
|---|-------|---------------------|
| 1 | **Run-actually-progressed** — ≥ `expected_min_steps` entries in metrics | `error` |
| 2 | **Loss decreased** — second-half mean ≤ first-half mean + 1 % | `error` |
| 3 | **No NaN/Inf** — any non-finite loss or val_loss entry | `fatal` (short-circuits) |
| 4 | **Checkpoint exists + non-empty** — ≥ 1 file ≥ 1 MB | `error` |
| 5 | **Val metric vs baseline** — if `baseline_dir` given, compares eval.json | `warn` |
| 6 | **Wall-time sanity** — reported `wall_seconds` vs actual span > 50 % divergence | `warn` |
| 7 | **Loss cap** — if `expected_max_loss` given and final loss exceeds it | `error` |

All checks run (except NaN/Inf which short-circuits). The worst severity across
all checks is returned. `passed = severity in {"info", "warn"}`.

### Signature

```python
async def verify_training(
    *,
    run_dir: Path,
    baseline_dir: Path | None = None,
    expected_min_steps: int = 100,
    expected_max_loss: float | None = None,
) -> VerifyResult
```

### Cost

Near-zero, local-only. Pure stdlib (`json`, `csv`, `math`). No Claude calls, no
Modal calls, no network. Completes in < 2 s for up to ~10 k metric rows.

### Example call

```python
from pathlib import Path
from agent.skills.verifiers import verify_training

result = await verify_training(
    run_dir=Path("/runs/finetune-20260422"),
    baseline_dir=Path("/runs/finetune-baseline"),
    expected_min_steps=500,
    expected_max_loss=1.5,
)
if not result.passed:
    await bridge.notify(f"Training FAILED: {result.summary}")
    # result.details["min_steps"]     — step count check
    # result.details["monotonic"]     — loss trend check
    # result.details["finite"]        — NaN/Inf check
    # result.details["checkpoint"]    — checkpoint check
    # result.details["baseline_comparison"] — vs baseline
    # result.details["wall_time"]     — clock sanity check
    # result.details["loss_cap"]      — cap check
```

### How project agents wire it

After a Modal training job returns, the project loop calls `verify_training`.
If `passed=False` → mark the project blocked and send a Telegram notification
(do not commit the checkpoint or advance the project state). If `passed=True`
→ commit the `eval.json` and any synthesis artifacts, then continue the loop.

```python
# Typical project-loop integration pattern
training_result = await modal_client.run_training(config)
verify = await verify_training(
    run_dir=training_result.artifact_dir,
    baseline_dir=last_good_run_dir,
)
if not verify.passed:
    await telegram.send(f"[BLOCKED] Training gate: {verify.summary}")
    project.state = "blocked"
    return
# Proceed — commit artifacts, update Notion, continue loop.
```

---

## Roadmap

- **v2 `verify_intent`** — implement when the research-loop is calling it.
  Trigger: `verify_intent` would be invoked >20x/day.
- **`verify_security`** — wraps Bandit or Semgrep as a sibling verifier. Add
  when the project regularly handles user-controlled input.
- **`verify_test_coverage`** — compare coverage delta between `HEAD~1` and
  `HEAD` using `pytest-cov`. Useful if test deletion is suspected.
- **Dedicated agent tier** — upgrade verifiers from library functions to
  full Claude SDK agents when daily call volume exceeds ~100 and latency
  becomes a bottleneck.
