---
name: answer-key
description: Author and run a hidden, code-evaluated answer key or executable oracle before building new behavior. Two models from different families write static keys or executable oracles independently (or the base commit serves as an old-code oracle for ports/regressions), code surfaces only disagreements, code grades the committed SHA on freshly drawn inputs with rule-id-only feedback and oracle copy detection, and accepted layers are hash-locked so changes require an amended key.
---

# Answer key

A builder that writes its own tests after the code can teach to its own test. This skill separates the spec from the build: two independent models write expected results (or executable oracles) from the user's request before any production code exists — or the base commit serves as the old-code oracle for ports and regressions — code reconciles them (surfacing only disagreements), code grades the builder on freshly drawn inputs after locking the commit SHA, and the builder only hears which rules failed.

## When to use

Use for new features, behavioral changes, ports, or clean-room reimplementations that have a deterministic input/output contract (data/model, logic, or text/UI layers). Skip for pure prose/docs, one-line typo or config edits, or changes with no testable behavioral contract.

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
- Pass `--require-rules R1,R2,...` to verify every numbered rule in the spec has at least one case.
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

- **Exit 0 (`LOCKED`):** the two models agreed on every overlapping `(layer, input)` pair (requiring at least one overlapping pair unless `--allow-zero-overlap` is passed). The merged key is written with a random 32-hex **canary** (a tripwire token: if it ever appears in runner output, the builder read the vault) and content hash `cases_sha256`; both `key_sha256` and `cases_sha256` are printed. **Do not interrupt the owner.**
- **Exit 3 (`DISAGREEMENTS`):** prints a markdown table of **only the disagreeing overlapping rows** (`D-xxxxxxxxxx`, bound to the exact writers, rules, and values shown so stale votes cannot approve changed values). Ask the owner to resolve only those rows, write their choices to `resolutions.json` (`{"D-xxxxxxxxxx": "A" | "B" | {"expected": ..., "rule": "<optional>"}}`), and re-run `reconcile --resolutions resolutions.json` until exit 0.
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
- `--files` hashes the candidate's source files before and after grading and binds those hashes into the receipt (required for `lock-layer` and `check-layers --amend`; any edit during or after grading invalidates the receipt).
- **Runner protocol:** reads `{"cases": [{"layer", "input"}, ...]}` on stdin and writes `{"status": "ok", "results": [{"ok": true, "value": ...}, ...]}` on stdout, with the exact same count and order as the input cases. `ok` must be JSON boolean `true` whenever the candidate ran without an unexpected crash — **including expected errors** (return `{"ok": true, "value": {"error": ["E_ID", 1]}}`). Comparison is strict JSON equality (`true != 1`, `1 != 1.0`).
- **Redrawn inputs (`--redraw-cmd`):** when a reference or seeded generator exists, pass `--redraw-cmd "<cmd>"`. It is invoked as `<cmd> --attempt <n>` and must print `{"cases": [...]}` matching the key schema and covering every `(layer, rule)` pair in the locked key (otherwise `grade` exits 2).
- **Feedback & exit codes:** `grade` writes **rule-id-only** feedback to `FEEDBACK.md` (never expected outputs, never failing inputs, never the canary).
  - **Exit 0:** every hidden check passed.
  - **Exit 1 (`status: ok`):** builder retries with the updated `FEEDBACK.md`.
  - **Exit 1 (`status: canary_leak`):** the vault boundary broke — **stop and escalate, do not retry**.
  - **Exit 1 (`status: crash | timeout | protocol_error`):** runner failed (stderr is deliberately kept out of `FEEDBACK.md`; the orchestrator diagnoses the runner outside the builder's feedback).
  - **Exit 2:** bad key, missing file, or invalid `--redraw-cmd` output.

## 4. Lock accepted layers and amend deliberately

After a layer checkpoint passes (`grade` exit 0), hash its files (stored as resolved absolute paths) against the locked key and passing receipt:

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
1. Author, reconcile, and lock a **new amended key** (steps 1–2) whose `cases_sha256` differs from the prior key.
2. Grade the updated code against the amended key (step 3) to get a passing receipt.
3. Pass `check-layers --manifest "$VAULT/layers.json" --amend model --amended-key "$VAULT/checkpoint-v2.json" --amended-receipt "$VAULT/grade-receipt-v2.json"`.
4. Update the lock with `lock-layer --amend --manifest "$VAULT/layers.json" --layer model --key "$VAULT/checkpoint-v2.json" --receipt "$VAULT/grade-receipt-v2.json" --files <paths...>`.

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

Instead of a static table of expected outputs, two independent writers from **different model families** each author an **executable oracle** (a script speaking the same JSON runner protocol: stdin `{"cases": [{"layer", "input"}, ...]}` → stdout `{"status": "ok", "results": [{"ok": true, "value": ...}, ...]}`) from the user's request verbatim. No static expected-values file is stored; expected outputs are computed at grading time on freshly drawn inputs after locking the builder's commit SHA (**commit-then-draw**):

```sh
python3 <this skill's folder>/keytool.py oracle-grade \
  --oracle-a "<oracle-a command>" --model-a <model-a> \
  --oracle-b "<oracle-b command>" --model-b <model-b> \
  --runner "<candidate JSON runner command>" \
  --input-gen "<input generator command>" \
  --repo <git-repo-path> \
  --files <candidate source files...> \
  --oracle-files <oracle source files...> \
  --disagreements-out "$VAULT/disagreements.json" \
  --feedback-out FEEDBACK.md \
  --receipt-out "$VAULT/oracle-grade-receipt.json" \
  [--resolutions resolutions.json] [--require-rules R1,R2,...] [--seed <hex>] [--attempt <n>] [--timeout 60] [--json]
```

- **Commit-then-draw:** when `--repo` is given, `oracle-grade` locks `HEAD` (verifying it matches `--commit-sha` if also supplied, and rejecting a dirty tree unless `--allow-dirty` is passed) and hashes `--files` **before** drawing inputs via `<input-gen> --seed <fresh-hex> --attempt <n>` (or reading fixed `--inputs <file>`). If `HEAD` moves or tracked/hashed files change during grading, grading fails (`commit_changed_during_grade` / `files_changed_during_grade`).
- **Input generator protocol:** `<input-gen> --seed <hex> --attempt <n>` prints `{"cases": [{"layer", "rule", "label"?, "input"}, ...]}` (no `expected` field; optional `label` must contain no digits). Pass `--inputs <file>` instead of `--input-gen` to replay a fixed input batch.
- **Disagreements (exit 3):** both executable oracles run on the exact same drawn inputs. If they disagree on any input (strict JSON equality), `oracle-grade` prints a markdown disagreement table (and writes `--disagreements-out` if set) with deterministic `D-xxxxxxxxxx` IDs bound to the exact writers, rules, input, and values, and exits **3** without accepting the candidate. Supply `--resolutions resolutions.json` (`{"D-xxxxxxxxxx": "A" | "B" | {"expected": ..., "rule": "<optional>"}}`) to resolve listed rows.
- **Copy check:** when `--oracle-files` is supplied (with `--candidate-files` or `--files`), `oracle-grade` scans every candidate/oracle file pair after language-aware comment stripping (`#` for Python/shell/YAML/etc., `//` and `/* ... */` for TS/JS/Rust/Swift/Kotlin/C-family) for verbatim (`--exact-limit`, default `16`) and identifier-renamed (`--norm-limit`, default `28`) token runs. A match fails grading with `status: "oracle_copy_detected"` (exit 1) without leaking oracle code into `FEEDBACK.md`. Run standalone with:

```sh
python3 <this skill's folder>/keytool.py copy-check \
  --candidate <candidate files...> --oracle <oracle files...> \
  [--mask-file api_masks.txt] [--forbidden-names name1,name2] \
  [--exact-limit 16] [--norm-limit 28] [--json]
```

- **Exit codes:** `0` accepted (or `AGREED` with `--check-oracles-only`), `1` candidate failed or `oracle_copy_detected`, `2` bad arguments / same or unknown model family / dirty repo / broken oracle or input generator, `3` oracle disagreements requiring resolution.
- **Pluggable backend:** `keytool.py` routes command execution and git checks through `GradeBackend` (defaulting to `LocalGradeBackend`), so local grading runs in the driver today and CI or remote backends can plug in later without changing oracle logic.

## 7. Old-code oracle for ports and regressions (`old-code-grade`)

For ports, refactors, and regressions where the base commit's behavior is the oracle, no model-written oracle is needed:

```sh
python3 <this skill's folder>/keytool.py old-code-grade \
  --base-runner "<old-code JSON runner command>" \
  --runner "<new-code JSON runner command>" \
  --repo <git-repo-path> --base-ref <base-git-ref> \
  --input-gen "<input generator command>" \
  --files <candidate source files...> \
  --feedback-out FEEDBACK.md \
  --receipt-out "$VAULT/old-code-receipt.json" \
  [--base-cwd <dir>] [--require-rules R1,R2,...] [--seed <hex>] [--attempt <n>] [--timeout 60] [--json]
```

- Locks the candidate commit SHA (and resolves `base_sha`) **before** drawing fresh inputs.
- When `--base-ref` is passed without `--base-cwd`, exports `<base-ref>` into a clean temporary directory via `git archive` and runs `--base-runner` there, leaving the repo's worktrees untouched.
- Compares candidate outputs against base outputs with strict JSON equality, emits **rule-id-only** feedback (`FEEDBACK.md`), and exits `0` when all match, `1` on any old-vs-new difference or runner failure, or `2` on invalid arguments / dirty repo / broken base oracle or input generator.
