---
name: checkpoints
description: Propose, verify, capture, and join stage-by-stage checkpoints from an old Python answer key and a new implementation so fingerprint.py can group port or migration failures by bug.
---

# Checkpoints

When porting or migrating a system against an old answer key, record what each pipeline stage returned on both sides and compare stage by stage. This skill proposes candidate checkpoints from the old Python code, checks mechanically that they are deterministic and localized, captures both sides in one format, and joins them into the JSONL that [fingerprint](../fingerprint/SKILL.md) reads.

## Workflow

Work in a single work folder with three run subfolders: `run/` (normal sweep), `isolated/` (isolated-stage sweep), and `directed/` (directed input-handling probes). Each holds `checkpoints.json`, `inputs.jsonl`, `old.jsonl`, `new.jsonl`, `sweep.jsonl`, `fingerprint.json`, and `groups.json` (plus `.verified.json` and `.meta.json` sidecars). Create the three subfolders first (the tools do not), and run every command below from the work folder. The old and new source trees can live anywhere; `--path` takes a relative or absolute path (examples use `src` and `new_src`).

1. **Propose** (`propose.py`): run the old entry point on a sample of inputs to measure its direct package callees, call counts, output sizes, determinism, and line coverage.
2. **Confirm with `why`**: read each proposed function, write a one-line `why` explaining what stage it represents, choose `capture`/`view`/`ignore` where needed, and trim `run/checkpoints.json`. Code measures, AI explains; no second AI reviewer is needed because step 3 checks the proposal mechanically.
3. **Verify** (`verify.py`): once `run/checkpoints.json` exists, build `run/inputs.jsonl` (for structured JSON inputs, use `generator/generate.py --tier valid` below; otherwise a custom generator, see [fingerprint](../fingerprint/SKILL.md)), then run `verify.py` on that same `run/inputs.jsonl` (not the propose sample) to confirm every checkpoint has a `why` and is deterministic, visible, and localized. Writes `run/checkpoints.json.verified.json`.
4. **Capture**: run `capture_py.py` on the old side (records line/branch coverage by default) and call `record.ts` (with `setContract`, `setInputs`, `setOutput` and `confirmEntry`) or `capture_py.py` on the new side. Both write `.meta.json` sidecars tied to the verified contract and inputs hashes.
5. **Join & fingerprint**: run `join.py` (writes `sweep.jsonl.meta.json`), then `fingerprint.py --json --provenance run/sweep.jsonl.meta.json run/sweep.jsonl > run/fingerprint.json`, and write `run/groups.json`.
6. **Unmask & probe**: run the isolated-stage sweep in `isolated/` and the directed input-handling batch in `directed/` through the same chain.
7. **Audit** (`audit.py`): run `audit.py --handback .` from the work folder to verify `run/`, `isolated/`, and `directed/` together. Do not hand back until it passes.

## Contract: `checkpoints.json`

Both sides must emit the same checkpoint names in the same data shape. Every script reads the input field name from the contract's `input`, so only `propose.py` (which runs before a contract exists) takes `--input-field`.

Inputs are JSONL, one object per line with a string `id`, the field the contract names, and optional `tags` for fingerprint:

```json
{"id": "t-001", "tags": ["overtime"], "record": {"hours": 45, "rate": 20}}
```

```json
{
  "entry": "payroll.run_payroll",
  "input": "record",
  "serialize": {
    "max_depth": 6
  },
  "checkpoints": [
    {"name": "parse", "target": "payroll.parse_record", "why": "Turns raw input text into typed fields"},
    {"name": "mutate", "target": "payroll.apply_in_place", "capture": "arg:0", "view": ".to_dict", "ignore": ["meta.timestamp"], "why": "Applies rules to the record in place"}
  ]
}
```

