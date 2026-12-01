#!/usr/bin/env python3
"""keytool.py: deterministic answer-key validation, two-family reconciliation, hidden grading,
accepted-layer hash locking, and clean-room overlap checking. Standard library only.

Subcommands:
  validate      Validate a candidate key JSON file (schema, rule coverage, label hygiene).
  reconcile     Compare two keys from different model families; lock on agreement or emit
                disagreements only (exit 3) until resolved via --resolutions.
  grade         Run a candidate via a deterministic JSON runner against a locked (or freshly
                redrawn) key; write F1 rule-id-only feedback and a grading receipt.
  lock-layer    Record SHA-256 hashes of an accepted layer's files.
  check-layers  Verify accepted layers' files have not changed without an amendment.
  overlap       Scan clean-room notes against original code for verbatim/renamed copies.

Exit codes:
  0  Pass / agreed / locked / clean
  1  Validation failed / grade failed / undeclared layer edit / overlap flagged
  2  Bad arguments, missing file, same model family, or runner/protocol error
  3  Disagreements found in `reconcile` (human resolution required on listed rows only)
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


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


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
        f'(e.g. claude-opus-5-5, gpt-6.2-sol, gemini-4-neon)'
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
    out = {'ok': not errors, 'cases': len(data.get('cases', [])) if isinstance(data, dict) else 0,
           'errors': errors, 'warnings': warnings}
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        if errors:
            for e in errors:
                print(f'ERROR: {e}', file=sys.stderr)
        for w in warnings:
            print(f'WARN: {w}', file=sys.stderr)
        if not errors:
            print(f'OK: {out["cases"]} cases valid')
    return 0 if not errors else 1


# --- Subcommand: reconcile ------------------------------------------------------------------------------------

def _case_key(c: dict) -> tuple[str, str, str]:
    return (c['layer'], c['rule'], _canon(c['input']))


def _disagreement_id(ck: tuple[str, str, str]) -> str:
    return 'D-' + _sha256_bytes(_canon(list(ck)).encode())[:8]


def _format_disagreements_md(disagreements: list[dict], model_a: str, model_b: str) -> str:
    lines = [
        f'# Answer-Key Disagreements ({len(disagreements)})',
        '',
        f'Two key writers (`{model_a}` and `{model_b}`) agreed on every other overlapping case and disagreed on the rows below.',
        'Resolve each ID with `"A"`, `"B"`, or a custom expected JSON value.',
        '',
        f'| ID | Layer | Rule | Input | {model_a} (A) | {model_b} (B) |',
        '|---|---|---|---|---|---|',
    ]
    for d in disagreements:
        inp = _canon(d['input']).replace('|', '\\|')
        ea = _canon(d['expected_a']).replace('|', '\\|')
        eb = _canon(d['expected_b']).replace('|', '\\|')
        lines.append(f'| `{d["id"]}` | {d["layer"]} | {d["rule"]} | `{inp}` | `{ea}` | `{eb}` |')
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
    err_a, _ = validate_key_data(data_a, req)
    err_b, _ = validate_key_data(data_b, req)
    if err_a or err_b:
        for e in err_a:
            print(f'ERROR key-a: {e}', file=sys.stderr)
        for e in err_b:
            print(f'ERROR key-b: {e}', file=sys.stderr)
        return 1

    resolutions: dict[str, Any] = {}
    if args.resolutions:
        try:
            resolutions = json.loads(Path(args.resolutions).read_text())
        except Exception as exc:
            print(f'keytool: cannot read resolutions: {exc}', file=sys.stderr)
            return 2

    # Index both keys; detect internal contradictions within a single key too.
    map_a: dict[tuple[str, str, str], dict] = {}
    map_b: dict[tuple[str, str, str], dict] = {}
    for c in data_a['cases']:
        ck = _case_key(c)
        if ck in map_a and map_a[ck]['expected'] != c['expected']:
            print(f'ERROR key-a: conflicting expected values for identical input on {ck[0]}/{ck[1]}', file=sys.stderr)
            return 1
        map_a[ck] = c
    for c in data_b['cases']:
        ck = _case_key(c)
        if ck in map_b and map_b[ck]['expected'] != c['expected']:
            print(f'ERROR key-b: conflicting expected values for identical input on {ck[0]}/{ck[1]}', file=sys.stderr)
            return 1
        map_b[ck] = c

    merged: list[dict] = []
    disagreements: list[dict] = []
    agreed_overlap = 0

    all_keys = list(dict.fromkeys([*map_a.keys(), *map_b.keys()]))
    for ck in all_keys:
        in_a = ck in map_a
        in_b = ck in map_b
        if in_a and in_b:
            ca, cb = map_a[ck], map_b[ck]
            if ca['expected'] == cb['expected']:
                agreed_overlap += 1
                merged.append({**ca, 'source': 'both'})
            else:
                did = _disagreement_id(ck)
                if did in resolutions:
                    choice = resolutions[did]
                    if choice == 'A':
                        exp = ca['expected']
                    elif choice == 'B':
                        exp = cb['expected']
                    elif isinstance(choice, dict) and 'expected' in choice:
                        exp = choice['expected']
                    else:
                        print(f'keytool: invalid resolution for {did}: expected "A", "B", or {{"expected": ...}}', file=sys.stderr)
                        return 2
                    merged.append({**ca, 'expected': exp, 'source': f'owner_resolved:{did}'})
                else:
                    disagreements.append({
                        'id': did,
                        'layer': ck[0],
                        'rule': ck[1],
                        'input': ca['input'],
                        'expected_a': ca['expected'],
                        'expected_b': cb['expected'],
                    })
        elif in_a:
            merged.append({**map_a[ck], 'source': args.model_a})
        else:
            merged.append({**map_b[ck], 'source': args.model_b})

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

    canary = secrets.token_hex(16)
    locked = {
        'schema': 1,
        'locked_at': _now_iso(),
        'canary': canary,
        'model_a': args.model_a,
        'family_a': fam_a,
        'model_b': args.model_b,
        'family_b': fam_b,
        'agreed_overlap': agreed_overlap,
        'resolved_disagreements': len(resolutions),
        'cases': merged,
    }
    out_path = Path(args.out)
    _write_json(out_path, locked)
    key_sha = _sha256_file(out_path)
    summary = {
        'status': 'LOCKED',
        'out': str(out_path),
        'key_sha256': key_sha,
        'cases': len(merged),
        'agreed_overlap': agreed_overlap,
        'resolved_disagreements': len(resolutions),
    }
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(f'LOCKED: {out_path} ({len(merged)} cases, sha256={key_sha[:12]}, agreed_overlap={agreed_overlap}, resolved={len(resolutions)})')
    return 0


# --- Subcommand: grade ----------------------------------------------------------------------------------------

def _rule_sort_key(rule: str) -> tuple[int, str]:
    m = re.search(r'(\d+)', rule)
    return (int(m.group(1)) if m else 0, rule)


def cmd_grade(args: argparse.Namespace) -> int:
    key_path = Path(args.key)
    try:
        key_data = json.loads(key_path.read_text())
    except Exception as exc:
        print(f'keytool: cannot read key {key_path}: {exc}', file=sys.stderr)
        return 2

    canary = key_data.get('canary', '')
    cases = key_data.get('cases', [])
    key_sha = _sha256_file(key_path)

    # Optional redrawn inputs per attempt (when a reference/generator exists)
    redrawn = False
    if args.redraw_cmd:
        cmd = shlex.split(args.redraw_cmd) + ['--attempt', str(args.attempt)]
        try:
            rproc = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout)
        except subprocess.TimeoutExpired:
            print('keytool: redraw-cmd timed out', file=sys.stderr)
            return 2
        if rproc.returncode != 0:
            print(f'keytool: redraw-cmd failed ({rproc.returncode}): {rproc.stderr[:300]}', file=sys.stderr)
            return 2
        try:
            rd = json.loads(rproc.stdout)
            cases = rd['cases'] if isinstance(rd, dict) else rd
            redrawn = True
        except Exception as exc:
            print(f'keytool: invalid redraw-cmd JSON: {exc}', file=sys.stderr)
            return 2

    if not cases:
        print('keytool: key has no cases', file=sys.stderr)
        return 2

    payload = json.dumps({'cases': [{'layer': c['layer'], 'input': c['input']} for c in cases]})
    runner_argv = shlex.split(args.runner)
    try:
        proc = subprocess.run(runner_argv, input=payload, capture_output=True, text=True, timeout=args.timeout)
    except subprocess.TimeoutExpired:
        status = 'timeout'
        passed = [False] * len(cases)
        canary_leaked = False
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
                if resp.get('status') != 'ok' or len(results) != len(cases):
                    status = 'protocol_error'
                    passed = [False] * len(cases)
                else:
                    status = 'ok'
                    passed = [bool(r.get('ok')) and r.get('value') == c['expected'] for r, c in zip(results, cases)]
            except Exception:
                status = 'protocol_error'
                passed = [False] * len(cases)

    accepted = (status == 'ok') and all(passed)
    failing_rules = sorted({c['rule'] for c, ok in zip(cases, passed) if not ok}, key=_rule_sort_key)

    # F1 feedback: rule ids ONLY (never expected values, never canary, never fixed failing inputs)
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
        'redrawn': redrawn,
        'status': status,
        'accepted': accepted,
        'passed_count': sum(1 for p in passed if p),
        'total_count': len(cases),
        'failing_rules': failing_rules,
        'canary_leaked': canary_leaked,
    }
    if args.receipt_out:
        _write_json(Path(args.receipt_out), receipt)

    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(fb_text.strip())
    return 0 if accepted else 1


# --- Subcommands: lock-layer & check-layers -------------------------------------------------------------------

def cmd_lock_layer(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {'layers': {}}
    files: dict[str, str] = {}
    for fp in args.files:
        p = Path(fp)
        if not p.is_file():
            print(f'keytool: file not found: {p}', file=sys.stderr)
            return 2
        files[str(p)] = _sha256_file(p)
    manifest['layers'][args.layer] = {
        'locked_at': _now_iso(),
        'key_sha256': args.key_sha256 or '',
        'files': files,
    }
    _write_json(manifest_path, manifest)
    print(f'LOCKED LAYER {args.layer}: {len(files)} file(s)')
    return 0


def cmd_check_layers(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    if not manifest_path.exists():
        print(f'keytool: manifest not found: {manifest_path}', file=sys.stderr)
        return 2
    manifest = json.loads(manifest_path.read_text())
    amended = set(args.amend or [])
    if amended and not args.amended_key_sha256:
        print('keytool: --amend requires --amended-key-sha256 (an accepted-layer change needs an amended key)', file=sys.stderr)
        return 2

    violations: list[str] = []
    for layer, info in manifest.get('layers', {}).items():
        changed = []
        for fp, expected_sha in info.get('files', {}).items():
            p = Path(fp)
            if not p.is_file():
                changed.append(f'{fp} (deleted)')
            elif _sha256_file(p) != expected_sha:
                changed.append(fp)
        if changed:
            if layer in amended:
                if args.amended_key_sha256 == info.get('key_sha256'):
                    violations.append(
                        f'layer {layer} declared --amend but amended key SHA matches prior key SHA '
                        f'(must use a new amended key)'
                    )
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


def _max_exact_run(a: list[str], b: list[str]) -> int:
    k = 6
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


def _max_norm_run(a: list[tuple[str, bool]], b: list[tuple[str, bool]]) -> tuple[int, int]:
    k = 8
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
            if punct >= 6 and n > best_len:
                best_len, best_punct = n, punct
    return best_len, best_punct


def cmd_overlap(args: argparse.Namespace) -> int:
    try:
        notes = Path(args.notes).read_text()
        orig = Path(args.original).read_text()
    except Exception as exc:
        print(f'keytool: cannot read files: {exc}', file=sys.stderr)
        return 2
    masks = [line.strip() for line in Path(args.mask_file).read_text().splitlines() if line.strip()] if args.mask_file else []
    forbidden = [n.strip() for n in args.forbidden_names.split(',') if n.strip()] if args.forbidden_names else []
    hits = [n for n in forbidden if n in notes]
    raw_n, norm_n = _tokenize(notes, masks)
    raw_o, norm_o = _tokenize(orig, masks)
    exact_run = _max_exact_run(raw_n, raw_o)
    norm_run, norm_punct = _max_norm_run(norm_n, norm_o)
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
    pr.add_argument('--json', action='store_true')
    pr.set_defaults(func=cmd_reconcile)

    pg = sub.add_parser('grade', help='Run candidate against locked/redrawn key and emit F1 feedback')
    pg.add_argument('--key', required=True)
    pg.add_argument('--runner', required=True)
    pg.add_argument('--attempt', type=int, default=1)
    pg.add_argument('--redraw-cmd', default='')
    pg.add_argument('--feedback-out', default='')
    pg.add_argument('--receipt-out', default='')
    pg.add_argument('--timeout', type=int, default=60)
    pg.add_argument('--json', action='store_true')
    pg.set_defaults(func=cmd_grade)

    pl = sub.add_parser('lock-layer', help='Hash an accepted layer into the layer manifest')
    pl.add_argument('--manifest', required=True)
    pl.add_argument('--layer', required=True)
    pl.add_argument('--key-sha256', default='')
    pl.add_argument('--files', nargs='+', required=True)
    pl.set_defaults(func=cmd_lock_layer)

    pc = sub.add_parser('check-layers', help='Check accepted layers for undeclared edits')
    pc.add_argument('--manifest', required=True)
    pc.add_argument('--amend', action='append', default=[])
    pc.add_argument('--amended-key-sha256', default='')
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
