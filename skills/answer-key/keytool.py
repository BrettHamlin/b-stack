#!/usr/bin/env python3
"""keytool.py: deterministic answer-key validation, two-family reconciliation, hidden grading,
executable two-family & old-code oracles, oracle copy checks, accepted-layer hash locking,
and clean-room overlap checking. Standard library only.

Subcommands:
  validate        Validate a candidate key JSON file (schema, rule coverage, label hygiene).
  reconcile       Compare two keys from different model families; lock on agreement or emit
                  disagreements only (exit 3) until resolved via --resolutions.
  grade           Run a candidate via a deterministic JSON runner against a locked (or freshly
                  redrawn) key; write rule-id-only feedback and a grading receipt.
  oracle-grade    Commit-then-draw grading against two executable oracles from different model
                  families; exits 3 on any oracle disagreement, flags pasted oracles via copy
                  check, and emits rule-id-only feedback + receipt.
  old-code-grade  Commit-then-draw regression/port grading using the base commit's code as the
                  oracle on fresh inputs; emits rule-id-only feedback + receipt.
  copy-check      Scan candidate source files against oracle source files for verbatim or
                  identifier-renamed copies (comment-stripped, multi-language).
  lock-layer      Record SHA-256 hashes of an accepted layer's files (verified against a locked
                  key and passing grade receipt).
  check-layers    Verify accepted layers' files have not changed without an amended key + receipt.
  overlap         Scan clean-room notes against original code for verbatim/renamed copies.

Exit codes:
  0  Pass / agreed / locked / clean
  1  Validation failed / grade failed / copy flagged / undeclared layer edit / overlap flagged / zero overlap
  2  Bad arguments, missing/corrupt file, same model family, dirty repo, or oracle/runner/redraw protocol error
  3  Disagreements found in `reconcile` or `oracle-grade` (resolution required on listed rows only)
"""
from __future__ import annotations

import argparse
import ast
import bisect
import hashlib
import io
import json
import math
import os
import re
import secrets
import shlex
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

FAMILIES = (
    ('anthropic', ('claude', 'opus', 'sonnet', 'haiku', 'fable')),
    ('openai', ('gpt', 'sol', 'codex', 'o1', 'o3', 'o4')),
    ('google', ('gemini', 'neon', 'carbon', 'argon', 'hydrogen')),
    ('xai', ('grok',)),
)

TOKEN_RE = re.compile(
    r"""(?P<STR>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")"""
    r"""|(?P<NUM>[0-9]+(?:\.[0-9]+)?)"""
    r"""|(?P<ID>[A-Za-z_][A-Za-z0-9_]*)"""
    r"""|(?P<OP>==|!=|<=|>=|//|\*\*|->|:=|[+\-*/%<>=()\[\]{}.,:;@|&^~])"""
)

PY_KEYWORDS = frozenset({
    'False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await', 'break', 'class', 'continue',
    'def', 'del', 'elif', 'else', 'except', 'finally', 'for', 'from', 'global', 'if', 'import', 'in',
    'is', 'lambda', 'nonlocal', 'not', 'or', 'pass', 'raise', 'return', 'try', 'while', 'with', 'yield',
})


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(',', ':'))


def _deterministic_child_env() -> dict[str, str]:
    """Pinned child environment for repeatable oracle, generator, and runner execution."""
    env = dict(os.environ)
    env['PYTHONHASHSEED'] = '0'
    env['TZ'] = 'UTC'
    env['PYTHONUTF8'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


class _NonFiniteJsonError(ValueError):
    """Raised when a JSON payload contains NaN, Infinity, -Infinity, or a float literal that overflows to inf."""


def _reject_non_finite_constant(token: str) -> Any:
    raise _NonFiniteJsonError(f'non-finite JSON constant: {token}')


def _parse_finite_float(raw: str) -> float:
    val = float(raw)
    if not math.isfinite(val):
        raise _NonFiniteJsonError(f'non-finite JSON float literal: {raw}')
    return val


def _loads_strict_json(text: str) -> Any:
    """Parse JSON strictly, rejecting NaN, Infinity, -Infinity, and overflowing float literals."""
    return json.loads(text, parse_constant=_reject_non_finite_constant, parse_float=_parse_finite_float)


def _contains_non_finite(obj: Any) -> bool:
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, list):
        return any(_contains_non_finite(x) for x in obj)
    if isinstance(obj, dict):
        return any(_contains_non_finite(v) for v in obj.values())
    return False


def _json_equal(a: Any, b: Any) -> bool:
    """JSON equality: bool != number, finite non-bool numbers compare via Python ==, recursive on lists and dicts."""
    if type(a) is bool or type(b) is bool:
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if (isinstance(a, float) and not math.isfinite(a)) or (isinstance(b, float) and not math.isfinite(b)):
            return False
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    return a == b


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _cases_digest(cases: list[dict]) -> str:
    """Content-only digest of cases (independent of canary, timestamps, or labels)."""
    normalized = sorted(
        [(c['layer'], c['rule'], _canon(c['input']), _canon(c['expected'])) for c in cases]
    )
    return _sha256_bytes(_canon(normalized).encode())


def _layer_cases_digest(cases: list[dict], layer: str) -> str | None:
    """Content-only digest of cases belonging to `layer`, or None if no cases cover `layer`."""
    layer_cases = [c for c in cases if c.get('layer') == layer]
    if not layer_cases:
        return None
    return _cases_digest(layer_cases)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, indent=2, sort_keys=False) + '\n')
    tmp.replace(path)


def model_family(model: str) -> str:
    m = model.lower()
    for name, words in FAMILIES:
        if any(re.search(rf'(^|[^a-z]){w}', m) for w in words):
            return name
    raise ValueError(
        f'unknown model family for {model!r}; name the model as the harness reports it '
        f'(e.g. claude-opus-5-5, gpt-6.2-sol, gemini-4-neon, grok-4.7)'
    )


def _parse_require_rules(raw: str | None) -> list[str] | None:
    """`--require-rules` is `R1,R2,...`, or a JSON array of strings when a rule's text contains a comma."""
    if not raw:
        return None
    if raw.lstrip().startswith('['):
        rules = json.loads(raw)
        if not isinstance(rules, list) or not all(isinstance(r, str) for r in rules):
            print('keytool: --require-rules JSON must be an array of strings', file=sys.stderr)
            sys.exit(2)
        parsed = [r.strip() for r in rules if r.strip()]
    else:
        parsed = [r.strip() for r in raw.split(',') if r.strip()]
    return parsed or None


def validate_key_data(data: Any, required_rules: list[str] | None = None) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) for a key object."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(data, dict):
        return ['key must be a JSON object'], []
    cases = data.get('cases')
    if not isinstance(cases, list) or not cases:
        return ['cases must be a non-empty list'], []

    seen_rules: set[str] = set()
    outcomes_by_rule: dict[str, set[str]] = {}
    for i, c in enumerate(cases):
        if not isinstance(c, dict):
            errors.append(f'case {i}: must be a JSON object')
            continue
        layer = c.get('layer')
        rule = c.get('rule')
        if not isinstance(layer, str) or not layer.strip():
            errors.append(f'case {i}: missing non-empty string layer')
        if not isinstance(rule, str) or not rule.strip():
            errors.append(f'case {i}: missing non-empty string rule')
        if 'input' not in c or not isinstance(c['input'], dict):
            errors.append(f'case {i}: input must be a JSON object')
        if 'expected' not in c:
            errors.append(f'case {i}: missing expected')
        label = c.get('label')
        if label is not None:
            if not isinstance(label, str) or re.search(r'[0-9]', label):
                errors.append(f'case {i}: label must be a string without digits (0-9)')
        if isinstance(rule, str) and rule.strip():
            seen_rules.add(rule)
            exp = c.get('expected')
            tag = 'error' if (isinstance(exp, dict) and 'error' in exp) else _canon(exp)[:32]
            outcomes_by_rule.setdefault(rule, set()).add(tag)

    if required_rules:
        for r in required_rules:
            if r not in seen_rules:
                errors.append(f'missing required rule: {r}')

    for r, outs in sorted(outcomes_by_rule.items()):
        if len(outs) == 1:
            warnings.append(
                f'rule {r} has only one distinct outcome across its cases; mix positive and negative '
                f'outcomes to prevent constant-default carry-over'
            )
    return errors, warnings


# --- Subcommand: validate -------------------------------------------------------------------------------------

def cmd_validate(args: argparse.Namespace) -> int:
    path = Path(args.key)
    try:
        data = _loads_strict_json(path.read_text())
    except Exception as exc:
        print(f'keytool: cannot read {path}: {exc}', file=sys.stderr)
        return 2
    req = _parse_require_rules(args.require_rules)
    errors, warnings = validate_key_data(data, req)
    cases_count = len(data['cases']) if isinstance(data, dict) and isinstance(data.get('cases'), list) else 0
    out = {'ok': not errors, 'cases': cases_count, 'errors': errors, 'warnings': warnings}
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        for e in errors:
            print(f'ERROR: {e}', file=sys.stderr)
        for w in warnings:
            print(f'WARN: {w}', file=sys.stderr)
        if not errors:
            print(f'OK: {cases_count} cases valid')
    return 0 if not errors else 1


# --- Subcommand: reconcile ------------------------------------------------------------------------------------

def _runner_key(c: dict) -> tuple[str, str]:
    """Key by runner-visible (layer, canonical input) so different rule IDs cannot hide conflicts."""
    return (c['layer'], _canon(c['input']))


def _disagreement_id(model_a: str, model_b: str, layer: str, inp_canon: str,
                     rule_a: str, exp_a: Any, rule_b: str, exp_b: Any) -> str:
    """Bind disagreement ID to the exact writers, rules, and expected values shown to the owner."""
    payload = [model_a, model_b, layer, inp_canon, rule_a, _canon(exp_a), rule_b, _canon(exp_b)]
    return 'D-' + _sha256_bytes(_canon(payload).encode())[:10]


def _format_disagreements_md(
    disagreements: list[dict],
    model_a: str,
    model_b: str,
    *,
    draw_seed: str | None = None,
    attempt: int | None = None,
) -> str:
    lines = [
        f'# Answer-Key Disagreements ({len(disagreements)})',
        '',
        f'Two key writers (`{model_a}` and `{model_b}`) agreed on every other overlapping case and disagreed on the rows below.',
        'Resolve each ID with `"A"`, `"B"`, or `{"expected": <value>, "rule": "<optional>"}`.',
    ]
    if draw_seed is not None:
        attempt_part = f' --attempt {attempt}' if attempt is not None else ''
        lines.append(f'Replay with: `--seed {shlex.quote(draw_seed)}{attempt_part} --resolutions resolutions.json`')
    lines.extend([
        '',
        f'| ID | Layer | Input | {model_a} (A) | {model_b} (B) |',
        '|---|---|---|---|---|',
    ])
    for d in disagreements:
        inp = _canon(d['input']).replace('|', '\\|')
        ea = f"{d['rule_a']}: {_canon(d['expected_a'])}".replace('|', '\\|')
        eb = f"{d['rule_b']}: {_canon(d['expected_b'])}".replace('|', '\\|')
        lines.append(f'| `{d["id"]}` | {d["layer"]} | `{inp}` | `{ea}` | `{eb}` |')
    return '\n'.join(lines) + '\n'


def cmd_reconcile(args: argparse.Namespace) -> int:
    try:
        fam_a = model_family(args.model_a)
        fam_b = model_family(args.model_b)
    except ValueError as exc:
        print(f'keytool: {exc}', file=sys.stderr)
        return 2
    if fam_a == fam_b:
        print(
            f'keytool: key writers {args.model_a!r} and {args.model_b!r} are from the same model family '
            f'({fam_a}); use two different model families',
            file=sys.stderr,
        )
        return 2

    try:
        data_a = _loads_strict_json(Path(args.key_a).read_text())
        data_b = _loads_strict_json(Path(args.key_b).read_text())
    except Exception as exc:
        print(f'keytool: cannot read input keys: {exc}', file=sys.stderr)
        return 2

    req = _parse_require_rules(args.require_rules)
    err_a, warn_a = validate_key_data(data_a, req)
    err_b, warn_b = validate_key_data(data_b, req)
    if err_a or err_b:
        for e in err_a:
            print(f'ERROR key-a: {e}', file=sys.stderr)
        for e in err_b:
            print(f'ERROR key-b: {e}', file=sys.stderr)
        return 1
    for w in warn_a:
        print(f'WARN key-a: {w}', file=sys.stderr)
    for w in warn_b:
        print(f'WARN key-b: {w}', file=sys.stderr)

    resolutions: dict[str, Any] = {}
    if args.resolutions:
        try:
            resolutions = _loads_strict_json(Path(args.resolutions).read_text())
            if not isinstance(resolutions, dict):
                raise ValueError('resolutions must be a JSON object')
        except Exception as exc:
            print(f'keytool: cannot read resolutions: {exc}', file=sys.stderr)
            return 2

    # Index by runner-visible (layer, input); reject internal contradictions within a single key.
    map_a: dict[tuple[str, str], dict] = {}
    map_b: dict[tuple[str, str], dict] = {}
    for c in data_a['cases']:
        rk = _runner_key(c)
        if rk in map_a and (not _json_equal(map_a[rk]['expected'], c['expected']) or map_a[rk]['rule'] != c['rule']):
            print(f'ERROR key-a: conflicting expectations for identical runner input on {rk[0]}', file=sys.stderr)
            return 1
        map_a[rk] = c
    for c in data_b['cases']:
        rk = _runner_key(c)
        if rk in map_b and (not _json_equal(map_b[rk]['expected'], c['expected']) or map_b[rk]['rule'] != c['rule']):
            print(f'ERROR key-b: conflicting expectations for identical runner input on {rk[0]}', file=sys.stderr)
            return 1
        map_b[rk] = c

    merged: list[dict] = []
    disagreements: list[dict] = []
    agreed_overlap = 0
    applied_resolutions = 0

    all_keys = list(dict.fromkeys([*map_a.keys(), *map_b.keys()]))
    for rk in all_keys:
        in_a = rk in map_a
        in_b = rk in map_b
        if in_a and in_b:
            ca, cb = map_a[rk], map_b[rk]
            if _json_equal(ca['expected'], cb['expected']) and ca['rule'] == cb['rule']:
                agreed_overlap += 1
                merged.append({**ca, 'source': 'both'})
            else:
                did = _disagreement_id(
                    args.model_a, args.model_b, rk[0], rk[1],
                    ca['rule'], ca['expected'], cb['rule'], cb['expected'],
                )
                if did in resolutions:
                    choice = resolutions[did]
                    if choice == 'A':
                        chosen_rule, exp = ca['rule'], ca['expected']
                    elif choice == 'B':
                        chosen_rule, exp = cb['rule'], cb['expected']
                    elif isinstance(choice, dict) and 'expected' in choice:
                        chosen_rule = choice.get('rule', ca['rule'])
                        exp = choice['expected']
                    else:
                        print(f'keytool: invalid resolution for {did}: expected "A", "B", or {{"expected": ...}}', file=sys.stderr)
                        return 2
                    applied_resolutions += 1
                    merged.append({**ca, 'rule': chosen_rule, 'expected': exp, 'source': f'owner_resolved:{did}'})
                else:
                    disagreements.append({
                        'id': did,
                        'layer': rk[0],
                        'rule_a': ca['rule'],
                        'rule_b': cb['rule'],
                        'input': ca['input'],
                        'expected_a': ca['expected'],
                        'expected_b': cb['expected'],
                    })
        elif in_a:
            merged.append({**map_a[rk], 'source': args.model_a})
        else:
            merged.append({**map_b[rk], 'source': args.model_b})

    if disagreements:
        report = {
            'status': 'DISAGREEMENTS',
            'model_a': args.model_a,
            'model_b': args.model_b,
            'agreed_overlap': agreed_overlap,
            'disagreements': disagreements,
        }
        if args.disagreements_out:
            _write_json(Path(args.disagreements_out), report)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(_format_disagreements_md(disagreements, args.model_a, args.model_b))
        return 3

    cross_checked = agreed_overlap + applied_resolutions
    if cross_checked == 0 and not args.allow_zero_overlap:
        print(
            'ERROR: zero overlapping inputs between key-a and key-b; give both writers shared inputs '
            'so their expected values are cross-checked (or pass --allow-zero-overlap explicitly)',
            file=sys.stderr,
        )
        return 1

    # Re-validate merged cases against schema and required rules (resolutions can change rules)
    merged_errs, _ = validate_key_data({'cases': merged}, req)
    if merged_errs:
        for e in merged_errs:
            print(f'ERROR merged: {e}', file=sys.stderr)
        return 1

    canary = secrets.token_hex(16)
    cases_sha = _cases_digest(merged)
    locked = {
        'schema': 1,
        'locked_at': _now_iso(),
        'canary': canary,
        'cases_sha256': cases_sha,
        'model_a': args.model_a,
        'family_a': fam_a,
        'model_b': args.model_b,
        'family_b': fam_b,
        'agreed_overlap': agreed_overlap,
        'resolved_disagreements': applied_resolutions,
        'cases': merged,
    }
    out_path = Path(args.out)
    _write_json(out_path, locked)
    key_sha = _sha256_file(out_path)
    summary = {
        'status': 'LOCKED',
        'out': str(out_path),
        'key_sha256': key_sha,
        'cases_sha256': cases_sha,
        'cases': len(merged),
        'agreed_overlap': agreed_overlap,
        'resolved_disagreements': applied_resolutions,
    }
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(
            f'LOCKED: {out_path} ({len(merged)} cases, key_sha256={key_sha}, '
            f'cases_sha256={cases_sha}, agreed_overlap={agreed_overlap}, resolved={applied_resolutions})'
        )
    return 0


