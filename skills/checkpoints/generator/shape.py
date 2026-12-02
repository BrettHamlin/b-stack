"""Shape inference from sample JSON inputs and valid-input generation.

Infers a recursive schema (types, keys, optionality, nesting, list lengths,
numeric ranges, string enums/patterns) from sample values, applies optional
per-project hints for validity rules samples cannot show, and generates new
valid values conforming to the shape.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import random
import re
from typing import Any

MAX_SAMPLES_STORED = 64
ENUM_MAX_DISTINCT = 32
PREFIX_DIGITS_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_-]*?)(\d+)$')
VALID_HINT_KEYS = frozenset({
    'enum',
    'extra_values',
    'min',
    'max',
    'int_only',
    'required',
    'nullable',
    'non_empty',
    'min_len',
    'max_len',
})


def _type_tag(value: Any) -> str:
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'bool'
    if isinstance(value, int):
        return 'int'
    if isinstance(value, float):
        return 'float'
    if isinstance(value, str):
        return 'str'
    if isinstance(value, list):
        return 'list'
    if isinstance(value, dict):
        return 'dict'
    return 'unknown'


def _new_node() -> dict[str, Any]:
    return {'count': 0, 'types': {}}


def _observe(node: dict[str, Any], value: Any) -> None:
    node['count'] += 1
    tag = _type_tag(value)
    types = node['types']
    types[tag] = types.get(tag, 0) + 1

    if tag in ('int', 'float'):
        if isinstance(value, float) and not math.isfinite(value):
            return
        num = node.setdefault('number', {
            'min': value,
            'max': value,
            'int_only': tag == 'int',
            'samples': [],
        })
        if value < num['min']:
            num['min'] = value
        if value > num['max']:
            num['max'] = value
        if tag == 'float':
            num['int_only'] = False
        if len(num['samples']) < MAX_SAMPLES_STORED and value not in num['samples']:
            num['samples'].append(value)

    elif tag == 'str':
        st = node.setdefault('string', {
            'min_len': len(value),
            'max_len': len(value),
            'samples': [],
            'total': 0,
        })
        st['total'] += 1
        if len(value) < st['min_len']:
            st['min_len'] = len(value)
        if len(value) > st['max_len']:
            st['max_len'] = len(value)
        if len(st['samples']) < MAX_SAMPLES_STORED and value not in st['samples']:
            st['samples'].append(value)

    elif tag == 'list':
        arr = node.setdefault('list', {
            'min_len': len(value),
            'max_len': len(value),
            'lengths': [],
            'item': _new_node(),
        })
        if len(value) < arr['min_len']:
            arr['min_len'] = len(value)
        if len(value) > arr['max_len']:
            arr['max_len'] = len(value)
        if len(arr['lengths']) < MAX_SAMPLES_STORED:
            arr['lengths'].append(len(value))
        for elem in value:
            _observe(arr['item'], elem)

    elif tag == 'dict':
        obj = node.setdefault('dict', {'total': 0, 'keys': {}})
        obj['total'] += 1
        keys = obj['keys']
        for k, v in value.items():
            entry = keys.setdefault(k, {'present': 0, 'shape': _new_node()})
            entry['present'] += 1
            _observe(entry['shape'], v)


def _detect_string_pattern(samples: list[str]) -> dict[str, Any] | None:
    """Detect simple prefix+digits patterns (e.g. SKU042, A-1001) across string samples."""
    if len(samples) < 2:
        return None
    prefixes: set[str] = set()
    widths: list[int] = []
    nums: list[int] = []
    for s in samples:
        m = PREFIX_DIGITS_RE.match(s)
        if not m:
            return None
        prefixes.add(m.group(1))
        widths.append(len(m.group(2)))
        nums.append(int(m.group(2)))
    if len(prefixes) != 1:
        return None
    prefix = next(iter(prefixes))
    fixed_width = widths[0] if len(set(widths)) == 1 else 0
    return {
        'kind': 'prefix_digits',
        'prefix': prefix,
        'width': fixed_width,
        'min_num': min(nums),
        'max_num': max(nums),
    }


def _finalize(node: dict[str, Any], path: str, hints: dict[str, dict[str, Any]]) -> None:
    if 'string' in node:
        st = node['string']
        samples = st['samples']
        pattern = _detect_string_pattern(samples)
        # Treat as enum if distinct values are small and either repeated or no synthetic pattern.
        distinct = len(samples)
        is_enum = (
            pattern is None
            and distinct <= ENUM_MAX_DISTINCT
            and (st['total'] > distinct or distinct <= 12)
        )
        st['is_enum'] = is_enum
        if pattern is not None:
            st['pattern'] = pattern

    if 'dict' in node:
        obj = node['dict']
        total = max(1, obj['total'])
        for k, entry in obj['keys'].items():
            entry['optional'] = entry['present'] < total
            entry['presence_rate'] = entry['present'] / total
            subpath = f'{path}.{k}' if path else k
            _finalize(entry['shape'], subpath, hints)

    if 'list' in node:
        item_path = f'{path}[]' if path else '[]'
        _finalize(node['list']['item'], item_path, hints)

    # Apply per-field hints if present.
    hint = hints.get(path)
    if hint:
        _apply_hint(node, hint)


def _apply_hint(node: dict[str, Any], hint: dict[str, Any]) -> None:
    if 'enum' in hint and isinstance(hint['enum'], list) and hint['enum']:
        vals = list(hint['enum'])
        node['hint_enum'] = vals
        if all(isinstance(v, str) for v in vals):
            st = node.setdefault('string', {
                'min_len': min(len(v) for v in vals),
                'max_len': max(len(v) for v in vals),
                'samples': [],
                'total': len(vals),
            })
            st['samples'] = list(dict.fromkeys(vals))
            st['is_enum'] = True
            node['types'].setdefault('str', 1)

    if 'extra_values' in hint and isinstance(hint['extra_values'], list):
        node['hint_extra_values'] = list(hint['extra_values'])
        for v in hint['extra_values']:
            tag = _type_tag(v)
            node['types'].setdefault(tag, 1)
            if tag == 'str' and 'string' in node and v not in node['string']['samples']:
                node['string']['samples'].append(v)
            elif tag in ('int', 'float') and 'number' in node and v not in node['number']['samples']:
                node['number']['samples'].append(v)

    if hint.get('nullable') is True:
        node['types'].setdefault('null', 1)
    elif hint.get('nullable') is False:
        node['types'].pop('null', None)

    if 'number' in node or 'min' in hint or 'max' in hint or 'int_only' in hint:
        num = node.setdefault('number', {'min': 0, 'max': 100, 'int_only': True, 'samples': []})
        if 'min' in hint:
            num['min'] = hint['min']
        if 'max' in hint:
            num['max'] = hint['max']
        if 'int_only' in hint:
            num['int_only'] = bool(hint['int_only'])
            if num['int_only']:
                node['types'].pop('float', None)
                node['types'].setdefault('int', 1)

    if 'list' in node:
        if 'min_len' in hint:
            node['list']['min_len'] = int(hint['min_len'])
            node['list']['hint_min_len'] = int(hint['min_len'])
        if 'max_len' in hint:
            node['list']['max_len'] = int(hint['max_len'])
        if hint.get('non_empty') is True:
            if node['list']['min_len'] < 1:
                node['list']['min_len'] = 1
            node['list']['hint_min_len'] = max(int(node['list'].get('hint_min_len', 0)), 1)

    if 'string' in node:
        if 'min_len' in hint:
            node['string']['min_len'] = int(hint['min_len'])
            node['string']['hint_min_len'] = int(hint['min_len'])
        if 'max_len' in hint:
            node['string']['max_len'] = int(hint['max_len'])
        if hint.get('non_empty') is True:
            if node['string']['min_len'] < 1:
                node['string']['min_len'] = 1
            node['string']['hint_min_len'] = max(int(node['string'].get('hint_min_len', 0)), 1)


def load_hints(path: str | Path | None) -> dict[str, dict[str, Any]]:
    """Load an optional per-project JSON hint file into {field_path: hint_dict}."""
    if path is None:
        return {}
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError(f'hints file {path} must contain a JSON object')
    fields = raw.get('fields', raw)
    if not isinstance(fields, dict):
        raise ValueError(f'hints file {path}: "fields" must be a JSON object')
    out: dict[str, dict[str, Any]] = {}
    for k, v in fields.items():
        if not isinstance(v, dict):
            raise ValueError(f'hints file {path}: entry for {k!r} must be a JSON object')
        unknown = sorted(set(v.keys()) - VALID_HINT_KEYS)
        if unknown:
            raise ValueError(
                f'hints file {path}: unknown hint key(s) for {k!r}: {", ".join(unknown)} '
                f'(accepted: {", ".join(sorted(VALID_HINT_KEYS))})'
            )
        out[str(k)] = v
    return out


def infer_shape(
    samples: list[Any],
    hints: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Infer a recursive JSON shape tree from sample values and optional hints."""
    root = _new_node()
    for sample in samples:
        _observe(root, sample)
    hint_map = hints or {}
    _finalize(root, '', hint_map)
    if hint_map:
        _apply_required_hints(root, '', hint_map)
    return root


