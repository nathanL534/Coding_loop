"""Research planner skill.

Reads a thesis.md doc, consults hypothesis log for prior attempts,
then asks Claude for the single best next experiment to run.

Usage:
    plan = await plan_next_experiment(bridge, store, board, thesis_doc_path=Path("thesis.md"))
    if plan is None:
        # budget overrun or missing thesis — check logs
        ...

Cost cap: $0.30 per call.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...memory.hypotheses import HypothesisLog
from ...memory.store import Layer, MemoryStore, TrustLevel

log = logging.getLogger("agent.skills.research.planner")

# The task_id prefix routes through the bridge's _WEB_ALLOWED_PREFIXES.
_TASK_ID_PREFIX = "research-planner"
_COST_CAP = 0.30


@dataclass
class ExperimentPlan:
    name: str
    hypothesis: str
    model_arch: str
    dataset: str
    hyperparams: dict
    expected_runtime_minutes: int
    expected_cost_usd: float
    success_metric: str
    abort_criteria: str


_PLANNER_SYSTEM = """\
You are an autonomous ML research assistant. Your job is to propose the single best
next experiment for a running research project.

Rules:
- Return ONLY valid JSON on a single line — no markdown fences, no preamble.
- The JSON must match this exact schema:
  {"name": str, "hypothesis": str, "model_arch": str, "dataset": str,
   "hyperparams": {str: any}, "expected_runtime_minutes": int,
   "expected_cost_usd": float, "success_metric": str, "abort_criteria": str}
