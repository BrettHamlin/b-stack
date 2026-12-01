---
name: fingerprint
description: Group large batches of differential-test, port, replay, or migration failures against an answer key into stable bug fingerprints before assigning fixes, so one worker is sent per bug instead of per failure.
---

# Fingerprint

When a large batch of checks fails against an answer key (porting a library or system to a new language, differential tests, production traffic replay, or migration checks), sort the failures into bugs before anyone fixes them. A fingerprint is a short key describing what went wrong without the details of one input, so one bug produces the same key wherever it hits. Group failures by key and send one worker per group, not per failure.

## Before the first sweep: derive the signal from the old code

Before running the first sweep, derive the checkpoints and feature tags from the old code:

- **Checkpoints:** use the [checkpoints](../checkpoints/SKILL.md) skill to derive and verify stage boundaries from the old code: propose candidates (`propose.py` for Python, or list stages by hand for other languages), confirm them with a one-line `why`, verify determinism and localization (`verify.py --path` or `verify.py --cmd`), capture both sides (`capture_py.py`, `record.ts`, `record.swift`, `record.kt`, or another conformant recorder), join them (`join.py`), add the isolated-stage sweep and directed probes, and check the hand-back with `audit.py --handback` (for non-Python `--cmd` old sides, `audit.py` discloses coverage status on the `AUDIT PASS` line; reviewers read `cmd` and `cmd_cwd` in `run/checkpoints.json.verified.json`). If `propose.py` flags `MONOLITH` (or a non-Python pipeline has fewer than 2 stage boundaries), add seams or refactor the old code into stages before porting it.
- **Tags:** list the old code's branch conditions (each `if` or `match` on input data, such as leap year, daylight-saving transition, or remote zip). Each condition becomes a feature tag the generator must attach to matching inputs and a feature the generator must be able to produce. When using the shared generator (`generator/generate.py` in [checkpoints](../checkpoints/SKILL.md)), its automatic `br:` (old-code branch) and `err:` (exception site) tags count as tags only when `inputs.jsonl.meta.json` has `coverage_mode` set to `python_trace` or `coverage_cmd` (when `coverage_mode` is `none`, rows are untagged).
- **Confirm with coverage:** check the line and branch coverage in `capture_py.py`'s `old.jsonl.meta.json` sidecar (or your old language's coverage tool, such as `NODE_V8_COVERAGE` + `coverage_v8.py` or a project-local tool for TypeScript, `llvm-cov` for Swift, or JaCoCo/Kover for Kotlin) after a sweep. Any uncovered branch or line is a trigger the generator does not make yet; widen the generator until those branches are hit. Coverage shows where you are blind, not that you can see (the same line can behave differently on different inputs).
- **What this cannot find:** differences introduced by the new language or its libraries (rounding, date libraries, regex engines) have no branch in the old code; they show up only as failure clusters in the AI-reads-the-groups step. Coverage and branch lists also cannot know which inputs matter most to the business; a person decides that.

## 1. The goal

One bug should give one fingerprint, even though every input and output differs.

Test of a good key: would a different input hitting the same bug get the same fingerprint?

## 2. Three questions per failure

Answer three questions for each failing input:

1. **WHERE did it first go wrong:** the stage (checkpoint), then the field or position inside it. Only the first wrong stage counts; everything after it is "can't tell", because it was given wrong input.
2. **WHAT KIND of wrong:** crash or error type; missing, extra, or changed; for numbers, the size and direction of the gap ("1 hour early", "1 cent high", "x100"); or the same value in a different format.
3. **WHAT the failing inputs share:** the trigger (leap day, empty table cell, remote zip code). The generator should tag each input with the features it contains (or use the shared generator's automatic `br:`/`err:` branch tags from [checkpoints](../checkpoints/SKILL.md) when `inputs.jsonl.meta.json` reports `coverage_mode` `python_trace` or `coverage_cmd`); tags far more common among failures than among passes are the likely trigger (the script lists up to 3 per group whose failure rate beats their pass rate by at least 5 points).

Then drop anything specific to one input (actual values, ids, text, exact lengths), keeping only what repeats every time the bug hits. Bucket numeric details (offset bucket, gap size) so near-identical failures do not split into separate groups.

## 3. Code makes the key, AI reads the groups

Code computes the key for every failure: it is fast, free, and stable, so the same bug gets the same key on every run and a coordinator can tell a new bug from one already assigned.

AI then works on the few dozen groups:

- names the pattern,
- merges groups the key split wrongly (for example, 1 hour early and 1 hour late on daylight-saving dates are probably one bug),
- spots triggers the tags missed, and
- writes each worker's brief: the stage and field, the shortest example's id with the exact old and new values, the trigger (checked by a script against every member of the group, single-key groups included, and against passing inputs; report `checked=N, misses=M` per group and per sweep, normal, isolated and directed, loading each group's member ids from its fingerprint output rather than assigning members by the trigger itself), and the file and function in the old code where the rule lives (for a bad-input failure, both where the input is decoded and where it's rejected). Say what differs, not how to fix it; the worker reads the rule and verifies the fix.

AI never assigns the key itself, because its labels vary from run to run.

## 4. Fingerprints are a best guess, and that's fine

- **One group can hide two bugs:** after the fix, the group shrinks instead of vanishing; the leftovers become their own group.
- **Two groups can be one bug:** both vanish after one fix; some wasted work, nothing broken.

The sweep reruns after every fix, so grouping mistakes correct themselves. Start coarse; split a group only when a fix leaves leftovers. When you read a key as holding more than one cause, check each input against each cause's trigger before handing it out, give each cause its own brief (one example with both outcomes, and its rule's location), and give the worker the ids you couldn't place.

