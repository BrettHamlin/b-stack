"""Type-aware edge mutation with boundary controls, plus random mutations for coverage growth.

Supports two sweep tiers:
  - valid: type-preserving boundary values within the inferred shape (main sweep).
  - malformed: wrong types, missing/extra keys, NaN/Infinity, and non-dict roots
    (separate directed-style sweep).
  - all: both valid and malformed mutations combined.
"""
from __future__ import annotations

import copy
import math
import random
from typing import Any

from .shape import generate_valid, matches_shape

# ---------------------------------------------------------------------------
# Generic edge tables (one place, one comment per entry).
# ---------------------------------------------------------------------------

# Integer edge values with controls on each side of every boundary.
INT_EDGES: tuple[tuple[str, int], ...] = (
    ('zero_minus_1', -1),                     # negative control below zero
    ('zero', 0),                              # additive identity / falsy boundary
    ('zero_plus_1', 1),                       # positive control above zero
    ('neg_small', -2),                        # small even negative
    ('neg_10', -10),                          # negative base-10 boundary
    ('neg_100', -100),                        # negative hundred boundary
    ('ten_minus_1', 9),                       # base-10 threshold control below 10
    ('ten', 10),                              # base-10 threshold 10
    ('ten_plus_1', 11),                       # base-10 threshold control above 10
    ('hundred_minus_1', 99),                  # base-10 threshold control below 100
    ('hundred', 100),                         # base-10 threshold 100
    ('hundred_plus_1', 101),                  # base-10 threshold control above 100
    ('thousand_minus_1', 999),                # thousands-separator control below 1000
    ('thousand', 1000),                       # thousands-separator threshold 1000
    ('thousand_plus_1', 1001),                # thousands-separator control above 1000
    ('i32_max', 2**31 - 1),                   # signed 32-bit max
    ('i32_over', 2**31),                      # signed 32-bit overflow control
    ('i32_min', -(2**31)),                    # signed 32-bit min
    ('i32_under', -(2**31) - 1),              # signed 32-bit underflow control
    ('u32_max', 2**32 - 1),                   # unsigned 32-bit max
    ('u32_over', 2**32),                      # unsigned 32-bit overflow control
    ('safe_int_minus_1', 2**53 - 2),          # IEEE-754 safe integer control below max
    ('safe_int_max', 2**53 - 1),              # IEEE-754 Number.MAX_SAFE_INTEGER
    ('two_pow_53', 2**53),                    # first even integer at 2^53 boundary
    ('safe_int_plus_1', 2**53 + 1),           # first integer unrepresentable in float64
    ('safe_int_plus_2', 2**53 + 2),           # control above 2^53 + 1
    ('neg_safe_int_max', -(2**53 - 1)),       # negative IEEE-754 safe integer limit
    ('neg_safe_int_over', -(2**53 + 1)),      # negative integer unrepresentable in float64
    ('large_1e15', 10**15),                   # large integer below 2^53 (~1e15)
    ('large_1e16', 10**16),                   # large integer above 2^53 (~1e16)
    ('exp_below_1', 10**20 - 1),              # control below 1e20
    ('exp_1e20', 10**20),                     # control below JS 1e21 exponent threshold
    ('exp_below_21', 10**21 - 1),             # control just below 1e21 exponent threshold
    ('exp_1e21', 10**21),                     # JS Number.toString exponent notation threshold
    ('exp_1e22', 10**22),                     # above exponent notation threshold
    ('exp_1e25', 10**25),                     # arbitrary-precision integer past float64 digits
    # Signed integer rounding ties (scaled half-way values, even/odd floors, small & large).
    ('tie_int_neg_1005', -1005),              # negative scaled tie (odd floor at /10)
    ('tie_int_neg_500', -500),                # negative scaled tie (even floor at /1000)
    ('tie_int_neg_250', -250),                # negative scaled tie at /100
    ('tie_int_neg_150', -150),                # negative scaled tie (odd floor at /100)
    ('tie_int_neg_25', -25),                  # negative small tie (odd floor at /10)
    ('tie_int_neg_15', -15),                  # negative small tie (even floor at /10)
    ('tie_int_neg_5', -5),                    # negative half-step tie (-0.5 at /10)
    ('tie_int_5', 5),                         # positive half-step tie (0.5 at /10)
    ('tie_int_15', 15),                       # positive small tie (odd floor at /10)
    ('tie_int_25', 25),                       # positive small tie (even floor at /10)
    ('tie_int_150', 150),                     # positive scaled tie (odd floor at /100)
    ('tie_int_250', 250),                     # positive scaled tie (even floor at /100)
    ('tie_int_500', 500),                     # positive scaled tie at /1000
    ('tie_int_1005', 1005),                   # positive scaled tie above 1000
    ('tie_large_neg_1e12_5', -(10**12 + 5)),  # large negative tie (even floor)
    ('tie_large_neg_1e12_15', -(10**12 + 15)),  # large negative tie (odd floor)
    ('tie_large_1e12_5', 10**12 + 5),         # large positive tie (even floor)
    ('tie_large_1e12_15', 10**12 + 15),       # large positive tie (odd floor)
    ('tie_large_neg_1e15_5', -(10**15 + 5)),  # near-2^53 negative tie (even floor)
    ('tie_large_neg_1e15_15', -(10**15 + 15)),  # near-2^53 negative tie (odd floor)
    ('tie_large_1e15_5', 10**15 + 5),         # near-2^53 positive tie (even floor)
    ('tie_large_1e15_15', 10**15 + 15),       # near-2^53 positive tie (odd floor)
    ('tie_large_1e16_5', 10**16 + 5),         # above-2^53 scaled tie
)

