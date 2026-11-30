"""Type-aware edge mutation with boundary controls, plus random mutations for coverage growth.

Given a clean base input and its inferred shape, `generate_edge_mutations` mutates one
field at a time through a fixed, language-agnostic edge list (numbers, strings, lists,
dicts, missing/extra keys, wrong types) with controls on each side of each boundary.
`mutate_random` applies a single randomized mutation for coverage-guided corpus growth.
"""
from __future__ import annotations

import copy
import math
import random
from typing import Any

from .shape import generate_valid

# Fixed, language-agnostic numeric edge values with controls on each side of each boundary.
NUMBER_EDGES: tuple[tuple[str, int | float], ...] = (
    # Around 0
    ('zero_minus_1', -1),
    ('zero', 0),
    ('zero_plus_1', 1),
    # Negatives
    ('neg_small', -2),
    ('neg_10', -10),
    ('neg_100', -100),
    # Base-10 threshold controls (9/10/11, 99/100/101, 999/1000/1001)
    ('ten_minus_1', 9),
    ('ten', 10),
    ('ten_plus_1', 11),
    ('hundred_minus_1', 99),
    ('hundred', 100),
    ('hundred_plus_1', 101),
    ('thousand_minus_1', 999),
    ('thousand', 1000),
    ('thousand_plus_1', 1001),
    # 32-bit boundaries with controls
    ('i32_max', 2**31 - 1),
    ('i32_over', 2**31),
    ('i32_min', -(2**31)),
    ('i32_under', -(2**31) - 1),
    ('u32_max', 2**32 - 1),
    ('u32_over', 2**32),
    # IEEE-754 2^53 safe integer boundaries with controls on each side
    ('safe_int_minus_1', 2**53 - 2),
    ('safe_int_max', 2**53 - 1),
    ('two_pow_53', 2**53),
    ('safe_int_plus_1', 2**53 + 1),
    ('safe_int_plus_2', 2**53 + 2),
    ('neg_safe_int_max', -(2**53 - 1)),
    ('neg_safe_int_over', -(2**53 + 1)),
    # Very large / exponent-notation thresholds (1e20 vs 1e21) with controls
    ('large_1e15', 10**15),
    ('large_1e16', 10**16),
    ('exp_below_1', 10**20 - 1),
    ('exp_1e20', 10**20),
    ('exp_below_21', 10**21 - 1),
    ('exp_1e21', 10**21),
    ('exp_1e22', 10**22),
    ('exp_1e25', 10**25),
    ('float_1e20', 1e20),
    ('float_1e21', 1e21),
    ('float_max_ish', 1e308),
    # Very small numbers with controls
    ('small_1e_6', 1e-6),
    ('small_1e_7', 1e-7),
    ('small_1e_10', 1e-10),
    ('small_min_normal', 1e-308),
    ('neg_zero', -0.0),
    # Non-finite IEEE-754 values
    ('nan', float('nan')),
    ('pos_inf', float('inf')),
    ('neg_inf', float('-inf')),
    # Rounding ties (half-way values: odd/even, small/large, int/float)
    ('tie_0_5', 0.5),
    ('tie_1_5', 1.5),
    ('tie_2_5', 2.5),
    ('tie_3_5', 3.5),
    ('tie_neg_0_5', -0.5),
    ('tie_neg_1_5', -1.5),
    ('tie_neg_2_5', -2.5),
    ('tie_dec_1_005', 1.005),
    ('tie_dec_2_675', 2.675),
    ('tie_int_5', 5),
    ('tie_int_15', 15),
    ('tie_int_25', 25),
    ('tie_int_150', 150),
    ('tie_int_250', 250),
    ('tie_int_500', 500),
    ('tie_int_1005', 1005),
    ('tie_large_1e12_5', 10**12 + 5),
    ('tie_large_1e15_5', 10**15 + 5),
    ('tie_large_1e15_15', 10**15 + 15),
    ('tie_large_1e16_5', 10**16 + 5),
    ('tie_float_1e12_half', 1e12 + 0.5),
    ('tie_float_1e15_half', 1e15 + 0.5),
)

