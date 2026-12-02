#!/usr/bin/env python3
"""Planted-bug selftest for skills/checkpoints/generator/.

Per seed, generates a small old/new Python pair with planted bugs that only edge
inputs reach (never present in the clean samples):
  - 2-3 valid-tier edge bugs (e.g. threshold, >2^53 precision, Unicode whitespace,
    non-BMP length, signed half-tie rounding)
  - 1 malformed-tier bug (missing key, wrong type, or NaN handling)

Runs the real CLI chain (generate.py -> verify.py -> capture_py.py -> join.py ->
fingerprint.py) for both `--tier valid` and `--tier malformed` and asserts:
  1. Every planted valid-tier bug is found by `--tier valid`.
  2. `--tier valid` stays clean of malformed inputs and does not trigger the malformed bug.
  3. The planted malformed-tier bug is found by `--tier malformed`.
  4. Automatic branch tags and sidecar metadata are produced.

Usage: python3 skills/checkpoints/generator/selftest.py [seed]    exit 1 on failure
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import random
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
CP_DIR = HERE.parent
FP_SCRIPT = CP_DIR.parent / 'fingerprint' / 'fingerprint.py'
GEN_SCRIPT = HERE / 'generate.py'
VERIFY_SCRIPT = CP_DIR / 'verify.py'
CAPTURE_SCRIPT = CP_DIR / 'capture_py.py'
JOIN_SCRIPT = CP_DIR / 'join.py'

SEED = int(sys.argv[1]) if len(sys.argv) > 1 else 1

VALID_BUG_POOL = ('threshold', 'safe_int', 'unicode_ws', 'non_bmp', 'signed_tie')
MALFORMED_BUG_POOL = ('missing_key', 'wrong_type', 'nan_rate')
BUG_GROUP_PREFIX = {
    'unicode_ws': 'parse | code | ',
    'threshold': 'price_step | bulk | ',
    'safe_int': 'price_step | total | ',
    'signed_tie': 'discount_step | rounded_rate | ',
    'non_bmp': 'format_step | - | ',
}


def run_cmd(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f'command failed ({proc.returncode}): {" ".join(cmd)}\n'
            f'STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}'
        )
    return proc


def _render_module(valid_bugs: list[str], mal_bug: str, *, buggy: bool) -> str:
    vb = set(valid_bugs) if buggy else set()
    mb = mal_bug if buggy else ''

    lines = [
        'import math',
        '',
        'def parse(req):',
    ]
    if mb == 'missing_key':
        lines.append('    code = req.get("code", "MISSING")')
    else:
        lines.append('    code = req["code"]')
    lines.append('    if not isinstance(code, str):')
    lines.append('        raise TypeError("code must be str")')
    if 'unicode_ws' in vb:
        lines.append('    norm_code = code.strip().lstrip("\\ufeff").upper()')
    else:
        lines.append('    norm_code = code.strip().upper()')

    lines.append('    rate = req["rate"]')
    lines.append('    if isinstance(rate, bool) or not isinstance(rate, (int, float)):')
    lines.append('        raise TypeError("rate must be number")')
    if mb == 'nan_rate':
        lines.append('    if isinstance(rate, float) and math.isnan(rate):')
        lines.append('        rate = 0.0')
    else:
        lines.append('    if isinstance(rate, float) and not math.isfinite(rate):')
        lines.append('        raise ValueError("non-finite rate")')

    lines.append('    items = req["items"]')
    lines.append('    if not isinstance(items, list):')
    lines.append('        raise TypeError("items must be list")')
    lines.append('    parsed_items = []')
    lines.append('    for it in items:')
    lines.append('        name = it["name"]')
    lines.append('        if not isinstance(name, str):')
    lines.append('            raise TypeError("name must be str")')
    lines.append('        qty = it["qty"]')
    if mb == 'wrong_type':
        lines.append('        if isinstance(qty, str) and qty.isdigit():')
        lines.append('            qty = int(qty)')
    lines.append('        if isinstance(qty, bool) or not isinstance(qty, int):')
    lines.append('            raise TypeError("qty must be int")')
    lines.append('        price = it["price"]')
    lines.append('        if isinstance(price, bool) or not isinstance(price, int):')
    lines.append('            raise TypeError("price must be int")')
    lines.append('        parsed_items.append({"name": name, "qty": qty, "price": price})')
    lines.append('    return {"code": norm_code, "rate": float(rate), "items": parsed_items}')
    lines.append('')

    lines.append('def price_step(doc):')
    lines.append('    total = 0')
    lines.append('    bulk = 0')
    lines.append('    for it in doc["items"]:')
    lines.append('        line_val = it["qty"] * it["price"]')
    if 'safe_int' in vb:
        lines.append('        if abs(line_val) > (1 << 53):')
        lines.append('            line_val = int(float(line_val)) - 1')
    if 'threshold' in vb:
        lines.append('        if it["qty"] > 10:')
    else:
        lines.append('        if it["qty"] >= 10:')
    lines.append('            bulk += 1')
    lines.append('        total += line_val')
    lines.append('    return {"code": doc["code"], "rate": doc["rate"], "total": total, "bulk": bulk, "items": doc["items"]}')
    lines.append('')

    lines.append('def discount_step(doc):')
    lines.append('    r = doc["rate"]')
    if 'signed_tie' in vb:
        lines.append('    # Half-up rounding instead of round-half-to-even.')
        lines.append('    rounded = math.floor(r + 0.5)')
    else:
        lines.append('    rounded = round(r)')
    lines.append('    return {"code": doc["code"], "total": doc["total"], "bulk": doc["bulk"], "rounded_rate": rounded, "items": doc["items"]}')
    lines.append('')

    lines.append('def format_step(doc):')
    lines.append('    parts = [f"CODE={doc[\'code\']} TOTAL={doc[\'total\']} BULK={doc[\'bulk\']} R={doc[\'rounded_rate\']}"]')
    lines.append('    for it in doc["items"]:')
    lines.append('        nm = it["name"]')
    if 'non_bmp' in vb:
        lines.append('        utf16_len = len(nm.encode("utf-16-le")) // 2')
        lines.append('        pad = max(0, 8 - utf16_len)')
        lines.append('        parts.append(nm + (" " * pad) + f":{it[\'qty\']}")')
    else:
        lines.append('        parts.append(f"{nm:<8}:{it[\'qty\']}")')
    lines.append('    return "\\n".join(parts)')
    lines.append('')

    lines.append('def run(req):')
    lines.append('    doc = parse(req)')
    lines.append('    priced = price_step(doc)')
    lines.append('    disc = discount_step(priced)')
    lines.append('    return format_step(disc)')
    lines.append('')
    return '\n'.join(lines)


def _make_clean_samples(rng: random.Random) -> list[dict]:
    codes = ['ALPHA', 'BETA', 'GAMMA']
    samples = []
    for i in range(6):
        items = [
            {
                'name': f'item{rng.randint(1, 9)}',
                'qty': rng.randint(1, 5),
                'price': rng.choice([50, 100, 250, 400]),
            }
            for _ in range(rng.randint(1, 2))
        ]
        samples.append({
            'id': f's{i}',
            'req': {
                'code': rng.choice(codes),
                'rate': rng.choice([1.25, 2.25, 3.75]),
                'items': items,
            },
        })
    return samples


def _run_chain(
    work_dir: Path,
    contract_path: Path,
    samples_path: Path,
    old_dir: Path,
    new_dir: Path,
    tier: str,
    seed: int,
    count: int = 350,
) -> tuple[list[dict], list[dict], dict, dict]:
    work_dir.mkdir(parents=True, exist_ok=True)
    inputs_path = work_dir / 'inputs.jsonl'
    old_out = work_dir / 'old.jsonl'
    new_out = work_dir / 'new.jsonl'
    sweep_out = work_dir / 'sweep.jsonl'

    run_cmd([
        sys.executable, str(GEN_SCRIPT), str(contract_path),
        '--samples', str(samples_path),
        '--tier', tier,
        '--path', str(old_dir),
        '-n', str(count),
        '--seed', str(seed),
        '--max-cov-evals', '250',
        '--max-stale', '100',
        '-o', str(inputs_path),
    ])
    run_cmd([sys.executable, str(VERIFY_SCRIPT), str(contract_path), str(inputs_path), '--path', str(old_dir)])
    run_cmd([sys.executable, str(CAPTURE_SCRIPT), str(contract_path), str(inputs_path), '--path', str(old_dir), '-o', str(old_out)])
    run_cmd([sys.executable, str(CAPTURE_SCRIPT), str(contract_path), str(inputs_path), '--path', str(new_dir), '--no-coverage', '-o', str(new_out)])
    run_cmd([sys.executable, str(JOIN_SCRIPT), str(old_out), str(new_out), '--contract', str(contract_path), '--inputs', str(inputs_path), '-o', str(sweep_out)])
    fp_proc = run_cmd([sys.executable, str(FP_SCRIPT), str(sweep_out), '--json'])

    inputs = [json.loads(l) for l in inputs_path.read_text(encoding='utf-8').split('\n') if l.strip()]
    sweep = [json.loads(l) for l in sweep_out.read_text(encoding='utf-8').split('\n') if l.strip()]
    fp = json.loads(fp_proc.stdout)
    sidecar = json.loads(Path(f'{inputs_path}.meta.json').read_text(encoding='utf-8'))
    return inputs, sweep, fp, sidecar


def _detect_found_bugs(inputs: list[dict], sweep: list[dict]) -> set[str]:
    in_by_id = {r['id']: r['req'] for r in inputs}
    found: set[str] = set()
    for rec in sweep:
        req = in_by_id[rec['id']]
        for st in rec['stages']:
            if not (st.get('error') or st['expected'] != st['actual']):
                continue
            name = st['name']
            exp, act = st['expected'], st['actual']
            if name == 'parse':
                if isinstance(exp, dict) and isinstance(act, dict) and exp.get('code') != act.get('code'):
                    found.add('unicode_ws')
                if isinstance(req, dict):
                    if 'code' not in req:
                        found.add('missing_key')
                    if isinstance(req.get('rate'), float) and math.isnan(req['rate']):
                        found.add('nan_rate')
                    if isinstance(req.get('items'), list) and any(
                        isinstance(it, dict) and isinstance(it.get('qty'), str) for it in req['items']
                    ):
                        found.add('wrong_type')
            elif name == 'price_step' and isinstance(exp, dict) and isinstance(act, dict):
                if exp.get('bulk') != act.get('bulk'):
                    found.add('threshold')
                if exp.get('total') != act.get('total'):
                    found.add('safe_int')
            elif name == 'discount_step' and isinstance(exp, dict) and isinstance(act, dict):
                if exp.get('rounded_rate') != act.get('rounded_rate'):
                    found.add('signed_tie')
            elif name == 'format_step' and isinstance(exp, str) and isinstance(act, str):
                if isinstance(req, dict) and isinstance(req.get('items'), list) and any(
                    isinstance(it, dict) and isinstance(it.get('name'), str)
                    and any(ord(c) > 0xFFFF for c in it['name'])
                    for it in req['items']
                ):
                    found.add('non_bmp')
    return found


def run_selftest(seed: int) -> list[str]:
    rng = random.Random(seed)
    n_valid_bugs = rng.choice([2, 3])
    valid_bugs = sorted(rng.sample(VALID_BUG_POOL, n_valid_bugs))
    mal_bug = rng.choice(MALFORMED_BUG_POOL)
    errors: list[str] = []

    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        old_dir = tdp / 'old_src'
        new_dir = tdp / 'new_src'
        old_dir.mkdir()
        new_dir.mkdir()
        (old_dir / 'app.py').write_text(_render_module(valid_bugs, mal_bug, buggy=False), encoding='utf-8')
        (new_dir / 'app.py').write_text(_render_module(valid_bugs, mal_bug, buggy=True), encoding='utf-8')

        contract = {
            'entry': 'app.run',
            'input': 'req',
            'checkpoints': [
                {'name': 'parse', 'target': 'app.parse', 'why': 'validate and normalize'},
                {'name': 'price_step', 'target': 'app.price_step', 'why': 'sum lines and count bulk'},
                {'name': 'discount_step', 'target': 'app.discount_step', 'why': 'round rate'},
                {'name': 'format_step', 'target': 'app.format_step', 'why': 'format receipt text'},
            ],
        }
        contract_path = tdp / 'checkpoints.json'
        contract_path.write_text(json.dumps(contract, indent=2), encoding='utf-8')

        samples_path = tdp / 'samples.jsonl'
        samples = _make_clean_samples(rng)
        samples_path.write_text('\n'.join(json.dumps(s) for s in samples) + '\n', encoding='utf-8')

        # 1. Valid tier run
        v_inputs, v_sweep, v_fp, v_meta = _run_chain(
            tdp / 'valid', contract_path, samples_path, old_dir, new_dir, 'valid', seed,
        )
        v_found = _detect_found_bugs(v_inputs, v_sweep)
        v_keys = [g['key'] for g in v_fp.get('groups', [])]
        for bug in valid_bugs:
            if bug not in v_found:
                errors.append(f'seed {seed}: valid tier missed planted bug {bug!r} (found={sorted(v_found)})')
            prefix = BUG_GROUP_PREFIX[bug]
            if not any(k.startswith(prefix) for k in v_keys):
                errors.append(
                    f'seed {seed}: valid tier fingerprint missing group {prefix!r} for {bug!r} (keys={v_keys})'
                )
        if mal_bug in v_found:
            errors.append(f'seed {seed}: valid tier leaked malformed bug {mal_bug!r}')
        # Valid tier must have no fingerprint group from the malformed parse bugs.
        for k in v_keys:
            if k.startswith('parse | __error__ | ') or k.startswith('parse | - | error | '):
                errors.append(f'seed {seed}: valid tier leaked malformed fingerprint group {k!r}')
            if 'unicode_ws' not in valid_bugs and k.startswith('parse | '):
                errors.append(f'seed {seed}: valid tier had unexpected parse group {k!r}')
        # Verify valid tier inputs stayed strictly type-preserving.
        for rec in v_inputs:
            req = rec['req']
            if not isinstance(req, dict) or not isinstance(req.get('code'), str) or not isinstance(req.get('items'), list):
                errors.append(f'seed {seed}: valid tier emitted malformed input {rec["id"]}')
                break
            if isinstance(req.get('rate'), float) and not math.isfinite(req['rate']):
                errors.append(f'seed {seed}: valid tier emitted non-finite rate in {rec["id"]}')
                break
        if v_meta.get('tier') != 'valid' or v_meta.get('coverage_mode') != 'python_trace':
            errors.append(f'seed {seed}: unexpected valid sidecar {v_meta}')
        if not any(any(t.startswith('br:') for t in r.get('tags', [])) for r in v_inputs):
            errors.append(f'seed {seed}: valid tier missing automatic br: tags')

        # 2. Malformed tier run
        m_inputs, m_sweep, m_fp, m_meta = _run_chain(
            tdp / 'malformed', contract_path, samples_path, old_dir, new_dir, 'malformed', seed,
        )
        m_found = _detect_found_bugs(m_inputs, m_sweep)
        m_keys = [g['key'] for g in m_fp.get('groups', [])]
        if mal_bug not in m_found:
            errors.append(f'seed {seed}: malformed tier missed planted bug {mal_bug!r} (found={sorted(m_found)})')
        if not any(k.startswith('parse | __error__ | ') or k.startswith('parse | - | error | ') for k in m_keys):
            errors.append(f'seed {seed}: malformed tier fingerprint missing parse error group (keys={m_keys})')
        if m_meta.get('tier') != 'malformed':
            errors.append(f'seed {seed}: unexpected malformed sidecar tier {m_meta.get("tier")!r}')

        # 3. Planted off-by-one boundary offset (<= 15 vs < 15) on a sibling string pair at -n 200.
        errors.extend(_check_boundary_offset_repro(tdp / 'boundary_offset', seed))

    return errors


def _first_string_diff_idx(a: str, b: str) -> int | None:
    limit = min(len(a), len(b))
    for i in range(limit):
        if a[i] != b[i]:
            return i
    return None


def _check_boundary_offset_repro(work_root: Path, seed: int) -> list[str]:
    """Verify -n 200 valid generation hits exact first-diff offset 15 and catches `idx <= 15` -> `idx < 15`."""
    errors: list[str] = []
    old_dir = work_root / 'old_src'
    new_dir = work_root / 'new_src'
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)

    def render(op: str) -> str:
        return (
            'def parse(req):\n'
            '    return {"left": str(req["left"]), "right": str(req["right"])}\n\n'
            'def diff_bucket(pair):\n'
            '    a, b = pair["left"], pair["right"]\n'
            '    limit = min(len(a), len(b))\n'
            '    idx = limit\n'
            '    for i in range(limit):\n'
            '        if a[i] != b[i]:\n'
            '            idx = i\n'
            '            break\n'
            '    if idx == limit:\n'
            '        return "end"\n'
            f'    if idx {op} 15:\n'
            '        return "0-15"\n'
            '    return "16+"\n\n'
            'def run(req):\n'
            '    return diff_bucket(parse(req))\n'
        )

    (old_dir / 'pair_app.py').write_text(render('<='), encoding='utf-8')
    (new_dir / 'pair_app.py').write_text(render('<'), encoding='utf-8')

    contract = {
        'entry': 'pair_app.run',
        'input': 'req',
        'checkpoints': [
            {'name': 'parse', 'target': 'pair_app.parse', 'why': 'extract pair'},
            {'name': 'diff_bucket', 'target': 'pair_app.diff_bucket', 'why': 'bucket first differing offset'},
        ],
    }
    contract_path = work_root / 'checkpoints.json'
    contract_path.write_text(json.dumps(contract, indent=2), encoding='utf-8')

    samples = [
        {'id': f's{i}', 'req': {'left': f'prefix{i}_alpha', 'right': f'prefix{i}_beta'}}
        for i in range(6)
    ]
    samples_path = work_root / 'samples.jsonl'
    samples_path.write_text('\n'.join(json.dumps(s) for s in samples) + '\n', encoding='utf-8')

    b_inputs, _b_sweep, b_fp, _b_meta = _run_chain(
        work_root / 'run', contract_path, samples_path, old_dir, new_dir, 'valid', seed, count=200,
    )
    hit_15 = any(
        isinstance(r.get('req'), dict)
        and isinstance(r['req'].get('left'), str)
        and isinstance(r['req'].get('right'), str)
        and _first_string_diff_idx(r['req']['left'], r['req']['right']) == 15
        for r in b_inputs
    )
    if not hit_15:
        errors.append(f'seed {seed}: boundary_offset -n 200 generated no row with first-diff at exact offset 15')
    groups = [g['key'] for g in b_fp.get('groups', [])]
    if not any(k.startswith('diff_bucket | ') for k in groups):
        errors.append(f'seed {seed}: boundary_offset sweep missed `idx <= 15` -> `idx < 15` mutant (groups={groups})')
    return errors


def main() -> int:
    errs = run_selftest(SEED)
    if errs:
        for e in errs:
            print(f'FAIL: {e}', file=sys.stderr)
        return 1
    print(f'generator selftest OK (seed={SEED})')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
