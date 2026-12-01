#!/usr/bin/env python3
"""Verify a checkpoints.json contract for determinism and localization.

Usage:
  python3 verify.py checkpoints.json inputs.jsonl [--path DIR ...] [--json]

Checks:
  1. Self-vs-self: captures the old side twice and reports NONDETERMINISTIC for
     any checkpoint whose serialized output differs between runs.
  2. Planted change: perturbs each checkpoint's return value in turn (type-aware:
     number + 1, string + 'x', list drops last item, dict drops one key, etc.),
     joins against the clean capture, and checks that the first differing stage
     is that checkpoint:
       - OK             first differing stage is this checkpoint
       - NOT LOCALIZED  first differing stage is another checkpoint
       - INVISIBLE      no difference observed on any input

Exit 0 if every checkpoint is OK, 1 if any check fails, 2 on usage/input error.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import xml.etree.ElementTree as ET

from capture_py import capture_records
from common import (
    diff_path,
    CheckpointsError,
    TOOL_VERSION,
    add_sys_paths,
    contract_sha,
    load_contract,
    load_jsonl,
    meta_path,
    sha256_file,
    stage_base,
    verify_stamp_path,
)
from join import check_pair, exact_equal


def perturb_value(value: Any) -> Any:
    """Apply a deterministic, type-aware perturbation to a checkpoint return value."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    if isinstance(value, str):
        return value + 'x'
    if isinstance(value, bytes):
        return value + b'x'
    if isinstance(value, bytearray):
        return bytearray(value) + b'x'
    if isinstance(value, list):
        return value[:-1] if value else ['__perturbed__']
    if isinstance(value, tuple):
        return value[:-1] if value else ('__perturbed__',)
    if isinstance(value, dict):
        out = dict(value)
        if out:
            drop_key = sorted(out.keys(), key=str)[-1]
            del out[drop_key]
        else:
            out['__perturbed__'] = 1
        return out
    if isinstance(value, set):
        out_set = set(value)
        if out_set:
            out_set.remove(sorted(out_set, key=repr)[-1])
        else:
            out_set.add('__perturbed__')
        return out_set
    if isinstance(value, frozenset):
        if value:
            drop = sorted(value, key=repr)[-1]
            return frozenset(x for x in value if x != drop)
        return frozenset({'__perturbed__'})
    if value is None:
        return '__perturbed__'
    if isinstance(value, ET.Element):
        cloned = copy.deepcopy(value)
        cloned.attrib['__perturbed__'] = '1'
        return cloned
    try:
        cloned = copy.copy(value)
        if hasattr(cloned, '__dict__'):
            setattr(cloned, '__perturbed__', 1)
            return cloned
    except Exception:
        pass
    return '__perturbed__'


def _find_nondeterministic(run1: list[dict[str, Any]], run2: list[dict[str, Any]], contract_names: Any = ()) -> dict[str, list[str]]:
    """Return {checkpoint_base_name: [failing_input_ids]} for any checkpoint that differs across runs."""
    bad: dict[str, list[str]] = {}
    for r1, r2 in zip(run1, run2):
        rec_id = r1['id']
        m1 = {cp['name']: cp for cp in r1['checkpoints']}
        m2 = {cp['name']: cp for cp in r2['checkpoints']}
        for name in sorted(set(m1) | set(m2)):
            c1 = m1.get(name)
            c2 = m2.get(name)
            same = (
                c1 is not None
                and c2 is not None
                and c1.get('error') == c2.get('error')
                and exact_equal(c1.get('value'), c2.get('value'))
            )
            if not same:
                base = stage_base(name, contract_names)
                bad.setdefault(base, [])
                if rec_id not in bad[base]:
                    bad[base].append(rec_id)
                if c1 is not None and c2 is not None and base not in NONDET_FIELDS:
                    field = diff_path(c1.get('value'), c2.get('value'))
                    if field:
                        NONDET_FIELDS[base] = field
    return bad


# First field that differed between the two runs, per checkpoint (filled by _find_nondeterministic).
NONDET_FIELDS: dict[str, str] = {}