- "hypothesis" must be a crisp, falsifiable claim (one sentence).
- Do NOT repeat a hypothesis that has already been attempted (previous attempts listed below).
- "expected_cost_usd" must be a realistic cloud-GPU cost estimate.
- Use WebSearch / WebFetch if you need to look up current benchmarks or architectures.
"""


def _format_prior_attempts(attempts: list) -> str:
    if not attempts:
        return "(none yet)"
    lines = []
    for a in attempts[:10]:
        lines.append(f"  - [{a.result.upper()}] {a.hypothesis} — {a.notes[:120]}")
    return "\n".join(lines)


def _build_prompt(
    thesis_text: str,
    prior_attempts_text: str,
    open_issues_text: str,
) -> str:
    return (
        f"## Thesis document\n\n{thesis_text}\n\n"
        f"## Previously attempted hypotheses\n\n{prior_attempts_text}\n\n"
        f"## Open issues / blockers\n\n{open_issues_text}\n\n"
        "Based on the thesis, prior work, and open issues, propose the single best next experiment.\n"
        "Output ONLY the JSON object."
    )


def _extract_json(content: str) -> dict | None:
    """Pull the first {...} blob out of Claude's response."""
    for line in reversed(content.strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                pass
    try:
        return json.loads(content.strip())
    except json.JSONDecodeError:
        return None


def _validate_plan(raw: dict) -> ExperimentPlan | None:
    """Validate required fields and return ExperimentPlan or None."""
    required = [
        "name", "hypothesis", "model_arch", "dataset",
        "hyperparams", "expected_runtime_minutes",
        "expected_cost_usd", "success_metric", "abort_criteria",
    ]
    for field_name in required:
        if field_name not in raw:
            log.warning("planner: missing field %r in JSON", field_name)
            return None
    try:
        return ExperimentPlan(
            name=str(raw["name"]),
            hypothesis=str(raw["hypothesis"]),
            model_arch=str(raw["model_arch"]),
            dataset=str(raw["dataset"]),
            hyperparams=dict(raw["hyperparams"]) if isinstance(raw["hyperparams"], dict) else {},
            expected_runtime_minutes=int(raw["expected_runtime_minutes"]),
            expected_cost_usd=float(raw["expected_cost_usd"]),
            success_metric=str(raw["success_metric"]),
            abort_criteria=str(raw["abort_criteria"]),
        )
    except (TypeError, ValueError) as e:
        log.warning("planner: type coercion failed: %s", e)
        return None


async def plan_next_experiment(
    bridge: Any,
    store: MemoryStore,
    board: Any,
    *,
    thesis_doc_path: Path,
    per_project_cap: float = 5.0,
    max_run_minutes: int = 480,
) -> ExperimentPlan | None:
    """Plan the next experiment based on the thesis doc and hypothesis history.

    Args:
        bridge:            BridgeClient instance.
        store:             MemoryStore for hypothesis + L4 memory.
        board:             IssueBoard for filing P1 issues on budget overrun.
        thesis_doc_path:   Path to the project's thesis.md file.
        per_project_cap:   Maximum allowed expected_cost_usd (default $5).
        max_run_minutes:   Maximum allowed expected_runtime_minutes (default 8h).

    Returns ExperimentPlan on success, None on validation failure or missing thesis.
    """
    # 1. Read thesis doc.
    if not thesis_doc_path.exists():
        log.warning("planner: thesis doc not found: %s", thesis_doc_path)
        return None

    thesis_text = thesis_doc_path.read_text(encoding="utf-8")
    if not thesis_text.strip():
        log.warning("planner: thesis doc is empty: %s", thesis_doc_path)
        return None

    # 2. Extract project slug from the path (parent directory name).
    project_slug = thesis_doc_path.parent.name

    # 3. Pull prior hypothesis attempts.
    hyp_log = HypothesisLog(store)
    # Use a broad similarity check (threshold=0) to get all attempts.
    all_entries = store.list_layer(Layer.L3, limit=200)
    project_tag = f"project:{project_slug}"
    prior_attempts = []
    for entry in all_entries:
        if project_tag in entry.tags and "skill:hypotheses" in entry.tags:
            try:
                import json as _json
                data = _json.loads(entry.content)
                from ...memory.hypotheses import Attempt, _hash12
                prior_attempts.append(
                    Attempt(
                        hypothesis_id=_hash12(data.get("hypothesis", "")),
                        hypothesis=data.get("hypothesis", ""),
                        project=data.get("project", project_slug),
                        result=data.get("result", "null"),
                        notes=data.get("notes", ""),
                        run_id=data.get("run_id"),
                        recorded_ts=data.get("recorded_ts", 0.0),
                    )
                )
            except Exception:
                pass

    prior_attempts_text = _format_prior_attempts(prior_attempts)

    # 4. Pull open issues for this project.
    open_issues_text = "(none)"
    try:
        issues = await board.list_open(limit=5)
        project_issues = [i for i in issues if project_slug in (i.tags or [])]
        if project_issues:
            open_issues_text = "\n".join(
                f"  - [{i.priority}] {i.title}: {i.body[:100]}" for i in project_issues
            )
    except Exception as e:
        log.warning("planner: could not fetch open issues: %s", e)

    # 5. Build prompt and call bridge.
    prompt = _build_prompt(thesis_text, prior_attempts_text, open_issues_text)
    ts = int(time.time())
    task_id = f"{_TASK_ID_PREFIX}-{ts}"

    log.info("planner: calling bridge task_id=%s project=%s", task_id, project_slug)

    try:
        res = await bridge.complete(
            prompt=prompt,
            system=_PLANNER_SYSTEM,
            tools=[{"name": "WebSearch"}, {"name": "WebFetch"}],
            task_id=task_id,
            max_turns=6,
            cost_estimate_usd=_COST_CAP,
        )
    except Exception as e:
        log.error("planner: bridge call failed: %s", e)
        return None

    # 6. Parse and validate JSON.
    raw = _extract_json(res.content)
    if raw is None:
        log.warning("planner: bridge returned no JSON. content=%r", res.content[:200])
        return None

    plan = _validate_plan(raw)
    if plan is None:
        log.warning("planner: JSON validation failed")
        return None

    # 7. Check find_similar — warn if this hypothesis was already tried.
    similar = hyp_log.find_similar(plan.hypothesis, project_slug, threshold=0.7)
    if similar:
        log.warning(
            "planner: proposed hypothesis is similar to %d prior attempt(s); "
            "first: %r [%s]",
            len(similar),
            similar[0].hypothesis[:80],
            similar[0].result,
        )

    # 8. Budget/time validation.
    if plan.expected_cost_usd > per_project_cap:
        err = (
            f"planner overshot budget: proposed ${plan.expected_cost_usd:.2f} "
            f"> cap ${per_project_cap:.2f}"
        )
        log.error("planner: %s", err)
        try:
            await board.create(
                f"[{project_slug}] planner overshot budget",
                err,
                source="research_planner",
                priority="P1",
                tags=["research", project_slug, "budget-overrun"],
            )
        except Exception as be:
            log.warning("planner: board.create failed: %s", be)
        return None

    if plan.expected_runtime_minutes > max_run_minutes:
        err = (
            f"planner overshot runtime: proposed {plan.expected_runtime_minutes}min "
            f"> cap {max_run_minutes}min"
        )
        log.error("planner: %s", err)
        try:
            await board.create(
                f"[{project_slug}] planner overshot runtime",
                err,
                source="research_planner",
                priority="P1",
                tags=["research", project_slug, "budget-overrun"],
            )
        except Exception as be:
            log.warning("planner: board.create failed: %s", be)
        return None

    log.info(
        "planner: plan ready name=%r hypothesis=%r cost=$%.2f runtime=%dmin",
        plan.name,
        plan.hypothesis[:60],
        plan.expected_cost_usd,
        plan.expected_runtime_minutes,
    )
    return plan