NUMBER_WRONG_TYPES: tuple[tuple[str, Any], ...] = (
    ('wrong_str_num', '42'),
    ('wrong_str_alpha', 'abc'),
    ('wrong_bool_true', True),
    ('wrong_bool_false', False),
    ('wrong_null', None),
    ('wrong_list', []),
    ('wrong_dict', {}),
)

STRING_EDGES: tuple[tuple[str, str], ...] = (
    ('empty', ''),
    ('single_space', ' '),
    ('spaces', '   '),
    ('very_long_1k', 'a' * 1024),
    ('very_long_4k', 'x' * 4096),
    ('non_bmp_rocket', '🚀'),
    ('non_bmp_clef', '𝄞'),
    ('non_bmp_mixed', 'a🚀b'),
    ('unicode_accent', 'café'),
    ('unicode_sharp_s', 'ß'),
    ('null_byte', 'a\u0000b'),
    ('embedded_newline', 'a\nb'),
    ('quotes_escapes', '"\'\\'),
    ('str_zero', '0'),
    ('str_neg', '-1'),
    ('str_int', '123'),
    ('str_nan', 'NaN'),
    ('str_inf', 'Infinity'),
    ('str_null', 'null'),
    ('str_true', 'true'),
)

STRING_WRONG_TYPES: tuple[tuple[str, Any], ...] = (
    ('wrong_int_0', 0),
    ('wrong_int_123', 123),
    ('wrong_bool_true', True),
    ('wrong_bool_false', False),
    ('wrong_null', None),
    ('wrong_list', []),
    ('wrong_dict', {}),
)

BOOL_EDGES: tuple[tuple[str, Any], ...] = (
    ('bool_true', True),
    ('bool_false', False),
    ('wrong_int_0', 0),
    ('wrong_int_1', 1),
    ('wrong_str_true', 'true'),
    ('wrong_str_false', 'false'),
    ('wrong_null', None),
)

CONTAINER_WRONG_TYPES: tuple[tuple[str, Any], ...] = (
    ('wrong_null', None),
    ('wrong_str', 'str'),
    ('wrong_int', 0),
    ('wrong_bool', True),
)


def _set_at_path(root: Any, path: tuple[str | int, ...], value: Any) -> Any:
    """Return a deep copy of root with the element at path replaced by value."""
    cloned = copy.deepcopy(root)
    if not path:
        return copy.deepcopy(value)
    cur = cloned
    for step in path[:-1]:
        cur = cur[step]
    cur[path[-1]] = copy.deepcopy(value)
    return cloned


def _delete_at_path(root: Any, path: tuple[str | int, ...]) -> Any:
    """Return a deep copy of root with the dict key at path removed."""
    cloned = copy.deepcopy(root)
    cur = cloned
    for step in path[:-1]:
        cur = cur[step]
    del cur[path[-1]]
    return cloned


def _shape_at_path(shape: dict[str, Any] | None, path: tuple[str | int, ...]) -> dict[str, Any] | None:
    cur = shape
    for step in path:
        if cur is None:
            return None
        if isinstance(step, int):
            arr = cur.get('list')
            cur = arr.get('item') if isinstance(arr, dict) else None
        else:
            obj = cur.get('dict')
            keys = obj.get('keys', {}) if isinstance(obj, dict) else {}
            entry = keys.get(step)
            cur = entry.get('shape') if isinstance(entry, dict) else None
    return cur


def _format_path(path: tuple[str | int, ...]) -> str:
    if not path:
        return '<root>'
    parts: list[str] = []
    for step in path:
        if isinstance(step, int):
            if parts:
                parts[-1] = f'{parts[-1]}[{step}]'
            else:
                parts.append(f'[{step}]')
        else:
            parts.append(step)
    return '.'.join(parts)


