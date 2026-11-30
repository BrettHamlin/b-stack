#!/usr/bin/env python3
"""Audit a checkpoints + fingerprint run from files on disk.

Usage:
  python3 audit.py RUN_DIR [--json]
  python3 audit.py --contract checkpoints.json --old old.jsonl --new new.jsonl \
                   --joined sweep.jsonl --fingerprint fingerprint.json --groups groups.json

Walks the hash chain:
  contract -> verify stamp -> old/new capture sidecars -> join sidecar -> fingerprint json -> groups.json

Prints one line per check (PASS, WARN, or FAIL with reason).
Exit 0 only if every check passes, 1 if any check fails, 2 on usage error.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    CheckpointsError,
    contract_sha,
    load_contract,
    meta_path,
    sha256_file,
    verify_stamp_path,
)

AUDITED_WARNING_TYPES = frozenset({'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'})


def _read_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, f'missing file {path}'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f'invalid JSON in {path}: {exc}'
    if not isinstance(data, dict):
        return None, f'expected JSON object in {path}'
    return data, None


def _warning_keys(w: dict[str, Any]) -> list[str]:
    if isinstance(w.get('keys'), list):
        return sorted(str(k) for k in w['keys'])
    if isinstance(w.get('key'), str):
        return [w['key']]
    return []


def audit_run(
    *,
    contract_path: Path,
    stamp_path: Path,
    old_path: Path,
    new_path: Path,
    joined_path: Path,
    fingerprint_path: Path,
    groups_path: Path,
) -> dict[str, Any]:
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({'name': name, 'status': status, 'detail': detail})

    # 1. Contract & non-empty why
    c_sha: str | None = None
    contract_obj: dict[str, Any] | None = None
    if not contract_path.is_file():
        add('contract_why', 'FAIL', f'missing contract {contract_path}')
    else:
        try:
            contract_obj = load_contract(contract_path)
            c_sha = contract_sha(contract_path)
            missing_why = [
                cp['name'] for cp in contract_obj['checkpoints']
                if not isinstance(cp.get('why'), str) or not cp['why'].strip()
            ]
            if missing_why:
                add('contract_why', 'FAIL', f'empty or missing why on: {", ".join(missing_why)}')
            else:
                add('contract_why', 'PASS', f'{len(contract_obj["checkpoints"])} checkpoint(s) have non-empty why (sha {c_sha[:12]})')
        except CheckpointsError as exc:
            add('contract_why', 'FAIL', str(exc))

    # 2. Verify stamp
    stamp_data, stamp_err = _read_json(stamp_path)
    stamp_sha: str | None = None
    if stamp_err:
        add('verify_stamp', 'FAIL', stamp_err)
    else:
        assert stamp_data is not None
        stamp_sha = sha256_file(stamp_path)
        bad_cps = [c['name'] for c in stamp_data.get('checkpoints', []) if isinstance(c, dict) and c.get('status') != 'OK']
        if c_sha is not None and stamp_data.get('contract_sha') != c_sha:
            add('verify_stamp', 'FAIL', f'stamp contract_sha {str(stamp_data.get("contract_sha"))[:12]} != contract {c_sha[:12]}')
        elif stamp_data.get('result') != 'pass':
            add('verify_stamp', 'FAIL', f'stamp result is {stamp_data.get("result")!r} (expected "pass")')
        elif bad_cps:
            add('verify_stamp', 'FAIL', f'non-OK checkpoints in stamp: {", ".join(bad_cps)}')
        else:
            add('verify_stamp', 'PASS', f'pass for contract {c_sha[:12] if c_sha else "?"} ({stamp_data.get("inputs_count", "?")} sample inputs)')

    # 3 & 4. Old and new captures
    cap_metas: dict[str, dict[str, Any] | None] = {}
    cap_shas: dict[str, str | None] = {}
    for side, cap_path in (('old', old_path), ('new', new_path)):
        check_name = f'{side}_capture'
        if not cap_path.is_file():
            add(check_name, 'FAIL', f'missing {side} capture {cap_path}')
            cap_metas[side] = None
            cap_shas[side] = None
            continue
        cap_shas[side] = sha256_file(cap_path)
        m_data, m_err = _read_json(meta_path(cap_path))
        cap_metas[side] = m_data
        if m_err:
            add(check_name, 'FAIL', m_err)
            continue
        assert m_data is not None
        if m_data.get('unverified') is True:
            add(check_name, 'FAIL', f'{side} capture ran with --unverified')
        elif c_sha is not None and m_data.get('contract_sha') != c_sha:
            add(check_name, 'FAIL', f'{side} contract_sha {str(m_data.get("contract_sha"))[:12]} != contract {c_sha[:12]}')
        elif stamp_sha is not None and m_data.get('verify_stamp_sha') is not None and m_data.get('verify_stamp_sha') != stamp_sha:
            add(check_name, 'FAIL', f'{side} verify_stamp_sha does not match current verify stamp')
        else:
            add(check_name, 'PASS', f'tool={m_data.get("tool")} records={m_data.get("records")} contract={str(m_data.get("contract_sha"))[:12]}')

    # 5. Capture inputs vs verify sample inputs
    old_in = cap_metas['old'].get('inputs_sha') if cap_metas['old'] else None
    new_in = cap_metas['new'].get('inputs_sha') if cap_metas['new'] else None
    verify_in = stamp_data.get('inputs_sha') if stamp_data else None
    if old_in and new_in and old_in != new_in:
        add('capture_inputs', 'FAIL', f'old inputs_sha ({old_in[:12]}) != new inputs_sha ({new_in[:12]})')
    else:
        cap_in = old_in or new_in
        if cap_in and verify_in:
            if cap_in == verify_in:
                add('capture_inputs', 'PASS', f'capture inputs match verify inputs ({cap_in[:12]})')
            else:
                add('capture_inputs', 'WARN', f'capture inputs ({cap_in[:12]}) differ from verify sample ({verify_in[:12]})')
        elif cap_in:
            add('capture_inputs', 'PASS', f'capture inputs {cap_in[:12]} (no verify inputs_sha to compare)')
        else:
            add('capture_inputs', 'WARN', 'capture sidecars did not record inputs_sha')

    # 6. Join sidecar
    join_meta_path = meta_path(joined_path)
    joined_sha: str | None = None
    join_meta_sha: str | None = None
    if not joined_path.is_file():
        add('join', 'FAIL', f'missing joined file {joined_path}')
    else:
        joined_sha = sha256_file(joined_path)
        j_data, j_err = _read_json(join_meta_path)
        if j_err:
            add('join', 'FAIL', j_err)
        else:
            assert j_data is not None
            join_meta_sha = sha256_file(join_meta_path)
            if c_sha is not None and j_data.get('contract_sha') != c_sha:
                add('join', 'FAIL', f'join contract_sha {str(j_data.get("contract_sha"))[:12]} != contract {c_sha[:12]}')
            elif cap_shas['old'] is not None and j_data.get('old_sha') != cap_shas['old']:
                add('join', 'FAIL', f'join old_sha {str(j_data.get("old_sha"))[:12]} != {old_path.name} {cap_shas["old"][:12]}')
            elif cap_shas['new'] is not None and j_data.get('new_sha') != cap_shas['new']:
                add('join', 'FAIL', f'join new_sha {str(j_data.get("new_sha"))[:12]} != {new_path.name} {cap_shas["new"][:12]}')
            else:
                add('join', 'PASS', f'joined exact old ({cap_shas["old"][:12] if cap_shas["old"] else "?"}) and new ({cap_shas["new"][:12] if cap_shas["new"] else "?"})')

    # 7. Fingerprint JSON provenance
    fp_data, fp_err = _read_json(fingerprint_path)
    if fp_err:
        add('fingerprint', 'FAIL', fp_err)
    else:
        assert fp_data is not None
        prov = fp_data.get('provenance')
        if not isinstance(prov, dict):
            add('fingerprint', 'FAIL', 'fingerprint JSON missing "provenance" (run fingerprint.py with --provenance)')
        elif joined_sha is not None and prov.get('input_sha') != joined_sha:
            add('fingerprint', 'FAIL', f'fingerprint input_sha {str(prov.get("input_sha"))[:12]} != {joined_path.name} {joined_sha[:12]}')
        elif join_meta_sha is not None and prov.get('join_meta_sha') != join_meta_sha:
            add('fingerprint', 'FAIL', f'fingerprint join_meta_sha {str(prov.get("join_meta_sha"))[:12]} != {join_meta_path.name} {join_meta_sha[:12]}')
        else:
            add('fingerprint', 'PASS', f'provenance matches {joined_path.name} ({joined_sha[:12] if joined_sha else "?"})')

    # 8 & 9. groups.json coverage and warning decisions
    grp_data, grp_err = _read_json(groups_path)
    if grp_err:
        add('groups', 'FAIL', grp_err)
        add('warnings', 'FAIL', f'cannot check warning decisions: {grp_err}')
    elif fp_data is None:
        add('groups', 'FAIL', 'cannot check groups without valid fingerprint JSON')
        add('warnings', 'FAIL', 'cannot check warning decisions without valid fingerprint JSON')
    else:
        assert grp_data is not None
        fp_keys = {g['key'] for g in fp_data.get('groups', []) if isinstance(g, dict) and isinstance(g.get('key'), str)}
        groups_list = grp_data.get('groups')
        if not isinstance(groups_list, list):
            add('groups', 'FAIL', 'groups.json: "groups" must be a list')
        else:
            seen_keys: Counter[str] = Counter()
            bad_entries: list[str] = []
            for idx, entry in enumerate(groups_list):
                if not isinstance(entry, dict):
                    bad_entries.append(f'groups[{idx}] not an object')
                    continue
                if not isinstance(entry.get('name'), str) or not entry['name'].strip():
                    bad_entries.append(f'groups[{idx}] missing name')
                if not isinstance(entry.get('brief'), str) or not entry['brief'].strip():
                    bad_entries.append(f'groups[{idx}] missing brief')
                ekeys = entry.get('keys')
                if not isinstance(ekeys, list) or not ekeys or not all(isinstance(k, str) for k in ekeys):
                    bad_entries.append(f'groups[{idx}] keys must be a non-empty list of strings')
                else:
                    for k in ekeys:
                        seen_keys[k] += 1
            missing = sorted(fp_keys - set(seen_keys))
            extra = sorted(set(seen_keys) - fp_keys)
            dups = sorted(k for k, cnt in seen_keys.items() if cnt > 1)
            if bad_entries:
                add('groups', 'FAIL', '; '.join(bad_entries))
            elif missing:
                add('groups', 'FAIL', f'{len(missing)} fingerprint key(s) missing from groups.json: {", ".join(missing[:3])}')
            elif dups:
                add('groups', 'FAIL', f'duplicate key(s) in groups.json: {", ".join(dups[:3])}')
            elif extra:
                add('groups', 'FAIL', f'unknown key(s) in groups.json not in fingerprint run: {", ".join(extra[:3])}')
            else:
                add('groups', 'PASS', f'{len(fp_keys)} key(s) covered in {len(groups_list)} group(s)')

        fp_warnings = [
            w for w in fp_data.get('warnings', [])
            if isinstance(w, dict) and w.get('type') in AUDITED_WARNING_TYPES
        ]
        decisions = grp_data.get('warnings', [])
        if not isinstance(decisions, list):
            add('warnings', 'FAIL', 'groups.json: "warnings" must be a list')
        else:
            valid_decisions: set[tuple[str, tuple[str, ...]]] = set()
            bad_decs: list[str] = []
            for idx, dec in enumerate(decisions):
                if not isinstance(dec, dict):
                    bad_decs.append(f'warnings[{idx}] not an object')
                    continue
                wtype = dec.get('warning_type')
                dkeys = dec.get('keys')
                decision = dec.get('decision')
                reason = dec.get('reason')
                if wtype not in AUDITED_WARNING_TYPES:
                    bad_decs.append(f'warnings[{idx}] unknown warning_type {wtype!r}')
                elif not isinstance(dkeys, list) or not all(isinstance(k, str) for k in dkeys):
                    bad_decs.append(f'warnings[{idx}] keys must be a list of strings')
                elif decision not in ('accept', 'reject'):
                    bad_decs.append(f'warnings[{idx}] decision must be "accept" or "reject"')
                elif not isinstance(reason, str) or not reason.strip():
                    bad_decs.append(f'warnings[{idx}] missing reason')
                else:
                    valid_decisions.add((wtype, tuple(sorted(dkeys))))

            missing_decs = [
                f'{w["type"]}({",".join(_warning_keys(w))})'
                for w in fp_warnings
                if (w['type'], tuple(_warning_keys(w))) not in valid_decisions
            ]
            if bad_decs:
                add('warnings', 'FAIL', '; '.join(bad_decs))
            elif missing_decs:
                add('warnings', 'FAIL', f'missing decision for warning(s): {", ".join(missing_decs[:3])}')
            else:
                add('warnings', 'PASS', f'{len(fp_warnings)} warning(s) accounted for')

    ok = all(c['status'] != 'FAIL' for c in checks)
    return {'ok': ok, 'checks': checks}


def format_report(result: dict[str, Any]) -> str:
    lines = [f'{c["status"]} {c["name"]}: {c["detail"]}' for c in result['checks']]
    lines.append(f'AUDIT {"PASS" if result["ok"] else "FAIL"}')
    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Audit a checkpoints + fingerprint run from files on disk.')
    parser.add_argument('run_dir', nargs='?', help='Directory holding checkpoints.json, old.jsonl, new.jsonl, sweep.jsonl, fingerprint.json, groups.json')
    parser.add_argument('--contract', help='Path to checkpoints.json')
    parser.add_argument('--stamp', help='Path to verify stamp (default: <contract>.verified.json)')
    parser.add_argument('--old', help='Path to old capture JSONL')
    parser.add_argument('--new', help='Path to new capture JSONL')
    parser.add_argument('--joined', help='Path to joined sweep JSONL')
    parser.add_argument('--fingerprint', help='Path to fingerprint --json output')
    parser.add_argument('--groups', help='Path to groups.json')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit JSON instead of lines')
    args = parser.parse_args(argv)

    base = Path(args.run_dir) if args.run_dir else None

    def pick(flag: str | None, default_name: str) -> Path | None:
        if flag:
            return Path(flag)
        if base is not None:
            return base / default_name
        return None

    contract_p = pick(args.contract, 'checkpoints.json')
    old_p = pick(args.old, 'old.jsonl')
    new_p = pick(args.new, 'new.jsonl')
    joined_p = pick(args.joined, 'sweep.jsonl')
    fp_p = pick(args.fingerprint, 'fingerprint.json')
    groups_p = pick(args.groups, 'groups.json')

    if not all([contract_p, old_p, new_p, joined_p, fp_p, groups_p]):
        print('audit.py: pass RUN_DIR or all of --contract, --old, --new, --joined, --fingerprint, --groups', file=sys.stderr)
        return 2

    assert contract_p and old_p and new_p and joined_p and fp_p and groups_p
    stamp_p = Path(args.stamp) if args.stamp else verify_stamp_path(contract_p)

    result = audit_run(
        contract_path=contract_p,
        stamp_path=stamp_p,
        old_path=old_p,
        new_path=new_p,
        joined_path=joined_p,
        fingerprint_path=fp_p,
        groups_path=groups_p,
    )

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(format_report(result), end='')
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
