#!/usr/bin/env python3
"""Run the shared checkpoints conformance suite against one or more recorders.

Usage:
  python3 check_conformance.py [--recorder python|typescript|swift ...] [--cmd CMD]

With no --recorder or --cmd flags, runs python, typescript, and swift.
Any external recorder passed via --cmd receives:
  {contract} {inputs} {out} (and CHECKPOINTS_CONTRACT, CHECKPOINTS_INPUTS, CHECKPOINTS_OUT)
  plus optional --isolated-from {isolated_from} when testing isolated mode,
  and CHECKPOINTS_PERTURB when testing the perturbation hook.

Exit 0 if every recorder passes every check, 1 on any mismatch, 2 on usage/setup error.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any

HERE = Path(__file__).resolve().parent
CHECKPOINTS_DIR = HERE.parent
REPO_ROOT = CHECKPOINTS_DIR.parent.parent
sys.path.insert(0, str(CHECKPOINTS_DIR))
common = importlib.import_module('common')


def _cache_dir(subdir: str) -> Path:
    """Resolve build directory under the configured b-stack cache folder (never internal drive if configured)."""
    paths_dir = REPO_ROOT / 'starters/ios/template/scripts'
    if paths_dir.is_dir():
        sys.path.insert(0, str(paths_dir))
        try:
            import paths as bstack_paths
            root = bstack_paths.cache_root()
        finally:
            sys.path.remove(str(paths_dir))
        if root is not None:
            out = root / subdir
            out.mkdir(parents=True, exist_ok=True)
            return out
    out = Path(tempfile.mkdtemp(prefix=f'{subdir}-'))
    return out


def _pinned_node() -> str:
    tools_py = REPO_ROOT / 'starters/typescript/template/scripts/tools.py'
    proc = subprocess.run([sys.executable, str(tools_py), 'node'], capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f'pinned Node.js unavailable: {proc.stderr.strip()[-400:]}')
    return proc.stdout.strip().splitlines()[-1]


def _compile_swift_driver() -> Path:
    build_dir = _cache_dir('checkpoints-conformance-swift')
    mod_cache = build_dir / 'module-cache'
    mod_cache.mkdir(parents=True, exist_ok=True)
    record_src = CHECKPOINTS_DIR / 'record.swift'
    driver_src = HERE / 'driver_swift.swift'
    key = hashlib.sha256(record_src.read_bytes() + driver_src.read_bytes()).hexdigest()[:16]
    binary = build_dir / f'conformance-swift-{key}'
    if binary.is_file():
        return binary
    proc = subprocess.run(
        [
            'swiftc',
            '-module-cache-path', str(mod_cache),
            str(record_src),
            str(driver_src),
            '-o', str(binary),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f'swiftc failed ({proc.returncode}):\n{proc.stderr}')
    return binary


def _compile_kotlin_driver() -> tuple[str, Path]:
    kotlin_tools = importlib.import_module('kotlin_tools')
    build_dir = _cache_dir('checkpoints-conformance-kotlin')
    record_src = CHECKPOINTS_DIR / 'record.kt'
    driver_src = HERE / 'driver_kotlin.kt'
    key = hashlib.sha256(record_src.read_bytes() + driver_src.read_bytes()).hexdigest()[:16]
    jar = build_dir / f'conformance-kotlin-{key}.jar'
    kotlin_tools.compile_kotlin([record_src, driver_src], jar)
    return str(kotlin_tools.java_bin()), jar


def _run_recorder(
    cmd: list[str] | str,
    *,
    shell: bool,
    contract_path: Path,
    inputs_path: Path,
    out_path: Path,
    perturb: str | None = None,
    isolated_from: Path | None = None,
) -> None:
    env = dict(os.environ)
    env['CHECKPOINTS_CONTRACT'] = str(contract_path)
    env['CHECKPOINTS_INPUTS'] = str(inputs_path)
    env['CHECKPOINTS_OUT'] = str(out_path)
    if perturb is None:
        env.pop('CHECKPOINTS_PERTURB', None)
    else:
        env['CHECKPOINTS_PERTURB'] = perturb

    if shell:
        assert isinstance(cmd, str)
        full_cmd = (
            cmd
            .replace('{contract}', shlex.quote(str(contract_path)))
            .replace('{inputs}', shlex.quote(str(inputs_path)))
            .replace('{out}', shlex.quote(str(out_path)))
        )
        if isolated_from is not None:
            full_cmd = f'{full_cmd} --isolated-from {shlex.quote(str(isolated_from))}'
        proc = subprocess.run(full_cmd, shell=True, env=env, capture_output=True, text=True)
    else:
        assert isinstance(cmd, list)
        args = [*cmd]
        if isolated_from is not None:
            args.extend(['--isolated-from', str(isolated_from)])
        proc = subprocess.run(args, env=env, capture_output=True, text=True)

    if proc.returncode != 0:
        raise RuntimeError(f'recorder failed ({proc.returncode}):\nstdout: {proc.stdout}\nstderr: {proc.stderr}')


def _without_input_sha(text: str, label: str, errors: list[str]) -> str:
    """Drop the optional per-event `input_sha` (FORMAT.md section 2) so captures compare with the shared fixtures;
    a present `input_sha` must still be a 64-character lowercase hex digest."""
    out = []
    for line in text.splitlines():
        rec = json.loads(line)
        for cp in rec.get('checkpoints') or []:
            sha = cp.pop('input_sha', None)
            if sha is not None and not (isinstance(sha, str) and re.fullmatch(r'[0-9a-f]{64}', sha)):
                errors.append(f'{label}: input_sha on {cp.get("name")!r} is not a sha256 hex digest: {sha!r}')
        out.append(common.canonical_json(rec))
    return ''.join(f'{line}\n' for line in out)


def check_one_recorder(
    label: str,
    runner: Any,
    fixtures: dict[str, Any],
) -> list[str]:
    errors: list[str] = []
    tmp = Path(tempfile.mkdtemp(prefix=f'cp-conf-{label}-')).resolve()
    try:
        contract_path = tmp / 'checkpoints.json'
        inputs_path = tmp / 'inputs.jsonl'
        contract_path.write_text(common.canonical_json(fixtures['contract']) + '\n', encoding='utf-8')
        inputs_path.write_text(
            ''.join(common.canonical_json(r) + '\n' for r in fixtures['inputs']),
            encoding='utf-8',
        )
        c_sha = common.contract_sha(contract_path)
        in_sha = common.sha256_file(inputs_path)

        stamp = dict(fixtures['verify_stamp'])
        stamp['contract_sha'] = c_sha
        stamp['inputs_sha'] = in_sha
        stamp_path = common.verify_stamp_path(contract_path)
        stamp_path.write_text(json.dumps(stamp, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        stamp_sha = common.sha256_file(stamp_path)

        expected_bytes = ('\n'.join(fixtures['expected_jsonl']) + '\n').encode('utf-8')

        # 1. Normal capture: exact byte-for-byte JSONL + sidecar fields
        out_path = tmp / 'capture.jsonl'
        runner(contract_path, inputs_path, out_path, perturb=None, isolated_from=None)
        if not out_path.is_file():
            return [f'{label}: did not write {out_path}']
        actual_bytes = out_path.read_bytes()
        compared_bytes = _without_input_sha(actual_bytes.decode('utf-8'), label, errors).encode('utf-8')
        if compared_bytes != expected_bytes:
            exp_lines = expected_bytes.decode('utf-8').splitlines()
            act_lines = compared_bytes.decode('utf-8').splitlines()
            for idx, (e, a) in enumerate(zip(exp_lines, act_lines)):
                if e != a:
                    errors.append(f'{label}: normal capture line {idx + 1} mismatch:\n  expected: {e}\n  actual:   {a}')
                    break
            else:
                errors.append(f'{label}: normal capture byte mismatch (len expected={len(expected_bytes)}, actual={len(compared_bytes)})')

        meta_file = common.meta_path(out_path)
        if not meta_file.is_file():
            errors.append(f'{label}: missing sidecar {meta_file}')
        else:
            meta = json.loads(meta_file.read_text(encoding='utf-8'))
            expected_out_sha = common.sha256_bytes(actual_bytes)
            if not isinstance(meta.get('tool'), str) or not meta['tool'].strip():
                errors.append(f'{label}: meta.tool must be a non-empty string, got {meta.get("tool")!r}')
            if meta.get('contract_sha') != c_sha:
                errors.append(f'{label}: meta.contract_sha {meta.get("contract_sha")!r} != {c_sha!r}')
            if meta.get('inputs_sha') != in_sha:
                errors.append(f'{label}: meta.inputs_sha {meta.get("inputs_sha")!r} != {in_sha!r}')
            if meta.get('output_sha') != expected_out_sha:
                errors.append(f'{label}: meta.output_sha {meta.get("output_sha")!r} != {expected_out_sha!r}')
            if meta.get('verify_stamp_sha') != stamp_sha:
                errors.append(f'{label}: meta.verify_stamp_sha {meta.get("verify_stamp_sha")!r} != {stamp_sha!r}')
            if meta.get('records') != len(fixtures['inputs']):
                errors.append(f'{label}: meta.records {meta.get("records")!r} != {len(fixtures["inputs"])}')
            if meta.get('entry_check') != {'checked': len(fixtures['inputs']), 'disagreements': []}:
                errors.append(f'{label}: meta.entry_check {meta.get("entry_check")!r} != expected')

        # 2. Perturbation hook cases (CHECKPOINTS_PERTURB)
        for pcase in fixtures['perturb_cases']:
            spec = pcase['spec']
            p_out = tmp / f'perturb-{spec.replace("#", "_")}.jsonl'
            runner(contract_path, inputs_path, p_out, perturb=spec, isolated_from=None)
            p_lines = _without_input_sha(p_out.read_text(encoding='utf-8'), label, errors).splitlines()
            exp_lines = fixtures['expected_jsonl']
            if len(p_lines) != len(exp_lines):
                errors.append(f'{label}: perturb {spec!r} wrote {len(p_lines)} lines, expected {len(exp_lines)}')
                continue
            for idx, (e_line, p_line) in enumerate(zip(exp_lines, p_lines)):
                e_rec = json.loads(e_line)
                p_rec = json.loads(p_line)
                if e_rec['id'] != pcase['target_id']:
                    if p_line != e_line:
                        errors.append(f'{label}: perturb {spec!r} changed unrelated record {e_rec["id"]}')
                    continue
                # Build exact expected perturbed record from clean record
                expected_cps = []
                for cp in e_rec['checkpoints']:
                    if cp['name'] == pcase['target_checkpoint']:
                        expected_cps.append({'error': cp['error'], 'name': cp['name'], 'value': pcase['expected_value']})
                    else:
                        expected_cps.append(cp)
                expected_p_line = common.canonical_json({'checkpoints': expected_cps, 'id': e_rec['id']})
                if p_line != expected_p_line:
                    errors.append(
                        f'{label}: perturb {spec!r} ({pcase["description"]}) mismatch:\n'
                        f'  expected: {expected_p_line}\n  actual:   {p_line}'
                    )
                if 'unchanged_checkpoint' in pcase:
                    by_name = {c['name']: c['value'] for c in p_rec['checkpoints']}
                    if by_name.get(pcase['unchanged_checkpoint']) != pcase['unchanged_value']:
                        errors.append(f'{label}: perturb {spec!r} unexpectedly altered {pcase["unchanged_checkpoint"]}')

        # 3. Isolated mode sidecar + per-checkpoint isolation marks check
        iso_out = tmp / 'isolated.jsonl'
        runner(contract_path, inputs_path, iso_out, perturb=None, isolated_from=out_path)
        iso_meta_file = common.meta_path(iso_out)
        if not iso_meta_file.is_file():
            errors.append(f'{label}: isolated run missing sidecar {iso_meta_file}')
        else:
            iso_meta = json.loads(iso_meta_file.read_text(encoding='utf-8'))
            if iso_meta.get('isolated') is not True:
                errors.append(f'{label}: isolated meta.isolated is {iso_meta.get("isolated")!r}, expected True')
            if iso_meta.get('isolated_from_sha') != common.sha256_file(out_path):
                errors.append(f'{label}: isolated meta.isolated_from_sha mismatch')
            if 'entry_check' in iso_meta:
                errors.append(f'{label}: isolated meta should omit entry_check, got {iso_meta["entry_check"]!r}')
        if iso_out.is_file():
            iso_recs = common.load_jsonl(iso_out)
            c1 = next((r for r in iso_recs if r['id'] == 'c-001'), None)
            if c1 is None:
                errors.append(f'{label}: isolated run missing c-001')
            else:
                cps = {c['name']: c for c in c1.get('checkpoints', [])}
                prim = cps.get('primitives', {})
                if prim.get('isolated') is not False or not isinstance(prim.get('isolated_reason'), str) or not prim['isolated_reason'].strip():
                    errors.append(f'{label}: isolated run primitives must record isolated=false and non-empty isolated_reason')
                if label != 'python' and cps.get('mid', {}).get('isolated') is not True:
                    errors.append(f'{label}: isolated run mid must record explicit isolated=true in JSONL')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Check checkpoint recorders against shared conformance fixtures.')
    parser.add_argument('--recorder', action='append', choices=['python', 'typescript', 'swift', 'kotlin'],
                        help='Built-in recorder to test (repeatable; default: all four)')
    parser.add_argument('--cmd', action='append', default=[],
                        help='External recorder command template using {contract} {inputs} {out}')
    args = parser.parse_args(argv)

    fixtures = json.loads((HERE / 'fixtures.json').read_text(encoding='utf-8'))
    recorders = args.recorder if args.recorder else ([] if args.cmd else ['python', 'typescript', 'swift', 'kotlin'])

    all_errors: list[str] = []

    for rec in recorders:
        if rec == 'python':
            def py_runner(c: Path, i: Path, o: Path, *, perturb: str | None, isolated_from: Path | None) -> None:
                cmd = [
                    sys.executable, str(CHECKPOINTS_DIR / 'capture_py.py'),
                    str(c), str(i), '--path', str(HERE), '-o', str(o),
                ]
                _run_recorder(cmd, shell=False, contract_path=c, inputs_path=i, out_path=o,
                              perturb=perturb, isolated_from=isolated_from)
            errs = check_one_recorder('python', py_runner, fixtures)
        elif rec == 'typescript':
            node = _pinned_node()
            def ts_runner(c: Path, i: Path, o: Path, *, perturb: str | None, isolated_from: Path | None) -> None:
                cmd = [node, str(HERE / 'driver_ts.ts'), str(c), str(i), str(o)]
                _run_recorder(cmd, shell=False, contract_path=c, inputs_path=i, out_path=o,
                              perturb=perturb, isolated_from=isolated_from)
            errs = check_one_recorder('typescript', ts_runner, fixtures)
        elif rec == 'swift':
            swift_bin = _compile_swift_driver()
            def swift_runner(c: Path, i: Path, o: Path, *, perturb: str | None, isolated_from: Path | None) -> None:
                cmd = [str(swift_bin), str(c), str(i), str(o)]
                _run_recorder(cmd, shell=False, contract_path=c, inputs_path=i, out_path=o,
                              perturb=perturb, isolated_from=isolated_from)
            errs = check_one_recorder('swift', swift_runner, fixtures)
        elif rec == 'kotlin':
            java_bin, kotlin_jar = _compile_kotlin_driver()
            def kotlin_runner(c: Path, i: Path, o: Path, *, perturb: str | None, isolated_from: Path | None) -> None:
                cmd = [java_bin, '-jar', str(kotlin_jar), str(c), str(i), str(o)]
                _run_recorder(cmd, shell=False, contract_path=c, inputs_path=i, out_path=o,
                              perturb=perturb, isolated_from=isolated_from)
            errs = check_one_recorder('kotlin', kotlin_runner, fixtures)
        else:
            errs = [f'unknown recorder {rec}']

        if errs:
            all_errors.extend(errs)
            print(f'FAIL {rec}: {len(errs)} error(s)')
            for e in errs:
                print(f'  {e}')
        else:
            print(f'PASS {rec}: exact JSONL, sidecar, {len(fixtures["perturb_cases"])} perturb cases, and isolated mode')

    for idx, cmd_tmpl in enumerate(args.cmd):
        label = f'cmd-{idx}'
        def ext_runner(c: Path, i: Path, o: Path, *, perturb: str | None, isolated_from: Path | None, _t: str = cmd_tmpl) -> None:
            _run_recorder(_t, shell=True, contract_path=c, inputs_path=i, out_path=o,
                          perturb=perturb, isolated_from=isolated_from)
        errs = check_one_recorder(label, ext_runner, fixtures)
        if errs:
            all_errors.extend(errs)
            print(f'FAIL {label}: {len(errs)} error(s)')
            for e in errs:
                print(f'  {e}')
        else:
            print(f'PASS {label}: exact JSONL, sidecar, {len(fixtures["perturb_cases"])} perturb cases, and isolated mode')

    return 1 if all_errors else 0


if __name__ == '__main__':
    sys.exit(main())
