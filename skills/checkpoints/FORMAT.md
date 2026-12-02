# Checkpoints Capture Format Specification

This document defines the language-neutral contract for checkpoint recorders. Any recorder (in any language) that produces captures, sidecars, and perturbation behavior matching this specification interoperates with `verify.py`, `join.py`, `fingerprint.py`, and `audit.py`.

Every recorder must pass the shared conformance fixtures in [`conformance/fixtures.json`](conformance/fixtures.json) via [`conformance/check_conformance.py`](conformance/check_conformance.py).

## 1. Contract (`checkpoints.json`)

A contract is a UTF-8 JSON object:

```json
{
  "entry": "payroll.run_payroll",
  "input": "record",
  "ignore": ["debug_id"],
  "serialize": {
    "max_depth": 6
  },
  "checkpoints": [
    {"name": "parse", "target": "payroll.parse_record", "why": "Turns raw input into typed fields"},
    {"name": "totals", "target": "payroll.compute_totals", "ignore": ["meta.timestamp"], "why": "Computes pay and tax"}
  ]
}
```

Fields:
- `entry` (string, required): identifier for the entry point (dotted Python path for `propose.py`/`capture_py.py`; human/runner identifier for other languages).
- `input` (string, required): field name in each `inputs.jsonl` record holding the input payload.
- `checkpoints` (array, required): ordered list of stage objects:
  - `name` (string, required, unique): stage name emitted by both sides. A stage may be named `parse#1` if no stage is named `parse`, and is then matched by that exact name; colliding names (stages `parse` and `parse#1`) are refused by every tool that loads the contract (`verify.py`, `capture_py.py`, `join.py`, `audit.py`), because a repeated `parse` records `parse#1`, `parse#2`, .... A stage literally named `parse#1` that runs twice records `parse#1#1`, `parse#1#2`.
  - `target` (string, required): function/method identifier on the old side (dotted Python path for `capture_py.py`; function or symbol name in other languages).
  - `why` (string, required non-empty to pass `verify.py` and `audit.py`): one-line explanation of the stage.
  - `capture` (string, optional, default `"return"`): Python-adapter setting (`"return"`, `"arg:N"`, or `"arg:NAME"`).
  - `view` (string, optional): representation to compare instead of the raw value (applied automatically by `capture_py.py`; emitted directly by other recorders).
  - `ignore` (array of non-empty strings, optional): field paths to drop after serialization.
- `ignore` (array of non-empty strings, optional): top-level field paths dropped at every checkpoint before per-checkpoint `ignore`.
- `serialize` (object, optional): `{"max_depth": <int >= 1>}` (default `6`).
- `isolation` (string, optional): `"none"` when stages call each other, so no isolated sweep can feed them (section 7). Set it in `checkpoints.json` in `run/` and `directed/` and leave out `isolated/`; it changes the contract hash, so run `verify.py` and the captures again. `audit.py --handback` then requires that `run/` shows nesting, that there is no `isolated/`, and that `directed/` uses the same contract (same contract hash) and compares every stage. Each directed input counts for its stages in the old capture's return order (the order in which stages finish, which is the order their events are recorded, so inner stages come before the outer stage that calls them), up to and including the first stage `fingerprint.py` counts as failing, and only where both sides recorded a real event for the stage (`join.py` fills a missing side with `null`, which never counts). So an outer stage counts only on inputs where every inner stage agrees. Each group key in `directed/fingerprint.json` starts with an input's first failing stage. It reports `isolated` as `NA`. The same hand-back applies, without the field, when `run/old.jsonl` has no `depth` and came from `record.ts`, `record.swift` or `record.kt` (section 2); the field is not needed then, and `run/` is not checked for nesting. Leave the field out for a flat contract.
- `sweep_paths` (array of strings, optional): read by full-send's gate, ignored by the checkpoint tools.
- `sweep_samples` (string, optional): path, relative to the repo root, of a tracked JSONL file of 5 to 20 sample inputs (`id` plus the `input` field). `sweep.py` generates `run/inputs.jsonl` from it and refuses to run without it. Other tools ignore it.
- `sweep_probes` (string, optional): path, relative to the repo root, of a tracked JSONL file of directed probe inputs. `sweep.py` uses it as `directed/inputs.jsonl`; without it, it generates probes. Other tools ignore it.

### Canonical contract hash (`contract_sha`)

