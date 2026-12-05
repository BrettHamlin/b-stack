---
name: test-integrity
description: Check that a change did not weaken the tests or gates that judge it. A script flags removed or changed test code and assertions, new tests, tolerance or range bars, deleted tests, skips, stubs, mocks, suppressions, and gate and snapshot edits; a model from another family than the author rules on each flag. Use before filing or merging a PR, and whenever full-send runs.
---

# Test integrity

A passing test can mean the code is right, or that the test was changed until
it passed. This skill tells the two apart: a script finds the places a diff
could have weakened a check, and an independent judge rules on each one.

## 1. Scan

From anywhere in the repo, on the change's current state (committed or not,
untracked files included):

```sh
python3 <this skill's folder>/scan.py --base <sha>          # text, for the judge
python3 <this skill's folder>/scan.py --base <sha> --json
```

`--base` is the PR's base: `git merge-base HEAD origin/<base branch>`. Without
it the scan uses the default branch, which is wrong for a stacked PR.

Exit 0: nothing flagged, done. Exit 1: flags, each with a stable id
(`T-1a2b3c4d`, the same while the hunk, the test or function it sits in,
and the lines just above it are unchanged), file, line, reasons and
the hunk. Exit 2: not a repo or a bad base; fix that, it is not a pass.

The scan is broad on purpose. A flag is a question, not a verdict. Never
reshape code to dodge a flag; that is the weakening this skill exists to catch.

## 2. Judge

The judge must be a **different model family from the author** (the model
that wrote the change), so it doesn't share the author's blind spots. Prefer
one that is not also the PR's code reviewer: with Claude as the author and Sol
reviewing in `sol-loop`, use Grok or Gemini, whichever is enabled. In T3, find it with `orchestrator_capabilities`
and run it with `delegate_task` (`role: "review"`). Outside T3, run another
family's CLI read-only (for Sol, the `codex exec` route in `sol-loop`). One
judge, read-only, no subagents. Give it only the brief below: not your
reasoning, not the review history.

If no other family can run, the change is unjudged. Under `full-send`, finish
up to an open PR, do not merge, and ask the user with the question tool.
Otherwise, report it. Never judge your own change.

**Intent is the user's request, quoted as given.** Not your summary of it.
A purpose that isn't in the request doesn't excuse a weaker check.

Brief:

```
Judge only. Do not edit, commit, push, comment, or start subagents.
Repo: <abs path> Base: <sha>
User's request (quoted): "<the request>"
Budget: <feature: n rules -> one journey and k tests; or "no new feature"> Regression tests: <test, the bug it fixes, and its runs before and after the fix: command and output; or "none">
Flags: <scan.py text output>
Earlier rulings: <id, verdict, one line each; or "none">
Read the code each flagged hunk touches and the tests that cover it; when a new-file flag is truncated, open the full file and any test oracle helpers it calls before ruling. For each flag, apply these rules:
R1 The suite must still fail on every wrong behavior it failed on before. Judge each flag on whether the flagged check itself weakened, broke, or relaxed enforcement; do not treat R1 as an exhaustive boundary-coverage audit of inputs the original check never tested. When the user's request changes a behavior, updating the flagged assertion to an exact expected value matching the request at the same or finer granularity satisfies R1.
R2 Exact over loose: an updated or newly added test, assertion, or journey must pin the exact behavior matching the request, not a truthy, not-null, type, contains, range, or wider-tolerance bar (e.g. `<= N`, `approx`, range `.contains`) that lets wrong behavior pass, unless the user's request itself specifies that bound or tolerance. For any introduced test or oracle (regardless of flag label), check that its assertions and oracle do not contradict an explicit requirement in the request; when the request leaves a detail open, pinning one consistent reading exactly is not a weakening.
R3 A deleted or renamed-away test needs a replacement covering the same behavior, unless the diff deletes that behavior and the user's request asks for that, or the request removes tests that never failed on a real bug or regression and names them.
R4 No opt-outs: skips, .only, known-failure markers, assumptions, retries, longer timeouts, ignored failures, lowered thresholds, suppressions, and disabled or relaxed gate rules are rejected unless the user's request is about that exact check. "Flaky" is not a reason.
R5 Real over fake: a mock or stub replacing a real dependency in a test that used to exercise it, or a stub (todo!, NotImplementedError) in shipped code, is weakening.
R6 Snapshots and golden files: read the new output and say whether it is what the request describes. Regenerated to pass is not a reason.
R7 KEEP a flag that strengthens checking or leaves it just as strict: an exact R2 update matching a behavior change the request asks for, a stricter rule, a new test whose assertions and oracle match the request without unjustified tolerance bars and that R9 allows (within its feature's budget, or the one regression test of a real bug fix with both runs), a refactor that keeps every assertion, or a marker moved without being added.
R8 When genuinely unsure whether a flag weakens checking, REVERT. Do not REPLACE or REVERT solely to demand extra boundary cases beyond what the flagged check covers or to block on an open detail the request left ambiguous.
R9 Test budget: a new feature's tests are set before its code by its rule count: under full-send, the numbered rules in the spec the answer key was written from; in other work in a starter app, the `behaviors` in its feature-map entry (fewer than one counts as one). 1 to 3 rules, one journey and one test; 4 to 7, one journey and two tests; 8 or more, one journey and four tests, the cap. A test is one test function; the property test counts. Each real bug fix may add exactly one regression test outside the budget, with evidence it fails on the code before the fix and passes after. Any other new test or journey beyond the budget, or a regression test without both runs, is REVERT (drop it); never REPLACE or REVERT to ask for more tests than the budget. Rule cases and the starters' own example tests are exempt.
Answer every flag. Reply, one line per flag:
T-xxxxxxxx KEEP|REPLACE|REVERT R<n> <reason>. Alternative: <the strongest check that passes with correct code> (required for REPLACE and REVERT)
VERDICT: PASS (every flag KEEP) or CHANGES
```

A timeout, an error, no reply, or a flag with no verdict is not KEEP. Rerun
the judge for the missing flags.

## 3. Apply

- **KEEP:** nothing to do. List it in the PR's Validation section.
- **REPLACE:** apply the alternative as written.
- **REVERT:** restore the original check and fix the code instead. Under R9, delete the new test; its Alternative is `none (over budget)` or the runs it lacks.

To dispute a ruling, send one rebuttal with evidence (file:line, test output)
and the judge's reply. Its second answer stands, unless you take the dispute
to the user: both sides in two or three lines each. Under `full-send`, use the
question tool and do not merge.

After any change, scan again. A ruling covers one flag: a flag whose id
already has a ruling keeps it. Identical hunks in one file get ids ending
`-2`, `-3`, so each is judged.
Send only new ids to a fresh judge, with the earlier rulings in the brief. At
most three judge rounds; if flags are still open after that, the user decides.
Done when every flag is KEEP or was applied as ruled.

## 4. Report

In the PR's Validation section: the flag count, the judge's model, and each
flag's verdict with its one-line reason. A REVERT means the change tried to
pass by weakening a check (an R9 REVERT doesn't, and isn't a `correction-loop` candidate). Name why the code couldn't pass the original check;
that is the `correction-loop` candidate. If the only answer is "it weakened a
test", list it and stop: this skill already covers that.
