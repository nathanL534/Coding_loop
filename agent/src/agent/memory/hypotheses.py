"""Hypothesis tracking — typed L3 wrapper for experiment hypothesis management.

Stores hypothesis attempts keyed by project and content hash in L3.
Uses Jaccard token overlap for similarity matching (no embedding dependencies).

Key format: hyp:{project}:{hash12}
Tags:       project:{slug}, hyp_result:{result}
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Literal

from .store import Layer, MemoryStore, TrustLevel

log = logging.getLogger("agent.memory.hypotheses")

Result = Literal["success", "null", "failure", "blocked"]


@dataclass
class Attempt:
    hypothesis_id: str
    hypothesis: str
    project: str
    result: Result
    notes: str
    run_id: str | None
    recorded_ts: float


def _hash12(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _tokenize(text: str) -> set[str]:
    """Split on whitespace + punctuation into lowercase tokens."""
    import re
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


class HypothesisLog:
    """Typed wrapper over L3 for hypothesis tracking."""

    def __init__(self, store: MemoryStore) -> None:
        self._store = store

    def record_attempt(
        self,
        hypothesis: str,
        project: str,
        *,
        result: Result,
        notes: str,
        run_id: str | None = None,
    ) -> str:
        """Record an experiment attempt. Returns the hypothesis_id (12-char sha256)."""
        hyp_id = _hash12(hypothesis)
        key = f"hyp:{project}:{hyp_id}"
        content = json.dumps(
            {
                "hypothesis": hypothesis,
                "project": project,
                "result": result,
                "notes": notes,
                "run_id": run_id,
                "recorded_ts": time.time(),
            }
        )
        existing = self._store.by_key(Layer.L3, key)
        if existing is not None:
            # Update: overwrite with latest result (same hypothesis, re-tested).
            self._store.update(existing.id, content=content)
            log.info("hypotheses: updated hyp=%s project=%s result=%s", hyp_id, project, result)
        else:
            self._store.put(
                layer=Layer.L3,
                trust=TrustLevel.SYSTEM,
                key=key,
                content=content,
                source=f"research:{project}",
                tags=(f"project:{project}", f"hyp_result:{result}", "skill:hypotheses"),
            )
            log.info("hypotheses: recorded hyp=%s project=%s result=%s", hyp_id, project, result)
        return hyp_id

    def find_similar(
        self,
        hypothesis: str,
        project: str,
        *,
        threshold: float = 0.7,
    ) -> list[Attempt]:
        """Return attempts whose hypothesis text Jaccard-overlaps >= threshold.

        Searches all L3 entries tagged with project:{project} and skill:hypotheses.
        """
        # Pull all entries for this project.
        all_entries = self._store.list_layer(Layer.L3, limit=500)
        project_tag = f"project:{project}"
        skill_tag = "skill:hypotheses"

        query_tokens = _tokenize(hypothesis)
        results: list[Attempt] = []

        for entry in all_entries:
            if project_tag not in entry.tags or skill_tag not in entry.tags:
                continue
            try:
                data = json.loads(entry.content)
            except (json.JSONDecodeError, ValueError):
                continue
            candidate_tokens = _tokenize(data.get("hypothesis", ""))
            score = _jaccard(query_tokens, candidate_tokens)
            if score >= threshold:
                results.append(
                    Attempt(
                        hypothesis_id=_hash12(data.get("hypothesis", "")),
                        hypothesis=data.get("hypothesis", ""),
                        project=data.get("project", project),
                        result=data.get("result", "null"),
                        notes=data.get("notes", ""),
                        run_id=data.get("run_id"),
                        recorded_ts=data.get("recorded_ts", 0.0),
                    )
                )

        # Sort by similarity descending.
        results.sort(
            key=lambda a: _jaccard(_tokenize(a.hypothesis), query_tokens),
            reverse=True,
        )
        return results

    def summary(self, project: str) -> dict:
        """Return aggregate stats for a project's hypothesis attempts."""
        all_entries = self._store.list_layer(Layer.L3, limit=500)
        project_tag = f"project:{project}"
        skill_tag = "skill:hypotheses"

        attempts: list[Attempt] = []
        for entry in all_entries:
            if project_tag not in entry.tags or skill_tag not in entry.tags:
                continue
            try:
                data = json.loads(entry.content)
            except (json.JSONDecodeError, ValueError):
                continue
            attempts.append(
                Attempt(
                    hypothesis_id=_hash12(data.get("hypothesis", "")),
                    hypothesis=data.get("hypothesis", ""),
                    project=data.get("project", project),
                    result=data.get("result", "null"),
                    notes=data.get("notes", ""),
                    run_id=data.get("run_id"),
                    recorded_ts=data.get("recorded_ts", 0.0),
                )
            )

        by_result: dict[str, int] = {}
        for a in attempts:
            by_result[a.result] = by_result.get(a.result, 0) + 1

        successes = [a for a in attempts if a.result == "success"]
        failures = [a for a in attempts if a.result == "failure"]

        return {
            "total_attempts": len(attempts),
            "by_result": by_result,
            "top_failures": [
                {"hypothesis": a.hypothesis, "notes": a.notes}
                for a in sorted(failures, key=lambda x: x.recorded_ts, reverse=True)[:3]
            ],
            "top_successes": [
                {"hypothesis": a.hypothesis, "notes": a.notes}
                for a in sorted(successes, key=lambda x: x.recorded_ts, reverse=True)[:3]
            ],
        }