# Finite float edge values (included in valid tier for float fields, malformed tier for int-only fields).
FLOAT_EDGES: tuple[tuple[str, float], ...] = (
    ('float_1e20', 1e20),                     # float control below 1e21 exponent threshold
    ('float_1e21', 1e21),                     # float at 1e21 exponent threshold
    ('float_max_ish', 1e308),                 # near IEEE-754 max finite double
    ('small_1e_6', 1e-6),                     # float control above 1e-7 exponent threshold
    ('small_1e_7', 1e-7),                     # JS Number.toString small exponent threshold
    ('small_1e_10', 1e-10),                   # very small positive float
    ('small_min_normal', 1e-308),             # near IEEE-754 min normal double
    ('neg_zero', -0.0),                       # IEEE-754 negative zero
    # Rounding ties on both sides of zero with even and odd floors (small & large).
    ('tie_neg_3_5', -3.5),                    # negative odd-floor half tie (-4 vs -3)
    ('tie_neg_2_5', -2.5),                    # negative even-floor half tie (-2 vs -2)
    ('tie_neg_1_5', -1.5),                    # negative odd-floor half tie (-2 vs -1)
    ('tie_neg_0_5', -0.5),                    # negative even-floor half tie (0 vs 0)
    ('tie_0_5', 0.5),                         # positive even-floor half tie (0 vs 1)
    ('tie_1_5', 1.5),                         # positive odd-floor half tie (2 vs 2)
    ('tie_2_5', 2.5),                         # positive even-floor half tie (2 vs 3)
    ('tie_3_5', 3.5),                         # positive odd-floor half tie (4 vs 4)
    ('tie_dec_1_005', 1.005),                 # binary float representation tie at 2 decimals
    ('tie_dec_2_675', 2.675),                 # binary float representation tie at 2 decimals
    ('tie_float_neg_1e12_even', -(1e12 + 0.5)),  # large negative half tie (even floor)
    ('tie_float_neg_1e12_odd', -(1e12 - 0.5)),   # large negative half tie (odd floor)
    ('tie_float_1e12_odd', 1e12 - 0.5),          # large positive half tie (odd floor)
    ('tie_float_1e12_even', 1e12 + 0.5),         # large positive half tie (even floor)
    ('tie_float_neg_1e15_half', -(1e15 + 0.5)),  # near-2^53 negative half tie
    ('tie_float_1e15_half', 1e15 + 0.5),         # near-2^53 positive half tie
)

# Non-finite IEEE-754 values (malformed tier: invalid strict JSON, breaks JSON.parse).
NON_FINITE_EDGES: tuple[tuple[str, float], ...] = (
    ('nan', float('nan')),                    # IEEE-754 NaN
    ('pos_inf', float('inf')),                # IEEE-754 +Infinity
    ('neg_inf', float('-inf')),               # IEEE-754 -Infinity
)

# Combined numeric edges for callers that want the full flat list.
NUMBER_EDGES: tuple[tuple[str, int | float], ...] = INT_EDGES + FLOAT_EDGES + NON_FINITE_EDGES

