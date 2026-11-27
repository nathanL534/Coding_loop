"""Unit tests for HypothesisLog memory module."""
from __future__ import annotations

from pathlib import Path

import pytest

from agent.memory.store import MemoryStore
from agent.memory.hypotheses import HypothesisLog


@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    s = MemoryStore(tmp_path / "hyp.db")
    yield s
    s.close()


@pytest.fixture
def log_(store: MemoryStore) -> HypothesisLog:
    return HypothesisLog(store)


# ---- record_attempt ----

def test_record_attempt_returns_12_char_id(log_: HypothesisLog) -> None:
    hyp_id = log_.record_attempt(
        "graded reward beats binary at 100M",
        "own-model",
        result="success",
        notes="validation loss dropped 15%",
    )
    assert isinstance(hyp_id, str)
    assert len(hyp_id) == 12


def test_record_attempt_is_stored(log_: HypothesisLog, store: MemoryStore) -> None:
    from agent.memory.store import Layer
    log_.record_attempt(
        "test hypothesis A",
        "proj-x",
        result="failure",
        notes="no improvement",
    )
    entries = store.list_layer(Layer.L3, limit=10)
    project_entries = [e for e in entries if "project:proj-x" in e.tags]
    assert len(project_entries) == 1


def test_record_attempt_upserts_on_same_hypothesis(log_: HypothesisLog, store: MemoryStore) -> None:
    from agent.memory.store import Layer
    log_.record_attempt("same hyp", "proj-y", result="failure", notes="first")
    log_.record_attempt("same hyp", "proj-y", result="success", notes="second try")
    entries = store.list_layer(Layer.L3, limit=10)
    proj_entries = [e for e in entries if "project:proj-y" in e.tags]
    assert len(proj_entries) == 1, "upsert should not create duplicate"


def test_record_attempt_with_run_id(log_: HypothesisLog) -> None:
    hyp_id = log_.record_attempt(
        "hyp with run id",
        "proj-z",
        result="null",
        notes="incomplete",
        run_id="run-abc123",
    )
    assert len(hyp_id) == 12


# ---- find_similar ----

def test_find_similar_exact_match(log_: HypothesisLog) -> None:
    log_.record_attempt("graded reward beats binary at 100M", "own-model", result="failure", notes="nope")
    matches = log_.find_similar("graded reward beats binary at 100M", "own-model")
    assert len(matches) == 1
    assert matches[0].result == "failure"


def test_find_similar_near_match(log_: HypothesisLog) -> None:
    log_.record_attempt(
        "graded reward signal outperforms binary reward at 100M scale",
        "own-model",
        result="success",
        notes="strong result",
    )
    # Slight variation.
    matches = log_.find_similar(
        "graded reward signal beats binary reward at 100M scale",
        "own-model",
        threshold=0.5,
    )
    assert len(matches) >= 1


def test_find_similar_no_match_different_project(log_: HypothesisLog) -> None:
    log_.record_attempt("hypothesis X", "project-a", result="success", notes="done")
    matches = log_.find_similar("hypothesis X", "project-b")
    assert matches == []


def test_find_similar_below_threshold_not_returned(log_: HypothesisLog) -> None:
    log_.record_attempt("completely unrelated topic about apples", "proj", result="null", notes="")
    matches = log_.find_similar("transformers outperform LSTMs on NLP", "proj", threshold=0.7)
    assert matches == []


def test_find_similar_returns_sorted_by_similarity(log_: HypothesisLog) -> None:
    log_.record_attempt("graded reward beats binary at 100M scale", "p", result="failure", notes="a")
    log_.record_attempt("reward shaping outperforms standard RL", "p", result="success", notes="b")
    # Query closer to first hypothesis.
    matches = log_.find_similar("graded reward signal beats binary at 100M", "p", threshold=0.3)
    assert len(matches) >= 1
    # First result should be the closer one.
    assert "graded" in matches[0].hypothesis.lower()


# ---- summary ----

def test_summary_empty_project(log_: HypothesisLog) -> None:
    s = log_.summary("nonexistent-project")
    assert s["total_attempts"] == 0
    assert s["by_result"] == {}


def test_summary_counts_by_result(log_: HypothesisLog) -> None:
    log_.record_attempt("h1", "proj", result="success", notes="")
    log_.record_attempt("h2", "proj", result="failure", notes="")
    log_.record_attempt("h3", "proj", result="failure", notes="")
    log_.record_attempt("h4", "proj", result="null", notes="")

    s = log_.summary("proj")
    assert s["total_attempts"] == 4
    assert s["by_result"]["success"] == 1
    assert s["by_result"]["failure"] == 2
    assert s["by_result"]["null"] == 1


def test_summary_top_failures_and_successes(log_: HypothesisLog) -> None:
    log_.record_attempt("h-fail", "proj", result="failure", notes="bad run")
    log_.record_attempt("h-succ", "proj", result="success", notes="good run")

    s = log_.summary("proj")
    assert any("h-fail" in f["hypothesis"] for f in s["top_failures"])
    assert any("h-succ" in f["hypothesis"] for f in s["top_successes"])


# ---- roundtrip ----

def test_record_find_summary_roundtrip(log_: HypothesisLog) -> None:
    log_.record_attempt("hypothesis alpha", "rp", result="success", notes="alpha worked")
    log_.record_attempt("hypothesis beta", "rp", result="failure", notes="beta failed")

    similar_alpha = log_.find_similar("hypothesis alpha", "rp", threshold=0.5)
    assert len(similar_alpha) >= 1
    assert similar_alpha[0].result == "success"

    s = log_.summary("rp")
    assert s["total_attempts"] == 2
    assert s["by_result"].get("success", 0) == 1
    assert s["by_result"].get("failure", 0) == 1
