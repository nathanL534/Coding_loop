# Researcher Layer

The researcher layer turns the autonomous agent from a code-monkey into a
scientific experiment loop. Four pieces compose to give the agent a north star,
a memory for what's been tried, and a weekly summary for Nathan.

---

## The Four Pieces

### 1. Research Planner (`agent/src/agent/skills/research/planner.py`)

`plan_next_experiment(bridge, store, board, *, thesis_doc_path)` → `ExperimentPlan | None`

On each heartbeat wake, the planner:
1. Reads `<project_dir>/thesis.md` — the human-authored north star
2. Pulls all L3 hypothesis-log entries for this project
3. Calls `HypothesisLog.find_similar()` to detect rehash attempts
4. Asks Claude (with WebSearch + WebFetch tools, `cost_estimate_usd=$0.30`) for
   the single best next experiment as structured JSON
5. Validates cost and runtime against caps — files P1 issue and returns `None` on overrun
6. Returns `ExperimentPlan` dataclass

The returned plan feeds directly into the existing cloud/local GPU dispatch layer.

### 2. Results Synthesizer (`agent/src/agent/skills/research/synthesizer.py`)

`synthesize_recent_findings(bridge, store, board, *, project_slug, since_days=7)` → `str | None`

Weekly (Sunday 9am ET via launchd) or on-demand (`/digest <slug>` from Telegram):
1. Pulls L4 memory entries tagged `project:<slug>` from the last `since_days` days
2. Pulls open issues for the project from IssueBoard
3. Asks Claude for a Telegram-friendly digest (≤2000 chars) with:
   - 3 most interesting findings
   - What's working / what's not
   - Single decision-point question for Nathan
4. Calls `bridge.notify(digest)` to push to Telegram
5. Returns the digest string (for logging + tests)

Cost cap: `$0.30` per call.

### 3. Hypothesis Log (`agent/src/agent/memory/hypotheses.py`)

`HypothesisLog(store)` — typed wrapper over L3 memory.

```python
hyp_log = HypothesisLog(store)

# Record an outcome.
hyp_id = hyp_log.record_attempt(
    "Graded reward beats binary at 100M params",
    project="own-model",
    result="success",          # "success" | "null" | "failure" | "blocked"
    notes="val_loss dropped 12%",
    run_id="modal-run-abc",
)

# Before proposing a new experiment, check if it's been tried.
similar = hyp_log.find_similar(proposed_hypothesis, "own-model", threshold=0.7)

# Weekly stats.
stats = hyp_log.summary("own-model")
# → {total_attempts: 12, by_result: {success: 3, failure: 7, null: 2},
#    top_failures: [...], top_successes: [...]}
```

Storage: L3 entries keyed `hyp:{project}:{hash12}`, tagged
`project:{slug}`, `hyp_result:{result}`, `skill:hypotheses`.

Similarity: Jaccard token overlap — no embeddings, no extra dependencies.
Good enough at N < ~500 tried hypotheses; see Gaps below.

### 4. Thesis Document Template + Helper

**Template:** `Coding_loop/projects/THESIS_TEMPLATE.md`

A 1-page fill-in-the-blank that defines the research contract:
- Research question (1 sentence, falsifiable)
- Success and falsification criteria (concrete metrics + benchmarks)
- Out of scope
- Smallest first experiment
- Surfacing cadence (digest + GitHub label conventions)
- Hard constraints (max $/run, max runtime, max experiments/week, abort triggers)

**Init script:** `scripts/init-research-project.sh <slug> "<description>"`

Calls `project-init.sh` (creates project dir + git + registry entry), then
copies `THESIS_TEMPLATE.md` into the project as `thesis.md`. Nathan fills it in
once; the planner reads it on every subsequent wake.

---

## Thesis Doc Lifecycle

```
Nathan writes thesis.md (once)
  ↓
Stored in projects/<slug>/thesis.md
  ↓
Every project_work heartbeat:
  planner.py reads thesis.md → checks HypothesisLog → asks Claude → ExperimentPlan
  ↓
Experiment dispatched via cloud_gpu or local_gpu
  ↓
verify_training validates result
  ↓
HypothesisLog.record_attempt(result=..., notes=...)
  ↓
Sunday 9am ET (or /digest <slug>):
  synthesizer.py reads L4 memory + issues → digest → Telegram
  ↓
Nathan responds /yes <slug> or /no <slug>
```

