#!/usr/bin/env python3
"""Unit tests for skills/checkpoints/generator/ (shape, mutate, coverage_loop, shrink, generate)."""
from __future__ import annotations

import json
import math
from pathlib import Path
import random
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / 'skills'
CHECKPOINTS_DIR = SKILLS_DIR / 'checkpoints'
for p in (str(SKILLS_DIR), str(CHECKPOINTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from checkpoints.generator.coverage_loop import OldTracer, grow_corpus  # noqa: E402
from checkpoints.generator.generate import generate_inputs  # noqa: E402
from checkpoints.generator.mutate import generate_edge_mutations, mutate_random  # noqa: E402
from checkpoints.generator.shape import generate_valid, infer_shape, load_hints  # noqa: E402
from checkpoints.generator.shrink import complexity, shrink_input  # noqa: E402


class TestShapeInference(unittest.TestCase):
    def test_infers_types_ranges_optional_nesting_and_patterns(self) -> None:
        samples = [
            {
                'id': 'ORD-001',
                'region': 'CA',
                'coupon': None,
                'items': [{'sku': 'SKU010', 'qty': 2, 'price': 100}],
            },
            {
                'id': 'ORD-002',
                'region': 'NY',
                'coupon': 'SAVE10',
                'note': 'rush',
                'items': [
                    {'sku': 'SKU025', 'qty': 5, 'price': 250},
                    {'sku': 'SKU099', 'qty': 10, 'price': 500},
                ],
            },
            {
                'id': 'ORD-003',
                'region': 'CA',
                'coupon': None,
                'items': [{'sku': 'SKU042', 'qty': 1, 'price': 99}],
            },
        ]
        shape = infer_shape(samples)
        keys = shape['dict']['keys']
        self.assertFalse(keys['region']['optional'])
        self.assertTrue(keys['note']['optional'])
        self.assertAlmostEqual(keys['note']['presence_rate'], 1 / 3)
        self.assertTrue(keys['region']['shape']['string']['is_enum'])
        self.assertEqual(set(keys['region']['shape']['string']['samples']), {'CA', 'NY'})
        self.assertEqual(keys['id']['shape']['string']['pattern']['prefix'], 'ORD-')
        self.assertEqual(keys['id']['shape']['string']['pattern']['width'], 3)
        self.assertIn('null', keys['coupon']['shape']['types'])
        self.assertIn('str', keys['coupon']['shape']['types'])

        arr = keys['items']['shape']['list']
        self.assertEqual(arr['min_len'], 1)
        self.assertEqual(arr['max_len'], 2)
        qty_num = arr['item']['dict']['keys']['qty']['shape']['number']
        self.assertEqual((qty_num['min'], qty_num['max']), (1, 10))
        self.assertTrue(qty_num['int_only'])

        rng = random.Random(7)
        generated = [generate_valid(shape, rng) for _ in range(40)]
        for g in generated:
            self.assertIn(g['region'], {'CA', 'NY'})
            self.assertTrue(g['id'].startswith('ORD-'))
            self.assertTrue(1 <= len(g['items']) <= 2)
            for it in g['items']:
                self.assertIsInstance(it['qty'], int)
                self.assertTrue(1 <= it['qty'] <= 10)
        # Optional key appears in some, absent in others.
        notes = ['note' in g for g in generated]
        self.assertTrue(any(notes) and not all(notes))

    def test_hints_override_enum_bounds_and_optionality(self) -> None:
        samples = [{'region': 'CA', 'qty': 2, 'tags': []}]
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / 'hints.json'
            hp.write_text(json.dumps({
                'fields': {
                    'region': {'enum': ['CA', 'OR', 'WA']},
                    'qty': {'min': 1, 'max': 5, 'int_only': True},
                    'tags': {'non_empty': True, 'max_len': 2},
                },
            }), encoding='utf-8')
            hints = load_hints(hp)
        shape = infer_shape(samples, hints=hints)
        rng = random.Random(3)
        regions = set()
        for _ in range(30):
            v = generate_valid(shape, rng)
            regions.add(v['region'])
            self.assertTrue(1 <= v['qty'] <= 5)
            self.assertTrue(1 <= len(v['tags']) <= 2)
        self.assertEqual(regions, {'CA', 'OR', 'WA'})


class TestEdgeMutators(unittest.TestCase):
    def test_number_mutator_emits_boundaries_controls_specials_and_wrong_types(self) -> None:
        base = {'qty': 5}
        shape = infer_shape([{'qty': 2}, {'qty': 8}])
        muts = generate_edge_mutations(base, shape)
        qty_vals = [m['qty'] for m, lbl in muts if lbl.startswith('qty:')]
        labels = {lbl for _, lbl in muts if lbl.startswith('qty:')}

        # Controls around 0
        for expected in (-1, 0, 1):
            self.assertIn(expected, qty_vals)
        # Observed range controls (min=2 -> 1,2,3; max=8 -> 7,8,9)
        for expected in (1, 2, 3, 7, 8, 9):
            self.assertIn(expected, qty_vals)
        # 2^53 +/- 1 with controls
        for expected in (2**53 - 1, 2**53, 2**53 + 1):
            self.assertIn(expected, qty_vals)
        # Very large / exponent boundaries and very small
        for expected in (10**20, 10**21, 1e-6, 1e-7):
            self.assertIn(expected, qty_vals)
        # NaN and +/-Infinity
        self.assertTrue(any(isinstance(v, float) and math.isnan(v) for v in qty_vals))
        self.assertTrue(any(isinstance(v, float) and math.isinf(v) and v > 0 for v in qty_vals))
        self.assertTrue(any(isinstance(v, float) and math.isinf(v) and v < 0 for v in qty_vals))
        # Rounding ties (small and large)
        for expected in (0.5, 1.5, 2.5, 10**15 + 5):
            self.assertIn(expected, qty_vals)
        # Wrong types
        self.assertIn('qty:wrong_str_num', labels)
        self.assertIn('qty:wrong_null', labels)
        self.assertIn('qty:wrong_bool_true', labels)

    def test_string_list_and_dict_mutators(self) -> None:
        base = {'name': 'Abc', 'items': [{'x': 1}, {'x': 2}], 'flag': True}
        shape = infer_shape([base])
        muts = generate_edge_mutations(base, shape)
        by_label = {lbl: m for m, lbl in muts}

        # String edges
        self.assertEqual(by_label['name:empty']['name'], '')
        self.assertEqual(by_label['name:pad_spaces']['name'], ' Abc ')
        self.assertEqual(by_label['name:case_lower']['name'], 'abc')
        self.assertEqual(by_label['name:case_upper']['name'], 'ABC')
        self.assertGreaterEqual(len(by_label['name:very_long_1k']['name']), 1024)
        self.assertEqual(by_label['name:non_bmp_rocket']['name'], '🚀')
        self.assertIn('name:wrong_int_0', by_label)

        # List edges
        self.assertEqual(by_label['items:empty_list']['items'], [])
        self.assertEqual(len(by_label['items:single_elem']['items']), 1)
        self.assertEqual(len(by_label['items:dup_elem']['items']), 2)
        self.assertEqual(len(by_label['items:long_list']['items']), 25)
        self.assertIn('items:wrong_dict', by_label)

        # Dict missing/null/extra keys
        self.assertNotIn('name', by_label['<root>.name:missing_key'])
        self.assertIsNone(by_label['<root>.name:null_key']['name'])
        self.assertIn('__extra__', by_label['<root>:extra_key'])
        self.assertEqual(by_label['<root>:empty_dict'], {})
        self.assertIn('<root>:wrong_list', by_label)

        # Bool edges
        self.assertIn('flag:bool_false', by_label)
        self.assertIn('flag:wrong_int_0', by_label)

    def test_mutate_random_uses_dictionary_and_crossover(self) -> None:
        shape = infer_shape([{'code': 'A', 'n': 1}])
        rng = random.Random(11)
        dictionary = {'strings': ['SECRET'], 'numbers': [42]}
        corpus = [{'code': 'A', 'n': 1}, {'code': 'B', 'n': 99}]
        seen_codes = set()
        seen_nums = set()
        for _ in range(120):
            m = mutate_random({'code': 'A', 'n': 1}, shape, rng, corpus=corpus, dictionary=dictionary)
            if isinstance(m, dict):
                if isinstance(m.get('code'), str):
                    seen_codes.add(m['code'])
                if isinstance(m.get('n'), int) and not isinstance(m.get('n'), bool):
                    seen_nums.add(m['n'])
        self.assertIn('SECRET', seen_codes)
        self.assertTrue(seen_nums & {41, 42, 43})


class TestCoverageLoopAndAutoTags(unittest.TestCase):
    def test_coverage_growth_discovers_branches_and_emits_tags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mod_path = Path(td) / 'toy_target_mod.py'
            mod_path.write_text(
                'def run(req):\n'
                '    if req["mode"] == "VIP":\n'
                '        bonus = 10\n'
                '    else:\n'
                '        bonus = 0\n'
                '    n = req["n"]\n'
                '    if n <= 0:\n'
                '        raise ValueError("non-positive")\n'
                '    if n >= 10:\n'
                '        return n * 2 + bonus\n'
                '    return n + bonus\n',
                encoding='utf-8',
            )
            sys.path.insert(0, td)
            try:
                import importlib
                mod = importlib.import_module('toy_target_mod')
                tracer = OldTracer(mod.run, {'toy_target_mod'})
                # Seed only hits mode != VIP and 0 < n < 10 (misses VIP, n<=0, n>=10).
                seeds = [{'mode': 'STD', 'n': 3}]
                shape = infer_shape(seeds)
                initial = tracer.summarize_coverage([tracer.run_one(seeds[0])])
                self.assertLess(initial['branches_hit'], initial['branches_total'])

                corpus, stats = grow_corpus(
                    tracer, seeds, shape, random.Random(42), max_evals=400, max_stale=150,
                )
                self.assertEqual(stats.coverage['branches_hit'], stats.coverage['branches_total'])
                self.assertEqual(stats.coverage['lines_hit'], stats.coverage['lines_total'])
                # Automatic tags distinguish error vs non-error and different branches.
                all_tags = {t for e in corpus for t in e.trace.tags}
                self.assertTrue(any(t.startswith('br:run:L') for t in all_tags))
                self.assertTrue(any(t.startswith('err:ValueError@run:L') for t in all_tags))

                # End-to-end generate_inputs on the same toy module.
                contract = {
                    'entry': 'toy_target_mod.run',
                    'input': 'req',
                    'checkpoints': [{'name': 'run', 'target': 'toy_target_mod.run'}],
                }
                records, gen_stats = generate_inputs(contract, seeds, count=60, seed=5, max_cov_evals=300)
                self.assertEqual(len(records), 60)
                self.assertTrue(all('tags' in r and isinstance(r['tags'], list) for r in records))
                self.assertEqual(
                    gen_stats['final_coverage']['branches_hit'],
                    gen_stats['final_coverage']['branches_total'],
                )
            finally:
                sys.path.remove(td)
                sys.modules.pop('toy_target_mod', None)


class TestShrinker(unittest.TestCase):
    def test_shrink_preserves_fingerprint_key_and_minimizes_structure(self) -> None:
        target_key = 'price | total | changed | +1'

        def oracle(val: object) -> str | None:
            if not isinstance(val, dict):
                return None
            if val.get('region') != 'CA':
                return 'parse | - | error | unknown region'
            items = val.get('items')
            if not isinstance(items, list):
                return None
            for it in items:
                if isinstance(it, dict) and isinstance(it.get('qty'), int) and it['qty'] >= 10:
                    return target_key
            return None

        failing = {
            'order_id': 'A-99999999',
            'region': 'CA',
            'coupon': 'BOGUS_LONG_COUPON',
            'extra_noise': [1, 2, 3, 4, 5],
            'items': [
                {'sku': 'SKU001', 'qty': 2, 'unit_cents': 1999},
                {'sku': 'SKU002', 'qty': 3, 'unit_cents': 2500},
                {'sku': 'SKU999_LONG', 'qty': 25000, 'unit_cents': 49999},
                {'sku': 'SKU004', 'qty': 1, 'unit_cents': 99},
            ],
        }
        res = shrink_input(failing, target_key, oracle, max_evals=400)
        self.assertEqual(oracle(res.minimized), target_key)
        self.assertLess(res.minimized_size, res.original_size)
        # Should drop irrelevant keys, collapse items to 1 element, and shrink qty to 10.
        self.assertEqual(res.minimized['region'], 'CA')
        self.assertNotIn('extra_noise', res.minimized)
        self.assertNotIn('coupon', res.minimized)
        self.assertEqual(len(res.minimized['items']), 1)
        self.assertEqual(res.minimized['items'][0]['qty'], 10)
        self.assertLess(complexity(res.minimized), complexity(failing))

    def test_shrink_does_not_drift_to_different_bug_key(self) -> None:
        key_a = 'stage | x | changed | +1'
        key_b = 'stage | x | error | TypeError'

        def oracle(val: object) -> str | None:
            if not isinstance(val, dict) or not isinstance(val.get('s'), str):
                return key_b
            if '🚀' in val['s']:
                return key_a
            return None

        res = shrink_input({'s': 'hello 🚀 world', 'unused': 12345}, key_a, oracle, max_evals=200)
        self.assertEqual(oracle(res.minimized), key_a)
        self.assertEqual(res.minimized, {'s': '🚀'})


if __name__ == '__main__':
    unittest.main()
