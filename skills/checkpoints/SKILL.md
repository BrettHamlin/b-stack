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
| **Recorders (adapters)** | Per-language | Built-in adapters: `capture_py.py` (Python), `record.ts` (TypeScript/Node/Bun), `record.swift` (Swift), `record.kt` (Kotlin/JVM). For another language, implement [FORMAT.md](FORMAT.md) and pass `conformance/check_conformance.py --cmd`. |

## Workflow

Work in a single work folder with three run subfolders: `run/` (normal sweep), `isolated/` (isolated-stage sweep), and `directed/` (directed input-handling probes). Each holds `checkpoints.json`, `inputs.jsonl`, `old.jsonl`, `new.jsonl`, `sweep.jsonl`, `fingerprint.json`, and `groups.json` (plus `.verified.json` and `.meta.json` sidecars). Create the three subfolders first (the tools do not), and run every command below from the work folder.

1. **Samples & recorders**: collect a small sample of real inputs (5 to 20 rows of `id` plus the input field). If either side's language has no built-in recorder (built-in: Python, TypeScript, Swift, Kotlin), implement one to [FORMAT.md](FORMAT.md) and pass `conformance/check_conformance.py --cmd` before capturing (a Rust new side needs this).
2. **List stages**: on a Python old side, run `propose.py` on a small sample to measure callees, call counts, determinism, and line coverage. On any other old-side language, read the old pipeline and list its stage boundaries directly in `run/checkpoints.json`.
3. **Confirm with `why`**: write a one-line `why` for each checkpoint explaining what stage it represents, choose `ignore` (and `capture`/`view` where needed), and trim `run/checkpoints.json`.
4. **Generate inputs, then verify (`verify.py`)**: now that `run/checkpoints.json` names the input field, produce `run/inputs.jsonl` (for structured JSON inputs, the shared generator: `generator/generate.py --tier valid`, see Shared input generator below; otherwise a custom generator, see [fingerprint](../fingerprint/SKILL.md)). Run `verify.py` on that same `run/inputs.jsonl`, which you will capture. Use `--cmd` for any recorder-based old side, or `--path` for Python monkeypatching. Writes `run/checkpoints.json.verified.json`.
5. **Capture both sides**: run the old-side and new-side recorders to write `run/old.jsonl` and `run/new.jsonl` with their `.meta.json` sidecars tied to the verified contract and inputs hashes.
6. **Join & fingerprint**: run `join.py` (writes `sweep.jsonl.meta.json`), then `fingerprint.py --json --provenance run/sweep.jsonl.meta.json run/sweep.jsonl > run/fingerprint.json`, and write `run/groups.json`.
7. **Unmask & probe**: run the isolated-stage sweep in `isolated/` (joined with `--split-stages`) and the directed input-handling batch in `directed/` through the same chain. If any stage runs inside another (a `depth` above 0 in `run/old.jsonl` or `run/new.jsonl`), an isolated sweep cannot feed the stages: set `"isolation": "none"` in `checkpoints.json` in `run/` and `directed/` (this changes the contract hash, so run `verify.py` and the captures again), leave out `isolated/`, and make `directed/` compare every stage. The same applies, without the field, when the old side was captured by `record.ts`, `record.swift` or `record.kt` (no `depth` in `run/old.jsonl`); any other old-side recorder must write `depth`.
8. **Audit (`audit.py`)**: run `audit.py --handback .` from the work folder to verify `run/`, `isolated/`, and `directed/` together. Do not hand back until it passes.

## Run the whole sweep with sweep.py