- `entry`: dotted path of the Python function that runs one input (e.g. `payroll.run_payroll`).
- `input`: JSONL field name passed as the single argument to `entry`.
- `checkpoints`: ordered list of `{name, target, why, capture?, view?, ignore?}`:
  - `target`: dotted function or class-method path on the old side.
  - `name`: stage name both sides emit.
  - `why`: one-line explanation filled by the agent after reading the function.
  - `capture` (optional, default `"return"`): what to record after the target returns:
    - `"return"`: the return value.
    - `"arg:N"`: positional argument `N` after the call returns (counting `self` as `0` for methods), for stages that mutate an argument in place and return `None`.
    - `"arg:NAME"`: named parameter or keyword argument bound via `inspect.signature`, serialized after the call returns.
  - `view` (optional): a representation to compare instead of the raw value. `".method"` calls that method with no arguments (e.g. `".pformat"`); a dotted function path calls that function with the captured value (e.g. `"xml.etree.ElementTree.tostring"`). The view's result is serialized.
  - `ignore` (optional): list of field paths to drop after serialization, using the same path syntax `fingerprint.py` prints (dot-separated segments, `*` for any one dict key, `[]` for list items, e.g. `"reporter.stream.destination"`, `"items[].timestamp"`).
- `ignore` (optional, top level): field paths dropped at every checkpoint, before each checkpoint's own `ignore`. Use it for noise that travels with an object from stage to stage, such as an id or cache field: ignoring it at one checkpoint leaves it in the next, and `verify.py` then reports that checkpoint NONDETERMINISTIC.
- `serialize`: optional settings (`max_depth`, default `6`; `record.ts` reads it in `setContract`). Serialization rules (matched by `capture_py.py` and `record.ts`):
  - dict/Map keys sorted by Unicode code point;
  - sets sorted by canonical JSON (Unicode code point order);
  - tuples serialized as arrays;
  - `xml.etree.ElementTree.Element` serialized as `{tag, attrib, text, tail, children}`;
  - bytes serialized as `{"__type__": "bytes", "hex": "..."}`;
  - other objects serialized as `{"__type__": "<ClassName>", ...}` up to `max_depth`, with `<cycle:ClassName>` and `<max_depth:ClassName>` sentinels;
  - finite floats kept as-is (non-finite floats stringified);
  - compact JSON with sorted keys for deterministic output.

Cross-language limits to keep in mind:
- Integers above `2^53`: a TypeScript `number` holds only the nearest double, and `record.ts` writes that double's exact digits (`JSON.stringify` alone would print 2^60 as `1152921504606847000`, a different integer to Python). A difference there means the new code's value really changed, or the input was already rounded when it was parsed; check which before calling it a bug.
- Object serialization records `"__type__"` from the runtime class name, so either match class names on the new side or use a `view` that produces plain data (dicts, lists, strings, numbers).

## Compare what matters

Internal Python objects often drag in settings, caches, loggers, and reporter streams that differ on every input or have no equivalent on the new side. Prefer a public, plain-data representation (`view`, such as `".pformat"` for a doctree or a serialization function) or drop noisy internal fields with `ignore`. The new side must emit the same view and drop the same ignored fields so both sides compare only meaningful stage output.

## 1. Propose candidates (`propose.py`)

```sh
python3 <this skill's folder>/propose.py --entry payroll.run_payroll sample.jsonl \
  --input-field record --path src --write run/checkpoints.json
```

Options:
- `--depth N` (default `1`): call depth from `entry` to include (`--depth 2` or higher when `entry` is a thin wrapper).
- `--package PKG`: package prefix to trace (defaults to the top-level package of `--entry`).
- `--json`: emit machine-readable JSON instead of the table.
- `--write FILE`: write a starter `checkpoints.json` with empty `why` fields (and `capture: "arg:N"` when a `returns-none` candidate mutates argument `N`).

The table reports `order`, `target`, defining `location` (`file:line`), `calls` (`min/median/max` per input), `reach` (share of inputs reaching it), `type`, median `size`, `det` (determinism across two runs), `code%` (share of executed package lines running under it), `flags`, and an empty `why` column.