## 5. Reading the next sweep

Two kinds of run do two jobs. A **fresh batch** (new random inputs) finds bugs nobody has seen. A **rerun** of the previous batch (same seed, same ids) on the fixed code judges a fix: only a rerun can show what happened to the same inputs. After each fix, do both.

- **Parallel work:** groups whose first wrong stage differs are independent; a group that matched at stage N cannot be fixed by a change to stage N. Groups at the same stage can run in parallel in separate worktrees, with the full test suite and a sweep rerun on main after every merge.
- **Masking versus regression:** when a new group appears after a fix, rerun the previous batch and check where its inputs were before the fix. If they all came from groups that failed earlier in the pipeline (later stages were "can't tell"), it is **masking**: a hidden bug uncovered, which is progress. If any of them passed completely before, or used to match at this stage and failed only later, it is a **regression**: reject the fix.

## 6. Worked example

Consider a date-and-time library port with one stage (`convert`) returning `{epoch_s, iso}`. A sweep finds four failure patterns: timestamps 1 hour early (`-3600s`) or 1 hour late (`+3600s`) on daylight-saving transition dates, timestamps 1 day late (`+86400s`) on Feb 29, and the same instant formatted with `+00:00` instead of `Z`.

Code produces four keys:

| Count | Key | Shortest | Over-represented tags |
|---|---|---|---|
| 142 | `convert \| epoch_s \| changed \| -3000` | `dt-019` | `dst-spring (100% vs 2%)` |
| 128 | `convert \| epoch_s \| changed \| +3000` | `dt-044` | `dst-fall (100% vs 2%)` |
| 64 | `convert \| epoch_s \| changed \| +80000` | `dt-108` | `leap-day (100% vs 1%)` |
| 51 | `convert \| iso \| format-only \| utc-suffix` | `dt-003` | `utc (100% vs 15%)` |

AI reads the four groups and merges the two daylight-saving keys (`-3000` on `dst-spring` and `+3000` on `dst-fall`) into one DST-offset bug, leaving 3 groups to assign:

1. **DST transition offset** (`-3000` + `+3000`, 270 failures, shortest `dt-019` and `dt-044`).
2. **Leap-day 1-day shift** (`+80000`, 64 failures, shortest `dt-108`).
3. **UTC suffix formatting** (`+00:00` vs `Z`, 51 failures, shortest `dt-003`).

## 7. Grouping-health warnings

When run with previous sweeps, `fingerprint.py` reports warnings when the grouping itself needs adjustment. SPLIT, MERGE and masking versus regression compare the same inputs, so they need a rerun of the previous batch; against a fresh batch the script prints INPUTS DIFFER and skips them, because a group's count changes by chance when the inputs change.

