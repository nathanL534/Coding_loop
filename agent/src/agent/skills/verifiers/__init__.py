"""Codebase verifier skills for autonomous research-project loops.

Each verifier is a pure async function returning a VerifyResult.
The caller decides what to do with the result (merge-gate, Telegram alert, etc.).

Available verifiers:
  - verify_diff:     syntax, secrets, protected-file, and intent checks on a git diff
  - verify_tests:    runs the project's test suite and captures pass/fail counts
  - verify_training: checks that a training job actually trained vs burned compute
  - verify_intent:   (v2) checks whether the agent loop is still on-mission
"""
from agent.skills.verifiers.verify_diff import verify_diff
from agent.skills.verifiers.verify_tests import verify_tests
from agent.skills.verifiers.verify_training import verify_training
from agent.skills.verifiers.models import VerifyResult

__all__ = ["verify_diff", "verify_tests", "verify_training", "VerifyResult"]