- **TOO COARSE**: flagged when one candidate covers more than 50% of executed package lines; direct package callees are listed as suggested sub-checkpoints.
- **MONOLITH**: flagged when `entry` calls fewer than 2 package functions at the chosen depth; add seams or refactor into stages first (or inspect deeper with `--depth`).
- **`returns-none`**: flagged when a candidate returns `None` on most calls; if a positional argument's serialized snapshot changed during the call, `propose.py` suggests `capture:arg:N`.
- **Serialization warnings** (`ser:...`): flags return values containing objects, sets, XML elements, memory addresses (`0x...`), or timestamps.

After running `propose.py --write run/checkpoints.json`, read each candidate function, fill its `why` field in one line, add `view`/`ignore`/`capture` as needed, and drop helper calls that are not real stage boundaries. Keep any `capture: "arg:N"` that propose wrote for a `returns-none` stage unless reading the function shows a different argument changes.

## 2. Verify the contract (`verify.py`)

```sh
python3 <this skill's folder>/verify.py run/checkpoints.json run/inputs.jsonl --path src
```

Run `verify.py` on the same `run/inputs.jsonl` you capture (`audit.py` fails if the verify stamp's `inputs_sha` differs from the captures'). `propose.py` can still use a small sample.

Runs three mechanical checks:

1. **Non-empty `why`**: reports `MISSING WHY` for any checkpoint whose `why` is empty or missing.
2. **Self-vs-self**: captures the old side twice and reports `NONDETERMINISTIC` for any checkpoint whose output differs between runs.
3. **Planted change**: for each checkpoint in turn, perturbs what is captured (number `+1`, string `+'x'`, list/tuple drops last item, dict drops one key, bool flips, set drops one item, object/Element adds a marker), joins against the clean capture, and checks that the first differing stage is that checkpoint:
   - `OK`: first difference is this checkpoint.
   - `NOT LOCALIZED`: first difference appeared at another checkpoint (for example, perturbing a later stage leaked through shared module state into an earlier stage on a subsequent input).
   - `INVISIBLE`: perturbation produced no difference on any input (never reached or lost in serialization).

`verify.py` always writes `<contract>.verified.json` (on pass or fail) with the contract's canonical SHA-256, inputs SHA-256, per-checkpoint statuses, and result. Exits `0` only if every checkpoint is `OK`. For a `capture: "arg:..."`, `view`, or `ignore` checkpoint, verify perturbs the recorded snapshot rather than the live object, so `OK` there means the checkpoint is visible and serializes deterministically, not that a change at that stage would stay local downstream.

## 3. Capture both sides

### Old side (Python: `capture_py.py`)

```sh
python3 <this skill's folder>/capture_py.py run/checkpoints.json run/inputs.jsonl --path src -o run/old.jsonl
```

`capture_py.py` refuses to run unless a passing `<contract>.verified.json` exists for the contract's current hash. It writes `<out>.meta.json` alongside `-o`, including `entry_check` (it runs the real entry point) and `coverage` (`{lines_hit, lines_total, branches_hit, branches_total, uncovered}`) measured via `sys.settrace`, approximating branch outcomes by line-to-line arcs at `if`/`elif`/`while`/`for`/`match` headers. Pass `--no-coverage` only when debugging (`audit.py` fails an old capture without `coverage`), and `--unverified` only for propose-time experiments (`audit.py` rejects it). Report the coverage numbers and uncovered `file:line` locations in your hand-back.

The same `checkpoints.json` works for any Python implementation with the same module names: to capture a Python new side (a rewrite, or a test double), run `capture_py.py` again with `--path` pointing at the new code. Because `capture_py.py` runs the real entry point directly, `entry_check` is trivially true for a Python new side and is not independent evidence of harness parity there.

Writes one JSONL line per input: `{"id": "...", "checkpoints": [{"name": "...", "value": ..., "error": null}]}`. Repeated calls to the same checkpoint within one input are numbered `name#1`, `name#2` in call order. If a checkpoint raises, its error is recorded and that input stops; an exception outside any checkpoint is recorded on `__entry__`.

Monkeypatching limit: `capture_py.py` patches the target attribute on its defining module or class, and also patches every already-loaded module in the target package that imported the same function object by name (`from mod import fn`). Functions captured in closures, stored in data structures before patching, or implemented in C cannot be patched this way.

