#!/usr/bin/env python3
"""Join old and new checkpoint captures into fingerprint.py JSONL, or check one input fast.

Usage:
  python3 join.py old.jsonl new.jsonl [--contract checkpoints.json] [--inputs inputs.jsonl] [-o out.jsonl]
  python3 join.py check old.jsonl new.jsonl [--id ID] [--contract checkpoints.json]

Join mode emits one JSONL line per id present on both sides:
  {"id": str, "tags": [str], "stages": [{"name": str, "expected": ..., "actual": ..., "error": str|null}]}

Check mode prints the first differing checkpoint with no payload text:
  {"stage": str|null, "field": str|null, "first_diff_byte": int|null, "len_old": int, "len_new": int}

Exit 0 on success, 2 on usage or input error.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

from common import (
    CheckpointsError,
    canonical_json,
    contract_sha,
    load_contract,
    load_jsonl,
    meta_path,
    sha256_file,
)

CALL_SUFFIX_RE = re.compile(r'^(.*)#(\d+)$')


def _split_name(name: str) -> tuple[str, int]:
    match = CALL_SUFFIX_RE.match(name)
    if match:
        return match.group(1), int(match.group(2))
    return name, 0


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def exact_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if _is_number(a) and _is_number(b):
        if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
            return True
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        if a.keys() != b.keys():
            return False
        return all(exact_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return False
        return all(exact_equal(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def _first_diff_field_and_leaves(expected: Any, actual: Any, path: str = '') -> tuple[str, Any, Any]:
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(set(expected) | set(actual)):
            subpath = f'{path}.{key}' if path else str(key)
            if key not in actual:
                return subpath, expected[key], None
            if key not in expected:
                return subpath, None, actual[key]
            if not exact_equal(expected[key], actual[key]):
                return _first_diff_field_and_leaves(expected[key], actual[key], subpath)
        return path or '-', expected, actual

    if isinstance(expected, list) and isinstance(actual, list):
        item_path = f'{path}[]' if path else '[]'
        for exp_item, act_item in zip(expected, actual):
            if not exact_equal(exp_item, act_item):
                return _first_diff_field_and_leaves(exp_item, act_item, item_path)
        if len(actual) < len(expected):
            return item_path, expected[len(actual)], None
        if len(actual) > len(expected):
            return item_path, None, actual[len(expected)]
        return path or '-', expected, actual

    return path or '-', expected, actual


def _to_bytes(exp_val: Any, act_val: Any) -> tuple[bytes, bytes]:
    if isinstance(exp_val, str) and isinstance(act_val, str):
        return exp_val.encode('utf-8'), act_val.encode('utf-8')
    return canonical_json(exp_val).encode('utf-8'), canonical_json(act_val).encode('utf-8')


def _first_diff_byte(a: bytes, b: bytes) -> int:
    limit = min(len(a), len(b))
    for i in range(limit):
        if a[i] != b[i]:
            return i
    return limit


def _validate_capture(records: list[dict[str, Any]], label: str) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for rec in records:
        cps = rec.get('checkpoints')
        if not isinstance(cps, list):
            raise CheckpointsError(f'{label} record {rec["id"]!r}: missing list "checkpoints"')
        for idx, cp in enumerate(cps):
            if not isinstance(cp, dict) or not isinstance(cp.get('name'), str):
                raise CheckpointsError(f'{label} record {rec["id"]!r}: checkpoints[{idx}] needs string "name"')
        if rec['id'] in by_id:
            raise CheckpointsError(f'{label} capture has duplicate id {rec["id"]!r}; recapture into an empty file')
        by_id[rec['id']] = rec
    return by_id


def _ordered_stage_names(
    old_cps: list[dict[str, Any]],
    new_cps: list[dict[str, Any]],
) -> list[str]:
    """Use the old capture's recorded sequence (return order), then append new-only names."""
    all_names: list[str] = []
    seen: set[str] = set()
    for cp in old_cps:
        name = cp['name']
        if name not in seen:
            seen.add(name)
            all_names.append(name)
    for cp in new_cps:
        name = cp['name']
        if name not in seen:
            seen.add(name)
            all_names.append(name)
    return all_names