For a regression sweep (the old side is the PR's base, the new side is the PR head, both Python), `sweep.py` runs every step above in one command from a clean checkout of the PR head:

```sh
python3 <this skill's folder>/sweep.py --contract checkpoints.json --base main --work ../sweep-work --python-path src [--seed N]
```

- **Needs:** a branch checked out (not a detached HEAD) with commits past its merge-base with `origin/<base>`, which is fetched; no uncommitted changes; a contract, `sweep_samples` and any `sweep_probes` (see [FORMAT.md](FORMAT.md)) all tracked at HEAD (`git add -f` one that git ignores); a `--python-path` that exists at the merge-base too; a `--work` folder outside the checkout that does not exist yet; and a Python whose virtualenv, if any, is outside the checkout. Otherwise it exits `2` and creates nothing.
- **Old side:** a clean detached worktree at the merge-base of HEAD and `origin/<base>`, made next to `--work` (`<work>-old-*`). Before capturing, the contract's entry and every target must be imported from, and defined in, files inside the old worktree (and, for the new side, inside the checkout). A target defined anywhere else, such as one re-exported from an installed package, or one whose defining file cannot be told, stops the sweep early with a clear message. The check that counts is in the old side's capture process: the old capture command and the old-side `generate.py` run carry `--forbid-root <head checkout>` (see "Capture both sides (language adapters)"), which catches accidental leakage of the PR's code into the old side (a wrapper, a re-export, an editable install, `PYTHONPATH`, an import inside a function), and every replay (`verify.py`, `audit.py`, the gate) runs with it. Old-side runs also have the merge-base worktree as their working folder, with `PYTHONPATH`, `PYTHONSTARTUP` and `PYTHONHOME` removed. It is not a sandbox against a hostile PR author; the gate's reviewer reads the commands. Each folder is stamped in the worktree (a stamp is `verify.py`'s record, `checkpoints.json.verified.json`, that the old side was checked; the audit and the gate replay it) with `verify.py --cmd` wrapping `capture_py.py`, and `old.jsonl` is that exact command's output. Both capture commands run Python with `-E -B` (no `PYTHONPATH`, no bytecode), and the new one with `env -u CHECKPOINTS_PERTURB`, so the audit's and the gate's replays run the same way. Keep the worktree until the sweep is recorded (`audit.py` and the gate rerun the stamp in it), then remove it with the `git worktree remove` line the script prints. When a step fails, the script removes the worktree and exits `2`, and `<work>` keeps its partial output: commit any fix and rerun with a new `--work` folder (or delete the old one first). On Ctrl-C it does the same and exits `130`.
- **Inputs:** `run/inputs.jsonl` is `generator/generate.py --tier valid -n 200 --seed <seed>` on the samples, traced on the old code. `directed/inputs.jsonl` is a copy of `sweep_probes`, or 12 generated rows with a second seed and ids starting `probe-`. The same seed gives the same inputs.
- **Folders:** `run/`, `directed/`, and `isolated/` (built from `run/` as in "Isolated-stage sweep (`isolated/`) and directed probes (`directed/`)") unless the contract sets `"isolation": "none"`. Each gets old and new captures, `join.py`, `fingerprint.py --json --provenance`, and a `groups.json` skeleton: one entry per key with no `intended`, and each warning the audit checks (`PROPORTIONAL`, `SHIFTED`, `UNIVERSAL`, `STUCK`, `SPLIT`, `MERGE`) with `"decision": null` and `"reason": null`.
- **Briefs:** when `run/` has groups, `<work>/briefs/` holds one `.md` per `run/` key (named from the key; a name longer than 80 characters, or one matching an earlier name ignoring case, keeps 69 characters plus a hash): stage, old-code target, field, kind, the shortest example's old and new values, and the member ids. `<work>/WORKERS.md`, written whenever any folder has groups, batches those briefs by stage and field, one worker (one subagent or person fixing one batch) per likely bug, and names the folders whose groups `run/` did not see.
- **Exit and last line:** `0` with no groups. `1` means the sweep worked and found changes; decide every group and warning, then record. `2` is a refusal or a failed step. The last line of output is `gate record sweep --dir <work> --new-cmd '...' --base <base>`, the command that records the sweep with full-send's merge gate from tstack (`skills/full-send/scripts/gate`); run it from the checkout. The line before it says where the gate is: `$TSTACK_GATE`, or the full-send skill linked under `~/.claude/skills`, `~/.codex/skills` or `~/.agents/skills`. If the gate refuses, fix what it names and sweep again. To check the hand-back by itself, run `python3 <this skill's folder>/audit.py --handback <work>`. Before recording, decide every group and every warning in each folder's `groups.json`: the gate refuses a group not marked intended, and `audit.py --handback` (which the gate runs) a warning without a decision:
  - **Group:** add `"intended": true` and a `"reason"` saying why the output changed, or fix the code and sweep again: commit the fix, remove the old worktree the script printed (`git worktree remove <path>`), and use a new `--work` folder. Merging keys into one entry is fine; every key stays in exactly one entry.
  - **Warning:** set `"decision"` to `"accept"` or `"reject"` and give a `"reason"`. An `"accept"` must show by script, on every affected input, that the stated cause explains the whole difference, and add `"checked_inputs"` (at least the total count of its keys) and `"unexplained_ids"` (a list, which may be empty; any ids in it go in their own group), as in the "`groups.json` format (AI-reads-the-groups output)" section of [fingerprint](../fingerprint/SKILL.md); its "Grouping-health warnings" section explains each warning type.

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
  - `view` (optional): plain-data representation to compare instead of raw internal objects (`".method"` or dotted function path for `capture_py.py`; for non-Python recorders, any non-empty descriptive label in the contract while the harness's `{ view }` / `view:` callback performs the conversion and stamps `"view": true` in the capture JSONL).
  - `ignore` (optional): field paths to drop after serialization (dot-separated segments, `*` for any dict key, `[]` for list items, e.g. `"items[].timestamp"`, `"*.secret"`).
- `ignore` (optional, top level): paths dropped at every checkpoint before per-checkpoint `ignore`. Use it for noise that rides along with an object from stage to stage (ids, caches, timestamps), **noting that a top-level `ignore` disables isolated-stage feeding for every stage** (prefer per-stage `ignore` where you want later stages isolated).
- `serialize`: optional `{"max_depth": N}` (default `6`).
- `sweep_paths` (optional, top level): repo paths the contract covers; full-send's gate reads it to require a regression sweep only when one changes. The checkpoint tools ignore it.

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

Read the old pipeline, identify its stage boundaries, and write `run/checkpoints.json` by hand with a one-line `why` for each stage. Outside Python there is no automatic proposer or `TOO COARSE` line-coverage measure, so judge by reading the stages that the pipeline has at least two real boundaries (not a monolith) and no single stage hides most of the logic.

Write an **old harness** for `verify.py --cmd` and `run/old.jsonl`. There are two ways to build it:
- **Inline instrumentation**: wrap each stage call inside the old code's real entry point with `stage(name, () => ...)` (`record.ts`), `try rec.stage(name) { ... }` (`record.swift`), or `rec.stage(name) { ... }` (`record.kt`), which records any thrown error on that stage and rethrows (so the outer `catch` only records `"__entry__"` when `!hasError()`). Compare the instrumented entry's outcome against the shipped CLI/entry in `confirmEntry(matches)` when one exists; if the entry point itself is what was instrumented with no separate uninstrumented entry, `confirmEntry(true)` records that the real entry ran directly (just as `capture_py.py` does) and the shipped-tool check below provides the independent check.
- **Stage-wrapper harness**: call the old code's internal stage functions in sequence via `stage()` / `checkpoint()`, and compare the final outcome type and full value or error text against the real, uninstrumented entry point via `confirmEntry(matches)` (never a constant) so harness wiring cannot drift.

In both cases, forward `checkpoint()` / `stage()`'s return value into downstream stages so `verify.py --cmd` can apply live perturbations, and make sure harness glue between stages tolerates a perturbed value (e.g. a dropped key on an object -> optional chaining / default) so `verify.py --cmd` does not abort with `--cmd failed`. For a stage recorded through a `view`, pass `{ view: toView }` (`record.ts`), `view: toView` (`record.swift`), or `view = toView` (`record.kt`) so the real value is still forwarded downstream while the view is recorded (with `"view": true` in the capture) and stamped `perturbation: "recorded"`. Note that Kotlin `data class` (and custom class) values serialize with `"__type__"`, receive recorded-only perturbation, and cannot be fed in isolated sweeps unless converted to plain maps/lists.

## 2. Verify the contract (`verify.py`)

Run `verify.py` on the same `run/inputs.jsonl` you will capture (`audit.py` fails if the verify stamp's `inputs_sha` differs from the captures').

### Any language (`--cmd`)

```sh
python3 <this skill's folder>/verify.py run/checkpoints.json run/inputs.jsonl \
  --cmd 'node old_harness.ts {contract} {inputs} {out}'
```

`verify.py` substitutes `{contract}`, `{inputs}`, `{out}` (and sets `CHECKPOINTS_CONTRACT`, `CHECKPOINTS_INPUTS`, `CHECKPOINTS_OUT`, and `CHECKPOINTS_PERTURB` in the environment). It runs the command twice to check determinism, then once per checkpoint with `CHECKPOINTS_PERTURB=<name>` through the recorder's perturbation hook. During perturbed runs, `entry_check` disagreements are expected (the staged path was perturbed while the uninstrumented entry was not) and are ignored by `verify.py`. The stamp records `cmd`, `cmd_cwd`, `cmd_tool` (the recorder's `tool` from its clean sidecar), and each checkpoint's `perturbation` (`live` or `recorded`).

Capture `run/old.jsonl` by running that **exact same `--cmd`** from `cmd_cwd` with `{contract}` = `run/checkpoints.json`, `{inputs}` = `run/inputs.jsonl`, `{out}` = `run/old.jsonl`, and `CHECKPOINTS_PERTURB` unset (prefer CLI args over reading only `CHECKPOINTS_*` env vars so manual runs work without extra env setup): `audit.py` reruns `verify.py --cmd` from `cmd_cwd` and fails if its clean capture's SHA-256 does not match `run/old.jsonl`. Keep any compiled old-harness binary (e.g. Swift) in place until `audit.py` finishes.

### Python old side (`--path`)

```sh
python3 <this skill's folder>/verify.py run/checkpoints.json run/inputs.jsonl --path src
```

Runs the same three checks via Python monkeypatching (live perturbation for plain return checkpoints, recorded-only perturbation for `capture: "arg:..."`, `view`, or `ignore`).

### What `verify.py` checks and stamps (all languages)

1. **Non-empty `why`**: `MISSING WHY` if empty or missing.
2. **Self-vs-self**: `NONDETERMINISTIC` (with the first differing field) if two runs differ.
3. **Planted change**: `OK` (first diff is this checkpoint), `NOT LOCALIZED` (first diff appeared at another checkpoint, e.g. a later stage leaked into an earlier stage through shared state on a later input), or `INVISIBLE` (no difference on any input: also catches a recorder that ignores `CHECKPOINTS_PERTURB`).

`verify.py` prints and stamps `perturbation` (`live` or `recorded`) for each checkpoint (see [FORMAT.md](FORMAT.md)):
- **`live`**: `OK` means `localized (live)`: the checkpoint is deterministic, visible, and the planted change appeared first at this stage while downstream stages saw it. (If a harness ignores `checkpoint()`'s return value, the recorder still reports `live`; always forward the return value and verify downstream values change when perturbed.)
- **`recorded`**: `OK` means `visible & deterministic (recorded-only)`: the recorder fell back to perturbing the serialized value (e.g. class/struct instances, `view` callbacks, `ignore`-masked live changes, or Python `capture: "arg:..."`/`view`/`ignore`). A `recorded` `OK` is acceptable for hand-back, but list those recorded-only stages in the hand-back so the reviewer knows localization was not proved for them.

`verify.py` always writes `<contract>.verified.json` and exits `0` only if every checkpoint is `OK`.

## 3. Capture both sides (language adapters)

All recorders obey [FORMAT.md](FORMAT.md): compact canonical JSONL with code-point key sorting, repeated calls numbered `name#1`/`name#2`, errors formatted as `<Type>: <message>`, `CHECKPOINTS_PERTURB` support, and `<out>.meta.json` sidecars. Errors match across sides only when the error strings are identical, so the new side must emit the **old side's** error type names (whatever language the old side is written in). Capture **after** `verify.py` so `verify_stamp_sha` is populated automatically (`audit.py` accepts `verify_stamp_sha: null` when a recorder ran before a stamp existed, e.g. during `verify.py --cmd`, and always checks `verify_stamp` and reruns `verify.py` independently).

### Entry checks and shipped-tool comparison

- **Entry check (`confirmEntry`)**: on any stage-wrapper harness (new side or old side), `confirmEntry(matches)` must compare the outcome type and the full value or error text against the real uninstrumented entry point, never a constant. When an input fails before the entry point is reached (a decoder error, say), run the shipped entry point on that input and confirm it fails the same way. (Only an inline-instrumented entry with no separate uninstrumented entry, or `capture_py.py`, runs the real entry directly.)
- **Shipped-tool check**: on both `run/` and `directed/`, also run the new program the way it ships (its CLI or service entry, not only an internal library function) on every swept input and compare its output with the old program's (if the old side is a library with no CLI, compare against the old library's uninstrumented public entry point), error text untrimmed. A crash partway through a batch hides every later input, so rerun the rest one at a time. Report `matched`, `differed`, and `crashed` counts in the hand-back; a difference only the shipped tool shows is a bug like any other. Note: `audit.py` does not check the shipped-tool counts; include them in the hand-back.

### Python (`capture_py.py`)

```sh
python3 <this skill's folder>/capture_py.py run/checkpoints.json run/inputs.jsonl --path src -o run/old.jsonl
```

**`--forbid-root DIR`**: catches accidental leakage of the PR's code into the old side. The capture exits `2`, naming the file and writing no output, if code it uses comes from inside `DIR`. It checks after Python's startup (so `.pth` effects count) and again before writing: every `sys.path` entry; every `sys.meta_path` finder and `sys.path_hooks` entry, by the file that defines it (which catches editable-install finders); and every loaded module, by `__file__`, `__spec__.origin` and the code file of its module-level functions and class methods. Containment is decided by filesystem identity (device and inode of each resolved ancestor), so symlinks, `/tmp` and `/private/tmp`, and case aliases on a case-insensitive volume all count. Only the capture tools' own files (`capture_py.py`, `common.py`, `generator/*.py`) and the folders they put on `sys.path` are exempt; a virtualenv inside `DIR` is refused, so keep it outside the checkout. Limits: it does not see code run with `exec` from a string, files opened with `os.open` and `dir_fd`, subprocesses the code starts, native code, or data files the code reads. `generator/generate.py` takes the same option. For an old-side capture, pass the PR head checkout (`sweep.py` does).

Refuses to run without a passing `<contract>.verified.json` matching the contract hash (unless `--unverified`, which `audit.py` rejects). Records `entry_check` and line/branch `coverage` (`audit.py` independently measures and verifies coverage for `verify.py --path` runs; every `--cmd` old side, including one running `capture_py`, is disclosed as command-reported or not recorded). Works for a Python new side as well by pointing `--path` at the new source. To stamp a Python old side with `verify.py --cmd`, wrap this same command (`--path` and `-o {out}` included); no earlier stamp is needed, since `capture_py.py` sees `CHECKPOINTS_CONTRACT`, `CHECKPOINTS_INPUTS` and `CHECKPOINTS_OUT` naming its own files. Stages are perturbed as under `--path`: plain return stages `live`; stages with `capture: "arg:..."`, `view` or `ignore`, and non-finite floats, `recorded`. Monkeypatches module/class attributes and package-level imports (`from mod import fn`); closures and C extensions cannot be patched.

### TypeScript (`record.ts`)

Copy `record.ts` next to your harness (or import it by path; relative paths resolve from `cmd_cwd`). Use the pinned Node from `starters/typescript/template/tools.toml` in your cache folder (works directly with unflagged native type stripping on Node >= 23.6 or >= 22.18; Node 22.6 to 22.17 need `--experimental-strip-types`; note type stripping rejects TS `enum`, `namespace`, and parameter properties; in a compiled TS project enable `allowImportingTsExtensions` or bundle; Node >= 21 provides `JSON.rawJSON` for exact digits past `2^53`; b-stack pins Node 26 in `starters/typescript/template/tools.toml`) or Bun with no dependencies. Past `2^53`, TypeScript writes integral values as integer digits; if the old side holds floats there, compare through a `view` that formats numbers identically on both sides (e.g. an integer string via `int(x)` / `BigInt(x)` when integral, and for sets also a shared ordering):

```ts
import * as fs from "node:fs";
import { begin, checkpoint, confirmEntry, end, errorText, finish, hasError, setContract, setInputs, setOutput, stage } from "./record.ts";

class BadInput extends Error {} // name error classes after the old side's error types
const parseRecord = (r: { hours: number; rate: number }) => {
  if (r.hours < 0) throw new BadInput("negative hours");
  return { hours: r.hours, rate: r.rate };
};
const computeTotals = (p: { hours?: number; rate?: number }) => ({ pay: (p.hours ?? 0) * (p.rate ?? 0) });
const runPayroll = (r: { hours: number; rate: number }) => computeTotals(parseRecord(r));
const matchesEntry = (payload: { hours: number; rate: number }, staged: unknown, stagedErr: string | null) => {
  try { const expected = runPayroll(payload); return stagedErr === null && JSON.stringify(staged) === JSON.stringify(expected); }
  catch (err) { return stagedErr === errorText(err); }
};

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
  try {
    const parsed = stage("parse", () => parseRecord(payload));
    staged = stage("totals", () => computeTotals(parsed));
  } catch (err) {
    stagedErr = errorText(err);
    if (!hasError()) checkpoint("__entry__", null, stagedErr); // only if thrown outside any stage
  }
  // Always call confirmEntry() (on non-isolated runs) and end(), even after an error:
  confirmEntry(matchesEntry(payload, staged, stagedErr));
  end();
}
finish();
```

Call `confirmEntry(matches)` once per input (`audit.py` fails if `checked !== records` or any input disagrees), and always call `end()` even when a stage throws. `setContract` loads `serialize.max_depth` and `ignore` paths automatically; `checkpoint()` / `stage()` apply `CHECKPOINTS_PERTURB` live for JSON-like values (returning the perturbed value to forward downstream) and fall back to recorded-value perturbation for other types or `{ view }` callbacks, reporting `perturb_mode` in `.meta.json`.

### Swift (`record.swift`)

Compile `record.swift` alongside your Swift harness (uses only `Foundation` and `CryptoKit`). With multi-file `swiftc`, put top-level entry code inside an `@main` struct (as below) or name the harness file `main.swift`. Put build output and `-module-cache-path` under your configured `cache_dir` (never the internal drive), or build via a SwiftPM target with `.build` linked into `cache_dir`, and keep the binary in place until `audit.py` finishes. When your old Swift program has its own `Decodable` decoder, hand the raw JSON line bytes to that decoder rather than `JSONSerialization` (whose `NSNumber` can blur `Bool` `true` and `Int` `1`). For Swift errors, `errorText(_:)` reads a `message: String` property, `LocalizedError.errorDescription`, `CustomStringConvertible`, or for plain Swift `enum` errors uses `String(describing:)` (case name + payload, e.g. `ParseError: badQty(-1)`, which the new side must reproduce verbatim); use `errorText(type:message:)` directly for custom formatting:

```sh
swiftc -module-cache-path <cache>/module-cache record.swift old_harness.swift -o <cache>/old-harness
```

```swift
import Foundation

struct BadInput: Error { let message: String } // name error types after the old side's error types
struct RowEnvelope: Decodable { let id: String }
struct PayrollInput: Decodable { let hours: Int; let rate: Int }
struct InputRow: Decodable { let id: String; let record: PayrollInput }

func parseRecord(_ r: PayrollInput) throws -> [String: Int] {
    if r.hours < 0 { throw BadInput(message: "negative hours") }
    return ["hours": r.hours, "rate": r.rate]
}
func computeTotals(_ p: [String: Int]) -> [String: Int] {
    return ["pay": (p["hours"] ?? 0) * (p["rate"] ?? 0)]
}
func runPayroll(_ r: PayrollInput) throws -> [String: Int] {
    return computeTotals(try parseRecord(r))
}
func matchesEntry(_ lineData: Data, _ decoder: JSONDecoder, _ staged: [String: Int]?, _ stagedErr: String?) -> Bool {
    do {
        let expected = try runPayroll(try decoder.decode(InputRow.self, from: lineData).record)
        return stagedErr == nil && staged == expected
    } catch { return stagedErr == errorText(error) }
}

@main
struct OldHarness {
    static func main() throws {
        let args = CommandLine.arguments
        let (contractPath, inputsPath, outPath) = (args[1], args[2], args[3])
        let decoder = JSONDecoder()

        let rec = CheckpointRecorder.shared
        _ = try rec.setContract(contractPath)
        _ = try rec.setInputs(inputsPath)
        try rec.setOutput(outPath)

        for line in try String(contentsOfFile: inputsPath, encoding: .utf8).split(separator: "\n", omittingEmptySubsequences: true) {
            let lineData = Data(line.utf8)
            let env = try decoder.decode(RowEnvelope.self, from: lineData)
            rec.begin(env.id)
            var staged: [String: Int]? = nil
            var stagedErr: String? = nil
            do {
                let row = try decoder.decode(InputRow.self, from: lineData)
                let parsed = try rec.stage("parse") { try parseRecord(row.record) }
                staged = rec.stage("totals") { computeTotals(parsed) }
            } catch {
                stagedErr = errorText(error)
                if !rec.hasError { rec.checkpoint("__entry__", nil, error: stagedErr) }
            }
            // Always call confirmEntry() (on non-isolated runs) and end(), even after an error:
            rec.confirmEntry(matchesEntry(lineData, decoder, staged, stagedErr))
            _ = try rec.end()
        }
        try rec.finish()
    }
}
```

### Kotlin (`record.kt`)

Compile `record.kt` alongside your Kotlin harness with the pinned `kotlinc` and JDK via `kotlin_tools.py` (never `brew install kotlin` or a system JDK; `kotlin_tools.py` downloads and verifies tools into your configured `cache_dir` and stops if no cache folder is configured). `record.kt` has no external dependencies (only Kotlin stdlib + JDK). `stage` is typed (`inline reified`), so one-entry `mapOf`/`listOf` results perturb live. If the compiler says `cannot use 'Nothing' as reified type parameter`, the block always throws: call `stageAny` instead. Also use `stageAny` from `fun <T>` wrappers (and `checkpointAny` for erased-generic `checkpoint` calls). There, and from Java (`checkpoint(name, value)` / `stage(name, () -> ...)`), a one-entry `mapOf`/`listOf` or `Map.of` gets `perturbation: recorded`, so return a `LinkedHashMap`/`ArrayList` where leaks matter. When your old Kotlin program has its own decoder (such as `kotlinx.serialization` or Jackson), hand the raw JSON line directly to that decoder; the built-in `parseJson` / `parseJsonFile` and strict `asInt()` (which throws on out-of-range or non-integral numbers) are for standalone harnesses like the example below. Put the output jar under `<cache>` and keep it in place until `audit.py` finishes. Resolve `JAVA` to an explicit path before stamping `verify.py --cmd`, and ensure the stamped command is rerunnable from `cmd_cwd`. `errorText(Throwable)` formats `<SimpleClassName>: <trimmed message>` (or `<SimpleClassName>` when blank); use `errorText(typeName, message)` for custom formatting. A port (e.g. TypeScript) must reproduce Kotlin's exact exception class names and messages, such as `IllegalArgumentException` from `require`, `IllegalStateException` from `check`/`error`, `NullPointerException` from `!!`, and `NumberFormatException: For input string: "x"`:

```sh
JAVA="$(python3 <this skill's folder>/kotlin_tools.py java)"
JAVA_HOME="$(python3 <this skill's folder>/kotlin_tools.py jdk)" \
  "$(python3 <this skill's folder>/kotlin_tools.py kotlinc)" \
  <this skill's folder>/record.kt old_harness.kt -include-runtime -d <cache>/old-harness.jar
python3 <this skill's folder>/verify.py run/checkpoints.json run/inputs.jsonl \
  --cmd "$JAVA -jar <cache>/old-harness.jar {contract} {inputs} {out}"
"$JAVA" -jar <cache>/old-harness.jar run/checkpoints.json run/inputs.jsonl run/old.jsonl
```

```kotlin
import java.io.File

class BadInput(message: String) : Exception(message) // name error classes after the old side's error types

fun parseRecord(r: Map<String, JsonValue>): Map<String, Int> {
    val hours = (r["hours"] ?: throw BadInput("missing hours")).asInt()
    val rate = (r["rate"] ?: throw BadInput("missing rate")).asInt()
    if (hours < 0) throw BadInput("negative hours")
    return mapOf("hours" to hours, "rate" to rate)
}
fun computeTotals(p: Map<String, Int>): Map<String, Int> =
    mapOf("pay" to ((p["hours"] ?: 0) * (p["rate"] ?: 0)))
fun runPayroll(r: Map<String, JsonValue>): Map<String, Int> = computeTotals(parseRecord(r))
fun decodePayload(item: Map<String, JsonValue>, inputField: String): Map<String, JsonValue> =
    (item[inputField] ?: throw BadInput("missing $inputField")).asObject()
fun matchesEntry(item: Map<String, JsonValue>, inputField: String, staged: Map<String, Int>?, stagedErr: String?): Boolean =
    try {
        val expected = runPayroll(decodePayload(item, inputField))
        stagedErr == null && staged == expected
    } catch (e: Throwable) {
        stagedErr == errorText(e)
    }

fun main(args: Array<String>) {
    val (contractPath, inputsPath, outPath) = listOf(args[0], args[1], args[2])
    val contractObj = parseJsonFile(contractPath).asObject()
    val inputField = contractObj["input"]!!.asString()

    val rec = CheckpointRecorder.shared
    rec.setContract(contractPath)
    rec.setInputs(inputsPath)
    rec.setOutput(outPath)

    for (line in File(inputsPath).readLines().filter { it.isNotBlank() }) {
        val item = parseJson(line).asObject()
        rec.begin(item["id"]!!.asString())
        var staged: Map<String, Int>? = null
        var stagedErr: String? = null
        try {
            val payload = decodePayload(item, inputField)
            val parsed = rec.stage("parse") { parseRecord(payload) }
            staged = rec.stage("totals") { computeTotals(parsed) }
        } catch (e: Throwable) {
            stagedErr = errorText(e)
            if (!rec.hasError) rec.checkpoint("__entry__", null, error = stagedErr)
        }
        // Always call confirmEntry() (on non-isolated runs) and end(), even after an error:
        rec.confirmEntry(matchesEntry(item, inputField, staged, stagedErr))
        rec.end()
    }
    rec.finish()
}
```

### Coverage on non-Python old sides

Only `verify.py --path` runs count as independently measured by `audit.py`. For every `--cmd` old side (including any non-Python old side, and even a `--cmd` that runs `capture_py`), leave `coverage` out of `run/old.jsonl.meta.json` and report the numbers in the hand-back; `audit.py` passes without any flag; it discloses the gap. Include `coverage` in `{out}.meta.json` only if the stamped `--cmd` itself measures and writes it on every run (when present, `audit.py` checks its shape and reproducibility against the rerun). **Never paste coverage into the sidecar by hand**: the rerun has none and the audit fails. Either way, `audit.py` emits `NOTE old_coverage`, prints a disclosure on the `AUDIT PASS` line (`AUDIT PASS (old-side coverage not recorded: <tool> on <sweeps>; see the hand-back)` or `AUDIT PASS (old-side coverage reported by the command, not independently measured: <tool> on <sweeps>)`), and records `coverage_unaudited` in `--json`. Measure coverage on the `run/` sweep and report it in your hand-back using the old language's toolchain; reviewers read the stamped `cmd` and `cmd_cwd` in `run/checkpoints.json.verified.json`:
- **TypeScript / Node**: run the coverage pass under the pinned Node from `starters/typescript/template/tools.toml` in your cache folder (even when the stamped `--cmd` uses Bun, because Bun writes no V8 coverage) into a scratch output path such as `cov/old.jsonl` so you do not overwrite the audited `run/old.jsonl` (do not install global tools like `c8`), then convert the raw V8 JSON into `{lines_hit, lines_total, branches_hit, branches_total, uncovered}` with `coverage_v8.py` (which exits `2` if `--include` matches no files):
  ```sh
  mkdir -p cov
  NODE_V8_COVERAGE=v8_cov <pinned-node> old_harness.ts run/checkpoints.json run/inputs.jsonl cov/old.jsonl
  python3 <this skill's folder>/coverage_v8.py v8_cov --include src
  ```
- **Swift**: build a **separate** profiling binary (`<cache>/old-harness-cov`, leaving `<cache>/old-harness` untouched for `audit.py`) with `-profile-generate -fcoverage-mapping`, run it on `run/` with `LLVM_PROFILE_FILE=<cache>/cov.profraw`, merge with `xcrun llvm-profdata merge -sparse <cache>/cov.profraw -o <cache>/cov.profdata`, and report with `xcrun llvm-cov report <cache>/old-harness-cov -instr-profile=<cache>/cov.profdata` and `xcrun llvm-cov show` (or `swift test --enable-code-coverage`).
- **Kotlin**: for Gradle projects (with `GRADLE_USER_HOME` and build dirs under `<cache>`), use Kover (`koverXmlReport` / `koverLog`) or JaCoCo (`jacocoTestReport`) to extract line and branch counts (`LINE` / `BRANCH` counters in the XML report). For standalone `kotlinc` harnesses, fetch the pinned JaCoCo tools with `kotlin_tools.py jacoco`, attach the agent with `append=false` when running into a scratch output path (`cov/old.jsonl`, never over `run/old.jsonl`), populate `<cache>/old-classes` with ONLY the old library's own classes (compile the old sources alone with `kotlinc ... -d <cache>/old-classes`, or unzip only the old library classes from the jar, never `kotlin/**` or `CheckpointRecorder*`), set `--sourcefiles` to the source root matching the package layout, and summarize `cov.xml` with `coverage_jacoco.py`:
  ```sh
  mkdir -p cov
  JAVA="$(python3 <this skill's folder>/kotlin_tools.py java)"
  JACOCO="$(python3 <this skill's folder>/kotlin_tools.py jacoco)"
  "$JAVA" -javaagent:"$JACOCO/jacocoagent.jar=destfile=<cache>/cov.exec,append=false" \
    -jar <cache>/old-harness.jar run/checkpoints.json run/inputs.jsonl cov/old.jsonl
  "$JAVA" -jar "$JACOCO/jacococli.jar" report <cache>/cov.exec \
    --classfiles <cache>/old-classes --sourcefiles src --xml <cache>/cov.xml
  python3 <this skill's folder>/coverage_jacoco.py <cache>/cov.xml
  ```
- **Other languages**: e.g. `cargo llvm-cov` for Rust.

### Adding another language

Implement the format, serialization rules, `CHECKPOINTS_PERTURB` hook, and `.meta.json` sidecar in [FORMAT.md](FORMAT.md), then write a conformance driver matching section 6 of [FORMAT.md](FORMAT.md) and run:

```sh
python3 <this skill's folder>/conformance/check_conformance.py --cmd '<your driver> {contract} {inputs} {out}'
```

For any non-Python old side, measure coverage on `run/` with your language's tool and report it in your hand-back; `audit.py` discloses on the `AUDIT PASS` line that `--cmd` old-side coverage was not independently measured.

## 4. Isolated-stage sweep (`isolated/`) and directed probes (`directed/`)

### Isolated-stage sweep (unmasking)

Copy `run/checkpoints.json`, `run/checkpoints.json.verified.json`, `run/inputs.jsonl`, `run/old.jsonl`, and `run/old.jsonl.meta.json` into `isolated/`. Feed each new-side stage the old side's previous-stage value only when all conditions in section 7 of [FORMAT.md](FORMAT.md) ("Feeding a stage from `old.jsonl`") hold; otherwise call the stage with the arguments it would normally get in the new run (not the previous checkpoint's value) and mark the checkpoint `isolated: false` with a reason. If an earlier new-side stage throws during the isolated sweep, catch the error, record it on that stage, and continue running later stages that can be fed from `old.jsonl` so an early new-side error does not hide later stages. A once-recorded stage is named `name` (never `name#1`); only repeated stages are numbered `name#1`, `name#2`, ... Pass that recorded name to `oldCap.get()`, and decode plain JSON back into typed structs/objects where the stage expects them:

- **Python (`capture_py.py`)**: pass `--isolated-from isolated/old.jsonl`. Records `input_sha` on every event (SHA-256 of canonical JSON of the serialized replaceable argument, `null` when none), `isolated: true` / `isolated: false` per checkpoint in the JSONL, `isolated_from_sha`, and `not_isolated`. Refuses to feed a stage occurrence (`isolated: false`) when glue changed the previous stage's output on either the old side (`old_cp.input_sha != sha256(canonical_json(prev_cp.value))`) or the new side, or when an old capture has `depth` without `input_sha` (recapture `old.jsonl` with the current `capture_py.py` and rerun `verify.py`, or compare the stage in `run/` or `directed/`). `audit.py` recomputes the old-side glue check on every `isolated: true` event when `old.jsonl` carries `input_sha`, and emits a `NOTE` when `old.jsonl` has no `input_sha` and stages were fed.
- **TypeScript (`record.ts`)**: call `setContract("isolated/checkpoints.json")`, `setIsolatedFrom("isolated/old.jsonl")`, and `const oldCap = loadOldCapture("isolated/old.jsonl")`. `oldCap.get(id, prevStageName)` enforces the value-eligibility checks in section 7 of [FORMAT.md](FORMAT.md) (harnesses must still avoid feeding across glue) and returns `{ ok: true, value }` or `{ ok: false, reason }`. Pass `{ isolated: true }` to `checkpoint()`/`stage()` when fed from `oldCap`, and `{ isolated: false, isolatedReason }` when not (including the first stage, `"no earlier checkpoint"`).
- **Swift (`record.swift`)**: call `try rec.setContract("isolated/checkpoints.json")`, `try rec.setIsolatedFrom("isolated/old.jsonl")`, and `let oldCap = try loadOldCapture("isolated/old.jsonl")`. `oldCap.get(id, prevStageName)` enforces the value-eligibility checks in section 7 of [FORMAT.md](FORMAT.md) (harnesses must still avoid feeding across glue) and returns `(value: Any?, reason: String?)` (`(nil, nil)` when the old value is JSON `null`, and `(nil, reason)` when blocked). Pass `isolated: true` when fed from `oldCap`, or `isolated: false, isolatedReason: reason` when not (including the first stage).
- **Kotlin (`record.kt`)**: call `rec.setContract("isolated/checkpoints.json")`, `rec.setIsolatedFrom("isolated/old.jsonl")`, and `val oldCap = loadOldCapture("isolated/old.jsonl", "isolated/checkpoints.json")` (or call `rec.setContract(...)` before `loadOldCapture(oldPath)`). `oldCap.get(id, prevStageName)` enforces the value-eligibility checks in section 7 of [FORMAT.md](FORMAT.md) (harnesses must still avoid feeding across glue) and returns `OldStageLookup(ok, value, reason)` where `value` holds plain Kotlin runtime types: `Long` for JSON integers (or `BigInteger` past `Long`), `Double`, `String`, `Boolean`, `List<Any?>`, `Map<String, Any?>`, or `null`. Convert numeric fields explicitly; an unchecked `value as Map<String, Int>` throws `ClassCastException` when values are `Long` and shows up as a fake bug group. Pass `isolated = true` when fed from `oldCap`, or `isolated = false, isolatedReason = reason` when not (including the first stage):

