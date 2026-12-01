---
name: answer-key
description: Author and run a hidden, code-evaluated answer key before building new behavior. Two models from different families write keys independently, code surfaces only disagreements to the owner, code grades the builder with rule-id-only feedback (redrawn inputs when a generator exists), and accepted layers are hash-locked so changes require an amended key.
---

# Answer key

A builder that writes its own tests after the code can teach to its own test. This skill separates the spec from the build: two independent models write expected results before any production code exists, code reconciles them (showing the user only where they disagree), code grades the builder against the hidden key, and the builder only hears which rules failed.

## When to use

Use for new features, behavioral changes, ports, or clean-room reimplementations that have a deterministic input/output contract (data/model, logic, or text/UI layers). Skip for pure prose/docs, one-line typo or config edits, or changes with no testable behavioral contract.

## 1. Author two keys from different model families

Before writing production code (layer by layer: data/model → logic → UI, skipping untouched layers), launch **two independent key writers from different model families** (for example Claude Opus and GPT Sol). Give each writer only the quoted user request / spec and the public API signatures — never the builder's code.

Each writer produces a JSON file (`key-a.json`, `key-b.json`) in this format (data, not code):

```json
{
  "cases": [
    {
      "layer": "model",
      "rule": "R1",
      "label": "short label with no digits",
      "input": { "text": "..." },
      "expected": { "ok": true }
    }
  ]
}
```

Rules for candidate keys:
- `label` must contain **no digits (`0-9`)**.
- Every numbered rule in the spec must have at least one case.
- For small-answer rules (such as error codes or booleans), mix positive and negative outcomes within each rule so no constant default can pass every case of a rule.

## 2. Reconcile and lock (disagreements only to the user)

Run `keytool.py reconcile` outside the builder's workspace (store vault files under `.git/answer-key/<branch>/vault/` or a separate directory the builder does not read):

```sh
python3 <this skill's folder>/keytool.py reconcile \
  --key-a key-a.json --model-a <model-a> \
  --key-b key-b.json --model-b <model-b> \
  --out <vault>/checkpoint.json \
  --disagreements-out <vault>/disagreements.json
```

- **Exit 0 (`LOCKED`):** the two models agreed on every overlapping case. The key is merged, stamped with a 32-hex canary and SHA-256, and locked automatically. **Do not interrupt the user.**
- **Exit 3 (`DISAGREEMENTS`):** the tool prints a markdown table containing **only the disagreeing rows** (`D-xxxxxxxx`, layer, rule, input, Model A's expected, Model B's expected). Show only those rows to the user (with the question tool under `full-send`), write their choices to `resolutions.json` (`{"D-xxxxxxxx": "A" | "B" | {"expected": ...}}`), and re-run `reconcile --resolutions resolutions.json` until exit 0.
- **Exit 1 or 2:** schema error, internal contradiction, or same model family. Fix and re-run.

Delete the raw `key-a.json` and `key-b.json` files from any folder the builder can read once locked.

## 3. Build and grade with code (F1 feedback, redrawn inputs when available)

The builder implements the layer without reading the vault. On macOS, confine the builder from the vault directory where possible (note: `sandbox-exec` prevents accidental reads by honest builders, not same-user process inspection by a hostile agent).

Grade each attempt with code — never a model:

```sh
python3 <this skill's folder>/keytool.py grade \
  --key <vault>/checkpoint.json \
  --runner "<project JSON runner command>" \
  --attempt <n> \
  --feedback-out FEEDBACK.md \
  --receipt-out <vault>/grade-receipt.json
```

- The runner reads `{"cases": [{"layer", "input"}, ...]}` on stdin and writes `{"status": "ok", "results": [{"ok": true, "value": ...}, ...]}` on stdout.
- `grade` writes **rule-id-only (`F1`)** feedback to `FEEDBACK.md` (never expected outputs, never the canary). Any canary hit in stdout/stderr fails closed (`canary_leak`).
- When a reference or seeded input generator exists, pass `--redraw-cmd "<generator command>"` (which accepts `--attempt <n>` and outputs `{"cases": [...]}` on stdout) so hidden inputs are redrawn fresh on every attempt.
- Exit 0 means every hidden check passed; exit 1 means retry with the updated `FEEDBACK.md`.

## 4. Lock accepted layers and amend deliberately

After a layer checkpoint passes, hash its files:

```sh
python3 <this skill's folder>/keytool.py lock-layer \
  --manifest <vault>/layers.json --layer model --key-sha256 <sha> --files <paths...>
```

At later checkpoints, check that earlier accepted layers were not edited silently:

```sh
python3 <this skill's folder>/keytool.py check-layers --manifest <vault>/layers.json
```

If a later checkpoint legitimately needs to change an accepted layer (even an additive change, which can break prior negative tests), declare it with `--amend <layer> --amended-key-sha256 <new-key-sha>` after locking a **new amended key** through step 1–2. Never rerun an unamended prior key verbatim across an accepted-layer change.

## 5. Clean-room reimplementations (optional)

When Agent A reads an original program and writes `NOTES.md` + a key for Agent B (who never sees the original), run the overlap scan before handing `NOTES.md` to Agent B:

```sh
python3 <this skill's folder>/keytool.py overlap \
  --notes NOTES.md --original <original-file> \
  [--mask-file api_masks.txt] [--forbidden-names name1,name2]
```

Exit 0 (`CLEAN`): safe to hand to Agent B. Exit 1 (`FLAGGED`): rewrite `NOTES.md` in prose without copying code or private names.
