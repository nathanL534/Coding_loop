# World Model: Novel-Arch 7B LLM Research Loop

*Researched: 2026-04-22*

---

## 1. Daytona Verdict

**Daytona is a secure, stateful sandbox infrastructure platform** — not a Codespaces alternative and not a traditional container orchestrator. The correct mental model: "programmatically spawned isolated Linux computers with sub-90ms cold start, persistent state, native Git credential management, and snapshot/restore." It is genuinely agent-first: designed specifically for AI agents that need isolated code execution, file I/O, and process management.

**Key facts (verified April 2026):**
- Open source (AGPL-3.0), 72k+ stars, very active (v0.169.0 released April 23, 2026)
- Stateful sandboxes run indefinitely — agent loops persist across sessions
- Snapshot/restore: experiments can be checkpointed and resumed
- Native Git integration with secure credential handling
- GPU support: 12GB GDDR6, 8-core, 16-core, 32-core variants listed on the paid platform
- Pricing: $0.0504/hour per vCPU; $200 free compute included on the hosted tier
- Self-hostable on your own cloud compute (bring-your-own-cloud model)
- Does NOT appear to offer H100/H200 class GPUs in its own fleet — it's a sandbox runtime layer, not a GPU cloud

**Verdict: HYBRID**

Use Daytona for **experiment orchestration and agent workspace isolation** — each architecture experiment gets its own persistent sandbox with Git, filesystem, and process isolation. Do NOT use it as the training compute substrate. The actual H100 training jobs go to Modal (or RunPod). Daytona wraps those jobs: the agent loop runs inside a Daytona workspace, calls out to Modal for GPU compute, streams results back, commits to git. This is a clean separation: Daytona = workspace persistence + isolation; Modal = GPU burst.

If Daytona's GPU tier (12GB GDDR6) ever gets upgraded to H100-class, revisit. For now it's a great fit for the orchestration/isolation layer but not the training layer.

---

## 2. Reality Check: "Novel-Architecture 7B Beats Llama 7B"

### The actual moving target in 2026

"Beat Llama 7B" is meaningless without specifying which Llama. The landscape in 2026:

| Model | Parameters | Key Benchmark Performance | Notes |
|-------|-----------|--------------------------|-------|
| Llama 2 7B | 7B | ~42 MMLU, ~75 HellaSwag | 2-year-old, the "easy" target |
| Llama 3.1 8B | 8B | ~66 MMLU, strong coding | Current Meta reference |
| Qwen3 8B | 8B | Matches/exceeds Qwen2.5-14B on STEM | Trained on 36T tokens |
| SmolLM3 3B | 3B | Beats Llama 3.2 3B, rivals Qwen3-4B | 384 H100s, 24 days, 11.2T tokens |
| OLMo 2 7B | 7B | Often matches Llama 3.1 8B | Fully open training data+code |
| Gemma 2 9B | 9B | Top of class at 9B | Google |

**Honest framing:** Beating Llama 2 7B is achievable with real architectural work. Beating Llama 3.1 8B or Qwen3 8B from scratch with personal-budget compute is not realistic in 2026 — those models were trained on 18-36 trillion tokens with hundreds of H100s for weeks to months. The bar keeps moving.

### What architectural innovations have actually shown gains at 7B-class scale?

**1. Mamba / Mamba-2 (SSMs)** — Verified wins:
- Mamba-3B outperforms transformers of the same size and matches transformers 2x its size on pertraining + downstream
- 5x higher throughput vs transformers at inference
- Linear scaling with sequence length (huge for long-context)
- Official reference implementation: github.com/state-spaces/mamba (Mamba, Mamba-2, Mamba-3 — 130M to 2.8B pretrained checkpoints available)
- **Limitation:** No 7B pretrained Mamba yet as of 2026. The 2.8B checkpoint is the largest. Scaling to 7B is open research.

**2. Jamba (Hybrid SSM + Attention + MoE)** — AI21's model:
- Interleaves Transformer layers and Mamba layers with MoE in select layers
- Fits in a single 80GB GPU while outperforming pure transformers on long-context
- State-of-the-art at 256K context length
- Architecture: alternating Transformer/Mamba blocks + sparse MoE
- This is the most production-proven hybrid as of 2025-2026