# Wrong-type replacements for numeric fields (malformed tier).
NUMBER_WRONG_TYPES: tuple[tuple[str, Any], ...] = (
    ('wrong_str_num', '42'),                  # numeric string where number expected
    ('wrong_str_float', '10.7'),              # decimal string where number expected
    ('wrong_str_alpha', 'abc'),               # non-numeric string where number expected
    ('wrong_bool_true', True),                # boolean true where number expected
    ('wrong_bool_false', False),              # boolean false where number expected
    ('wrong_null', None),                     # null where number expected
    ('wrong_list', []),                       # empty array where number expected
    ('wrong_dict', {}),                       # empty object where number expected
)

# Unicode whitespace and invisible characters (applied leading, trailing, and standalone).
UNICODE_WHITESPACE_CHARS: tuple[tuple[str, str], ...] = (
    ('u_feff', '\ufeff'),                     # U+FEFF BOM / zero-width no-break space
    ('u_00a0', '\u00a0'),                     # U+00A0 non-breaking space
    ('u_200b', '\u200b'),                     # U+200B zero-width space
    ('u_2028', '\u2028'),                     # U+2028 Unicode line separator
    ('u_3000', '\u3000'),                     # U+3000 ideographic (fullwidth) space
)

# Standalone string edge values (valid tier).
STRING_EDGES: tuple[tuple[str, str], ...] = (
    ('empty', ''),                            # empty string
    ('single_space', ' '),                    # single ASCII space
    ('spaces', '   '),                        # multiple ASCII spaces
    ('very_long_1k', 'a' * 1024),             # long ASCII string (1 KiB)
    ('very_long_4k', 'x' * 4096),             # very long ASCII string (4 KiB)
    ('non_bmp_rocket', '🚀'),                 # U+1F680 non-BMP (UTF-16 surrogate pair)
    ('non_bmp_clef', '𝄞'),                   # U+1D11E non-BMP musical symbol
    ('non_bmp_mixed', 'a🚀b'),                # ASCII mixed with non-BMP
    ('unicode_accent', 'café'),               # composed non-ASCII Latin character
    ('unicode_sharp_s', 'ß'),                 # case-folding expansion (upper -> SS)
    ('null_byte', 'a\u0000b'),                # embedded NUL byte
    ('embedded_newline', 'a\nb'),             # embedded LF newline
    ('quotes_escapes', '"\'\\'),              # quotes and backslash for repr/escaping
    ('str_zero', '0'),                        # string zero
    ('str_neg', '-1'),                        # string negative integer
    ('str_int', '123'),                       # string positive integer
    ('str_nan', 'NaN'),                       # string literal NaN
    ('str_inf', 'Infinity'),                  # string literal Infinity
    ('str_null', 'null'),                     # string literal null
    ('str_true', 'true'),                     # string literal true
)

# Wrong-type replacements for string fields (malformed tier).
STRING_WRONG_TYPES: tuple[tuple[str, Any], ...] = (
    ('wrong_int_0', 0),                       # integer zero where string expected
    ('wrong_int_123', 123),                   # positive integer where string expected
    ('wrong_bool_true', True),                # boolean true where string expected
    ('wrong_bool_false', False),              # boolean false where string expected
    ('wrong_null', None),                     # null where string expected
    ('wrong_list', []),                       # empty array where string expected
    ('wrong_dict', {}),                       # empty object where string expected
)

# Boolean edges split by tier.
BOOL_VALID_EDGES: tuple[tuple[str, bool], ...] = (
    ('bool_true', True),                      # boolean true
    ('bool_false', False),                    # boolean false
)

BOOL_WRONG_TYPES: tuple[tuple[str, Any], ...] = (
    ('wrong_int_0', 0),                       # integer zero where bool expected
    ('wrong_int_1', 1),                       # integer one where bool expected
    ('wrong_str_true', 'true'),               # string true where bool expected
    ('wrong_str_false', 'false'),             # string false where bool expected
    ('wrong_null', None),                     # null where bool expected
)

BOOL_EDGES: tuple[tuple[str, Any], ...] = BOOL_VALID_EDGES + BOOL_WRONG_TYPES