```kotlin
import java.io.File

class BadInput(message: String) : Exception(message)

fun main(args: Array<String>) {
    val (contractPath, inputsPath, oldPath, outPath) = listOf(args[0], args[1], args[2], args[3])
    val rec = CheckpointRecorder.shared
    rec.setContract(contractPath)
    rec.setInputs(inputsPath)
    rec.setIsolatedFrom(oldPath)
    rec.setOutput(outPath)
    val oldCap = loadOldCapture(oldPath, contractPath)

    for (line in File(inputsPath).readLines().filter { it.isNotBlank() }) {
        val item = parseJson(line).asObject()
        val id = item["id"]!!.asString()
        val payload = item["record"]!!.asObject()
        rec.begin(id)
        var parsed: Map<String, Int>? = null
        try {
            val h = payload["hours"]!!.asInt()
            val r = payload["rate"]!!.asInt()
            if (h < 0) throw BadInput("negative hours")
            parsed = rec.checkpoint("parse", mapOf("hours" to h, "rate" to r), isolated = false, isolatedReason = "no earlier checkpoint")
        } catch (e: Throwable) {
            rec.checkpoint("parse", null, error = errorText(e), isolated = false, isolatedReason = "no earlier checkpoint")
        }
        val fed = oldCap.get(id, "parse")
        val totalsInput = if (fed.ok) {
            val m = fed.value as Map<*, *>
            mapOf("hours" to (m["hours"] as Number).toInt(), "rate" to (m["rate"] as Number).toInt())
        } else {
            parsed
        }
        if (totalsInput != null) {
            val pay = (totalsInput["hours"] ?: 0) * (totalsInput["rate"] ?: 0)
            rec.checkpoint("totals", mapOf("pay" to pay), isolated = fed.ok, isolatedReason = if (fed.ok) null else fed.reason)
        }
        rec.end()
    }
    rec.finish()
}
```