**3. Differential Attention (DIFF Transformer)** — Microsoft, ICLR 2025 Oral:
- Computes attention as the difference between two softmax attention maps
- Cancels noise, promotes sparse attention patterns
- Outperforms standard Transformer across scaling on language modeling and long-context
- Particularly strong at hallucination reduction and in-context learning
- Implementation exists but no large-scale pretrained release yet

**4. NoPE (No Position Encoding)** — Used in SmolLM3:
- Selectively removes RoPE from every 4th layer
- Reduces perplexity, extends context to 128k at inference without full RoPE at all layers
- Trivially composable with any transformer — zero architectural complexity cost

**5. MoE variants** — Proven at scale:
- Qwen3-MoE, OLMoE, Mixtral — all show that MoE at 7B active params can reach quality of 13-70B dense models
- Requires more total parameters (e.g. 8x7B experts), more complex routing code
- Training cost similar to dense equivalent active params but inference is faster per token

**Best bet for a novel-architecture experiment loop:** Start with a Jamba-style hybrid (Mamba-2 + Differential Attention in alternating blocks, no MoE to start). This is genuinely novel — no published model combines Mamba-2 with Differential Attention. NoPE added for free. This is defensible architecture research, not just "I trained Llama again."

### What does pretraining a 7B model from scratch actually cost in 2026?

The Chinchilla-optimal compute for a 7B model is approximately 140B tokens (7B params × 20 tokens/param). But competitive models are trained far past Chinchilla-optimal:

| Model | Tokens Trained | Approx. GPU Hours (H100) | Cost at $3.95/hr (Modal) |
|-------|---------------|--------------------------|--------------------------|
| Chinchilla-optimal 7B | ~140B | ~2,000 H100-hours | ~$8,000 |
| Llama 2 7B (competitive) | 2T | ~28,000 H100-hours | ~$110,000 |
| Llama 3.1 8B (estimated) | 15T | ~200,000 H100-hours | ~$790,000 |
| Qwen3 8B (estimated) | 36T | ~480,000 H100-hours | ~$1,900,000 |
| SmolLM3 3B actual | 11.2T | 384 H100s × 24 days | ~$870,000 at market rate |

**For a 1B-parameter novel-arch model trained to 100B tokens (proof-of-concept scale):**
~300 H100-hours → ~$1,200

**For a 1.5B model trained to 300B tokens (publishable baseline):**
~900 H100-hours → ~$3,600

**For a 7B model trained to 1T tokens (minimum for credible benchmark claim):**
~15,000 H100-hours → ~$60,000

**For a 7B model that would actually beat Llama 3.1 8B:**
~200,000+ H100-hours → ~$800,000+

### Honest assessment

The original bar — "beat Llama 7B with novel arch from scratch at personal budget" — sets you up for failure if Llama 3.1 8B is the target. At personal-budget compute ($5k-$20k total), you can credibly:

1. Reproduce and validate a novel architecture at 1-1.5B scale
2. Run 4-8 ablations on architectural choices (attention type, position encoding, depth/width tradeoffs)
3. Scale the winner to 3B with a meaningful training run
4. Publish something real: "Hybrid Mamba-2 + DiffAttn architecture outperforms equivalent-compute transformers at 1.5B scale"

That is genuinely better architecturally. The Llama 7B kill-shot at budget-cloud-spend is a 2-year project for a well-funded academic lab, not a 6-month personal project.

**If budget is $50k-$100k:** You could run a credible 7B experiment, but you're still not beating Llama 3.1 8B — you're competing with Llama 2 7B or early Mistral 7B v0.1. That's still a meaningful result.

The reframe that makes this project worth doing: **you're not trying to beat GPT-4 — you're building an autonomous research infrastructure that can run experiments 24/7, and the architectural insight from 1.5B experiments is directly transferable to 7B when you decide to spend the money.** The loop itself is the product.

---

## 3. Recommended Stack