# Wrong-type replacements for list/dict containers (malformed tier).
CONTAINER_WRONG_TYPES: tuple[tuple[str, Any], ...] = (
    ('wrong_null', None),                     # null where container expected
    ('wrong_str', 'str'),                     # string where container expected
    ('wrong_int', 0),                         # integer where container expected
    ('wrong_bool', True),                     # boolean where container expected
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
        indices = [0] if len(value) == 1 else [0, len(value) - 1]
        for idx in indices:
            targets.extend(_walk_targets(value[idx], item_shape, path + (idx,)))
    return targets


def _is_int_only(current: Any, node_shape: dict[str, Any] | None) -> bool:
    if node_shape and 'number' in node_shape:
        return bool(node_shape['number'].get('int_only', False))
    return isinstance(current, int) and not isinstance(current, bool)


def _number_candidates(
    current: Any,
    node_shape: dict[str, Any] | None,
    *,
    tier: str,
) -> list[tuple[str, Any]]:
    int_only = _is_int_only(current, node_shape)
    valid_cands: list[tuple[str, Any]] = []
    if node_shape and 'number' in node_shape:
        num = node_shape['number']
        lo, hi = num['min'], num['max']
        if isinstance(lo, (int, float)) and math.isfinite(lo):
            valid_cands.extend([
                ('range_min_minus_1', lo - 1),
                ('range_min', lo),
                ('range_min_plus_1', lo + 1),
            ])
        if isinstance(hi, (int, float)) and math.isfinite(hi):
            valid_cands.extend([
                ('range_max_minus_1', hi - 1),
                ('range_max', hi),
                ('range_max_plus_1', hi + 1),
            ])
    if isinstance(current, (int, float)) and not isinstance(current, bool) and math.isfinite(current) and current != 0:
        valid_cands.append(('neg_orig', -current))
    if not int_only:
        valid_cands.extend(FLOAT_EDGES)
    valid_cands.extend(INT_EDGES)

    malformed_cands: list[tuple[str, Any]] = []
    if int_only:
        malformed_cands.extend(FLOAT_EDGES)
    malformed_cands.extend(NON_FINITE_EDGES)
    malformed_cands.extend(NUMBER_WRONG_TYPES)

    if tier == 'valid':
        return valid_cands
    if tier == 'malformed':
        return malformed_cands
    return valid_cands + malformed_cands


def _string_candidates(
    current: Any,
    node_shape: dict[str, Any] | None,
    *,
    tier: str,
) -> list[tuple[str, Any]]:
    valid_cands: list[tuple[str, Any]] = []
    anchor = current if isinstance(current, str) and current else None
    if anchor is None and node_shape and 'string' in node_shape and node_shape['string'].get('samples'):
        anchor = node_shape['string']['samples'][0] or None

    if anchor:
        valid_cands.extend([
            ('pad_spaces', f' {anchor} '),
            ('pad_tabs_nl', f'\t{anchor}\n'),
            ('case_lower', anchor.lower()),
            ('case_upper', anchor.upper()),
            ('case_swap', anchor.swapcase()),
            ('case_title', anchor.title()),
        ])
        for u_name, ch in UNICODE_WHITESPACE_CHARS:
            valid_cands.append((f'lead_{u_name}', f'{ch}{anchor}'))
            valid_cands.append((f'trail_{u_name}', f'{anchor}{ch}'))

    for u_name, ch in UNICODE_WHITESPACE_CHARS:
        valid_cands.append((f'only_{u_name}', ch))
    valid_cands.extend(STRING_EDGES)

    if tier == 'valid':
        return valid_cands
    if tier == 'malformed':
        return list(STRING_WRONG_TYPES)
    return valid_cands + list(STRING_WRONG_TYPES)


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
    tier: str = 'all',
) -> list[tuple[Any, str]]:
    """Generate systematic single-field edge mutations of `base` with boundary controls.

    `tier` controls which mutations are emitted:
      - 'valid': type-preserving boundary values within the inferred shape.
      - 'malformed': wrong types, missing required keys, extra keys, NaN/Infinity, non-dict roots.
      - 'all': both valid and malformed mutations.
    """
    if tier not in ('valid', 'malformed', 'all'):
        raise ValueError(f'unknown tier {tier!r}; expected valid, malformed, or all')

    out: list[tuple[Any, str]] = []
    for path, current, node_shape in _walk_targets(base, shape):
        pstr = _format_path(path)
        ptype = _primary_type(current, node_shape)

        if ptype == 'number':
            for label, val in _number_candidates(current, node_shape, tier=tier):
                out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))

        elif ptype == 'str':
            for label, val in _string_candidates(current, node_shape, tier=tier):
                out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))

        elif ptype == 'bool':
            cands = BOOL_VALID_EDGES if tier == 'valid' else (BOOL_WRONG_TYPES if tier == 'malformed' else BOOL_EDGES)
            for label, val in cands:
                out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))

        elif ptype == 'list' and isinstance(current, list):
            if tier in ('valid', 'all'):
                min_len = int((node_shape or {}).get('list', {}).get('min_len', 0))
                if min_len == 0:
                    out.append((_set_at_path(base, path, []), f'{pstr}:empty_list'))
                if current:
                    first = current[0]
                    out.append((_set_at_path(base, path, [copy.deepcopy(first)]), f'{pstr}:single_elem'))
                    out.append((_set_at_path(base, path, [copy.deepcopy(first), copy.deepcopy(first)]), f'{pstr}:dup_elem'))
                    out.append((_set_at_path(base, path, [copy.deepcopy(first) for _ in range(25)]), f'{pstr}:long_list'))
            if tier in ('malformed', 'all'):
                min_len = int((node_shape or {}).get('list', {}).get('min_len', 0))
                if min_len > 0:
                    out.append((_set_at_path(base, path, []), f'{pstr}:empty_list'))
                for label, val in CONTAINER_WRONG_TYPES:
                    out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))
                out.append((_set_at_path(base, path, {}), f'{pstr}:wrong_dict'))

        elif ptype == 'dict' and isinstance(current, dict):
            obj_keys = (node_shape or {}).get('dict', {}).get('keys', {})
            for k in sorted(current.keys()):
                key_meta = obj_keys.get(k, {}) if isinstance(obj_keys, dict) else {}
                is_optional = bool(key_meta.get('optional', False))
                key_types = key_meta.get('shape', {}).get('types', {}) if isinstance(key_meta, dict) else {}
                is_nullable = 'null' in key_types

                if is_optional and tier in ('valid', 'all'):
                    out.append((_delete_at_path(base, path + (k,)), f'{pstr}.{k}:optional_absent'))
                elif not is_optional and tier in ('malformed', 'all'):
                    out.append((_delete_at_path(base, path + (k,)), f'{pstr}.{k}:missing_key'))

                if current[k] is not None:
                    if is_nullable and tier in ('valid', 'all'):
                        out.append((_set_at_path(base, path + (k,), None), f'{pstr}.{k}:null_allowed'))
                    elif not is_nullable and tier in ('malformed', 'all'):
                        out.append((_set_at_path(base, path + (k,), None), f'{pstr}.{k}:null_key'))

            if tier in ('malformed', 'all'):
                with_extra = copy.deepcopy(current)
                with_extra['__extra__'] = 1
                out.append((_set_at_path(base, path, with_extra), f'{pstr}:extra_key'))
                with_proto = copy.deepcopy(current)
                with_proto['__proto__'] = {}
                out.append((_set_at_path(base, path, with_proto), f'{pstr}:extra_proto_key'))
                if current:
                    out.append((_set_at_path(base, path, {}), f'{pstr}:empty_dict'))
                for label, val in CONTAINER_WRONG_TYPES:
                    out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))
                out.append((_set_at_path(base, path, []), f'{pstr}:wrong_list'))

        elif ptype == 'null':
            if tier in ('malformed', 'all'):
                for label, val in (('nonnull_str', 'x'), ('nonnull_int', 0), ('nonnull_dict', {}), ('nonnull_list', [])):
                    out.append((_set_at_path(base, path, val), f'{pstr}:{label}'))

    return out


