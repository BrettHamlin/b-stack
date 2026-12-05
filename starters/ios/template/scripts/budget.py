"""The test budget, checked by the tests gate after every test passes: each feature's tests and journeys against the
budget its behaviors set (AGENTS.md).

  - a feature's behaviors are the one-line strings in `behaviors` at the top of its feature-map entry; their count
    sets its budget: up to 3, one test; 4 to 7, two; 8 or more, four. Every feature has one journey
  - a test is one test case as the run reports it (an XCTest method or a Swift Testing @Test), from the UnitTests
    scheme's result bundle
  - the tests in a feature's test target (Targets/<Feature>Tests) count against its budget; features that share a
    module pool their budgets
  - each `[[regressions]]` table names one test the run reports (`test`, as `<Suite>/<test>`) and the bug it caught
    (`fixes`); that test is outside the budget
  - scripts/test-budget.toml (code-owned) holds a feature at the counts it shipped with, above its budget: the
    starter's example. A held feature needs a map entry, so the file goes with the example
Only feature modules have unit-test targets here (Project.swift), so there are no tests outside a feature's. A
feature no map entry names isn't counted: the verify gate fails it.
"""
from pathlib import Path
import json
import os
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
HELD = 'scripts/test-budget.toml'
FEATURES, UNIT = 'Targets', 'module'  # where feature modules live, and what one is called
MAKE = 'Name its feature module, declared in Tuist/ProjectDescriptionHelpers/Features.swift.'
NAME_SHAPE = 'as `<Suite>/<test>` (the test\'s name without `()`)'
RULE = 'up to 3 behaviors: one test; 4 to 7: two; 8 or more: four'


def tests_by_target(bundle: Path) -> tuple[dict[str, list[str]], list[str]]:
    """Every test case in the result bundle, by its feature's folder (Targets/<Feature> for <Feature>Tests)."""
    proc = subprocess.run(['xcrun', 'xcresulttool', 'get', 'test-results', 'tests', '--path', str(bundle)],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        return {}, [f'[test-budget] couldn\'t read the unit tests\' results ({bundle}):\n{proc.stderr.strip()[-2000:]}']
    found: dict[str, list[str]] = {}

    def walk(node: dict, target: str, suite: str) -> None:
        kind = node.get('nodeType')
        if kind == 'Unit test bundle':
            target = node.get('name', '')
        if kind == 'Test Suite':
            suite = node.get('name', '')
        if kind == 'Test Case':
            name = node.get('name', '').removesuffix('()')
            found.setdefault(f'{FEATURES}/{target.removesuffix("Tests")}', []).append(f'{suite}/{name}')
            return
        for child in node.get('children', []):
            walk(child, target, suite)
    for node in json.loads(proc.stdout).get('testNodes', []):
        walk(node, '', '')
    return found, []


def load_map() -> list[dict]:
    """The feature map, each entry's `module` as `modules`. An entry that doesn't parse is the verify gate's to report."""
    features = []
    for path in sorted((ROOT / 'feature-map').glob('*.toml')):
        try:
            entry = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError:
            continue
        entry['file'] = f'feature-map/{path.name}'
        if isinstance(entry.get('module'), str):
            entry['modules'] = [entry['module']]
        features.append(entry)
    return features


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
            errors.append(f'[test-budget] {where}: a budget comes with the feature {UNIT}s it names in `module`, each '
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


def check(bundle: Path) -> list[str]:
    """bundle: the UnitTests scheme's result bundle, from a run where every test passed."""
    if exempt():
        return []
    held, errors = held_counts()
    tests, listing = tests_by_target(bundle)
    return errors + listing or findings(load_map(), tests, held)