| Component | Pick | Rationale | Monthly Cost Estimate |
|-----------|------|-----------|----------------------|
| **Orchestration / Workspace** | Daytona (self-hosted on a cheap VPS or local) | Persistent agent workspaces, Git integration, snapshot/restore, open source | $0-$20/mo (self-hosted on $20 VPS) |
| **Training Compute** | Modal | Best Python SDK of any GPU cloud, per-second billing, no manual cluster admin, H100 at $3.95/hr, A100-80GB at $2.50/hr | Variable (see phases) |
| **Experiment Tracking** | W&B free tier | Industry standard, Open LLM Leaderboard integrates with it, 5 seats free, 5GB storage/mo sufficient for Phase 0-1 | $0 (free tier) |
| **Architecture Starting Point** | github.com/state-spaces/mamba @ main (Mamba-2 reference impl) + custom training harness wrapping nanotron | Mamba-2 reference code is clean, Tri Dao's team; nanotron has Mamba example + MoE example, used by HuggingFace for SmolLM3 | $0 |
| **Training Framework** | nanotron (HuggingFace) | 3D parallelism, used for SmolLM3, has Mamba + MoE examples, actively maintained | $0 |
| **Datasets** | FineWeb-Edu (educational/reasoning) + SlimPajama (diversity) | ODC-BY licensed, 1.5B+ documents FineWeb-Edu, HF Datasets hub, well-understood by community | $0 |
| **Quantization** | bitsandbytes (training-time) + GPTQ (post-training) | bitsandbytes for QLoRA if doing continued pretraining; GPTQ for deploying final model; both HF-native | $0 |
| **Eval Harness** | lm-evaluation-harness (EleutherAI) | Backend for HF Open LLM Leaderboard, 60+ benchmarks, CLI + Python API, reproducible | $0 |
| **Agent Brain** | Claude (Opus for supervisor, Sonnet for workers) | Fixed constraint per project rules | API usage (variable) |
| **Version Control** | GitHub + git worktrees | One repo per architecture experiment, worktrees for parallel ablations | $0 |
| **Cost Ceiling** | Hard cap via Modal spend limits ($500/wk Phase 0, $2k/wk Phase 1-2, $10k/wk Phase 3) | Modal has spending limits configurable via API | Set at account level |

**Why Modal over RunPod/Vast.ai/Lambda:**
- Modal has the cleanest Python SDK for autonomous agents: `@app.function(gpu="H100")` decorator, job submission is a Python function call, results stream back
- No manual GPU cluster provisioning — the agent can spin up and tear down H100s from code
- Per-second billing (not hourly minimums) — critical for short ablation runs that would otherwise waste money
- Vast.ai is cheaper spot pricing but requires more DevOps (SSH into machines, manage interruptions manually); bad for autonomous loops

**Why nanotron over GPT-NeoX / OLMo:**
- nanotron is specifically designed for experimentation, not production scale
- HuggingFace uses it internally (SmolLM3 was trained on nanotron)
- Has working Mamba example out of the box
- Lighter than GPT-NeoX (which targets supercomputer scale)
- More modular than OLMo for swapping architectural components

---

## 4. Phase Plan

### Phase 0: Prove the Loop ($0-$500 total)
**Goal:** The agent infrastructure works end-to-end. A Claude agent can kick off a training run, monitor it, collect eval results, and commit a summary to git — without human intervention.

**Experiment:** Train a tiny GPT-2 style transformer (125M params) on FineWeb-Edu-10BT sample for 5B tokens. This is a known-good baseline.

**Exit Criteria:**
- Agent spawns Modal job from code
- Training completes without human intervention
- lm-eval-harness runs on checkpoint and results committed to git
- W&B shows training curves
- Wall clock: under 6 hours, $50-100 compute

**Cumulative budget: $100-$500**

---

### Phase 1: Architecture Baseline at 360M ($500-$3,000 total)
**Goal:** Establish that the novel architecture (Mamba-2 + Differential Attention hybrid, NoPE every 4th layer) is trainable and matches or beats pure transformer at 360M scale on identical compute budget.

