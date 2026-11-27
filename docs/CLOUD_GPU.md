# Cloud GPU Dispatch — Modal v1

Autonomous ML training jobs are dispatched from the agent container to Modal's cloud GPU fleet. A hard daily/monthly cap prevents runaway spending even if the agent loops forever.

---

## Why Modal

- Per-second billing — no hourly minimums; you pay only for actual wall time
- Python-native SDK with `@app.function` / `Function.lookup` — no YAML
- A100 / H100 / H200 / T4 / L4 all available on-demand
- Image builds are cached on rerun (fast cold starts after first run)
- Free tier: $30 credit, then pay-as-you-go with a card

---

## Cost Rates

Rates from [modal.com/pricing](https://modal.com/pricing) — captured **2026-04-22**.

| GPU | Per-second | Per-hour |
|-----|-----------|----------|
| A100 40GB | $0.000306 | $1.10 |
| A100 80GB | $0.000583 | $2.10 |
| H100 | $0.000972 | $3.50 |
| H200 | $0.001111 | $4.00 |
| T4 | $0.000076 | $0.274 |
| L4 | $0.000222 | $0.80 |

**Note:** These are on-demand prices. Modal also offers spot/preemptible at roughly half price — that is NOT implemented in v1 (see Roadmap).

If Modal updates their pricing, edit `_GPU_RATES` in `agent/src/agent/skills/cloud_gpu/cost_estimator.py` and update `RATES_DATE`.

---

## Setup

### 1. Get Modal credentials

```bash
pip install modal
modal token new        # opens browser → stores in ~/.modal.toml
modal token show       # prints MODAL_TOKEN_ID and MODAL_TOKEN_SECRET
```

Or generate tokens from the Modal dashboard at [modal.com/settings](https://modal.com/settings).

### 2. Add to your `.env`

```bash
# Required — Modal auth
MODAL_TOKEN_ID=ak-...
MODAL_TOKEN_SECRET=as-...

# Optional — override default spend caps ($10/day, $200/month)
CLOUD_DAILY_CAP_USD=20
CLOUD_MONTHLY_CAP_USD=300
```

The agent container receives these via `docker-compose.yml` env passthrough (already wired for `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`).

### 3. Deploy your training function to Modal

Your training code must be a Modal app. Minimal example:

```python
# training/train.py
import modal

app = modal.App("my-training-app")

@app.function(gpu="A100", timeout=3600)
def run_experiment(config: dict) -> dict:
    # your training loop
    return {"loss": 0.04, "perplexity": 12.1}
```

Deploy once:
```bash
modal deploy training/train.py
```

---

## Dispatching a Job from the Agent

```python
from agent.skills.cloud_gpu import dispatch_modal_job, CloudBudgetTracker, BudgetExceeded

async def run_experiment(config: dict) -> None:
    tracker = CloudBudgetTracker(
        daily_cap_usd=float(os.environ.get("CLOUD_DAILY_CAP_USD", "10")),
        monthly_cap_usd=float(os.environ.get("CLOUD_MONTHLY_CAP_USD", "200")),
    )

    try:
        result = await dispatch_modal_job(
            app_name="my-training-app",
            function_name="run_experiment",
            kwargs={"config": config},
            gpu_type="A100",
            timeout_s=3600,
            budget_tracker=tracker,
        )
    except BudgetExceeded as e:
        print(f"Blocked: {e.cap_type} cap ${e.cap_usd:.2f} would be exceeded")
        return

    print(f"Done: cost=${result.cost_usd:.4f}, wall={result.wall_seconds}s")
    print(result.return_value)
```

### JobResult fields

| Field | Type | Description |
|-------|------|-------------|
| `success` | bool | True if the Modal function returned normally |
| `return_value` | Any | The value returned by your Modal function |
| `cost_usd` | float | Actual cost (wall_seconds × rate, rounded up to nearest cent) |
| `wall_seconds` | int | Real wall-clock seconds |
| `logs_tail` | str | Last 200 lines of stdout/stderr from the container |
| `error` | str or None | Error message if success=False |

---

## Budget Tracking

### How it works

1. **Before submitting** — `reserve(estimated_cost)` is called. If the estimated cost would push `spent_today + outstanding_reservations` over `daily_cap` or `monthly_cap`, `BudgetExceeded` is raised and no Modal call is made.

2. **After the job** — `settle(reservation_id, actual_cost)` is called. The reservation is removed; actual spend is added to `spent_today_usd` and `spent_this_month_usd`.

3. **On failure/timeout** — `settle(reservation_id, actual_usd=0.0)` is called. The reservation is cleared; no spend is recorded.

### State file

Default: `~/.cloud-budget.json`  
Override: `CLOUD_BUDGET_STATE=/path/to/file`

```json
{
  "day": "2026-04-22",
  "month_key": "2026-04",
  "spent_today_usd": 3.14,
  "spent_this_month_usd": 47.20,
  "reservations": [
    {"id": "abc-123", "amount": 1.10, "ts": 1745300000}
  ]
}
```

### Day rollover

On the first call of a new calendar day, `spent_today_usd` is reset to 0 and any stale reservations are cleared. Monthly totals roll over similarly on the first call of a new month.

### Telegram /budget augmentation

When the user sends `/budget` via Telegram, the bridge replies with Claude API spend. The agent side additionally pushes a follow-up message:

```
☁️ Cloud GPU spend
  Today: $3.14 / $10.00
  Month: $47.20 / $200.00
```

This is wired in `agent/main.py` → `_notify_cloud_budget()`.

---

## Environment Variables Reference

| Variable | Default | Purpose |
|----------|---------|---------|
| `MODAL_TOKEN_ID` | — | Modal auth (required for real jobs) |
| `MODAL_TOKEN_SECRET` | — | Modal auth (required for real jobs) |
| `CLOUD_DAILY_CAP_USD` | `10.0` | Max GPU spend per calendar day |
| `CLOUD_MONTHLY_CAP_USD` | `200.0` | Max GPU spend per calendar month |
| `CLOUD_BUDGET_STATE` | `~/.cloud-budget.json` | Path to spend state file |

---

## Roadmap (deferred from v1)

- **Spot/preemptible pricing** — Modal's spot A100 is roughly half price. Not implemented in v1. The cost estimator uses on-demand rates (conservative). Implementing spot would require handling preemptions and partial-run billing.
- **RunPod fallback** — if Modal is unavailable or quota-limited, fall back to RunPod's API. Deferred; requires a separate `runpod_client.py` adapter.
- **Lambda Labs adapter** — Lambda offers H100s at competitive rates. Deferred until the Modal adapter is validated in production.
- **Per-experiment budget sub-accounts** — cap individual experiments independently (e.g., `experiment_a` gets $5/day, `experiment_b` gets $3/day). Currently the tracker is a single global account.