Join `isolated/` with `join.py --split-stages` so each stage present on both sides becomes its own record (`<id>@<stage>`) and is evaluated independently (even if an earlier stage errored on the new side; any stage absent on one side is skipped and reported as uncompared on stderr, never compared as `null`). `audit.py isolated --main run` checks it against `run/`, requires `isolated: true`, `isolated_from_sha` (every recorder must record which old capture fed it; `setIsolated(true)` alone fails the audit), and `--split-stages`. `audit.py --handback .` derives unisolated stages and its `NOTE not_isolated` summary strictly from explicit `isolated: true` markers in the hash-checked JSONL (absent or `false` markers count as unisolated; editing the sidecar has no effect) and fails if any unisolated later stage was never compared on the same input in `run/` or `directed/`.

`capture_py.py --isolated-from` refuses, with exit code 2 and no output, when the old capture has any event at `depth > 0` or any event has no `depth`, or a record marked `"nested": true`, and stops the same way the moment the new code calls a checkpointed stage inside another before any stage was fed in that input. If a stage had already been fed, it warns and writes that input as markers (`"feeding changed control flow"`, no values) instead, and those stages must be compared in `run/` or `directed/`. When stages nest, set `"isolation": "none"` in `checkpoints.json` in `run/` and `directed/` (this changes the contract hash, so run `verify.py` and the captures again) and leave out `isolated/`. `audit.py --handback .` then checks that `run/` really nests (it fails on a flat contract with the field, and on a nested one without it), that `isolated/` is absent, that `directed/` uses the same contract as `run/`, and that every stage is compared in `directed/`. Each directed input counts for its stages in the old capture's return order (the order in which stages finish, which is the order their events are recorded, so inner stages come before the outer stage that calls them), up to and including the first stage `fingerprint.py` counts as failing, and only where both sides recorded a real event for the stage (`join.py` fills a missing side with `null`, which never counts). So an outer stage counts only on inputs where every inner stage agrees. Each group key in `directed/fingerprint.json` starts with an input's first failing stage, so add inputs where the stages before a missing one agree. It prints `NA isolated` and adds `"isolated": "NA"` to `--json` output. `record.ts`, `record.swift` and `record.kt` do not write `depth`, so an old side they captured cannot show whether its stages nest: `capture_py.py --isolated-from` refuses it, and `audit.py --handback .` treats the isolated sweep as unavailable when `run/old.jsonl` has no `depth` and its `--cmd` old side reports one of those tools, requiring no `isolated/` and every stage compared in `directed/` (reported as `NA isolated`, with that reason). Because the tool name is self-reported, that grant is disclosed on the `AUDIT PASS` line (`isolation not applicable: old side from record.ts writes no depth`) and in `--json`, where every `"isolated": "NA"` comes with `"isolated_na_reason"`: `"nested"` (the contract sets `"isolation": "none"` and `run/` shows nesting; `"isolated_na_tool"` is `null`) or `"no_depth"` (with `"isolated_na_tool"` naming `record.ts`, `record.swift` or `record.kt`). A depth-less `run/old.jsonl` from `capture_py.py` or a custom recorder fails: that recorder must write `depth` (`0` on a flat contract). No `"isolation"` field is needed in that case. The TypeScript, Swift and Kotlin isolated sweeps below (a new side in those languages) therefore need an old side captured by `capture_py.py`; with an old side from those recorders, skip `isolated/`. Here a stage is *fed* when its replaceable argument is replaced by the previous stage's old value, and a *marker* is an event with no value that stands in for one whose run could not be trusted. Glue between stages does not exit 2 or emit markers; it marks only the affected stage occurrence `isolated: false`, leaving unglued stages isolated.