def _evaluate_perturbed(
    contract: dict[str, Any],
    cp: dict[str, Any],
    clean1: list[dict[str, Any]],
    perturbed: list[dict[str, Any]],
    input_count: int,
    *,
    perturbation: str,
) -> dict[str, Any]:
    cp_name = cp['name']
    diff_count = 0
    mislocalized_stage: str | None = None
    mislocalized_id: str | None = None

    for c_rec, p_rec in zip(clean1, perturbed):
        diff = check_pair(c_rec, p_rec, contract=contract)
        stage = diff['stage']
        if stage is None:
            continue
        diff_count += 1
        base = stage_base(stage, {c['name'] for c in contract['checkpoints']})
        if base != cp_name and mislocalized_stage is None:
            mislocalized_stage = stage
            mislocalized_id = c_rec['id']

    if diff_count == 0:
        return {
            'name': cp_name,
            'target': cp['target'],
            'status': 'INVISIBLE',
            'perturbation': perturbation,
            'detail': 'perturbation produced no difference on any input',
        }
    if mislocalized_stage is not None:
        return {
            'name': cp_name,
            'target': cp['target'],
            'status': 'NOT LOCALIZED',
            'perturbation': perturbation,
            'first_diff_stage': mislocalized_stage,
            'example_id': mislocalized_id,
            'detail': f'first difference appeared at {mislocalized_stage} (input {mislocalized_id})',
        }
    mode_label = 'localized (live)' if perturbation == 'live' else 'visible & deterministic (recorded-only)'
    return {
        'name': cp_name,
        'target': cp['target'],
        'status': 'OK',
        'perturbation': perturbation,
        'detail': f'{mode_label} on {diff_count}/{input_count} input(s)',
    }