def _walk_targets(
    value: Any,
    shape: dict[str, Any] | None,
    path: tuple[str | int, ...] = (),
) -> list[tuple[tuple[str | int, ...], Any, dict[str, Any] | None]]:
    """Collect concrete (path, current_value, shape_node) targets from a base value."""
    targets: list[tuple[tuple[str | int, ...], Any, dict[str, Any] | None]] = [(path, value, shape)]
    if isinstance(value, dict):
        obj_keys = (shape or {}).get('dict', {}).get('keys', {})
        for k in sorted(value.keys()):
            child_shape = obj_keys.get(k, {}).get('shape') if isinstance(obj_keys, dict) else None
            targets.extend(_walk_targets(value[k], child_shape, path + (k,)))
    elif isinstance(value, list) and value:
        item_shape = (shape or {}).get('list', {}).get('item')
        # Mutate first element, and last element if distinct, to avoid redundant O(len) blowup.
        indices = [0] if len(value) == 1 else [0, len(value) - 1]
        for idx in indices:
            targets.extend(_walk_targets(value[idx], item_shape, path + (idx,)))
    return targets


def _number_candidates(current: Any, node_shape: dict[str, Any] | None) -> list[tuple[str, Any]]:
    cands: list[tuple[str, Any]] = []
    # Observed shape range controls (min-1, min, min+1, max-1, max, max+1)
    if node_shape and 'number' in node_shape:
        num = node_shape['number']
        lo, hi = num['min'], num['max']
        if isinstance(lo, (int, float)) and math.isfinite(lo):
            cands.extend([
                ('range_min_minus_1', lo - 1),
                ('range_min', lo),
                ('range_min_plus_1', lo + 1),
            ])
        if isinstance(hi, (int, float)) and math.isfinite(hi):
            cands.extend([
                ('range_max_minus_1', hi - 1),
                ('range_max', hi),
                ('range_max_plus_1', hi + 1),
            ])
    if isinstance(current, (int, float)) and not isinstance(current, bool) and math.isfinite(current) and current != 0:
        cands.append(('neg_orig', -current))
    cands.extend(NUMBER_EDGES)
    cands.extend(NUMBER_WRONG_TYPES)
    return cands


def _string_candidates(current: Any, node_shape: dict[str, Any] | None) -> list[tuple[str, Any]]:
    cands: list[tuple[str, Any]] = []
    if isinstance(current, str) and current:
        cands.extend([
            ('pad_spaces', f' {current} '),
            ('pad_tabs_nl', f'\t{current}\n'),
            ('case_lower', current.lower()),
            ('case_upper', current.upper()),
            ('case_swap', current.swapcase()),
            ('case_title', current.title()),
        ])
    elif node_shape and 'string' in node_shape and node_shape['string'].get('samples'):
        sample = node_shape['string']['samples'][0]
        if sample:
            cands.extend([
                ('pad_spaces', f' {sample} '),
                ('case_lower', sample.lower()),
                ('case_upper', sample.upper()),
            ])
    cands.extend(STRING_EDGES)
    cands.extend(STRING_WRONG_TYPES)
    return cands


def _primary_type(current: Any, node_shape: dict[str, Any] | None) -> str:
    if isinstance(current, bool):
        return 'bool'
    if isinstance(current, (int, float)):
        return 'number'
    if isinstance(current, str):
        return 'str'
    if isinstance(current, list):
        return 'list'
    if isinstance(current, dict):
        return 'dict'
    # Current value is None: infer intended non-null type from shape.
    if node_shape:
        types = {k: v for k, v in node_shape.get('types', {}).items() if k != 'null'}
        if types:
            best = max(types.items(), key=lambda kv: kv[1])[0]
            if best in ('int', 'float'):
                return 'number'
            return best
    return 'null'


