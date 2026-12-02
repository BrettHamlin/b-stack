#!/usr/bin/env python3
"""CLI for the shared differential-testing input generator and shrinker.

Generate mode (default):
  python3 skills/checkpoints/generator/generate.py checkpoints.json \
      --samples SAMPLES.jsonl [--tier valid|malformed|all] [--path DIR ...] \
      [--coverage-cmd '<cmd> {input} {out}'] [--no-coverage] \
      [-n 3000] [--seed 1] [--hints HINTS.json] [-o inputs.jsonl] [--stats stats.json]

Shrink mode:
  python3 skills/checkpoints/generator/generate.py shrink \
      --input <jsonl-row-or-file> --contract checkpoints.json \
      [--old-cmd '<cmd> {contract} {inputs} {out}' | --old-worker '<cmd>'] \
      (--new-cmd '<cmd> {contract} {inputs} {out}' | --new-worker '<cmd>') \
      [--path DIR ...] [--id ID] [--max-evals 500] [--json]
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import random
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable


def _is_all_finite(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_is_all_finite(v) for v in value)
    if isinstance(value, dict):
        return all(_is_all_finite(v) for v in value.values())
    return True


def _ensure_import_paths() -> None:
    """Ensure skills/, skills/checkpoints/, and skills/fingerprint/ are importable when run directly."""
    checkpoints_dir = Path(__file__).resolve().parent.parent
    skills_dir = checkpoints_dir.parent
    fingerprint_dir = skills_dir / 'fingerprint'
    for p in (str(checkpoints_dir), str(skills_dir), str(fingerprint_dir)):
        if p not in sys.path:
            sys.path.insert(0, p)


def _jsonl_dumps(obj: Any) -> str:
    # Escape U+2028/U+2029 so Python's str.splitlines() never splits a JSONL row mid-string.
    return (
        json.dumps(obj, ensure_ascii=False)
        .replace('\u2028', '\\u2028')
        .replace('\u2029', '\\u2029')
    )


def _dedupe_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _select_clean_bases(
    corpus: list[Any],
    shape: dict[str, Any],
    rng: random.Random,
    *,
    max_bases: int = 8,
) -> list[Any]:
    """Select diverse, non-erroring base inputs for systematic edge mutation."""
    _ensure_import_paths()
    from checkpoints.generator.shape import generate_valid

    clean = [e for e in corpus if e.trace.error is None]
    selected: list[Any] = []
    seen_profiles: set[frozenset[str]] = set()
    seen_keys: set[str] = set()

    for entry in clean:
        if len(selected) >= max_bases:
            break
        profile = frozenset(entry.trace.tags)
        if profile not in seen_profiles:
            k = _dedupe_key(entry.value)
            if k not in seen_keys:
                seen_profiles.add(profile)
                seen_keys.add(k)
                selected.append(entry.value)

    for entry in clean:
        if len(selected) >= max_bases:
            break
        k = _dedupe_key(entry.value)
        if k not in seen_keys:
            seen_keys.add(k)
            selected.append(entry.value)

    attempts = 0
    while len(selected) < max_bases and attempts < max_bases * 5:
        attempts += 1
        cand = generate_valid(shape, rng)
        k = _dedupe_key(cand)
        if k not in seen_keys:
            seen_keys.add(k)
            selected.append(cand)

    return selected


def generate_inputs(
    contract: dict[str, Any],
    samples: list[Any],
    *,
    count: int = 3000,
    seed: int = 1,
    tier: str = 'valid',
    id_prefix: str = 'g',
    hints: dict[str, dict[str, Any]] | None = None,
    max_cov_evals: int = 1500,
    max_stale: int = 250,
    use_dictionary: bool = True,
    coverage_cmd: str | None = None,
    no_coverage: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run the shared generator and return (jsonl_records, stats_dict)."""
    if tier not in ('valid', 'malformed', 'all'):
        raise ValueError(f'unknown tier {tier!r}; expected valid, malformed, or all')

    _ensure_import_paths()
    from checkpoints.generator.coverage_loop import (
        CommandCoverageAdapter,
        CorpusEntry,
        OldTracer,
        TraceResult,
        grow_corpus,
    )
    from checkpoints.generator.mutate import generate_boundary_mutations, generate_edge_mutations, mutate_random
    from checkpoints.generator.shape import generate_valid, infer_shape, matches_shape

    t_total = time.monotonic()
    rng = random.Random(seed)
    input_field = contract['input']

    t_shape = time.monotonic()
    shape = infer_shape(samples, hints=hints)
    shape_s = round(time.monotonic() - t_shape, 4)

    # Resolve coverage adapter: explicit --coverage-cmd, else Python sys.settrace, else fallback.
    tracer: OldTracer | CommandCoverageAdapter | None = None
    coverage_mode = 'none'
    fallback_reason: str | None = None

    if no_coverage:
        fallback_reason = 'disabled with --no-coverage'
    elif coverage_cmd:
        tracer = CommandCoverageAdapter(coverage_cmd)
        coverage_mode = tracer.mode
    else:
        try:
            tracer = OldTracer.from_contract(contract)
            coverage_mode = tracer.mode
        except Exception as exc:
            fallback_reason = f'could not load Python entry {contract["entry"]!r}: {exc}'

    initial_valid_n = min(30, max(5, count // 20))
    seeds: list[Any] = list(samples)
    for _ in range(initial_valid_n):
        seeds.append(generate_valid(shape, rng))

    # Phase 1: coverage-guided growth (always grows clean/valid bases first for malformed tier too).
    growth_tier = 'valid' if tier == 'malformed' else tier
    if tracer is not None:
        corpus, growth_stats = grow_corpus(
            tracer,
            seeds,
            shape,
            rng,
            max_evals=min(max_cov_evals, max(200, count)),
            max_stale=max_stale,
            use_dictionary=use_dictionary,
            tier=growth_tier,
        )
        growth_dict: dict[str, Any] = {
            'evals': growth_stats.evals,
            'kept': growth_stats.kept,
            'stale_rounds': growth_stats.stale_rounds,
            'elapsed_s': growth_stats.elapsed_s,
            'coverage': growth_stats.coverage,
        }
        growth_s = growth_stats.elapsed_s
    else:
        empty_tr = TraceResult(frozenset(), frozenset(), frozenset(), None, [])
        corpus = [CorpusEntry(value=s, trace=empty_tr, source='seed') for s in seeds]
        growth_dict = {'evals': 0, 'kept': len(corpus), 'stale_rounds': 0, 'elapsed_s': 0.0, 'coverage': None}
        growth_s = 0.0

    chosen: list[tuple[Any, TraceResult | None, str]] = []
    seen_keys: set[str] = set()
    phase_counts: dict[str, int] = {'seed': 0, 'coverage': 0, 'boundary': 0, 'edge': 0, 'valid': 0, 'random_edge': 0, 'combo': 0}

    def add_candidate(val: Any, tr: TraceResult | None, phase: str) -> bool:
        if len(chosen) >= count:
            return False
        if tier == 'valid' and not _is_all_finite(val):
            return False
        if tier == 'malformed' and phase != 'control' and matches_shape(val, shape):
            return False
        k = _dedupe_key(val)
        if k in seen_keys:
            return False
        seen_keys.add(k)
        chosen.append((val, tr, phase))
        phase_counts[phase] = phase_counts.get(phase, 0) + 1
        return True

    max_bases = max(1, min(8, count // 250 if count >= 250 else 2))
    bases = _select_clean_bases(corpus, shape, rng, max_bases=max_bases)

    boundary_consts = (
        sorted(tracer.dictionary.get('boundaries', []))
        if (tracer is not None and use_dictionary)
        else []
    )
    boundary_quota = (count // 4) if (tier != 'malformed' and boundary_consts) else 0

    if tier == 'malformed':
        # Keep clean bases as explicit controls so verify.py can localize every checkpoint on this batch.
        for b in bases:
            add_candidate(b, None, 'control')
    else:
        corpus_cap = max(0, count - boundary_quota)
        for entry in corpus:
            if len(chosen) >= corpus_cap:
                break
            add_candidate(entry.value, entry.trace, entry.source)

    # Phase 1.5: AST comparison-boundary mutations (`c`, `c+1`, `c-1`) with a reserved quota.
    t_boundary = time.monotonic()
    boundary_emitted = 0
    boundary_dropped_budget = 0
    if boundary_quota > 0 and bases:
        base_queues = [
            generate_boundary_mutations(base, shape, boundary_consts, tier=tier)
            for base in bases
        ]
        idx_b = 0
        active_queues = [q for q in base_queues if q]
        while active_queues:
            next_queues: list[list[tuple[Any, str]]] = []
            for q in active_queues:
                if idx_b < len(q):
                    mut_val, _label = q[idx_b]
                    if boundary_emitted < boundary_quota and len(chosen) < count:
                        if add_candidate(mut_val, None, 'boundary'):
                            boundary_emitted += 1
                    else:
                        if _dedupe_key(mut_val) not in seen_keys:
                            boundary_dropped_budget += 1
                if idx_b + 1 < len(q):
                    next_queues.append(q)
            active_queues = next_queues
            idx_b += 1
    boundary_s = round(time.monotonic() - t_boundary, 4)

    # Phase 2: systematic type-aware edge mutations with boundary controls on diverse clean bases.
    # Round-robin across field paths per base so later fields alphabetically are never starved.
    t_edge = time.monotonic()
    edge_cap = min(count, len(chosen) + max(50, int(count * 0.65)))
    for base in bases:
        if len(chosen) >= edge_cap:
            break
        muts = generate_edge_mutations(base, shape, tier=tier)
        by_field: dict[str, list[Any]] = {}
        for mut_val, label in muts:
            field_key = label.split(':', 1)[0]
            by_field.setdefault(field_key, []).append(mut_val)
        queues = list(by_field.values())
        idx_q = 0
        while queues and len(chosen) < edge_cap:
            next_queues: list[list[Any]] = []
            for q in queues:
                if len(chosen) >= edge_cap:
                    break
                if idx_q < len(q):
                    add_candidate(q[idx_q], None, 'edge')
                if idx_q + 1 < len(q):
                    next_queues.append(q)
            queues = next_queues
            idx_q += 1
    edge_s = round(time.monotonic() - t_edge, 4)

    # Phase 3: fill remaining budget up to `count`.
    t_fill = time.monotonic()
    dictionary = tracer.dictionary if (tracer is not None and use_dictionary) else None
    corpus_vals = [e.value for e in corpus]
    attempts = 0
    max_attempts = max(count * 10, 500)
    while len(chosen) < count and attempts < max_attempts:
        attempts += 1
        r = rng.random()
        if tier == 'malformed':
            if r < 0.70:
                base = rng.choice(bases) if bases and rng.random() < 0.5 else generate_valid(shape, rng)
                cand = mutate_random(base, shape, rng, corpus=corpus_vals, dictionary=dictionary, tier='malformed')
                add_candidate(cand, None, 'random_edge')
            else:
                base = generate_valid(shape, rng)
                cand = mutate_random(base, shape, rng, corpus=corpus_vals, dictionary=dictionary, tier='valid')
                cand = mutate_random(cand, shape, rng, corpus=corpus_vals, dictionary=dictionary, tier='malformed')
                add_candidate(cand, None, 'combo')
        else:
            if r < 0.50:
                cand = generate_valid(shape, rng)
                add_candidate(cand, None, 'valid')
            elif r < 0.85:
                base = rng.choice(bases) if bases and rng.random() < 0.4 else generate_valid(shape, rng)
                cand = mutate_random(base, shape, rng, corpus=corpus_vals, dictionary=dictionary, tier=tier)
                add_candidate(cand, None, 'random_edge')
            else:
                base = generate_valid(shape, rng)
                cand = mutate_random(base, shape, rng, corpus=corpus_vals, dictionary=dictionary, tier=tier)
                cand = mutate_random(cand, shape, rng, corpus=corpus_vals, dictionary=dictionary, tier=tier)
                add_candidate(cand, None, 'combo')
    fill_s = round(time.monotonic() - t_fill, 4)

    # Phase 4: trace untraced inputs for automatic branch tags and final coverage summary.
    t_tag = time.monotonic()
    records: list[dict[str, Any]] = []
    all_traces: list[TraceResult] = []
    control_ids: list[str] = []
    for idx, (val, tr, phase) in enumerate(chosen):
        if tracer is not None:
            if tr is None:
                tr = tracer.run_one(val)
            all_traces.append(tr)
            tags = tr.tags
        else:
            tags = []
        rec_id = f'{id_prefix}{idx:04d}'
        if phase == 'control':
            control_ids.append(rec_id)
        records.append({
            'id': rec_id,
            input_field: val,
            'tags': tags,
        })
    tag_s = round(time.monotonic() - t_tag, 4)

    final_cov = tracer.summarize_coverage(all_traces) if tracer is not None else None
    stats: dict[str, Any] = {
        'tool': 'generator',
        'tier': tier,
        'coverage_mode': coverage_mode,
        'coverage_fallback_reason': fallback_reason,
        'count': len(records),
        'control_ids': control_ids,
        'seed': seed,
        'samples': len(samples),
        'phase_counts': phase_counts,
        'boundary': {
            'constants': boundary_consts,
            'quota': boundary_quota,
            'emitted': boundary_emitted,
            'dropped_budget': boundary_dropped_budget,
        },
        'growth': growth_dict,
        'final_coverage': final_cov,
        'dictionary_sizes': {k: len(v) for k, v in (tracer.dictionary.items() if tracer else ())},
        'timing_s': {
            'shape': shape_s,
            'growth': growth_s,
            'boundary': boundary_s,
            'edge': edge_s,
            'fill': fill_s,
            'tag': tag_s,
            'total': round(time.monotonic() - t_total, 4),
        },
    }
    return records, stats


def _load_single_input_row(input_arg: str, input_field: str, rec_id: str | None) -> tuple[str, Any]:
    """Load a failing input from an inline JSON object string or a JSONL file path."""
    _ensure_import_paths()
    from common import load_jsonl

    text = input_arg.strip()
    if text.startswith('{'):
        row = json.loads(text)
    else:
        rows = load_jsonl(input_arg)
        if not rows:
            raise ValueError(f'no records found in {input_arg}')
        if rec_id is not None:
            matches = [r for r in rows if r.get('id') == rec_id]
            if not matches:
                raise ValueError(f'id {rec_id!r} not found in {input_arg}')
            row = matches[0]
        else:
            row = rows[0]
    if not isinstance(row, dict) or input_field not in row:
        raise ValueError(f'input row must be a JSON object containing {input_field!r}')
    return str(row.get('id', 'shrink0')), row[input_field]


def _make_cmd_capturer(cmd_template: str, contract_path: str, input_field: str) -> Callable[[Any], dict[str, Any]]:
    """Build a single-input capturer calling a shell command template with {contract}, {inputs}, {out}."""
    _ensure_import_paths()
    from common import load_jsonl

    def capture_one(cand: Any) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as td:
            in_path = Path(td) / 'in.jsonl'
            out_path = Path(td) / 'out.jsonl'
            in_path.write_text(_jsonl_dumps({'id': 's0', input_field: cand}) + '\n', encoding='utf-8')
            parts = [
                p.replace('{contract}', contract_path)
                 .replace('{inputs}', str(in_path))
                 .replace('{out}', str(out_path))
                for p in shlex.split(cmd_template)
            ]
            proc = subprocess.run(parts, capture_output=True, text=True)
            if proc.returncode != 0 or not out_path.is_file():
                raise RuntimeError(
                    f'capture command failed ({proc.returncode}): {" ".join(parts)}\n{proc.stdout}\n{proc.stderr}'
                )
            recs = load_jsonl(out_path)
            if not recs:
                raise RuntimeError(f'capture command produced no records: {" ".join(parts)}')
            return recs[0]
    return capture_one


class _PersistentWorkerCapturer:
    """Keeps a worker subprocess alive across shrink evaluations (one JSONL line in -> one capture line out)."""

    def __init__(self, cmd: str, input_field: str) -> None:
        self.input_field = input_field
        self._stderr_tail: list[bytes] = []
        self.proc = subprocess.Popen(
            shlex.split(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # Drain raw stderr bytes in a background daemon thread so verbose or non-UTF-8 workers never deadlock.
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        if self.proc.stderr is None:
            return
        try:
            while True:
                chunk = self.proc.stderr.read(4096)
                if not chunk:
                    break
                self._stderr_tail.append(chunk)
                if len(self._stderr_tail) > 4:
                    self._stderr_tail = self._stderr_tail[-4:]
        except OSError:
            pass

    def __call__(self, cand: Any) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        line = _jsonl_dumps({'id': 's0', self.input_field: cand})
        self.proc.stdin.write((line + '\n').encode('utf-8'))
        self.proc.stdin.flush()
        resp = self.proc.stdout.readline()
        if not resp:
            self._stderr_thread.join(timeout=1.0)
            err = b''.join(self._stderr_tail).decode('utf-8', errors='replace')
            raise RuntimeError(f'worker exited unexpectedly: {err}')
        return json.loads(resp.decode('utf-8'))

    def close(self) -> None:
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        self.proc.wait()
        self._stderr_thread.join(timeout=1.0)


def _main_shrink(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog='generate.py shrink',
        description='Shrink a failing input while preserving its real join + fingerprint key.',
    )
    parser.add_argument('--input', required=True, help='Inline JSONL row or path to inputs.jsonl')
    parser.add_argument('--contract', required=True, help='Path to checkpoints.json')
    parser.add_argument('--id', dest='rec_id', help='Record id when --input is a JSONL file (default: first row)')
    parser.add_argument('--path', action='append', default=[], metavar='DIR',
                        help='Directory to prepend to sys.path for built-in Python old capture')
    parser.add_argument('--old-cmd', help='Old-side capture command template ({contract}, {inputs}, {out})')
    parser.add_argument('--old-worker', help='Persistent old-side worker command (stdin JSONL -> stdout capture JSONL)')
    parser.add_argument('--new-cmd', help='New-side capture command template ({contract}, {inputs}, {out})')
    parser.add_argument('--new-worker', help='Persistent new-side worker command (stdin JSONL -> stdout capture JSONL)')
    parser.add_argument('--max-evals', type=int, default=300, help='Max shrink oracle evaluations (default: 300)')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit result as JSON')
    args = parser.parse_args(argv)

    if not args.new_cmd and not args.new_worker:
        print('generate.py shrink: pass --new-cmd or --new-worker', file=sys.stderr)
        return 2

    _ensure_import_paths()
    from capture_py import capture_records
    from common import CheckpointsError, add_sys_paths, load_contract
    from fingerprint import fingerprint_record
    from join import join_captures
    from checkpoints.generator.shrink import shrink_input

    try:
        add_sys_paths(args.path)
        contract = load_contract(args.contract)
        input_field = contract['input']
        rec_id, orig_val = _load_single_input_row(args.input, input_field, args.rec_id)
    except (CheckpointsError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f'generate.py shrink: {exc}', file=sys.stderr)
        return 2

    workers: list[_PersistentWorkerCapturer] = []
    try:
        if args.old_worker:
            old_w = _PersistentWorkerCapturer(args.old_worker, input_field)
            workers.append(old_w)
            old_cap: Callable[[Any], dict[str, Any]] = old_w
        elif args.old_cmd:
            old_cap = _make_cmd_capturer(args.old_cmd, args.contract, input_field)
        else:
            def old_cap(cand: Any) -> dict[str, Any]:
                return capture_records(contract, [{'id': 's0', input_field: cand}])[0]

        if args.new_worker:
            new_w = _PersistentWorkerCapturer(args.new_worker, input_field)
            workers.append(new_w)
            new_cap: Callable[[Any], dict[str, Any]] = new_w
        else:
            new_cap = _make_cmd_capturer(args.new_cmd, args.contract, input_field)

        def oracle(cand: Any) -> str | None:
            old_rec = old_cap(cand)
            new_rec = new_cap(cand)
            joined_rows, _ = join_captures([old_rec], [new_rec], contract=contract)
            fp = fingerprint_record(joined_rows[0])
            if fp is None:
                return None
            return fp[0] if isinstance(fp, tuple) else fp

        target_key = oracle(orig_val)
        if target_key is None:
            print(f'generate.py shrink: input {rec_id!r} passes (no failure fingerprint key)', file=sys.stderr)
            return 1

        res = shrink_input(orig_val, target_key, oracle, max_evals=args.max_evals)
    finally:
        for w in workers:
            w.close()

    min_id = f'{rec_id}-min'
    out_obj = {
        'id': min_id,
        'original_id': rec_id,
        'key': res.target_key,
        'evals': res.evals,
        'accepted_steps': res.accepted_steps,
        'original_bytes': res.original_size[0],
        'minimized_bytes': res.minimized_size[0],
        'minimized': res.minimized,
    }
    if args.as_json:
        print(json.dumps(out_obj, ensure_ascii=False))
    else:
        print(f'Key: {res.target_key}')
        print(f'Shrunk: {res.original_size[0]}B -> {res.minimized_size[0]}B '
              f'({res.accepted_steps} steps, {res.evals} evals)')
        print(_jsonl_dumps({'id': min_id, input_field: res.minimized}))
    return 0


def _main_generate(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog='generate.py',
        description='Generate differential-test inputs from samples and optional old-side coverage.',
    )
    parser.add_argument('contract', help='Path to checkpoints.json')
    parser.add_argument('--samples', required=True, help='Path to sample inputs JSONL')
    parser.add_argument('--tier', choices=('valid', 'malformed', 'all'), default='valid',
                        help='Sweep tier: valid (type-preserving boundaries), malformed (wrong types/keys/NaN), or all')
    parser.add_argument('--path', action='append', default=[], metavar='DIR',
                        help='Directory to prepend to sys.path (repeatable)')
    parser.add_argument('--coverage-cmd', metavar='CMD',
                        help='External coverage command template with {input} and {out} (writes JSON list of branch IDs)')
    parser.add_argument('--no-coverage', action='store_true',
                        help='Disable coverage-guided growth and branch tagging (shape + edges fallback)')
    parser.add_argument('-n', '--count', type=int, default=3000, help='Target number of inputs (default: 3000)')
    parser.add_argument('--id-prefix', default='g', help='Prefix for generated row ids (default: g -> g0000)')
    parser.add_argument('--seed', type=int, default=1, help='PRNG seed (default: 1)')
    parser.add_argument('--hints', help='Optional per-project hints JSON file')
    parser.add_argument('--max-cov-evals', type=int, default=1500, help='Max evaluations for coverage growth')
    parser.add_argument('--max-stale', type=int, default=250, help='Stop coverage growth after N stale evals')
    parser.add_argument('--no-dictionary', action='store_true', help='Disable AST constant dictionary extraction')
    parser.add_argument('-o', '--out', metavar='FILE', help='Output JSONL path (default: stdout)')
    parser.add_argument('--stats', metavar='FILE', help='Optional JSON file to write generation stats')
    parser.add_argument('--forbid-root', metavar='DIR',
                        help='Catch accidental leakage of the PR\'s code into the old code traced here: the same '
                             'check as capture_py.py --forbid-root')
    args = parser.parse_args(argv)

    _ensure_import_paths()
    from common import CheckpointsError, RootGuard, add_sys_paths, load_contract, load_jsonl, meta_path, sha256_file
    from checkpoints.generator.shape import load_hints

    guard = None
    try:
        add_sys_paths(args.path)
        if args.forbid_root:
            guard = RootGuard(args.forbid_root)
            guard.check('at start')
        contract = load_contract(args.contract)
        input_field = contract['input']
        sample_rows = load_jsonl(args.samples)
        hints = load_hints(args.hints) if args.hints else None
    except (CheckpointsError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f'generate.py: {exc}', file=sys.stderr)
        return 2

    samples = [row[input_field] for row in sample_rows if input_field in row]
    if not samples:
        print(f'generate.py: no records with field {input_field!r} in {args.samples}', file=sys.stderr)
        return 2

    try:
        records, stats = generate_inputs(
            contract,
            samples,
            count=args.count,
            seed=args.seed,
            tier=args.tier,
            id_prefix=args.id_prefix,
            hints=hints,
            max_cov_evals=args.max_cov_evals,
            max_stale=args.max_stale,
            use_dictionary=not args.no_dictionary,
            coverage_cmd=args.coverage_cmd,
            no_coverage=args.no_coverage,
        )
        if guard is not None:
            guard.check('before writing output')
    except (ValueError, CheckpointsError) as exc:
        print(f'generate.py: {exc}', file=sys.stderr)
        return 2

    if stats['coverage_mode'] == 'none':
        reason = stats.get('coverage_fallback_reason') or 'no coverage adapter'
        print(
            f'generate.py: no coverage growth ({reason}); fell back to shape + {args.tier} edges only (rows are untagged; boundary inputs skipped)',
            file=sys.stderr,
        )

    lines = [_jsonl_dumps(rec) for rec in records]
    payload = ('\n'.join(lines) + '\n') if lines else ''
    if args.out:
        out_path = Path(args.out)
        out_path.write_text(payload, encoding='utf-8')
        if out_path.is_file():
            sidecar = dict(stats)
            sidecar['inputs_sha'] = sha256_file(out_path)
            meta_path(out_path).write_text(json.dumps(sidecar, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    else:
        sys.stdout.write(payload)

    if args.stats:
        Path(args.stats).write_text(json.dumps(stats, indent=2, sort_keys=True) + '\n', encoding='utf-8')

    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == 'shrink':
        return _main_shrink(args[1:])
    return _main_generate(args)


if __name__ == '__main__':
    raise SystemExit(main())