def _is_constrained_string(node_shape: dict[str, Any] | None) -> bool:
    """True for enum-like or pattern-constrained strings that boundary length/pair mutations should skip."""
    if not node_shape:
        return False
    if 'hint_enum' in node_shape:
        return True
    st = node_shape.get('string')
    if not isinstance(st, dict):
        return False
    if st.get('pattern') is not None:
        return True
    # Only treat inferred is_enum as constrained when values actually repeated across samples;
    # small sample sets trigger shape.py's distinct <= 12 rule even for free-form strings.
    if st.get('is_enum') and int(st.get('total', 0)) > len(st.get('samples', [])):
        return True
    return False


def _set_two_paths(
    root: Any,
    path1: tuple[str | int, ...],
    val1: Any,
    path2: tuple[str | int, ...],
    val2: Any,
) -> Any:
    cloned = copy.deepcopy(root)
    for path, val in ((path1, val1), (path2, val2)):
        cur = cloned
        for step in path[:-1]:
            cur = cur[step]
        cur[path[-1]] = copy.deepcopy(val)
    return cloned


def _aligned_string_leaves(
    v1: Any,
    v2: Any,
    s1: dict[str, Any] | None,
    s2: dict[str, Any] | None,
    rel: tuple[str | int, ...] = (),
) -> list[tuple[tuple[str | int, ...], dict[str, Any] | None, dict[str, Any] | None]]:
    """Find aligned non-constrained string leaves in two same-shaped sibling subtrees."""
    if isinstance(v1, str) and isinstance(v2, str):
        if _is_constrained_string(s1) or _is_constrained_string(s2):
            return []
        return [(rel, s1, s2)]
    if isinstance(v1, dict) and isinstance(v2, dict):
        keys1 = (s1 or {}).get('dict', {}).get('keys', {})
        keys2 = (s2 or {}).get('dict', {}).get('keys', {})
        out: list[tuple[tuple[str | int, ...], dict[str, Any] | None, dict[str, Any] | None]] = []
        for subk in sorted(set(v1.keys()) & set(v2.keys())):
            cs1 = keys1.get(subk, {}).get('shape') if isinstance(keys1, dict) else None
            cs2 = keys2.get(subk, {}).get('shape') if isinstance(keys2, dict) else None
            out.extend(_aligned_string_leaves(v1[subk], v2[subk], cs1, cs2, rel + (subk,)))
        return out
    if isinstance(v1, list) and isinstance(v2, list) and v1 and v2:
        is1 = (s1 or {}).get('list', {}).get('item')
        is2 = (s2 or {}).get('list', {}).get('item')
        return _aligned_string_leaves(v1[0], v2[0], is1, is2, rel + (0,))
    return []