def _run_external_capture(
    cmd_template: str,
    contract_path: Path,
    inputs_path: Path,
    *,
    perturb: str | None = None,
    cwd: Path | None = None,
) -> tuple[list[dict[str, Any]], str, str, str | None, dict[str, Any] | None]:
    """Run an external old-side recorder command into a temp file and return (records, output_sha, perturb_mode, tool, coverage)."""
    tmp_dir = Path(tempfile.mkdtemp(prefix='cp-verify-cmd-'))
    try:
        out_path = tmp_dir / 'capture.jsonl'
        cmd = (
            cmd_template
            .replace('{contract}', shlex.quote(str(contract_path)))
            .replace('{inputs}', shlex.quote(str(inputs_path)))
            .replace('{out}', shlex.quote(str(out_path)))
        )
        env = dict(os.environ)
        env['CHECKPOINTS_CONTRACT'] = str(contract_path)
        env['CHECKPOINTS_INPUTS'] = str(inputs_path)
        env['CHECKPOINTS_OUT'] = str(out_path)
        if perturb is None:
            env.pop('CHECKPOINTS_PERTURB', None)
        else:
            env['CHECKPOINTS_PERTURB'] = perturb
        proc = subprocess.run(cmd, shell=True, env=env, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip() or f'exit {proc.returncode}'
            raise CheckpointsError(f'--cmd failed ({proc.returncode}): {err}')
        if not out_path.is_file():
            raise CheckpointsError(f'--cmd did not write capture output to {out_path}')
        p_mode = 'recorded'
        tool_name: str | None = None
        cov_data: dict[str, Any] | None = None
        m_path = meta_path(out_path)
        if m_path.is_file():
            try:
                m_data = json.loads(m_path.read_text(encoding='utf-8'))
                if isinstance(m_data, dict):
                    if m_data.get('perturb_mode') in ('live', 'recorded'):
                        p_mode = m_data['perturb_mode']
                    if isinstance(m_data.get('tool'), str) and m_data['tool'].strip():
                        tool_name = m_data['tool'].strip()
                    if isinstance(m_data.get('coverage'), dict):
                        cov_data = m_data['coverage']
            except (OSError, json.JSONDecodeError):
                pass
        return load_jsonl(out_path), sha256_file(out_path), p_mode, tool_name, cov_data
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def verify_contract_cmd(
    contract: dict[str, Any],
    contract_path: Path,
    inputs: list[dict[str, Any]],
    inputs_path: Path,
    cmd_template: str,
    *,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Verify a contract against any language's old-side recorder via --cmd and CHECKPOINTS_PERTURB."""
    NONDET_FIELDS.clear()
    clean1, clean1_sha, _, clean1_tool, clean1_cov = _run_external_capture(cmd_template, contract_path, inputs_path, cwd=cwd)
    clean2, _, _, _, _ = _run_external_capture(cmd_template, contract_path, inputs_path, cwd=cwd)
    nondet = _find_nondeterministic(clean1, clean2, {c['name'] for c in contract['checkpoints']})

    results: list[dict[str, Any]] = []
    for cp in contract['checkpoints']:
        cp_name = cp['name']
        why = cp.get('why')
        if not isinstance(why, str) or not why.strip():
            results.append({
                'name': cp_name,
                'target': cp['target'],
                'status': 'MISSING WHY',
                'detail': 'checkpoint has empty or missing "why"; fill a one-line explanation first',
            })
            continue
        if cp_name in nondet:
            results.append({
                'name': cp_name,
                'target': cp['target'],
                'status': 'NONDETERMINISTIC',
                'detail': (f'differed across two runs on {len(nondet[cp_name])} input(s)'
                           + (f', first at field {NONDET_FIELDS[cp_name]!r}' if cp_name in NONDET_FIELDS else '')),
                'field': NONDET_FIELDS.get(cp_name),
                'inputs': nondet[cp_name][:5],
            })
            continue

        perturbed, _, p_mode, _, _ = _run_external_capture(cmd_template, contract_path, inputs_path, perturb=cp_name, cwd=cwd)
        results.append(_evaluate_perturbed(contract, cp, clean1, perturbed, len(inputs), perturbation=p_mode))

    ok = all(r['status'] == 'OK' for r in results) and not nondet
    return {
        'entry': contract['entry'],
        'inputs': len(inputs),
        'ok': ok,
        'clean_sha': clean1_sha,
        'clean_tool': clean1_tool,
        'clean_coverage': clean1_cov,
        'checkpoints': results,
    }


def verify_contract(
    contract: dict[str, Any],
    inputs: list[dict[str, Any]],
    *,
    coverage_base_dir: Path | None = None,
) -> dict[str, Any]:
    NONDET_FIELDS.clear()
    cov_data: dict[str, Any] = {}
    clean1 = capture_records(contract, inputs, coverage_out=cov_data, coverage_base_dir=coverage_base_dir)
    clean2 = capture_records(contract, inputs)
    nondet = _find_nondeterministic(clean1, clean2, {c['name'] for c in contract['checkpoints']})

    results: list[dict[str, Any]] = []
    for cp in contract['checkpoints']:
        cp_name = cp['name']
        why = cp.get('why')
        if not isinstance(why, str) or not why.strip():
            results.append({
                'name': cp_name,
                'target': cp['target'],
                'status': 'MISSING WHY',
                'detail': 'checkpoint has empty or missing "why"; fill a one-line explanation first',
            })
            continue
        if cp_name in nondet:
            results.append({
                'name': cp_name,
                'target': cp['target'],
                'status': 'NONDETERMINISTIC',
                'detail': (f'differed across two runs on {len(nondet[cp_name])} input(s)'
                           + (f', first at field {NONDET_FIELDS[cp_name]!r}' if cp_name in NONDET_FIELDS else '')),
                'field': NONDET_FIELDS.get(cp_name),
                'inputs': nondet[cp_name][:5],
            })
            continue

        capture_spec = cp.get('capture', 'return')
        use_snapshot_perturb = capture_spec != 'return' or bool(cp.get('view')) or bool(cp.get('ignore'))
        if use_snapshot_perturb:
            perturbed = capture_records(contract, inputs, perturb_serialized={cp_name: perturb_value})
            p_mode = 'recorded'
        else:
            perturbed = capture_records(contract, inputs, perturb={cp_name: perturb_value})
            p_mode = 'live'
        results.append(_evaluate_perturbed(contract, cp, clean1, perturbed, len(inputs), perturbation=p_mode))

    ok = all(r['status'] == 'OK' for r in results) and not nondet
    return {
        'entry': contract['entry'],
        'inputs': len(inputs),
        'ok': ok,
        'clean_coverage': cov_data,
        'checkpoints': results,
    }


def format_table(result: dict[str, Any]) -> str:
    lines = [
        f'Entry: {result["entry"]}  Inputs: {result["inputs"]}  '
        f'Status: {"OK" if result["ok"] else "FAILED"}'
    ]
    if result['checkpoints']:
        columns = ['checkpoint', 'status', 'perturbation', 'detail']
        rows = [[r['name'], r['status'], r.get('perturbation') or '-', r['detail']] for r in result['checkpoints']]
        widths = [max(len(col), *(len(row[i]) for row in rows)) for i, col in enumerate(columns)]
        lines.append('  '.join(col.ljust(widths[i]) for i, col in enumerate(columns)).rstrip())
        lines.append('  '.join('-' * widths[i] for i in range(len(columns))).rstrip())
        for row in rows:
            lines.append('  '.join(row[i].ljust(widths[i]) for i, col in enumerate(columns)).rstrip())
    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Verify checkpoints.json for determinism and localization.')
    parser.add_argument('contract', help='Path to checkpoints.json')
    parser.add_argument('inputs', help='Path to sample inputs JSONL')
    parser.add_argument('--path', action='append', default=[], metavar='DIR',
                        help='Directory to prepend to sys.path (repeatable, Python old side)')
    parser.add_argument('--cmd', metavar='CMD',
                        help='External old-side capture command (receives CHECKPOINTS_CONTRACT, CHECKPOINTS_INPUTS, '
                             'CHECKPOINTS_OUT, CHECKPOINTS_PERTURB, and optional {contract}/{inputs}/{out} placeholders)')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit JSON instead of a table')
    parser.add_argument('--no-write', action='store_true', dest='no_write',
                        help='Do not write or overwrite the .verified.json stamp file')
    args = parser.parse_args(argv)

    try:
        contract = load_contract(args.contract)
        inputs = load_jsonl(args.inputs)
        c_sha = contract_sha(args.contract)
        in_sha = sha256_file(args.inputs)
        if args.cmd:
            result = verify_contract_cmd(
                contract,
                Path(args.contract).resolve(),
                inputs,
                Path(args.inputs).resolve(),
                args.cmd,
            )
            stamp = {
                'contract_sha': c_sha,
                'inputs_path': str(Path(args.inputs).resolve()),
                'inputs_sha': in_sha,
                'inputs_count': len(inputs),
                'cmd': args.cmd,
                'cmd_cwd': str(Path.cwd().resolve()),
                'cmd_tool': result.get('clean_tool'),
                'paths': [],
                'result': 'pass' if result['ok'] else 'fail',
                'checkpoints': [
                    {'name': c['name'], 'status': c['status'], 'perturbation': c.get('perturbation')}
                    for c in result['checkpoints']
                ],
                'tool_version': TOOL_VERSION,
            }
        else:
            add_sys_paths(args.path)
            cov_base = Path(args.path[0]).resolve() if args.path else None
            result = verify_contract(contract, inputs, coverage_base_dir=cov_base)
            stamp = {
                'contract_sha': c_sha,
                'inputs_path': str(Path(args.inputs).resolve()),
                'inputs_sha': in_sha,
                'inputs_count': len(inputs),
                'cmd_cwd': str(Path.cwd().resolve()),
                'paths': [str(Path(p).resolve()) for p in args.path],
                'result': 'pass' if result['ok'] else 'fail',
                'checkpoints': [
                    {'name': c['name'], 'status': c['status'], 'perturbation': c.get('perturbation')}
                    for c in result['checkpoints']
                ],
                'tool_version': TOOL_VERSION,
            }
        if not args.no_write:
            stamp_file = verify_stamp_path(args.contract)
            stamp_file.write_text(json.dumps(stamp, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    except (CheckpointsError, OSError) as exc:
        print(f'verify.py: {exc}', file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(format_table(result), end='')
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
