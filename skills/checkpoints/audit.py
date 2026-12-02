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
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from common import (
    CheckpointsError,
    canonical_json,
    contract_sha,
    is_marker,
    is_valid_input_sha,
    load_contract,
    meta_path,
    sha256_bytes,
    sha256_file,
    stage_base,
    verify_stamp_path,
)

HERE = Path(__file__).resolve().parent
FP_SCRIPT = HERE.parent / 'fingerprint' / 'fingerprint.py'
VERIFY_SCRIPT = HERE / 'verify.py'

# The only recorders that may leave depth out. An old side from one of them cannot show whether its stages nest,
# so the hand-back has no isolated sweep; any other recorder (capture_py.py, a custom one) must write depth.
NO_DEPTH_RECORDERS = frozenset({'record.ts', 'record.swift', 'record.kt'})
AUDITED_WARNING_TYPES = frozenset({'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'})
_FP_MOD: Any = None


def _load_fingerprint_module() -> Any:
    global _FP_MOD
    if _FP_MOD is None:
        spec = importlib.util.spec_from_file_location('_audit_fingerprint', str(FP_SCRIPT))
        if spec is None or spec.loader is None:
            raise RuntimeError(f'cannot load {FP_SCRIPT}')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _FP_MOD = mod
    return _FP_MOD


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


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _check_entry_check(m_data: dict[str, Any], side: str) -> str | None:
    ec = m_data.get('entry_check')
    if not isinstance(ec, dict):
        return f'{side} capture sidecar missing "entry_check"'
    checked = ec.get('checked')
    disagreements = ec.get('disagreements')
    records = m_data.get('records')
    if not _is_int(checked):
        return f'{side} entry_check.checked must be an integer'
    if not isinstance(disagreements, list):
        return f'{side} entry_check.disagreements must be a list'
    if _is_int(records) and checked != records:
        return f'{side} entry_check.checked ({checked}) != records ({records})'
    if disagreements:
        sample = ', '.join(str(x) for x in disagreements[:5])
        return f'{side} entry_check has {len(disagreements)} disagreement(s): {sample}'
    return None


def _norm_uncovered(items: list[Any], base_dir: Path | None = None) -> list[str]:
    resolved_base = base_dir.resolve() if base_dir is not None else None
    out: list[str] = []
    for raw in items:
        s = str(raw)
        if ':' in s:
            p_str, ln = s.rsplit(':', 1)
            p = Path(p_str)
            if resolved_base is not None:
                full = (p if p.is_absolute() else (resolved_base / p)).resolve()
                try:
                    norm = full.relative_to(resolved_base).as_posix()
                except ValueError:
                    norm = full.as_posix()
            else:
                norm = p.as_posix()
            out.append(f'{norm}:{ln}')
        else:
            out.append(s)
    return sorted(out)


def _validate_coverage_shape(cov: Any) -> str | None:
    if not isinstance(cov, dict):
        return 'old capture "coverage" must be an object'
    for field in ('lines_hit', 'lines_total', 'branches_hit', 'branches_total'):
        val = cov.get(field)
        if not _is_int(val):
            return f'old capture coverage.{field} must be an integer'
        if val < 0:
            return f'old capture coverage.{field} must be >= 0'
    if cov['lines_hit'] > cov['lines_total']:
        return f'old capture coverage.lines_hit ({cov["lines_hit"]}) > lines_total ({cov["lines_total"]})'
    if cov['branches_hit'] > cov['branches_total']:
        return f'old capture coverage.branches_hit ({cov["branches_hit"]}) > branches_total ({cov["branches_total"]})'
    unc = cov.get('uncovered')
    if not isinstance(unc, list) or not all(isinstance(u, str) for u in unc):
        return 'old capture coverage.uncovered must be a list of strings'
    return None


def _is_valid_coverage(cov: Any) -> bool:
    return _validate_coverage_shape(cov) is None


