---
name: answer-key
description: Author and run a hidden, code-evaluated static answer key or executable oracle before building new behavior. Two models from different families write static keys (reconciled, hash-locked, and graded with layer locking) or executable oracles (with optional copy detection), or the base commit serves as an old-code oracle for ports/regressions; code surfaces only disagreements, and oracle modes grade a locked commit SHA on freshly drawn inputs with rule-id-only feedback.
---

# Answer key

A builder that writes its own tests after the code can teach to its own test. This skill separates the spec from the build: two independent models write static expected results (§§1–4) or executable oracles (§6) from the user's request before production code exists — or the base commit serves as the old-code oracle for ports and regressions (§7) — code reconciles them (surfacing only disagreements), code grades the builder with rule-id-only feedback, and the builder never sees expected outputs or failing inputs.

## When to use

Use for new features, behavioral changes, ports, or clean-room reimplementations that have a deterministic input/output contract (data/model, logic, or text/UI layers). Skip for pure prose/docs, one-line typo or config edits, or changes with no testable behavioral contract.

The numbered rules in the spec the key is written from also set the feature's test budget, fixed before any code (fewer than one counts as one): 1 to 3 rules, one journey and one test; 4 to 7, one journey and two tests; 8 or more, one journey and four tests, the cap. The key and oracles check the rest while it's built; don't turn them into committed tests beyond the budget. A real bug fix adds one test outside the budget, which fails on the code before the fix and passes after (`test-integrity` R9).

## 1. Author two keys from different model families

Before writing production code (layer by layer, bottom up — e.g. `model`, `logic`, `ui`, skipping untouched layers), launch **two independent key writers from different model families** (recognized families: `anthropic` = `claude`/`opus`/`sonnet`/`haiku`/`fable`; `openai` = `gpt`/`sol`/`codex`/`o1`/`o3`/`o4`; `google` = `gemini`/`neon`/`carbon`/`argon`/`hydrogen`; `xai` = `grok`). Give each writer only the quoted user request / spec, the public API signatures, and a **shared set of test inputs** covering every numbered rule — never the builder's code.

Giving both writers the same shared input set guarantees they compute `expected` for the same inputs so `reconcile` cross-checks them (each writer may also add extra cases; single-writer cases are merged without cross-checking).

Each writer produces a JSON file (`key-a.json`, `key-b.json`) in this format (data, not code):

```json
{
  "cases": [
    {
      "layer": "model",
      "rule": "R1",
      "label": "short label with no digits",
      "input": { "text": "..." },
      "expected": { "events": [] }
    }
  ]
}
```

Rules for candidate keys (check with `keytool.py validate --key <file> [--require-rules R1,R2,...] [--json]`):
- `layer` is any non-empty string your runner understands (e.g. `"model"`, `"logic"`, `"ui"`).
- `label` is optional, and if present must contain **no digits (`0-9`)** so case numbers cannot leak.
- Pass `--require-rules R1,R2,...` to verify every numbered rule in the spec has at least one case. When a rule's text contains a comma, pass a JSON array of strings instead (`--require-rules '["R1: ..."]'`).
- For small-answer rules (such as error codes or booleans), mix positive and negative outcomes within each rule so no constant default can pass every case of a rule (single-outcome rules emit a warning).

## 2. Reconcile and lock (disagreements only to the owner)

Keep vault files outside the builder's workspace — in a git repo (including linked worktrees), use:

```sh
VAULT="$(git rev-parse --git-common-dir)/answer-key/$(git branch --show-current)/vault"
```

Run `keytool.py reconcile`:

```sh
python3 <this skill's folder>/keytool.py reconcile \
  --key-a key-a.json --model-a <model-a> \
  --key-b key-b.json --model-b <model-b> \
  --require-rules R1,R2,... \
  --out "$VAULT/checkpoint.json" \
  --disagreements-out "$VAULT/disagreements.json" \
  [--json]
```

