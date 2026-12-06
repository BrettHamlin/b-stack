"""The test budget, checked by the tests gate after every test passes: each feature's tests and journeys against the
budget its behaviors set (AGENTS.md).

  - a feature's behaviors are the one-line strings in `behaviors` at the top of its feature-map entry; their count
    sets its budget: up to 3, one test; 4 to 7, two; 8 or more, four. Every feature has one journey
  - a test is one test as the runner lists it (`cargo test -- --list`: a #[test], one proptest, a doc test)
  - the tests in a feature's crates count against its budget; features that share a crate pool their budgets
  - tests outside the feature crates (core, platform, the app's own tests; not its journeys) spend what the
    features' budgets leave
  - each `[[regressions]]` table names one test the runner lists (`test`) and the bug it caught (`fixes`); that test
    is outside the budget
  - arch/test-budget.toml (code-owned) holds a feature at the counts it shipped with, above its budget: the starter's
    example. A held feature needs a map entry, so the file goes with the example
A crate no map entry names isn't counted: the verify gate fails it.

Usage: python3 scripts/budget.py
"""
from pathlib import Path
import json
import os
import re
import subprocess
import sys
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tools import rust_env  # noqa: E402
from verify import load_map  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
HELD = 'arch/test-budget.toml'
APP, JOURNEYS = 'crates/app', 'tests/journeys.rs'  # the app's journeys: counted by the map, not as tests
FEATURES, UNIT = 'crates/features', 'crate'  # where feature modules live, and what one is called
MAKE = 'Name the feature\'s own crates, or make one with python3 scripts/new_feature.py.'
NAME_SHAPE = ('as `cargo test -- --list` shows it (`adds_one`, or `tests::adds_one` inside a module); a name two crates '
              'share needs renaming in one')
RULE = 'up to 3 behaviors: one test; 4 to 7: two; 8 or more: four'


def exempt() -> bool:
    """Rule cases are exempt from the budget: b-stack's test_rules.py sets $BSTACK_RULE_CASE to the rule a case
    checks, and only the test-budget rule's own cases are counted. CI never sets it."""
    rule = os.environ.get('BSTACK_RULE_CASE')
    if rule and rule != 'test-budget':
        print(f'test budget: not checked, a rule case of {rule} (rule cases are exempt)')
        return True
    return False


def budget(behaviors: int) -> int:
    return 1 if behaviors <= 3 else 2 if behaviors <= 7 else 4