def _collect_boundary_targets(
    base: Any,
    shape: dict[str, Any] | None,
    *,
    max_pairs_per_dict: int = 4,
    max_list_scan: int = 16,
) -> dict[str, list[Any]]:
    """Collect representative boundary targets deduplicated by schema path, in deterministic order."""
    buckets: dict[str, list[Any]] = {
        'numeric': [],
        'string_pair': [],
        'string_len': [],
        'list_len': [],
    }
    seen_schema: set[tuple[str, str]] = set()

    def walk(
        value: Any,
        node_shape: dict[str, Any] | None,
        path: tuple[str | int, ...],
        schema_path: str,
    ) -> None:
        if isinstance(value, bool):
            return
        if isinstance(value, (int, float)):
            key = ('numeric', schema_path)
            if key not in seen_schema:
                seen_schema.add(key)
                buckets['numeric'].append((path, value, node_shape))
            return
        if isinstance(value, str):
            if not _is_constrained_string(node_shape):
                key = ('string_len', schema_path)
                if key not in seen_schema:
                    seen_schema.add(key)
                    buckets['string_len'].append((path, value, node_shape))
            return
        if isinstance(value, list):
            key = ('list_len', schema_path)
            if key not in seen_schema:
                seen_schema.add(key)
                buckets['list_len'].append((path, value, node_shape))
            item_shape = (node_shape or {}).get('list', {}).get('item')
            child_schema = f'{schema_path}[]'
            for idx in range(min(len(value), max_list_scan)):
                walk(value[idx], item_shape, path + (idx,), child_schema)
            return
        if isinstance(value, dict):
            obj_keys = (node_shape or {}).get('dict', {}).get('keys', {})
            keys = sorted(value.keys())
            pair_count = 0
            for i, k1 in enumerate(keys):
                if pair_count >= max_pairs_per_dict:
                    break
                s1 = obj_keys.get(k1, {}).get('shape') if isinstance(obj_keys, dict) else None
                for k2 in keys[i + 1:]:
                    if pair_count >= max_pairs_per_dict:
                        break
                    s2 = obj_keys.get(k2, {}).get('shape') if isinstance(obj_keys, dict) else None
                    for rel, ls1, ls2 in _aligned_string_leaves(value[k1], value[k2], s1, s2):
                        if pair_count >= max_pairs_per_dict:
                            break
                        rel_str = '.'.join('[]' if isinstance(st, int) else st for st in rel)
                        pair_schema = f'{schema_path}:({k1},{k2}):{rel_str}'
                        pkey = ('string_pair', pair_schema)
                        if pkey not in seen_schema:
                            seen_schema.add(pkey)
                            buckets['string_pair'].append((path + (k1,) + rel, path + (k2,) + rel, ls1, ls2))
                        pair_count += 1
            for k in keys:
                child_shape = obj_keys.get(k, {}).get('shape') if isinstance(obj_keys, dict) else None
                child_schema = f'{schema_path}.{k}' if schema_path else k
                walk(value[k], child_shape, path + (k,), child_schema)

    walk(base, shape, (), '')
    return buckets


