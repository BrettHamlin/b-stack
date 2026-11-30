---
name: checkpoints
description: Propose, verify, capture, and join stage-by-stage checkpoints from an old Python answer key and a new implementation so fingerprint.py can group port or migration failures by bug.
---

# Checkpoints

When porting or migrating a system against an old answer key, record what each pipeline stage returned on both sides and compare stage by stage. This skill proposes candidate checkpoints from the old Python code, checks mechanically that they are deterministic and localized, captures both sides in one format, and joins them into the JSONL that [fingerprint](../fingerprint/SKILL.md) reads.

## Workflow

1. **Propose** (`propose.py`): run the old entry point on a sample of inputs to measure its direct package callees, call counts, output sizes, determinism, and line coverage.
2. **Confirm with `why`**: read each proposed function, write a one-line `why` explaining what stage it represents, and trim or adjust `checkpoints.json`. Code measures, AI explains; no second AI reviewer is needed because step 3 checks the proposal mechanically.
3. **Verify** (`verify.py`): run the old side twice (self-vs-self) and once per checkpoint with a planted perturbation to confirm every checkpoint is deterministic, visible, and localized.
4. **Capture**: run `capture_py.py` on the old side and call `record.ts` at the same stage boundaries on the new side.
5. **Join**: run `join.py` to produce `fingerprint.py`'s JSONL, or `join.py check` for a sub-second single-input diff in the inner loop.

## Contract: `checkpoints.json`

Both sides must emit the same checkpoint names in the same data shape.

```json
{
  "entry": "payroll.run_payroll",
  "input": "record",
  "serialize": {
    "max_depth": 6
  },
  "checkpoints": [
    {"name": "parse", "target": "payroll.parse_record", "why": "Turns raw input text into typed fields"},
    {"name": "totals", "target": "payroll.compute_totals", "why": "Sums line items and tax before rules"}
  ]
}
```

- `entry`: dotted path of the Python function that runs one input (e.g. `payroll.run_payroll`).
- `input`: JSONL field name passed as the single argument to `entry`.
- `checkpoints`: ordered list of `{name, target, why}`. `target` is a dotted function or class-method path on the old side; `name` is the stage name both sides emit; `why` is filled by the agent in one line after reading the function.
- `serialize`: optional settings (`max_depth`, default `6`). Serialization rules (matched by `capture_py.py` and `record.ts`):
  - dict/Map keys sorted by string key;
  - sets sorted by canonical JSON;
  - tuples serialized as arrays;
  - `xml.etree.ElementTree.Element` serialized as `{tag, attrib, text, tail, children}`;
  - bytes serialized as `{"__type__": "bytes", "hex": "..."}`;
  - other objects serialized as `{"__type__": "<ClassName>", ...}` up to `max_depth`, with `<cycle:ClassName>` and `<max_depth:ClassName>` sentinels;
  - finite floats kept as-is (non-finite floats stringified);
  - compact JSON with sorted keys for deterministic output.

## 1. Propose candidates (`propose.py`)

```sh
python3 <this skill's folder>/propose.py --entry payroll.run_payroll sample.jsonl \
  --input-field record --path src --write checkpoints.json
```

Options:
- `--depth N` (default `1`): call depth from `entry` to include (`--depth 2` or higher when `entry` is a thin wrapper).
- `--package PKG`: package prefix to trace (defaults to the top-level package of `--entry`).
- `--json`: emit machine-readable JSON instead of the table.
- `--write FILE`: write a starter `checkpoints.json` with empty `why` fields.

The table reports `order`, `target`, defining `location` (`file:line`), `calls` (`min/median/max` per input), `reach` (share of inputs reaching it), `type`, median `size`, `det` (determinism across two runs), `code%` (share of executed package lines running under it), `flags`, and an empty `why` column.

- **TOO COARSE**: flagged when one candidate covers more than 50% of executed package lines; direct package callees are listed as suggested sub-checkpoints.
- **MONOLITH**: flagged when `entry` calls fewer than 2 package functions at the chosen depth; add seams or refactor into stages first (or inspect deeper with `--depth`).
- **Serialization warnings** (`ser:...`): flags return values containing objects, sets, XML elements, memory addresses (`0x...`), or timestamps.

After running `propose.py --write checkpoints.json`, read each candidate function, fill its `why` field in one line, and drop helper calls that are not real stage boundaries.

## 2. Verify the contract (`verify.py`)

```sh
python3 <this skill's folder>/verify.py checkpoints.json sample.jsonl --path src
```

Runs two mechanical checks:

1. **Self-vs-self**: captures the old side twice and reports `NONDETERMINISTIC` for any checkpoint whose output differs between runs.
2. **Planted change**: for each checkpoint in turn, perturbs its return value (number `+1`, string `+'x'`, list/tuple drops last item, dict drops one key, bool flips, set drops one item, object/Element adds a marker), joins against the clean capture, and checks that the first differing stage is that checkpoint:
   - `OK`: first difference is this checkpoint.
   - `NOT LOCALIZED`: first difference appeared at another checkpoint (wrong order in `checkpoints.json`, or a nested helper listed after its caller).
   - `INVISIBLE`: perturbation produced no difference on any input (never reached or lost in serialization).

Exits `0` only if every checkpoint is `OK`.

## 3. Capture both sides

### Old side (Python: `capture_py.py`)

```sh
python3 <this skill's folder>/capture_py.py checkpoints.json inputs.jsonl --path src -o old.jsonl
```

Writes one JSONL line per input: `{"id": "...", "checkpoints": [{"name": "...", "value": ..., "error": null}]}`. Repeated calls to the same checkpoint within one input are numbered `name#1`, `name#2` in call order. If a checkpoint raises, its error is recorded and that input stops; an exception outside any checkpoint is recorded on `__entry__`.

Monkeypatching limit: `capture_py.py` patches the target attribute on its defining module or class, and also patches every already-loaded module in the target package that imported the same function object by name (`from mod import fn`). Functions captured in closures, stored in data structures before patching, or implemented in C cannot be patched this way.

### New side (TypeScript: `record.ts`)

Import `record.ts` in the new implementation's harness (works in Bun or Node with no external dependencies) and call `checkpoint(name, value)` at each stage boundary with the same names as `checkpoints.json`:

```ts
import { begin, checkpoint, end, setOutput } from "./record.ts";

setOutput("new.jsonl"); // omit to write to stdout
for (const item of inputs) {
  begin(item.id);
  const parsed = parseRecord(item.record);
  checkpoint("parse", parsed);
  const totals = computeTotals(parsed);
  checkpoint("totals", totals);
  end();
}
```

Pass an error string as the third argument (`checkpoint("totals", null, err.message)`) and stop that input when a stage throws.

## 4. Join and inner-loop check (`join.py`)

```sh
python3 <this skill's folder>/join.py old.jsonl new.jsonl \
  --contract checkpoints.json --inputs inputs.jsonl -o sweep.jsonl
```

Joins old and new captures by `id` into `fingerprint.py`'s JSONL format:
- stages ordered by `checkpoints.json` (`name#n` kept in call order);
- `expected` from old, `actual` from new, `error` carried over, stopping each line after the first error;
- `tags` copied from `--inputs` when provided;
- ids missing on either side reported as a warning on stderr.

For the fast inner loop on a single input:

```sh
python3 <this skill's folder>/join.py check old.jsonl new.jsonl --id item-042 --contract checkpoints.json
```

Prints `{stage, field, first_diff_byte, len_old, len_new}` with no payload text (`--id` may be omitted when both files contain a single matching input).
