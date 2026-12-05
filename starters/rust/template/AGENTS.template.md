# <App name>: agent instructions

## Before you change code

- Crates and their dependencies come from the module shape (`arch/shape.toml`, the owner's). A crate's role is its folder: `crates/core`, `crates/features/<name>`, `crates/platform/<name>`, `crates/app`. To add a feature, create `crates/features/<name>/` with `[lints] workspace = true` in its `Cargo.toml`, and declare the dependencies its role allows. Don't edit the root `Cargo.toml`, `arch/`, `clippy.toml` or `deny.toml`: the gates fail if a crate is outside the shape. A link the shape doesn't allow is outside it: stop and report.
- Use the existing approved APIs for <persistence, networking, time, background work>. Don't introduce a second way to do the same thing.
- Pass dependencies in as parameters and traits. Real services are created in one place only: the app crate.
- Add a feature with `python3 scripts/new_feature.py <name>`: it creates the crate, its feature-map entry and a journey to write. Its test and journey fail until you write them.
- **Tests have a budget, fixed before any feature code.** Before generating or writing a feature's code, agree its behaviors, the rules it must follow (from the request; under full-send, the numbered rules in the spec the answer key was written from). Their count sets the budget: 1 to 3 behaviors, one journey and one test; 4 to 7, one journey and two tests; 8 or more, one journey and four tests, never more. Once the feature's map entry exists (`new_feature.py` writes it, where the starter has it), record them as one-line strings in `behaviors = [...]` at the top of `feature-map/<id>.toml`, before any `[[journeys]]` (in TOML a key after a table header belongs to that table). The tests gate counts each feature's tests and journeys against its budget (`scripts/budget.py`), and fails while `behaviors` is empty. Features that share a crate share their budgets, and tests outside the feature crates (core, platform, the app's own tests, not its journeys) spend what the features' budgets leave. A test is one test function (`#[test]`, one proptest, or one doc-comment example) wherever the feature adds it, logic or platform; the property test is one. Choose the tests that matter most; a reviewer can't ask for more. If a feature can't be checked within its budget, stop and report. A behavior that needs a second starting state is checked by a test, not a second journey. A real bug fix adds exactly one regression test outside the budget: run it against the code before and after the fix; it must fail before and pass after. Record it as a `[[regressions]]` table with `test` (the name the test runner shows, as `cargo test -- --list` shows it) and `fixes` (the bug it caught). The example feature is held at the journeys and tests it ships with (`arch/test-budget.toml`, code-owned); don't copy their number.
- Each feature is a crate in `crates/features/<name>`: `no_std` logic, a trait for each thing it needs from outside (implemented in a platform crate), the tests its budget allows in its `tests/` folder (the property test, random sequences checked against a model of the spec written from the spec, is one of them), a `feature-map/<id>.toml` entry, and journeys in `crates/app/tests/journeys.rs` that run the built app and prove it works (one per feature, in its budget).

## Checks

```sh
python3 scripts/check.py        # compiler, clippy, deny, arch, settings, tests, verify, release: all must PASS
python3 scripts/package.py      # the release binary, checked and launched once
```

Run it before handing back. If it stops because the cache folder is unavailable (e.g. an external drive isn't mounted), report that; don't build elsewhere. A failure names the rule and how to fix it.

`verify` runs every feature-map journey against the built app and writes each one's output to `.build/evidence/latest/evidence.md`; `release` runs them against the release build. For behaviour changes, read it and include its path in your report. The verify skill (`.agents/skills/verify/SKILL.md`) says how to prove and explore a feature.

## Never weaken enforcement

Never suppress, disable, weaken or bypass a check. That includes lint attributes (`#[allow]`, `#[expect]`), `unsafe`, `#[ignore]`, and editing `Cargo.toml` (root), `arch/`, `clippy.toml`, `deny.toml`, `rust-toolchain.toml`, `tools.toml`, `.cargo/`, `scripts/`, or CI. The settings gate compares the settings in effect with `arch/settings.json`; never change both to get a change through.

**If the right fix isn't possible within the rules, stop and report:** what you were trying to do, which rule blocks it, and what you'd change. A clear report is a successful outcome.

## Don't write unrequested docs

No new markdown files, rule files or explanatory comments unless asked. Comments are for what code can't express.