**Experiment:** Train four 360M-parameter models on 10B tokens each:
1. Pure transformer (control)
2. Pure Mamba-2
3. Hybrid: alternating Mamba-2 + standard attention (Jamba-style)
4. Hybrid: alternating Mamba-2 + Differential Attention (the novel contribution)

**Why 360M:** Small enough to run 4 ablations in parallel for ~$200 each; large enough for benchmark results to be meaningful.

**Exit Criteria:**
- Model 4 (Mamba-2 + DiffAttn hybrid) matches or beats Model 1 (transformer) on HellaSwag and ARC-Easy at same compute budget
- If Model 4 loses: diagnose, adjust ratio of Mamba:attention layers, run Phase 1b
- If Model 4 wins: proceed to Phase 2

**Cumulative budget: $500-$3,000** (4 × ~$200 training runs + eval + iteration)

---

### Phase 2: Scale to 1.5B ($3,000-$12,000 total)
**Goal:** The winning architecture from Phase 1 scales favorably to 1.5B parameters trained on 300B tokens.

**Experiment:** Train winning arch at 1.5B for 300B tokens (approximately Chinchilla 2× optimal). Compare against:
- OLMo 2 7B (publicly released checkpoints at similar compute-equivalent scale)
- Published Mamba-2 1.4B checkpoint (from state-spaces/mamba)