- **Exit 0 (`LOCKED`):** the two models agreed on every overlapping `(layer, input)` pair (or all disagreements were resolved via `--resolutions`, requiring at least one cross-checked pair unless `--allow-zero-overlap` is passed). The merged key is written with a random 32-hex **canary** (a tripwire token: if it ever appears in runner output, the builder read the vault) and content hash `cases_sha256`; both `key_sha256` and `cases_sha256` are printed. **Do not interrupt the owner.**
- **Exit 3 (`DISAGREEMENTS`):** prints a markdown table (or the full JSON report with `--json`) of **only the disagreeing overlapping rows** (`D-xxxxxxxxxx`, bound to the exact writers, rules, and values shown so stale votes cannot approve changed values). Ask the owner to resolve only those rows, write their choices to `resolutions.json` (`{"D-xxxxxxxxxx": "A" | "B" | {"expected": ..., "rule": "<optional>"}}`), and re-run `reconcile --resolutions resolutions.json` until exit 0.
- **Exit 1 or 2:** schema error, zero overlapping inputs, internal contradiction, or same/unknown model family. Fix and re-run.

Delete `key-a.json` and `key-b.json` from any folder the builder can read once locked.

## 3. Build and grade with code (rule-id-only feedback)

The builder implements the layer without reading `$VAULT`. On macOS, confine the builder from `$VAULT` where possible (note: `sandbox-exec` prevents accidental reads by honest builders, not same-user process inspection by a hostile agent).

Grade each attempt with code — never a model:

```sh
python3 <this skill's folder>/keytool.py grade \
  --key "$VAULT/checkpoint.json" \
  --runner "<project JSON runner command>" \
  --attempt <n> \
  --files <layer source files...> \
  --feedback-out FEEDBACK.md \
  --receipt-out "$VAULT/grade-receipt.json" \
  [--redraw-cmd "<generator command>"] [--timeout 60] [--json]
```