def _norm_error(cp: dict[str, Any] | None) -> str | None:
    if not cp:
        return None
    err = cp.get('error')
    if err is None or err == '':
        return None
    return err if isinstance(err, str) else str(err)


def join_pair(
    old_rec: dict[str, Any],
    new_rec: dict[str, Any],
    *,
    tags: list[str] | None = None,
    split_stages: bool = False,
    uncompared_out: list[tuple[str, str, str]] | None = None,
) -> dict[str, Any]:
    old_cps = old_rec['checkpoints']
    new_cps = new_rec['checkpoints']
    old_map = {cp['name']: cp for cp in old_cps}
    new_map = {cp['name']: cp for cp in new_cps}

    stages: list[dict[str, Any]] = []
    for name in _ordered_stage_names(old_cps, new_cps):
        o = old_map.get(name)
        n = new_map.get(name)
        if split_stages and (o is None or n is None):
            if uncompared_out is not None:
                missing_side = 'new' if n is None else 'old'
                uncompared_out.append((old_rec['id'], name, missing_side))
            continue
        o_err = _norm_error(o)
        n_err = _norm_error(n)

        if o_err is not None and n_err is not None:
            if o_err == n_err:
                stages.append({
                    'name': name,
                    'expected': {'__error__': o_err},
                    'actual': {'__error__': n_err},
                    'error': None,
                })
            else:
                stages.append({
                    'name': name,
                    'expected': {'__error__': o_err},
                    'actual': {'__error__': n_err},
                    'error': n_err,
                })
            if not split_stages:
                break
            continue
        if n_err is not None:
            stages.append({
                'name': name,
                'expected': o.get('value') if o else None,
                'actual': None,
                'error': n_err,
            })
            if not split_stages:
                break
            continue
        if o_err is not None:
            stages.append({
                'name': name,
                'expected': {'__error__': o_err},
                'actual': n.get('value') if n else None,
                'error': None,
            })
            if not split_stages:
                break
            continue

        stages.append({
            'name': name,
            'expected': o.get('value') if o else None,
            'actual': n.get('value') if n else None,
            'error': None,
        })

    return {
        'id': old_rec['id'],
        'tags': list(tags) if tags else [],
        'stages': stages,
    }