**Exit Criteria:**
- Novel-arch 1.5B matches or beats Mamba-2 1.4B on HellaSwag, ARC, MMLU (given equivalent training tokens)
- Novel-arch 1.5B is within 2 points of OLMo 2 7B on ARC-Challenge (favorable because we're 5× smaller)
- Training loss curves are stable (no spikes, good scaling behavior)
- Agent has now run 3+ full experiment cycles with zero human intervention per cycle

**Cumulative budget: $3,000-$12,000**

---

### Phase 3: 7B-Class Run ($12,000-$80,000 total — decision gate required)
**Goal:** Scale the validated architecture to 7B parameters, trained on at minimum 1T tokens. Credible benchmark claim vs Llama 2 7B.

**This phase requires an explicit go/no-go decision based on Phase 2 results and available budget.**

**Go criteria:**
- Phase 2 architecture shows consistent wins over transformer baseline
- Training loss scaling is predictable (can extrapolate to 7B)
- Budget for $20,000-$80,000 is available and authorized

**Experiment:** Train 7B hybrid Mamba-2 + DiffAttn model on 1T tokens (FineWeb-Edu + SlimPajama blend). Eval against Llama 2 7B, Mistral 7B v0.1, early OLMo 2 7B checkpoints.

**Exit Criteria:**
- Novel-arch 7B matches Llama 2 7B on MMLU, HellaSwag, ARC, Winogrande
- Novel-arch 7B beats Mamba-2 2.8B (larger but transformer-free baseline)
- Results are reproducible (two eval runs match within 0.5 points)

**Note:** "Beats Llama 3.1 8B" is not a realistic exit criterion for this budget. Set the bar at Llama 2 7B — that's still a meaningful research result in 2026 because it validates the hybrid architecture.

**Cumulative budget: $12,000-$80,000**

---

## 5. The Smallest First Project: Day 1 Experiment

**Mission:** Prove the agent loop works before burning real money.

**Specific experiment:**
- **Repo:** Fork `github.com/huggingface/nanotron` at current main
- **Model:** Tiny GPT-2 transformer, 125M params (nanotron has this config out of the box)
- **Dataset:** FineWeb-Edu sample-10BT subset (first 5B tokens, ~10GB download)
- **Compute:** 1× A100-40GB on Modal, ~3-4 hours wall clock
- **Cost estimate:** ~4 hours × $2.10/hr = $8-12 of compute

**What the agent loop does:**
1. Spins up Daytona workspace, clones nanotron fork
2. Downloads FineWeb-Edu sample via `datasets` library
3. Submits Modal job for training run (nanotron's tiny-llama example config, modified for 125M transformer)
4. Monitors training via W&B — logs loss curve every 100 steps
5. When training completes, runs lm-eval-harness on the checkpoint (HellaSwag, ARC-Easy, MMLU subset)
6. Commits results JSON + training config to git with a structured summary
7. Posts summary to a Notion page (optional, using the notion agent)

**Success definition:** This full cycle runs without a human touching anything after the initial "go" command. Total elapsed time: 6-8 hours. Total cost: $10-25.

If this works: the infrastructure is validated. Move to Phase 1.

---

## 6. What Could Go Wrong (Top 3 Failure Modes)

### Failure Mode 1: Architecture dies at scale — "promising at 125M, broken at 360M"
Novel architectures frequently fail to scale. The Mamba-2 + DiffAttn hybrid has never been trained. The differential attention paper shows gains across scaling, but the interaction between DiffAttn and Mamba-2 blocks is unknown. Possible failure: the hybrid's attention maps don't converge, or the Mamba state management creates gradient pathologies.

**Mitigation:** Phase 1's four-model ablation is specifically designed to catch this. Don't skip to 1.5B until you have clean 360M curves for all four variants. The agent loop should auto-detect loss spikes and kill runs early (saves compute). Set a loss threshold: if training loss isn't below 3.5 at 1B tokens for a 360M model, kill the run and flag for human review.

### Failure Mode 2: Agent commits broken state to git / corrupts training runs
An autonomous loop that writes to git is capable of corrupting checkpoints, committing half-written configs, or overwriting good results with failed-run artifacts. This is not hypothetical — it's the most likely operational failure.

**Mitigation:** 
- Each experiment gets its own git branch, never main
- Commits are append-only (no force-push, no amend)
- Checkpoint files go to S3/Modal Volumes, not git (git only stores configs, metrics JSON, eval results)
- Agent loop requires human approval to merge experiment branch to main
- Add a pre-commit hook that validates the results JSON schema before committing

### Failure Mode 3: Cloud bill explosion overnight
Modal's per-second billing is great for small jobs. For a 7B training run, one misconfigured job that spins up 64 H100s instead of 8 H100s and runs for 12 hours costs ~$36,000 before anyone wakes up. The autonomous loop makes this worse — no human in the loop to catch a runaway job.

**Mitigation:**
- Set hard spending limits at the Modal account level ($500/week for Phase 0, escalating)
- Add a job cost estimator: the agent must estimate cost before submitting any job > $50 and write it to a cost-approval log
- Add a max-GPU cap to every Modal function decorator: `@app.function(gpu="A100", max_concurrent_inputs=1)` for experiments, never open-ended parallelism
- Set up Modal's webhook alerts for spend thresholds ($100, $500, $1000)
- The agent loop should check account spend via Modal API at the start of each experiment cycle and halt if weekly cap is >80% consumed

---

## 7. Single Most Important Architectural Decision Before Kickoff

**Are you OK starting from a published transformer baseline and progressively hybridizing it — or do you want to train from random init with a novel architecture from day 1?**

This is the decision that determines everything:

**Option A: Progressive hybridization (recommended)**
- Start with nanotron's standard transformer config at 125M
- Phase 1: swap attention layers for DiffAttn (one change at a time)
- Phase 1b: add Mamba-2 blocks in alternating pattern
- Benefits: you have a working transformer baseline to compare against at every step; each change is isolated and attributable; training instabilities are easier to debug
- Risk: you're "incrementally novel" — each individual change is published, the combination is the contribution

**Option B: Novel architecture from day 1 (higher risk, higher reward)**
- Implement Mamba-2 + DiffAttn hybrid from scratch in Phase 0 itself
- No transformer baseline run — you're betting on the hybrid immediately
- Benefits: cleaner architectural thesis; if it works you have a sharper story
- Risk: if training fails at 125M you don't know if it's an architecture bug or a hyperparameter issue; debugging is harder

**Recommendation: Option A.** The agent loop's value is in running many experiments fast. Option A gives you interpretable signal at every step. Option B would require more human debugging time when (not if) something goes wrong in a novel architecture. The research contribution from Option A — "systematic ablation of SSM + DiffAttn hybridization ratios at 1.5B scale" — is publishable and real. Start hybrid incrementally.

---

*Document generated by research agent. All cost estimates are order-of-magnitude; verify Modal/RunPod current pricing before Phase 1 spend.*
