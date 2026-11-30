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
  - `view` (optional): plain-data representation to compare instead of raw internal objects (`".method"` or dotted function path for `capture_py.py`; passed via `{ view }` / `view:` in `record.ts`/`record.swift`, which also stamps `"view": true` in the capture JSONL).
  - `ignore` (optional): field paths to drop after serialization (dot-separated segments, `*` for any dict key, `[]` for list items, e.g. `"items[].timestamp"`, `"*.secret"`).
- `ignore` (optional, top level): paths dropped at every checkpoint before per-checkpoint `ignore`. Use it for noise that rides along with an object from stage to stage (ids, caches, timestamps), **noting that a top-level `ignore` disables isolated-stage feeding for every stage** (prefer per-stage `ignore` where you want later stages isolated).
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

Read the old pipeline, identify its stage boundaries, and write `run/checkpoints.json` by hand with a one-line `why` for each stage. Outside Python there is no automatic proposer or `TOO COARSE` line-coverage measure, so judge by reading the stages that the pipeline has at least two real boundaries (not a monolith) and no single stage hides most of the logic.

Write an **old harness** for `verify.py --cmd` and `run/old.jsonl`. There are two ways to build it:
- **Inline instrumentation**: wrap each stage call inside the old code's real entry point with `stage(name, () => ...)` (`record.ts`) or `try rec.stage(name) { ... }` (`record.swift`), which records any thrown error on that stage and rethrows (so the outer `catch` only records `"__entry__"` when `!hasError()`). Pass `confirmEntry(true)` because the real entry point is what ran.
- **Stage-wrapper harness**: call the old code's internal stage functions in sequence via `stage()` / `checkpoint()`, and compare the final result (or error) against the real, uninstrumented entry point via `confirmEntry(matches)` so harness wiring cannot drift.

In both cases, forward `checkpoint()` / `stage()`'s return value into downstream stages so `verify.py --cmd` can apply live perturbations, and make sure harness glue between stages tolerates a perturbed value (e.g. a dropped key on an object -> optional chaining / default) so `verify.py --cmd` does not abort with `--cmd failed`. For a stage recorded through a `view`, pass `{ view: toView }` (`record.ts`) or `view: toView` (`record.swift`) so the real value is still forwarded downstream while the view is recorded (with `"view": true` in the capture) and stamped `perturbation: "recorded"`.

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

Runs the same three mechanical checks via Python monkeypatching (live perturbation for plain return checkpoints, recorded-only perturbation for `capture: "arg:..."`, `view`, or `ignore`):

1. **Non-empty `why`**: `MISSING WHY` if empty or missing.
2. **Self-vs-self**: `NONDETERMINISTIC` (with the first differing field) if two runs differ.
3. **Planted change**: `OK` (first diff is this checkpoint), `NOT LOCALIZED` (first diff appeared at another checkpoint, e.g. a later stage leaked into an earlier stage through shared state on a later input), or `INVISIBLE` (no difference on any input: also catches a recorder that ignores `CHECKPOINTS_PERTURB`).

