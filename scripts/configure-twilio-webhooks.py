#!/usr/bin/env python3
"""Configure Twilio phone number webhook URLs via the Twilio REST API.

Usage:
    python scripts/configure-twilio-webhooks.py           # live update
    python scripts/configure-twilio-webhooks.py --dry-run # preview only

Reads credentials from Coding_loop/.env (relative to this script's parent directory).
Requires: twilio>=9.0, python-dotenv>=1.0 (both in claude-bridge pyproject.toml).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def redact(value: str) -> str:
    """Show first 3 + last 3 chars only; mask the rest."""
    if len(value) <= 8:
        return "***"
    return f"{value[:3]}...{value[-3:]}"


def load_env(env_path: Path) -> dict[str, str]:
    """Load .env file via python-dotenv and return non-empty string values."""
    try:
        from dotenv import dotenv_values
    except ImportError:
        print("ERROR: python-dotenv not installed. Run: pip install python-dotenv", file=sys.stderr)
        sys.exit(1)

    raw = dotenv_values(env_path)
    return {k: v for k, v in raw.items() if v and v.strip()}


def require_env(env: dict[str, str], *keys: str) -> None:
    missing = [k for k in keys if not env.get(k)]
    if missing:
        print(f"ERROR: Missing or empty env vars in .env: {missing}", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Configure Twilio webhook URLs.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print what would be set without calling the Twilio API.")
    args = parser.parse_args()

    # Locate .env: scripts/ is one level below Coding_loop/
    scripts_dir = Path(__file__).parent.resolve()
    env_path = scripts_dir.parent / ".env"

    if not env_path.exists():
        print(f"ERROR: .env not found at {env_path}", file=sys.stderr)
        sys.exit(1)

    env = load_env(env_path)
    require_env(env, "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN",
                "TWILIO_FROM_NUMBER", "TWILIO_WEBHOOK_BASE")

    account_sid   = env["TWILIO_ACCOUNT_SID"]
    auth_token    = env["TWILIO_AUTH_TOKEN"]
    from_number   = env["TWILIO_FROM_NUMBER"]
    webhook_base  = env["TWILIO_WEBHOOK_BASE"].rstrip("/")

    voice_url      = f"{webhook_base}/twilio/voice/inbound"
    status_cb_url  = f"{webhook_base}/twilio/voice/status"

    print("=" * 60)
    print("Twilio Webhook Configurator")
    print("=" * 60)
    print(f"  Account SID : {redact(account_sid)}")
    print(f"  Auth Token  : {redact(auth_token)}")
    print(f"  From number : {from_number}")
    print(f"  voice_url          : {voice_url}")
    print(f"  status_callback    : {status_cb_url}")
    print("=" * 60)

    if args.dry_run:
        print("\n[DRY RUN] Would call:")
        print(f"  client.incoming_phone_numbers(<sid>).update(")
        print(f"      voice_url={voice_url!r},")
        print(f"      voice_method='POST',")
        print(f"      status_callback={status_cb_url!r},")
        print(f"      status_callback_method='POST',")
        print(f"  )")
        print("\n[DRY RUN] No API calls were made.")
        return

    # ------------------------------------------------------------------
    # Live path
    # ------------------------------------------------------------------
    try:
        from twilio.rest import Client
    except ImportError:
        print("ERROR: twilio package not installed. Run: pip install twilio", file=sys.stderr)
        sys.exit(1)

    client = Client(account_sid, auth_token)

    # Look up phone number by E.164 string
    print(f"\nLooking up number {from_number} ...")
    results = client.incoming_phone_numbers.list(phone_number=from_number)
    if not results:
        print(f"ERROR: No Twilio number found matching {from_number}. "
              "Verify TWILIO_FROM_NUMBER and account credentials.", file=sys.stderr)
        sys.exit(1)

    number = results[0]
    print(f"Found number SID: {redact(number.sid)}")

    # Update webhook URLs
    print("Updating webhook URLs ...")
    updated = client.incoming_phone_numbers(number.sid).update(
        voice_url=voice_url,
        voice_method="POST",
        status_callback=status_cb_url,
        status_callback_method="POST",
    )

    # Confirmation block
    print("\n" + "=" * 60)
    print("CONFIGURATION APPLIED SUCCESSFULLY")
    print("=" * 60)
    print(f"  Phone number SID    : {redact(updated.sid)}")
    print(f"  Phone number        : {updated.phone_number}")
    print(f"  voice_url           : {updated.voice_url}")
    print(f"  voice_method        : {updated.voice_method}")
    print(f"  status_callback     : {updated.status_callback}")
    print(f"  status_callback_method: {updated.status_callback_method}")
    print("=" * 60)

    # Verify: re-fetch and compare
    print("\nVerifying (re-fetching number config from Twilio) ...")
    verify_results = client.incoming_phone_numbers.list(phone_number=from_number)
    if not verify_results:
        print("ERROR: Could not re-fetch number for verification.", file=sys.stderr)
        sys.exit(1)

    verified = verify_results[0]
    mismatches: list[str] = []
    if verified.voice_url != voice_url:
        mismatches.append(f"voice_url mismatch: got {verified.voice_url!r}, expected {voice_url!r}")
    if verified.status_callback != status_cb_url:
        mismatches.append(
            f"status_callback mismatch: got {verified.status_callback!r}, expected {status_cb_url!r}"
        )

    if mismatches:
        print("WARNING: Verification found mismatches:")
        for m in mismatches:
            print(f"  - {m}")
        sys.exit(1)
    else:
        print("Verification PASSED — voice_url and status_callback match exactly.")


if __name__ == "__main__":
    main()