def _apply_required_hints(node: dict[str, Any], path: str, hints: dict[str, dict[str, Any]]) -> None:
    if 'dict' in node:
        for k, entry in node['dict']['keys'].items():
            subpath = f'{path}.{k}' if path else k
            h = hints.get(subpath)
            if h and 'required' in h:
                entry['optional'] = not bool(h['required'])
                entry['presence_rate'] = 1.0 if h['required'] else min(entry['presence_rate'], 0.5)
            _apply_required_hints(entry['shape'], subpath, hints)
    if 'list' in node:
        item_path = f'{path}[]' if path else '[]'
        _apply_required_hints(node['list']['item'], item_path, hints)


def _weighted_choice(rng: random.Random, weights: dict[str, int]) -> str:
    items = sorted(weights.items())
    total = sum(w for _, w in items)
    if total <= 0:
        return 'null'
    pick = rng.uniform(0, total)
    acc = 0.0
    for key, w in items:
        acc += w
        if pick <= acc:
            return key
    return items[-1][0]


def generate_valid(
    shape: dict[str, Any],
    rng: random.Random,
) -> Any:
    """Generate a single valid JSON value conforming to an inferred shape."""
    types = shape.get('types', {})
    if not types:
        return None

    # If a hint gave an explicit enum (possibly mixed types) and we aren't picking null:
    tag = _weighted_choice(rng, types)
    if tag == 'null':
        return None
    if tag == 'bool':
        return rng.choice([True, False])

    if 'hint_enum' in shape and tag != 'null':
        return rng.choice(shape['hint_enum'])

    if tag in ('int', 'float'):
        num = shape.get('number', {'min': 0, 'max': 100, 'int_only': tag == 'int', 'samples': []})
        samples = num.get('samples', [])
        extras = [v for v in shape.get('hint_extra_values', []) if isinstance(v, (int, float)) and not isinstance(v, bool)]
        pool = list(dict.fromkeys(samples + extras))
        lo, hi = num['min'], num['max']
        if pool and rng.random() < 0.55:
            return rng.choice(pool)
        if num.get('int_only', tag == 'int'):
            lo_i, hi_i = int(math.floor(lo)), int(math.ceil(hi))
            if lo_i > hi_i:
                lo_i, hi_i = hi_i, lo_i
            return rng.randint(lo_i, hi_i)
        if lo > hi:
            lo, hi = hi, lo
        t = rng.random()
        val = float(lo) * (1.0 - t) + float(hi) * t
        if not math.isfinite(val):
            return 0.0
        return round(val, 4) if abs(val) < 1e12 else val

    if tag == 'str':
        st = shape.get('string', {'min_len': 1, 'max_len': 8, 'samples': [], 'is_enum': False})
        samples = st.get('samples', [])
        extras = [v for v in shape.get('hint_extra_values', []) if isinstance(v, str)]
        pool = list(dict.fromkeys(samples + extras))
        if st.get('is_enum') and pool:
            return rng.choice(pool)
        pat = st.get('pattern')
        if pat and pat.get('kind') == 'prefix_digits':
            lo_n = max(0, int(pat['min_num']))
            hi_n = max(lo_n + 10, int(pat['max_num']))
            val = rng.randint(lo_n, hi_n)
            width = int(pat['width'])
            digits = f'{val:0{width}d}' if width > 0 else str(val)
            return f"{pat['prefix']}{digits}"
        if pool and rng.random() < 0.7:
            return rng.choice(pool)
        min_l = max(0, int(st.get('min_len', 1)))
        max_l = max(min_l, min(int(st.get('max_len', 12)), 64))
        length = rng.randint(min_l, max_l)
        alphabet = 'abcdefghijklmnopqrstuvwxyz0123456789'
        return ''.join(rng.choice(alphabet) for _ in range(length))

    if tag == 'list':
        arr = shape.get('list', {'min_len': 0, 'max_len': 3, 'lengths': [], 'item': _new_node()})
        min_l = max(0, int(arr.get('min_len', 0)))
        max_l = max(min_l, int(arr.get('max_len', 3)))
        lengths = [l for l in arr.get('lengths', []) if min_l <= l <= max_l]
        if lengths and rng.random() < 0.6:
            length = rng.choice(lengths)
        else:
            length = rng.randint(min_l, max_l)
        item_shape = arr.get('item', _new_node())
        return [generate_valid(item_shape, rng) for _ in range(length)]

    if tag == 'dict':
        obj = shape.get('dict', {'keys': {}})
        out: dict[str, Any] = {}
        for k, entry in obj.get('keys', {}).items():
            if entry.get('optional') and rng.random() > entry.get('presence_rate', 0.5):
                continue
            out[k] = generate_valid(entry['shape'], rng)
        return out

    return None


