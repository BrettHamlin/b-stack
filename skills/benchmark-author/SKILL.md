---
name: benchmark-author
description: Author, cross-family audit, register, and run deterministic Model Routing benchmarks in BrettHamlin/t3-eval-ledger. Use when creating a new eval or revising an existing benchmark's cases or scorer.
---

# Benchmark author

A weak benchmark rewards verbose guessing or leaks the answer in the prompt. This skill encodes the end-to-end workflow for authoring, auditing, registering, and running high-signal Model Routing benchmarks in `BrettHamlin/t3-eval-ledger`.

## 1. Two-sided SWE-bench design

Every benchmark tests **both** signal recall and false-positive noise resistance:

- **Balanced case set (typically 12+ cases):** split evenly between positive (`FAIL_TO_PASS`, where the target condition is genuinely present) and negative/decoy (`PASS_TO_PASS`, where the model must abstain or approve cleanly).
- **Realistic decoys:** negative cases should contain tempting surface patterns (similar keywords, TODO comments, below-threshold counts, unrelated failures sharing buzzwords, or already-enforced/safe patterns) so over-eager models lose points.
- **Store cases as JSONL** under `evals/<eval-id>/cases.jsonl` in the local `t3-eval-ledger` checkout (typically `~/.t3/userdata/patches/model-routing/ledger`, or your local clone of `BrettHamlin/t3-eval-ledger`), one self-contained JSON object per line with `id`, `kind`, `expectedVerdict` (or equivalent), neutral prompt inputs, and grading metadata.

## 2. Zero-leakage blind prompts

The prompt sent to the evaluated model must never hint at the expected answer:

- **Neutral titles and metadata only:** never prefix titles with `"Clean ..."`, `"Buggy ..."`, `"Repeated ..."`, or describe the failure mode in the title.
- **Realistic surrounding context:** frame each case the way the production agent will see it (e.g., PR title + diff, multi-run history log, or structured artifact).
- **Strict output schema:** require a single JSON object (no surrounding prose) with explicit verdict and evidence fields so `run.mjs` can grade deterministically without an LLM judge.

## 3. Strict deterministic scoring (`run.mjs`)

Write `evals/<eval-id>/run.mjs` as a standalone Node ESM script that:

1. **Reads env vars:** requires `T3_MODEL_ROUTING_API_URL` and `T3_MODEL_ROUTING_TARGET_TOKEN` (exits 1 with a clear message if missing).
2. **Calls the routing eval endpoint with retry/backoff:** `POST $T3_MODEL_ROUTING_API_URL` with `{"token": targetToken, "prompt": ...}`. The endpoint returns JSON `{"runId": "...", "text": "..."}` where `text` is the model's raw response and `runId` is the harness turn ID. Retry transient failures (`UND_ERR_HEADERS_TIMEOUT`, network errors, HTTP 429/5xx, or capacity hiccups) with exponential backoff before failing a case.
3. **Grades deterministically:**
   - **Invalid JSON or missing required fields:** `0.0`.
   - **Positive cases:** require the right verdict **plus** multi-group mechanism/root-cause matching (`requiredKeywordGroups`: every group must match at least one term) **plus** concrete evidence (e.g., failing input, exact clustered run IDs, or file/line citations). Penalize extra unrelated findings/noise.
   - **Negative/decoy cases:** full credit (`1.0`) only for a clean abstain/approve with zero spurious findings. Heavily penalize false positives (`0.0` for wrong verdict or blocker-level false alarm).
4. **Logs per-case breakdown to `stderr`** (`[<eval-id>] <case.id> (<kind>): <score> (<reason>)`) and **prints the final summary JSON to `stdout`** (collecting every `turn.runId` returned by the endpoint into `runIds`):
   ```json
   {"score": 0.9167, "sampleCount": 12, "runIds": ["..."]}
   ```

## 4. Mandatory cross-family council audit BEFORE locking in

Never commit a new benchmark or run evals until an independent cross-family council audits the draft `cases.jsonl` and `run.mjs`:

1. Launch **at least two reviewers from different model families** (e.g., Claude + Codex, or Claude + Codex + Gemini via `delegate_task` in T3 Code, or separate provider CLIs if running outside T3) with read-only access to the draft `cases.jsonl` and `run.mjs`.
2. Ask each reviewer to check for:
   - **Title or metadata leaks** that give away positive vs. negative cases.
   - **Ambiguous or borderline cases** where reasonable engineers could disagree on the expected verdict.
   - **Weak keyword matchers** (too broad so generic boilerplate passes, or too narrow so valid phrasing fails).
   - **Gameable shortcuts** (e.g., constant-verdict baselines, length heuristics, or unverified IDs).
3. **Fix every real finding** in `cases.jsonl` and `run.mjs` before committing to the ledger.

## 5. Hands-free MCP lifecycle

Once audited and clean, commit and push `evals/<eval-id>/` in `BrettHamlin/t3-eval-ledger`, then drive the full lifecycle through the T3 Code Model Routing MCP tools:

1. **Sync the ledger:** call `t3_model_routing_sync` to pull/push the local `t3-eval-ledger` Git checkout with `BrettHamlin/t3-eval-ledger`.
2. **Register or update the benchmark:** call `t3_model_routing_save_benchmark` with `evalId`, `name`, `command` (e.g. `["node", "evals/<eval-id>/run.mjs"]`), `inputs` (e.g. `["evals/<eval-id>/run.mjs", "evals/<eval-id>/cases.jsonl"]`), `passBar` (`0.0`–`1.0` float, e.g. `0.8`), `harnessAccess` (`"read_only"` or `"worktree_write"`), and `requiresStructuredOutput` (`boolean`). Changing the scoring contract bumps `evalVersion` automatically.
3. **Map uncataloged models (if needed):** call `t3_model_routing_map_catalog` to map any raw snapshot ID to a canonical model and family in `catalog-additions.json`.
4. **Run evals:** call `t3_model_routing_run_eval` for each target `(driverKind, providerModelId, canonicalModel, options)` and `evalIds: ["<eval-id>"]`.
   - Each `(model, options)` pair (for example, thinking/effort level) is tracked independently by `optionsHash`.
   - For runs expected to exceed 3 minutes, pass `wait: false` and check progress via `t3_model_routing_status` (with a timer if waiting) to avoid the 3-minute MCP call timeout.
5. **Verify live routing:** call `t3_model_routing_status` and `t3_resolve_models` (with `requiresEvals: ["<eval-id>"]`) to confirm scores and live model rankings.