def _merge_unaudited(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_key: dict[tuple[str, str], list[str]] = {}
    for entry in entries:
        key = (str(entry['tool']), str(entry['reason']))
        sweeps = by_key.setdefault(key, [])
        for s in entry.get('sweeps', []):
            if s not in sweeps:
                sweeps.append(s)
    return [{'tool': tool, 'sweeps': sweeps, 'reason': reason} for (tool, reason), sweeps in by_key.items()]


def _check_coverage(
    m_data: dict[str, Any],
    *,
    is_cmd_verify: bool = False,
    cov_base_dir: Path | None = None,
    rerun_tool: Any = None,
    rerun_coverage: dict[str, Any] | None = None,
    no_recheck: bool = False,
) -> tuple[str | None, str, dict[str, str] | None]:
    """Return (error_or_None, note_suffix, unaudited_info_or_None).

    Only `verify.py --path` runs (where audit's own rerun invokes capture_py directly) count as
    independently measured. Every `--cmd` old side is disclosed: if `coverage` is omitted from
    the sidecar it is disclosed as `not_recorded`; if present, its shape and reproducibility
    against the rerun are checked and it is disclosed as `reported_by_cmd`.
    """
    has_cov_key = 'coverage' in m_data
    cov = m_data.get('coverage')
    submitted_tool = m_data.get('tool')
    if is_cmd_verify:
        if rerun_tool is not None and submitted_tool != rerun_tool:
            return (
                f'old capture sidecar tool ({submitted_tool!r}) does not match verify.py --cmd rerun tool ({rerun_tool!r})',
                '',
                None,
            )
        if not has_cov_key:
            tool_name = str(submitted_tool or rerun_tool or 'unknown')
            return None, '', {'tool': tool_name, 'reason': 'not_recorded'}

    if not has_cov_key:
        return 'old capture sidecar missing "coverage" (do not pass --no-coverage)', '', None
    if cov is None:
        return 'old capture "coverage" must be an object, not null', '', None
    shape_err = _validate_coverage_shape(cov)
    if shape_err is not None:
        return shape_err, '', None

    if not no_recheck:
        if not _is_valid_coverage(rerun_coverage):
            if is_cmd_verify:
                return (
                    'old capture coverage cannot be verified: verify.py rerun produced no valid fresh coverage '
                    '(see SKILL.md, Coverage on non-Python old sides)',
                    '',
                    None,
                )
            return (
                'old capture coverage cannot be verified: verify.py rerun produced no valid fresh coverage '
                '(do not pass --no-coverage)',
                '',
                None,
            )
        assert isinstance(rerun_coverage, dict)
        for field in ('lines_hit', 'lines_total', 'branches_hit', 'branches_total'):
            if cov.get(field) != rerun_coverage.get(field):
                return (
                    f'old capture coverage.{field} ({cov.get(field)}) does not match fresh measurement '
                    f'({rerun_coverage.get(field)})',
                    '',
                    None,
                )
        if _norm_uncovered(cov.get('uncovered', []), cov_base_dir) != _norm_uncovered(rerun_coverage.get('uncovered', []), cov_base_dir):
            return 'old capture coverage.uncovered does not match fresh measurement', '', None

    note = f' lines={cov["lines_hit"]}/{cov["lines_total"]} branches={cov["branches_hit"]}/{cov["branches_total"]}'
    if is_cmd_verify:
        tool_name = str(submitted_tool or rerun_tool or 'unknown')
        return None, note, {'tool': tool_name, 'reason': 'reported_by_cmd'}
    return None, note, None


def _recheck_verify(
    contract_path: Path,
    stamp_data: dict[str, Any] | None,
    stamp_sha: str | None,
    *,
    no_recheck: bool,
    cache: dict[tuple[str, str], tuple[str, str, dict[str, Any]]],
    old_sha: str | None = None,
) -> tuple[str, str, dict[str, Any]]:
    if no_recheck:
        return 'FAIL', 'SKIPPED (--no-recheck passed; a full PASS requires rerunning verify.py)', {}
    if stamp_data is None or stamp_sha is None:
        return 'FAIL', 'cannot rerun verify.py without a valid verify stamp', {}
    cache_key = (str(contract_path.resolve()), f'{stamp_sha}:{old_sha or ""}')
    if cache_key in cache:
        return cache[cache_key]

    inputs_raw = stamp_data.get('inputs_path')
    paths_raw = stamp_data.get('paths')
    cmd_raw = stamp_data.get('cmd')
    if not isinstance(inputs_raw, str) or not inputs_raw.strip():
        res: tuple[str, str, dict[str, Any]] = ('FAIL', 'verify stamp missing "inputs_path"; rerun verify.py', {})
        cache[cache_key] = res
        return res
    inputs_p = Path(inputs_raw)
    if not inputs_p.is_file():
        res = ('FAIL', f'cannot rerun verify.py: inputs file missing ({inputs_p})', {})
        cache[cache_key] = res
        return res
    if sha256_file(inputs_p) != stamp_data.get('inputs_sha'):
        res = ('FAIL', f'cannot rerun verify.py: inputs file {inputs_p} changed since stamp was written', {})
        cache[cache_key] = res
        return res

    run_cwd: str | None = None
    if cmd_raw is not None:
        if not isinstance(cmd_raw, str) or not cmd_raw.strip():
            res = ('FAIL', 'verify stamp has invalid "cmd"; rerun verify.py', {})
            cache[cache_key] = res
            return res
        cwd_raw = stamp_data.get('cmd_cwd')
        if cwd_raw is not None:
            if not isinstance(cwd_raw, str) or not Path(cwd_raw).is_dir():
                res = ('FAIL', f'cannot rerun verify.py: cmd_cwd missing ({cwd_raw})', {})
                cache[cache_key] = res
                return res
            run_cwd = cwd_raw
        cmd = [
            sys.executable, str(VERIFY_SCRIPT),
            str(contract_path.resolve()), str(inputs_p.resolve()),
            '--cmd', cmd_raw, '--json', '--no-write',
        ]
    else:
        if not isinstance(paths_raw, list) or not all(isinstance(p, str) for p in paths_raw):
            res = ('FAIL', 'verify stamp missing valid "paths" list; rerun verify.py', {})
            cache[cache_key] = res
            return res
        for p in paths_raw:
            if not Path(p).exists():
                res = ('FAIL', f'cannot rerun verify.py: --path entry missing ({p})', {})
                cache[cache_key] = res
                return res
        cwd_raw = stamp_data.get('cmd_cwd')
        if isinstance(cwd_raw, str) and Path(cwd_raw).is_dir():
            run_cwd = cwd_raw
        cmd = [sys.executable, str(VERIFY_SCRIPT), str(contract_path.resolve()), str(inputs_p.resolve()), '--json', '--no-write']
        for p in paths_raw:
            cmd.extend(['--path', p])

    proc = subprocess.run(cmd, cwd=run_cwd, capture_output=True, text=True)
    if proc.returncode == 2:
        err = proc.stderr.strip() or proc.stdout.strip() or 'exit 2'
        res = ('FAIL', f'verify.py rerun failed: {err}', {})
        cache[cache_key] = res
        return res
    try:
        rerun = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        res = ('FAIL', f'verify.py rerun returned invalid JSON: {exc}', {})
        cache[cache_key] = res
        return res

    rerun_info: dict[str, Any] = {
        'clean_tool': rerun.get('clean_tool'),
        'clean_coverage': rerun.get('clean_coverage'),
    }
    rerun_result = 'pass' if rerun.get('ok') else 'fail'
    stamp_cps = stamp_data.get('checkpoints', [])
    rerun_cps = [
        {'name': c['name'], 'status': c['status'], 'perturbation': c.get('perturbation')}
        for c in rerun.get('checkpoints', [])
    ]
    if rerun_result != stamp_data.get('result') or rerun_cps != stamp_cps:
        res = ('FAIL', f'verify.py rerun disagreed with stamp (rerun={rerun_result}, stamp={stamp_data.get("result")!r})', rerun_info)
    elif rerun_result != 'pass':
        res = ('FAIL', 'verify.py rerun did not pass', rerun_info)
    elif cmd_raw is not None and rerun.get('clean_tool') != stamp_data.get('cmd_tool'):
        res = (
            'FAIL',
            f'verify.py --cmd recorder tool ({rerun.get("clean_tool")!r}) disagreed with stamp ({stamp_data.get("cmd_tool")!r})',
            rerun_info,
        )
    elif cmd_raw is not None and old_sha is not None and rerun.get('clean_sha') != old_sha:
        res = (
            'FAIL',
            f'verify.py --cmd clean capture ({str(rerun.get("clean_sha"))[:12]}) does not match '
            f'old.jsonl ({old_sha[:12]}); verify command does not match the captured old side',
            rerun_info,
        )
    else:
        res = ('PASS', f'verify.py rerun matched stamp ({len(rerun_cps)} checkpoint(s) OK)', rerun_info)
    cache[cache_key] = res
    return res


def _recheck_fingerprint(joined_path: Path, join_meta_path: Path, fp_data: dict[str, Any]) -> str | None:
    """Recompute fingerprint.py on joined_path with the recorded flags and compare against fp_data."""
    prov = fp_data.get('provenance')
    if not isinstance(prov, dict):
        return 'fingerprint JSON missing "provenance" (run fingerprint.py with --provenance)'
    since_raw = prov.get('since', [])
    stuck_runs = prov.get('stuck_runs')
    too_fine = prov.get('too_fine')
    if not isinstance(since_raw, list) or not all(isinstance(p, str) for p in since_raw):
        return 'fingerprint provenance has invalid "since" list'
    fp_mod = _load_fingerprint_module()
    if stuck_runs is None:
        stuck_runs = fp_mod.DEFAULT_STUCK_RUNS
    if too_fine is None:
        too_fine = fp_mod.DEFAULT_TOO_FINE_LIMIT
    if not _is_int(stuck_runs) or not _is_int(too_fine):
        return 'fingerprint provenance has invalid stuck_runs or too_fine'
    try:
        raw_bytes = joined_path.read_bytes()
        prov_bytes = join_meta_path.read_bytes()
        history = fp_mod.load_history(since_raw) if since_raw else []
        records = fp_mod.parse_jsonl(raw_bytes.decode('utf-8').split('\n'))
        recomputed = fp_mod.summarize(
            records,
            history=history,
            stuck_runs=stuck_runs,
            too_fine_limit=too_fine,
        )
    except Exception as exc:
        return f'cannot rerun fingerprint.py on {joined_path.name}: {exc}'

    recomputed['provenance'] = {
        'input_sha': hashlib.sha256(raw_bytes).hexdigest(),
        'join_meta_sha': hashlib.sha256(prov_bytes).hexdigest(),
        'since': [str(Path(p).resolve()) for p in since_raw],
        'stuck_runs': stuck_runs,
        'too_fine': too_fine,
    }
    if recomputed != fp_data:
        return f'fingerprint.json does not match a fresh fingerprint.py run on {joined_path.name} (edited or stale)'
    return None


def audit_run(
    *,
    contract_path: Path,
    stamp_path: Path,
    old_path: Path,
    new_path: Path,
    joined_path: Path,
    fingerprint_path: Path,
    groups_path: Path,
    main_paths: dict[str, Path] | None = None,
    no_recheck: bool = False,
    sweep_label: str | None = None,
    _verify_cache: dict[tuple[str, str], tuple[str, str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    checks: list[dict[str, str]] = []
    unaudited: list[dict[str, Any]] = []
    label = sweep_label or old_path.parent.name or 'run'
    saw_isolated = False
    verify_cache = _verify_cache if _verify_cache is not None else {}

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
            add('verify_stamp', 'PASS', f'pass for contract {c_sha[:12] if c_sha else "?"} ({stamp_data.get("inputs_count", "?")} inputs)')

    # 2b. Rerun verify.py to prove the stamp was not hand-written
    old_file_sha = sha256_file(old_path) if old_path.is_file() else None
    recheck_status, recheck_detail, rerun_info = _recheck_verify(
        contract_path, stamp_data, stamp_sha, no_recheck=no_recheck, cache=verify_cache, old_sha=old_file_sha,
    )
    add('verify_recheck', recheck_status, recheck_detail)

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
        is_isolated = side == 'new' and m_data.get('isolated') is True
        saw_isolated = saw_isolated or is_isolated
        entry_err = None if is_isolated else _check_entry_check(m_data, side)
        is_cmd_verify = isinstance((stamp_data or {}).get('cmd'), str) and bool((stamp_data or {}).get('cmd', '').strip())
        if side == 'old':
            stamp_cwd = (stamp_data or {}).get('cmd_cwd')
            stamp_paths = (stamp_data or {}).get('paths') or []
            if not is_cmd_verify and stamp_paths and isinstance(stamp_paths[0], str):
                cov_base_dir: Path | None = Path(stamp_paths[0])
            elif isinstance(stamp_cwd, str) and stamp_cwd:
                cov_base_dir = Path(stamp_cwd)
            else:
                cov_base_dir = None
            cov_err, cov_note, cov_unaudited = _check_coverage(
                m_data,
                is_cmd_verify=is_cmd_verify,
                cov_base_dir=cov_base_dir,
                rerun_tool=rerun_info.get('clean_tool'),
                rerun_coverage=rerun_info.get('clean_coverage'),
                no_recheck=no_recheck,
            )
        else:
            cov_err, cov_note, cov_unaudited = None, '', None
        if m_data.get('unverified') is True:
            add(check_name, 'FAIL', f'{side} capture ran with --unverified')
        elif c_sha is not None and m_data.get('contract_sha') != c_sha:
            add(check_name, 'FAIL', f'{side} contract_sha {str(m_data.get("contract_sha"))[:12]} != contract {c_sha[:12]}')
        elif stamp_sha is not None and m_data.get('verify_stamp_sha') is not None and m_data.get('verify_stamp_sha') != stamp_sha:
            add(check_name, 'FAIL', f'{side} verify_stamp_sha does not match current verify stamp')
        elif not isinstance(m_data.get('output_sha'), str) or m_data.get('output_sha') != cap_shas[side]:
            add(check_name, 'FAIL', f'{side} capture bytes do not match sidecar output_sha (file swapped or edited)')
        elif entry_err is not None:
            add(check_name, 'FAIL', entry_err)
        elif cov_err is not None:
            add(check_name, 'FAIL', cov_err)
        else:
            iso_note = ' (isolated-stage sweep)' if is_isolated else ''
            add(
                check_name,
                'PASS',
                f'tool={m_data.get("tool")} records={m_data.get("records")} contract={str(m_data.get("contract_sha"))[:12]}{cov_note}{iso_note}',
            )
            if side == 'old' and cov_unaudited is not None:
                unaudited.append({
                    'tool': cov_unaudited['tool'],
                    'sweeps': [label],
                    'reason': cov_unaudited['reason'],
                })
                if cov_unaudited['reason'] == 'reported_by_cmd':
                    add(
                        'old_coverage',
                        'NOTE',
                        f'old-side coverage reported by the command, not independently measured ({cov_unaudited["tool"]} on {label}); read cmd/cmd_cwd in checkpoints.json.verified.json',
                    )
                else:
                    add(
                        'old_coverage',
                        'NOTE',
                        f'old-side coverage not recorded ({cov_unaudited["tool"]} on {label}); measure and report it in the hand-back',
                    )

    # Validate input_sha format (all or none, each 64-hex or null, only with depth) and markers on both captures.
    for cap_p in (old_path, new_path):
        if not cap_p.is_file():
            continue
        try:
            _, in_sha_err = _input_sha_state(cap_p)
            mk_err = _marker_problem(cap_p)
        except _MalformedFile as exc:
            in_sha_err, mk_err = str(exc), None
        if in_sha_err:
            add('input_sha', 'FAIL', in_sha_err)
            break
        if mk_err:
            add('isolated', 'FAIL', mk_err)
            break

    # An isolated-stage sweep has no entry check of its own (its stages get the old side's input), so it
    # only passes next to a normal sweep that does: --main points at that run, which must pass in full,
    # without being isolated itself, on the same contract and inputs.
    already_failed_marker = any(c['name'] == 'isolated' and c['status'] == 'FAIL' for c in checks)
    if not already_failed_marker and saw_isolated:
        try:
            glue_err, glue_unchecked = _isolated_glue_problem(old_path, new_path)
        except _MalformedFile as exc:
            glue_err, glue_unchecked = str(exc), False
        if glue_err:
            add('isolated', 'FAIL', glue_err)
        elif main_paths is None:
            add('isolated', 'FAIL', 'isolated-stage sweep: pass --main DIR, the normal sweep of the same inputs, so its entry check is audited')
        else:
            main_result = audit_run(
                **main_paths,
                no_recheck=no_recheck,
                sweep_label=main_paths['old_path'].parent.name or 'run',
                _verify_cache=verify_cache,
            )
            unaudited.extend(main_result.get('coverage_unaudited', []))
            main_new, _ = _read_json(meta_path(main_paths['new_path']))
            new_meta = cap_metas.get('new') or {}
            if not main_result['ok']:
                add('isolated', 'FAIL', f'--main run fails its own audit ({main_paths["new_path"].parent})')
            elif not main_new or main_new.get('isolated') is True:
                add('isolated', 'FAIL', '--main run is itself an isolated sweep')
            elif main_new.get('contract_sha') != new_meta.get('contract_sha') or main_new.get('inputs_sha') != new_meta.get('inputs_sha'):
                add('isolated', 'FAIL', '--main run used a different contract or inputs')
            elif new_meta.get('isolated_from_sha') != cap_shas['old']:  # every recorder can record it, so every one must
                add('isolated', 'FAIL', f'isolated_from_sha is missing or does not match {old_path.name}: the stages were fed from a different old capture')
            else:
                add('isolated', 'PASS', f'normal sweep at {main_paths["new_path"].parent} passes, with its entry check, on the same contract and inputs')
            if glue_unchecked:
                add('glue_check', 'NOTE', 'old capture has no input_sha, so glue between stages was not checked; unisolated stages must still be compared on the same input in run/ or directed/')
    elif not already_failed_marker and main_paths is not None:
        add('isolated', 'FAIL', '--main passed, but new capture sidecar does not have isolated: true')

    # 5. Capture inputs must match each other AND the verify stamp's inputs_sha
    old_in = cap_metas['old'].get('inputs_sha') if cap_metas['old'] else None
    new_in = cap_metas['new'].get('inputs_sha') if cap_metas['new'] else None
    verify_in = stamp_data.get('inputs_sha') if stamp_data else None
    if not old_in or not new_in:
        add('capture_inputs', 'FAIL', 'both old and new capture sidecars must record inputs_sha')
    elif old_in != new_in:
        add('capture_inputs', 'FAIL', f'old inputs_sha ({old_in[:12]}) != new inputs_sha ({new_in[:12]})')
    elif not verify_in:
        add('capture_inputs', 'FAIL', 'verify stamp missing inputs_sha')
    elif old_in != verify_in:
        add('capture_inputs', 'FAIL', f'capture inputs ({old_in[:12]}) differ from verify inputs ({verify_in[:12]}); run verify.py on the corpus you capture')
    else:
        add('capture_inputs', 'PASS', f'capture inputs match verify inputs ({old_in[:12]})')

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
            elif saw_isolated and j_data.get('split_stages') is not True:
                add('join', 'FAIL', 'isolated-stage sweep joined without --split-stages; later bugs still hide behind earlier ones')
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
        elif joined_sha is not None and join_meta_sha is not None:
            recheck_err = _recheck_fingerprint(joined_path, join_meta_path, fp_data)
            if recheck_err is not None:
                add('fingerprint', 'FAIL', recheck_err)
            else:
                add('fingerprint', 'PASS', f'provenance and rerun match {joined_path.name} ({joined_sha[:12]})')
        else:
            add('fingerprint', 'FAIL', f'cannot verify fingerprint.json without {joined_path.name} and {join_meta_path.name}')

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
        fp_group_counts = {
            g['key']: g.get('count', len(g.get('ids', [])))
            for g in fp_data.get('groups', [])
            if isinstance(g, dict) and isinstance(g.get('key'), str)
        }
        fp_keys = set(fp_group_counts)
        groups_list = grp_data.get('groups')
        standalone_group_ids: list[tuple[set[str], set[str]]] = []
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
                ekeys = entry.get('keys', [])
                eids = entry.get('ids', [])
                keys_ok = isinstance(ekeys, list) and all(isinstance(k, str) for k in ekeys)
                ids_ok = isinstance(eids, list) and all(isinstance(i, str) for i in eids)
                if not keys_ok or not ids_ok or (not ekeys and not eids):
                    bad_entries.append(f'groups[{idx}] needs non-empty "keys" or "ids" list of strings')
                else:
                    for k in ekeys:
                        seen_keys[k] += 1
                    if eids:
                        standalone_group_ids.append((set(ekeys), set(eids)))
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
                    if decision == 'accept':
                        checked_inputs = dec.get('checked_inputs')
                        unexplained = dec.get('unexplained_ids')
                        expected_count = sum(fp_group_counts.get(k, 0) for k in dkeys)
                        if not _is_int(checked_inputs):
                            bad_decs.append(f'warnings[{idx}] accepted decision missing integer checked_inputs')
                            continue
                        if checked_inputs < expected_count:
                            bad_decs.append(
                                f'warnings[{idx}] checked_inputs ({checked_inputs}) < affected inputs ({expected_count})'
                            )
                            continue
                        if not isinstance(unexplained, list) or not all(isinstance(u, str) for u in unexplained):
                            bad_decs.append(f'warnings[{idx}] accepted decision needs unexplained_ids list of strings')
                            continue
                        if unexplained:
                            merged_set = set(dkeys)
                            covered_unexplained = set()
                            for gkeys, gids in standalone_group_ids:
                                if not (gkeys & merged_set):
                                    covered_unexplained |= gids
                            missing_u = sorted(set(unexplained) - covered_unexplained)
                            if missing_u:
                                bad_decs.append(
                                    f'warnings[{idx}] unexplained_ids not in their own group: {", ".join(missing_u[:3])}'
                                )
                                continue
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
    return {'ok': ok, 'checks': checks, 'coverage_unaudited': _merge_unaudited(unaudited)}


def _dir_paths(run_dir: Path) -> dict[str, Path]:
    contract_p = run_dir / 'checkpoints.json'
    return {
        'contract_path': contract_p,
        'stamp_path': verify_stamp_path(contract_p),
        'old_path': run_dir / 'old.jsonl',
        'new_path': run_dir / 'new.jsonl',
        'joined_path': run_dir / 'sweep.jsonl',
        'fingerprint_path': run_dir / 'fingerprint.json',
        'groups_path': run_dir / 'groups.json',
    }


def _first_failure(res: dict[str, Any]) -> str:
    for c in res.get('checks', []):
        if c['status'] == 'FAIL':
            return f'{c["name"]}: {c["detail"]}'
    return 'audit failed'


class _MalformedFile(Exception):
    """A capture or sweep line that is not JSON; reported as a failed check, never a traceback."""


def _jsonl(path: Path) -> list[dict[str, Any]]:
    """The records of a JSONL file (split on LF only), or _MalformedFile naming the folder, file and line."""
    if not path.is_file():
        return []
    out = []
    for n, raw in enumerate(path.read_bytes().split(b'\n'), 1):
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            rec = None
        if not isinstance(rec, dict):
            raise _MalformedFile(f'{path.parent.name}/{path.name} line {n} is not valid JSON (the file may be cut '
                                 'short); rebuild it with the tool that wrote it')
        out.append(rec)
    return out


def _unisolated_later_stages(new_path: Path) -> set[str]:
    """Stages after the first (by recorded name, so s2#2 is its own stage) that an isolated capture did not feed:
    derived strictly from the hash-checked JSONL. Every isolated occurrence must carry explicit `isolated: true`;
    both `isolated: false` and absent markers count as unisolated. The first event is normally never fed, so it is
    skipped, but a marker ("feeding changed control flow") is not: its whole input was discarded."""
    out: set[str] = set()
    for rec in _jsonl(new_path):
        for i, cp in enumerate(rec.get('checkpoints') or []):
            if i == 0 and not is_marker(cp):
                continue
            if cp.get('isolated') is not True:
                out.add(str(cp.get('name')))
    return out

def _unisolated_summary_from_jsonl(new_path: Path, contract_names: Any = ()) -> list[tuple[str, str]]:
    """Derive [(base_stage_name, reason)] for every checkpoint occurrence not marked `isolated: true` in the JSONL."""
    reasons: dict[str, str] = {}
    for rec in _jsonl(new_path):
        for cp in rec.get('checkpoints') or []:
            if cp.get('isolated') is not True:
                base = stage_base(str(cp.get('name', '')), contract_names)
                if base and base not in reasons:
                    reason = cp.get('isolated_reason')
                    reasons[base] = str(reason) if isinstance(reason, str) and reason.strip() else 'not marked isolated'
    return sorted(reasons.items())

def _first_nested_event(run_dir: Path) -> tuple[str, Any, str] | None:
    """(file, input id, what happened) for the first input in run/old.jsonl or run/new.jsonl where a checkpointed
    call ran inside another: an event with depth above 0, or a record marked "nested": true (nesting after an error
    stopped recording). run/ is never fed, so this is how the code really calls its stages."""
    for fname in ('old.jsonl', 'new.jsonl'):
        for rec in _jsonl(run_dir / fname):
            for cp in rec.get('checkpoints') or []:
                depth = cp.get('depth')
                if isinstance(depth, int) and not isinstance(depth, bool) and depth > 0:
                    return fname, rec.get('id'), f'stage {str(cp.get("name"))!r} ran inside another checkpointed call (depth {depth})'
            if rec.get('nested') is True:
                return fname, rec.get('id'), ('a stage ran inside another checkpointed call after an earlier error '
                                              'stopped recording ("nested": true)')
    return None


def _old_depth_state(run_dir: Path) -> str:
    """Whether run/old.jsonl records depth: "all" (capture_py.py writes it on every event), "none" (another
    recorder, so no isolated sweep can be fed from it), or "mixed", which is malformed."""
    has = [('depth' in cp) for rec in _jsonl(run_dir / 'old.jsonl') for cp in rec.get('checkpoints') or []
           if isinstance(cp, dict) and not is_marker(cp)]
    if has and not any(has):
        return 'none'
    return 'all' if all(has) else 'mixed'


def _input_sha_state(path: Path) -> tuple[str, str | None]:
    """Whether a capture records input_sha: ('all', None), ('none', None), ('mixed', err), or ('invalid', err)."""
    has: list[bool] = []
    for rec in _jsonl(path):
        for cp in rec.get('checkpoints') or []:
            if not isinstance(cp, dict) or is_marker(cp):
                continue
            present = 'input_sha' in cp
            has.append(present)
            if present and 'depth' not in cp:
                return (
                    'invalid',
                    f'{path.parent.name}/{path.name}: input {rec.get("id")!r} stage {str(cp.get("name"))!r} has '
                    'input_sha without depth (input_sha is only allowed with depth)',
                )
            if present and not is_valid_input_sha(cp.get('input_sha')):
                return (
                    'invalid',
                    f'{path.parent.name}/{path.name}: input {rec.get("id")!r} stage {str(cp.get("name"))!r} has invalid '
                    f'input_sha {cp.get("input_sha")!r} (must be 64 lowercase hex characters or null)',
                )
    if not has:
        return 'none', None
    if any(has) and not all(has):
        return (
            'mixed',
            f'some events in {path.parent.name}/{path.name} have "input_sha" and some do not, so it is malformed: '
            'write input_sha on every event or on none. Capture again with the current recorder',
        )
    return ('all', None) if all(has) else ('none', None)


def _isolated_glue_problem(old_path: Path, new_path: Path) -> tuple[str | None, bool]:
    """Recompute the old-side glue condition for every isolated: true event in new_path.

    Returns (error_or_None, glue_not_checked_note).
    """
    state, err = _input_sha_state(old_path)
    if err:
        return err, False
    new_recs = _jsonl(new_path)
    if state == 'none':
        any_fed = any(
            isinstance(cp, dict) and cp.get('isolated') is True
            for rec in new_recs
            for cp in (rec.get('checkpoints') or [])
        )
        return None, any_fed
    old_by_id: dict[Any, list[dict[str, Any]]] = {
        rec.get('id'): [cp for cp in (rec.get('checkpoints') or []) if isinstance(cp, dict)]
        for rec in _jsonl(old_path)
    }
    for rec in new_recs:
        old_cps = old_by_id.get(rec.get('id'), [])
        for cp in rec.get('checkpoints') or []:
            if not isinstance(cp, dict) or cp.get('isolated') is not True:
                continue
            name = cp.get('name')
            pos = next((i for i, ocp in enumerate(old_cps) if ocp.get('name') == name), None)
            if pos is None or pos == 0:
                return (
                    f'input {rec.get("id")!r} stage {str(name)!r} is marked isolated: true, '
                    'but has no earlier old checkpoint to feed from',
                    False,
                )
            old_cp = old_cps[pos]
            prev_cp = old_cps[pos - 1]
            old_in_sha = old_cp.get('input_sha')
            prev_val_sha = sha256_bytes(canonical_json(prev_cp.get('value')).encode('utf-8'))
            if old_in_sha is None or old_in_sha != prev_val_sha:
                return (
                    f'input {rec.get("id")!r} stage {str(name)!r} is marked isolated: true, '
                    f'but old input_sha ({old_in_sha!r}) does not match previous stage value digest '
                    f'({prev_val_sha[:12]}...): glue between stages invalidates feeding. '
                    'Recapture isolated/ with the current capture_py.py, or leave this stage unisolated and compare '
                    'it on the same input in run/ or directed/',
                    False,
                )
    return None, False


def _marker_problem(new_path: Path) -> str | None:
    """A marker ("feeding changed control flow") stands for an old event whose input the isolated run could not
    trust, so it must not carry a value, a depth, or an input_sha."""
    for rec in _jsonl(new_path):
        for cp in rec.get('checkpoints') or []:
            if is_marker(cp) and (
                'value' in cp or 'depth' in cp or 'input_sha' in cp or cp.get('isolated') is not False
            ):
                return (f'input {rec.get("id")!r} stage {str(cp.get("name"))!r} is marked "feeding changed control flow" '
                        'but carries a value, a depth, an input_sha, or isolated: true. A marker only names a stage '
                        'whose input the isolated run could not trust, so it has no value, no depth, and no input_sha')
    return None

def _same_contract_problem(run_dir: Path, dir_dir: Path) -> str | None:
    """None when run/ and directed/ use the same contract (same contract hash); otherwise why not. Fails closed."""
    try:
        run_sha = contract_sha(run_dir / 'checkpoints.json')
        dir_sha = contract_sha(dir_dir / 'checkpoints.json')
    except (CheckpointsError, OSError) as exc:
        return f'cannot compare the contracts of run/ and directed/ ({exc}); directed/ must use run/checkpoints.json'
    if run_sha != dir_sha:
        return (f'directed/checkpoints.json is not the same contract as run/checkpoints.json (hash {dir_sha[:12]} vs '
                f'{run_sha[:12]}). With "isolation": "none", directed/ stands in for the isolated sweep, so it must '
                'check the same stages: copy run/checkpoints.json into directed/ and run verify.py and the captures again')
    return None


def _same_input_stages(run_dir: Path) -> set[str]:
    """Stages compared on the same input in a normal sweep. On each input of sweep.jsonl, in the old capture's return
    order, every stage up to and including the first one fingerprint.py counts as failing is credited (a later stage
    can hide its own bug behind it), using fingerprint.py's own pass/fail decision. A stage counts only when both
    old.jsonl and new.jsonl recorded a real event for it on that input: join.py fills a missing side with null, which
    can look equal, so a one-sided stage stops the run of credit like a failing one, without being credited."""
    out: set[str] = set()
    fp_mod = _load_fingerprint_module()

    def recorded(fname: str) -> dict[Any, set[str]]:
        return {rec.get('id'): {str(cp.get('name')) for cp in rec.get('checkpoints') or []
                                if isinstance(cp, dict) and not is_marker(cp)}
                for rec in _jsonl(run_dir / fname)}

    old_names, new_names = recorded('old.jsonl'), recorded('new.jsonl')
    for rec in _jsonl(run_dir / 'sweep.jsonl'):
        both = old_names.get(rec.get('id'), set()) & new_names.get(rec.get('id'), set())
        first_bad = fp_mod.first_failing_stage(rec)
        for stage in rec.get('stages') or []:
            name = str(stage.get('name'))
            if name not in both:
                break
            out.add(name)
            if name == first_bad:
                break
    return out

def _handback_isolation_and_directed(add: Any, run_dir: Path, iso_dir: Path, dir_dir: Path, *, run_in_sha: str | None,
                                     no_recheck: bool, verify_cache: dict, sub_results: dict, state: dict) -> None:
    """Hand-back steps 2 and 3: the isolated sweep (or why there is none) and the directed probes."""
    # 2. Isolated-stage sweep, unless there can be none. run/ is never fed, so its depths show whether any stage
    # runs inside another (feeding such a stage its previous stage's old value would not be its input), and an old
    # side without depth came from another recorder, which capture_py.py --isolated-from cannot feed from.
    try:
        run_contract: dict[str, Any] | None = load_contract(run_dir / 'checkpoints.json')
    except CheckpointsError:
        run_contract = None
    contract_names = {c['name'] for c in run_contract['checkpoints']} if run_contract else set()
    isolation_none = bool(run_contract) and run_contract.get('isolation') == 'none'
    depth_state = _old_depth_state(run_dir)
    old_meta, _ = _read_json(meta_path(run_dir / 'old.jsonl'))
    old_tool = old_meta.get('tool') if isinstance(old_meta, dict) else None
    stamp, _ = _read_json(verify_stamp_path(run_dir / 'checkpoints.json'))
    via_cmd = isinstance(stamp, dict) and bool(stamp.get('cmd'))
    # A depth-less old side earns "no isolated sweep" only from a builtin recorder run through --cmd. The tool name
    # is self-reported, so that grant is disclosed on the AUDIT PASS line and in --json.
    no_depth = depth_state == 'none' and via_cmd and old_tool in NO_DEPTH_RECORDERS
    nested = _first_nested_event(run_dir)
    field_fix = ('add "isolation": "none" to checkpoints.json in run/ and directed/ (this changes the contract hash, '
                 'so run verify.py and the captures again), leave out isolated/, and make sure directed/ compares every '
                 'stage')
    remove_field = ('Remove "isolation" from checkpoints.json in run/ and directed/ (this changes the contract hash, so '
                    'run verify.py and the captures again)')

    # The one decision on whether this hand-back has no isolated sweep. A grant is valid only as
    #   "nested":   the contract sets "isolation": "none" and run/ shows nesting, or
    #   "no_depth": the field is not set and run/old.jsonl has no depth from record.ts, record.swift or record.kt.
    # The NA check, the --json fields and the directed coverage rule all come from it; anything else gets no NA.
    grant: tuple[str, str | None, str] | None = None
    if depth_state == 'mixed':
        add('isolation', 'FAIL',
            'some events in run/old.jsonl have "depth" and some do not, so it is malformed: capture_py.py writes depth '
            'on every event, and another recorder writes it on every event or on none. Capture the old side again')
    elif depth_state == 'none' and not no_depth:
        add('isolation', 'FAIL',
            f'run/old.jsonl has no "depth", and its old side was recorded by {old_tool or "an unnamed recorder"!r}, '
            'which is not record.ts, record.swift or record.kt run through verify.py --cmd: this recorder must write '
            'depth (0 on a flat contract) on every event, so the hand-back can tell whether an isolated sweep can '
            'feed its stages. capture_py.py writes it; a custom recorder that writes it can run isolated/ through its '
            'own harness')
    elif isolation_none and nested is not None:
        grant = ('nested', None, 'checkpoints.json sets "isolation": "none" because its stages call each other')
    elif isolation_none and no_depth:
        add('isolation', 'FAIL',
            '"isolation": "none" is only for contracts whose stages call each other, but run/ does not show that: '
            f'run/old.jsonl has no "depth" (old side from {old_tool}) and run/new.jsonl shows no stage inside another. '
            f'{remove_field}. An old side from {old_tool} already has no isolated sweep, since its depth is missing, '
            'so the hand-back then only asks directed/ to compare every stage')
    elif isolation_none:
        markers = any(is_marker(cp) for rec in _jsonl(iso_dir / 'new.jsonl') for cp in rec.get('checkpoints') or [])
        if markers:
            add('isolation', 'FAIL',
                '"isolation": "none" is only for contracts whose stages call each other, and no stage in run/ ran '
                'inside another. isolated/new.jsonl has inputs marked "feeding changed control flow": feeding '
                'rerouted some inputs, not the code, so "isolation": "none" is not the fix. Remove it from '
                'checkpoints.json in run/ and directed/ (this changes the contract hash, so run verify.py and the '
                'captures again), and compare the marked stages on the same input in run/ or directed/')
        else:
            add('isolation', 'FAIL',
                '"isolation": "none" is only for contracts whose stages call each other, but no stage in run/ ran '
                'inside another (every depth in run/old.jsonl and run/new.jsonl is 0), so this contract is flat. '
                f'{remove_field} and run the isolated sweep in isolated/')
    elif no_depth:
        grant = ('no_depth', old_tool, f'run/old.jsonl has no "depth" (old side from {old_tool}), so no isolated '
                                       'sweep can be fed from it')
    elif nested is not None:
        fname, rec_id, what = nested
        add('isolation', 'FAIL',
            f'stages in this contract call each other: in run/{fname}, input {rec_id!r}, {what}. An isolated sweep '
            f'cannot feed stages like that, so {field_fix}')

    no_isolated_sweep = grant is not None
    why_none = grant[2] if grant else ''
    if grant:
        state['na'] = (grant[0], grant[1], f'old side from {old_tool} writes no depth' if grant[0] == 'no_depth' else None)
        if iso_dir.exists():
            add('isolated', 'FAIL', f'{why_none}, so this hand-back has no isolated sweep: remove isolated/ ({iso_dir})')
        else:
            add('isolated', 'NA', f'not applicable: {why_none}, so directed/ must compare every stage instead')
    elif isolation_none:
        # The field is set but is not a valid grant: whether isolated/ is needed depends on the fix above.
        add('isolated', 'FAIL', 'not checked until the "isolation" failure above is fixed')
    elif not iso_dir.is_dir():
        add('isolated', 'FAIL', f'missing required isolated folder {iso_dir}')
    else:
        iso_res = audit_run(
            **_dir_paths(iso_dir),
            main_paths=_dir_paths(run_dir),
            no_recheck=no_recheck,
            sweep_label='isolated',
            _verify_cache=verify_cache,
        )
        sub_results['isolated'] = iso_res
        if not iso_res['ok']:
            add('isolated', 'FAIL', _first_failure(iso_res))
        else:
            add('isolated', 'PASS', f'isolated sweep at {iso_dir} passed against {run_dir}')
            for c in iso_res.get('checks', []):
                if c.get('name') == 'glue_check' and c.get('status') == 'NOTE':
                    add('glue_check', 'NOTE', c['detail'])
        # A stage the isolated sweep could not feed keeps only the comparisons where every earlier stage
        # already agreed, so its own bug can hide behind an earlier one. Which stages ran unisolated comes
        # from the capture itself (hash-chained), and each must be compared on the same input somewhere audited.
        unisolated = _unisolated_later_stages(iso_dir / 'new.jsonl')
        compared = _same_input_stages(run_dir) | _same_input_stages(dir_dir)
        missing = sorted(n for n in unisolated if n not in compared)
        skipped = _unisolated_summary_from_jsonl(iso_dir / 'new.jsonl', contract_names)
        if missing:
            add('not_isolated', 'FAIL', f'later stages ran unisolated and were never compared on the same input in run/ or directed/: '
                f'{", ".join(missing)}; fix the earlier stage that differs, or add a directed probe where the earlier stages agree')
        elif skipped:
            add('not_isolated', 'NOTE', '; '.join(f'{name} ({reason})' for name, reason in skipped))

    # 3. Directed probes: ROOT/directed (normal audit + distinct inputs from run/)
    if not dir_dir.is_dir():
        add('directed', 'FAIL', f'missing required directed folder {dir_dir}')
        return
    dir_res = audit_run(
        **_dir_paths(dir_dir),
        no_recheck=no_recheck,
        sweep_label='directed',
        _verify_cache=verify_cache,
    )
    sub_results['directed'] = dir_res
    dir_old_meta, _ = _read_json(meta_path(dir_dir / 'old.jsonl'))
    dir_in_sha = dir_old_meta.get('inputs_sha') if dir_old_meta else None
    if not dir_res['ok']:
        add('directed', 'FAIL', _first_failure(dir_res))
    elif run_in_sha and dir_in_sha and dir_in_sha == run_in_sha:
        add('directed', 'FAIL', f'directed inputs ({dir_in_sha[:12]}) match run inputs; directed/ must use distinct probe inputs')
    elif no_isolated_sweep and (contract_problem := _same_contract_problem(run_dir, dir_dir)):
        add('directed', 'FAIL', contract_problem)
    elif no_isolated_sweep and (unreached := sorted(
            contract_names - {stage_base(n, contract_names) for n in _same_input_stages(dir_dir)})):
        add('directed', 'FAIL',
            f'{why_none}, so directed/ stands in for the isolated sweep and must compare every stage. Each directed '
            "input counts for its stages, in the old capture's return order (the order in which stages finish, so "
            'inner stages come before the outer stage that calls them), up to and including the first stage fingerprint.py counts as failing, and only '
            'where both sides recorded the stage; a later stage could hide its own bug behind that one, so an outer '
            'stage counts only on inputs where every inner stage agrees. These stages were never counted: '
            f'{", ".join(unreached)}. Each group key in directed/fingerprint.json starts with an input\'s first '
            'failing stage: add directed inputs where the stages before the missing ones agree, or fix that first '
            'difference')
    else:
        add('directed', 'PASS', f'directed sweep at {dir_dir} passed with distinct inputs'
            + (', comparing every stage on some input where the stages before it agree' if no_isolated_sweep else ''))


def audit_handback(
    root: Path,
    *,
    no_recheck: bool = False,
) -> dict[str, Any]:
    """Audit a complete hand-back work folder containing run/, isolated/, and directed/."""
    checks: list[dict[str, str]] = []
    sub_results: dict[str, Any] = {}
    verify_cache: dict[tuple[str, str], tuple[str, str, dict[str, Any]]] = {}

    def add(name: str, status: str, detail: str) -> None:
        checks.append({'name': name, 'status': status, 'detail': detail})

    run_dir = root / 'run'
    iso_dir = root / 'isolated'
    dir_dir = root / 'directed'
    state: dict[str, Any] = {}

    # 1. Normal sweep: ROOT/run
    run_in_sha: str | None = None
    if not run_dir.is_dir():
        add('run', 'FAIL', f'missing required run folder {run_dir}')
    else:
        run_res = audit_run(
            **_dir_paths(run_dir),
            no_recheck=no_recheck,
            sweep_label='run',
            _verify_cache=verify_cache,
        )
        sub_results['run'] = run_res
        run_old_meta, _ = _read_json(meta_path(run_dir / 'old.jsonl'))
        run_in_sha = run_old_meta.get('inputs_sha') if run_old_meta else None
        if not run_res['ok']:
            add('run', 'FAIL', _first_failure(run_res))
        else:
            add('run', 'PASS', f'normal sweep at {run_dir} passed')

    try:
        _handback_isolation_and_directed(
            add, run_dir, iso_dir, dir_dir, run_in_sha=run_in_sha, no_recheck=no_recheck,
            verify_cache=verify_cache, sub_results=sub_results, state=state)
    except _MalformedFile as exc:
        add('malformed', 'FAIL', str(exc))

    raw_unaudited: list[dict[str, Any]] = []
    for sweep_name in ('run', 'isolated', 'directed'):
        sub = sub_results.get(sweep_name)
        if isinstance(sub, dict):
            raw_unaudited.extend(sub.get('coverage_unaudited', []))
    agg_unaudited = _merge_unaudited(raw_unaudited)
    if agg_unaudited:
        parts = []
        for entry in agg_unaudited:
            sweeps_s = ', '.join(entry['sweeps'])
            if entry['reason'] == 'reported_by_cmd':
                parts.append(f'old-side coverage reported by the command, not independently measured: {entry["tool"]} on {sweeps_s}')
            else:
                parts.append(f'old-side coverage not recorded: {entry["tool"]} on {sweeps_s}; see the hand-back')
        add('old_coverage', 'NOTE', '; '.join(parts))

    ok = all(c['status'] != 'FAIL' for c in checks)
    result: dict[str, Any] = {'ok': ok, 'checks': checks, 'runs': sub_results, 'coverage_unaudited': agg_unaudited}
    if state.get('na'):
        reason, tool, text = state['na']
        result['isolated'] = 'NA'
        result['isolated_na_reason'] = reason
        result['isolated_na_tool'] = tool
        if text:
            result['isolated_na_detail'] = text
    return result


def format_report(result: dict[str, Any]) -> str:
    lines = [f'{c["status"]} {c["name"]}: {c["detail"]}' for c in result['checks']]
    unaudited = result.get('coverage_unaudited') or []
    # A depth-less old side from a builtin recorder is taken at its self-reported tool name, so it is disclosed.
    na_part = (f'isolation not applicable: {result["isolated_na_detail"]}'
               if result.get('isolated_na_reason') == 'no_depth' else None)
    if result['ok'] and (unaudited or na_part):
        parts = [na_part] if na_part else []
        for entry in unaudited:
            sweeps_s = ', '.join(entry['sweeps'])
            if entry['reason'] == 'reported_by_cmd':
                parts.append(f'old-side coverage reported by the command, not independently measured: {entry["tool"]} on {sweeps_s}')
            else:
                parts.append(f'old-side coverage not recorded: {entry["tool"]} on {sweeps_s}; see the hand-back')
        lines.append(f'AUDIT PASS ({"; ".join(parts)})')
    else:
        lines.append(f'AUDIT {"PASS" if result["ok"] else "FAIL"}')
    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Audit a checkpoints + fingerprint run from files on disk.')
    parser.add_argument('run_dir', nargs='?', help='Directory holding checkpoints.json, old.jsonl, new.jsonl, sweep.jsonl, fingerprint.json, groups.json')
    parser.add_argument('--handback', metavar='ROOT', help='Audit full work folder containing run/, isolated/, and directed/')
    parser.add_argument('--contract', help='Path to checkpoints.json')
    parser.add_argument('--stamp', help='Path to verify stamp (default: <contract>.verified.json)')
    parser.add_argument('--old', help='Path to old capture JSONL')
    parser.add_argument('--new', help='Path to new capture JSONL')
    parser.add_argument('--joined', help='Path to joined sweep JSONL')
    parser.add_argument('--fingerprint', help='Path to fingerprint --json output')
    parser.add_argument('--groups', help='Path to groups.json')
    parser.add_argument('--main', metavar='DIR', help='For an isolated-stage sweep: the normal sweep run dir of the same inputs')
    parser.add_argument('--no-recheck', action='store_true', dest='no_recheck',
                        help='Skip rerunning verify.py (marks verify_recheck as FAIL/SKIPPED)')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit JSON instead of lines')
    args = parser.parse_args(argv)

    if args.handback:
        result = audit_handback(Path(args.handback), no_recheck=args.no_recheck)
        if args.as_json:
            print(json.dumps(result, indent=2))
        else:
            print(format_report(result), end='')
        return 0 if result['ok'] else 1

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
        print('audit.py: pass --handback ROOT, RUN_DIR, or all of --contract, --old, --new, --joined, --fingerprint, --groups', file=sys.stderr)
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
        main_paths=None if not args.main else _dir_paths(Path(args.main)),
        no_recheck=args.no_recheck,
    )

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(format_report(result), end='')
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