def generate_boundary_mutations(
    base: Any,
    shape: dict[str, Any] | None,
    boundary_consts: list[int],
    *,
    tier: str = 'valid',
    deltas: tuple[int, ...] = (0, 1, -1),
    max_len_const: int = 4096,
    max_list_const: int = 64,
    max_pairs_per_dict: int = 4,
) -> list[tuple[Any, str]]:
    """Generate type-preserving boundary mutations at `c`, `c+1`, `c-1` for AST comparison constants.

    Emits `c` across all targets before `c+1` and `c-1`, round-robining across target kinds and
    constants so every constant gets coverage even under tight budgets.
    """
    if tier == 'malformed':
        return []
    consts = sorted({c for c in boundary_consts if isinstance(c, int) and not isinstance(c, bool)})
    if not consts:
        return []

    buckets = _collect_boundary_targets(base, shape, max_pairs_per_dict=max_pairs_per_dict)
    max_slots = max((len(v) for v in buckets.values()), default=0)
    if max_slots == 0:
        return []

    out: list[tuple[Any, str]] = []
    kind_order = ('numeric', 'string_pair', 'string_len', 'list_len')

    def build_one(kind: str, target: Any, c: int, delta: int) -> tuple[Any, str] | None:
        k = c + delta
        tag = f'bnd_{c}' if delta == 0 else (f'bnd_{c}_plus_1' if delta > 0 else f'bnd_{c}_minus_1')
        if kind == 'numeric':
            path, cur, ns = target
            if isinstance(cur, float) and not _is_int_only(cur, ns):
                try:
                    num_val: int | float = float(k)
                except OverflowError:
                    return None
                if not math.isfinite(num_val) or int(num_val) != k:
                    return None
            else:
                num_val = k
            cand = _set_at_path(base, path, num_val)
            label = f'{_format_path(path)}:{tag}'
        elif kind == 'string_len':
            path, _cur, ns = target
            min_len = int((ns or {}).get('string', {}).get('hint_min_len', 0))
            if k < min_len or k < 0 or k > max_len_const:
                return None
            cand = _set_at_path(base, path, 'a' * k)
            label = f'{_format_path(path)}:len_{tag}'
        elif kind == 'string_pair':
            path1, path2, s1, s2 = target
            if k < 0 or k > max_len_const:
                return None
            min_len = max(
                int((s1 or {}).get('string', {}).get('hint_min_len', 0)),
                int((s2 or {}).get('string', {}).get('hint_min_len', 0)),
            )
            total_len = max(k + 1, min_len)
            pad = 'z' * (total_len - k - 1)
            left_s = ('a' * k) + 'x' + pad
            right_s = ('a' * k) + 'y' + pad
            cand = _set_two_paths(base, path1, left_s, path2, right_s)
            label = f'{_format_path(path1)},{_format_path(path2)}:diff_{tag}'
        else:  # list_len
            path, cur, ns = target
            min_len = int((ns or {}).get('list', {}).get('hint_min_len', 0))
            if k < min_len or k < 0 or k > max_list_const:
                return None
            if k == 0:
                new_list: list[Any] = []
            elif isinstance(cur, list) and cur:
                new_list = [copy.deepcopy(cur[i % len(cur)]) for i in range(k)]
            else:
                return None
            cand = _set_at_path(base, path, new_list)
            label = f'{_format_path(path)}:listlen_{tag}'

        if shape is not None and not matches_shape(cand, shape, respect_inferred_min_len=False):
            return None
        return cand, label

    for delta in deltas:
        for slot in range(max_slots):
            for c in consts:
                for kind in kind_order:
                    items = buckets[kind]
                    if slot >= len(items):
                        continue
                    built = build_one(kind, items[slot], c, delta)
                    if built is not None:
                        out.append(built)
    return out


