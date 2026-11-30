#!/usr/bin/env python3
"""CLI for the shared differential-testing input generator prototype.

Usage:
  python3 skills/checkpoints/generator/generate.py checkpoints.json \
      --samples SAMPLES.jsonl [--path DIR ...] [-n 3000] [--seed 1] \
      [--hints HINTS.json] [-o inputs.jsonl] [--stats stats.json]

Pipeline:
  1. Infer input shape from sample inputs (+ optional per-project hints).
  2. Run coverage-guided corpus growth against the old Python implementation (sys.settrace).
  3. Apply systematic type-aware edge mutations (with boundary controls) to diverse clean bases.
  4. Fill remaining budget up to N with valid generated inputs and random edge/combo mutations.
  5. Tag every emitted input with the old-code conditional branches it took.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import sys
import time
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
_CHECKPOINTS_DIR = _THIS_DIR.parent
for _p in (str(_CHECKPOINTS_DIR), str(_CHECKPOINTS_DIR.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common import add_sys_paths, load_contract, load_jsonl  # noqa: E402

from checkpoints.generator.coverage_loop import CorpusEntry, OldTracer, TraceResult, grow_corpus  # noqa: E402
from checkpoints.generator.mutate import generate_edge_mutations, mutate_random  # noqa: E402
from checkpoints.generator.shape import generate_valid, infer_shape, load_hints  # noqa: E402


def _dedupe_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def _select_clean_bases(
    corpus: list[CorpusEntry],
    shape: dict[str, Any],
    rng: random.Random,
    *,
    max_bases: int = 8,
) -> list[Any]:
    """Select diverse, non-erroring base inputs for systematic edge mutation."""
    clean = [e for e in corpus if e.trace.error is None]
    selected: list[Any] = []
    seen_profiles: set[frozenset[tuple[str, int, int]]] = set()
    seen_keys: set[str] = set()

    # First pass: one clean entry per distinct conditional-branch profile.
    for entry in clean:
        if len(selected) >= max_bases:
            break
        if entry.trace.cond_arcs not in seen_profiles:
            k = _dedupe_key(entry.value)
            if k not in seen_keys:
                seen_profiles.add(entry.trace.cond_arcs)
                seen_keys.add(k)
                selected.append(entry.value)

    # Second pass: additional distinct clean entries from corpus.
    for entry in clean:
        if len(selected) >= max_bases:
            break
        k = _dedupe_key(entry.value)
        if k not in seen_keys:
            seen_keys.add(k)
            selected.append(entry.value)

    # Fallback: generate fresh valid inputs if corpus had few clean entries.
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
    hints: dict[str, dict[str, Any]] | None = None,
    max_cov_evals: int = 1500,
    max_stale: int = 250,
    use_dictionary: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run the full shared generator and return (jsonl_records, stats_dict)."""
    t_total = time.monotonic()
    rng = random.Random(seed)
    input_field = contract['input']

    t_shape = time.monotonic()
    shape = infer_shape(samples, hints=hints)
    shape_s = round(time.monotonic() - t_shape, 4)

    tracer = OldTracer.from_contract(contract)

    # Initial seeds: all samples + a handful of valid shape-generated inputs.
    initial_valid_n = min(30, max(5, count // 20))
    seeds: list[Any] = list(samples)
    for _ in range(initial_valid_n):
        seeds.append(generate_valid(shape, rng))

    # Phase 1: coverage-guided growth against old side.
    corpus, growth_stats = grow_corpus(
        tracer,
        seeds,
        shape,
        rng,
        max_evals=min(max_cov_evals, max(200, count)),
        max_stale=max_stale,
        use_dictionary=use_dictionary,
    )

    # Collect unique candidates with cached traces.
    chosen: list[tuple[Any, TraceResult | None, str]] = []
    seen_keys: set[str] = set()
    phase_counts: dict[str, int] = {'seed': 0, 'coverage': 0, 'edge': 0, 'valid': 0, 'random_edge': 0, 'combo': 0}

    def add_candidate(val: Any, tr: TraceResult | None, phase: str) -> bool:
        if len(chosen) >= count:
            return False
        k = _dedupe_key(val)
        if k in seen_keys:
            return False
        seen_keys.add(k)
        chosen.append((val, tr, phase))
        phase_counts[phase] = phase_counts.get(phase, 0) + 1
        return True

    # Keep corpus entries (seeds + coverage-increasing inputs).
    for entry in corpus:
        add_candidate(entry.value, entry.trace, entry.source)

    # Phase 2: systematic type-aware edge mutations with boundary controls on diverse clean bases.
    t_edge = time.monotonic()
    max_bases = max(1, min(8, count // 250 if count >= 250 else 2))
    bases = _select_clean_bases(corpus, shape, rng, max_bases=max_bases)
    edge_cap = min(count, len(chosen) + max(50, int(count * 0.55)))
    for base_idx, base in enumerate(bases):
        if len(chosen) >= edge_cap:
            break
        # Full wrong-type suite on first 2 bases; type-preserving boundary suite on additional diverse bases.
        muts = generate_edge_mutations(base, shape, include_wrong_types=(base_idx < 2))
        for mut_val, _label in muts:
            if len(chosen) >= edge_cap:
                break
            add_candidate(mut_val, None, 'edge')
    edge_s = round(time.monotonic() - t_edge, 4)

    # Phase 3: fill remaining budget up to `count` with valid inputs, single random edge mutations,
    # and 2-field combo mutations (pairing valid diversity with boundary/dictionary values).
    t_fill = time.monotonic()
    dictionary = tracer.dictionary if use_dictionary else None
    corpus_vals = [e.value for e in corpus]
    attempts = 0
    max_attempts = max(count * 8, 500)
    while len(chosen) < count and attempts < max_attempts:
        attempts += 1
        r = rng.random()
        if r < 0.50:
            cand = generate_valid(shape, rng)
            add_candidate(cand, None, 'valid')
        elif r < 0.85:
            base = rng.choice(bases) if bases and rng.random() < 0.4 else generate_valid(shape, rng)
            cand = mutate_random(base, shape, rng, corpus=corpus_vals, dictionary=dictionary)
            add_candidate(cand, None, 'random_edge')
        else:
            base = generate_valid(shape, rng)
            cand = mutate_random(base, shape, rng, corpus=corpus_vals, dictionary=dictionary)
            cand = mutate_random(cand, shape, rng, corpus=corpus_vals, dictionary=dictionary)
            add_candidate(cand, None, 'combo')
    fill_s = round(time.monotonic() - t_fill, 4)

    # Phase 4: trace any untraced inputs to produce automatic branch tags and final coverage summary.
    t_tag = time.monotonic()
    records: list[dict[str, Any]] = []
    all_traces: list[TraceResult] = []
    for idx, (val, tr, _phase) in enumerate(chosen):
        if tr is None:
            tr = tracer.run_one(val)
        all_traces.append(tr)
        records.append({
            'id': f'g{idx:04d}',
            input_field: val,
            'tags': tr.tags,
        })
    tag_s = round(time.monotonic() - t_tag, 4)

    final_cov = tracer.summarize_coverage(all_traces)
    stats = {
        'count': len(records),
        'seed': seed,
        'samples': len(samples),
        'phase_counts': phase_counts,
        'growth': {
            'evals': growth_stats.evals,
            'kept': growth_stats.kept,
            'stale_rounds': growth_stats.stale_rounds,
            'elapsed_s': growth_stats.elapsed_s,
            'coverage': growth_stats.coverage,
        },
        'final_coverage': final_cov,
        'dictionary_sizes': {k: len(v) for k, v in tracer.dictionary.items()},
        'timing_s': {
            'shape': shape_s,
            'growth': growth_stats.elapsed_s,
            'edge': edge_s,
            'fill': fill_s,
            'tag': tag_s,
            'total': round(time.monotonic() - t_total, 4),
        },
    }
    return records, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Generate differential-test inputs from samples and old Python code.')
    parser.add_argument('contract', help='Path to checkpoints.json')
    parser.add_argument('--samples', required=True, help='Path to sample inputs JSONL')
    parser.add_argument('--path', action='append', default=[], metavar='DIR',
                        help='Directory to prepend to sys.path (repeatable)')
    parser.add_argument('-n', '--count', type=int, default=3000, help='Target number of inputs (default: 3000)')
    parser.add_argument('--seed', type=int, default=1, help='PRNG seed (default: 1)')
    parser.add_argument('--hints', help='Optional per-project hints JSON file')
    parser.add_argument('--max-cov-evals', type=int, default=1500, help='Max evaluations for coverage growth')
    parser.add_argument('--max-stale', type=int, default=250, help='Stop coverage growth after N stale evals')
    parser.add_argument('--no-dictionary', action='store_true', help='Disable AST constant dictionary extraction')
    parser.add_argument('-o', '--out', metavar='FILE', help='Output JSONL path (default: stdout)')
    parser.add_argument('--stats', metavar='FILE', help='Optional JSON file to write generation stats')
    args = parser.parse_args(argv)

    add_sys_paths(args.path)
    contract = load_contract(args.contract)
    input_field = contract['input']
    sample_rows = load_jsonl(args.samples)
    samples = [row[input_field] for row in sample_rows if input_field in row]
    if not samples:
        print(f'generate.py: no records with field {input_field!r} in {args.samples}', file=sys.stderr)
        return 2

    hints = load_hints(args.hints) if args.hints else None
    records, stats = generate_inputs(
        contract,
        samples,
        count=args.count,
        seed=args.seed,
        hints=hints,
        max_cov_evals=args.max_cov_evals,
        max_stale=args.max_stale,
        use_dictionary=not args.no_dictionary,
    )

    lines = [json.dumps(rec, ensure_ascii=False) for rec in records]
    payload = ('\n'.join(lines) + '\n') if lines else ''
    if args.out:
        Path(args.out).write_text(payload, encoding='utf-8')
    else:
        sys.stdout.write(payload)

    if args.stats:
        Path(args.stats).write_text(json.dumps(stats, indent=2, sort_keys=True) + '\n', encoding='utf-8')

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
