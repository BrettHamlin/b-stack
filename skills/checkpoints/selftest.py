#!/usr/bin/env python3
"""Answer key for skills/checkpoints/, built the way the skill says to use it.

Per seed, generates a random 3-6 stage Python package (mix of dict-returning,
in-place mutating returning None, per-item loop stages, and an identical-error
stage) with a riding noise_id field and 1-3 planted bugs at known stages.
Runs the real CLI tools end-to-end:
  propose.py -> fill why -> verify.py (catches noise_id) -> top-level ignore ->
  verify.py (passes) -> capture_py.py (old & new) -> join.py ->
  fingerprint.py --provenance -> groups.json -> audit.py

Checks every tool invariant and answer-key property; any violation is formatted
as a failure record and grouped by fingerprint.py.

Usage: python3 selftest.py [seed] [n]     exit 1 if any check fails
"""
from __future__ import annotations

import json
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
FP = HERE.parent / 'fingerprint' / 'fingerprint.py'
SEED = int(sys.argv[1]) if len(sys.argv) > 1 else 2
N = int(sys.argv[2]) if len(sys.argv) > 2 else 200
AUDITED_WARNINGS = frozenset({'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'})


def run_cmd(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f'command failed ({proc.returncode}): {" ".join(cmd)}\n{proc.stdout}\n{proc.stderr}')
    return proc


def generate_pipeline(rng: random.Random) -> tuple[list[dict], list[dict], int]:
    """Generate 3-6 stages, 1-3 planted bugs, and one identical-error stage index."""
    n_stages = rng.randint(3, 6)
    kinds = ['dict']  # stage 0 creates the dict with noise_id
    # Guarantee at least one inplace and one per_item across seeds when n_stages >= 3
    pool = ['inplace', 'per_item', 'dict']
    for i in range(1, n_stages):
        if i == 1:
            kinds.append('inplace')
        elif i == 2 and n_stages >= 4:
            kinds.append('per_item')
        else:
            kinds.append(rng.choice(pool))
    # Shuffle stages 1..n-1 so order varies per seed
    rest = kinds[1:]
    rng.shuffle(rest)
    kinds = [kinds[0], *rest]

    stages = [{'idx': i, 'name': f'stage_{i}', 'kind': k} for i, k in enumerate(kinds)]
    err_stage_idx = rng.randint(1, n_stages - 1)

    n_bugs = rng.randint(1, min(3, n_stages))
    bug_stage_idxs = sorted(rng.sample(range(n_stages), n_bugs))
    bug_types = ['const', 'off_by_one', 'drop_key']
    bugs = []
    for b_idx, s_idx in enumerate(bug_stage_idxs):
        stage = stages[s_idx]
        # Avoid drop_key on a per_item stage that returns a dict with only one key or keep a dedicated key
        btype = rng.choice(bug_types)
        bugs.append({
            'tag': f'bug{b_idx}',
            'stage_idx': s_idx,
            'stage_name': stage['name'],
            'kind': btype,
        })
    return stages, bugs, err_stage_idx


