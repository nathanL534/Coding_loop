"""verify_intent — checks whether an autonomous agent loop is still on-mission.

STATUS: v2 / not yet wired. Documented here for future implementation.

Design:
    Given the full agent-state log (what the project agent has done so far)
    and the original spec, ask Claude:
      "Is this still on-mission, or has it drifted?"

    Returns one of:
        RECOMMEND_CONTINUE   — looks on-mission; proceed
        RECOMMEND_PAUSE      — unclear or drifting; surface to supervisor
        RECOMMEND_ESCALATE_TO_NATHAN — off-mission or safety concern; halt and notify

Limitations (v1 → v2 upgrade triggers):
    - No semantic understanding of codebase graph — only text diff of agent log.
    - No project-specific heuristics (e.g. "this project never touches voice/").
    - Escalation routing is hardcoded; v2 should read from config.
    - Cost per call ~$0.05–$0.10; upgrade to a dedicated agent when >100 calls/day.

Usage (future):
    result = await verify_intent(
        agent_log="[step 1] edited foo.py\n[step 2] created bar.py\n...",
        original_spec="Build a CLI that converts JSON to CSV.",
        bridge_client=bridge,
    )
    if result.details.get("recommendation") == "RECOMMEND_ESCALATE_TO_NATHAN":
        await bridge.notify("Agent loop escalation: " + result.summary)
"""
from __future__ import annotations

# This module is intentionally left as a stub. Implementation is deferred to v2.
# See VERIFIERS.md for full design.

from agent.skills.verifiers.models import VerifyResult  # noqa: F401 (re-exported for typing)

__all__: list[str] = []
