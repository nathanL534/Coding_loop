"""Minimal test fixture used by test_verify_tests_runs_pytest."""


def test_addition() -> None:
    assert 1 + 1 == 2


def test_string() -> None:
    assert "hello".upper() == "HELLO"