`contract_sha` is the lowercase hex SHA-256 of the contract's canonical JSON encoded as UTF-8:
- compact separators `,` and `:` (no whitespace),
- object keys sorted by **Unicode code point** (scalar value),
- non-ASCII characters written as raw UTF-8 (not `\uXXXX`).

## 2. Capture JSONL lines

A capture file (`old.jsonl` or `new.jsonl`) is UTF-8 text with one compact canonical JSON object per input, each terminated by `\n` (LF):

```json
{"checkpoints":[{"error":null,"name":"parse","value":{"hours":45,"rate":20}}],"id":"t-001"}
```

Rules:
- Top-level keys are `checkpoints`, `id`, and optionally `nested` (sorted by code point).
- `nested` (optional, only ever `true`): some checkpointed call started inside another during this input, even if no recorded event shows it because an earlier error stopped recording. `capture_py.py` writes it; `--isolated-from` and `audit.py --handback` treat it as nesting, like an event with `depth > 0`.
- Each checkpoint entry has keys `error`, `name`, `value`, `depth` when the recorder writes it, and `input_sha` when the recorder writes it. On isolated sweeps, isolated occurrences add `isolated: true`, and unisolated occurrences add `isolated: false` and `isolated_reason: <string>`. A marker (an input whose events were replaced because feeding changed control flow, section 7) carries only `name`, `isolated: false` and `isolated_reason`. Keys are sorted by code point:
  - `name`: stage name string.
  - `value`: serialized value (after `ignore` and optional perturbation), or `null` when `error` is non-null.
  - `error`: error string or `null`.
  - `isolated` / `isolated_reason` (isolated sweeps; a marker with reason `"feeding changed control flow"` has only `isolated`, `isolated_reason` and `name`, see section 7): every stage occurrence actually fed from `old.jsonl` must carry explicit `isolated: true` in the JSONL; both `isolated: false` (with `isolated_reason`) and absent markers count as unisolated in `audit.py`.
  - `input_sha` (64 lowercase hex characters or `null`, optional): SHA-256 of the canonical JSON of `serialize(arg, max_depth)` for the stage's replaceable input argument (for `capture: "return"`, positional argument 0 or the first parameter passed by keyword; for `capture: "arg:N"` / `"arg:NAME"`, that argument), taken before the stage runs, with no `view` or `ignore` applied; `null` when the target has no replaceable argument or on `"__entry__"`.
    - `capture_py.py` writes `input_sha` on every event of every capture (including the first stage, error events, `"__entry__"`, and isolated runs, where it hashes the argument the stage actually ran with). Markers carry no `input_sha`.
    - Like `depth`, `input_sha` is all or none across non-marker events in a capture, and is only allowed when `depth` is also written. A capture (`old.jsonl` or `new.jsonl`) with `input_sha` on some events and not others, `input_sha` without `depth`, or a value that is neither `null` nor 64 lowercase hex characters, is malformed and fails `audit.py`.
    - When `old.jsonl` carries `input_sha`, `audit.py` recomputes the old-side glue condition for every `isolated: true` event in `isolated/new.jsonl` and fails if the old event's `input_sha` is `null` or differs from the SHA-256 of the canonical JSON of the previous old event's `value`. When `old.jsonl` has no `input_sha` (e.g., from a recorder that wraps closures without intercepting arguments) and `isolated/new.jsonl` has at least one `isolated: true` event, `audit.py` does not fail the isolated sweep and emits a `NOTE` that glue between stages was not checked.
  - `depth` (integer >= 0): how many checkpointed calls were still running when this stage was called. `0` is top level; `1` is inside one other checkpointed call.
    - `capture_py.py` writes it on every event, including `__entry__` (`0`). A custom recorder must write it on every event too, `0` on a flat contract.
    - Only `record.ts`, `record.swift` and `record.kt`, run through `verify.py --cmd`, may leave it out, and then on every event. A file with depth on some events and not others is malformed.
    - `capture_py.py --isolated-from` refuses an old capture with any event at `depth > 0` or any event without depth, so it needs an old side captured by `capture_py.py`. A custom recorder that writes depth can run `isolated/` through its own harness.
    - When `run/old.jsonl` has no depth at all, came from `record.ts`, `record.swift` or `record.kt`, and the contract does not set `"isolation"`, `audit.py --handback` has no isolated sweep: `isolated/` must be absent and `directed/` must compare every stage. A depth-less `run/old.jsonl` from any other recorder fails the hand-back.
    - The tool name is self-reported, so that grant is disclosed on the `AUDIT PASS` line (`isolation not applicable: old side from record.ts writes no depth`) and in `--json`.
    - In `--json`, every `"isolated": "NA"` comes with `"isolated_na_reason"`: `"nested"` (the contract sets `"isolation": "none"` and `run/` shows nesting; `"isolated_na_tool"` is `null`) or `"no_depth"` (`"isolated_na_tool"` names `record.ts`, `record.swift` or `record.kt`). Any other case, such as `"isolation": "none"` on a contract `run/` does not show nested, fails and reports no NA.
  - `view` (optional): `true` when the checkpoint was recorded via a `view` callback (`opts.view` / `view:`), so `loadOldCapture` refuses to feed it as a real value even if `checkpoints.json` omitted `"view"`.