def tests_by_crate(env: dict) -> tuple[dict[str, list[str]], list[str]]:
    """Every test the runner lists, by crate folder (crates/features/<name>), and errors."""
    meta = subprocess.run(['cargo', 'metadata', '--no-deps', '--format-version', '1', '--offline'], cwd=ROOT, env=env,
                          capture_output=True, text=True)
    if meta.returncode != 0:
        return {}, [f'[test-budget] cargo metadata failed:\n{meta.stderr.strip()[-2000:]}']
    found: dict[str, list[str]] = {}
    for package in json.loads(meta.stdout)['packages']:
        folder = Path(package['manifest_path']).parent.relative_to(ROOT).as_posix()
        names = found.setdefault(folder, [])
        has_lib = any('lib' in t['kind'] for t in package['targets'])
        for scope in (['--all-targets'], ['--doc'] if has_lib else []):
            if not scope:
                continue
            proc = subprocess.run(['cargo', 'test', '-p', package['name'], *scope, '--', '--list', '--format', 'terse'],
                                  cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if proc.returncode != 0:
                return {}, [f'[test-budget] listing {folder}\'s tests failed:\n{proc.stdout.strip()[-2000:]}']
            target = ''
            for line in proc.stdout.splitlines():
                if line.strip().startswith(('Running ', 'Doc-tests ')):
                    target = line.strip()
                elif (m := re.match(r'^(.*\S): test$', line)) and not (
                        folder == APP and target.startswith(f'Running {JOURNEYS} ')):
                    names.append(m.group(1))
    return found, []


def held_counts() -> tuple[dict[str, dict], list[str]]:
    path = ROOT / HELD
    if not path.is_file():
        return {}, []
    try:
        held = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        return {}, [f'[test-budget] {HELD}: invalid TOML: {error}']
    bad = [i for i, v in held.items() if not isinstance(v, dict) or
           not all(isinstance(v.get(k), int) and v[k] >= 0 for k in ('journeys', 'tests'))]
    return held, [f'[test-budget] {HELD}: `{i}` needs `journeys` and `tests`, each a whole number' for i in bad]


def findings(features: list[dict], tests: dict[str, list[str]], held: dict[str, dict]) -> list[str]:
    """features: the map's entries; tests: the tests the runner lists, by module folder; held: arch/test-budget.toml."""
    errors: list[str] = []
    ids = {f.get('id'): f for f in features}
    for fid in held:
        if fid not in ids:
            errors.append(f'[test-budget] {HELD} holds `{fid}`, which has no feature-map entry. It held the starter\'s '
                          f'example: remove {HELD} with the example (skills/new-project).')
    all_tests = [(folder, name) for folder, names in tests.items() for name in names]
    regression_tests: dict[str, str] = {}
    seen_ids: dict[str, str] = {}
    fixed: dict[str, str] = {}
    for feature in features:
        where = feature['file']
        fid = feature.get('id')
        if isinstance(fid, str) and fid in seen_ids:
            errors.append(f'[test-budget] {where}: id `{fid}` is also {seen_ids[fid]}\'s; each feature has one entry, '
                          'and one budget.')
        elif isinstance(fid, str):
            seen_ids[fid] = where
        listed = feature.get('behaviors')
        repeated = sorted({b for b in listed if listed.count(b) > 1}) if isinstance(listed, list) else []
        if repeated:
            errors.append(f'[test-budget] {where}: `behaviors` lists {", ".join(map(repr, repeated))} more than once; '
                          'list each agreed behavior once.')
        behaviors = feature.get('behaviors')
        if not behaviors or not isinstance(behaviors, list) or not all(isinstance(b, str) and b.strip() for b in behaviors):
            errors.append(f'[test-budget] {where}: list the behaviors agreed before the feature\'s code in `behaviors`, '
                          'one-line strings at the top of the entry, before any [[journeys]]. Their count sets the '
                          f'feature\'s test budget ({RULE}).')
        modules = feature.get('modules')
        missing = [m for m in modules if not isinstance(m, str) or not (ROOT / FEATURES / m).is_dir()] \
            if isinstance(modules, list) else []
        if not modules or not isinstance(modules, list) or missing:
            errors.append(f'[test-budget] {where}: a budget comes with the feature {UNIT}s it names in `modules`, each '
                          f'in {FEATURES}/; ' + (f'{", ".join(map(str, missing))} isn\'t one.' if missing else 'it names none.')
                          + f' {MAKE}')
        for regression in feature.get('regressions', []):
            name = regression.get('test') if isinstance(regression, dict) else None
            fixes = regression.get('fixes') if isinstance(regression, dict) else None
            if not isinstance(name, str) or not isinstance(fixes, str) or not fixes.strip():
                errors.append(f'[test-budget] {where}: each [[regressions]] needs `test` (the name the test runner '
                              'shows) and `fixes` (the bug it caught).')
                continue
            matches = [t for t in all_tests if t[1] == name]
            if len(matches) != 1:
                errors.append(f'[test-budget] {where}: regression test `{name}` matches {len(matches)} tests the runner '
                              f'lists; name exactly one, {NAME_SHAPE}.')
            elif name in regression_tests:
                errors.append(f'[test-budget] {where}: regression test `{name}` is already named in '
                              f'{regression_tests[name]}. One bug fix, one regression test.')
            elif fixes.strip().lower() in fixed:
                errors.append(f'[test-budget] {where}: the bug "{fixes.strip()}" already has its regression test, in '
                              f'{fixed[fixes.strip().lower()]}. One bug fix, one regression test.')
            else:
                regression_tests[name] = where
                fixed[fixes.strip().lower()] = where
        journeys = len(feature.get('journeys', []))
        allowed = max(1, held.get(feature.get('id'), {}).get('journeys', 0))
        if journeys > allowed:
            errors.append(f'[test-budget] {where}: {journeys} journeys; a feature has one. Check a behavior that needs '
                          'another starting state with a test, within the budget.')

    def count(feature: dict) -> int:
        behaviors = feature.get('behaviors', [])
        return len(behaviors) if isinstance(behaviors, list) else 0

    def real(feature: dict) -> bool:
        """Only an entry whose modules are all feature modules adds budget: one naming none, or one that isn't
        there, would add spare budget with no tests in it."""
        modules = feature.get('modules')
        return bool(modules) and isinstance(modules, list) and \
            all(isinstance(m, str) and (ROOT / FEATURES / m).is_dir() for m in modules)

    # Features that share a module pool their budgets.
    groups: list[tuple[list[dict], set[str]]] = []
    for feature in filter(real, features):
        modules = {f'{FEATURES}/{m}' for m in feature['modules']}
        joined = [g for g in groups if g[1] & modules]
        merged = ([feature] + [f for g in joined for f in g[0]], modules.union(*(g[1] for g in joined)))
        groups = [g for g in groups if g not in joined] + [merged]
    spare = 0
    mapped: set[str] = set()
    for members, folders in groups:
        mapped |= folders
        used = [(f, n) for f in sorted(folders) for n in tests.get(f, []) if n not in regression_tests]
        allowed = sum(max(budget(count(f)), held.get(f.get('id'), {}).get('tests', 0)) for f in members)
        if len(used) > allowed:
            names = ', '.join(f['file'] for f in members)
            behaviors = sum(count(f) for f in members)
            errors.append(f'[test-budget] {names}: {len(used)} tests in {", ".join(sorted(folders))}, over the budget of '
                          f'{allowed} that {behaviors} behavior{"s" if behaviors != 1 else ""} set{"s" if behaviors == 1 else ""} ({RULE}). Keep the '
                          'tests that matter most and delete the rest; a test is each test function the runner lists. If a '
                          'behavior agreed before the code is missing from `behaviors`, list it; a real bug fix\'s one '
                          'test goes under [[regressions]]. If the feature can\'t be checked within its budget, stop '
                          'and report.')
        spare += max(0, allowed - len(used))
    outside = [(f, n) for f, n in all_tests if f not in mapped and not f.startswith(f'{FEATURES}/')
               and n not in regression_tests]
    if len(outside) > spare:
        listed = '; '.join(f'{f}: {n}' for f, n in outside)
        errors.append(f'[test-budget] {len(outside)} tests outside the feature {UNIT}s ({listed}), but the features\' '
                      f'budgets have {spare} left. Tests outside a feature\'s {UNIT}s spend what the features\' budgets '
                      'leave: delete the ones that matter least.')
    return errors


def check(env: dict) -> list[str]:
    if exempt():
        return []
    features, errors = load_map()
    if errors:
        return []  # the verify gate reports a map that doesn't parse
    held, errors = held_counts()
    tests, listing = tests_by_crate(env)
    return errors + listing or findings(features, tests, held)


if __name__ == '__main__':
    found = check(rust_env())
    print('\n'.join(found) if found else 'test budget: every feature within its budget')
    sys.exit(1 if found else 0)
