# <App name>: agent instructions

## Before you change code

- Modules and their dependencies come from the module shape (`Tuist/ProjectDescriptionHelpers/ModuleShape.swift`, the owner's) and the feature list in `Tuist/ProjectDescriptionHelpers/Features.swift` (yours). To add a feature, create its folders and add it to `Features.swift`; to use a link the shape allows (e.g. Platform implementing a feature's client, App using Platform), add that link there. Don't edit `Project.swift` or `Rules/`: the gates fail if the project differs from the declaration. A link `Features.swift` can't express is outside the shape: stop and report.
- Only `Platform` (and `Fixtures`, in test mode) touches the network, disk, preferences, keychain or environment. Everywhere else reaches them through a client protocol in an Interface module.
- Use the existing approved APIs for <lifecycle, background work, persistence, navigation>. Don't introduce a second way to do the same thing.
- Pass dependencies in through initializers. They're wired together in two places only: `App` (real services) and `AppVerify` (test mode, the only place that may use `Fixtures`). Both build each feature's store with the same function in the feature's Logic (a static `store(...)` on its reducer, taking the clients) and pass it to the view's `init(store:)`. `App` does nothing else: no functions, branches, tasks or event handlers (thin-app).
- **Tests have a budget, fixed before any feature code.** Before generating or writing a feature's code, agree its behaviors, the rules it must follow (from the request; under full-send, the numbered rules in the spec the answer key was written from). Their count sets the budget: 1 to 3 behaviors, one journey and one test; 4 to 7, one journey and two tests; 8 or more, one journey and four tests, never more. Once the feature's map entry exists (`new_feature.py` writes it, where the starter has it), record them as one-line strings in `behaviors = [...]` at the top of `feature-map/<id>.toml`, before any `[[journeys]]` (in TOML a key after a table header belongs to that table). The tests gate counts each feature's tests and journeys against its budget (`scripts/budget.py`), and fails while `behaviors` is empty. Features that share a module share their budgets. A test is one test function (`@Test`, or `func test…` in XCTest) wherever the feature adds it, logic or platform; the property test is one. Choose the tests that matter most; a reviewer can't ask for more. If a feature can't be checked within its budget, stop and report. A behavior that needs a second starting state is checked by a test, not a second journey. A real bug fix adds exactly one regression test outside the budget: run it against the code before and after the fix; it must fail before and pass after. Record it as a `[[regressions]]` table with `test` (the name the test runner shows, `<Suite>/<test>`) and `fixes` (the bug it caught). The example feature is held at the journeys and tests it ships with (`scripts/test-budget.toml`, code-owned); don't copy their number.
- Features use TCA: types and client protocols in `<Feature>Interface`, a `@Reducer` in `<Feature>Logic` (no I/O; effects call injected clients) with a function that builds its store from the clients, a view in `<Feature>` that takes only its store and sends actions (it never names a client protocol), exhaustive `TestStore` tests in `<Feature>Tests`, as many as its budget allows (a property test that checks random action sequences against a model of the spec, written from the spec, is one of them), plus a `feature-map/<id>.toml` entry and journey bodies in `Targets/AppVerifyJourneys` (generated XCTestCase adapters in `Targets/AppVerifyUITests`) that prove it works (one per feature, in its budget).

## Checks

```sh
python3 scripts/check.py        # compiler, tuist, swiftlint, harmonize, tests, verify: all must PASS
```

Run it before handing back. If it stops because the cache folder is unavailable (e.g. an external drive isn't mounted), report that; don't build elsewhere. A failure names the rule and how to fix it.

`verify` runs every feature-map journey in the running app (test mode) and writes evidence to `.build/evidence/latest/evidence.md`. For behaviour changes, read its screenshots and include the evidence path in your report. How to run, explore and add journeys: the `verify` skill (`.agents/skills/verify/SKILL.md`).

## Using the simulator by hand

Other checkouts of this app on the Mac use the same simulators. Run every command that touches a simulator by hand (`agent-device`, `xcrun simctl`, screen recordings for PR evidence) through:

```sh
python3 scripts/simulator.py run -- <command>     # waits while a gate elsewhere uses the simulator, then holds it
python3 scripts/simulator.py run --for 20 -- sh -c 'xcrun simctl io "$BSTACK_SIMULATOR_ID" recordVideo --force demo.mov'   # 20 s
```

The command gets `$BSTACK_SIMULATOR_ID`, the simulator it holds: name that one, never `booted` (another checkout's may be booted too). Put a sequence that must not be interrupted (launch, taps, recording) in one `run`; between separate runs another checkout's gate may take the simulator and leave its own app in front. `check.py` and `verify.py` already take the same lock. Nothing stops a tool run outside it from breaking another checkout's journeys, so don't. Installs don't clash: AppVerify and its UI-test runner get a bundle ID of their own in each checkout (`python3 scripts/verify.py doctor` prints it).

## Never weaken enforcement

Never suppress, disable, weaken or bypass a check. That includes suppression comments, editing `Project.swift`, `ModuleShape.swift`, `.swiftlint.yml`, `Rules/`, `tools.toml`, `scripts/`, or CI. Those files are code-owned (`CODEOWNERS`; protected-enforcement): a change to one needs the owner's review.

**If the right fix isn't possible within the rules, stop and report:** what you were trying to do, which rule blocks it, and what you'd change. A clear report is a successful outcome.

## Don't write unrequested docs

No new markdown files, rule files or explanatory comments unless asked. Comments are for what code can't express.