def generate_edge_mutations(
    base: Any,
    shape: dict[str, Any] | None = None,
    *,
    include_wrong_types: bool = True,
) -> list[tuple[Any, str]]:
    """Generate systematic single-field edge mutations of `base` with boundary controls.

    Returns a list of `(mutated_value, label)` pairs where `label` identifies the mutated
    field path and edge category (e.g. `items[0].qty:safe_int_plus_1`).
    """
    out: list[tuple[Any, str]] = []
    for path, current, node_shape in _walk_targets(base, shape):
        pstr = _format_path(path)
        ptype = _primary_type(current, node_shape)

        if ptype == 'number':
            for label, val in _number_candidates(current, node_shape):
                if not include_wrong_types and label.startswith('wrong_'):
                    continue
                out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))

        elif ptype == 'str':
            for label, val in _string_candidates(current, node_shape):
                if not include_wrong_types and label.startswith('wrong_'):
                    continue
                out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))

        elif ptype == 'bool':
            for label, val in BOOL_EDGES:
                if not include_wrong_types and label.startswith('wrong_'):
                    continue
                out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))

        elif ptype == 'list' and isinstance(current, list):
            out.append((_set_at_path(base, path, []), f'{pstr}:empty_list'))
            if current:
                first = current[0]
                out.append((_set_at_path(base, path, [copy.deepcopy(first)]), f'{pstr}:single_elem'))
                out.append((_set_at_path(base, path, [copy.deepcopy(first), copy.deepcopy(first)]), f'{pstr}:dup_elem'))
                out.append((_set_at_path(base, path, [copy.deepcopy(first) for _ in range(25)]), f'{pstr}:long_list'))
            if include_wrong_types:
                for label, val in CONTAINER_WRONG_TYPES:
                    out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))
                out.append((_set_at_path(base, path, {}), f'{pstr}:wrong_dict'))

        elif ptype == 'dict' and isinstance(current, dict):
            # Missing keys (one at a time)
            for k in sorted(current.keys()):
                out.append((_delete_at_path(base, path + (k,)), f'{pstr}.{k}:missing_key'))
                if current[k] is not None:
                    out.append((_set_at_path(base, path + (k,), None), f'{pstr}.{k}:null_key'))
            # Extra unexpected keys
            with_extra = copy.deepcopy(current)
            with_extra['__extra__'] = 1
            out.append((_set_at_path(base, path, with_extra), f'{pstr}:extra_key'))
            with_proto = copy.deepcopy(current)
            with_proto['__proto__'] = {}
            out.append((_set_at_path(base, path, with_proto), f'{pstr}:extra_proto_key'))
            # Empty object
            if current:
                out.append((_set_at_path(base, path, {}), f'{pstr}:empty_dict'))
            if include_wrong_types:
                for label, val in CONTAINER_WRONG_TYPES:
                    out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))
                out.append((_set_at_path(base, path, []), f'{pstr}:wrong_list'))

        elif ptype == 'null':
            if include_wrong_types:
                for label, val in (('nonnull_str', 'x'), ('nonnull_int', 0), ('nonnull_dict', {}), ('nonnull_list', [])):
                    out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))

    return out