### New side (TypeScript: `record.ts`)

Import `record.ts` from this skill's folder in the new implementation's harness (works in Bun or Node with no external dependencies; the examples import it as `./record.ts`, so copy it next to the harness or change the path) and call `checkpoint(name, value)` at each stage boundary with the same names, views, and ignored fields as `checkpoints.json`:

```ts
import { begin, checkpoint, confirmEntry, end, errorText, finish, setContract, setInputs, setIsolated, setOutput } from "./record.ts";

setContract("run/checkpoints.json");
setInputs("run/inputs.jsonl");
setOutput("run/new.jsonl"); // required for a sweep: only a file gets the .meta.json sidecar join.py needs
for (const item of inputs) {
  begin(item.id);
  const parsed = parseRecord(item.record);
  checkpoint("parse", parsed);
  const totals = computeTotals(parsed);
  checkpoint("totals", totals);
  // Compare staged final output (or error) against the real, uninstrumented entry point:
  confirmEntry(JSON.stringify(totals) === JSON.stringify(runPayroll(item.record)));
  end();
}
finish();
```

The stage names in these examples (`parse`, `totals`) stand for your contract's names; use exactly the names in `checkpoints.json`. Run the harness from the work folder (for example `bun /path/to/harness.ts`) so its relative paths resolve. `setOutput` starts the file empty, so rerunning the harness replaces the earlier records, and `join.py` refuses a capture that repeats an id.

Also run the new program the way it ships (its command-line tool or service entry, not the library function) on every swept input, and compare its output with the old program's, error text untrimmed. A crash partway through a batch hides every later input, so rerun the rest one at a time. Report matched, differed and crashed counts; a difference only the shipped tool shows is a bug like any other.

Call `confirmEntry(matches)` once per input: a harness that re-wires stages can drift from the real program, so `finish()` records `entry_check: {checked, disagreements}` and `audit.py` fails if `checked !== records` or any input disagrees. `matches` must compare the outcome type and the full value or error text, never a constant: when an input fails before the entry point is reached (a decoder error, say), run the shipped entry point on that input and confirm it fails the same way.

When a stage throws, pass `errorText(err)` as the third argument and stop that input: `checkpoint("totals", null, errorText(err))`. It gives the text `capture_py.py` records, `<ExceptionType>: <message>` with the message trimmed (or just the type when the message is empty), so name the error class after the Python exception (`class ValueError extends Error {}`; `errorText` uses the class name when `name` is left as `Error`). Any other format makes inputs both sides reject the same way show up as failures.

After `setContract`, `checkpoint()` drops the contract's `ignore` paths itself, the same way `capture_py.py` does. A `view` is language-specific, so the new side passes the view's result (for example the same text a `.pformat` would give), not the raw object.

### Isolated-stage sweep (unmasking)

After the normal sweep in `run/`, run a second sweep in `isolated/` where each new-side stage is fed the old side's previous-stage value (read from `run/old.jsonl`), so later bugs surface at once instead of hiding behind earlier stages.

First copy (and copy again whenever you recapture `run/`) `run/checkpoints.json`, `run/checkpoints.json.verified.json`, `run/inputs.jsonl`, `run/old.jsonl`, and `run/old.jsonl.meta.json` into `isolated/` (no need to re-verify when the contract and inputs are unchanged).

For a Python new side, pass `--isolated-from isolated/old.jsonl` (the copy of `run/old.jsonl`) to `capture_py.py`:

```sh
python3 <this skill's folder>/capture_py.py isolated/checkpoints.json isolated/inputs.jsonl \
  --path new_src --isolated-from isolated/old.jsonl -o isolated/new.jsonl
```

Before each checkpoint target runs, `capture_py.py` replaces the value it captures from (the named argument for `arg:*` captures, or the first positional argument for `return` captures, counting `self` as the first for a method, as `arg:N` does) with the old capture's value from the checkpoint recorded just before it in that input. The call runs unisolated, on the new side's own value, when the old value cannot stand in:

- it is not plain JSON data, or was recorded through a `view` or `ignore` (a top-level `ignore` applies to every checkpoint, so with one no stage is isolated);
- there is no earlier checkpoint, or it errored;
- the target has no replaceable argument, or the argument does not have the recorded value's shape. A method target with a `return` capture always runs unisolated (its first argument is `self`), as does `f(config, data)`; give such targets `capture: "arg:NAME"` to isolate them.

`isolated/new.jsonl.meta.json` lists each such stage as `{name, reason}` under `not_isolated` (listed if any input ran it unisolated), and records `isolated: true` and `isolated_from_sha`, with no `entry_check`.

For a TypeScript new side, use `setIsolated(true)` in `record.ts`:

```ts
setContract("isolated/checkpoints.json");
setInputs("isolated/inputs.jsonl");
setIsolated(true);
setOutput("isolated/new.jsonl");
// oldRows: the lines of isolated/old.jsonl; inputsById: isolated/inputs.jsonl keyed by id
for (const row of oldRows) {
  begin(row.id);
  const parsed = parseRecord(inputsById[row.id].record);
  checkpoint("parse", parsed);                                  // first stage: no earlier stage, so it gets the real input
  const p = row.checkpoints.find((c) => c.name === "parse");
  // later stages get the old side's previous value, unless it errored (or has a view or ignore)
  checkpoint("totals", p && !p.error ? computeTotals(p.value) : computeTotals(parsed));
  end();
}
finish();
```

Feed a stage the old value only when the stage recorded just before it has no `view` or `ignore` (a top-level `ignore` counts for every stage), did not error, and its value is plain data of the shape the stage takes; otherwise pass the new side's own previous value and count the stage as not isolated, as `capture_py.py` does. Record every stage the old side recorded, the first one included: a stage missing from `isolated/new.jsonl` shows up as a failure on every input. `row.checkpoints` uses recorded names, so a stage called more than once per input appears as `name#1`, `name#2`; the Nth call of a stage takes the value recorded just before that call's own entry in `row.checkpoints`. `record.ts` does not list unisolated stages for you: note yourself which stages you could not feed an old value (the first stage always), for the hand-back.

Join `isolated/` with `join.py --split-stages` (`<this skill's folder>/join.py isolated/old.jsonl isolated/new.jsonl --contract isolated/checkpoints.json --inputs isolated/inputs.jsonl --split-stages -o isolated/sweep.jsonl`, then fingerprint and `groups.json` as for `run/`), which writes one record per stage (`<id>@<stage>`): fingerprint keys a record by its first differing stage, so without the split an early bug still hides the later ones even though every stage got correct input. An isolated sweep has no entry check of its own, so `audit.py isolated --main run` checks it against `run/` (which must pass in full on the same contract and inputs) and fails if `isolated/new.jsonl.meta.json` does not say `isolated: true` or the join was made without `--split-stages`. Report both sweeps' groups, and list every not-isolated stage with its reason in your hand-back: a stage that ran unisolated can hide a later bug. `audit.py --handback` prints them as `NOTE not_isolated` (from the Python sidecar; for `record.ts` it reminds you to list them yourself). It fails when a later stage ran unisolated and was never compared on the same input in `run/` or `directed/` (some input where every earlier stage agrees): fix the earlier stage that differs, or add a directed probe where the earlier stages agree. For `record.ts`, every stage after the first counts as unisolated.

### Directed input-handling probes