def matches_shape(
    value: Any,
    shape: dict[str, Any],
    *,
    respect_inferred_min_len: bool = True,
) -> bool:
    """Return True if `value` conforms to the inferred type/key/length structure of `shape`."""
    types = shape.get('types', {})
    if not types:
        return True
    tag = _type_tag(value)
    if tag == 'int':
        if 'int' not in types and 'float' not in types:
            return False
    elif tag == 'float':
        if not math.isfinite(value):
            return False
        if 'float' not in types:
            return False
        if shape.get('number', {}).get('int_only'):
            return False
    elif tag not in types:
        return False

    if tag == 'str' and not respect_inferred_min_len:
        st = shape.get('string', {})
        if len(value) < int(st.get('hint_min_len', 0)):
            return False

    if tag == 'list':
        arr = shape.get('list', {})
        min_l = int(arr.get('min_len', 0)) if respect_inferred_min_len else int(arr.get('hint_min_len', 0))
        if len(value) < min_l:
            return False
        item_shape = arr.get('item')
        if item_shape:
            return all(matches_shape(el, item_shape, respect_inferred_min_len=respect_inferred_min_len) for el in value)
        return True

    if tag == 'dict':
        keys_spec = shape.get('dict', {}).get('keys', {})
        for k, entry in keys_spec.items():
            if k not in value:
                if not entry.get('optional', False):
                    return False
            else:
                if not matches_shape(value[k], entry['shape'], respect_inferred_min_len=respect_inferred_min_len):
                    return False
        for k in value:
            if k not in keys_spec:
                return False
        return True

    return True