# --- Subcommand: grade ----------------------------------------------------------------------------------------

def _rule_sort_key(rule: str) -> tuple[int, str]:
    m = re.search(r'(\d+)', rule)
    return (int(m.group(1)) if m else 0, rule)


def _decode_partial(raw: str | bytes | None) -> str:
    if raw is None:
        return ''
    return raw.decode(errors='replace') if isinstance(raw, bytes) else raw


def cmd_grade(args: argparse.Namespace) -> int:
    key_path = Path(args.key)
    try:
        key_data = _loads_strict_json(key_path.read_text())
    except Exception as exc:
        print(f'keytool: cannot read key {key_path}: {exc}', file=sys.stderr)
        return 2

    key_errs, _ = validate_key_data(key_data)
    if key_errs:
        print(f'keytool: invalid key {key_path}: {key_errs[0]}', file=sys.stderr)
        return 2
    canary = key_data.get('canary', '')
    if not isinstance(canary, str):
        print(f'keytool: invalid canary in {key_path}', file=sys.stderr)
        return 2
    locked_cases = key_data['cases']
    key_sha = _sha256_file(key_path)
    required_pairs = {(c['layer'], c['rule']) for c in locked_cases}
    cases = locked_cases

    # Optional redrawn inputs per attempt (must pass schema and cover every (layer, rule) of the locked key)
    redrawn = False
    if args.redraw_cmd:
        cmd = shlex.split(args.redraw_cmd)
        if not cmd:
            print('keytool: empty --redraw-cmd', file=sys.stderr)
            return 2
        cmd = cmd + ['--attempt', str(args.attempt)]
        try:
            rproc = subprocess.run(
                cmd, capture_output=True, timeout=args.timeout, env=_deterministic_child_env()
            )
        except subprocess.TimeoutExpired:
            print('keytool: redraw-cmd timed out', file=sys.stderr)
            return 2
        except OSError as exc:
            print(f'keytool: redraw-cmd failed to start: {exc}', file=sys.stderr)
            return 2
        if rproc.returncode != 0:
            print(f'keytool: redraw-cmd failed (exit {rproc.returncode})', file=sys.stderr)
            return 2
        try:
            rd = _loads_strict_json(rproc.stdout.decode('utf-8'))
            rd_obj = rd if isinstance(rd, dict) else {'cases': rd}
        except Exception:
            print('keytool: redraw-cmd returned invalid JSON', file=sys.stderr)
            return 2
        rd_errs, _ = validate_key_data(rd_obj)
        if rd_errs:
            print(f'keytool: redraw-cmd returned invalid cases: {rd_errs[0]}', file=sys.stderr)
            return 2
        rd_cases = rd_obj['cases']
        rd_pairs = {(c['layer'], c['rule']) for c in rd_cases}
        missing_pairs = sorted(required_pairs - rd_pairs)
        if missing_pairs:
            print(f'keytool: redraw-cmd omitted locked (layer, rule) pairs: {missing_pairs}', file=sys.stderr)
            return 2
        cases = rd_cases
        redrawn = True

    graded_files: dict[str, str] = {}
    for fp in (args.files or []):
        p = Path(fp).resolve()
        if not p.is_file():
            print(f'keytool: file not found: {p}', file=sys.stderr)
            return 2
        graded_files[str(p)] = _sha256_file(p)

    graded_cases_sha = _cases_digest(cases)
    payload = json.dumps({'cases': [{'layer': c['layer'], 'input': c['input']} for c in cases]}).encode('utf-8')
    runner_argv = shlex.split(args.runner)
    if not runner_argv:
        print('keytool: empty --runner command', file=sys.stderr)
        return 2
    canary_leaked = False
    try:
        proc = subprocess.run(
            runner_argv, input=payload, capture_output=True, timeout=args.timeout,
            env=_deterministic_child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        partial_out = _decode_partial(exc.stdout)
        partial_err = _decode_partial(exc.stderr)
        canary_leaked = bool(canary and (canary in partial_out or canary in partial_err))
        status = 'canary_leak' if canary_leaked else 'timeout'
        passed = [False] * len(cases)
    except OSError:
        status = 'crash'
        passed = [False] * len(cases)
    else:
        stdout_lossy = proc.stdout.decode('utf-8', errors='replace')
        stderr_text = proc.stderr.decode('utf-8', errors='replace')
        canary_leaked = bool(canary and (canary in stdout_lossy or canary in stderr_text))
        if canary_leaked:
            status = 'canary_leak'
            passed = [False] * len(cases)
        elif proc.returncode != 0:
            status = 'crash'
            passed = [False] * len(cases)
        else:
            try:
                resp = _loads_strict_json(proc.stdout.decode('utf-8'))
                results = resp.get('results', []) if isinstance(resp, dict) else []
                if (
                    not isinstance(resp, dict)
                    or resp.get('status') != 'ok'
                    or not isinstance(results, list)
                    or len(results) != len(cases)
                ):
                    status = 'protocol_error'
                    passed = [False] * len(cases)
                else:
                    status = 'ok'
                    passed = [
                        isinstance(r, dict)
                        and r.get('ok') is True
                        and 'value' in r
                        and _json_equal(r['value'], c['expected'])
                        for r, c in zip(results, cases)
                    ]
            except _NonFiniteJsonError:
                status = 'non_finite_json'
                passed = [False] * len(cases)
            except Exception:
                status = 'protocol_error'
                passed = [False] * len(cases)

    # Verify graded files were not mutated while the runner executed (preserve canary_leak as terminal status)
    if graded_files and not canary_leaked:
        for fp, before_sha in graded_files.items():
            p = Path(fp)
            if not p.is_file() or _sha256_file(p) != before_sha:
                status = 'files_changed_during_grade'
                passed = [False] * len(cases)
                break

    accepted = (status == 'ok') and all(passed)
    failing_rules = sorted({c['rule'] for c, ok in zip(cases, passed) if not ok}, key=_rule_sort_key)

    # Rule-id-only feedback (never expected values, never canary, never failing inputs)
    fb_lines = [f'# Attempt {args.attempt} feedback', '']
    if accepted:
        fb_lines.append('Accepted: every hidden check passed.')
    elif status != 'ok':
        fb_lines.append(f'Submission failed to run cleanly ({status}).')
        if failing_rules:
            fb_lines.append(f"Rules with a failing hidden check: {', '.join(failing_rules)}.")
    else:
        fb_lines.append(f"Rules with a failing hidden check: {', '.join(failing_rules)}.")
    fb_text = '\n'.join(fb_lines) + '\n'

    if args.feedback_out:
        Path(args.feedback_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.feedback_out).write_text(fb_text)

    receipt = {
        'graded_at': _now_iso(),
        'attempt': args.attempt,
        'key_sha256': key_sha,
        'cases_sha256': graded_cases_sha,
        'redrawn': redrawn,
        'status': status,
        'accepted': accepted,
        'passed_count': sum(1 for p in passed if p),
        'total_count': len(cases),
        'failing_rules': failing_rules,
        'canary_leaked': canary_leaked,
        'files': graded_files,
    }
    if args.receipt_out:
        _write_json(Path(args.receipt_out), receipt)

    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(fb_text.strip())
    return 0 if accepted else 1


# --- Subcommands: lock-layer & check-layers -------------------------------------------------------------------

def _load_key_and_receipt(key_path: Path, receipt_path: Path) -> tuple[str, str, list[dict], dict[str, str]]:
    """Verify locked key + passing grade receipt and return (key_sha, recomputed_cases_sha, cases, receipt_files)."""
    try:
        key_data = json.loads(key_path.read_text())
        rec_data = json.loads(receipt_path.read_text())
    except Exception as exc:
        raise ValueError(f'cannot read key or receipt: {exc}') from exc
    errs, _ = validate_key_data(key_data)
    if errs:
        raise ValueError(f'locked key failed validation: {errs[0]}')
    cases = key_data['cases']
    key_sha = _sha256_file(key_path)
    cases_sha = _cases_digest(cases)
    stored_sha = key_data.get('cases_sha256')
    if stored_sha is not None and stored_sha != cases_sha:
        raise ValueError('locked key cases_sha256 does not match recomputed cases digest')
    if not isinstance(rec_data, dict) or rec_data.get('accepted') is not True:
        raise ValueError('grade receipt is not accepted')
    if rec_data.get('key_sha256') != key_sha:
        raise ValueError('grade receipt key_sha256 does not match locked key')
    if rec_data.get('redrawn') is not True and rec_data.get('cases_sha256') != cases_sha:
        raise ValueError('grade receipt cases_sha256 does not match locked key cases')
    rec_files = rec_data.get('files')
    if not isinstance(rec_files, dict) or not rec_files:
        raise ValueError('grade receipt has no file hashes; run grade with --files <paths...>')
    return key_sha, cases_sha, cases, rec_files


def _verify_files_match_receipt(file_paths: list[Path], rec_files: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in file_paths:
        rp = str(p.resolve())
        if not p.is_file():
            raise ValueError(f'file not found: {rp}')
        if rp not in rec_files:
            raise ValueError(f'file {rp} was not hashed in the grade receipt')
        cur_sha = _sha256_file(p)
        if cur_sha != rec_files[rp]:
            raise ValueError(f'file {rp} changed since grade receipt was recorded')
        out[rp] = cur_sha
    return out


def cmd_lock_layer(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text())
            if not isinstance(manifest, dict) or not isinstance(manifest.get('layers'), dict):
                raise ValueError('manifest missing layers object')
        except Exception as exc:
            print(f'keytool: corrupt manifest {manifest_path}: {exc}', file=sys.stderr)
            return 2
    else:
        manifest = {'layers': {}}

    try:
        key_sha, cases_sha, cases, rec_files = _load_key_and_receipt(Path(args.key), Path(args.receipt))
    except ValueError as exc:
        print(f'keytool: {exc}', file=sys.stderr)
        return 2

    layer_cases_sha = _layer_cases_digest(cases, args.layer)
    if layer_cases_sha is None:
        print(f'keytool: locked key has no cases covering layer {args.layer!r}', file=sys.stderr)
        return 1

    existing = manifest['layers'].get(args.layer)
    if existing is not None:
        if not args.amend:
            print(f'keytool: layer {args.layer!r} is already locked; pass --amend with a new amended key', file=sys.stderr)
            return 1
        if layer_cases_sha == existing.get('layer_cases_sha256'):
            print(f'keytool: --amend for layer {args.layer!r} requires changed cases for that layer', file=sys.stderr)
            return 1
        new_resolved = {str(Path(fp).resolve()) for fp in args.files}
        missing_prev = sorted(set(existing.get('files', {}).keys()) - new_resolved)
        if missing_prev:
            print(
                f'keytool: --amend for layer {args.layer!r} cannot drop previously locked file(s): {", ".join(missing_prev)}',
                file=sys.stderr,
            )
            return 1

    try:
        files = _verify_files_match_receipt([Path(fp) for fp in args.files], rec_files)
    except ValueError as exc:
        print(f'keytool: {exc}', file=sys.stderr)
        return 1

    manifest['layers'][args.layer] = {
        'locked_at': _now_iso(),
        'key_sha256': key_sha,
        'cases_sha256': cases_sha,
        'layer_cases_sha256': layer_cases_sha,
        'files': files,
    }
    _write_json(manifest_path, manifest)
    print(f'LOCKED LAYER {args.layer}: {len(files)} file(s) (layer_cases_sha256={layer_cases_sha[:12]})')
    return 0


def cmd_check_layers(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    if not manifest_path.exists():
        print(f'keytool: manifest not found: {manifest_path}', file=sys.stderr)
        return 2
    try:
        manifest = json.loads(manifest_path.read_text())
        if not isinstance(manifest, dict) or not isinstance(manifest.get('layers'), dict):
            raise ValueError('manifest missing layers object')
    except Exception as exc:
        print(f'keytool: corrupt manifest {manifest_path}: {exc}', file=sys.stderr)
        return 2

    amended = set(args.amend or [])
    amended_cases: list[dict] = []
    amended_rec_files: dict[str, str] = {}
    if amended:
        if not args.amended_key or not args.amended_receipt:
            print(
                'keytool: --amend requires --amended-key and --amended-receipt '
                '(an accepted-layer change needs a locked amended key and passing grade receipt)',
                file=sys.stderr,
            )
            return 2
        try:
            _, _, amended_cases, amended_rec_files = _load_key_and_receipt(
                Path(args.amended_key), Path(args.amended_receipt)
            )
        except ValueError as exc:
            print(f'keytool: invalid amended key/receipt: {exc}', file=sys.stderr)
            return 1

    violations: list[str] = []
    for layer, info in manifest.get('layers', {}).items():
        changed = []
        layer_paths: list[Path] = []
        for fp, expected_sha in info.get('files', {}).items():
            p = Path(fp)
            layer_paths.append(p)
            if not p.is_file():
                changed.append(f'{fp} (deleted)')
            elif _sha256_file(p) != expected_sha:
                changed.append(fp)
        if changed:
            if layer in amended:
                new_layer_sha = _layer_cases_digest(amended_cases, layer)
                if new_layer_sha is None:
                    violations.append(f'layer {layer} declared --amend but amended key has no cases for layer {layer}')
                elif new_layer_sha == info.get('layer_cases_sha256'):
                    violations.append(
                        f'layer {layer} declared --amend but amended key cases for layer {layer} are unchanged'
                    )
                else:
                    try:
                        _verify_files_match_receipt(layer_paths, amended_rec_files)
                    except ValueError as exc:
                        violations.append(f'layer {layer} amendment receipt mismatch: {exc}')
            else:
                violations.append(f'undeclared edit to accepted layer {layer}: {", ".join(changed)}')

    out = {'ok': not violations, 'violations': violations, 'amended': sorted(amended)}
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        if violations:
            for v in violations:
                print(f'FAIL: {v}', file=sys.stderr)
        else:
            print('OK: accepted layers intact')
    return 0 if not violations else 1


# --- Subcommand: overlap (clean room) -------------------------------------------------------------------------

def _tokenize(text: str, masks: list[str]) -> tuple[list[str], list[tuple[str, bool]]]:
    for m in masks:
        text = text.replace(m, ' ')
    raw: list[str] = []
    norm: list[tuple[str, bool]] = []
    for m in TOKEN_RE.finditer(text):
        kind = m.lastgroup
        val = m.group()
        raw.append(val)
        if kind in ('STR', 'NUM'):
            norm.append(('LIT', False))
        elif kind == 'ID':
            norm.append((val if val in PY_KEYWORDS else 'ID', False))
        else:
            norm.append((val, True))
    return raw, norm


MIN_BASE_SPAN = 12
MIN_ROTATED_FRAGMENT = 5


def _base_elem_at(seq: list[tuple[str, str]], pos: int, end: int) -> tuple[tuple[str, str], int] | None:
    """Parse one simple container element (literal, signed number, or simple/qualified identifier) at pos."""
    ck, cv = seq[pos]
    if ck in ('STR', 'NUM'):
        return (ck, cv), pos + 1
    if ck == 'ID':
        parts = [cv]
        nxt = pos + 1
        while nxt + 1 < end and seq[nxt][0] == 'OP' and seq[nxt][1] in ('.', '::') and seq[nxt + 1][0] == 'ID':
            parts.append(seq[nxt][1])
            parts.append(seq[nxt + 1][1])
            nxt += 2
        if len(parts) == 1:
            return ('ID', cv), nxt
        return ('QUAL', ''.join(parts)), nxt
    if ck == 'OP' and cv == '-' and pos + 1 < end and seq[pos + 1][0] == 'NUM':
        return ('NUM', '-' + seq[pos + 1][1]), pos + 2
    return None


def _is_in_order_subseq(sub: list[tuple[str, str]], seq: list[tuple[str, str]]) -> bool:
    """Return True if all elements of sub appear in seq in strictly increasing index order."""
    it = iter(seq)
    for item in sub:
        for cand in it:
            if cand == item:
                break
        else:
            return False
    return True


def _is_base_lit_sep(tok: tuple[str, str]) -> bool:
    return tok[0] == 'OP' and tok[1] in LITERAL_CONTAINER_SEP_OPS


def _extract_base_elems(seq: list[tuple[str, str]], lo: int, hi: int) -> list[tuple[str, str]]:
    elems: list[tuple[str, str]] = []
    pos = lo
    while pos < hi:
        el = _base_elem_at(seq, pos, hi)
        if el is not None:
            elems.append(el[0])
            pos = el[1]
        else:
            pos += 1
    return elems


def _subseq_contains(haystack: list[tuple[str, str]], lo: int, hi: int, needle: list[tuple[str, str]]) -> bool:
    nlen = len(needle)
    if nlen == 0 or hi - lo < nlen:
        return False
    first = needle[0]
    for pos in range(lo, hi - nlen + 1):
        if haystack[pos] == first and haystack[pos:pos + nlen] == needle:
            return True
    return False


def _base_discounted_positions(
    base_a: list[tuple[str, str]],
    base_b: list[tuple[str, str]],
    i: int,
    j: int,
    n: int,
    base_index: tuple[list[list[tuple[str, str]]], dict[tuple[tuple[str, str], ...], list[tuple[int, int]]]],
    k_base: int,
    shared_a: list[bool] | None = None,
    shared_b: list[bool] | None = None,
    shared_run: list[bool] | None = None,
) -> set[int]:
    """Return run offsets m in [0, n) discounted as base-commit code.

    Only contiguous sub-spans (>= k_base, mixing operators and non-operators, matching both candidate and oracle
    verbatim) that appear in a single base file in strictly increasing base order are discounted. Independent
    insertions or appends between/after in-order base blocks are allowed; reordered/rotated base blocks or
    container element lists (including single-element moves in arrays containing identifiers) are not discounted.
    """
    seqs, span_idx = base_index
    if not span_idx or n < k_base:
        return set()

    def is_shared(pos: int) -> bool:
        if shared_run is not None:
            return shared_run[pos]
        return shared_a is not None and shared_b is not None and shared_a[i + pos] and shared_b[j + pos]

    file_spans: dict[int, list[tuple[int, int, int]]] = {}
    for m in range(n - k_base + 1):
        if base_a[i + m][0] == 'BREAK' or base_a[i + m] != base_b[j + m]:
            continue
        window = base_a[i + m:i + m + k_base]
        if any(ck == 'BREAK' for ck, _ in window):
            continue
        if window != base_b[j + m:j + m + k_base]:
            continue
        hits = span_idx.get(tuple(window))
        if not hits:
            continue
        for s_idx, b_pos in hits:
            sseq = seqs[s_idx]
            if (
                m > 0
                and b_pos > 0
                and base_a[i + m - 1][0] != 'BREAK'
                and base_a[i + m - 1] == base_b[j + m - 1] == sseq[b_pos - 1]
            ):
                continue
            ln = k_base
            while (
                m + ln < n
                and b_pos + ln < len(sseq)
                and base_a[i + m + ln][0] != 'BREAK'
                and base_a[i + m + ln] == base_b[j + m + ln] == sseq[b_pos + ln]
            ):
                ln += 1
            span = base_a[i + m:i + m + ln]
            if any(ck == 'OP' for ck, _ in span) and any(ck != 'OP' for ck, _ in span):
                file_spans.setdefault(s_idx, []).append((m, m + ln, b_pos - m))
    if not file_spans:
        return set()

    covered_all: set[int] = set()
    for spans in file_spans.values():
        for lo, hi, _ in spans:
            for pos in range(lo, hi):
                if is_shared(pos):
                    continue
                covered_all.add(pos)
    if not covered_all:
        return set()

    pts = sorted(covered_all)
    num_pts = len(pts)

    # Precompute verbatim-matched comma-separated container element runs ([...], (...), {...}) in [0, n).
    container_runs: list[tuple[int, int, list[tuple[str, str]]]] = []
    pos_c = 0
    while pos_c < n:
        if base_a[i + pos_c][0] == 'BREAK' or base_a[i + pos_c] != base_b[j + pos_c]:
            pos_c += 1
            continue
        el0 = _base_elem_at(base_a, i + pos_c, i + n)
        if el0 is None:
            pos_c += 1
            continue
        el_end0 = el0[1] - i
        if any(base_a[i + t][0] == 'BREAK' or base_a[i + t] != base_b[j + t] for t in range(pos_c, el_end0)):
            pos_c += 1
            continue
        run_elems: list[tuple[str, str]] = [el0[0]]
        cur = el_end0
        last_end = el_end0
        saw_comma = False
        while cur < n:
            if base_a[i + cur][0] == 'BREAK' or base_a[i + cur] != base_b[j + cur]:
                break
            if base_a[i + cur] == ('OP', ','):
                saw_comma = True
                cur += 1
                continue
            if _is_base_lit_sep(base_a[i + cur]):
                cur += 1
                continue
            el_c = _base_elem_at(base_a, i + cur, i + n)
            if el_c is not None and saw_comma:
                c_end = el_c[1] - i
                if any(base_a[i + t][0] == 'BREAK' or base_a[i + t] != base_b[j + t] for t in range(cur, c_end)):
                    break
                run_elems.append(el_c[0])
                cur = c_end
                last_end = c_end
            else:
                break
        if saw_comma and len(run_elems) >= 2:
            c_lo = pos_c
            if c_lo > 0 and base_a[i + c_lo - 1] in (('OP', '['), ('OP', '('), ('OP', '{')) and base_a[i + c_lo - 1] == base_b[j + c_lo - 1]:
                c_lo -= 1
            c_hi = last_end
            if c_hi < n and base_a[i + c_hi] == ('OP', ',') and base_a[i + c_hi] == base_b[j + c_hi]:
                c_hi += 1
            if c_hi < n and base_a[i + c_hi] in (('OP', ']'), ('OP', ')'), ('OP', '}')) and base_a[i + c_hi] == base_b[j + c_hi]:
                c_hi += 1
            container_runs.append((c_lo, c_hi, run_elems))
            pos_c = c_hi
        else:
            pos_c = last_end

    # Precompute uncovered non-shared verbatim gaps in [0, n) for adjacent short-fragment rotation checks.
    uncovered_gaps: list[tuple[int, int]] = []
    g_pos = 0
    while g_pos < n:
        if (
            g_pos in covered_all
            or base_a[i + g_pos][0] == 'BREAK'
            or base_a[i + g_pos] != base_b[j + g_pos]
            or is_shared(g_pos)
        ):
            g_pos += 1
            continue
        g_start = g_pos
        while (
            g_pos < n
            and g_pos not in covered_all
            and base_a[i + g_pos][0] != 'BREAK'
            and base_a[i + g_pos] == base_b[j + g_pos]
            and not is_shared(g_pos)
        ):
            g_pos += 1
        if g_pos - g_start >= MIN_ROTATED_FRAGMENT:
            uncovered_gaps.append((g_start, g_pos))

    inf = 10**18
    best_discounted: set[int] = set()
    for s_idx, spans in file_spans.items():
        # Allow trimming a small (< k_base) boundary overlap when an insertion shares leading tokens
        # with the immediately following unchanged base span (e.g. `print(x)` before `print(a)`).
        expanded: list[tuple[int, int, int, int, int]] = []
        base_starts = sorted({m_lo + diag for m_lo, _, diag in spans})
        base_ends = sorted({m_hi + diag for _, m_hi, diag in spans})
        for m_lo, m_hi, diag in spans:
            u = bisect.bisect_left(pts, m_lo)
            v = bisect.bisect_left(pts, m_hi)
            if u < v:
                expanded.append((u, v, m_lo, m_hi, diag))
                b_lo = m_lo + diag
                b_hi = m_hi + diag
                # Right-trim when another span starts in base within < k_base of this span's base end.
                for bs in base_starts:
                    if b_lo + k_base <= bs < b_hi and b_hi - bs < k_base:
                        trim_m_hi = bs - diag
                        v_trim = bisect.bisect_left(pts, trim_m_hi)
                        if u < v_trim < v:
                            expanded.append((u, v_trim, m_lo, trim_m_hi, diag))
                # Left-trim when another span ends in base within < k_base of this span's base start.
                for be in base_ends:
                    if b_lo < be <= b_hi - k_base and be - b_lo < k_base:
                        trim_m_lo = be - diag
                        u_trim = bisect.bisect_left(pts, trim_m_lo)
                        if u < u_trim < v:
                            expanded.append((u_trim, v, trim_m_lo, m_hi, diag))
        if not expanded:
            continue
        # Check if an ordered chain covers all of pts, or covers all of pts except tiny (< k_base)
        # trimmed boundary tails between two in-order spans.
        expanded.sort(key=lambda item: (item[1], item[0]))
        # State at v: best (covered_count, -end_b) achievable ending at pts[v - 1].
        # Allow skipping < k_base leading boundary tokens (w == 0, u < k_base), < k_base interior trimmed tokens,
        # and < k_base trailing boundary tokens, while preferring maximum covered_count (then earliest end_b).
        best_score: list[tuple[int, int]] = [(-1, -inf)] * (num_pts + 1)
        best_score[0] = (0, 1)  # end_b = -1 -> -end_b = 1
        parent: list[tuple[int, int, int, int, bool] | None] = [None] * (num_pts + 1)
        for u, v, m_lo, m_hi, diag in expanded:
            end_b = pts[v - 1] + diag
            for w in range(u, v):
                cov_w, neg_eb_w = best_score[w]
                if cov_w >= 0 and (-neg_eb_w) < pts[w] + diag:
                    cand = (cov_w + (v - w), -end_b)
                    if cand > best_score[v]:
                        best_score[v] = cand
                        parent[v] = (w, m_lo, m_hi, diag, True)
            for w in range(max(0, u - (k_base - 1)), u):
                cov_w, neg_eb_w = best_score[w]
                if cov_w >= 0 and (-neg_eb_w) < pts[u] + diag and u - w < k_base:
                    cand = (cov_w + (v - u), -end_b)
                    if cand > best_score[v]:
                        best_score[v] = cand
                        parent[v] = (w, m_lo, m_hi, diag, False)
        cur_v = -1
        best_final = (-1, -inf)
        for end_v in range(num_pts, max(0, num_pts - k_base), -1):
            if best_score[end_v] > best_final:
                best_final = best_score[end_v]
                cur_v = end_v
        if cur_v <= 0 or best_final[0] <= 0:
            continue

        # Reconstruct monotonic chain of (seg_lo, seg_hi, diag) and the exact discounted offsets.
        chain: list[tuple[int, int, int]] = []
        discounted: set[int] = set()
        while cur_v > 0:
            step = parent[cur_v]
            assert step is not None
            w, m_lo, m_hi, diag, full_from_w = step
            seg_start_idx = w if full_from_w else bisect.bisect_left(pts, m_lo)
            seg_lo = pts[seg_start_idx]
            seg_hi = pts[cur_v - 1] + 1
            chain.append((seg_lo, seg_hi, diag))
            for k_idx in range(seg_start_idx, cur_v):
                discounted.add(pts[k_idx])
            cur_v = w
        chain.reverse()

        sseq = seqs[s_idx]

        # Reject partial discounting of rotated/reordered container element runs (including 1-element moves
        # in arrays containing identifiers), while allowing independent appends that don't move base elements.
        for c_lo, c_hi, _ in container_runs:
            if any(seg_lo <= c_lo and c_hi <= seg_hi for seg_lo, seg_hi, _ in chain):
                continue
            raw_ov_segs = [
                (max(c_lo, seg_lo), min(c_hi, seg_hi), diag)
                for seg_lo, seg_hi, diag in chain
                if min(c_hi, seg_hi) > max(c_lo, seg_lo)
            ]
            if not raw_ov_segs:
                continue
            # Snap segment endpoints so they never split a multi-token element (e.g. `Codes.V13` or `-5`).
            elem_spans: list[tuple[int, int]] = []
            ep = c_lo
            while ep < c_hi:
                el_hit = _base_elem_at(base_a, i + ep, i + c_hi)
                if el_hit is not None:
                    e_end = el_hit[1] - i
                    elem_spans.append((ep, e_end))
                    ep = e_end
                else:
                    ep += 1
            ov_segs: list[tuple[int, int, int]] = []
            for s_lo, s_hi, diag in raw_ov_segs:
                for e_lo, e_hi in elem_spans:
                    if e_lo < s_lo < e_hi:
                        s_lo = e_hi
                    if e_lo < s_hi < e_hi:
                        s_hi = e_lo
                if s_lo < s_hi:
                    ov_segs.append((s_lo, s_hi, diag))
            if not ov_segs:
                continue
            ov_lo, _, first_diag = ov_segs[0]
            _, ov_hi, last_diag = ov_segs[-1]
            b_ov_lo = ov_lo + first_diag
            b_ov_hi = ov_hi + last_diag
            # Walk backward/forward in sseq to find the enclosing base container bounds.
            base_c_lo = b_ov_lo
            while base_c_lo > 0:
                prev_tok = sseq[base_c_lo - 1]
                if prev_tok in (('OP', '['), ('OP', '('), ('OP', '{')):
                    base_c_lo -= 1
                    break
                if prev_tok[0] in ('STR', 'NUM', 'ID') or prev_tok in (('OP', ','), ('OP', '.'), ('OP', '::')) or (
                    prev_tok == ('OP', '-') and sseq[base_c_lo][0] == 'NUM'
                ):
                    base_c_lo -= 1
                else:
                    break
            base_c_hi = b_ov_hi
            while base_c_hi < len(sseq):
                cur_tok = sseq[base_c_hi]
                if cur_tok in (('OP', ']'), ('OP', ')'), ('OP', '}')):
                    base_c_hi += 1
                    break
                if cur_tok[0] in ('STR', 'NUM', 'ID') or cur_tok in (('OP', ','), ('OP', '.'), ('OP', '::')):
                    base_c_hi += 1
                elif cur_tok == ('OP', '-') and base_c_hi + 1 < len(sseq) and sseq[base_c_hi + 1][0] == 'NUM':
                    base_c_hi += 2
                else:
                    break
            base_anchored: list[tuple[str, str]] = []
            run_anchored: list[tuple[str, str]] = []
            unmatched_base_set: set[tuple[str, str]] = set()
            base_pref = _extract_base_elems(sseq, base_c_lo, b_ov_lo)
            unmatched_base_set.update(base_pref)
            base_anchored.extend(base_pref)
            run_anchored.extend(_extract_base_elems(base_a, i + c_lo, i + ov_lo))
            for g_i in range(len(ov_segs)):
                anchor = ('ANCHOR', str(g_i))
                base_anchored.append(anchor)
                run_anchored.append(anchor)
                if g_i + 1 < len(ov_segs):
                    _, prev_hi, prev_diag = ov_segs[g_i]
                    next_lo, _, next_diag = ov_segs[g_i + 1]
                    b_gap_lo = prev_hi + prev_diag
                    b_gap_hi = next_lo + next_diag
                    if b_gap_lo < b_gap_hi:
                        bg = _extract_base_elems(sseq, b_gap_lo, b_gap_hi)
                        unmatched_base_set.update(bg)
                        base_anchored.extend(bg)
                    if prev_hi < next_lo:
                        run_anchored.extend(_extract_base_elems(base_a, i + prev_hi, i + next_lo))
            base_suff = _extract_base_elems(sseq, b_ov_hi, base_c_hi)
            unmatched_base_set.update(base_suff)
            base_anchored.extend(base_suff)
            run_anchored.extend(_extract_base_elems(base_a, i + ov_hi, i + c_hi))
            filtered_run = [el for el in run_anchored if el[0] == 'ANCHOR' or el in unmatched_base_set]
            rotated_container = bool(unmatched_base_set) and not _is_in_order_subseq(filtered_run, base_anchored)
            if rotated_container:
                for pos in range(c_lo, c_hi):
                    discounted.discard(pos)

        # Reject discounting of a segment when an adjacent base fragment (< k_base) was rotated across it.
        if uncovered_gaps and discounted:
            for idx_s, (seg_lo, seg_hi, diag) in enumerate(chain):
                b_lo = seg_lo + diag
                b_hi = seg_hi + diag
                prev_b_hi = (chain[idx_s - 1][1] + chain[idx_s - 1][2]) if idx_s > 0 else 0
                next_b_lo = (chain[idx_s + 1][0] + chain[idx_s + 1][2]) if idx_s + 1 < len(chain) else len(sseq)
                rotated = False
                for g_lo, g_hi in uncovered_gaps:
                    if g_lo >= seg_hi:
                        for end_b in (b_lo, b_lo - 1):
                            if end_b - MIN_ROTATED_FRAGMENT < prev_b_hi:
                                continue
                            for g_end in range(g_lo + MIN_ROTATED_FRAGMENT, g_hi + 1):
                                ln = 0
                                while (
                                    g_end - ln > g_lo
                                    and end_b - ln > prev_b_hi
                                    and base_a[i + g_end - 1 - ln] == sseq[end_b - 1 - ln]
                                ):
                                    ln += 1
                                if ln >= MIN_ROTATED_FRAGMENT:
                                    frag = base_a[i + g_end - ln:i + g_end]
                                    if (
                                        any(ck == 'OP' for ck, _ in frag)
                                        and any(ck != 'OP' for ck, _ in frag)
                                        and not _subseq_contains(sseq, b_hi, next_b_lo, frag)
                                    ):
                                        rotated = True
                                        break
                            if rotated:
                                break
                    elif g_hi <= seg_lo:
                        for start_b in (b_hi, b_hi + 1):
                            if start_b + MIN_ROTATED_FRAGMENT > next_b_lo:
                                continue
                            for g_start in range(g_lo, g_hi - MIN_ROTATED_FRAGMENT + 1):
                                ln = 0
                                while (
                                    g_start + ln < g_hi
                                    and start_b + ln < next_b_lo
                                    and base_a[i + g_start + ln] == sseq[start_b + ln]
                                ):
                                    ln += 1
                                if ln >= MIN_ROTATED_FRAGMENT:
                                    frag = base_a[i + g_start:i + g_start + ln]
                                    if (
                                        any(ck == 'OP' for ck, _ in frag)
                                        and any(ck != 'OP' for ck, _ in frag)
                                        and not _subseq_contains(sseq, prev_b_hi, b_lo, frag)
                                    ):
                                        rotated = True
                                        break
                            if rotated:
                                break
                    if rotated:
                        break
                if rotated:
                    for pos in range(seg_lo, seg_hi):
                        discounted.discard(pos)

        if len(discounted) > len(best_discounted):
            best_discounted = discounted
    return best_discounted

def _max_exact_run(
    a: list[str],
    b: list[str],
    seed_k: int,
    shared_a: list[bool] | None = None,
    shared_b: list[bool] | None = None,
    *,
    base_a: list[tuple[str, str]] | None = None,
    base_b: list[tuple[str, str]] | None = None,
    base_index: tuple[list[list[tuple[str, str]]], dict[tuple[tuple[str, str], ...], list[tuple[int, int]]]] | None = None,
    min_base_span: int = MIN_BASE_SPAN,
) -> int:
    k = max(1, min(6, seed_k))
    if len(a) < k or len(b) < k:
        return 0
    idx: dict[tuple[str, ...], list[int]] = {}
    for j in range(len(b) - k + 1):
        idx.setdefault(tuple(b[j:j + k]), []).append(j)
    best = 0
    for i in range(len(a) - k + 1):
        for j in idx.get(tuple(a[i:i + k]), ()):
            if i > 0 and j > 0 and a[i - 1] == b[j - 1]:
                continue
            n = k
            while i + n < len(a) and j + n < len(b) and a[i + n] == b[j + n]:
                n += 1
            base_disc = (
                _base_discounted_positions(base_a, base_b, i, j, n, base_index, min_base_span, shared_a, shared_b)
                if base_index is not None and base_a is not None and base_b is not None
                else set()
            )
            if (shared_a is not None and shared_b is not None) or base_disc:
                eff = sum(
                    1 for m in range(n)
                    if m not in base_disc and not (
                        shared_a is not None and shared_b is not None and shared_a[i + m] and shared_b[j + m]
                    )
                )
            else:
                eff = n
            if eff > best:
                best = eff
    return best


def _max_norm_run(
    a: list[tuple[str, bool]],
    b: list[tuple[str, bool]],
    seed_k: int,
    shared_a: list[bool] | None = None,
    shared_b: list[bool] | None = None,
    *,
    base_a: list[tuple[str, str]] | None = None,
    base_b: list[tuple[str, str]] | None = None,
    base_index: tuple[list[list[tuple[str, str]]], dict[tuple[tuple[str, str], ...], list[tuple[int, int]]]] | None = None,
    min_base_span: int = MIN_BASE_SPAN,
) -> tuple[int, int]:
    k = max(1, min(8, seed_k))
    min_punct = min(6, max(1, seed_k // 3))
    if len(a) < k or len(b) < k:
        return 0, 0
    a_tok = [t for t, _ in a]
    b_tok = [t for t, _ in b]
    idx: dict[tuple[str, ...], list[int]] = {}
    for j in range(len(b_tok) - k + 1):
        idx.setdefault(tuple(b_tok[j:j + k]), []).append(j)
    best_len, best_punct = 0, 0
    for i in range(len(a_tok) - k + 1):
        for j in idx.get(tuple(a_tok[i:i + k]), ()):
            if i > 0 and j > 0 and a_tok[i - 1] == b_tok[j - 1]:
                continue
            n = k
            while i + n < len(a_tok) and j + n < len(b_tok) and a_tok[i + n] == b_tok[j + n]:
                n += 1
            if base_index is not None and base_a is not None and base_b is not None:
                joint_shared = (
                    [shared_a[i + m] and shared_b[j + m] for m in range(n)]
                    if shared_a is not None and shared_b is not None
                    else None
                )
                base_disc = (
                    _base_discounted_positions(base_a, base_a, i, i, n, base_index, min_base_span, shared_run=joint_shared)
                    & _base_discounted_positions(base_b, base_b, j, j, n, base_index, min_base_span, shared_run=joint_shared)
                )
            else:
                base_disc = set()
            if (shared_a is not None and shared_b is not None) or base_disc:
                eff_n = sum(
                    1 for m in range(n)
                    if m not in base_disc and not (
                        shared_a is not None and shared_b is not None and shared_a[i + m] and shared_b[j + m]
                    )
                )
                eff_punct = sum(
                    1 for m in range(n)
                    if a[i + m][1] and m not in base_disc and not (
                        shared_a is not None and shared_b is not None and shared_a[i + m] and shared_b[j + m]
                    )
                )
            else:
                eff_n = n
                eff_punct = sum(1 for _, is_p in a[i:i + n] if is_p)
            if eff_punct >= min_punct and eff_n > best_len:
                best_len, best_punct = eff_n, eff_punct
    return best_len, best_punct


def cmd_overlap(args: argparse.Namespace) -> int:
    if args.exact_limit < 1 or args.norm_limit < 1:
        print('keytool: --exact-limit and --norm-limit must be >= 1', file=sys.stderr)
        return 2
    try:
        notes = Path(args.notes).read_text()
        orig = Path(args.original).read_text()
        masks = [line.strip() for line in Path(args.mask_file).read_text().splitlines() if line.strip()] if args.mask_file else []
    except Exception as exc:
        print(f'keytool: cannot read files: {exc}', file=sys.stderr)
        return 2
    forbidden = [n.strip() for n in args.forbidden_names.split(',') if n.strip()] if args.forbidden_names else []
    hits = [n for n in forbidden if re.search(rf'(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])', notes)]
    raw_n, norm_n = _tokenize(notes, masks)
    raw_o, norm_o = _tokenize(orig, masks)
    exact_run = _max_exact_run(raw_n, raw_o, args.exact_limit)
    norm_run, norm_punct = _max_norm_run(norm_n, norm_o, args.norm_limit)
    flagged = bool(hits) or exact_run >= args.exact_limit or norm_run >= args.norm_limit
    res = {
        'flagged': flagged,
        'exact_run': exact_run,
        'norm_run': norm_run,
        'norm_punct': norm_punct,
        'forbidden_hits': hits,
    }
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        state = 'FLAGGED' if flagged else 'CLEAN'
        print(f'{state}: exact_run={exact_run}, norm_run={norm_run} (punct={norm_punct}), forbidden_hits={hits}')
    return 1 if flagged else 0


# --- Pluggable grading backend, copy check, executable two-family & old-code oracles --------------------------

PY_COMMENT_OR_STR_RE = re.compile(
    r'"""[\s\S]*?"""'
    r"|'''[\s\S]*?'''"
    r'|"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])*'"
    r'|(?P<COMMENT>#[^\n]*)'
)

C_COMMENT_OR_STR_RE = re.compile(
    r'"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])*'"
    r'|`(?:\\.|[^`\\])*`'
    r'|(?P<COMMENT>/\*[\s\S]*?\*/|//[^\n]*)'
)

GENERIC_COMMENT_OR_STR_RE = re.compile(
    r'"""[\s\S]*?"""'
    r"|'''[\s\S]*?'''"
    r'|"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])*'"
    r'|`(?:\\.|[^`\\])*`'
    r'|(?P<COMMENT>/\*[\s\S]*?\*/|(?<!\S)//[^\n]*|#[^\n]*)'
)

HASH_COMMENT_EXTS = frozenset({'.py', '.pyi', '.rb', '.sh', '.bash', '.zsh', '.yml', '.yaml', '.toml', '.pl', '.r'})
SLASH_COMMENT_EXTS = frozenset({
    '.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.rs', '.swift', '.kt', '.kts',
    '.java', '.c', '.cc', '.cpp', '.h', '.hpp', '.go', '.cs', '.dart', '.scala',
})

CODE_TOKEN_RE = re.compile(
    r"""(?P<STR>'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`)"""
    r"""|(?P<NUM>[0-9]+(?:\.[0-9]+)?)"""
    r"""|(?P<ID>[A-Za-z_][A-Za-z0-9_]*)"""
    r"""|(?P<OP>===|!==|==|!=|<=|>=|=>|&&|\|\||::|\.\.|\?\.|\?\?|<<|>>|\+=|-=|\*=|/=|//|\*\*|->|:=|[+\-*/%<>=()\[\]{}.,:;@|&^~!?])"""
)

JS_TS_KEYWORDS = frozenset({
    'async', 'await', 'break', 'case', 'catch', 'class', 'const', 'continue', 'default', 'delete',
    'do', 'else', 'enum', 'export', 'extends', 'false', 'finally', 'for', 'function', 'if',
    'implements', 'import', 'in', 'instanceof', 'interface', 'let', 'new', 'null', 'of', 'private',
    'protected', 'public', 'readonly', 'return', 'static', 'super', 'switch', 'this', 'throw',
    'true', 'try', 'type', 'typeof', 'undefined', 'var', 'void', 'while', 'yield',
})

RUST_KEYWORDS = frozenset({
    'as', 'async', 'await', 'break', 'const', 'continue', 'crate', 'else', 'enum', 'extern',
    'false', 'fn', 'for', 'if', 'impl', 'in', 'let', 'loop', 'match', 'mod', 'move', 'mut', 'pub',
    'ref', 'return', 'self', 'Self', 'static', 'struct', 'super', 'trait', 'true', 'type', 'unsafe',
    'use', 'where', 'while',
})

SWIFT_KEYWORDS = frozenset({
    'as', 'async', 'await', 'break', 'case', 'catch', 'class', 'continue', 'default', 'defer',
    'do', 'else', 'enum', 'extension', 'false', 'for', 'func', 'guard', 'if', 'import', 'in',
    'init', 'let', 'nil', 'private', 'protocol', 'public', 'repeat', 'return', 'self', 'Self',
    'static', 'struct', 'switch', 'throw', 'throws', 'true', 'try', 'var', 'where', 'while',
})

KOTLIN_KEYWORDS = frozenset({
    'as', 'break', 'class', 'continue', 'do', 'else', 'false', 'for', 'fun', 'if', 'in',
    'interface', 'is', 'null', 'object', 'override', 'package', 'private', 'protected', 'public',
    'return', 'super', 'this', 'throw', 'true', 'try', 'val', 'var', 'when', 'while',
})

GENERIC_KEYWORDS = frozenset({
    'break', 'case', 'catch', 'class', 'continue', 'default', 'do', 'else', 'enum', 'false',
    'False', 'for', 'if', 'None', 'null', 'return', 'struct', 'switch', 'true', 'True', 'try',
    'while',
})


def _keywords_for_suffix(suffix: str) -> frozenset[str]:
    ext = suffix.lower()
    if ext in ('.py', '.pyi'):
        return PY_KEYWORDS
    if ext in ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs'):
        return JS_TS_KEYWORDS
    if ext == '.rs':
        return RUST_KEYWORDS
    if ext == '.swift':
        return SWIFT_KEYWORDS
    if ext in ('.kt', '.kts'):
        return KOTLIN_KEYWORDS
    return GENERIC_KEYWORDS


def _strip_comments(text: str, suffix: str = '') -> str:
    ext = suffix.lower()
    if ext in HASH_COMMENT_EXTS:
        pattern = PY_COMMENT_OR_STR_RE
    elif ext in SLASH_COMMENT_EXTS:
        pattern = C_COMMENT_OR_STR_RE
    else:
        pattern = GENERIC_COMMENT_OR_STR_RE
    return pattern.sub(lambda m: ' ' if m.group('COMMENT') is not None else m.group(0), text)


LITERAL_FLAT_SEP_OPS = frozenset({',', '|'})
LITERAL_CONTAINER_SEP_OPS = frozenset({',', ':', '|', '(', ')', '[', ']', '{', '}'})
BOOL_NULL_LITERALS = frozenset({'true', 'false', 'True', 'False', 'null', 'None', 'nil'})
UNESCAPED_TEMPLATE_INTERP_RE = re.compile(r'(?<!\\)(?:\\\\)*\$\{')
JS_TEMPLATE_ESC_RE = re.compile(r'\\(x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|.)')
JS_SIMPLE_ESCAPES = {
    'n': '\n', 'r': '\r', 't': '\t', 'b': '\b', 'f': '\f', 'v': '\v',
    '0': '\0', '\\': '\\', '`': '`', "'": "'", '"': '"', '$': '$',
}
# Tokenizer for shared prose/markdown/JSON/code files: excludes backtick-as-string so markdown inline code
# (`{"status": "ok", ...}`) and fenced blocks tokenize their contents, and ignores apostrophes inside
# contractions/possessives (e.g. keytool's, don't) so they never swallow code snippets on the same line.
SHARED_TOKEN_RE = re.compile(
    r"""(?P<STR>(?<![A-Za-z0-9_])'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*")"""
    r"""|(?P<NUM>[0-9]+(?:\.[0-9]+)?)"""
    r"""|(?P<ID>[A-Za-z_][A-Za-z0-9_]*)"""
    r"""|(?P<OP>===|!==|==|!=|<=|>=|=>|&&|\|\||::|\.\.|\?\.|\?\?|<<|>>|\+=|-=|\*=|/=|//|\*\*|->|:=|[+\-*/%<>=()\[\]{}.,:;@|&^~!?])"""
)


def _combine_utf16_surrogates(text: str) -> str:
    """Combine valid UTF-16 surrogate pairs (e.g. from JS/TS \\uD83D\\uDE00 escapes) into Unicode scalar values."""
    if not any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        return text
    try:
        return text.encode('utf-16', 'surrogatepass').decode('utf-16')
    except UnicodeError:
        return text


def _decode_js_template_escapes(raw_inner: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        seq = m.group(1)
        if seq in JS_SIMPLE_ESCAPES:
            return JS_SIMPLE_ESCAPES[seq]
        if seq.startswith('x') and len(seq) == 3:
            return chr(int(seq[1:], 16))
        if seq.startswith('u{') and seq.endswith('}'):
            cp = int(seq[2:-1], 16)
            return chr(cp) if 0 <= cp <= 0x10FFFF else m.group(0)
        if seq.startswith('u') and len(seq) == 5:
            return chr(int(seq[1:], 16))
        return seq
    return _combine_utf16_surrogates(JS_TEMPLATE_ESC_RE.sub(_repl, raw_inner))


def _str_candidate_in_request(candidate: str, request_text: str) -> bool:
    if not candidate:
        return ('""' in request_text) or ("''" in request_text) or ('``' in request_text)
    if len(candidate) == 1 and candidate.isalpha():
        return any(f'{q}{candidate}{q}' in request_text for q in ('"', "'", '`'))
    pre = r'(?<![A-Za-z0-9_])' if (candidate[0].isalnum() or candidate[0] == '_') else ''
    suf = r'(?![A-Za-z0-9_])' if (candidate[-1].isalnum() or candidate[-1] == '_') else ''
    return re.search(pre + re.escape(candidate) + suf, request_text) is not None


JS_TS_SUFFIXES = frozenset({'.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs'})


def _literal_in_request(kind: str, val: str, request_text: str, suffix: str = '') -> bool:
    """Return True iff the literal token's value (or escaped source spelling) appears in the request text."""
    if not request_text:
        return False
    if kind == 'BOOL_NULL':
        return False
    if kind == 'STR':
        raw_inner = val[1:-1] if len(val) >= 2 else ''
        if val.startswith('`') and val.endswith('`') and len(val) >= 2:
            if UNESCAPED_TEMPLATE_INTERP_RE.search(raw_inner):
                return False
            inner = _decode_js_template_escapes(raw_inner)
        else:
            try:
                parsed = ast.literal_eval(val)
                if not isinstance(parsed, str):
                    return False
                inner = _combine_utf16_surrogates(parsed) if suffix.lower() in JS_TS_SUFFIXES else parsed
            except Exception:
                inner = raw_inner
        if _str_candidate_in_request(inner, request_text):
            return True
        if raw_inner != inner and raw_inner and _str_candidate_in_request(raw_inner, request_text):
            return True
        return False
    if kind == 'NUM':
        pre = r'(?<![A-Za-z0-9_.])' if val.startswith('-') else r'(?<![A-Za-z0-9_.-])'
        suf = r'(?![A-Za-z0-9_]|\.[0-9])'
        return re.search(pre + re.escape(val) + suf, request_text) is not None
    return False


FENCED_CODE_BLOCK_RE = re.compile(
    r'^[ \t]*(?P<fence>(?P<fchar>`|~)(?P=fchar){2,})[ \t]*(?P<lang>[A-Za-z0-9_.+-]*)[ \t]*\n'
    r'(?P<body>[\s\S]*?)^[ \t]*(?P=fence)(?P=fchar)*[ \t]*$',
    re.MULTILINE,
)

FENCE_LANG_TO_SUFFIX = {
    'py': '.py', 'python': '.py', 'python3': '.py', 'pyi': '.pyi',
    'rb': '.rb', 'ruby': '.rb', 'sh': '.sh', 'bash': '.bash', 'zsh': '.zsh',
    'yml': '.yml', 'yaml': '.yaml', 'toml': '.toml',
    'ts': '.ts', 'typescript': '.ts', 'tsx': '.tsx',
    'js': '.js', 'javascript': '.js', 'jsx': '.jsx', 'mjs': '.mjs', 'cjs': '.cjs',
    'rs': '.rs', 'rust': '.rs', 'swift': '.swift', 'kt': '.kt', 'kotlin': '.kt', 'kts': '.kts',
    'java': '.java', 'c': '.c', 'cc': '.cc', 'cpp': '.cpp', 'c++': '.cpp', 'go': '.go', 'cs': '.cs',
}


def _canon_shared_tok(kind: str, val: str, suffix: str = '') -> tuple[str, str]:
    """Canonicalize a token for verbatim shared-span matching (quote-style and bool/null spelling invariant)."""
    if kind == 'STR':
        raw_inner = val[1:-1] if len(val) >= 2 else ''
        if val.startswith('`') and val.endswith('`') and len(val) >= 2:
            if UNESCAPED_TEMPLATE_INTERP_RE.search(raw_inner):
                return ('TEMPLATE', val)
            return ('STR', _decode_js_template_escapes(raw_inner))
        try:
            parsed = ast.literal_eval(val)
            if isinstance(parsed, str):
                inner = _combine_utf16_surrogates(parsed) if suffix.lower() in JS_TS_SUFFIXES else parsed
                return ('STR', inner)
        except Exception:
            pass
        return ('STR', raw_inner)
    if kind == 'ID':
        if val in ('true', 'True'):
            return ('BOOL', 'true')
        if val in ('false', 'False'):
            return ('BOOL', 'false')
        if val in ('null', 'None', 'nil'):
            return ('NULL', 'null')
        return ('ID', val)
    return (kind, val)


def _tokenize_shared_entry(text: str, suffix: str = '') -> list[tuple[str, str]]:
    """Tokenize one shared file: code files & fenced blocks strip comments and keep template literals intact;
    markdown prose outside fences strips backtick delimiters and ignores contraction apostrophes."""
    ext = suffix.lower()
    if ext in HASH_COMMENT_EXTS or ext in SLASH_COMMENT_EXTS:
        cleaned = _strip_comments(text, ext)
        return [_canon_shared_tok(m.lastgroup or '', m.group(), ext) for m in CODE_TOKEN_RE.finditer(cleaned)]

    seq: list[tuple[str, str]] = []
    pos = 0
    for fm in FENCED_CODE_BLOCK_RE.finditer(text):
        prose = text[pos:fm.start()]
        if prose:
            seq.extend(_canon_shared_tok(m.lastgroup or '', m.group()) for m in SHARED_TOKEN_RE.finditer(prose))
        lang = (fm.group('lang') or '').lower()
        block_suffix = FENCE_LANG_TO_SUFFIX.get(lang, '')
        cleaned_block = _strip_comments(fm.group('body'), block_suffix)
        seq.extend(
            _canon_shared_tok(m.lastgroup or '', m.group(), block_suffix)
            for m in CODE_TOKEN_RE.finditer(cleaned_block)
        )
        pos = fm.end()
    tail = text[pos:]
    if tail:
        seq.extend(_canon_shared_tok(m.lastgroup or '', m.group()) for m in SHARED_TOKEN_RE.finditer(tail))
    return seq


def _build_shared_span_index(
    shared_entries: list[tuple[str, str]],
    min_span: int,
) -> tuple[list[list[tuple[str, str]]], dict[tuple[tuple[str, str], ...], list[tuple[int, int]]]]:
    """Index k-grams of each shared text separately so spans never bridge across distinct shared files."""
    k = max(3, min_span)
    seqs: list[list[tuple[str, str]]] = []
    idx: dict[tuple[tuple[str, str], ...], list[tuple[int, int]]] = {}
    for s_idx, (text, suffix) in enumerate(shared_entries):
        seq = _tokenize_shared_entry(text, suffix)
        seqs.append(seq)
        for j in range(len(seq) - k + 1):
            idx.setdefault(tuple(seq[j:j + k]), []).append((s_idx, j))
    return seqs, idx


def _tokenize_base_entry(text: str, suffix: str = '') -> list[tuple[str, str]]:
    """Tokenize one base-commit source file verbatim (stripping comments only; no bool/null or quote canonicalization)."""
    cleaned = _strip_comments(text, suffix)
    return [(m.lastgroup or '', m.group()) for m in CODE_TOKEN_RE.finditer(cleaned)]


def _build_base_span_index(
    base_entries: list[tuple[str, str]],
    min_span: int = MIN_BASE_SPAN,
) -> tuple[list[list[tuple[str, str]]], dict[tuple[tuple[str, str], ...], list[tuple[int, int]]]]:
    """Index verbatim k-grams of each base file separately so spans never bridge across distinct base files."""
    k = max(3, min_span)
    seqs: list[list[tuple[str, str]]] = []
    idx: dict[tuple[tuple[str, str], ...], list[tuple[int, int]]] = {}
    for s_idx, (text, suffix) in enumerate(base_entries):
        seq = _tokenize_base_entry(text, suffix)
        seqs.append(seq)
        for j in range(len(seq) - k + 1):
            idx.setdefault(tuple(seq[j:j + k]), []).append((s_idx, j))
    return seqs, idx


def _load_shared_texts(args: argparse.Namespace) -> list[tuple[str, str]]:
    """Load non-blank UTF-8 (text, suffix) pairs from --request-file (alias) and repeatable --shared-file inputs."""
    sources: list[tuple[str, str]] = []
    raw_req_file = getattr(args, 'request_file', None)
    if raw_req_file is not None:
        if not raw_req_file.strip():
            raise ValueError('--request-file must be non-empty')
        sources.append(('request', raw_req_file))
    for raw_sf in (getattr(args, 'shared_file', None) or []):
        if not raw_sf.strip():
            raise ValueError('--shared-file must be non-empty')
        sources.append(('shared', raw_sf))

    entries: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for label, raw_path in sources:
        p = Path(raw_path)
        if not p.is_file():
            raise ValueError(f'{label} file not found: {p}')
        resolved = str(p.resolve())
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        try:
            text = p.read_text(encoding='utf-8')
        except Exception as exc:
            raise ValueError(f'cannot read {label} file {p}: {exc}') from exc
        if not text.strip():
            raise ValueError(f'{label} file is empty: {p}')
        entries.append((text, p.suffix))
    return entries


def _normalize_shared_entries(
    request_text: str = '',
    shared_texts: list[str] | list[tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    if request_text:
        entries.append((request_text, ''))
    for item in (shared_texts or []):
        if isinstance(item, tuple):
            if item[0]:
                entries.append(item)
        elif item:
            entries.append((item, ''))
    return entries


def _mark_verbatim_spans(
    ctoks: list[tuple[str, str]],
    seqs: list[list[tuple[str, str]]],
    span_idx: dict[tuple[tuple[str, str], ...], list[tuple[int, int]]],
    k_span: int,
    flags: list[bool],
) -> None:
    """Set flags for every maximal run of ctoks (>= k_span, mixing operators and non-operators) found in order in one
    indexed sequence. BREAK tokens end a run."""
    n = len(ctoks)
    for pos in range(n - k_span + 1):
        window = ctoks[pos:pos + k_span]
        if any(ck == 'BREAK' for ck, _ in window):
            continue
        hits = span_idx.get(tuple(window))
        if not hits:
            continue
        for s_idx, j in hits:
            sseq = seqs[s_idx]
            if pos > 0 and j > 0 and ctoks[pos - 1] == sseq[j - 1]:
                continue
            ln = k_span
            while (
                pos + ln < n
                and j + ln < len(sseq)
                and ctoks[pos + ln][0] != 'BREAK'
                and ctoks[pos + ln] == sseq[j + ln]
            ):
                ln += 1
            span = ctoks[pos:pos + ln]
            if any(ck == 'OP' for ck, _ in span) and any(ck != 'OP' for ck, _ in span):
                for r in range(pos, pos + ln):
                    flags[r] = True


def _tokenize_code_with_shared_flags(
    text: str,
    masks: list[str],
    suffix: str = '',
    *,
    break_tag: str = '',
    request_text: str = '',
    shared_texts: list[str] | list[tuple[str, str]] | None = None,
    shared_span_index: tuple[
        list[list[tuple[str, str]]],
        dict[tuple[tuple[str, str], ...], list[tuple[int, int]]],
    ] | None = None,
    min_request_literal_run: int = 8,
    min_shared_span: int = 12,
) -> tuple[list[str], list[tuple[str, bool]], list[bool], list[tuple[str, str]]]:
    cleaned = _strip_comments(text, suffix)
    effective_tag = break_tag or 'B'
    break_sentinel = f'__KEYTOOL_BREAK_{break_tag}__' if break_tag else ''
    keywords = _keywords_for_suffix(suffix)
    for m in masks:
        cleaned = cleaned.replace(m, f' {break_sentinel} ' if break_sentinel else ' ')
    toks: list[tuple[str, str, tuple[str, bool]]] = []
    break_idx = 0
    for m in CODE_TOKEN_RE.finditer(cleaned):
        kind = m.lastgroup or ''
        val = m.group()
        if break_sentinel and val == break_sentinel:
            tok = f'\x00{break_tag}:{break_idx}'
            break_idx += 1
            toks.append(('BREAK', tok, (tok, False)))
            continue
        if kind in ('STR', 'NUM'):
            toks.append((kind, val, ('LIT', False)))
        elif kind == 'ID':
            toks.append((kind, val, (val if val in keywords else 'ID', False)))
        else:
            toks.append((kind, val, (val, True)))

    # Verbatim tokens for base-commit matching (no bool/null or quote canonicalization; keep adjacent STR intact).
    base_toks_raw: list[tuple[str, str]] = [
        ('BREAK', f'B:{idx_t}') if k0 == 'BREAK' else (k0, v0)
        for idx_t, (k0, v0, _) in enumerate(toks)
    ]

    all_shared_entries = _normalize_shared_entries(request_text, shared_texts)
    if not all_shared_entries:
        return [val for _, val, _ in toks], [nt for _, _, nt in toks], [False] * len(toks), base_toks_raw

    combined_shared_text = '\n'.join(t for t, _ in all_shared_entries)
    min_run = max(3, min_request_literal_run)
    k_span = max(3, min_shared_span)
    n = len(toks)
    lit_masked = [False] * n
    protected_literal_run = [False] * n
    span_shared = [False] * n

    def _lit_at(pos: int) -> tuple[str, str, int] | None:
        """If toks[pos] starts a literal (STR, NUM, unary -NUM, or bool/null literal), return (kind, val, next_pos)."""
        k0, v0, _ = toks[pos]
        if k0 in ('STR', 'NUM'):
            return (k0, v0, pos + 1)
        if k0 == 'ID' and v0 in BOOL_NULL_LITERALS:
            return ('BOOL_NULL', v0, pos + 1)
        if k0 == 'OP' and v0 == '-' and pos + 1 < n and toks[pos + 1][0] == 'NUM':
            return ('NUM', '-' + toks[pos + 1][1], pos + 2)
        return None

    seqs, span_idx = (
        shared_span_index if shared_span_index is not None else _build_shared_span_index(all_shared_entries, k_span)
    )

    def _run_verbatim_in_shared(lo: int, hi: int) -> bool:
        """Return True iff the entire contiguous slice toks[lo:hi] (>= k_span, no BREAK/implicit concat)
        appears verbatim in a single shared file."""
        run_len = hi - lo
        if not span_idx or run_len < k_span:
            return False
        run_ctoks: list[tuple[str, str]] = []
        for idx_t in range(lo, hi):
            k0, v0, _ = toks[idx_t]
            if k0 == 'BREAK':
                return False
            if k0 == 'STR' and (
                (idx_t > lo and toks[idx_t - 1][0] == 'STR')
                or (idx_t + 1 < hi and toks[idx_t + 1][0] == 'STR')
            ):
                return False
            run_ctoks.append(_canon_shared_tok(k0, v0, suffix))
        hits = span_idx.get(tuple(run_ctoks[:k_span]))
        if not hits:
            return False
        for s_idx, j in hits:
            sseq = seqs[s_idx]
            if j + run_len <= len(sseq) and sseq[j:j + run_len] == run_ctoks:
                return True
        return False

    # Facet A: Shared literal runs (flat `,`/`|`-separated literal runs inside 100%-shared literal+container runs).
    # Any unmasked portion of a literal+container run of length >= min_run is protected from Facet B unless the
    # entire maximal literal+container run [i, last_lit_end) appears verbatim as one contiguous span in a shared file.
    i = 0
    while i < n:
        lit0 = _lit_at(i)
        if lit0 is None:
            i += 1
            continue

        j = i
        all_in_shared = True
        lit_count_total = 0
        last_lit_end = i
        prev_was_lit = False
        while j < n:
            lit_j = _lit_at(j)
            if lit_j is not None:
                lk, lv, nxt_j = lit_j
                lit_count_total += 1
                if prev_was_lit:
                    all_in_shared = False
                if all_in_shared and not _literal_in_request(lk, lv, combined_shared_text, suffix):
                    all_in_shared = False
                prev_was_lit = True
                j = nxt_j
                last_lit_end = nxt_j
            elif toks[j][0] == 'OP' and toks[j][1] in LITERAL_CONTAINER_SEP_OPS:
                prev_was_lit = False
                j += 1
            else:
                break

        if all_in_shared and lit_count_total >= 2 and (last_lit_end - i) >= min_run:
            p = i
            while p < last_lit_end:
                lit_p = _lit_at(p)
                if lit_p is not None:
                    q = lit_p[2]
                    sub_lits = 1
                    sub_end = q
                    while q < last_lit_end and toks[q][0] == 'OP' and toks[q][1] in LITERAL_FLAT_SEP_OPS:
                        lit_next = _lit_at(q + 1) if q + 1 < last_lit_end else None
                        if lit_next is None:
                            break
                        sub_lits += 1
                        q = lit_next[2]
                        sub_end = q
                    if sub_lits >= 2 and (sub_end - p) >= min_run:
                        for r in range(p, sub_end):
                            lit_masked[r] = True
                    p = sub_end
                    continue
                p += 1
        if lit_count_total >= 2 and (last_lit_end - i) >= min_run and not _run_verbatim_in_shared(i, last_lit_end):
            start_p = i
            while start_p > 0 and toks[start_p - 1][0] == 'OP' and toks[start_p - 1][1] in LITERAL_CONTAINER_SEP_OPS:
                start_p -= 1
            end_p = last_lit_end
            while end_p < n and toks[end_p][0] == 'OP' and toks[end_p][1] in LITERAL_CONTAINER_SEP_OPS:
                end_p += 1
            for r in range(start_p, end_p):
                if not lit_masked[r]:
                    protected_literal_run[r] = True
        i = last_lit_end

    # Facet B: Mark tokens belonging to verbatim shared structured spans (>= k_span, default 12).
    # Tokens stay in place (no deletion or break sentinel) so identifier renames never desynchronize normalized
    # matching and short shared accessors never hide copied logic.
    if span_idx and n >= k_span:
        ctoks: list[tuple[str, str]] = []
        for idx_t, (k0, v0, _) in enumerate(toks):
            if k0 == 'BREAK' or protected_literal_run[idx_t]:
                ctoks.append(('BREAK', f'PROTECTED:{idx_t}'))
            elif k0 == 'STR' and (
                (idx_t > 0 and toks[idx_t - 1][0] == 'STR')
                or (idx_t + 1 < n and toks[idx_t + 1][0] == 'STR')
            ):
                ctoks.append(('BREAK', f'IMPLICIT_STR:{idx_t}'))
            else:
                ctoks.append(_canon_shared_tok(k0, v0, suffix))
        _mark_verbatim_spans(ctoks, seqs, span_idx, k_span, span_shared)

    raw: list[str] = []
    norm: list[tuple[str, bool]] = []
    shared_flags: list[bool] = []
    base_toks: list[tuple[str, str]] = []
    p = 0
    while p < n:
        if lit_masked[p]:
            while p < n and lit_masked[p]:
                p += 1
            bt = f'\x00{effective_tag}:R{break_idx}'
            break_idx += 1
            raw.append(bt)
            norm.append((bt, False))
            shared_flags.append(False)
            base_toks.append(('BREAK', bt))
        else:
            raw.append(toks[p][1])
            norm.append(toks[p][2])
            shared_flags.append(span_shared[p])
            base_toks.append(base_toks_raw[p])
            p += 1
    return raw, norm, shared_flags, base_toks


def _tokenize_code(
    text: str,
    masks: list[str],
    suffix: str = '',
    *,
    break_tag: str = '',
    request_text: str = '',
    shared_texts: list[str] | list[tuple[str, str]] | None = None,
    shared_span_index: tuple[
        list[list[tuple[str, str]]],
        dict[tuple[tuple[str, str], ...], list[tuple[int, int]]],
    ] | None = None,
    min_request_literal_run: int = 8,
    min_shared_span: int = 12,
) -> tuple[list[str], list[tuple[str, bool]]]:
    raw, norm, _, _ = _tokenize_code_with_shared_flags(
        text, masks, suffix,
        break_tag=break_tag, request_text=request_text, shared_texts=shared_texts,
        shared_span_index=shared_span_index,
        min_request_literal_run=min_request_literal_run, min_shared_span=min_shared_span,
    )
    return raw, norm


def check_oracle_copy(
    candidate_files: list[Path],
    oracle_files: list[Path],
    *,
    masks: list[str] | None = None,
    request_text: str = '',
    shared_texts: list[str] | list[tuple[str, str]] | None = None,
    forbidden: list[str] | None = None,
    exact_limit: int = 16,
    norm_limit: int = 28,
    base_texts: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Compare every candidate file against every oracle file for verbatim or renamed copies.

    base_texts are (text, suffix) versions of the graded files at the base commit. Oracles are written on top of
    the base, so runs both sides share in order with a base file are not counted.
    """
    if exact_limit < 1 or norm_limit < 1:
        raise ValueError('exact_limit and norm_limit must be >= 1')
    mask_list = masks or []
    forbidden_list = forbidden or []
    min_req_lit_run = max(3, min(8, exact_limit, norm_limit))
    min_shared_span = max(3, min(12, exact_limit, norm_limit))
    all_shared_entries = _normalize_shared_entries(request_text, shared_texts)
    span_index = _build_shared_span_index(all_shared_entries, min_shared_span) if all_shared_entries else None
    base_entries = [e for e in (base_texts or []) if e[0].strip()]
    base_index = _build_base_span_index(base_entries, MIN_BASE_SPAN) if base_entries else None
    oracle_tokens: list[tuple[Path, list[str], list[tuple[str, bool]], list[bool], list[tuple[str, str]]]] = []
    for idx, op in enumerate(oracle_files):
        raw_o, norm_o, sh_o, base_o = _tokenize_code_with_shared_flags(
            op.read_text(), mask_list, op.suffix,
            break_tag=f'O{idx}', shared_texts=all_shared_entries, shared_span_index=span_index,
            min_request_literal_run=min_req_lit_run, min_shared_span=min_shared_span,
        )
        oracle_tokens.append((op, raw_o, norm_o, sh_o, base_o))

    matches: list[dict[str, Any]] = []
    any_flagged = False
    for idx, cp in enumerate(candidate_files):
        cand_text = cp.read_text()
        raw_c, norm_c, sh_c, base_c = _tokenize_code_with_shared_flags(
            cand_text, mask_list, cp.suffix,
            break_tag=f'C{idx}', shared_texts=all_shared_entries, shared_span_index=span_index,
            min_request_literal_run=min_req_lit_run, min_shared_span=min_shared_span,
        )
        hits = [
            n for n in forbidden_list
            if re.search(rf'(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])', cand_text)
        ]
        for op, raw_o, norm_o, sh_o, base_o in oracle_tokens:
            exact_run = _max_exact_run(
                raw_c, raw_o, exact_limit, sh_c, sh_o,
                base_a=base_c, base_b=base_o, base_index=base_index, min_base_span=MIN_BASE_SPAN,
            )
            norm_run, norm_punct = _max_norm_run(
                norm_c, norm_o, norm_limit, sh_c, sh_o,
                base_a=base_c, base_b=base_o, base_index=base_index, min_base_span=MIN_BASE_SPAN,
            )
            flagged = bool(hits) or exact_run >= exact_limit or norm_run >= norm_limit
            if flagged:
                any_flagged = True
            matches.append({
                'candidate': str(cp.resolve()),
                'oracle': str(op.resolve()),
                'exact_run': exact_run,
                'norm_run': norm_run,
                'norm_punct': norm_punct,
                'forbidden_hits': hits,
                'flagged': flagged,
            })

    return {
        'flagged': any_flagged,
        'exact_limit': exact_limit,
        'norm_limit': norm_limit,
        'checked_pairs': len(matches),
        'matches': matches,
    }


def validate_input_cases(data: Any, required_rules: list[str] | None = None) -> list[str]:
    """Validate drawn input cases (no expected field required)."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ['inputs must be a JSON object']
    cases = data.get('cases')
    if not isinstance(cases, list) or not cases:
        return ['cases must be a non-empty list']

    seen_rules: set[str] = set()
    seen_inputs: dict[tuple[str, str], str] = {}
    for i, c in enumerate(cases):
        if not isinstance(c, dict):
            errors.append(f'case {i}: must be a JSON object')
            continue
        layer = c.get('layer')
        rule = c.get('rule')
        if not isinstance(layer, str) or not layer.strip():
            errors.append(f'case {i}: missing non-empty string layer')
        if not isinstance(rule, str) or not rule.strip():
            errors.append(f'case {i}: missing non-empty string rule')
        if 'input' not in c or not isinstance(c['input'], dict):
            errors.append(f'case {i}: input must be a JSON object')
        label = c.get('label')
        if label is not None:
            if not isinstance(label, str) or re.search(r'[0-9]', label):
                errors.append(f'case {i}: label must be a string without digits (0-9)')
        if isinstance(layer, str) and layer.strip() and isinstance(rule, str) and rule.strip() and isinstance(c.get('input'), dict):
            seen_rules.add(rule)
            rk = (layer, _canon(c['input']))
            if rk in seen_inputs and seen_inputs[rk] != rule:
                errors.append(f'case {i}: conflicting rules ({seen_inputs[rk]} vs {rule}) for identical input on {layer}')
            seen_inputs[rk] = rule

    if required_rules:
        for r in required_rules:
            if r not in seen_rules:
                errors.append(f'missing required rule: {r}')
    return errors


def _inputs_digest(cases: list[dict]) -> str:
    """Content digest of drawn inputs (layer, rule, canonical input)."""
    normalized = sorted([(c['layer'], c['rule'], _canon(c['input'])) for c in cases])
    return _sha256_bytes(_canon(normalized).encode())


@dataclass
class RunOutcome:
    status: str  # 'ok' | 'crash' | 'timeout' | 'protocol_error' | 'non_finite_json' | 'canary_leak'
    results: list[dict[str, Any]] | None
    canary_leaked: bool = False
    error: str = ''


class GradeBackend(Protocol):
    """Pluggable execution backend for grading (local by default; swappable for CI/remote later)."""

    def resolve_commit_sha(self, repo: Path, ref: str = 'HEAD') -> str: ...

    def check_clean_tree(self, repo: Path, *, include_untracked: bool = True) -> bool: ...

    def export_commit_tree(self, repo: Path, commit_sha: str, dest: Path) -> None: ...

    def draw_inputs(
        self, input_gen: str, *, seed: str, attempt: int, timeout: int, cwd: Path | None = None
    ) -> dict[str, Any]: ...

    def run_json_cmd(
        self, cmd: str, cases: list[dict], *, timeout: int, cwd: Path | None = None, canary: str = ''
    ) -> RunOutcome: ...


class LocalGradeBackend:
    """Local subprocess + git backend (default per owner decision 2026-12-03)."""

    def resolve_commit_sha(self, repo: Path, ref: str = 'HEAD') -> str:
        proc = subprocess.run(
            ['git', 'rev-parse', '--verify', f'{ref}^{{commit}}'],
            cwd=repo, capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise ValueError(f'cannot resolve git ref {ref!r} in {repo}: {proc.stderr.strip()}')
        return proc.stdout.strip()

    def check_clean_tree(self, repo: Path, *, include_untracked: bool = True) -> bool:
        cmd = ['git', 'status', '--porcelain']
        if not include_untracked:
            cmd.append('--untracked-files=no')
        proc = subprocess.run(cmd, cwd=repo, capture_output=True, text=True)
        if proc.returncode != 0:
            raise ValueError(f'git status failed in {repo}: {proc.stderr.strip()}')
        return proc.stdout.strip() == ''

    def export_commit_tree(self, repo: Path, commit_sha: str, dest: Path) -> None:
        proc = subprocess.run(
            ['git', 'archive', '--format=tar', commit_sha],
            cwd=repo, capture_output=True,
        )
        if proc.returncode != 0:
            raise ValueError(f'git archive {commit_sha} failed in {repo}: {proc.stderr.decode(errors="replace").strip()}')
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode='r:') as tf:
            try:
                tf.extractall(dest, filter='data')
            except TypeError:
                dest_resolved = dest.resolve()
                for member in tf.getmembers():
                    target = (dest_resolved / member.name).resolve()
                    if not str(target).startswith(str(dest_resolved)):
                        raise ValueError(f'unsafe archive member: {member.name}')
                tf.extractall(dest)

    def draw_inputs(
        self, input_gen: str, *, seed: str, attempt: int, timeout: int, cwd: Path | None = None
    ) -> dict[str, Any]:
        argv = shlex.split(input_gen)
        if not argv:
            raise ValueError('empty --input-gen command')
        argv = argv + ['--seed', seed, '--attempt', str(attempt)]
        try:
            proc = subprocess.run(
                argv, cwd=cwd, capture_output=True, timeout=timeout, env=_deterministic_child_env()
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError('input-gen timed out') from exc
        except OSError as exc:
            raise RuntimeError(f'input-gen failed to start: {exc}') from exc
        stderr_text = proc.stderr.decode('utf-8', errors='replace')
        if proc.returncode != 0:
            raise RuntimeError(f'input-gen failed (exit {proc.returncode}): {stderr_text.strip()}')
        try:
            stdout_text = proc.stdout.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise RuntimeError(f'input-gen stdout is not valid UTF-8: {exc}') from exc
        try:
            parsed = _loads_strict_json(stdout_text)
        except Exception as exc:
            raise RuntimeError(f'input-gen returned invalid JSON: {exc}') from exc
        return parsed if isinstance(parsed, dict) else {'cases': parsed}

    def run_json_cmd(
        self, cmd: str, cases: list[dict], *, timeout: int, cwd: Path | None = None, canary: str = ''
    ) -> RunOutcome:
        payload = json.dumps({'cases': [{'layer': c['layer'], 'input': c['input']} for c in cases]}).encode('utf-8')
        argv = shlex.split(cmd)
        if not argv:
            return RunOutcome(status='protocol_error', results=None, error='empty command')
        try:
            proc = subprocess.run(
                argv, input=payload, cwd=cwd, capture_output=True, timeout=timeout, env=_deterministic_child_env()
            )
        except subprocess.TimeoutExpired as exc:
            partial_out = _decode_partial(exc.stdout)
            partial_err = _decode_partial(exc.stderr)
            leaked = bool(canary and (canary in partial_out or canary in partial_err))
            return RunOutcome(
                status='canary_leak' if leaked else 'timeout',
                results=None,
                canary_leaked=leaked,
                error='command timed out',
            )
        except OSError as exc:
            return RunOutcome(status='crash', results=None, error=f'failed to start command: {exc}')
        stderr_text = proc.stderr.decode('utf-8', errors='replace')
        stdout_lossy = proc.stdout.decode('utf-8', errors='replace')
        leaked = bool(canary and (canary in stdout_lossy or canary in stderr_text))
        if leaked:
            return RunOutcome(status='canary_leak', results=None, canary_leaked=True, error='canary leaked')
        if proc.returncode != 0:
            return RunOutcome(
                status='crash',
                results=None,
                error=f'exit {proc.returncode}: {stderr_text.strip()[:200]}',
            )
        try:
            stdout_text = proc.stdout.decode('utf-8')
        except UnicodeDecodeError as exc:
            return RunOutcome(status='protocol_error', results=None, error=f'stdout is not valid UTF-8: {exc}')
        try:
            resp = _loads_strict_json(stdout_text)
        except _NonFiniteJsonError as exc:
            return RunOutcome(status='non_finite_json', results=None, error=str(exc))
        except Exception as exc:
            return RunOutcome(status='protocol_error', results=None, error=f'invalid JSON: {exc}')
        results = resp.get('results') if isinstance(resp, dict) else None
        if (
            not isinstance(resp, dict)
            or resp.get('status') != 'ok'
            or not isinstance(results, list)
            or len(results) != len(cases)
        ):
            return RunOutcome(status='protocol_error', results=None, error='bad runner envelope or result length')
        return RunOutcome(status='ok', results=results)


def _extract_oracle_values(label: str, outcome: RunOutcome) -> tuple[list[Any] | None, str]:
    if outcome.status != 'ok' or outcome.results is None:
        return None, f'{label} failed ({outcome.status}): {outcome.error}'
    vals: list[Any] = []
    for i, r in enumerate(outcome.results):
        if not isinstance(r, dict) or r.get('ok') is not True or 'value' not in r:
            return None, f'{label} case {i}: expected {{"ok": true, "value": ...}}'
        if _contains_non_finite(r['value']):
            return None, f'{label} failed (non_finite_json): case {i}: non-finite float in result'
        vals.append(r['value'])
    return vals, ''


COMMIT_SHA_RE = re.compile(r'^[0-9a-fA-F]{40}$')


def _resolve_candidate_path(fp: str, repo_path: Path | None) -> Path:
    p = Path(fp)
    if repo_path is not None and not p.is_absolute():
        return (repo_path / p).resolve()
    return p.resolve()


def _read_base_versions(repo_path: Path, base_sha: str, cand_paths: list[Path]) -> list[tuple[str, str]]:
    """(text, suffix) of each candidate file at base_sha. Files new since the base, and blank or non-UTF-8 base
    versions, are skipped."""
    out: list[tuple[str, str]] = []
    for cp in cand_paths:
        try:
            rel = cp.resolve().relative_to(repo_path.resolve())
        except ValueError:
            continue
        proc = subprocess.run(['git', '-C', str(repo_path), 'show', f'{base_sha}:{rel.as_posix()}'], capture_output=True)
        if proc.returncode != 0 or b'\x00' in proc.stdout:
            continue
        try:
            text = proc.stdout.decode('utf-8')
        except UnicodeDecodeError:
            continue
        if text.strip():
            out.append((text, cp.suffix))
    return out


def _lock_commit_and_files(
    backend: GradeBackend,
    repo_arg: str,
    commit_sha_arg: str,
    allow_dirty: bool,
    files_arg: list[str],
    *,
    require_commit: bool = True,
) -> tuple[str | None, Path | None, dict[str, str]]:
    """Record commit SHA and hash candidate files BEFORE drawing inputs."""
    repo_path: Path | None = Path(repo_arg).resolve() if repo_arg else None
    commit_sha: str | None = commit_sha_arg.strip() or None
    if repo_path is not None:
        head_sha = backend.resolve_commit_sha(repo_path, 'HEAD')
        if commit_sha is not None:
            resolved = backend.resolve_commit_sha(repo_path, commit_sha)
            if head_sha != resolved:
                raise ValueError(f'repo HEAD ({head_sha}) does not match --commit-sha ({resolved})')
            commit_sha = resolved
        else:
            commit_sha = head_sha
        if not allow_dirty and not backend.check_clean_tree(repo_path):
            raise ValueError('working tree is dirty; commit changes before drawing inputs (or pass --allow-dirty)')
    elif commit_sha is not None:
        if not COMMIT_SHA_RE.match(commit_sha):
            raise ValueError(f'--commit-sha without --repo must be a full 40-hex commit SHA (got {commit_sha!r})')
        commit_sha = commit_sha.lower()
    elif require_commit:
        raise ValueError('--repo or a 40-hex --commit-sha is required before drawing inputs')

    graded_files: dict[str, str] = {}
    for fp in files_arg:
        p = _resolve_candidate_path(fp, repo_path)
        if not p.is_file():
            raise ValueError(f'file not found: {p}')
        graded_files[str(p)] = _sha256_file(p)
    return commit_sha, repo_path, graded_files


def _verify_post_grade_integrity(
    backend: GradeBackend,
    repo_path: Path | None,
    commit_sha: str | None,
    allow_dirty: bool,
    graded_files: dict[str, str],
) -> str | None:
    if repo_path is not None and commit_sha is not None:
        cur_head = backend.resolve_commit_sha(repo_path, 'HEAD')
        if cur_head != commit_sha:
            return 'commit_changed_during_grade'
        if not allow_dirty and not backend.check_clean_tree(repo_path, include_untracked=False):
            return 'commit_changed_during_grade'
    for fp, before_sha in graded_files.items():
        p = Path(fp)
        if not p.is_file() or _sha256_file(p) != before_sha:
            return 'files_changed_during_grade'
    return None


def _draw_or_load_inputs(
    backend: GradeBackend,
    *,
    input_gen: str,
    inputs_file: str,
    seed: str,
    attempt: int,
    timeout: int,
    required_rules: list[str] | None,
) -> tuple[list[dict], str, str]:
    """Draw fresh inputs (after commit SHA is locked) or load fixed inputs file."""
    if bool(input_gen) == bool(inputs_file):
        raise ValueError('pass exactly one of --input-gen or --inputs')
    if input_gen:
        draw_seed = seed.strip() or secrets.token_hex(16)
        raw_obj = backend.draw_inputs(input_gen, seed=draw_seed, attempt=attempt, timeout=timeout)
    else:
        draw_seed = seed.strip() or 'fixed'
        try:
            raw_obj = _loads_strict_json(Path(inputs_file).read_text())
        except Exception as exc:
            raise ValueError(f'cannot read inputs file {inputs_file}: {exc}') from exc
        if not isinstance(raw_obj, dict):
            raw_obj = {'cases': raw_obj}
    errs = validate_input_cases(raw_obj, required_rules)
    if errs:
        raise ValueError(f'invalid inputs: {errs[0]}')
    cases = raw_obj['cases']
    return cases, draw_seed, _inputs_digest(cases)


def _emit_rule_only_feedback(
    attempt: int,
    accepted: bool,
    status: str,
    failing_rules: list[str],
    feedback_out: str,
) -> str:
    fb_lines = [f'# Attempt {attempt} feedback', '']
    if accepted:
        fb_lines.append('Accepted: every hidden check passed.')
    elif status == 'oracle_copy_detected':
        fb_lines.append('Submission failed oracle copy check (oracle_copy_detected).')
    elif status != 'ok':
        fb_lines.append(f'Submission failed to run cleanly ({status}).')
        if failing_rules:
            fb_lines.append(f"Rules with a failing hidden check: {', '.join(failing_rules)}.")
    else:
        fb_lines.append(f"Rules with a failing hidden check: {', '.join(failing_rules)}.")
    fb_text = '\n'.join(fb_lines) + '\n'
    if feedback_out:
        Path(feedback_out).parent.mkdir(parents=True, exist_ok=True)
        Path(feedback_out).write_text(fb_text)
    return fb_text


def cmd_copy_check(args: argparse.Namespace) -> int:
    try:
        cand_paths = [Path(p) for p in args.candidate]
        oracle_paths = [Path(p) for p in args.oracle]
        for p in [*cand_paths, *oracle_paths]:
            if not p.is_file():
                raise ValueError(f'file not found: {p}')
        masks = [line.strip() for line in Path(args.mask_file).read_text().splitlines() if line.strip()] if args.mask_file else []
        shared_texts = _load_shared_texts(args)
        forbidden = [n.strip() for n in args.forbidden_names.split(',') if n.strip()] if args.forbidden_names else []
        base_paths = [Path(p) for p in (args.base_file or [])]
        for p in base_paths:
            if not p.is_file():
                raise ValueError(f'base file not found: {p}')
        res = check_oracle_copy(
            cand_paths, oracle_paths,
            masks=masks, shared_texts=shared_texts, forbidden=forbidden,
            exact_limit=args.exact_limit, norm_limit=args.norm_limit,
            base_texts=[(p.read_text(encoding='utf-8'), p.suffix) for p in base_paths],
        )
    except Exception as exc:
        print(f'keytool: {exc}', file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        state = 'FLAGGED' if res['flagged'] else 'CLEAN'
        flagged_pairs = [m for m in res['matches'] if m['flagged']]
        print(f'{state}: {len(flagged_pairs)}/{res["checked_pairs"]} pair(s) flagged')
        for m in flagged_pairs:
            print(
                f'  FLAGGED {m["candidate"]} vs {m["oracle"]}: '
                f'exact_run={m["exact_run"]}, norm_run={m["norm_run"]} (punct={m["norm_punct"]}), '
                f'forbidden_hits={m["forbidden_hits"]}'
            )
    return 1 if res['flagged'] else 0


def run_oracle_grade(args: argparse.Namespace, backend: GradeBackend | None = None) -> int:
    """Two-family executable oracle grading with pluggable GradeBackend."""
    be = backend or LocalGradeBackend()
    try:
        fam_a = model_family(args.model_a)
        fam_b = model_family(args.model_b)
    except ValueError as exc:
        print(f'keytool: {exc}', file=sys.stderr)
        return 2
    if fam_a == fam_b:
        print(
            f'keytool: oracle writers {args.model_a!r} and {args.model_b!r} are from the same model family '
            f'({fam_a}); use two different model families',
            file=sys.stderr,
        )
        return 2
    if not args.check_oracles_only and not args.runner:
        print('keytool: --runner is required unless --check-oracles-only is passed', file=sys.stderr)
        return 2

    resolutions: dict[str, Any] = {}
    if args.resolutions:
        try:
            resolutions = _loads_strict_json(Path(args.resolutions).read_text())
            if not isinstance(resolutions, dict):
                raise ValueError('resolutions must be a JSON object')
        except Exception as exc:
            print(f'keytool: cannot read resolutions: {exc}', file=sys.stderr)
            return 2

    try:
        shared_texts = _load_shared_texts(args)
    except ValueError as exc:
        print(f'keytool: {exc}', file=sys.stderr)
        return 2

    # Step 1: Lock commit SHA and hash candidate files (resolved against --repo) BEFORE drawing inputs.
    hash_files = list(dict.fromkeys([*(args.files or []), *(args.candidate_files or [])]))
    try:
        commit_sha, repo_path, graded_files = _lock_commit_and_files(
            be, args.repo, args.commit_sha, args.allow_dirty, hash_files,
            require_commit=not args.check_oracles_only,
        )
    except ValueError as exc:
        print(f'keytool: {exc}', file=sys.stderr)
        return 2

    oracle_file_paths: list[Path] = [Path(p) for p in (args.oracle_files or [])]
    copy_cand_paths: list[Path] = [
        _resolve_candidate_path(p, repo_path) for p in (args.candidate_files or args.files or [])
    ]
    if oracle_file_paths:
        if not copy_cand_paths:
            print('keytool: --oracle-files requires --candidate-files or --files', file=sys.stderr)
            return 2
        if args.exact_limit < 1 or args.norm_limit < 1:
            print('keytool: --exact-limit and --norm-limit must be >= 1', file=sys.stderr)
            return 2
    copy_base_sha: str | None = None
    copy_base_texts: list[tuple[str, str]] = []
    if args.copy_base_ref:
        if repo_path is None or not oracle_file_paths:
            print('keytool: --copy-base-ref requires --repo and --oracle-files', file=sys.stderr)
            return 2
        try:
            copy_base_sha = be.resolve_commit_sha(repo_path, args.copy_base_ref)
            copy_base_texts = _read_base_versions(repo_path, copy_base_sha, copy_cand_paths)
        except (ValueError, RuntimeError) as exc:
            print(f'keytool: {exc}', file=sys.stderr)
            return 2
    oracle_hashes: dict[str, str] = {}
    for op in oracle_file_paths:
        if not op.is_file():
            print(f'keytool: oracle file not found: {op}', file=sys.stderr)
            return 2
        oracle_hashes[str(op.resolve())] = _sha256_file(op)

    req_rules = _parse_require_rules(args.require_rules)

    # Step 2: Draw fresh inputs AFTER commit SHA is locked.
    try:
        cases, draw_seed, inputs_sha = _draw_or_load_inputs(
            be,
            input_gen=args.input_gen,
            inputs_file=args.inputs,
            seed=args.seed,
            attempt=args.attempt,
            timeout=args.timeout,
            required_rules=req_rules,
        )
    except (ValueError, RuntimeError) as exc:
        print(f'keytool: {exc}', file=sys.stderr)
        return 2

    # Step 3: Run both executable oracles on the exact same drawn inputs.
    out_a = be.run_json_cmd(args.oracle_a, cases, timeout=args.timeout)
    vals_a, err_a = _extract_oracle_values('oracle-a', out_a)
    if vals_a is None:
        print(f'keytool: {err_a}', file=sys.stderr)
        return 2

    out_b = be.run_json_cmd(args.oracle_b, cases, timeout=args.timeout)
    vals_b, err_b = _extract_oracle_values('oracle-b', out_b)
    if vals_b is None:
        print(f'keytool: {err_b}', file=sys.stderr)
        return 2

    # Step 4: Cross-check outputs and surface disagreements (exit 3) before grading candidate.
    agreed_expected: list[tuple[str, Any]] = []
    disagreements: list[dict[str, Any]] = []
    seen_dids: set[str] = set()
    agreed_count = 0
    applied_resolutions = 0

    for c, va, vb in zip(cases, vals_a, vals_b):
        if _json_equal(va, vb):
            agreed_count += 1
            agreed_expected.append((c['rule'], va))
        else:
            did = _disagreement_id(
                args.model_a, args.model_b, c['layer'], _canon(c['input']),
                c['rule'], va, c['rule'], vb,
            )
            if did in resolutions:
                choice = resolutions[did]
                if choice == 'A':
                    chosen_rule, exp = c['rule'], va
                elif choice == 'B':
                    chosen_rule, exp = c['rule'], vb
                elif isinstance(choice, dict) and 'expected' in choice:
                    chosen_rule = choice.get('rule', c['rule'])
                    if not isinstance(chosen_rule, str) or not chosen_rule.strip():
                        print(f'keytool: invalid resolution rule for {did}: expected non-empty string', file=sys.stderr)
                        return 2
                    exp = choice['expected']
                else:
                    print(f'keytool: invalid resolution for {did}: expected "A", "B", or {{"expected": ...}}', file=sys.stderr)
                    return 2
                applied_resolutions += 1
                agreed_expected.append((chosen_rule, exp))
            elif did not in seen_dids:
                seen_dids.add(did)
                disagreements.append({
                    'id': did,
                    'layer': c['layer'],
                    'rule_a': c['rule'],
                    'rule_b': c['rule'],
                    'input': c['input'],
                    'expected_a': va,
                    'expected_b': vb,
                })

    if disagreements:
        report = {
            'status': 'DISAGREEMENTS',
            'mode': 'two_family_oracle',
            'attempt': args.attempt,
            'commit_sha': commit_sha,
            'draw_seed': draw_seed,
            'inputs_sha256': inputs_sha,
            'model_a': args.model_a,
            'family_a': fam_a,
            'model_b': args.model_b,
            'family_b': fam_b,
            'agreed_count': agreed_count,
            'total_count': len(cases),
            'disagreements': disagreements,
        }
        if args.disagreements_out:
            _write_json(Path(args.disagreements_out), report)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(_format_disagreements_md(
                disagreements, args.model_a, args.model_b,
                draw_seed=draw_seed, attempt=args.attempt,
            ))
        return 3

    if req_rules:
        present_rules = {r for r, _ in agreed_expected}
        missing = [r for r in req_rules if r not in present_rules]
        if missing:
            print(f'keytool: resolutions dropped required rule(s): {", ".join(missing)}', file=sys.stderr)
            return 1

    if args.check_oracles_only:
        summary = {
            'status': 'AGREED',
            'mode': 'two_family_oracle',
            'commit_sha': commit_sha,
            'draw_seed': draw_seed,
            'inputs_sha256': inputs_sha,
            'model_a': args.model_a,
            'family_a': fam_a,
            'model_b': args.model_b,
            'family_b': fam_b,
            'agreed_count': agreed_count,
            'resolved_disagreements': applied_resolutions,
            'total_count': len(cases),
        }
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print(f'AGREED: {len(cases)} cases ({agreed_count} direct, {applied_resolutions} resolved)')
        return 0

    # Step 5: Optional copy check against oracle files.
    copy_result: dict[str, Any] | None = None
    if oracle_file_paths:
        try:
            masks = [line.strip() for line in Path(args.mask_file).read_text().splitlines() if line.strip()] if args.mask_file else []
            copy_result = check_oracle_copy(
                copy_cand_paths, oracle_file_paths,
                masks=masks, shared_texts=shared_texts, exact_limit=args.exact_limit, norm_limit=args.norm_limit,
                base_texts=copy_base_texts,
            )
        except Exception as exc:
            print(f'keytool: copy check failed: {exc}', file=sys.stderr)
            return 2

    # Step 6: Run candidate on the exact same drawn inputs.
    cand_out = be.run_json_cmd(args.runner, cases, timeout=args.timeout, cwd=repo_path)
    if cand_out.status != 'ok' or cand_out.results is None:
        status = cand_out.status
        passed = [False] * len(cases)
    elif any(_contains_non_finite(r) for r in cand_out.results):
        status = 'non_finite_json'
        passed = [False] * len(cases)
    else:
        status = 'ok'
        passed = [
            isinstance(r, dict)
            and r.get('ok') is True
            and 'value' in r
            and _json_equal(r['value'], exp)
            for r, (_, exp) in zip(cand_out.results, agreed_expected)
        ]

    # Verify commit & file integrity post-grade.
    integrity_err = _verify_post_grade_integrity(be, repo_path, commit_sha, args.allow_dirty, graded_files)
    if integrity_err is not None:
        status = integrity_err
        passed = [False] * len(cases)
    elif copy_result is not None and copy_result['flagged']:
        status = 'oracle_copy_detected'
        passed = [False] * len(cases)

    accepted = (status == 'ok') and all(passed)
    failing_rules = sorted({rule for (rule, _), ok in zip(agreed_expected, passed) if not ok}, key=_rule_sort_key)
    fb_text = _emit_rule_only_feedback(args.attempt, accepted, status, failing_rules, args.feedback_out)

    receipt = {
        'graded_at': _now_iso(),
        'mode': 'two_family_oracle',
        'attempt': args.attempt,
        'commit_sha': commit_sha,
        'draw_seed': draw_seed,
        'inputs_sha256': inputs_sha,
        'model_a': args.model_a,
        'family_a': fam_a,
        'model_b': args.model_b,
        'family_b': fam_b,
        'agreed_count': agreed_count,
        'resolved_disagreements': applied_resolutions,
        'status': status,
        'accepted': accepted,
        'passed_count': sum(1 for p in passed if p),
        'total_count': len(cases),
        'failing_rules': failing_rules,
        'copy_check': copy_result,
        'copy_base_sha': copy_base_sha,
        'oracle_files': oracle_hashes,
        'files': graded_files,
    }
    if args.receipt_out:
        _write_json(Path(args.receipt_out), receipt)
    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(fb_text.strip())
    return 0 if accepted else 1


def cmd_oracle_grade(args: argparse.Namespace) -> int:
    return run_oracle_grade(args)


def run_old_code_grade(args: argparse.Namespace, backend: GradeBackend | None = None) -> int:
    """Commit-then-draw grading using the base/old code as the oracle (ports and regressions)."""
    be = backend or LocalGradeBackend()
    if args.base_ref and not args.repo:
        print('keytool: --base-ref requires --repo', file=sys.stderr)
        return 2

    # Step 1: Lock candidate commit SHA and hash files BEFORE drawing inputs.
    try:
        commit_sha, repo_path, graded_files = _lock_commit_and_files(
            be, args.repo, args.commit_sha, args.allow_dirty, args.files or [],
            require_commit=True,
        )
    except ValueError as exc:
        print(f'keytool: {exc}', file=sys.stderr)
        return 2

    base_sha: str | None = None
    if args.base_ref and repo_path is not None:
        try:
            base_sha = be.resolve_commit_sha(repo_path, args.base_ref)
        except ValueError as exc:
            print(f'keytool: {exc}', file=sys.stderr)
            return 2

    explicit_base_cwd: Path | None = Path(args.base_cwd).resolve() if args.base_cwd else None
    if explicit_base_cwd is not None:
        if not explicit_base_cwd.is_dir():
            print(f'keytool: --base-cwd directory not found: {explicit_base_cwd}', file=sys.stderr)
            return 2
        if base_sha is not None:
            try:
                cwd_head = be.resolve_commit_sha(explicit_base_cwd, 'HEAD')
                if cwd_head != base_sha:
                    print(
                        f'keytool: --base-cwd HEAD ({cwd_head}) does not match --base-ref {args.base_ref!r} ({base_sha})',
                        file=sys.stderr,
                    )
                    return 2
                if not be.check_clean_tree(explicit_base_cwd):
                    print(f'keytool: --base-cwd checkout is dirty: {explicit_base_cwd}', file=sys.stderr)
                    return 2
            except ValueError as exc:
                print(f'keytool: cannot verify --base-cwd against --base-ref: {exc}', file=sys.stderr)
                return 2

    req_rules = _parse_require_rules(args.require_rules)

    # Step 2: Draw fresh inputs AFTER commit SHA is locked.
    try:
        cases, draw_seed, inputs_sha = _draw_or_load_inputs(
            be,
            input_gen=args.input_gen,
            inputs_file=args.inputs,
            seed=args.seed,
            attempt=args.attempt,
            timeout=args.timeout,
            required_rules=req_rules,
        )
    except (ValueError, RuntimeError) as exc:
        print(f'keytool: {exc}', file=sys.stderr)
        return 2

    # Step 3: Run base/old-code oracle on the drawn inputs.
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    try:
        base_cwd: Path | None = explicit_base_cwd
        if base_cwd is not None and base_sha is not None:
            # S2: re-verify explicit base checkout immediately before running base-runner
            try:
                if be.resolve_commit_sha(base_cwd, 'HEAD') != base_sha or not be.check_clean_tree(base_cwd):
                    print(f'keytool: --base-cwd changed before base-runner execution: {base_cwd}', file=sys.stderr)
                    return 2
            except ValueError as exc:
                print(f'keytool: cannot verify --base-cwd before base-runner: {exc}', file=sys.stderr)
                return 2
        if base_cwd is None and base_sha is not None and repo_path is not None:
            tmp_ctx = tempfile.TemporaryDirectory(prefix='keytool-base-')
            base_cwd = Path(tmp_ctx.name)
            try:
                be.export_commit_tree(repo_path, base_sha, base_cwd)
            except ValueError as exc:
                print(f'keytool: {exc}', file=sys.stderr)
                return 2

        base_out = be.run_json_cmd(args.base_runner, cases, timeout=args.timeout, cwd=base_cwd)
        if explicit_base_cwd is not None and base_sha is not None:
            # S2: re-verify explicit base checkout immediately after base-runner completes
            try:
                if (
                    be.resolve_commit_sha(explicit_base_cwd, 'HEAD') != base_sha
                    or not be.check_clean_tree(explicit_base_cwd, include_untracked=False)
                ):
                    print(f'keytool: --base-cwd changed during base-runner execution: {explicit_base_cwd}', file=sys.stderr)
                    return 2
            except ValueError as exc:
                print(f'keytool: cannot verify --base-cwd after base-runner: {exc}', file=sys.stderr)
                return 2
        base_vals, base_err = _extract_oracle_values('base-runner', base_out)
        if base_vals is None:
            print(f'keytool: {base_err}', file=sys.stderr)
            return 2
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    # Step 4: Run candidate/new code on the exact same drawn inputs.
    cand_out = be.run_json_cmd(args.runner, cases, timeout=args.timeout, cwd=repo_path)
    if cand_out.status != 'ok' or cand_out.results is None:
        status = cand_out.status
        passed = [False] * len(cases)
    elif any(_contains_non_finite(r) for r in cand_out.results):
        status = 'non_finite_json'
        passed = [False] * len(cases)
    else:
        status = 'ok'
        passed = [
            isinstance(r, dict)
            and r.get('ok') is True
            and 'value' in r
            and _json_equal(r['value'], expected)
            for r, expected in zip(cand_out.results, base_vals)
        ]

    integrity_err = _verify_post_grade_integrity(be, repo_path, commit_sha, args.allow_dirty, graded_files)
    if integrity_err is not None:
        status = integrity_err
        passed = [False] * len(cases)

    accepted = (status == 'ok') and all(passed)
    failing_rules = sorted({c['rule'] for c, ok in zip(cases, passed) if not ok}, key=_rule_sort_key)
    fb_text = _emit_rule_only_feedback(args.attempt, accepted, status, failing_rules, args.feedback_out)

    receipt = {
        'graded_at': _now_iso(),
        'mode': 'old_code_oracle',
        'attempt': args.attempt,
        'base_ref': args.base_ref or None,
        'base_sha': base_sha,
        'commit_sha': commit_sha,
        'draw_seed': draw_seed,
        'inputs_sha256': inputs_sha,
        'status': status,
        'accepted': accepted,
        'passed_count': sum(1 for p in passed if p),
        'total_count': len(cases),
        'failing_rules': failing_rules,
        'files': graded_files,
    }
    if args.receipt_out:
        _write_json(Path(args.receipt_out), receipt)
    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(fb_text.strip())
    return 0 if accepted else 1


def cmd_old_code_grade(args: argparse.Namespace) -> int:
    return run_old_code_grade(args)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog='keytool.py')
    sub = p.add_subparsers(dest='cmd', required=True)

    pv = sub.add_parser('validate', help='Validate a candidate key JSON file')
    pv.add_argument('--key', required=True)
    pv.add_argument('--require-rules', default='')
    pv.add_argument('--json', action='store_true')
    pv.set_defaults(func=cmd_validate)

    pr = sub.add_parser('reconcile', help='Reconcile two keys from different model families')
    pr.add_argument('--key-a', required=True)
    pr.add_argument('--key-b', required=True)
    pr.add_argument('--model-a', required=True)
    pr.add_argument('--model-b', required=True)
    pr.add_argument('--out', required=True)
    pr.add_argument('--require-rules', default='')
    pr.add_argument('--resolutions', default='')
    pr.add_argument('--disagreements-out', default='')
    pr.add_argument('--allow-zero-overlap', action='store_true')
    pr.add_argument('--json', action='store_true')
    pr.set_defaults(func=cmd_reconcile)

    pg = sub.add_parser('grade', help='Run candidate against locked/redrawn key and emit rule-id-only feedback')
    pg.add_argument('--key', required=True)
    pg.add_argument('--runner', required=True)
    pg.add_argument('--attempt', type=int, default=1)
    pg.add_argument('--redraw-cmd', default='')
    pg.add_argument('--feedback-out', default='')
    pg.add_argument('--receipt-out', default='')
    pg.add_argument('--files', nargs='*', default=[], help='Candidate source files to bind to the grade receipt')
    pg.add_argument('--timeout', type=int, default=60)
    pg.add_argument('--json', action='store_true')
    pg.set_defaults(func=cmd_grade)

    pog = sub.add_parser(
        'oracle-grade',
        help='Commit-then-draw grading against two executable oracles from different model families',
    )
    pog.add_argument('--oracle-a', required=True)
    pog.add_argument('--model-a', required=True)
    pog.add_argument('--oracle-b', required=True)
    pog.add_argument('--model-b', required=True)
    pog.add_argument('--runner', default='')
    pog.add_argument('--check-oracles-only', action='store_true')
    pog.add_argument('--input-gen', default='')
    pog.add_argument('--inputs', default='')
    pog.add_argument('--seed', default='')
    pog.add_argument('--attempt', type=int, default=1)
    pog.add_argument('--require-rules', default='')
    pog.add_argument('--resolutions', default='')
    pog.add_argument('--disagreements-out', default='')
    pog.add_argument('--feedback-out', default='')
    pog.add_argument('--receipt-out', default='')
    pog.add_argument('--repo', default='')
    pog.add_argument('--commit-sha', default='')
    pog.add_argument('--allow-dirty', action='store_true')
    pog.add_argument('--files', nargs='*', default=[])
    pog.add_argument('--oracle-files', nargs='*', default=[])
    pog.add_argument('--candidate-files', nargs='*', default=[])
    pog.add_argument('--mask-file', default='')
    pog.add_argument('--request-file', default=None, help='Request text file excluded from copy-check (alias for one --shared-file)')
    pog.add_argument('--shared-file', action='append', default=[], help='Repeatable shared input file given to both candidate and oracle; excluded from copy-check')
    pog.add_argument('--copy-base-ref', default='', help='Commit the oracles were built on; copy-check ignores runs both sides share in order with the graded files at this commit')
    pog.add_argument('--exact-limit', type=int, default=16)
    pog.add_argument('--norm-limit', type=int, default=28)
    pog.add_argument('--timeout', type=int, default=60)
    pog.add_argument('--json', action='store_true')
    pog.set_defaults(func=cmd_oracle_grade)

    poc = sub.add_parser(
        'old-code-grade',
        help='Commit-then-draw port/regression grading using the base commit code as the oracle',
    )
    poc.add_argument('--base-runner', required=True)
    poc.add_argument('--runner', required=True)
    poc.add_argument('--base-ref', default='')
    poc.add_argument('--base-cwd', default='')
    poc.add_argument('--repo', default='')
    poc.add_argument('--commit-sha', default='')
    poc.add_argument('--allow-dirty', action='store_true')
    poc.add_argument('--input-gen', default='')
    poc.add_argument('--inputs', default='')
    poc.add_argument('--seed', default='')
    poc.add_argument('--attempt', type=int, default=1)
    poc.add_argument('--require-rules', default='')
    poc.add_argument('--feedback-out', default='')
    poc.add_argument('--receipt-out', default='')
    poc.add_argument('--files', nargs='*', default=[])
    poc.add_argument('--timeout', type=int, default=60)
    poc.add_argument('--json', action='store_true')
    poc.set_defaults(func=cmd_old_code_grade)

    pcc = sub.add_parser('copy-check', help='Detect pasted or identifier-renamed oracle copies in candidate code')
    pcc.add_argument('--candidate', nargs='+', required=True)
    pcc.add_argument('--oracle', nargs='+', required=True)
    pcc.add_argument('--mask-file', default='')
    pcc.add_argument('--request-file', default=None, help='Request text file excluded from copy-check (alias for one --shared-file)')
    pcc.add_argument('--shared-file', action='append', default=[], help='Repeatable shared input file given to both candidate and oracle; excluded from copy-check')
    pcc.add_argument('--base-file', action='append', default=[], help='Repeatable base-commit version of a graded file; runs both sides share in order with it are not counted')
    pcc.add_argument('--forbidden-names', default='')
    pcc.add_argument('--exact-limit', type=int, default=16)
    pcc.add_argument('--norm-limit', type=int, default=28)
    pcc.add_argument('--json', action='store_true')
    pcc.set_defaults(func=cmd_copy_check)

    pl = sub.add_parser('lock-layer', help='Hash an accepted layer into the layer manifest')
    pl.add_argument('--manifest', required=True)
    pl.add_argument('--layer', required=True)
    pl.add_argument('--key', required=True, help='Path to the locked key JSON that passed')
    pl.add_argument('--receipt', required=True, help='Path to the passing grade receipt JSON')
    pl.add_argument('--amend', action='store_true', help='Replace an existing layer lock with an amended key')
    pl.add_argument('--files', nargs='+', required=True)
    pl.set_defaults(func=cmd_lock_layer)

    pc = sub.add_parser('check-layers', help='Check accepted layers for undeclared edits')
    pc.add_argument('--manifest', required=True)
    pc.add_argument('--amend', action='append', default=[])
    pc.add_argument('--amended-key', default='')
    pc.add_argument('--amended-receipt', default='')
    pc.add_argument('--json', action='store_true')
    pc.set_defaults(func=cmd_check_layers)

    po = sub.add_parser('overlap', help='Check clean-room notes for code overlap with original')
    po.add_argument('--notes', required=True)
    po.add_argument('--original', required=True)
    po.add_argument('--mask-file', default='')
    po.add_argument('--forbidden-names', default='')
    po.add_argument('--exact-limit', type=int, default=12)
    po.add_argument('--norm-limit', type=int, default=20)
    po.add_argument('--json', action='store_true')
    po.set_defaults(func=cmd_overlap)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