- `--runner` is split with `shlex.split` (no shell pipes, `&&`, or env-var prefixes) and runs in the current directory with `--timeout` seconds (default `60`).
- `--files` hashes the candidate's source files before and after grading and binds those hashes into the receipt (required for `lock-layer` and `check-layers --amend`; hashes detect differences at those check points).
- **Runner protocol:** reads `{"cases": [{"layer": "model", "input": {"x": 1}}, ...]}` on stdin and writes `{"status": "ok", "results": [{"ok": true, "value": ...}, ...]}` on stdout, with the exact same count and order as the input cases. `ok` must be JSON boolean `true` whenever the candidate ran without an unexpected crash — **including expected errors** (return `{"ok": true, "value": {"error": ["E_ID", 1]}}`). All JSON inputs keytool reads (key files, `--resolutions`, `--inputs`, `--redraw-cmd`, `--input-gen`, and runner output) are parsed strictly: non-finite numbers (`NaN`, `Infinity`, `-Infinity`, or float literals that overflow to infinity such as `1e999`) are rejected (key/resolutions/inputs/generator failures exit `2`; candidate runner output fails with receipt status `non_finite_json`). Comparison is JSON value equality (`bool` is never equal to a number; decoded finite non-boolean numbers compare via Python `==`, so `1 == 1.0`).
- **Redrawn inputs (`--redraw-cmd`):** static `grade` uses the locked key's cases as-is and performs no Git SHA check; when a reference or seeded generator exists, pass `--redraw-cmd "<cmd>"`. It is invoked as `<cmd> --attempt <n>` and must print `{"cases": [...]}` matching the key schema and covering every `(layer, rule)` pair in the locked key (otherwise `grade` exits 2).
- **Feedback & exit codes:** `grade` writes **rule-id-only** feedback to `FEEDBACK.md` (never expected outputs, never failing inputs, never the canary).
  - **Exit 0:** every hidden check passed.
  - **Exit 1 (`status: ok`):** builder retries with the updated `FEEDBACK.md`.
  - **Exit 1 (`status: canary_leak`):** the vault boundary broke — **stop and escalate, do not retry** (skips post-run file-hash checks).
  - **Exit 1 (`status: crash | timeout | protocol_error | non_finite_json | files_changed_during_grade`):** runner failed, emitted non-finite JSON, or a hashed file changed mid-grade (stderr is deliberately kept out of `FEEDBACK.md`; the orchestrator diagnoses the runner outside the builder's feedback).
  - **Exit 2:** bad key, missing file, empty `--runner`, or invalid `--redraw-cmd` output.

## 4. Lock accepted layers and amend deliberately (static keys)

Layer locking applies to static-key grading (§§1–3; executable-oracle and old-code receipts from §§6–7 do not carry `key_sha256`/`cases_sha256`). After a layer checkpoint passes (`grade` exit 0), hash its files (stored as resolved absolute paths) against the locked key and passing receipt:

```sh
python3 <this skill's folder>/keytool.py lock-layer \
  --manifest "$VAULT/layers.json" --layer model \
  --key "$VAULT/checkpoint.json" --receipt "$VAULT/grade-receipt.json" \
  --files <paths...>
```

At later checkpoints, verify accepted layers were not edited silently:

```sh
python3 <this skill's folder>/keytool.py check-layers --manifest "$VAULT/layers.json"
```

If a later checkpoint legitimately needs to change an accepted layer (even an additive change, which can break prior negative tests):
1. Author, reconcile, and lock a **new amended key** (steps 1–2) whose cases for that specific layer differ from the prior key.
2. Grade the updated code against the amended key (step 3) to get a passing receipt.
3. Pass `check-layers --manifest "$VAULT/layers.json" --amend model --amended-key "$VAULT/checkpoint-v2.json" --amended-receipt "$VAULT/grade-receipt-v2.json"`.
4. Update the lock with `lock-layer --amend --manifest "$VAULT/layers.json" --layer model --key "$VAULT/checkpoint-v2.json" --receipt "$VAULT/grade-receipt-v2.json" --files <paths...>` (retaining every previously locked file in `--files`).

## 5. Clean-room reimplementations (optional)

When Agent A reads an original program and writes `NOTES.md` + a key for Agent B (who never sees the original; Agent A's key is verified directly against the original program, so it needs no second key writer), run the overlap scan before handing `NOTES.md` to Agent B:

```sh
python3 <this skill's folder>/keytool.py overlap \
  --notes NOTES.md --original <original-file> \
  [--mask-file api_masks.txt] [--forbidden-names name1,name2] \
  [--exact-limit 12] [--norm-limit 20] [--json]
```

- `--mask-file`: one literal string per line (e.g. public API signatures) removed before tokenizing.
- `--forbidden-names`: comma-separated private identifiers matched as whole identifiers (case-sensitive).
- **Exit 0 (`CLEAN`):** no configured overlap or forbidden-name match found; proceed to Agent B.
- **Exit 1 (`FLAGGED`):** rewrite `NOTES.md` in prose without copying code or private names.
- **Exit 2:** missing file or invalid threshold (`< 1`).

## 6. Executable two-family oracles (`oracle-grade`) and copy check (`copy-check`)

Instead of a static table of expected outputs, two independent writers from **different model families** each author an **executable oracle** (a command speaking the §3 JSON runner protocol: stdin `{"cases": [{"layer": "logic", "input": {"x": 1}}, ...]}` → stdout `{"status": "ok", "results": [{"ok": true, "value": ...}, ...]}`) from the user's request verbatim. No static expected-values file is stored; expected outputs are computed at grading time on freshly drawn inputs after locking the builder's commit SHA (**commit-then-draw**):

```sh
python3 <this skill's folder>/keytool.py oracle-grade \
  --oracle-a "<oracle-a command>" --model-a <model-a> \
  --oracle-b "<oracle-b command>" --model-b <model-b> \
  --runner "<candidate JSON runner command>" \
  --input-gen "<input generator command>" \
  --repo <git-repo-path> \
  --files <candidate implementation files...> \
  --oracle-files <oracle source files...> \
  --disagreements-out "$VAULT/disagreements.json" \
  --feedback-out "$VAULT/FEEDBACK.md" \
  --receipt-out "$VAULT/oracle-grade-receipt.json" \
  [--resolutions resolutions.json] [--require-rules R1,R2,...] [--mask-file api_masks.txt] [--seed <hex>] [--attempt 1] [--timeout 60] [--json]
```

- **Commit-then-draw & working directories:** candidate grading requires `--repo <git-repo-path>` (or a full 40-hex `--commit-sha` when grading without a local checkout; `commit_sha` is never `null` on acceptance). With `--repo`, `oracle-grade` locks `HEAD` (verifying `--commit-sha` if also supplied, and rejecting a dirty tree unless `--allow-dirty` is passed) and hashes `--files` / `--candidate-files` **before** drawing inputs. Write `--feedback-out` and `--receipt-out` outside `--repo` (e.g. under `$VAULT`) so untracked feedback files never block the next attempt's clean-tree check. The candidate `--runner` executes with `cwd=<repo>` and relative `--files` / `--candidate-files` resolve under `--repo` (SHA-only candidate runs without `--repo` inherit the caller's working directory); `--input-gen`, `--oracle-a`, `--oracle-b`, and relative `--oracle-files` always resolve in the caller's working directory. `--allow-dirty` skips the clean-tree check (allowing unlisted tracked edits) while keeping `HEAD` and listed candidate-file hash checks (hashes compare before and after grading). `--check-oracles-only` still loads or generates inputs and validates supplied file arguments, then skips candidate execution, copy scanning, and post-grade integrity checks. If `HEAD` moves, tracked files change (without `--allow-dirty`), or a listed candidate file's hash differs post-grade, grading exits `1` (`commit_changed_during_grade` / `files_changed_during_grade`).
- **Input contract (shared with §7):** pass **exactly one** of `--input-gen "<cmd>"` or `--inputs <file>`. `<input-gen> --seed <seed> --attempt <n>` (default `--attempt 1`, generated seed is 32 hex chars; an explicit `--seed` has surrounding whitespace stripped and a whitespace-only seed falls back to the generated default; `--timeout 60` applies per subprocess) prints `{"cases": [{"layer": "logic", "rule": "R1", "label": "optional digit-free label", "input": {"x": 1}}, ...]}` (or a bare JSON array of case objects) — a non-empty list with non-blank `layer` and `rule`, object-valued `input`, optional digit-free `label`, no conflicting `rule` IDs for identical `(layer, input)`, and no `expected` field (any `expected` key is ignored). `--inputs <file>` replays a fixed input batch under the same schema.
- **Disagreements (exit 3) & replay:** both executable oracles run on the exact same drawn inputs. If at least one disagreement remains unresolved (strict JSON equality), `oracle-grade` prints a markdown table including shell-quoted `--seed <draw_seed>` and `--attempt <n>` (or the full JSON report including `draw_seed` and `attempt` with `--json`, and writes `--disagreements-out` if set) with deterministic `D-xxxxxxxxxx` IDs bound to the exact writers, rules, input, and values, and exits **3** without accepting the candidate. Keep both outputs owner-only (they contain inputs and expected outputs). To replay after resolution without drawing a new seed, pass `--resolutions resolutions.json` (`{"D-xxxxxxxxxx": "A" | "B" | {"expected": ..., "rule": "<optional>"}}`) together with the report's `--seed <draw_seed>` (and the same `--attempt` and commit), or replay the same `--inputs` file.
- **Copy check (optional in `oracle-grade`, absent in `old-code-grade`):** when `--oracle-files` is supplied (with `--candidate-files` or `--files`; `--candidate-files` overrides `--files` for scanning while both lists are hashed), `oracle-grade` scans every candidate/oracle file pair after language-aware comment stripping (`#` for Python/shell/YAML/etc., `//` and `/* ... */` for TS/JS/Rust/Swift/Kotlin/C-family) with no automatic masking (same as `overlap`). Normalization replaces non-keyword identifiers with `ID` and strings/numbers with `LIT` (requiring punctuation in normalized runs) and flags verbatim (`--exact-limit`, default `16`) or renamed (`--norm-limit`, default `28`) runs. Scan candidate implementation files apart from runner adapters via `--files` / `--candidate-files`, or pass `--mask-file` when scanning standalone runners that share protocol boilerplate with the oracle. A match fails grading with `status: "oracle_copy_detected"` (exit `1`, though integrity drift takes precedence when both occur) without leaking oracle code into `FEEDBACK.md`. Run standalone with:

```sh
python3 <this skill's folder>/keytool.py copy-check \
  --candidate <candidate files...> --oracle <oracle files...> \
  [--mask-file api_masks.txt] [--forbidden-names name1,name2] \
  [--exact-limit 16] [--norm-limit 28] [--json]
```

  Standalone `copy-check` exits `0` (`CLEAN`), `1` (`FLAGGED`), or `2` (missing file or invalid limit `< 1`).
- **Exit codes (`oracle-grade`):** `0` accepted (or `AGREED` with `--check-oracles-only`), `1` candidate failed (including receipt status `non_finite_json`), `oracle_copy_detected`, `commit_changed_during_grade` / `files_changed_during_grade`, or a resolution dropped a `--require-rules` rule, `2` bad arguments / missing commit SHA / same or unknown model family / dirty repo / broken oracle (including a `non_finite_json` stderr diagnostic when an oracle emits non-finite JSON) or input generator, `3` at least one oracle disagreement remains unresolved.
- **Pluggable backend:** `keytool.py` routes command execution and git checks through `GradeBackend` (defaulting to `LocalGradeBackend`), so local grading runs in the driver today and CI or remote backends can plug in later without changing oracle logic.

## 7. Old-code oracle for ports and regressions (`old-code-grade`)

For ports, refactors, and regressions where the base commit's behavior is the oracle, no model-written oracle is needed (uses the §3 runner protocol and §6 input contract):

```sh
python3 <this skill's folder>/keytool.py old-code-grade \
  --base-runner "<old-code JSON runner command>" \
  --runner "<new-code JSON runner command>" \
  --repo <git-repo-path> --base-ref <base-git-ref> \
  --input-gen "<input generator command>" \
  --files <candidate source files...> \
  --feedback-out "$VAULT/FEEDBACK.md" \
  --receipt-out "$VAULT/old-code-receipt.json" \
  [--base-cwd <dir>] [--require-rules R1,R2,...] [--seed <hex>] [--attempt 1] [--timeout 60] [--json]
```

- Locks the candidate commit SHA (requiring `--repo` or a 40-hex `--commit-sha`, and resolving `base_sha` when `--base-ref` is passed; `--base-ref` always requires `--repo`, even if `--commit-sha` is supplied) **before** drawing fresh inputs. Candidate `--runner` runs in `--repo` and relative `--files` resolve under `--repo` (SHA-only candidate runs without `--repo` inherit the caller's directory); `--feedback-out` and `--receipt-out` should live outside `--repo`.
- When `--base-ref` is passed without `--base-cwd`, exports `<base-ref>` into a clean temporary directory via `git archive` and runs `--base-runner` there, leaving the repo's worktrees untouched. When `--base-cwd` is passed alongside `--base-ref`, `old-code-grade` verifies that `--base-cwd` has `HEAD` at `base_sha` and a clean tree before drawing inputs and immediately before running `--base-runner`, then verifies `HEAD` and tracked files (ignoring untracked files) immediately after `--base-runner` completes (exiting `2` otherwise); without `--base-ref` or `--base-cwd`, `--base-runner` inherits the caller's directory (with `--base-cwd` alone, prepare `--base-cwd` at the intended base revision).
- Compares candidate outputs against base outputs with strict JSON equality and emits **rule-id-only** feedback (`$VAULT/FEEDBACK.md`).
- **Exit codes:** `0` all match, `1` old-vs-new difference, candidate crash/timeout/protocol error or receipt status `non_finite_json`, or integrity drift (`commit_changed_during_grade` / `files_changed_during_grade`), `2` bad arguments / missing commit SHA / dirty repo or `--base-cwd` mismatch or drift / broken `--base-runner` (including a `non_finite_json` stderr diagnostic) or `--input-gen`.