def mutate_random(
    base: Any,
    shape: dict[str, Any],
    rng: random.Random,
    *,
    corpus: list[Any] | None = None,
    dictionary: dict[str, list[Any]] | None = None,
    tier: str = 'valid',
) -> Any:
    """Apply a single randomized mutation to `base` for coverage-guided fuzzing or fill."""
    targets = _walk_targets(base, shape)
    non_root = [t for t in targets if t[0]]
    if tier == 'valid':
        pool = non_root if non_root else targets
    else:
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
        int_only = _is_int_only(current, node_shape)
        mode = rng.random()
        num_dict = (dictionary or {}).get('numbers', [])
        if int_only and tier == 'valid':
            num_dict = [v for v in num_dict if isinstance(v, int) and not isinstance(v, bool)]
        if num_dict and mode < 0.25:
            val = rng.choice(num_dict)
            if isinstance(val, int) and not isinstance(val, bool) and rng.random() < 0.5:
                val = val + rng.choice([-1, 0, 1])
            return _set_at_path(base, path, val)
        if mode < 0.55:
            cands = _number_candidates(current, node_shape, tier=tier)
            if cands:
                _, val = rng.choice(cands)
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
                val = current // 2 if (isinstance(current, int) or int_only) else current / 2.0
            elif op == 'mul10':
                val = current * 10
            else:
                val = rng.randint(-10, 50)
            if tier == 'valid' and isinstance(val, float) and not math.isfinite(val):
                val = current
            return _set_at_path(base, path, val)
        if node_shape:
            return _set_at_path(base, path, generate_valid(node_shape, rng))
        return _set_at_path(base, path, 0 if tier == 'valid' else rng.choice(NUMBER_WRONG_TYPES)[1])

    if ptype == 'str':
        mode = rng.random()
        str_dict = (dictionary or {}).get('strings', [])
        if str_dict and mode < 0.35:
            val = rng.choice(str_dict)
            if rng.random() < 0.3:
                u_ch = rng.choice([ch for _, ch in UNICODE_WHITESPACE_CHARS])
                val = rng.choice([val.lower(), val.upper(), f' {val} ', f'{u_ch}{val}', f'{val}{u_ch}'])
            return _set_at_path(base, path, val)
        if mode < 0.65:
            cands = _string_candidates(current, node_shape, tier=tier)
            if cands:
                _, val = rng.choice(cands)
                return _set_at_path(base, path, val)
        if node_shape:
            return _set_at_path(base, path, generate_valid(node_shape, rng))
        return _set_at_path(base, path, '')

    if ptype == 'list' and isinstance(current, list):
        min_len = int((node_shape or {}).get('list', {}).get('min_len', 0))
        ops = ['drop', 'dup', 'append']
        if min_len == 0 or tier != 'valid':
            ops.append('empty')
        if tier != 'valid':
            ops.append('wrong')
        op = rng.choice(ops)
        if op == 'empty':
            return _set_at_path(base, path, [])
        if op == 'drop' and len(current) > (min_len if tier == 'valid' else 0):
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
        if tier != 'valid':
            return _set_at_path(base, path, rng.choice(CONTAINER_WRONG_TYPES)[1])
        return copy.deepcopy(base)

    if ptype == 'dict' and isinstance(current, dict):
        if tier == 'valid':
            if node_shape and current:
                k = rng.choice(list(current.keys()))
                child_shape = node_shape.get('dict', {}).get('keys', {}).get(k, {}).get('shape')
                if child_shape:
                    return _set_at_path(base, path + (k,), generate_valid(child_shape, rng))
            return copy.deepcopy(base)
        op = rng.choice(['drop_key', 'null_key', 'extra_key', 'regen_key', 'wrong_root'])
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
        if op == 'wrong_root':
            return _set_at_path(base, path, rng.choice(CONTAINER_WRONG_TYPES)[1])
        if node_shape and current:
            k = rng.choice(list(current.keys()))
            child_shape = node_shape.get('dict', {}).get('keys', {}).get(k, {}).get('shape')
            if child_shape:
                return _set_at_path(base, path + (k,), generate_valid(child_shape, rng))
        return copy.deepcopy(base)

    if node_shape:
        return _set_at_path(base, path, generate_valid(node_shape, rng))
    return copy.deepcopy(base)