### Directed input-handling probes (`directed/`)

Read the old code's input-handling rules (type conversions, missing keys, string normalization, numeric limits, error messages) and build a distinct `directed/inputs.jsonl` probing triggers, controls on each side, and representation limits (integers past `2^53`, characters above `U+FFFF`, empty and very long strings). Note: a TypeScript harness's `JSON.parse` rounds JSON integers past `2^53` to the nearest IEEE-754 double, so keep that in mind when probing big integers. Copy `run/checkpoints.json` into `directed/` and run the same chain (`verify.py`, capture, `join.py`, `fingerprint.py`, `groups.json`). `verify.py` on `directed/inputs.jsonl` requires every checkpoint in `checkpoints.json` to be reached (otherwise it reports `INVISIBLE`), so include controls that pass through every stage. Probe the output side the same way: for each formatter (money, dates, padding), cases with controls at its boundaries, such as rounding ties at the largest values the input can carry, the point where the new language switches number notation, and negative or zero values. Put a control just inside each boundary, and choose probe values that reach the formatter unchanged; when an earlier stage already differs on them, the formatter is masked, so say so and feed it known-good values through the isolated sweep. Keep a short rule-to-case list with each probe's and control's id, and say which rules you skipped. Real differences found this way are bugs like any other; note in the hand-back which bugs came from directed cases.