- **Repeated checkpoint numbering (`name#n`)**: within one input record, if a checkpoint name is recorded once, keep `name`. If it is recorded more than once, number all occurrences in call order as `name#1`, `name#2`, ... (1-based).
- **Errors**: if a checkpoint raises/throws, record `value: null` and `error: "<Type>: <message>"` with leading/trailing whitespace trimmed from `<message>`, or `"<Type>"` alone when the message is empty. On a normal sweep (`run/` and `directed/`), stop recording further checkpoints for that input; if the entry fails outside any checkpoint, record the error on `"__entry__"`. On an isolated sweep (`isolated/`), a harness may continue recording later stages fed from `old.jsonl` after an earlier new-side error, and `join.py --split-stages` evaluates every stage present on both sides independently (stages absent on one side are skipped and reported as uncompared on stderr, never compared as `null`). Errors match across sides only when the error strings are identical, so the new side must emit the **old side's** error type names (whatever language the old side is written in).
- **Output file reset**: starting a capture to a file path truncates the file so reruns never append duplicate ids (`join.py` rejects duplicate ids).

## 3. Serialization rules

Values are converted deterministically to JSON-compatible data before `ignore` is applied:

| Input type | Serialized form |
|---|---|
| `null` / `nil` / `undefined` | `null` |
| boolean | `true` / `false` |
| integer | JSON integer (for IEEE-754 doubles holding integers above `2^53` and below `1e21`, emit the exact integer digits the double holds when the runtime supports it; past `2^53`, TypeScript writes integral values as integer digits, so if the old side holds floats there, compare through a `view` that formats numbers identically on both sides, such as an integer string via `int(x)` / `BigInt(x)` for integral values, and for sets also a shared ordering) |
| finite float | JSON number using Python's `repr(float)` spelling: shortest round-trip decimal, scientific notation when base-10 exponent `< -4` or `>= 16` with lowercase `e`, explicit `+`/`-`, and at least two exponent digits (e.g. `3.0`, `1e-05`, `0.0001`, `1e+16`, `5e-324`, `-0.0`); whole floats (`3.0`) and ints (`3`) compare equal across sides |
| non-finite float (`NaN`, `+Inf`, `-Inf`) | `"nan"`, `"inf"`, `"-inf"` |
| string | JSON string (UTF-8, unescaped non-ASCII; standard escapes for `"`, `\`, and control chars `< U+0020`) |
| bytes (`bytes`/`bytearray`, `Uint8Array`, `Data`) | `{"__type__":"bytes","hex":"<lowercase hex>"}` |
| date / time | `{"__type__":"<TypeName>","iso":"<ISO-8601>"}` |
| dict / Map / plain object | JSON object with stringified keys sorted by **Unicode code point** (NOT UTF-16 code unit order; e.g. `U+FFFD` sorts before `U+1F600`) |
| list / tuple / array | JSON array in element order |
| set | JSON array of serialized elements sorted by each element's canonical JSON string in **Unicode code point** order |
| custom object / class / struct | JSON object containing `"__type__":"<ClassName>"` and serialized fields, all keys sorted by **Unicode code point** |

### Depth limit and cycles

- Depth starts at `0` for the root value passed to `checkpoint()`. Primitives (`null`, bool, numbers, strings, bytes, dates) do not trigger `max_depth`.
- **Cycle detection**: if a container or reference object is already on the current ancestor stack, serialize it as `"<cycle:<TypeName>>"`.
- **Max depth**: if a container or custom object is reached at `depth >= max_depth`, serialize it as `"<max_depth:<TypeName>>"`.
- **Built-in container names**: normalize built-in container type names in `<cycle:...>` and `<max_depth:...>` markers to `dict` (dict/Map/Object), `list` (list/tuple/Array), and `set` (set/Set), so cut-off markers match across languages. Custom classes/structs use their own `<ClassName>`.

### Ignore paths

After serialization, drop paths listed in top-level `ignore` followed by the checkpoint's own `ignore`:
- Dot-separated segments descend into objects (`"a.b"` drops key `"b"` inside `"a"`).
- `*` matches any single object key (`"*.secret"` drops `"secret"` in every child object; terminal `"*"` empties the object).
- `[]` descends into every element of an array (`"items[].tmp"` drops `"tmp"` from each item; terminal `"[]"` empties the array).

## 4. Planted-change perturbation hook (`CHECKPOINTS_PERTURB`)

To allow `verify.py` to test localization on any old-side language without language-specific patching, every recorder must read the `CHECKPOINTS_PERTURB` environment variable:

- Unset or empty: no perturbation.
- `<name>`: perturb every occurrence of checkpoint `<name>` in each input.
- `<name>#<n>` (`n >= 1`): perturb only the `n`-th occurrence (1-based) of checkpoint `<name>` in each input.

`checkpoint(name, value)` returns the value so the harness forwards it to downstream stages (`const parsed = checkpoint("parse", parseRecord(x))`). When a checkpoint matches (and `error` is `null`), apply the deterministic, type-aware perturbation below:

| Type | Perturbed value |
|---|---|
| `null` | `"__perturbed__"` |
| `boolean` | `!value` |
| `number` (finite) | `value + 1` |
| `string` | `value + "x"` |
| `array` | drop the last element if non-empty; `["__perturbed__"]` if empty |
| `object` / string-keyed dict | drop the last key in Unicode code-point order if non-empty; `{"__perturbed__":1}` if empty |

### Live vs recorded-value perturbation

- **Live perturbation** (preferred): for JSON-like values that can be perturbed in place without breaking the host language's type system (`boolean`, finite `number`, `string`, `array`, plain object / non-empty string-keyed dict), perturb the live value, record its serialized (post-`ignore`) form, and return the perturbed live value so downstream stages see it. If an `ignore` path swallows the live change (the post-`ignore` serialized value is unchanged), fall back to recorded-value perturbation.
- **Recorded-value perturbation** (fallback): for values that cannot be perturbed live (class/struct instances, `null`, `Date`, `bytes`, `Set`/`Map`, non-finite floats, empty statically-typed collections in Swift, or checkpoints recorded through a `view` callback), apply the table above to the serialized (post-`ignore`) JSON value and return the original live value unchanged.

What `OK` from `verify.py` means in each mode:
- **Live perturbation** (`perturbation: "live"`): `OK` proves the checkpoint is deterministic, visible, and **localized** (the planted change appeared first at this stage and downstream stages saw it without leaking back into an earlier stage). Note: if a harness ignores `checkpoint()`'s return value, the recorder still reports `perturb_mode: "live"` because it returned the perturbed value; always forward `checkpoint()`'s return value (and verify forwarding by checking that downstream values change when perturbed).
- **Recorded-value perturbation** (`perturbation: "recorded"`): `OK` proves the checkpoint is **visible and deterministic only**, not that a change at that stage stays local downstream.

## 5. Sidecar metadata (`<out>.meta.json`)

Every capture written to a file path `<out>` must also write `<out>.meta.json` containing a JSON object:

| Field | Required | Meaning |
|---|---|---|
| `tool` | yes | Recorder identifier (e.g. `"capture_py"`, `"record.ts"`, `"record.swift"`, `"record.kt"`). |
| `contract_sha` | yes | Canonical SHA-256 of `checkpoints.json`. |
| `inputs_sha` | yes | SHA-256 of raw bytes of `inputs.jsonl`. |
| `output_sha` | yes | SHA-256 of raw bytes of `<out>`. |
| `verify_stamp_sha` | yes (`string` or `null`) | SHA-256 of `<contract>.verified.json` if present when the contract is loaded, else `null`. `audit.py` checks `verify_stamp_sha` when non-null and always checks `verify_stamp` and reruns `verify.py` independently; capturing after `verify.py` populates it automatically. |
| `records` | yes | Integer count of input records written to `<out>`. |
| `entry_check` | non-isolated runs | `{"checked": <int>, "disagreements": [<id>, ...]}`. `audit.py` requires `checked == records` and `disagreements == []`. |
| `isolated` | isolated runs | `true` on isolated-stage sweeps (`entry_check` omitted unless checked). |
| `isolated_from_sha` | isolated runs (required from **every** recorder) | SHA-256 of the `old.jsonl` file that fed the isolated stages. `audit.py` fails if missing or mismatched. |
| `not_isolated` | isolated runs (informational) | List of `{"name": <str>, "reason": <str>}` for stages that ran unisolated. `audit.py` derives unisolated stages and its `NOTE not_isolated` summary strictly from explicit `isolated: true` markers in the hash-checked JSONL, never from the sidecar. |
| `perturb_mode` | when `CHECKPOINTS_PERTURB` matched | `"live"` if every matched occurrence was perturbed live and returned to the caller, else `"recorded"`. Read by `verify.py --cmd` to report and stamp `perturbation` per checkpoint. |
| `coverage` | required for Python old sides (`capture_py`, `--path` or `--cmd`, verified against a fresh rerun); optional for other `--cmd` old sides (checked for shape and rerun reproducibility if present, and disclosed on `AUDIT PASS` and in `coverage_unaudited`) | `{"lines_hit": int, "lines_total": int, "branches_hit": int, "branches_total": int, "uncovered": [str]}`. |

## 6. Conformance driver contract (`conformance/check_conformance.py --cmd`)

To verify a new recorder against [`conformance/fixtures.json`](conformance/fixtures.json):

```sh
python3 skills/checkpoints/conformance/check_conformance.py --cmd '<your driver> {contract} {inputs} {out}'
```

Your driver receives:
- `{contract}`, `{inputs}`, `{out}` (and env vars `CHECKPOINTS_CONTRACT`, `CHECKPOINTS_INPUTS`, `CHECKPOINTS_OUT`),
- `CHECKPOINTS_PERTURB` when testing perturbation cases,
- `--isolated-from <path>` appended to the command when testing isolated mode (in isolated mode, call `setIsolatedFrom(path)`, omit `confirmEntry`, mark `primitives` with `isolated: false` and `isolated_reason: "no earlier checkpoint"`, and mark `mid` with explicit `isolated: true` in the JSONL).

For each line in `{inputs}`, read `id` and `case`:
- `"all"`: emit checkpoints `primitives` (zero `0`, int `-42`, float `3.5`, bools `true`/`false`, `null`, string `'café "😀"\n\t\\'`, non-finite floats `NaN`/`+Inf`/`-Inf`, bytes `[0x00, 0x0f, 0xde, 0xad, 0xbe, 0xef]`), `ordering` (dict `uni` with keys `"\U0001F600": 1` and `"\uFFFD": 2`, set `str_set` of those two strings, set `int_set` of `{3, 1, 2}`, typed `Point` with fields `y: 2, x: 1`), `limits` (depth-3 nested `dict`, `arr`, `set`, and cyclic class `Node` with `label: "root"` and `next` pointing to itself), `ignored` (`trace: 99`, `keep: 1`, `items: [{tmp: 1, v: 2}]`, `nested: {secret: "x", ok: 2}`), `step` (`10`), `mid` (`{k: "v"}`), `step` (`20`), `flag` (`true`), `label` (`"hi"`), `items_list` (`[1, 2, 3]`), `empty_list` (`[]`), `empty_dict` (`{}`), `nil_val` (`null`).
- `"err_msg"`: emit `err` with `OrderError` message `"  bad input  "`.
- `"err_empty"`: emit `err` with `OrderError` message `""`.

Call `confirmEntry(true)` on non-isolated runs and `end()` after every input, then `finish()`. See `conformance/driver_ts.ts`, `conformance/driver_swift.swift`, and `conformance/driver_kotlin.kt` for reference drivers.

Every capture the driver writes (normal, perturbed, and isolated) must be canonical JSONL: one compact JSON object per line with sorted keys, lines split on LF only and ending with LF, no duplicate keys, and no `NaN` or `Infinity`. The normal and perturbed captures must equal the fixed bytes in `fixtures.json` (`expected_jsonl`, `expected_jsonl_with_depth` for a recorder that writes `depth` only, or `expected_jsonl_with_depth_and_input_sha` for a recorder that writes both `depth` and `input_sha`; `capture_py.py` writes both). `depth` and `input_sha` are each all or none across every capture (`input_sha` is only allowed with `depth`), and every `depth` must equal `expected_depth`.

## 7. Feeding a stage from `old.jsonl`

In an isolated-stage sweep (`isolated/`), a new-side stage may be fed the old capture's previous-stage value (`isolated: true`) only if **all** of the following hold:

- The previous stage's contract entry has no `view` or `ignore`.
- The contract has no top-level `ignore`.
- The old occurrence has `error: null` and does not have `view: true`.
- Its serialized value contains no `"__type__"`, `"<cycle:"`, or `"<max_depth:"` markers (it is plain JSON data).
- The stage's replaceable argument is the previous stage's value, unchanged (all recorders: do not feed across glue code such as `total(parse(x) * 2)` or `b(a(x).strip())`, and match the previous stage's shape via `_same_shape` in `capture_py.py`).
- **No old-side glue** (enforced automatically by `capture_py.py --isolated-from` and recomputed by `audit.py` when `old.jsonl` has `input_sha`): the old event has `input_sha` and it equals `sha256(canonical_json(prev_cp["value"]))` (proving the old stage really received the previous stage's output unchanged, even if the new code returns a fixed point of the glue or mutates values in place). If the old capture has `depth` but no `input_sha`, `capture_py.py --isolated-from` does not exit 2 and does not fall back to feeding; it marks the stage `isolated: false` with `"old capture has no input_sha, so it cannot show this stage's input was the previous stage's output"` (recapture `old.jsonl` with the current `capture_py.py` and rerun `verify.py`, or compare the stage in `run/` or `directed/`). If `input_sha` differs, it marks the stage `isolated: false` with `"old pipeline changed the previous stage's output before this stage"`.
- **No new-side glue** (enforced automatically by `capture_py.py --isolated-from`): the new stage's replaceable argument, serialized before replacement, equals the most recently completed new-side stage's captured value (serialized before any perturbation), and that stage is the same occurrence as `prev_cp`. Otherwise it marks the stage `isolated: false` with `"new pipeline changed the previous stage's output before this stage"`.

Otherwise, call the stage with the arguments it would normally get in the new run (not the new side's previous checkpoint value) and mark the checkpoint `isolated: false` with a non-empty `isolated_reason`. Because glue refusal is per occurrence, later unglued stages in the same pipeline can still be isolated, and `audit.py --handback` requires any unisolated later stage to be compared on the same input in `run/` or `directed/`.

Feeding is only sound when stages do not call each other. When an outer stage calls inner stages, the event just before it in return order is an inner stage that ran inside it, not its input, and feeding any stage can change which stages the code calls next. So `capture_py.py --isolated-from` refuses instead of guessing, with exit code 2 and no output:
- before running, when any old event has `depth > 0` or has no `depth` (capture the old side again with `capture_py.py`), or any old record has `"nested": true`;
- during the run, the moment a checkpointed call starts while another is still running and no stage has been fed yet in that input: the new code nests by itself.

When the nested call comes after at least one stage was fed in that input, feeding may have changed which stages the code calls, so nothing that input recorded can be trusted. `capture_py.py` discards that input's events, prints a warning, and writes in their place one marker per event of that input's old capture, in the old order and with the same names: `{"isolated": false, "isolated_reason": "feeding changed control flow", "name": ...}`, with no `value`, `depth`, `input_sha` or `error`. The other inputs run as usual and the capture exits 0. If the code catches either stop, the next checkpointed call stops it again before its body runs. `join.py --split-stages` reports markers as uncompared. `audit.py` treats them as unisolated stages, which must be compared on the same input in `run/` or `directed/`, and rejects a marker that carries a value, a depth or an `input_sha`. If `run/new.jsonl` shows nesting for a marked input (a depth above 0 or `"nested": true`), the new code nests by itself and the contract needs `"isolation": "none"`; if it is flat, the fed stage's first argument is not the previous stage's output.

A contract whose stages nest sets `"isolation": "none"` (section 1) in `run/` and `directed/`, leaves out `isolated/`, and covers every stage in `directed/` instead. A stage called a different number of times than in the old capture is not a refusal: calls with no old event get `"checkpoint not found in old capture"`.
