# Claude Bridge — Operations Guide

## Session persistence

Claude Bridge maintains per-task session state so that multiple turns in the same
conversation (a Telegram thread, a Twilio voice call) share context in Claude rather
than starting fresh each time.

**Where sessions live**

```
~/.claude-bridge/sessions.json
```

Each entry maps a `task_id` to the Claude session UUID and metadata:

```json
{
  "tg-12345678": {
    "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    "created_at": 1713801600.0,
    "last_used_at": 1713805200.0,
    "turns": 7
  }
}
```

**How to wipe sessions**

Remove the file — it is safe to delete at any time:

```sh
rm ~/.claude-bridge/sessions.json
```

The next inbound message for any task will create a fresh session automatically.

**Session lifetime**

Sessions are pruned after **7 days** of inactivity (based on `last_used_at`).
Pruning is not automatic on a schedule — it runs when the bridge starts and on each
new turn for the affected task. Voice sessions are deleted immediately when the
call ends (via the `/twilio/voice/status` webhook with `CallStatus=completed`).

**Excluded task_id prefixes**

The following task types are always spawned as a blank-slate session — they are
never resumed and never written to the session store:

| Pattern | Reason |
|---------|--------|
| `smoke` | Health-check probe — must not carry state |
| `heartbeat-*` | Autonomous wake pulses — each is independent |
| *(empty string)* | No task context available |