### Shared input generator (`generator/generate.py`)

When inputs are structured JSON records and you have a small sample file (5 to 20 valid rows in the same JSONL format as `inputs.jsonl`, i.e. `id` plus the contract's `input` field; the `propose.py` sample works, and rows without that field are skipped), use the shared generator instead of writing a sweep generator from scratch:

```sh
# Main sweep (type-preserving boundaries within the inferred shape):
python3 <this skill's folder>/generator/generate.py run/checkpoints.json \
  --samples samples.jsonl --tier valid --path src -n 3000 -o run/inputs.jsonl

# Directed malformed sweep (write to directed/generated.jsonl, then combine with hand-built probes):
python3 <this skill's folder>/generator/generate.py directed/checkpoints.json \
  --samples samples.jsonl --tier malformed --id-prefix gen- --path src -n 1000 -o directed/generated.jsonl
cat directed/probes.jsonl directed/generated.jsonl > directed/inputs.jsonl
```

- **Two tiers (`--tier valid|malformed|all`):** `--tier valid` (default) keeps inputs type-preserving (boundary integers/floats, signed even/odd rounding ties, Unicode whitespace, non-BMP characters) so `run/` stays clean of malformed noise. `--tier malformed` probes missing/extra keys, wrong types, `NaN`/`Infinity`, and non-dict roots; `--tier all` emits both tiers combined. Keep IDs unique when combining `directed/generated.jsonl` with hand-built probes (default generator IDs are `g0000`..., or set `--id-prefix`, and prefix hand-built probes with e.g. `d-`). Only hand-built rule probes count toward the rule-to-case list.
- **Bare `NaN` / `Infinity` in malformed rows:** `--tier malformed` intentionally emits bare `NaN` and `Infinity` JSON literals (Python's `json.dumps` output) to catch CLI/parser crashes. Any harness that reads rows with a strict JSON parser (TypeScript's `JSON.parse`, Swift's `JSONDecoder`, the Kotlin example's `parseJson`) must either read those rows with a tolerant parser (or replace the bare tokens before feeding the same value to the new code) or record the parse failure as an error checkpoint inside its per-row error handling (after `begin(id)`), so one row cannot abort the run; a row the reader cannot parse is never a pass.
- **Optional `hints.json` (`--hints`):** hints steer valid generation and inferred shape; they do **not** filter edge mutations (for example, `{"qty": {"min": 1, "max": 20}}` still yields `-1`, `0`, and `10**25` in `--tier valid`). Paths use dot-separated keys with `[]` for array elements (for example `items[].qty`). Accepted keys are `enum`, `extra_values`, `min`, `max`, `int_only`, `required`, `nullable`, `non_empty`, `min_len`, and `max_len`; unknown keys fail with exit `2`. Example:
  ```json
  {
    "fields": {
      "region": {"enum": ["CA", "NY", "TX", "OR", "WA"]},
      "items[].qty": {"min": 1, "max": 100, "int_only": true},
      "items": {"non_empty": true}
    }
  }
  ```
- **Coverage adapter & automatic tags:** Python's `sys.settrace` is built in and attaches `br:<fn>:L<src>->L<dst>` and `err:<Exc>@<fn>:L<ln>` tags automatically. For any old side, you can pass `--coverage-cmd '<cmd> {input} {out}'`: `{input}` is a file holding the raw input value (not wrapped in `{id, ...}`), `{out}` must receive a JSON list of branch ID strings (which become tags verbatim), and a nonzero exit adds `err:ExitN`. Without an importable Python entry or `--coverage-cmd` (or with `--no-coverage`), the generator falls back to shape + edges with no growth, prints a stderr notice that rows are untagged, and records `"coverage_mode": "none"` in `<out>.meta.json` (skipped when `-o` is not a regular file, such as `/dev/null`).
- **Shrinking (`generate.py shrink`):** perform a bounded reduction (`--max-evals`) of any failing row to a smaller reproducer keeping the exact same `join.py` + `fingerprint.py` key. `--new-cmd` (and optional `--old-cmd`) receives `{contract}`, `{inputs}`, and `{out}` in argv and must write capture JSONL to `{out}` for the single row in `{inputs}`. For faster shrinking, `--new-worker` / `--old-worker` runs a persistent subprocess that reads one input JSONL row per line on stdin and writes one capture JSONL record per line on stdout. `shrink` prints the minimal row under a new id `<id>-min`, ready to paste into the fix hand-off or append to `directed/inputs.jsonl`:
  ```sh
  python3 <this skill's folder>/generator/generate.py shrink \
    --input run/inputs.jsonl --id g0042 --contract run/checkpoints.json \
    --path src --new-cmd 'bun run capture_new.ts {contract} {inputs} {out}'
  ```
- **Boundary-directed inputs:** on traced Python old sides (unless `--no-dictionary` or `--tier malformed`), the generator extracts integer comparison constants (`<`, `<=`, `>`, `>=`, `==`, `!=`) from the AST and reserves up to `count // 4` rows for type-preserving mutations at `c`, `c+1`, and `c-1` on numeric fields, string/list lengths, and sibling-string first-diff offsets (recorded under `phase_counts.boundary` and `boundary` (`constants`, `quota`, `emitted`, `dropped_budget`) in `<out>.meta.json`). This does **not** cover derived values other than lengths and sibling-string diff offsets (such as sums, parsed numbers, or indexes computed across fields), float boundaries, constants built at runtime, or non-Python old sides (`--coverage-cmd` runs also skip AST dictionary extraction and boundary inputs). Zero groups on a sweep is not proof that those boundaries did not move; measuring surviving boundary mutants requires a mutation-score check (not yet built in this skill).
- **Limits:** write a custom generator when inputs are grammar-shaped (SQL, regex, DSLs, ASTs), stateful multi-step protocols, or require cross-field invariants (checksums, date ordering, referential integrity). For Python `match` statements, per-arm tags need each `case` body on its own line; a match with any one-line case body is tagged `->inline` whenever no multi-line body runs, including when no case matches.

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

`audit.py --handback .` audits `run/`, `isolated/` (with `--main run`), and `directed/` (distinct `inputs_sha`), checking every hash link, `entry_check`, `coverage` (required and verified against a fresh `capture_py` measurement when the stamp used `--path`; for every `--cmd` old side, Python included, coverage is optional, checked for shape and rerun reproducibility if present, and disclosed on the `AUDIT PASS` line and in `coverage_unaudited` so reviewers read `cmd` and `cmd_cwd` in `run/checkpoints.json.verified.json`), `groups.json` coverage, warning decisions, and rerunning both `verify.py` (using `--cmd` or `--path` from the stamp, and checking `clean_sha == old.jsonl` and `clean_tool == old_meta.tool` for `--cmd`) and `fingerprint.py`. Do not hand back until it exits `0`.

### Hand-back checklist (items `AUDIT PASS` does not check)

Include these alongside the `AUDIT PASS` output, groups, and the [fingerprint hand-back items](../fingerprint/SKILL.md#the-hand-back) (masking pairs, normal and isolated groups, unreached later stages, and crash N of M counts):
- **Shipped-tool counts**: `matched`, `differed`, and `crashed` counts on `run/` and `directed/`.
- **Non-Python old-side coverage**: line/branch totals and uncovered `file:line` locations from `coverage_v8.py`, `llvm-cov`, JaCoCo/Kover, or `cargo llvm-cov` (when `audit.py` prints `NOTE old_coverage`).
- **Recorded-only stages**: every checkpoint whose verify stamp recorded `perturbation: "recorded"` (localization was not proved downstream).
- **Directed rule-to-case list**: each input/output-handling rule mapped to its probe and control ids, plus any skipped rules.
