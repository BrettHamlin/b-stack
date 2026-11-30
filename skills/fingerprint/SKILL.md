---
name: fingerprint
description: Group large batches of differential-test, port, replay, or migration failures against an answer key into stable bug fingerprints before assigning fixes, so one worker is sent per bug instead of per failure.
---

# Fingerprint

When a large batch of checks fails against an answer key (porting a library or system to a new language, differential tests, production traffic replay, or migration checks), sort the failures into bugs before anyone fixes them. A fingerprint is a short key describing what went wrong without the details of one input, so one bug produces the same key wherever it hits. Group failures by key and send one worker per group, not per failure.

## 1. The goal

One bug should give one fingerprint, even though every input and output differs.

Test of a good key: would a different input hitting the same bug get the same fingerprint?

## 2. Three questions per failure

Answer three questions for each failing input:

1. **WHERE did it first go wrong:** the stage (checkpoint), then the field or position inside it. Only the first wrong stage counts; everything after it is "can't tell", because it was given wrong input.
2. **WHAT KIND of wrong:** crash or error type; missing, extra, or changed; for numbers, the size and direction of the gap ("1 hour early", "1 cent high", "x100"); or the same value in a different format.
3. **WHAT the failing inputs share:** the trigger (leap day, empty table cell, remote zip code). The generator should tag each input with the features it contains; tags far more common among failures than among passes are the likely trigger.

Then drop anything specific to one input (actual values, ids, text, exact lengths), keeping only what repeats every time the bug hits. Bucket numeric details (offset bucket, gap size) so near-identical failures do not split into separate groups.

## 3. Code makes the key, AI reads the groups

Code computes the key for every failure: it is fast, free, and stable, so the same bug gets the same key on every run and a coordinator can tell a new bug from one already assigned.

AI then works on the few dozen groups:

- names the pattern,
- merges groups the key split wrongly (for example, 1 hour early and 1 hour late on daylight-saving dates are probably one bug),
- spots triggers the tags missed, and
- writes each worker's brief from the group's shortest example.

AI never assigns the key itself, because its labels vary from run to run.

## 4. Fingerprints are a best guess, and that's fine

- **One group can hide two bugs:** after the fix, the group shrinks instead of vanishing; the leftovers become their own group.
- **Two groups can be one bug:** both vanish after one fix; some wasted work, nothing broken.

The sweep reruns after every fix, so grouping mistakes correct themselves. Start coarse; split a group only when a fix leaves leftovers.

## 5. Reading the next sweep

- **Parallel work:** groups whose first wrong stage differs are independent; a group that matched at stage N cannot be fixed by a change to stage N. Groups at the same stage can run in parallel in separate worktrees, with the full test suite and a sweep rerun on main after every merge.
- **Masking versus regression:** when a new group appears after a fix, check where its inputs were before the fix. If they all came from groups that failed earlier in the pipeline (later stages were "can't tell"), it is **masking**: a hidden bug uncovered, which is progress. If any of them passed completely before, it is a **regression**: reject the fix.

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

## Running the script

```sh
python3 <this skill's folder>/fingerprint.py sweep.jsonl
python3 <this skill's folder>/fingerprint.py sweep.jsonl --json > run1.json
python3 <this skill's folder>/fingerprint.py sweep2.jsonl --since run1.json
```

Input is JSONL on stdin or from a file path. Each line has:

```json
{"id": "dt-019", "tags": ["dst-spring"], "stages": [{"name": "convert", "expected": {"epoch_s": 1710057600}, "actual": {"epoch_s": 1710054000}, "error": null}]}
```

Stages are in pipeline order. A line where every stage has no error and `expected` matches `actual` is a pass.

Key format: `stage | field | kind | detail`.

- `kind` is `error`, `missing`, `extra`, `format-only`, or `changed`.
- `format-only` fires when raw values differ but match after simple normalisation: ISO UTC suffix (`+00:00` or `-00:00` to `Z`), whitespace normalisation (CRLF to LF, trim, collapse spaces and tabs), or numeric format equivalence (`"1.50"` vs `"1.5"`, `"42"` vs `42`).
- Number `detail` uses an exact power-of-10 ratio (`x10`, `x100`, `x0.01`, ...) or sign flip (`x-1`) when exact, otherwise the signed gap bucketed to its leading digit (`+0.01`, `-3000`).
- String `detail` uses the first-differing offset bucket (`0-15`, `16-63`, `64-255`, `256+`) and the bucketed length gap (`len=0`, `len+1`, `len-10`).
- `--since previous.json` marks each group `SEEN` or `NEW` and counts how many of a `NEW` group's ids came from a failing group last run (`masking`) versus passing last run (`regression`).
