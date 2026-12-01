#!/usr/bin/env python3
"""keytool.py: deterministic answer-key validation, two-family reconciliation, hidden grading,
accepted-layer hash locking, and clean-room overlap checking. Standard library only.

Subcommands:
  validate      Validate a candidate key JSON file (schema, rule coverage, label hygiene).
  reconcile     Compare two keys from different model families; lock on agreement or emit
                disagreements only (exit 3) until resolved via --resolutions.
  grade         Run a candidate via a deterministic JSON runner against a locked (or freshly
                redrawn) key; write rule-id-only feedback and a grading receipt.
  lock-layer    Record SHA-256 hashes of an accepted layer's files (verified against a locked
                key and passing grade receipt).
  check-layers  Verify accepted layers' files have not changed without an amended key + receipt.
  overlap       Scan clean-room notes against original code for verbatim/renamed copies.

Exit codes:
  0  Pass / agreed / locked / clean
  1  Validation failed / grade failed / undeclared layer edit / overlap flagged / zero overlap
  2  Bad arguments, missing/corrupt file, same model family, or runner/redraw protocol error
  3  Disagreements found in `reconcile` (owner resolution required on listed rows only)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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


def _json_equal(a: Any, b: Any) -> bool:
    """Strict JSON equality: bool != int, int != float, recursive on lists and dicts."""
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
        data = json.loads(path.read_text())
    except Exception as exc:
        print(f'keytool: cannot read {path}: {exc}', file=sys.stderr)
        return 2
    req = [r.strip() for r in args.require_rules.split(',') if r.strip()] if args.require_rules else None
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


def _format_disagreements_md(disagreements: list[dict], model_a: str, model_b: str) -> str:
    lines = [
        f'# Answer-Key Disagreements ({len(disagreements)})',
        '',
        f'Two key writers (`{model_a}` and `{model_b}`) agreed on every other overlapping case and disagreed on the rows below.',
        'Resolve each ID with `"A"`, `"B"`, or `{"expected": <value>, "rule": "<optional>"}`.',
        '',
        f'| ID | Layer | Input | {model_a} (A) | {model_b} (B) |',
        '|---|---|---|---|---|',
    ]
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
        data_a = json.loads(Path(args.key_a).read_text())
        data_b = json.loads(Path(args.key_b).read_text())
    except Exception as exc:
        print(f'keytool: cannot read input keys: {exc}', file=sys.stderr)
        return 2

    req = [r.strip() for r in args.require_rules.split(',') if r.strip()] if args.require_rules else None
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
            resolutions = json.loads(Path(args.resolutions).read_text())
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
        key_data = json.loads(key_path.read_text())
    except Exception as exc:
        print(f'keytool: cannot read key {key_path}: {exc}', file=sys.stderr)
        return 2

    canary = key_data.get('canary', '')
    locked_cases = key_data.get('cases', [])
    if not isinstance(locked_cases, list) or not locked_cases:
        print('keytool: key has no cases', file=sys.stderr)
        return 2
    key_sha = _sha256_file(key_path)
    required_pairs = {(c['layer'], c['rule']) for c in locked_cases}
    cases = locked_cases

    # Optional redrawn inputs per attempt (must pass schema and cover every (layer, rule) of the locked key)
    redrawn = False
    if args.redraw_cmd:
        cmd = shlex.split(args.redraw_cmd) + ['--attempt', str(args.attempt)]
        try:
            rproc = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout)
        except subprocess.TimeoutExpired:
            print('keytool: redraw-cmd timed out', file=sys.stderr)
            return 2
        if rproc.returncode != 0:
            print(f'keytool: redraw-cmd failed (exit {rproc.returncode})', file=sys.stderr)
            return 2
        try:
            rd = json.loads(rproc.stdout)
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
    payload = json.dumps({'cases': [{'layer': c['layer'], 'input': c['input']} for c in cases]})
    runner_argv = shlex.split(args.runner)
    try:
        proc = subprocess.run(runner_argv, input=payload, capture_output=True, text=True, timeout=args.timeout)
    except subprocess.TimeoutExpired as exc:
        partial_out = _decode_partial(exc.stdout)
        partial_err = _decode_partial(exc.stderr)
        canary_leaked = bool(canary and (canary in partial_out or canary in partial_err))
        status = 'canary_leak' if canary_leaked else 'timeout'
        passed = [False] * len(cases)
    else:
        canary_leaked = bool(canary and (canary in proc.stdout or canary in proc.stderr))
        if canary_leaked:
            status = 'canary_leak'
            passed = [False] * len(cases)
        elif proc.returncode != 0:
            status = 'crash'
            passed = [False] * len(cases)
        else:
            try:
                resp = json.loads(proc.stdout)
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


def _max_exact_run(a: list[str], b: list[str], seed_k: int) -> int:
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
            if n > best:
                best = n
    return best


def _max_norm_run(a: list[tuple[str, bool]], b: list[tuple[str, bool]], seed_k: int) -> tuple[int, int]:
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
            punct = sum(1 for _, is_p in a[i:i + n] if is_p)
            if punct >= min_punct and n > best_len:
                best_len, best_punct = n, punct
    return best_len, best_punct


def cmd_overlap(args: argparse.Namespace) -> int:
    if args.exact_limit < 1 or args.norm_limit < 1:
        print('keytool: --exact-limit and --norm-limit must be >= 1', file=sys.stderr)
        return 2
    try:
        notes = Path(args.notes).read_text()
        orig = Path(args.original).read_text()
    except Exception as exc:
        print(f'keytool: cannot read files: {exc}', file=sys.stderr)
        return 2
    masks = [line.strip() for line in Path(args.mask_file).read_text().splitlines() if line.strip()] if args.mask_file else []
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