def render_package(stages: list[dict], bugs: list[dict], err_stage_idx: int, *, buggy: bool) -> str:
    bug_by_stage = {b['stage_idx']: b for b in bugs}
    lines = ['def _make_noise(obj):', '    return id(obj)', '']

    for st in stages:
        i = st['idx']
        name = st['name']
        kind = st['kind']
        bug = bug_by_stage.get(i) if buggy else None

        if i == 0:
            lines.append(f'def {name}(rec):')
            lines.append('    out = {')
            lines.append('        "base": rec["val"] * 3 + 5,')
            lines.append('        "items": list(rec["items"]),')
            lines.append('        "tags": list(rec["tags"]),')
            lines.append('        "meta": "ok",')
            lines.append('        "noise_id": _make_noise(rec),')
            lines.append('    }')
            if bug:
                tag = bug['tag']
                if bug['kind'] == 'const':
                    lines.append(f'    if {tag!r} in rec["tags"]:')
                    lines.append('        out["base"] = out["base"] + 100')
                elif bug['kind'] == 'off_by_one':
                    lines.append(f'    if {tag!r} in rec["tags"]:')
                    lines.append('        out["base"] = out["base"] + 1')
                else:
                    lines.append(f'    if {tag!r} in rec["tags"]:')
                    lines.append('        del out["meta"]')
            lines.append('    return out')
            lines.append('')
        elif kind == 'dict':
            lines.append(f'def {name}(doc):')
            if i == err_stage_idx:
                lines.append('    if "bad_input" in doc["tags"]:')
                lines.append(f'        raise ValueError("bad input at {name}")')
            lines.append('    out = dict(doc)')
            lines.append(f'    out["s{i}_val"] = doc["base"] + {i * 7 + 2}')
            lines.append(f'    out["s{i}_flag"] = True')
            if bug:
                tag = bug['tag']
                if bug['kind'] == 'const':
                    lines.append(f'    if {tag!r} in doc["tags"]:')
                    lines.append(f'        out["s{i}_val"] = out["s{i}_val"] + 50')
                elif bug['kind'] == 'off_by_one':
                    lines.append(f'    if {tag!r} in doc["tags"]:')
                    lines.append(f'        out["s{i}_val"] = out["s{i}_val"] + 1')
                else:
                    lines.append(f'    if {tag!r} in doc["tags"]:')
                    lines.append(f'        del out["s{i}_flag"]')
            lines.append('    return out')
            lines.append('')
        elif kind == 'inplace':
            lines.append(f'def {name}(doc):')
            if i == err_stage_idx:
                lines.append('    if "bad_input" in doc["tags"]:')
                lines.append(f'        raise ValueError("bad input at {name}")')
            lines.append(f'    doc["s{i}_val"] = doc["base"] * 2 + {i + 3}')
            lines.append(f'    doc["s{i}_flag"] = True')
            if bug:
                tag = bug['tag']
                if bug['kind'] == 'const':
                    lines.append(f'    if {tag!r} in doc["tags"]:')
                    lines.append(f'        doc["s{i}_val"] = doc["s{i}_val"] + 40')
                elif bug['kind'] == 'off_by_one':
                    lines.append(f'    if {tag!r} in doc["tags"]:')
                    lines.append(f'        doc["s{i}_val"] = doc["s{i}_val"] + 1')
                else:
                    lines.append(f'    if {tag!r} in doc["tags"]:')
                    lines.append(f'        del doc["s{i}_flag"]')
            lines.append('    return None')
            lines.append('')
        elif kind == 'per_item':
            lines.append(f'def {name}(item, tags):')
            if i == err_stage_idx:
                lines.append('    if "bad_input" in tags:')
                lines.append(f'        raise ValueError("bad input at {name}")')
            lines.append(f'    out = {{"v": item * 2 + {i + 1}, "ok": True}}')
            if bug:
                tag = bug['tag']
                if bug['kind'] == 'const':
                    lines.append(f'    if {tag!r} in tags:')
                    lines.append('        out["v"] = out["v"] + 30')
                elif bug['kind'] == 'off_by_one':
                    lines.append(f'    if {tag!r} in tags:')
                    lines.append('        out["v"] = out["v"] + 1')
                else:
                    lines.append(f'    if {tag!r} in tags:')
                    lines.append('        del out["ok"]')
            lines.append('    return out')
            lines.append('')

    lines.append('def run(rec):')
    lines.append('    doc = stage_0(rec)')
    for st in stages[1:]:
        name = st['name']
        if st['kind'] == 'dict':
            lines.append(f'    doc = {name}(doc)')
        elif st['kind'] == 'inplace':
            lines.append(f'    {name}(doc)')
        elif st['kind'] == 'per_item':
            lines.append(f'    doc["{name}_items"] = [{name}(it, doc["tags"]) for it in doc["items"]]')
    lines.append('    return doc')
    lines.append('')
    return '\n'.join(lines)


def generate_inputs(rng: random.Random, bugs: list[dict], n: int) -> list[dict]:
    bug_tags = [b['tag'] for b in bugs]
    docs = []
    for i in range(n):
        tags = [t for t in bug_tags if rng.random() < 0.14]
        if rng.random() < 0.08:
            tags.append('bad_input')
        if rng.random() < 0.25:
            tags.append('noise_tag')
        items = [rng.randint(1, 20) for _ in range(rng.randint(2, 4))]
        val = rng.randint(1, 100)
        docs.append({
            'id': f'in-{i:04d}',
            'rec': {'val': val, 'items': items, 'tags': sorted(tags)},
            'tags': sorted(tags),
        })
    return docs


def expected_first_bug_stage(rec_tags: list[str], bugs: list[dict], err_stage_idx: int) -> str | None:
    tag_set = set(rec_tags)
    has_err = 'bad_input' in tag_set
    for b in sorted(bugs, key=lambda item: item['stage_idx']):
        if b['tag'] in tag_set:
            if has_err and b['stage_idx'] >= err_stage_idx:
                return None  # identical error stops the line before or at this bug
            return b['stage_name']
    return None


