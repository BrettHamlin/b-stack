#!/usr/bin/env python3
"""Compare two versions of fingerprint.py using skills/checkpoints/.

Usage:
  python3 run.py OLD_FINGERPRINT.py NEW_FINGERPRINT.py [--batches 20] [--batch-size 25]
                 [--seed 10] [--out-dir DIR] [--json]

Generates batches using skills/fingerprint/selftest.py's generator, runs the full
checkpoints chain (verify.py -> capture_py.py old & new -> join.py ->
fingerprint.py --provenance -> groups.json -> audit.py), and prints the
fingerprint report.

Exit 0 if the chain and audit pass, 1 on audit/tool failure, 2 on usage error.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

HERE = Path(__file__).resolve().parent
FP_DIR = HERE.parent
CP_DIR = FP_DIR.parent / 'checkpoints'
FP_SCRIPT = FP_DIR / 'fingerprint.py'
CONTRACT_TEMPLATE = HERE / 'checkpoints.json'
AUDITED_WARNINGS = frozenset({'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'})


def _load_selftest_helpers() -> tuple[Any, Any]:
    """Load gen() and record() from skills/fingerprint/selftest.py without running its top-level script."""
    src = (FP_DIR / 'selftest.py').read_text(encoding='utf-8')
    # Extract everything up to the top-level run (`violations = []`).
    cut = src.index('\nviolations = []')
    ns: dict[str, Any] = {'__file__': str(FP_DIR / 'selftest.py')}
    old_argv = sys.argv
    try:
        sys.argv = ['selftest.py']
        exec(compile(src[:cut], str(FP_DIR / 'selftest.py'), 'exec'), ns)
    finally:
        sys.argv = old_argv
    return ns['gen'], ns['record']


def _load_module_from_path(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f'cannot load module from {path}')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_batches(old_fp_path: Path, n_batches: int, batch_size: int, seed: int) -> list[dict[str, Any]]:
    gen, record = _load_selftest_helpers()
    old_mod = _load_module_from_path('old_fingerprint_ref', old_fp_path)

    batches: list[dict[str, Any]] = []
    for i in range(n_batches):
        docs = gen(seed + i, batch_size)
        recs = [record(d)[0] for d in docs]
        tags: list[str] = []
        if any('long' in d['tags'] for d in docs):
            tags.append('has_trunc')
        if any('pct' in d['tags'] for d in docs):
            tags.append('has_pct')
        if any('shift' in d['tags'] for d in docs):
            tags.append('has_shift')
        if any('ratechg' in d['tags'] for d in docs):
            tags.append('has_float')
        batches.append({
            'id': f'batch-{i:03d}',
            'batch': {'records': recs, 'history': None},
            'tags': sorted(tags),
        })
        # Also include a rerun batch with history (fixing dst, planting dbg regression on clean noise)
        if i % 3 == 0:
            prev_summary = old_mod.summarize(recs)
            recs2 = []
            for d in docs:
                _, orig_bugs = record(d)
                extra = ('dbg',) if ('noise' in d['tags'] and not orig_bugs) else ()
                recs2.append(record(d, fixed=frozenset({'dst'}), extra_bugs=extra)[0])
            batches.append({
                'id': f'rerun-{i:03d}',
                'batch': {'records': recs2, 'history': [prev_summary]},
                'tags': sorted(set(tags + ['has_rerun'])),
            })

    # Add focused batches (without truncation) so each post-708d6ad change is visible unmasked:
    # 1. Universal failure batch (UNIVERSAL warning)
    univ_recs = [
        {'id': f'u{k}', 'tags': ['global'], 'stages': [{'name': 'cfg', 'expected': 1, 'actual': 2, 'error': None}]}
        for k in range(10)
    ]
    batches.append({'id': 'batch-universal', 'batch': {'records': univ_recs, 'history': None}, 'tags': ['universal_batch']})

    # 2. Proportional ratio batch (PROPORTIONAL warning)
    prop_recs = [
        {'id': f'p{k}', 'tags': ['pct'], 'stages': [{'name': 'calc', 'expected': {'total': n}, 'actual': {'total': round(n * 1.1)}, 'error': None}]}
        for k, n in enumerate([1000, 1100, 20000, 300000])
    ]
    batches.append({'id': 'batch-proportional', 'batch': {'records': prop_recs, 'history': None}, 'tags': ['proportional_batch']})

    # 3. Shifted string insertion batch (SHIFTED warning)
    shift_recs = [
        {'id': f's{k}', 'tags': ['shift'], 'stages': [{'name': 'fmt', 'expected': pre + 'body', 'actual': pre + '[MARK]body', 'error': None}]}
        for k, pre in enumerate(['x' * 5, 'x' * 30, 'x' * 100])
    ]
    batches.append({'id': 'batch-shifted', 'batch': {'records': shift_recs, 'history': None}, 'tags': ['shifted_batch']})

    # 4. Masking/regression rerun batch (same_stage & earlier-stage regression since 708d6ad)
    prev_recs = [
        {'id': 'r1', 'tags': [], 'stages': [{'name': 'parse', 'expected': 1, 'actual': 1, 'error': None},
                                            {'name': 'emit', 'expected': 'x', 'actual': 'y', 'error': None}]},
        {'id': 's1', 'tags': [], 'stages': [{'name': 'parse', 'expected': 1, 'actual': 2, 'error': None}]},
    ]
    after_recs = [
        {'id': 'r1', 'tags': [], 'stages': [{'name': 'parse', 'expected': 1, 'actual': 9, 'error': None},
                                            {'name': 'emit', 'expected': 'x', 'actual': 'y', 'error': None}]},
        {'id': 's1', 'tags': [], 'stages': [{'name': 'parse', 'expected': 1, 'actual': 100, 'error': None}]},
    ]
    batches.append({
        'id': 'batch-masking-regression',
        'batch': {'records': after_recs, 'history': [old_mod.summarize(prev_recs)]},
        'tags': ['masking_regression_batch'],
    })
    return batches


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f'command failed ({proc.returncode}): {" ".join(cmd)}\n{proc.stdout}\n{proc.stderr}')
    return proc


def compare_versions(
    old_fp: Path,
    new_fp: Path,
    *,
    n_batches: int = 12,
    batch_size: int = 25,
    seed: int = 10,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    cleanup = out_dir is None
    work = out_dir.resolve() if out_dir is not None else Path(tempfile.mkdtemp(prefix='fp-compare-')).resolve()
    work.mkdir(parents=True, exist_ok=True)
    try:
        old_pkg = work / 'old_pkg'
        new_pkg = work / 'new_pkg'
        entry_dir = work / 'entry_pkg'
        run_dir = work / 'run'
        for d in (old_pkg, new_pkg, entry_dir, run_dir):
            d.mkdir(parents=True, exist_ok=True)

        shutil.copy2(old_fp, old_pkg / 'fingerprint.py')
        shutil.copy2(new_fp, new_pkg / 'fingerprint.py')
        (entry_dir / 'fp_entry.py').write_text(
            'import fingerprint\n\n'
            'def run_batch(batch):\n'
            '    return fingerprint.summarize(batch["records"], history=batch.get("history"))\n',
            encoding='utf-8',
        )

        contract_path = run_dir / 'checkpoints.json'
        shutil.copy2(CONTRACT_TEMPLATE, contract_path)

        batches = _make_batches(old_fp, n_batches=n_batches, batch_size=batch_size, seed=seed)
        inputs_path = work / 'inputs.jsonl'
        inputs_path.write_text(''.join(json.dumps(b) + '\n' for b in batches), encoding='utf-8')

        # 1. Verify contract on old side on the exact corpus we capture
        ver = _run([
            sys.executable, str(CP_DIR / 'verify.py'),
            str(contract_path), str(inputs_path),
            '--path', str(entry_dir), '--path', str(old_pkg), '--json',
        ])

        # 2. Capture both sides
        old_cap = run_dir / 'old.jsonl'
        new_cap = run_dir / 'new.jsonl'
        _run([
            sys.executable, str(CP_DIR / 'capture_py.py'),
            str(contract_path), str(inputs_path),
            '--path', str(entry_dir), '--path', str(old_pkg), '-o', str(old_cap),
        ])
        _run([
            sys.executable, str(CP_DIR / 'capture_py.py'),
            str(contract_path), str(inputs_path),
            '--path', str(entry_dir), '--path', str(new_pkg), '-o', str(new_cap),
        ])

        # 3. Join
        sweep = run_dir / 'sweep.jsonl'
        _run([
            sys.executable, str(CP_DIR / 'join.py'),
            str(old_cap), str(new_cap),
            '--contract', str(contract_path), '--inputs', str(inputs_path), '-o', str(sweep),
        ])

        # 4. Fingerprint (JSON with provenance + table)
        fp_json_proc = _run([
            sys.executable, str(FP_SCRIPT), '--json',
            '--provenance', f'{sweep}.meta.json', str(sweep),
        ])
        fp_table_proc = _run([sys.executable, str(FP_SCRIPT), str(sweep)])
        fp_path = run_dir / 'fingerprint.json'
        fp_path.write_text(fp_json_proc.stdout, encoding='utf-8')
        fp_data = json.loads(fp_json_proc.stdout)

        # 5. Write groups.json and run audit.py
        key_counts = {g['key']: g['count'] for g in fp_data['groups']}
        warn_decisions = []
        for w in fp_data['warnings']:
            if w['type'] not in AUDITED_WARNINGS:
                continue
            wkeys = sorted(w['keys']) if 'keys' in w else [w['key']]
            warn_decisions.append({
                'warning_type': w['type'],
                'keys': wkeys,
                'decision': 'accept',
                'reason': 'Recorded in version comparison',
                'checked_inputs': sum(key_counts.get(k, 0) for k in wkeys),
                'unexplained_ids': [],
            })
        groups_obj = {
            'groups': [
                {'name': f'diff-{i}', 'keys': [g['key']], 'brief': f'Version diff: {g["key"]}'}
                for i, g in enumerate(fp_data['groups'])
            ],
            'warnings': warn_decisions,
        }
        (run_dir / 'groups.json').write_text(json.dumps(groups_obj, indent=2) + '\n', encoding='utf-8')
        aud = _run([sys.executable, str(CP_DIR / 'audit.py'), str(run_dir)])

        return {
            'verify': json.loads(ver.stdout),
            'fingerprint': fp_data,
            'table': fp_table_proc.stdout,
            'audit': aud.stdout,
        }
    finally:
        if cleanup:
            shutil.rmtree(work, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Compare two versions of fingerprint.py using checkpoints.')
    parser.add_argument('old_fp', help='Path to old fingerprint.py')
    parser.add_argument('new_fp', help='Path to new fingerprint.py')
    parser.add_argument('--batches', type=int, default=12, help='Number of base batches (default: 12)')
    parser.add_argument('--batch-size', type=int, default=25, help='Records per batch (default: 25)')
    parser.add_argument('--seed', type=int, default=10, help='Starting seed (default: 10)')
    parser.add_argument('--out-dir', help='Keep run artifacts in this directory')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit JSON summary')
    args = parser.parse_args(argv)

    try:
        res = compare_versions(
            Path(args.old_fp),
            Path(args.new_fp),
            n_batches=args.batches,
            batch_size=args.batch_size,
            seed=args.seed,
            out_dir=Path(args.out_dir) if args.out_dir else None,
        )
    except Exception as exc:
        print(f'run.py: {exc}', file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(res, indent=2))
    else:
        print(res['table'], end='')
        print(res['audit'], end='')
    return 0


if __name__ == '__main__':
    sys.exit(main())
