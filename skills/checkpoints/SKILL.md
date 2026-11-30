---
name: checkpoints
description: Verify, capture, and join stage-by-stage checkpoints from an old answer key and a new implementation in any language so fingerprint.py can group port or migration failures by bug.
---

# Checkpoints

When porting or migrating a system against an old answer key, record what each pipeline stage returned on both sides in one canonical JSONL format and compare stage by stage. The capture format ([FORMAT.md](FORMAT.md)) is the contract between languages: any old-side or new-side implementation that writes conformant captures works with the shared verification, join, fingerprint, and audit chain.

## Shared vs per-language

| Piece | Scope | Details |
|---|---|---|
| **Capture format & sidecars** | Shared | Canonical JSONL, serialization rules, `CHECKPOINTS_PERTURB` hook, and `.meta.json` sidecars ([FORMAT.md](FORMAT.md)). |
| **Conformance suite** | Shared | `conformance/check_conformance.py` checks any recorder byte-for-byte against `conformance/fixtures.json`. |
| **Verify, join, fingerprint, audit** | Shared | `verify.py`, `join.py`, `../fingerprint/fingerprint.py`, and `audit.py` operate on the contract and capture files regardless of language. |
| **Proposing stages** | Per-language | Python has `propose.py` (`sys.setprofile`/`sys.settrace`). For other languages, list stage boundaries by hand in `checkpoints.json`; `verify.py --cmd` and `audit.py` check determinism, visibility, and (for live-perturbed stages) localization, not stage completeness. |
| **Recorders (adapters)** | Per-language | Built-in adapters: `capture_py.py` (Python), `record.ts` (TypeScript/Node/Bun), `record.swift` (Swift). For another language, implement [FORMAT.md](FORMAT.md) and pass `conformance/check_conformance.py --cmd`. |

## Workflow

Work in a single work folder with three run subfolders: `run/` (normal sweep), `isolated/` (isolated-stage sweep), and `directed/` (directed input-handling probes). Each holds `checkpoints.json`, `inputs.jsonl`, `old.jsonl`, `new.jsonl`, `sweep.jsonl`, `fingerprint.json`, and `groups.json` (plus `.verified.json` and `.meta.json` sidecars). Create the three subfolders first (the tools do not), and run every command below from the work folder.

