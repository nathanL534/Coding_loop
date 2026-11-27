#!/usr/bin/env python3
"""compact_memory.py — roll old L4 conversation turns into L3 daily summaries.

Goal: keep the agent's L4 memory bounded.  Verbatim turns older than N days
are summarized (locally — no Claude call) into one L3 entry per chat per day,
then deleted from L4.  Today and yesterday stay verbatim so context recall
for current conversations is unaffected.

Run from host or container:
    python3 scripts/compact_memory.py --days 2 [--dry-run]

Wired via launchd as com.nathan.compact-memory (nightly).
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

DEFAULT_DB = os.environ.get(
    "AGENT_MEMORY_SQLITE",
    "/Users/nathan_mini/Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw",
)
# In practice we run this inside the container or via docker exec, so default
# to /memory/memory.sqlite which is the bind-mounted volume path.
INSIDE_CONTAINER_DB = Path("/memory/memory.sqlite")
SUMMARY_KEY_FMT = "summary-{chat}-{date}"


def _date_str(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _summarize_turn(role: str, content: str, cap: int = 280) -> str:
    """Lossy compression: first 240 chars + " … +N more" if longer.

    No Claude call — purely local trimming.  Good enough to preserve gist
    while bounded.
    """
    body = content.strip().replace("\n", " ")
    if len(body) <= cap:
        return f"{role}: {body}"
    omitted = len(body) - cap
    return f"{role}: {body[:cap]} … (+{omitted} chars)"


def compact(db_path: Path, keep_days: int, dry_run: bool) -> dict:
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    cutoff = time.time() - keep_days * 86400

    rows = con.execute(
        "SELECT id, key, content, created_ts, updated_ts, source, tags_json "
        "FROM memory WHERE layer='L4' AND key LIKE 'tg-%' AND created_ts < ? "
        "ORDER BY created_ts ASC",
        (cutoff,),
    ).fetchall()

    # Group by (chat_id, date).
    buckets: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        # keys look like tg-{chat_id}-user-{ts} or tg-{chat_id}-assistant-{ts}
        parts = r["key"].split("-")
        if len(parts) < 3:
            continue
        chat_id = parts[1]
        date = _date_str(r["created_ts"])
        buckets[(chat_id, date)].append(r)

    stats = {"buckets": len(buckets), "rows_compacted": 0, "summaries_written": 0}
    cur = con.cursor()
    for (chat_id, date), entries in buckets.items():
        # Sort within bucket by ts.
        entries.sort(key=lambda r: r["created_ts"])
        lines: list[str] = [
            f"# Conversation summary — chat {chat_id} — {date}",
            f"({len(entries)} turns compacted)",
            "",
        ]
        for r in entries:
            role = "USER" if "-user-" in r["key"] else "ASSISTANT"
            lines.append(_summarize_turn(role, r["content"]))
        summary = "\n".join(lines)
        summary_key = SUMMARY_KEY_FMT.format(chat=chat_id, date=date)

        if dry_run:
            stats["rows_compacted"] += len(entries)
            stats["summaries_written"] += 1
            continue

        # Upsert summary into L3 (schema has no UNIQUE on key, do it manually).
        existing = cur.execute(
            "SELECT id FROM memory WHERE layer='L3' AND key=? LIMIT 1",
            (summary_key,),
        ).fetchone()
        now = time.time()
        if existing:
            cur.execute(
                "UPDATE memory SET content=?, updated_ts=?, source=?, tags_json=? WHERE id=?",
                (summary, now, f"compaction:{date}", '["compaction"]', existing["id"]),
            )
        else:
            cur.execute(
                "INSERT INTO memory (layer, trust, key, content, source, tags_json, created_ts, updated_ts) "
                "VALUES ('L3','system',?,?,?,?,?,?)",
                (summary_key, summary, f"compaction:{date}", '["compaction"]', now, now),
            )
        # Delete the L4 entries.
        ids = [r["id"] for r in entries]
        cur.executemany("DELETE FROM memory WHERE id=?", [(i,) for i in ids])
        stats["rows_compacted"] += len(entries)
        stats["summaries_written"] += 1

    if not dry_run:
        con.commit()
    con.close()
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=2,
                    help="Keep this many days of L4 verbatim. Older turns get compacted.")
    ap.add_argument("--dry-run", action="store_true",
                    help="Show what would happen without writing.")
    ap.add_argument("--db", type=Path, default=None,
                    help="Path to memory.sqlite (default: detect inside-container path)")
    args = ap.parse_args()

    db = args.db or (INSIDE_CONTAINER_DB if INSIDE_CONTAINER_DB.exists() else None)
    if db is None or not db.exists():
        print(f"ERROR: memory.sqlite not found (tried {INSIDE_CONTAINER_DB})", file=sys.stderr)
        return 1

    stats = compact(db, keep_days=args.days, dry_run=args.dry_run)
    print(f"compact_memory: keep_days={args.days} dry_run={args.dry_run}")
    print(f"  buckets:           {stats['buckets']}")
    print(f"  L4 rows compacted: {stats['rows_compacted']}")
    print(f"  L3 summaries:      {stats['summaries_written']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