`verify.py` prints and stamps `perturbation` (`live` or `recorded`) for each checkpoint (see [FORMAT.md](FORMAT.md)):
- **`live`**: `OK` means `localized (live)`: the checkpoint is deterministic, visible, and the planted change appeared first at this stage while downstream stages saw it. (If a harness ignores `checkpoint()`'s return value, the recorder still reports `live`; always forward the return value and verify downstream values change when perturbed.)
- **`recorded`**: `OK` means `visible & deterministic (recorded-only)`: the recorder fell back to perturbing the serialized value (e.g. class/struct instances, `view` callbacks, `ignore`-masked live changes, or Python `capture: "arg:..."`/`view`/`ignore`). A `recorded` `OK` is acceptable for hand-back, but list those recorded-only stages in the hand-back so the reviewer knows localization was not proved for them.

`verify.py` always writes `<contract>.verified.json` and exits `0` only if every checkpoint is `OK`.

## 3. Capture both sides (language adapters)

All recorders obey [FORMAT.md](FORMAT.md): compact canonical JSONL with code-point key sorting, repeated calls numbered `name#1`/`name#2`, errors formatted as `<Type>: <message>`, `CHECKPOINTS_PERTURB` support, and `<out>.meta.json` sidecars. Errors match across sides only when the error strings are identical, so the new side must emit the **old side's** error type names (whatever language the old side is written in). Capture **after** `verify.py` so `verify_stamp_sha` is populated automatically (`audit.py` accepts `verify_stamp_sha: null` when a recorder ran before a stamp existed, e.g. during `verify.py --cmd`, and always checks `verify_stamp` and reruns `verify.py` independently).


Whatever the language, also run the new program the way it ships (its command-line tool or service entry, not the library function) on every swept input, and compare its output with the old program's, error text untrimmed. A crash partway through a batch hides every later input, so rerun the rest one at a time. Report matched, differed and crashed counts; a difference only the shipped tool shows is a bug like any other.

An entry check (`confirmEntry(matches)`, or `capture_py.py`'s own) must compare the outcome type and the full value or error text, never a constant: when an input fails before the entry point is reached (a decoder error, say), run the shipped entry point on that input and confirm it fails the same way.
### Python (`capture_py.py`)

```sh
python3 <this skill's folder>/capture_py.py run/checkpoints.json run/inputs.jsonl --path src -o run/old.jsonl
```

Refuses to run without a passing `<contract>.verified.json` matching the contract hash (unless `--unverified`, which `audit.py` rejects). Records `entry_check` and line/branch `coverage` (`audit.py` requires `coverage` for `--path` verifies and whenever `--cmd` runs `capture_py`). Works for a Python new side as well by pointing `--path` at the new source. Monkeypatches module/class attributes and package-level imports (`from mod import fn`); closures and C extensions cannot be patched.

### TypeScript (`record.ts`)

Copy `record.ts` next to your harness (or import it by path; relative paths resolve from `cmd_cwd`). Works directly under Node >= 22.6 (native type stripping; note Node type stripping rejects TS `enum`, `namespace`, and parameter properties; in a compiled TS project enable `allowImportingTsExtensions` or bundle; Node >= 21 provides `JSON.rawJSON` for exact digits past `2^53`; b-stack pins Node 26 in `starters/typescript/template/tools.toml`) or Bun with no dependencies:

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

Compile `record.swift` alongside your Swift harness (uses only `Foundation` and `CryptoKit`). With multi-file `swiftc`, put top-level entry code inside an `@main` struct (as below) or name the harness file `main.swift`. Put build output and `-module-cache-path` under your configured `cache_dir` (never the internal drive), or build via a SwiftPM target with `.build` linked into `cache_dir`, and keep the binary in place until `audit.py` finishes. When your old Swift program has its own `Decodable` decoder, hand the raw JSON line bytes to that decoder rather than `JSONSerialization` (whose `NSNumber` can blur `Bool` `true` and `Int` `1`). For Swift errors, `errorText(_:)` reads a `message: String` property, `LocalizedError.errorDescription`, `CustomStringConvertible`, or for plain Swift `enum` errors uses `String(describing:)` (case name + payload, e.g. `ParseError: badQty(-1)`); use `errorText(type:message:)` directly for custom formatting:

```sh
swiftc -module-cache-path <cache>/module-cache record.swift old_harness.swift -o <cache>/old-harness
```

```swift
import Foundation

struct BadInput: Error { let message: String } // name error types after the old side's error types

func parseRecord(_ r: [String: Any]) throws -> [String: Int] {
    let hours = (r["hours"] as? Int) ?? 0
    let rate = (r["rate"] as? Int) ?? 0
    if hours < 0 { throw BadInput(message: "negative hours") }
    return ["hours": hours, "rate": rate]
}
func computeTotals(_ p: [String: Int]) -> [String: Int] {
    return ["pay": (p["hours"] ?? 0) * (p["rate"] ?? 0)]
}
func runPayroll(_ r: [String: Any]) throws -> [String: Int] {
    return computeTotals(try parseRecord(r))
}
func matchesEntry(_ payload: [String: Any], _ staged: [String: Int]?, _ stagedErr: String?) -> Bool {
    do { let expected = try runPayroll(payload); return stagedErr == nil && staged == expected }
    catch { return stagedErr == errorText(error) }
}

@main
struct OldHarness {
    static func main() throws {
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
            let payload = item[inputField] as! [String: Any]
            rec.begin(item["id"] as! String)
            var staged: [String: Int]? = nil
            var stagedErr: String? = nil
            do {
                let parsed = try rec.stage("parse") { try parseRecord(payload) }
                staged = rec.stage("totals") { computeTotals(parsed) }
            } catch {
                stagedErr = errorText(error)
                if !rec.hasError { rec.checkpoint("__entry__", nil, error: stagedErr) }
            }
            // Always call confirmEntry() (on non-isolated runs) and end(), even after an error:
            rec.confirmEntry(matchesEntry(payload, staged, stagedErr))
            _ = try rec.end()
        }
        try rec.finish()
    }
}
```

### Kotlin (`record.kt`)

Compile `record.kt` alongside your Kotlin harness with the pinned `kotlinc` and JDK (`kotlin_tools.py` downloads and verifies `kotlinc` into your configured `cache_dir`, never globally or onto the internal drive). `record.kt` has no external dependencies (only Kotlin stdlib + JDK) and includes `parseJson` / `parseJsonFile` so standalone harnesses do not need `kotlinx.serialization`. Put the output jar under `<cache>` and keep it in place until `audit.py` finishes. `errorText(Throwable)` formats `<SimpleClassName>: <trimmed message>` (or `<SimpleClassName>` when blank); use `errorText(typeName, message)` for custom formatting:

```sh
JAVA_HOME="$(python3 starters/android/template/scripts/tools.py jdk)" \
  "$(python3 <this skill's folder>/kotlin_tools.py kotlinc)" \
  <this skill's folder>/record.kt old_harness.kt -include-runtime -d <cache>/old-harness.jar
"$(python3 <this skill's folder>/kotlin_tools.py java)" -jar <cache>/old-harness.jar \
  run/checkpoints.json run/inputs.jsonl run/old.jsonl
```

```kotlin
import java.io.File

class BadInput(message: String) : Exception(message) // name error classes after the old side's error types

fun parseRecord(r: Map<String, JsonValue>): Map<String, Int> {
    val hours = r["hours"]?.asInt() ?: 0
    val rate = r["rate"]?.asInt() ?: 0
    if (hours < 0) throw BadInput("negative hours")
    return mapOf("hours" to hours, "rate" to rate)
}
fun computeTotals(p: Map<String, Int>): Map<String, Int> =
    mapOf("pay" to ((p["hours"] ?: 0) * (p["rate"] ?: 0)))
fun runPayroll(r: Map<String, JsonValue>): Map<String, Int> = computeTotals(parseRecord(r))
fun matchesEntry(payload: Map<String, JsonValue>, staged: Map<String, Int>?, stagedErr: String?): Boolean =
    try {
        val expected = runPayroll(payload)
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
        val payload = item[inputField]!!.asObject()
        rec.begin(item["id"]!!.asString())
        var staged: Map<String, Int>? = null
        var stagedErr: String? = null
        try {
            val parsed = rec.stage("parse") { parseRecord(payload) }
            staged = rec.stage("totals") { computeTotals(parsed) }
        } catch (e: Throwable) {
            stagedErr = errorText(e)
            if (!rec.hasError) rec.checkpoint("__entry__", null, error = stagedErr)
        }
        // Always call confirmEntry() (on non-isolated runs) and end(), even after an error:
        rec.confirmEntry(matchesEntry(payload, staged, stagedErr))
        rec.end()
    }
    rec.finish()
}
```

### Coverage on non-Python old sides

`audit.py` requires `coverage` in `old.jsonl.meta.json` (and verifies it against a fresh measurement) for `--path` verifies, and only exempts trusted non-Python `--cmd` recorders (`record.ts`, `record.swift`, `record.kt`, confirmed by the rerun), printing a `NOTE old_coverage` reminder. Measure coverage on the `run/` sweep and report it in your hand-back using the old language's toolchain:
- **TypeScript / Node**: run the `run/` old-side capture with `NODE_V8_COVERAGE=<dir>` (do not install global tools like `c8`) and convert the raw V8 JSON into `{lines_hit, lines_total, branches_hit, branches_total, uncovered}` with `coverage_v8.py`:
  ```sh
  NODE_V8_COVERAGE=v8_cov node old_harness.ts run/checkpoints.json run/inputs.jsonl run/old.jsonl
  python3 <this skill's folder>/coverage_v8.py v8_cov --include src
  ```
- **Swift**: compile with `-profile-generate -fcoverage-mapping`, run the `run/` old-side capture with `LLVM_PROFILE_FILE=<cache>/cov.profraw`, merge with `xcrun llvm-profdata merge -sparse <cache>/cov.profraw -o <cache>/cov.profdata`, and report with `xcrun llvm-cov report <binary> -instr-profile=<cache>/cov.profdata` and `xcrun llvm-cov show` (or `swift test --enable-code-coverage`).
- **Kotlin**: for Gradle projects (with `GRADLE_USER_HOME` and build dirs under `<cache>`), use Kover (`koverXmlReport` / `koverLog`) or JaCoCo (`jacocoTestReport`) to extract line and branch counts (`LINE` / `BRANCH` counters in the XML report). For standalone `kotlinc` jars, attach the JaCoCo agent (`-javaagent:<cache>/jacocoagent.jar=destfile=<cache>/cov.exec`) when running the `run/` old-side capture with the pinned JDK, then generate the XML/CSV report with `jacococli report <cache>/cov.exec --classfiles <cache>/old-harness.jar --sourcefiles src --xml <cache>/cov.xml` to read `lines_hit`/`lines_total`/`branches_hit`/`branches_total`.

### Adding another language

Implement the format, serialization rules, `CHECKPOINTS_PERTURB` hook, and `.meta.json` sidecar in [FORMAT.md](FORMAT.md), then write a conformance driver matching section 6 of [FORMAT.md](FORMAT.md) and run:

```sh
python3 <this skill's folder>/conformance/check_conformance.py --cmd '<your driver> {contract} {inputs} {out}'
```

## 4. Isolated-stage sweep (`isolated/`) and directed probes (`directed/`)

### Isolated-stage sweep (unmasking)

Copy `run/checkpoints.json`, `run/checkpoints.json.verified.json`, `run/inputs.jsonl`, `run/old.jsonl`, and `run/old.jsonl.meta.json` into `isolated/`. Feed each new-side stage the old side's previous-stage value (only when the previous stage had no `view`/`ignore`, did not error, and is plain JSON data of the right shape; otherwise pass the new side's own previous value and mark that checkpoint unisolated). A once-recorded stage is named `name` (never `name#1`); only repeated stages are numbered `name#1`, `name#2`, ... Pass that recorded name to `oldCap.get()`, and decode plain JSON back into typed structs/objects where the stage expects them:

- **Python (`capture_py.py`)**: pass `--isolated-from isolated/old.jsonl`. Records `isolated: true` / `isolated: false` per checkpoint in the JSONL, `isolated_from_sha`, and `not_isolated`.
- **TypeScript (`record.ts`)**: call `setContract("isolated/checkpoints.json")`, `setIsolatedFrom("isolated/old.jsonl")`, and `const oldCap = loadOldCapture("isolated/old.jsonl")`. `oldCap.get(id, prevStageName)` returns `{ ok: true, value }` or `{ ok: false, reason }`, automatically rejecting stages that have a `view` or `ignore` (including top-level `ignore` or `"view": true` in the capture JSONL), errored, or are not plain JSON (`{"__type__": ...}`, `<cycle:...>`, `<max_depth:...>`). Pass `{ isolated: true }` to `checkpoint()`/`stage()` when fed from `oldCap`, and `{ isolated: false, isolatedReason }` when not (including the first stage, `"no earlier checkpoint"`).
- **Swift (`record.swift`)**: call `try rec.setContract("isolated/checkpoints.json")`, `try rec.setIsolatedFrom("isolated/old.jsonl")`, and `let oldCap = try loadOldCapture("isolated/old.jsonl")`. `oldCap.get(id, prevStageName)` returns `(value: Any?, reason: String?)` (`(nil, nil)` when the old value is JSON `null`, and `(nil, reason)` when blocked). Pass `isolated: true` when fed from `oldCap`, or `isolated: false, isolatedReason: reason` when not (including the first stage).
- **Kotlin (`record.kt`)**: call `rec.setContract("isolated/checkpoints.json")`, `rec.setIsolatedFrom("isolated/old.jsonl")`, and `val oldCap = loadOldCapture("isolated/old.jsonl")`. `oldCap.get(id, prevStageName)` returns `OldStageLookup(ok, value, reason)`, rejecting stages with `view`/`ignore` (contract-declared or `"view": true` in JSONL), errored stages, or non-plain JSON values. Pass `isolated = true` when fed from `oldCap`, or `isolated = false, isolatedReason = reason` when not (including the first stage).

Join `isolated/` with `join.py --split-stages` so each stage becomes its own record (`<id>@<stage>`) and early bugs cannot mask later ones. `audit.py isolated --main run` checks it against `run/`, requires `isolated: true`, `isolated_from_sha` (every recorder must record which old capture fed it; `setIsolated(true)` alone fails the audit), and `--split-stages`. `audit.py --handback .` derives unisolated stages and its `NOTE not_isolated` summary strictly from explicit `isolated: true` markers in the hash-checked JSONL (absent or `false` markers count as unisolated; editing the sidecar has no effect) and fails if any unisolated later stage was never compared on the same input in `run/` or `directed/`.

### Directed input-handling probes (`directed/`)

Read the old code's input-handling rules (type conversions, missing keys, string normalization, numeric limits, error messages) and build a distinct `directed/inputs.jsonl` probing triggers, controls on each side, and representation limits (integers past `2^53`, characters above `U+FFFF`, empty and very long strings). Note: a TypeScript harness's `JSON.parse` rounds JSON integers past `2^53` to the nearest IEEE-754 double, so keep that in mind when probing big integers. Copy `run/checkpoints.json` into `directed/` and run the same chain (`verify.py`, capture, `join.py`, `fingerprint.py`, `groups.json`). `verify.py` on `directed/inputs.jsonl` requires every checkpoint in `checkpoints.json` to be reached (otherwise it reports `INVISIBLE`), so include controls that pass through every stage. Probe the output side the same way: for each formatter (money, dates, padding), cases with controls at its boundaries, such as rounding ties at the largest values the input can carry, the point where the new language switches number notation, and negative or zero values. Put a control just inside each boundary, and choose probe values that reach the formatter unchanged; when an earlier stage already differs on them, the formatter is masked, so say so and feed it known-good values through the isolated sweep. Keep a short rule-to-case list with each probe's and control's id, and say which rules you skipped. Real differences found this way are bugs like any other; note in the hand-back which bugs came from directed cases.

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