1. **List stages**: on a Python old side, run `propose.py` on a small sample to measure callees, call counts, determinism, and line coverage. On any other old-side language, read the old pipeline and list its stage boundaries directly in `run/checkpoints.json`.
2. **Confirm with `why`**: write a one-line `why` for each checkpoint explaining what stage it represents, choose `ignore` (and `capture`/`view` where needed), and trim `run/checkpoints.json`.
3. **Verify (`verify.py`)**: run on the same `run/inputs.jsonl` you will capture (the generator's sweep inputs, see [fingerprint](../fingerprint/SKILL.md)). Use `--cmd` for any recorder-based old side, or `--path` for Python monkeypatching. Writes `run/checkpoints.json.verified.json`.
4. **Capture both sides**: run the old-side and new-side recorders to write `run/old.jsonl` and `run/new.jsonl` with their `.meta.json` sidecars tied to the verified contract and inputs hashes.
5. **Join & fingerprint**: run `join.py` (writes `sweep.jsonl.meta.json`), then `fingerprint.py --json --provenance run/sweep.jsonl.meta.json run/sweep.jsonl > run/fingerprint.json`, and write `run/groups.json`.
6. **Unmask & probe**: run the isolated-stage sweep in `isolated/` (joined with `--split-stages`) and the directed input-handling batch in `directed/` through the same chain.
7. **Audit (`audit.py`)**: run `audit.py --handback .` from the work folder to verify `run/`, `isolated/`, and `directed/` together. Do not hand back until it passes.

## Contract: `checkpoints.json`

Both sides must emit the same checkpoint names in the same data shape (full specification in [FORMAT.md](FORMAT.md)).

Inputs are JSONL, one object per line with a string `id`, the field named by `input`, and optional `tags` for fingerprint:

```json
{"id": "t-001", "tags": ["overtime"], "record": {"hours": 45, "rate": 20}}
```

```json
{
  "entry": "payroll.run_payroll",
  "input": "record",
  "ignore": ["debug_id"],
  "serialize": {"max_depth": 6},
  "checkpoints": [
    {"name": "parse", "target": "payroll.parse_record", "why": "Turns raw input into typed fields"},
    {"name": "totals", "target": "payroll.compute_totals", "ignore": ["meta.timestamp"], "why": "Computes pay and tax"}
  ]
}
```

- `entry`: entry-point identifier (dotted Python path for `propose.py`/`capture_py.py`; function/symbol name in other languages).
- `input`: JSONL field name holding each input's payload.
- `checkpoints`: ordered list of `{name, target, why, capture?, view?, ignore?}`:
  - `name`: stage name both sides emit.
  - `target`: function or method identifier on the old side (dotted Python path for `capture_py.py`; informational symbol label for `--cmd`).
  - `why`: one-line explanation filled by the builder after reading the stage.
  - `capture` (optional, Python adapter, default `"return"`): `"return"`, `"arg:N"` (positional argument after return, `0` is `self` for methods), or `"arg:NAME"`.
  - `view` (optional): plain-data representation to compare instead of raw internal objects (`".method"` or dotted function path for `capture_py.py`; emitted directly by other recorders).
  - `ignore` (optional): field paths to drop after serialization (dot-separated segments, `*` for any dict key, `[]` for list items, e.g. `"items[].timestamp"`, `"*.secret"`).
- `ignore` (optional, top level): paths dropped at every checkpoint before per-checkpoint `ignore`. Use it for noise that rides along with an object from stage to stage (ids, caches, timestamps).
- `serialize`: optional `{"max_depth": N}` (default `6`).

Cross-language limits:
- Integers above `2^53`: IEEE-754 doubles (e.g. TypeScript `number`) round integers past `2^53`; `record.ts` writes the exact digits the double holds so a rounding difference surfaces rather than hiding behind shortest-form printing.
- Custom objects serialize with `"__type__": "<ClassName>"`, so either match class names across sides or emit plain data (`view`).

## 1. Propose or list stages

### Python old side (`propose.py`)

```sh
python3 <this skill's folder>/propose.py --entry payroll.run_payroll sample.jsonl \
  --input-field record --path src --write run/checkpoints.json
```

Options: `--depth N` (default `1`), `--package PKG`, `--json`, `--write FILE`. Reports `order`, `target`, `location`, `calls`, `reach`, `type`, median `size`, `det`, `code%`, and flags (`TOO COARSE` >50% of lines, `MONOLITH` <2 package calls, `returns-none` with suggested `capture:arg:N`, and `ser:...` serialization hazards). Read each candidate, fill `why`, add `view`/`ignore`/`capture`, and trim helpers that are not stage boundaries.

### Any other old-side language

Read the old pipeline, identify its stage boundaries, and write `run/checkpoints.json` by hand with a one-line `why` for each stage. Because there is no automatic proposer outside Python, check yourself what `propose.py`'s `MONOLITH` and `TOO COARSE` flags check: the pipeline should have at least two stage boundaries, and no single stage should hide most of the logic.

Write an **old harness** for `verify.py --cmd` and `run/old.jsonl`. There are two ways to build it:
- **Inline instrumentation**: call `checkpoint(name, value)` directly inside the old code's real entry point (pass `confirmEntry(true)` because the real entry point is what ran).
- **Stage-wrapper harness**: call the old code's internal stage functions in sequence and compare the final result (or error) against the real, uninstrumented entry point via `confirmEntry(matches)` so harness wiring cannot drift.

In both cases, forward `checkpoint()`'s return value into downstream stages so `verify.py --cmd` can apply live perturbations.

## 2. Verify the contract (`verify.py`)

Run `verify.py` on the same `run/inputs.jsonl` you will capture (`audit.py` fails if the verify stamp's `inputs_sha` differs from the captures').

### Any language (`--cmd`)

```sh
python3 <this skill's folder>/verify.py run/checkpoints.json run/inputs.jsonl \
  --cmd 'node old_harness.ts {contract} {inputs} {out}'
```

`verify.py` substitutes `{contract}`, `{inputs}`, `{out}` (and sets `CHECKPOINTS_CONTRACT`, `CHECKPOINTS_INPUTS`, `CHECKPOINTS_OUT`, and `CHECKPOINTS_PERTURB` in the environment). It runs the command twice to check determinism, then once per checkpoint with `CHECKPOINTS_PERTURB=<name>` through the recorder's perturbation hook. The stamp records `cmd`, `cmd_cwd`, and each checkpoint's `perturbation` (`live` or `recorded`).

Capture `run/old.jsonl` by running that **exact same `--cmd`** with `{out}` = `run/old.jsonl` and `CHECKPOINTS_PERTURB` unset: `audit.py` reruns `verify.py --cmd` from `cmd_cwd` and fails if its clean capture's SHA-256 does not match `run/old.jsonl`. Keep any compiled old-harness binary (e.g. Swift) in place until `audit.py` finishes.

### Python old side (`--path`)

```sh
python3 <this skill's folder>/verify.py run/checkpoints.json run/inputs.jsonl --path src
```

Runs the same three mechanical checks via Python monkeypatching (live perturbation for plain return checkpoints, recorded-only perturbation for `capture: "arg:..."`, `view`, or `ignore`):

1. **Non-empty `why`**: `MISSING WHY` if empty or missing.
2. **Self-vs-self**: `NONDETERMINISTIC` (with the first differing field) if two runs differ.
3. **Planted change**: `OK` (first diff is this checkpoint), `NOT LOCALIZED` (first diff appeared at another checkpoint, e.g. a later stage leaked into an earlier stage through shared state on a later input), or `INVISIBLE` (no difference on any input — also catches a recorder that ignores `CHECKPOINTS_PERTURB`).

`verify.py` prints and stamps `perturbation` (`live` or `recorded`) for each checkpoint (see [FORMAT.md](FORMAT.md)):
- **`live`**: `OK` means `localized (live)` — the checkpoint is deterministic, visible, and the planted change appeared first at this stage while downstream stages saw it.
- **`recorded`**: `OK` means `visible & deterministic (recorded-only)` — the recorder fell back to perturbing the serialized value (e.g. class/struct instances, `ignore`-masked live changes, or Python `capture: "arg:..."`/`view`/`ignore`), so `OK` does not prove downstream localization. (Note: a harness that ignores `checkpoint()`'s return value still reports `live` from the recorder even though downstream stages didn't see the change; always forward the return value.)

`verify.py` always writes `<contract>.verified.json` and exits `0` only if every checkpoint is `OK`.

## 3. Capture both sides (language adapters)

All recorders obey [FORMAT.md](FORMAT.md): compact canonical JSONL with code-point key sorting, repeated calls numbered `name#1`/`name#2`, errors formatted as `<Type>: <message>`, `CHECKPOINTS_PERTURB` support, and `<out>.meta.json` sidecars. Capture **after** `verify.py` so `verify_stamp_sha` is populated automatically (`audit.py` accepts `verify_stamp_sha: null` when a recorder ran before a stamp existed, e.g. during `verify.py --cmd`, and always checks `verify_stamp` and reruns `verify.py` independently).

### Python (`capture_py.py`)

```sh
python3 <this skill's folder>/capture_py.py run/checkpoints.json run/inputs.jsonl --path src -o run/old.jsonl
```

Refuses to run without a passing `<contract>.verified.json` matching the contract hash (unless `--unverified`, which `audit.py` rejects). Records `entry_check` and line/branch `coverage` (`audit.py` requires `coverage` whenever the verify stamp used `--path`, regardless of the sidecar's `tool` field). Works for a Python new side as well by pointing `--path` at the new source. Monkeypatches module/class attributes and package-level imports (`from mod import fn`); closures and C extensions cannot be patched.

### TypeScript (`record.ts`)

Works directly under Node >= 22.6 (native type stripping; Node >= 21 for `JSON.rawJSON` exact digits past `2^53`; b-stack pins Node 26 in `starters/typescript/template/tools.toml`) or Bun with no dependencies:

```ts
import * as fs from "node:fs";
import { begin, checkpoint, confirmEntry, end, errorText, finish, setContract, setInputs, setOutput } from "./record.ts";

const [, , contractPath, inputsPath, outPath] = process.argv;
const contract = JSON.parse(fs.readFileSync(contractPath!, "utf8"));
const inputField: string = contract.input;
const inputs = fs.readFileSync(inputsPath!, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l));

setContract(contractPath!);
setInputs(inputsPath!);
setOutput(outPath!); // truncates file; writes <outPath>.meta.json
for (const item of inputs) {
  begin(item.id);
  const payload = item[inputField];
  let staged: unknown = null;
  let stagedErr: string | null = null;
  let stage = "__entry__";
  try {
    stage = "parse";
    const parsed = checkpoint("parse", parseRecord(payload));
    stage = "totals";
    staged = checkpoint("totals", computeTotals(parsed));
  } catch (err) {
    stagedErr = errorText(err);
    checkpoint(stage, null, stagedErr); // record on failing stage (or "__entry__" outside stages)
  }
  // Always call confirmEntry() (on non-isolated runs) and end(), even after an error:
  confirmEntry(matchesEntry(payload, staged, stagedErr));
  end();
}
finish();
```

Call `confirmEntry(matches)` once per input (`audit.py` fails if `checked !== records` or any input disagrees), and always call `end()` even when a stage throws. `setContract` loads `serialize.max_depth` and `ignore` paths automatically; `checkpoint()` applies `CHECKPOINTS_PERTURB` live for JSON-like values (returning the perturbed value to forward downstream) and falls back to recorded-value perturbation for other types, reporting `perturb_mode` in `.meta.json`.

### Swift (`record.swift`)

Compile `record.swift` alongside your Swift harness (uses only `Foundation` and `CryptoKit`). Put build output and `-module-cache-path` under your configured `cache_dir` (never the internal drive), or build via a SwiftPM target with `.build` linked into `cache_dir`, and keep the binary in place until `audit.py` finishes:

```sh
swiftc -module-cache-path <cache>/module-cache record.swift old_harness.swift -o <cache>/old-harness
```

```swift
import Foundation

let args = CommandLine.arguments
let (contractPath, inputsPath, outPath) = (args[1], args[2], args[3])
let contractObj = try JSONSerialization.jsonObject(with: Data(contentsOf: URL(fileURLWithPath: contractPath))) as! [String: Any]
let inputField = contractObj["input"] as! String

let rec = CheckpointRecorder.shared
_ = try rec.setContract(contractPath)
_ = try rec.setInputs(inputsPath)
try rec.setOutput(outPath)

for line in try String(contentsOfFile: inputsPath, encoding: .utf8).split(separator: "\n", omittingEmptySubsequences: true) {
    let item = try JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
    let payload = item[inputField]!
    rec.begin(item["id"] as! String)
    var stage = "__entry__"
    var staged: Any? = nil
    var stagedErr: String? = nil
    do {
        stage = "parse"
        let parsed = rec.checkpoint("parse", try parseRecord(payload))
        stage = "totals"
        staged = rec.checkpoint("totals", computeTotals(parsed))
    } catch {
        stagedErr = errorText(error)
        rec.checkpoint(stage, nil, error: stagedErr) // or "__entry__" if outside any stage
    }
    // Always call confirmEntry() (on non-isolated runs) and end(), even after an error:
    rec.confirmEntry(matchesEntry(payload, staged, stagedErr))
    _ = try rec.end()
}
try rec.finish()
```

### Coverage on non-Python old sides

`audit.py` requires `coverage` in `old.jsonl.meta.json` only for `--path` (Python) verifies; it does not check coverage for `--cmd` old sides. Still measure and report old-side coverage in your hand-back using the old language's toolchain:
- **TypeScript / Node**: run with `NODE_V8_COVERAGE=<dir>` (or `c8`) and report line/branch coverage and uncovered `file:line` locations.
- **Swift**: run `swift test --enable-code-coverage` (or compile with `-profile-generate -fcoverage-mapping`) and inspect with `xcrun llvm-cov report` / `llvm-cov show` to report line/branch coverage and uncovered locations.

### Adding another language

Implement the format, serialization rules, `CHECKPOINTS_PERTURB` hook, and `.meta.json` sidecar in [FORMAT.md](FORMAT.md), then write a conformance driver matching section 6 of [FORMAT.md](FORMAT.md) and run:

```sh
python3 <this skill's folder>/conformance/check_conformance.py --cmd '<your driver> {contract} {inputs} {out}'
```

## 4. Isolated-stage sweep (`isolated/`) and directed probes (`directed/`)

### Isolated-stage sweep (unmasking)

Copy `run/checkpoints.json`, `run/checkpoints.json.verified.json`, `run/inputs.jsonl`, `run/old.jsonl`, and `run/old.jsonl.meta.json` into `isolated/`. Feed each new-side stage the old side's previous-stage value (only when the previous stage had no `view`/`ignore`, did not error, and is plain JSON data of the right shape; otherwise pass the new side's own previous value and mark that checkpoint unisolated):

- **Python (`capture_py.py`)**: pass `--isolated-from isolated/old.jsonl`. Records `isolated: true`, `isolated_from_sha`, per-checkpoint `isolated: false`, and `not_isolated`.
- **TypeScript (`record.ts`)**: call `setIsolatedFrom("isolated/old.jsonl")` and `const oldCap = loadOldCapture("isolated/old.jsonl")`. For each input `id`, call `oldCap.get(id, prevStageName)` — it returns `{ ok: true, value }` when the old value is error-free plain JSON (rejecting `{"__type__": ...}`, `<cycle:...>`, `<max_depth:...>`), or `{ ok: false, reason }` otherwise. Pass `{ isolated: false, isolatedReason }` as the 4th argument to `checkpoint()` whenever a stage cannot be fed from `oldCap` (including the first stage, `"no earlier checkpoint"`).
- **Swift (`record.swift`)**: call `try rec.setIsolatedFrom("isolated/old.jsonl")` and `let oldCap = try loadOldCapture("isolated/old.jsonl")`. Call `let (val, reason) = oldCap.get(id, prevStageName)` and pass `isolated: false, isolatedReason: reason` to `rec.checkpoint(...)` when `reason != nil` (or for the first stage).

Join `isolated/` with `join.py --split-stages` so each stage becomes its own record (`<id>@<stage>`) and early bugs cannot mask later ones. `audit.py isolated --main run` checks it against `run/`, requires `isolated: true`, `isolated_from_sha` (every recorder must record which old capture fed it; `setIsolated(true)` alone fails the audit), and `--split-stages`. `audit.py --handback .` reads per-checkpoint `isolated: false` directly from the capture JSONL whenever the sidecar includes `not_isolated` (written by `capture_py`, `record.ts`, and `record.swift`; custom recorders without `not_isolated` have all later stages treated conservatively as unisolated) and fails if any unisolated later stage was never compared on the same input in `run/` or `directed/`.

### Directed input-handling probes (`directed/`)

Read the old code's input-handling rules (type conversions, missing keys, string normalization, numeric limits, error messages) and build a distinct `directed/inputs.jsonl` probing triggers, controls on each side, and representation limits (integers past `2^53`, characters above `U+FFFF`, empty and very long strings). Note: a TypeScript harness's `JSON.parse` rounds JSON integers past `2^53` to the nearest IEEE-754 double, so keep that in mind when probing big integers. Copy `run/checkpoints.json` into `directed/` and run the same chain (`verify.py`, capture, `join.py`, `fingerprint.py`, `groups.json`). `verify.py` on `directed/inputs.jsonl` requires every checkpoint in `checkpoints.json` to be reached (otherwise it reports `INVISIBLE`), so include controls that pass through every stage.

## 5. Join (`join.py`) and audit (`audit.py`)

```sh
python3 <this skill's folder>/join.py run/old.jsonl run/new.jsonl \
  --contract run/checkpoints.json --inputs run/inputs.jsonl -o run/sweep.jsonl
python3 <this skill's folder>/join.py check run/old.jsonl run/new.jsonl --id item-042 --contract run/checkpoints.json
```

`join.py` validates matching `.meta.json` sidecars and `contract_sha`, preserves the old capture's recorded return order (followed by new-only names), applies identical error matching rules (identical error strings pass; new-only or differing errors record `error`; old-only error compares `{"__error__": old_msg}` against new value), carries `tags` from `--inputs`, and writes `<out>.meta.json`. `join.py check` prints `{stage, field, first_diff_byte, len_old, len_new}` with no payload text for fast inner-loop debugging.

Run `fingerprint.py` with `--provenance` and write `groups.json` (format in [fingerprint](../fingerprint/SKILL.md)) for `run/`, `isolated/`, and `directed/`, then audit the full work folder:

```sh
python3 <this skill's folder>/audit.py --handback .
```

`audit.py --handback .` audits `run/`, `isolated/` (with `--main run`), and `directed/` (distinct `inputs_sha`), checking every hash link, `entry_check`, `coverage` (for Python old side), `groups.json` coverage, warning decisions, and rerunning both `verify.py` (using `--cmd` or `--path` from the stamp, and checking `clean_sha == old.jsonl` for `--cmd`) and `fingerprint.py`. Do not hand back until it exits `0`.