After the generator sweep, read the old code's input-handling rules (type conversion, missing keys, string normalisation, number limits, error messages) and build a directed batch in `directed/` with its own `directed/inputs.jsonl`: for each rule, include inputs that trigger it plus controls on each side of the trigger, and probe the value representation it handles at its limits (integers past 2^53, characters above U+FFFF, empty and very long strings). Probe the output side the same way: for each formatter (money, dates, padding), cases with controls at its boundaries, such as rounding ties at the largest values the input can carry, the point where the new language switches number notation, and negative or zero values. Put a control just inside each boundary, and choose probe values that reach the formatter unchanged; when an earlier stage already differs on them, the formatter is masked, so say so and feed it known-good values through the isolated sweep. Keep a short rule-to-case list with each probe's and control's id, and say which rules you skipped. Copy `run/checkpoints.json` into `directed/` and run it through the same chain, with the new-side harness pointed at the `directed/` paths (verify on `directed/inputs.jsonl`, capture, join, fingerprint, `groups.json`). If `verify.py` reports a later stage INVISIBLE because most probes stop early, add controls that reach it. Real differences found this way are bugs like any other; note in the hand-back which bugs came from directed cases.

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
- **Bare `NaN` / `Infinity` in malformed rows:** `--tier malformed` intentionally emits bare `NaN` and `Infinity` JSON literals (Python's `json.dumps` output) to catch CLI/parser crashes. A TypeScript harness must either read those rows with a tolerant parser (or replace the bare tokens before feeding the same value to the new code) or record the parse failure as an error checkpoint; a row the reader cannot parse is never a pass.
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
- **Limits:** write a custom generator when inputs are grammar-shaped (SQL, regex, DSLs, ASTs), stateful multi-step protocols, or require cross-field invariants (checksums, date ordering, referential integrity). For Python `match` statements, per-arm tags need each `case` body on its own line; a match with any one-line case body is tagged `->inline` whenever no multi-line body runs, including when no case matches.

## 4. Join and inner-loop check (`join.py`)

```sh
python3 <this skill's folder>/join.py run/old.jsonl run/new.jsonl \
  --contract run/checkpoints.json --inputs run/inputs.jsonl -o run/sweep.jsonl
```

Joins old and new captures by `id` into `fingerprint.py`'s JSONL format:
- stages keep the old capture's recorded return order (so per-item interleaved stages like `parse#1`, `calc#1`, `parse#2`, `calc#2` and inner-before-outer calls stay in causal order), followed by any names only the new side has;
- `--contract` validates checkpoint names and warns on stderr if any name is not in the contract;
- error matching rules (applied identically by `join.py` and `join.py check`, stopping the line at the first error on either side):
  - both sides error with the same string: `expected = actual = {"__error__": msg}`, `error: null` (passes);
  - only new side errors: `error` = new message (fingerprint kind `error`);
  - only old side errors: `expected = {"__error__": old_msg}`, `actual` = new value, `error: null`;
  - both sides error with different strings: `error` = new message;
- `tags` copied from `--inputs` when provided;
- ids missing on either side reported as a warning on stderr.

For the fast inner loop on a single input:

```sh
python3 <this skill's folder>/join.py check run/old.jsonl run/new.jsonl --id item-042 --contract run/checkpoints.json
```

Prints `{stage, field, first_diff_byte, len_old, len_new}` with no payload text (`--id` may be omitted when both files contain a single matching input). When the input matches on every checkpoint, `stage`, `field` and `first_diff_byte` are `null` and both lengths are `0`.

## 5. Audit the full chain (`audit.py`)

```sh
python3 <this skill's folder>/audit.py --handback .
```

`join.py` requires matching `.meta.json` sidecars on both captures and writes `<out>.meta.json`. Run `fingerprint.py run/sweep.jsonl --json --provenance run/sweep.jsonl.meta.json > run/fingerprint.json`, write `run/groups.json` (format in [fingerprint](../fingerprint/SKILL.md)), do the same for `isolated/` and `directed/`, and run `audit.py --handback .` from the work folder. It checks `run/` (normal audit), `isolated/` (audited with `--main run`, requiring `isolated: true`), and `directed/` (normal audit, requiring `inputs_sha` different from `run/`), and fails naming whichever folder is missing or failing. For iterating on a single folder, run `audit.py run` or `audit.py isolated --main run`. Every audit checks every link on disk (contract `why`, passing verify stamp for the current contract hash, verified capture sidecars, exact join file hashes, fingerprint provenance, complete `groups.json` key coverage, and a decision for every warning) and reruns both `verify.py` and `fingerprint.py` so a hand-written stamp or edited `fingerprint.json` cannot pass. Do not hand back until `audit.py --handback .` exits `0`.