def mutate_random(
    base: Any,
    shape: dict[str, Any],
    rng: random.Random,
    *,
    corpus: list[Any] | None = None,
    dictionary: dict[str, list[Any]] | None = None,
) -> Any:
    """Apply a single randomized mutation to `base` for coverage-guided fuzzing."""
    targets = _walk_targets(base, shape)
    # Prefer leaf/non-root targets most of the time.
    non_root = [t for t in targets if t[0]]
    pool = non_root if non_root and rng.random() < 0.9 else targets
    path, current, node_shape = rng.choice(pool)
    ptype = _primary_type(current, node_shape)

    # Occasional crossover from another corpus entry on the same path.
    if corpus and len(corpus) > 1 and path and rng.random() < 0.15:
        donor = rng.choice(corpus)
        try:
            cur = donor
            for step in path:
                cur = cur[step]
            return _set_at_path(base, path, cur)
        except (KeyError, IndexError, TypeError):
            pass

    if ptype == 'number':
        mode = rng.random()
        num_dict = (dictionary or {}).get('numbers', [])
        if num_dict and mode < 0.25:
            val = rng.choice(num_dict)
            # Apply ±1 boundary control around dictionary constants half the time.
            if isinstance(val, int) and rng.random() < 0.5:
                val = val + rng.choice([-1, 0, 1])
            return _set_at_path(base, path, val)
        if mode < 0.55:
            _, val = rng.choice(NUMBER_EDGES)
            return _set_at_path(base, path, val)
        if mode < 0.85 and isinstance(current, (int, float)) and not isinstance(current, bool) and math.isfinite(current):
            op = rng.choice(['add1', 'sub1', 'neg', 'mul2', 'div2', 'mul10', 'rand_small'])
            if op == 'add1':
                val = current + 1
            elif op == 'sub1':
                val = current - 1
            elif op == 'neg':
                val = -current
            elif op == 'mul2':
                val = current * 2
            elif op == 'div2':
                val = current // 2 if isinstance(current, int) else current / 2.0
            elif op == 'mul10':
                val = current * 10
            else:
                val = rng.randint(-10, 50)
            return _set_at_path(base, path, val)
        if node_shape:
            return _set_at_path(base, path, generate_valid(node_shape, rng))
        return _set_at_path(base, path, rng.choice(NUMBER_WRONG_TYPES)[1])

    if ptype == 'str':
        mode = rng.random()
        str_dict = (dictionary or {}).get('strings', [])
        if str_dict and mode < 0.35:
            val = rng.choice(str_dict)
            if rng.random() < 0.3:
                val = rng.choice([val.lower(), val.upper(), f' {val} '])
            return _set_at_path(base, path, val)
        if mode < 0.65:
            _, val = rng.choice(_string_candidates(current, node_shape))
            return _set_at_path(base, path, val)
        if node_shape:
            return _set_at_path(base, path, generate_valid(node_shape, rng))
        return _set_at_path(base, path, '')

    if ptype == 'list' and isinstance(current, list):
        op = rng.choice(['empty', 'drop', 'dup', 'append', 'wrong'])
        if op == 'empty':
            return _set_at_path(base, path, [])
        if op == 'drop' and current:
            nxt = copy.deepcopy(current)
            nxt.pop(rng.randrange(len(nxt)))
            return _set_at_path(base, path, nxt)
        if op == 'dup' and current:
            nxt = copy.deepcopy(current)
            nxt.append(copy.deepcopy(rng.choice(nxt)))
            return _set_at_path(base, path, nxt)
        if op == 'append' and node_shape and 'list' in node_shape:
            nxt = copy.deepcopy(current)
            nxt.append(generate_valid(node_shape['list']['item'], rng))
            return _set_at_path(base, path, nxt)
        return _set_at_path(base, path, rng.choice(CONTAINER_WRONG_TYPES)[1])

    if ptype == 'dict' and isinstance(current, dict):
        op = rng.choice(['drop_key', 'null_key', 'extra_key', 'regen_key'])
        if op == 'drop_key' and current:
            k = rng.choice(list(current.keys()))
            return _delete_at_path(base, path + (k,))
        if op == 'null_key' and current:
            k = rng.choice(list(current.keys()))
            return _set_at_path(base, path + (k,), None)
        if op == 'extra_key':
            nxt = copy.deepcopy(current)
            nxt['__extra__'] = 1
            return _set_at_path(base, path, nxt)
        if node_shape and current:
            k = rng.choice(list(current.keys()))
            child_shape = node_shape.get('dict', {}).get('keys', {}).get(k, {}).get('shape')
            if child_shape:
                return _set_at_path(base, path + (k,), generate_valid(child_shape, rng))
        return copy.deepcopy(base)

    if node_shape:
        return _set_at_path(base, path, generate_valid(node_shape, rng))
    return copy.deepcopy(base)
