# <App name>: agent instructions

## Before you change code

- Packages and their dependencies come from the module shape (`arch/shape.json`, the owner's). A package's role is its folder: `packages/contracts` (types and schemas shared across processes), `packages/features/<name>` (logic), `packages/platform/<name>` (real I/O), `apps/desktop` (Electron's main process and preload), `apps/web` (the renderer), `packages/fixtures` (test setup for journeys). To add a feature, run `python3 scripts/new_feature.py <name>`: it creates the package with a test, its feature-map entry and a journey; the test and the journey fail until you write them. `python3 scripts/check.py` installs what a package declares. Don't edit the root `package.json`, `pnpm-workspace.yaml`, `vite.config.ts`, `tsconfig.*.json` or `arch/`: the gates fail if a package is outside the shape. A link the shape doesn't allow is outside it: stop and report.
- Use the existing approved APIs for <persistence, networking, time, background work>. Don't introduce a second way to do the same thing.
- Dependencies are Effect services: a feature declares what it needs (`Context.Service`), a platform package implements it (a `Layer`), and the composition roots (`apps/desktop/src/main.ts`, `apps/web/src/main.tsx`) provide the real ones. The renderer reaches the main process only through the preload's bridge, typed in `packages/contracts/src/ipc.ts` (create it when the app first needs one).
- **Tests have a budget, fixed before any feature code.** Before generating or writing a feature's code, agree its behaviors, the rules it must follow (from the request; under full-send, the numbered rules in the spec the answer key was written from). Their count sets the budget: 1 to 3 behaviors, one journey and one test; 4 to 7, one journey and two tests; 8 or more, one journey and four tests, never more. Once the feature's map entry exists (`new_feature.py` writes it, where the starter has it), record them as one-line strings in `behaviors = [...]` at the top of `feature-map/<id>.toml`, before any `[[journeys]]` (in TOML a key after a table header belongs to that table). The tests gate counts each feature's tests and journeys against its budget (`scripts/budget.py`), and fails while `behaviors` is empty. Features that share a package share their budgets, and tests outside the feature packages (contracts, fixtures, platform, the apps' own tests) spend what the features' budgets leave. A test is one test function (`it`, `it.effect` or `test`; an `.each` is one, however many rows) wherever the feature adds it, logic or platform; the property test is one. Choose the tests that matter most; a reviewer can't ask for more. If a feature can't be checked within its budget, stop and report. A behavior that needs a second starting state is checked by a test, not a second journey. A real bug fix adds exactly one regression test outside the budget: run it against the code before and after the fix; it must fail before and pass after. Record it as a `[[regressions]]` table with `test` (the name the test runner shows, its full name as Vitest reports it) and `fixes` (the bug it caught). The example feature is held at the journeys and tests it ships with (`arch/test-budget.toml`, code-owned); don't copy their number.
- Each feature is a package in `packages/features/<name>`: logic with no I/O (the compiler has no Node.js or DOM there), a service for each thing it needs from outside, the tests its budget allows in its `tests/` folder (the property test, random sequences checked against a model of the spec written from the spec, is one of them), a `feature-map/<id>.toml` entry, and journeys in `apps/desktop/journeys/` that launch the built app and prove it works (one per feature, in its budget). Journeys use the `Screen` from `journeys/support`, which finds elements only by the typed identifiers in contracts (`<Feature>Ui`); views set `data-testid` from them. Data a journey starts from comes from `packages/fixtures`, which the shipped app can't import. Tests assert whole values (`toEqual`), never parts.

## Checks

```sh
python3 scripts/check.py        # compiler, lint, deps, arch, settings, tests, verify: all must PASS
python3 scripts/package.py      # the macOS installers, with every journey run against the app (CI builds and installs every platform's)
```

Run it before handing back. If it stops because the cache folder is unavailable (e.g. an external drive isn't mounted), report that; don't build elsewhere. A failure names the rule and how to fix it.

Use the `verify` skill (`.agents/skills/verify`) to explore the running app and to write journeys. `verify` runs every feature-map journey against the built app and writes screenshots and `.build/evidence/latest/evidence.md`. For behaviour changes, look at them and include the path in your report.

## Never weaken enforcement

Never suppress, disable, weaken or bypass a check. That includes `// oxlint-disable`, `// eslint-disable`, `@ts-ignore`, `@ts-expect-error`, `@effect-diagnostics`, `any`, `as` casts, `!`, `declare`, `.skip`/`.only`, and editing the root config files, `arch/`, `tools.toml`, `scripts/` or CI, and loosening, deleting or renaming a journey or feature-map entry (the verify gate fails when one the base branch has is gone; only the owner can retire one, in `arch/retired.toml`).

**If the right fix isn't possible within the rules, stop and report:** what you were trying to do, which rule blocks it, and what you'd change. A clear report is a successful outcome.

## GitHub

You act as the project's machine user (`GH_TOKEN` is its token), never as the owner, so the owner's review is a real second person's. A pull request that touches a code-owned file (`CODEOWNERS` lists them: the gates, their settings, the module shape, CI, this file) waits for the owner's review; one that touches none merges once CI passes. Keep a change to a code-owned file in its own pull request and say why it's needed. Never change the repository's settings or rules, and never ask for the owner's credentials.

## Don't write unrequested docs

No new markdown files, rule files or explanatory comments unless asked. Comments are for what code can't express.