def join_captures(
    old_records: list[dict[str, Any]],
    new_records: list[dict[str, Any]],
    *,
    contract: dict[str, Any] | None = None,
    tags_by_id: dict[str, list[str]] | None = None,
    split_stages: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    old_map = _validate_capture(old_records, 'old')
    new_map = _validate_capture(new_records, 'new')
    contract_names = {cp['name'] for cp in contract['checkpoints']} if contract else None

    warnings: list[str] = []
    missing_new = [rec['id'] for rec in old_records if rec['id'] not in new_map]
    missing_old = [rec['id'] for rec in new_records if rec['id'] not in old_map]
    if missing_new:
        sample = ', '.join(missing_new[:5]) + (' ...' if len(missing_new) > 5 else '')
        warnings.append(f'WARNING: {len(missing_new)} id(s) missing on new side: {sample}')
    if missing_old:
        sample = ', '.join(missing_old[:5]) + (' ...' if len(missing_old) > 5 else '')
        warnings.append(f'WARNING: {len(missing_old)} id(s) missing on old side: {sample}')

    unknown_names: set[str] = set()
    uncompared: list[tuple[str, str, str]] = []
    joined: list[dict[str, Any]] = []
    tags_lookup = tags_by_id or {}
    for old_rec in old_records:
        rec_id = old_rec['id']
        if rec_id not in new_map:
            continue
        new_rec = new_map[rec_id]
        if contract_names is not None:
            for cp in old_rec['checkpoints'] + new_rec['checkpoints']:
                base, _ = _split_name(cp['name'])
                if base != '__entry__' and base not in contract_names:
                    unknown_names.add(base)
        joined.append(join_pair(
            old_rec,
            new_rec,
            tags=tags_lookup.get(rec_id, []),
            split_stages=split_stages,
            uncompared_out=uncompared if split_stages else None,
        ))

    if unknown_names:
        warnings.append(f'WARNING: checkpoint(s) not in contract: {", ".join(sorted(unknown_names))}')
    if uncompared:
        sample = ', '.join(f'{rid}@{sname} (missing on {side})' for rid, sname, side in uncompared[:5])
        if len(uncompared) > 5:
            sample += ' ...'
        warnings.append(f'WARNING: split-stages skipped {len(uncompared)} uncompared stage(s) absent on one side: {sample}')

    return joined, warnings


def check_pair(
    old_rec: dict[str, Any],
    new_rec: dict[str, Any],
    *,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    joined = join_pair(old_rec, new_rec)
    for stage in joined['stages']:
        if stage['error'] is not None:
            old_map = {cp['name']: cp for cp in old_rec['checkpoints']}
            new_map = {cp['name']: cp for cp in new_rec['checkpoints']}
            o_err = (_norm_error(old_map.get(stage['name'])) or '').encode('utf-8')
            n_err = (_norm_error(new_map.get(stage['name'])) or '').encode('utf-8')
            return {
                'stage': stage['name'],
                'field': '-',
                'first_diff_byte': _first_diff_byte(o_err, n_err),
                'len_old': len(o_err),
                'len_new': len(n_err),
            }
        if not exact_equal(stage['expected'], stage['actual']):
            field, exp_leaf, act_leaf = _first_diff_field_and_leaves(stage['expected'], stage['actual'])
            b_old, b_new = _to_bytes(exp_leaf, act_leaf)
            return {
                'stage': stage['name'],
                'field': field,
                'first_diff_byte': _first_diff_byte(b_old, b_new),
                'len_old': len(b_old),
                'len_new': len(b_new),
            }
    return {
        'stage': None,
        'field': None,
        'first_diff_byte': None,
        'len_old': 0,
        'len_new': 0,
    }


def _load_tags(inputs_path: str | None) -> dict[str, list[str]]:
    if not inputs_path:
        return {}
    records = load_jsonl(inputs_path)
    tags_by_id: dict[str, list[str]] = {}
    for rec in records:
        tags = rec.get('tags', [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise CheckpointsError(f'{inputs_path}: record {rec["id"]!r} "tags" must be a list of strings')
        tags_by_id[rec['id']] = tags
    return tags_by_id


def _run_check(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog='join.py check', description='Find the first differing checkpoint for one input.')
    parser.add_argument('old', help='Old capture JSONL')
    parser.add_argument('new', help='New capture JSONL')
    parser.add_argument('--id', dest='target_id', help='Input id to compare (optional if files have 1 input)')
    parser.add_argument('--contract', help='Optional checkpoints.json for stage order')
    args = parser.parse_args(argv)

    try:
        old_records = load_jsonl(args.old)
        new_records = load_jsonl(args.new)
        old_map = _validate_capture(old_records, 'old')
        new_map = _validate_capture(new_records, 'new')
        contract = load_contract(args.contract) if args.contract else None

        target_id = args.target_id
        if target_id is None:
            if len(old_records) == 1 and len(new_records) == 1 and old_records[0]['id'] == new_records[0]['id']:
                target_id = old_records[0]['id']
            else:
                raise CheckpointsError('check requires --id when inputs do not have a single matching record')
        if target_id not in old_map:
            raise CheckpointsError(f'id {target_id!r} not found in {args.old}')
        if target_id not in new_map:
            raise CheckpointsError(f'id {target_id!r} not found in {args.new}')

        result = check_pair(old_map[target_id], new_map[target_id], contract=contract)
    except CheckpointsError as exc:
        print(f'join.py: {exc}', file=sys.stderr)
        return 2

    print(canonical_json(result))
    return 0


def _load_capture_meta(capture_path: str | Path, label: str) -> dict[str, Any]:
    mpath = meta_path(capture_path)
    if not mpath.is_file():
        raise CheckpointsError(
            f'missing {label} capture sidecar {mpath}; capture with capture_py.py -o, record.ts, record.swift, or another conformant recorder'
        )
    try:
        data = json.loads(mpath.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise CheckpointsError(f'invalid {label} capture sidecar {mpath}: {exc}') from exc
    if not isinstance(data, dict) or not isinstance(data.get('contract_sha'), str) or not data['contract_sha']:
        raise CheckpointsError(f'{label} capture sidecar {mpath}: missing string "contract_sha"')
    expected_out_sha = data.get('output_sha')
    if not isinstance(expected_out_sha, str) or not expected_out_sha:
        raise CheckpointsError(f'{label} capture sidecar {mpath}: missing string "output_sha"')
    actual_out_sha = sha256_file(capture_path)
    if actual_out_sha != expected_out_sha:
        raise CheckpointsError(
            f'{label} capture {capture_path} ({actual_out_sha[:12]}) does not match sidecar '
            f'output_sha ({expected_out_sha[:12]}); file was swapped or edited after capture'
        )
    return data


def split_by_stage(joined: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One record per stage, id `<input id>@<stage>`. fingerprint.py keys each record by its first
    differing stage, so in a normal sweep an early bug hides later ones; in an isolated-stage sweep each
    stage got correct input, and splitting lets every stage's difference count on its own."""
    out: list[dict[str, Any]] = []
    for rec in joined:
        for stage in rec['stages']:
            out.append({'id': f'{rec["id"]}@{stage["name"]}', 'tags': rec.get('tags', []), 'stages': [stage]})
    return out


def _run_join(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog='join.py', description='Join old and new captures into fingerprint JSONL.',
        epilog='For one input, run: join.py check old.jsonl new.jsonl --id ID (see join.py check --help).')
    parser.add_argument('old', help='Old capture JSONL')
    parser.add_argument('new', help='New capture JSONL')
    parser.add_argument('--contract', help='Optional checkpoints.json for validation')
    parser.add_argument('--inputs', help='Optional inputs JSONL to carry over tags')
    parser.add_argument('-o', '--out', metavar='FILE', help='Output JSONL path (default: stdout)')
    parser.add_argument('--split-stages', action='store_true',
                        help='One record per stage (id@stage) instead of per input: for an isolated-stage sweep, '
                             'where every stage is its own comparison and none should hide another')
    args = parser.parse_args(argv)

    try:
        old_meta = _load_capture_meta(args.old, 'old')
        new_meta = _load_capture_meta(args.new, 'new')
        if old_meta['contract_sha'] != new_meta['contract_sha']:
            raise CheckpointsError(
                f'contract_sha mismatch between old ({old_meta["contract_sha"][:12]}) '
                f'and new ({new_meta["contract_sha"][:12]}); recapture both sides with the same checkpoints.json'
            )
        c_sha = old_meta['contract_sha']
        contract = None
        if args.contract:
            contract = load_contract(args.contract)
            given_sha = contract_sha(args.contract)
            if given_sha != c_sha:
                raise CheckpointsError(
                    f'--contract {args.contract} hash ({given_sha[:12]}) does not match '
                    f'capture sidecars ({c_sha[:12]})'
                )
        old_records = load_jsonl(args.old)
        new_records = load_jsonl(args.new)
        old_sha = sha256_file(args.old)
        new_sha = sha256_file(args.new)
        tags_by_id = _load_tags(args.inputs)
        joined, warnings = join_captures(
            old_records,
            new_records,
            contract=contract,
            tags_by_id=tags_by_id,
            split_stages=bool(args.split_stages),
        )
        if args.split_stages:
            joined = split_by_stage(joined)
    except CheckpointsError as exc:
        print(f'join.py: {exc}', file=sys.stderr)
        return 2

    for w in warnings:
        print(w, file=sys.stderr)

    lines = [canonical_json(rec) for rec in joined]
    payload = ('\n'.join(lines) + '\n') if lines else ''
    if args.out:
        try:
            Path(args.out).write_text(payload, encoding='utf-8')
            join_meta = {
                'tool': 'join',
                'contract_sha': c_sha,
                'old_sha': old_sha,
                'new_sha': new_sha,
                'split_stages': bool(args.split_stages),
            }
            meta_path(args.out).write_text(json.dumps(join_meta, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        except OSError as exc:
            print(f'join.py: cannot write {args.out}: {exc}', file=sys.stderr)
            return 2
    else:
        sys.stdout.write(payload)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == 'check':
        return _run_check(args[1:])
    return _run_join(args)


if __name__ == '__main__':
    sys.exit(main())