- **STUCK** (key present in N consecutive runs, default 3): the script can't tell which runs came after a fix, so choose the `--since` files yourself and pass only runs taken after a fix for that key merged, since a key still waiting for its worker is supposed to be there. Then it means the key is probably too coarse or the fix is wrong. Inspect the failing examples; either split the key on a finer field or revisit the fix.
- **SPLIT** (key count dropped since the previous run without reaching 0): the leftovers are probably a second bug hidden under the same key. Split the key or inspect the remaining shortest example as a new bug.
- **MERGE** (two or more keys went to 0 in the same run): they were probably one bug that the key split apart. Merge them in the grouping rules if the pattern recurs. Judging whether a proposed merge is right stays with a reviewer from another model family or a person.
- **TOO FINE** (more than 50 keys each with count 1 or 2): the key probably still holds input-specific detail (an unbucketed number, raw text, or id). Coarsen or bucket the leaking field.
- **INPUTS DIFFER** (the previous run's ids aren't the current run's ids): rerun the previous batch with the same seed to compare.
- **PROPORTIONAL** (two or more keys on one stage and field where most of each key's inputs share one `actual / expected` ratio, within 1%): a gap that grows with the value, like "10% too high", lands in a different gap bucket for every size of value. They are probably one bug. A ratio of `0` (the new side gives 0, such as a discount it never applies) is the same pattern. This one needs no history.
- **SHIFTED** (two or more `changed` string keys on one stage and field with the same length gap, differing only in offset bucket): a fixed-length insertion or deletion that lands at different positions in the string (such as a changed HTML tag around footnotes) splits across offset buckets. `len=0` counts too, because padded or fixed-width output (a right-aligned amount missing its comma) keeps the length while the difference moves. Same-length edits are weaker evidence of one bug, so check every affected input by script before accepting the merge.
- **UNIVERSAL** (one key covering at least 95% of all inputs): every input fails the same way, which is usually a global difference (a setting, a header) or noise in the checkpoint. Check the checkpoint's `view` and `ignore` rules before assigning a worker.

Two cases no key can get right from one failure, so expect them and let the next rerun sort them out:

- **A proportional bug and a constant-gap bug on the same field can share a bucket.** A 10% error on 36,000 and a +3,600 error both key as `+3000`. After the larger bug's fix, the leftovers show up as SPLIT.
- **An input with two bugs on the same field gets a mixed key.** Fixing either bug moves it to the other's group.

## Running the script

End-to-end pipeline with [checkpoints](../checkpoints/SKILL.md), run from the work folder (`run/`, `isolated/`, `directed/`):

```sh
# old recorder + new recorder (capture_py.py, record.ts, record.swift, record.kt, ...) -> join.py -> fingerprint.py -> groups.json -> audit.py
# old side writes run/old.jsonl (and run/old.jsonl.meta.json), e.g. capture_py.py or the verified --cmd harness
# new side writes run/new.jsonl (and run/new.jsonl.meta.json) using record.ts, record.swift, record.kt, or capture_py.py
python3 <checkpoints skill folder>/join.py run/old.jsonl run/new.jsonl --contract run/checkpoints.json --inputs run/inputs.jsonl -o run/sweep.jsonl
python3 <this skill's folder>/fingerprint.py run/sweep.jsonl --json --provenance run/sweep.jsonl.meta.json > run/fingerprint.json
# write run/groups.json, repeat for isolated/ and directed/, then verify the full work folder before handing back:
python3 <checkpoints skill folder>/audit.py --handback .
```

### `groups.json` format (AI-reads-the-groups output)

When handing out work from a fingerprint run, write `groups.json` so `audit.py` can verify every key and every warning was addressed:

```json
{
  "groups": [
    {"name": "dst-offset", "keys": ["convert | epoch_s | changed | -3000", "convert | epoch_s | changed | +3000"], "brief": "DST transition shifts epoch by 1 hour"}
  ],
  "warnings": [
    {"warning_type": "PROPORTIONAL", "keys": ["calc | total | changed | +100", "calc | total | changed | +2000"], "decision": "accept", "reason": "All inputs share x1.1 ratio", "checked_inputs": 140, "unexplained_ids": []}
  ]
}
```

- Every key in `fingerprint.json` must appear in **exactly one** entry in `groups` (each with non-empty `name`, `keys`, and `brief`).
- Every `PROPORTIONAL`, `SHIFTED`, `UNIVERSAL`, `STUCK`, `SPLIT`, or `MERGE` warning in `fingerprint.json` must have a matching entry in `warnings` with `decision` (`"accept"` or `"reject"`) and a non-empty `reason`.
- Every `decision: "accept"` must show by script, on every affected input, that the stated cause explains the whole difference: apply only the change the cause predicts to the old output and compare the full result with the new output, so a second difference in the same field can't hide behind the first. Include `checked_inputs` (>= the total count of its keys in `fingerprint.json`) and `unexplained_ids` (list, may be empty). If `unexplained_ids` is non-empty, place those ids in their own group (`{"name": ..., "keys": [], "ids": [...], "brief": ...}`).
- Do not hand back until `audit.py --handback .` passes (`audit.py` checks `run/`, `isolated/`, and `directed/` and reruns both `verify.py` and `fingerprint.py`, so an edited `fingerprint.json` or hand-written verify stamp cannot pass).

### The hand-back

Take every number and every "matches" claim from this run's files (`fingerprint.json`, the captures), not from memory or an earlier run. Include both the items below and the [checkpoints hand-back checklist](../checkpoints/SKILL.md#hand-back-checklist-items-audit-pass-does-not-check) (shipped-tool counts, non-Python old-side coverage, recorded-only stages, and directed rule-to-case list) alongside the groups:

- **Masking & isolated sweep:** for each group, name the later groups it can hide, with a count per pair from the isolated sweep (of the inputs that first fail on A, how many also fail on B), and report both the normal sweep's groups and the isolated-stage sweep's groups (noting any stage that could not be isolated, and any input whose old value couldn't reach the new side exactly, such as a number the new language rounds when it parses; leave those out of isolated counts). Say which inputs never reach the later stages (the old code rejects them first), so the later stages' clean results only cover the rest.
- **Coverage:** report `lines_hit/lines_total`, `branches_hit/branches_total`, and the uncovered `file:line` locations from `old.jsonl.meta.json` when verify used `--path` (measured by audit), or, for any `--cmd` old side, from the old language's coverage tool (`AUDIT PASS` says whether the sidecar's coverage was command-reported or absent; see [checkpoints](../checkpoints/SKILL.md)).
- **Recorded-only stages:** list any checkpoint whose verify stamp recorded `perturbation: "recorded"` (visible and deterministic only; localization not proved downstream).
- **Directed probes & not covered:** note which bugs came from directed input-handling batches, what the sweep's inputs never produce (value ranges, shapes, characters), and any trigger found by reading examples rather than by a tag. A case probed by hand outside an audited sweep is listed as probed, not covered. Don't set a difference aside as out of scope unless the task or contract says so; quote where it does, and say whether the difference reaches the program's output. When a crash stops a batch, give how many inputs the original run answered out of the total.

Later runs, with history:

```sh
mkdir -p history
cp run/fingerprint.json history/run1.json     # before rerunning: the next command overwrites run/fingerprint.json
python3 <this skill's folder>/fingerprint.py run/sweep.jsonl --json --provenance run/sweep.jsonl.meta.json \
  --since history/run1.json > run/fingerprint.json
python3 <this skill's folder>/fingerprint.py run/sweep.jsonl --since history/run1.json --since history/run2.json
```

Keep each earlier run outside `run/` until the audit passes: the provenance records every `--since` file and `audit.py` reloads them, so a deleted or overwritten history file fails the hand-back.

`selftest.py` is this script's own answer key: it plants known bugs in a random pipeline, checks the grouping against them, and fingerprints any check that fails (`python3 <this skill's folder>/selftest.py [seed]`, exit 1 on a failure). Run it after changing `fingerprint.py`.

Input is JSONL on stdin or from a file path (`sweep.jsonl`, produced by `join.py` from `old.jsonl` and `new.jsonl`, not hand-written): for each input, `join.py` pairs each stage's expected and actual outputs into one line. If a stage raises, put the error in `error` and stop that line there; later stages are "can't tell". Emit money as integer cents and other exact quantities as integers, so float noise doesn't reach the key. Each line has:

```json
{"id": "dt-019", "tags": ["dst-spring"], "stages": [{"name": "convert", "expected": {"epoch_s": 1710057600}, "actual": {"epoch_s": 1710054000}, "error": null}]}
```

Stages are in pipeline order. A line where every stage has no error and `expected` matches `actual` is a pass.

Key format: `stage | field | kind | detail`. A per-item stage recorded as `price#1`, `price#2`, ... keys as `price`, so one bug keys the same whichever item it hit; each group's `first_stage` keeps the exact `#n` per input, which the masking check uses to order per-item stages by call.

- `kind` is `error`, `missing`, `extra`, `format-only`, or `changed`.
- `format-only` fires when raw values differ but match after simple normalisation. It is still a failure (the value is right, its representation isn't, and `"42"` for `42` is often a real type bug in a port), but usually a different bug from a wrong value: ISO UTC suffix (`+00:00` or `-00:00` to `Z`), whitespace normalisation (CRLF to LF, trim, collapse spaces and tabs), or numeric format equivalence (`"1.50"` vs `"1.5"`, `"42"` vs `42`).
- Number `detail` uses an exact power-of-10 ratio (`x10`, `x100`, `x0.01`, ...) or sign flip (`x-1`) when exact, otherwise the signed gap bucketed to its leading digit (`+0.01`, `-3000`).
- String `detail` uses the first-differing offset bucket (`0-15`, `16-63`, `64-255`, `256+`, or `end` when one string is a prefix of the other, so a truncation keys the same at any length) and the bucketed length gap (`len=0`, `len+1`, `len-10`).
- For each NEW group, `since` counts its inputs as `masking` (failed last run at an earlier stage), `regression` (passed last run, or failed at a later stage, so this stage used to match), `same_stage` (failed here before, in a different way), or `unknown` (not in the previous run).
- `--since FILE` may be passed one or more times in chronological order. Each file is either a single `--json` run object (`{...}`) or a history file containing a JSON array of previous `--json` run objects in chronological order (`[run1, run2, ...]`). `NEW`/`SEEN` and masking/regression compare against the most recent previous run; `STUCK`, `SPLIT`, `MERGE`, and `TOO FINE` use the full history (`--stuck-runs N`, default 3; `--too-fine N`, default 50).
