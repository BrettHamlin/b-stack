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
  - `name` (string, required, unique): stage name emitted by both sides.
  - `target` (string, required): function/method identifier on the old side (dotted Python path for `capture_py.py`; function or symbol name in other languages).
  - `why` (string, required non-empty to pass `verify.py` and `audit.py`): one-line explanation of the stage.
  - `capture` (string, optional, default `"return"`): Python-adapter setting (`"return"`, `"arg:N"`, or `"arg:NAME"`).
  - `view` (string, optional): representation to compare instead of the raw value (applied automatically by `capture_py.py`; emitted directly by other recorders).
  - `ignore` (array of non-empty strings, optional): field paths to drop after serialization.
- `ignore` (array of non-empty strings, optional): top-level field paths dropped at every checkpoint before per-checkpoint `ignore`.
- `serialize` (object, optional): `{"max_depth": <int >= 1>}` (default `6`).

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
- Top-level keys are `checkpoints` and `id` (sorted by code point).
- Each checkpoint entry has keys `error`, `name`, `value` (sorted by code point):
  - `name`: stage name string.
  - `value`: serialized value (after `ignore` and optional perturbation), or `null` when `error` is non-null.
  - `error`: error string or `null`.
- **Repeated checkpoint numbering (`name#n`)**: within one input record, if a checkpoint name is recorded once, keep `name`. If it is recorded more than once, number all occurrences in call order as `name#1`, `name#2`, ... (1-based).
- **Errors**: if a checkpoint raises/throws, record `value: null` and `error: "<Type>: <message>"` with leading/trailing whitespace trimmed from `<message>`, or `"<Type>"` alone when the message is empty. Stop recording further checkpoints for that input. If the entry fails outside any checkpoint, record the error on `"__entry__"`.
- **Output file reset**: starting a capture to a file path truncates the file so reruns never append duplicate ids (`join.py` rejects duplicate ids).

## 3. Serialization rules

Values are converted deterministically to JSON-compatible data before `ignore` is applied:

| Input type | Serialized form |
|---|---|
| `null` / `nil` / `undefined` | `null` |
| boolean | `true` / `false` |
| integer | JSON integer (for IEEE-754 doubles holding integers above `2^53`, emit the exact integer digits the double holds when the runtime supports it) |
| finite float | JSON number |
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
- **Recorded-value perturbation** (fallback): for values that cannot be perturbed live (class/struct instances, `null`, `Date`, `bytes`, `Set`/`Map`, non-finite floats, or empty statically-typed collections in Swift), apply the table above to the serialized (post-`ignore`) JSON value and return the original live value unchanged.

What `OK` from `verify.py` means in each mode:
- **Live perturbation** (harness forwards `checkpoint()`'s return value and the value is perturbed live, or Python `capture_py.py` plain `return` capture): `OK` proves the checkpoint is deterministic, visible, and **localized** (the planted change appeared first at this stage and downstream stages saw it without leaking back into an earlier stage).
- **Recorded-value perturbation** (fallback above, Python `capture: "arg:..."`/`view`/`ignore`, or a harness that ignores `checkpoint()`'s return value): `OK` proves the checkpoint is **visible and deterministic only**, not that a change at that stage stays local downstream.

## 5. Sidecar metadata (`<out>.meta.json`)

Every capture written to a file path `<out>` must also write `<out>.meta.json` containing a JSON object:

| Field | Required | Meaning |
|---|---|---|
| `tool` | yes | Recorder identifier (e.g. `"capture_py"`, `"record.ts"`, `"record.swift"`). |
| `contract_sha` | yes | Canonical SHA-256 of `checkpoints.json`. |
| `inputs_sha` | yes | SHA-256 of raw bytes of `inputs.jsonl`. |
| `output_sha` | yes | SHA-256 of raw bytes of `<out>`. |
| `verify_stamp_sha` | yes (`string` or `null`) | SHA-256 of `<contract>.verified.json` if present when the contract is loaded, else `null`. |
| `records` | yes | Integer count of input records written to `<out>`. |
| `entry_check` | non-isolated runs | `{"checked": <int>, "disagreements": [<id>, ...]}`. `audit.py` requires `checked == records` and `disagreements == []`. |
| `isolated` | isolated runs | `true` on isolated-stage sweeps (`entry_check` omitted unless checked). |
| `isolated_from_sha` | isolated runs (required for `capture_py`, checked if present for others) | SHA-256 of the `old.jsonl` file that fed the isolated stages. |
| `coverage` | required for `capture_py` old side; optional for others | `{"lines_hit": int, "lines_total": int, "branches_hit": int, "branches_total": int, "uncovered": [str]}`. |