---

## Example End-to-End Flow

**1. Nathan initializes the project:**
```bash
bash scripts/init-research-project.sh own-model "Test graded reward signals at 100-300M scale"
$EDITOR projects/own-model/thesis.md   # fill in placeholders
```

**2. Heartbeat fires `project_work` (every 30 min via launchd):**
```
heartbeat.run_task(task="project_work")
  → work_loop.run_project_work(...)
```

**3. Planner reads thesis → checks history → asks Claude:**
```python
plan = await plan_next_experiment(bridge, store, board, thesis_doc_path=Path("projects/own-model/thesis.md"))
# → ExperimentPlan(
#     name="exp-graded-5level-100m-wikitext",
#     hypothesis="5-level graded reward reduces val_loss by ≥5% vs binary at 100M params",
#     model_arch="transformer-decoder 100M",
#     dataset="WikiText-103",
#     hyperparams={"lr": 3e-4, "batch_size": 32, "epochs": 3},
#     expected_runtime_minutes=120,
#     expected_cost_usd=2.50,
#     success_metric="val_loss < 3.4 on WikiText-103",
#     abort_criteria="loss > 15 after 100 steps",
# )
```

**4. Project loop dispatches the experiment** via `cloud_gpu` (Modal) or `local_gpu` (MLX).

**5. `verify_training` validates the result:**
```python
vr = await verify_training(run_dir, criteria={"max_final_loss": 3.4, "min_steps": 5000})
```

**6. Outcome recorded in HypothesisLog:**
```python
hyp_log.record_attempt(
    plan.hypothesis, "own-model",
    result="success" if vr.passed else "failure",
    notes=vr.summary[:500],
    run_id=run_id,
)
```

**7. Sunday 9am ET, synthesizer posts digest:**
```
AGENT_TASK=research_synthesize PROJECT_SLUG=own-model
→ synthesize_recent_findings(bridge, store, board, project_slug="own-model")
→ bridge.notify(digest)
```

**8. Nathan receives and responds:**
```
Telegram: /yes own-model   → status = "ready", planner proposes next experiment
          /no own-model    → status = "paused", agent stops until /yes
```

---

## Wiring Summary

| Component | Trigger | Configured via |
|-----------|---------|----------------|
| Planner | project_work heartbeat (every 30 min) | `heartbeat.py` → `work_loop.py` |
| Synthesizer (weekly) | Sunday 9am ET | `launchd/com.nathan.research-synthesizer.plist` |
| Synthesizer (on-demand) | `/digest <slug>` from Telegram | `main.py` listen loop |
| HypothesisLog | Called by planner + project loop | `memory/hypotheses.py` |
| Thesis doc | Written by Nathan, read by planner | `projects/<slug>/thesis.md` |

---

## Gaps and Limitations

**Biggest gap: Jaccard similarity doesn't scale beyond ~500 hypotheses.**

`find_similar` uses token Jaccard overlap — fast, zero-dependency, correct for small N.
At 500+ tried hypotheses the recall degrades: semantically equivalent hypotheses phrased
differently will not match (e.g. "graded reward outperforms binary" vs "multi-level reward
beats two-level reward"). At that scale, swap in a lightweight embedding model
(e.g. `sentence-transformers/all-MiniLM-L6-v2` via `mlx` on Apple Silicon) and store
embeddings in L3 alongside the JSON blob. The `HypothesisLog` interface is designed to
make this swap non-breaking — just swap the similarity function in `find_similar`.

**Other gaps:**
- Planner does not yet auto-dispatch the experiment — it returns `ExperimentPlan` and the
  caller (work_loop) must decide to dispatch it vs file it for human review. This is
  intentional for now (Nathan keeps veto power), but could be automated once the system
  is trusted.
- No per-experiment cost tracking across the hypothesis log — only aggregate summary.
  Add `total_cost_usd` field to `Attempt` when Modal run costs are available.