def main() -> int:
    rng = random.Random(SEED)
    stages, bugs, err_stage_idx = generate_pipeline(rng)
    all_inputs = generate_inputs(rng, bugs, N)
    # Sample for propose/verify: 15 non-error inputs so every stage is reached cleanly.
    sample_inputs = [d for d in all_inputs if 'bad_input' not in d['tags']][:15]
    if len(sample_inputs) < 5:
        sample_inputs = all_inputs[:15]

    tmp = Path(tempfile.mkdtemp(prefix=f'cp-selftest-{SEED}-')).resolve()
    violations: list[dict] = []

    def violate(prop: str, tags: list[str], expected, actual, vid: str) -> None:
        violations.append({
            'id': vid,
            'tags': [f'prop:{prop}', *tags],
            'stages': [{'name': prop, 'expected': expected, 'actual': actual, 'error': None}],
        })

    try:
        old_dir = tmp / 'old'
        new_dir = tmp / 'new'
        (old_dir / 'pipe').mkdir(parents=True)
        (new_dir / 'pipe').mkdir(parents=True)
        (old_dir / 'pipe' / '__init__.py').write_text(
            render_package(stages, bugs, err_stage_idx, buggy=False), encoding='utf-8')
        (new_dir / 'pipe' / '__init__.py').write_text(
            render_package(stages, bugs, err_stage_idx, buggy=True), encoding='utf-8')

        run_dir = tmp / 'run'
        run_dir.mkdir()
        sample_path = tmp / 'sample.jsonl'
        inputs_path = tmp / 'inputs.jsonl'
        sample_path.write_text(''.join(json.dumps(d) + '\n' for d in sample_inputs), encoding='utf-8')
        inputs_path.write_text(''.join(json.dumps(d) + '\n' for d in all_inputs), encoding='utf-8')
        contract_path = run_dir / 'checkpoints.json'

        # 1. propose.py
        prop = run_cmd([
            sys.executable, str(HERE / 'propose.py'),
            '--entry', 'pipe.run', str(sample_path),
            '--input-field', 'rec', '--path', str(old_dir),
            '--json', '--write', str(contract_path),
        ], check=True)
        prop_data = json.loads(prop.stdout)
        got_targets = [c['target'] for c in prop_data['candidates']]
        want_targets = [f'pipe.{st["name"]}' for st in stages]
        if got_targets != want_targets:
            violate('propose_order', [], want_targets, got_targets, 'propose-order')

        by_target = {c['target']: c for c in prop_data['candidates']}
        for st in stages:
            cand = by_target.get(f'pipe.{st["name"]}')
            if st['kind'] == 'inplace':
                if not cand or not cand.get('returns_none') or cand.get('suggested_capture') != 'arg:0':
                    violate('propose_returns_none', [st['name']],
                            {'returns_none': True, 'suggested_capture': 'arg:0'},
                            {'returns_none': cand.get('returns_none') if cand else None,
                             'suggested_capture': cand.get('suggested_capture') if cand else None},
                            f'propose-inplace-{st["name"]}')

        # 2. Fill placeholder why and run verify.py on the full corpus -> must catch NONDETERMINISTIC noise_id
        contract = json.loads(contract_path.read_text(encoding='utf-8'))
        for idx, cp in enumerate(contract['checkpoints']):
            cp['why'] = f'generated stage {idx}'
        contract_path.write_text(json.dumps(contract, indent=2) + '\n', encoding='utf-8')

        ver_noisy = run_cmd([
            sys.executable, str(HERE / 'verify.py'),
            str(contract_path), str(inputs_path), '--path', str(old_dir), '--json',
        ])
        ver_noisy_data = json.loads(ver_noisy.stdout)
        noisy_statuses = [c['status'] for c in ver_noisy_data['checkpoints']]
        if ver_noisy.returncode == 0 or 'NONDETERMINISTIC' not in noisy_statuses:
            violate('verify_catches_noise', [], 'NONDETERMINISTIC', noisy_statuses, 'verify-noise')

        # 3. Add top-level ignore for noise_id and rerun verify.py on the full corpus -> must pass
        contract['ignore'] = ['noise_id']
        contract_path.write_text(json.dumps(contract, indent=2) + '\n', encoding='utf-8')
        ver_clean = run_cmd([
            sys.executable, str(HERE / 'verify.py'),
            str(contract_path), str(inputs_path), '--path', str(old_dir), '--json',
        ])
        if ver_clean.returncode != 0:
            violate('verify_passes_after_ignore', [], 0, ver_clean.returncode, 'verify-clean')

        # 4. Capture both sides (old with default coverage + entry_check), join, fingerprint --json --provenance
        old_cap = run_dir / 'old.jsonl'
        new_cap = run_dir / 'new.jsonl'
        sweep = run_dir / 'sweep.jsonl'
        fp_path = run_dir / 'fingerprint.json'
        groups_path = run_dir / 'groups.json'

        run_cmd([sys.executable, str(HERE / 'capture_py.py'), str(contract_path), str(inputs_path),
                 '--path', str(old_dir), '-o', str(old_cap)], check=True)
        run_cmd([sys.executable, str(HERE / 'capture_py.py'), str(contract_path), str(inputs_path),
                 '--path', str(new_dir), '-o', str(new_cap)], check=True)
        old_meta = json.loads(Path(f'{old_cap}.meta.json').read_text(encoding='utf-8'))
        cov = old_meta.get('coverage', {})
        if not cov.get('lines_hit') or not cov.get('branches_total'):
            violate('coverage_recorded', [], True, cov, 'cov-missing')
        if old_meta.get('entry_check') != {'checked': len(all_inputs), 'disagreements': []}:
            violate('entry_check_recorded', [], len(all_inputs), old_meta.get('entry_check'), 'entry-check')

        run_cmd([sys.executable, str(HERE / 'join.py'), str(old_cap), str(new_cap),
                 '--contract', str(contract_path), '--inputs', str(inputs_path), '-o', str(sweep)], check=True)
        fp_proc = run_cmd([sys.executable, str(FP), '--json',
                           '--provenance', f'{sweep}.meta.json', str(sweep)], check=True)
        fp_path.write_text(fp_proc.stdout, encoding='utf-8')
        fp_data = json.loads(fp_proc.stdout)

        # 5. Write groups.json mechanically (with checked_inputs and unexplained_ids on accepted warnings) and run audit.py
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
                'reason': 'Accepted mechanically in selftest',
                'checked_inputs': sum(key_counts.get(k, 0) for k in wkeys),
                'unexplained_ids': [],
            })
        groups_obj = {
            'groups': [
                {'name': f'group-{i}', 'keys': [g['key']], 'brief': f'Auto group for {g["key"]}'}
                for i, g in enumerate(fp_data['groups'])
            ],
            'warnings': warn_decisions,
        }
        groups_path.write_text(json.dumps(groups_obj, indent=2) + '\n', encoding='utf-8')
        aud = run_cmd([sys.executable, str(HERE / 'audit.py'), str(run_dir)])
        if aud.returncode != 0:
            violate('audit_passes', [], 'PASS', aud.stdout.strip(), 'audit-fail')

        # 6. Answer-key checks on fingerprint results
        stage_of_id: dict[str, str] = {}
        for g in fp_data['groups']:
            st_base = g['key'].split(' | ', 1)[0].split('#', 1)[0]
            for cid in g['ids']:
                stage_of_id[cid] = st_base
        pass_set = set(fp_data['pass_ids'])

        for rec in all_inputs:
            cid = rec['id']
            want_stage = expected_first_bug_stage(rec['tags'], bugs, err_stage_idx)
            has_err = 'bad_input' in rec['tags']
            if want_stage is None:
                if cid not in pass_set:
                    prop_name = 'identical_errors_pass' if has_err else 'clean_inputs_pass'
                    violate(prop_name, rec['tags'], 'pass', stage_of_id.get(cid), cid)
            else:
                got_stage = stage_of_id.get(cid)
                if got_stage != want_stage:
                    violate('bug_stage_matches', rec['tags'], want_stage, got_stage, cid)

        print(
            f'seed {SEED}: {len(stages)} stages, {len(bugs)} bugs, '
            f'{len(all_inputs)} inputs ({fp_data["passes"]} pass, {fp_data["failures"]} fail, '
            f'{len(fp_data["groups"])} groups), audit=PASS'
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if violations:
        print('\n--- fingerprint.py on checkpoints selftest violations ---')
        payload = ''.join(json.dumps(v) + '\n' for v in violations)
        out = subprocess.run([sys.executable, str(FP)], input=payload, capture_output=True, text=True)
        print(out.stdout or out.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
