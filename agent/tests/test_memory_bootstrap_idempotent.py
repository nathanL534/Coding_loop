"""Verify that bootstrap_l2 is idempotent: running it twice is a no-op."""
from pathlib import Path

import pytest
import yaml

from agent.memory.bootstrap import bootstrap_l2
from agent.memory.store import Layer, MemoryStore


@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    s = MemoryStore(tmp_path / "memory.db")
    yield s
    s.close()


def test_bootstrap_idempotent(tmp_path: Path, store: MemoryStore) -> None:
    profile = tmp_path / "profile.yaml"
    profile.write_text(
        yaml.safe_dump(
            {
                "name": "Nathan",
                "role": "technical founder",
                "timezone": "America/New_York",
            }
        )
    )

    # First run: inserts 3 entries.
    n1 = bootstrap_l2(store, profile)
    assert n1 == 3

    # Second run: all keys already present → 0 new inserts.
    n2 = bootstrap_l2(store, profile)
    assert n2 == 0

    # DB still has exactly 3 L2 entries.
    l2 = store.list_layer(Layer.L2)
    assert len(l2) == 3


def test_bootstrap_partial_rerun(tmp_path: Path, store: MemoryStore) -> None:
    """If we add a new key to the profile, only the new key is inserted."""
    profile = tmp_path / "profile.yaml"
    profile.write_text(yaml.safe_dump({"name": "Nathan"}))
    assert bootstrap_l2(store, profile) == 1

    # Add a new key.
    profile.write_text(yaml.safe_dump({"name": "Nathan", "role": "founder"}))
    assert bootstrap_l2(store, profile) == 1  # only "role" is new

    l2 = store.list_layer(Layer.L2)
    assert len(l2) == 2


def test_bootstrap_missing_profile_is_noop(tmp_path: Path, store: MemoryStore) -> None:
    n = bootstrap_l2(store, tmp_path / "does-not-exist.yaml")
    assert n == 0
    assert store.list_layer(Layer.L2) == []
