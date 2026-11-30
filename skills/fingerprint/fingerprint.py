#!/usr/bin/env python3
"""Group differential-test failures into deterministic bug fingerprints.

Reads JSONL from a file path or stdin. Each line has:
  {"id": str, "tags": [str], "stages": [{"name": str, "expected": ..., "actual": ..., "error": str|null}]}
Stages are in pipeline order. A line where every stage has no error and
expected == actual is a pass.

For each failing line, the script finds the first differing stage, then the
first differing field (sorted key path for objects, [] for arrays), and builds:
  <stage> | <field> | <kind> | <detail>

Kinds:
  error        stage reported a non-empty error string
  missing      key or value present in expected, absent/null in actual
  extra        key or value absent/null in expected, present in actual
  format-only  values differ raw, but match after normalisation:
                 - UTC suffix normalisation (+00:00 / -00:00 -> Z on ISO timestamps)
                 - whitespace normalisation (CRLF -> LF, strip, collapse spaces/tabs)
                 - numeric string/number equality (e.g. "1.50" vs "1.5" or "42" vs 42)
  changed      values differ even after normalisation

Details:
  numbers      exact power-of-10 ratio (x10, x100, x0.01, ...) or sign flip (x-1),
               otherwise signed gap bucketed to its leading digit (+0.01, -3000)
  strings      first-differing offset bucket (0-15, 16-63, 64-255, 256+, or end when
               one string is a prefix of the other) and
               length gap (len=0, len+1, len-10, ...)
  error        error type before ':' or normalised first line
  other        JSON type name or transition (e.g. string->number, true->false)

History and grouping-health checks:
  Pass --since FILE one or more times in chronological order. Each FILE is
  either a single --json run output ({...}) or a history file containing a JSON
  array of previous --json run outputs in chronological order ([run1, run2, ...]).
  Warnings emitted:
    STUCK      key present in N consecutive runs (default 3, --stuck-runs)
    SPLIT      key count dropped since the previous run without reaching 0
    MERGE      two or more keys went to 0 in the same run
    TOO FINE   more than N keys (default 50, --too-fine) have count 1 or 2
    PROPORTIONAL  two or more keys on one stage and field where most of each key's
               inputs (more than half) have the same actual/expected ratio (within 1%):
               one bug split across gap buckets
    SHIFTED    two or more changed string keys on one stage and field with the same
               nonzero length gap, differing only in offset bucket: one bug at
               different positions
    UNIVERSAL  one key covering at least 95% of all inputs: likely a global
               difference (setting, header) or checkpoint noise
    INPUTS DIFFER  the previous run used a different set of input ids; SPLIT,
               MERGE and masking/regression need the same batch rerun, so
               SPLIT and MERGE are skipped and NEW groups count as unknown

Exit 0 on success, 2 on usage or input error.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

ISO_UTC_RE = re.compile(r'(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)[+-]00:00\b')
NUM_RE = re.compile(r'-?\d+(?:\.\d+)?')
QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
SPACE_RE = re.compile(r'[ \t]+')
RATIO_EXPONENTS = (-6, -5, -4, -3, -2, -1, 1, 2, 3, 4, 5, 6)
MAX_TAGS_PER_GROUP = 3
MIN_TAG_DELTA = 0.05
DEFAULT_STUCK_RUNS = 3
DEFAULT_TOO_FINE_LIMIT = 50
PROPORTIONAL_TOL = 0.01
PROPORTIONAL_SHARE = 0.5
OFFSET_BUCKETS = frozenset({'0-15', '16-63', '64-255', '256+', 'end'})
UNIVERSAL_SHARE = 0.95


class FingerprintError(Exception):
    pass


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def json_type(value: Any) -> str:
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'boolean'
    if is_number(value):
        return 'number'
    if isinstance(value, str):
        return 'string'
    if isinstance(value, list):
        return 'array'
    if isinstance(value, dict):
        return 'object'
    return type(value).__name__


def exact_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if is_number(a) and is_number(b):
        # Integers can be far past float range; only floats can be NaN.
        if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
            return True
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        if a.keys() != b.keys():
            return False
        return all(exact_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return False
        return all(exact_equal(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def bucket_signed_gap(diff: int | float) -> str:
    if diff == 0:
        return '0'
    if isinstance(diff, float) and (math.isnan(diff) or math.isinf(diff)):
        return str(diff)
    sign = '+' if diff > 0 else '-'
    mag = abs(diff)
    if isinstance(mag, int):
        # Exact for any size; float division would overflow past about 1.8e308.
        digits = str(mag)
        exp, lead = len(digits) - 1, int(digits[0])
    else:
        exp = math.floor(math.log10(mag))
        lead = int(mag / 10 ** exp + 1e-12)
    if lead >= 10:
        lead = 1
        exp += 1
    if exp > 9 or exp < -6:
        return f'{sign}{lead}e{exp}'
    if exp >= 0:
        return f'{sign}{lead * (10 ** exp)}'
    return f'{sign}{lead * (10 ** exp):.{abs(exp)}f}'


def bucket_number_gap(expected: int | float, actual: int | float) -> str:
    try:
        ratio = actual / expected if expected != 0 and actual != 0 and math.isfinite(expected) and math.isfinite(actual) else None
    except OverflowError:  # integers too large for a float ratio
        ratio = None
    if ratio is not None:
        if math.isclose(ratio, -1.0, rel_tol=1e-9, abs_tol=0.0):
            return 'x-1'
        for exp in RATIO_EXPONENTS:
            target = 10 ** exp
            if math.isclose(ratio, target, rel_tol=1e-9, abs_tol=0.0):
                return f'x{target:g}' if exp < 0 else f'x{target}'
    gap = actual - expected
    if isinstance(gap, float) and math.isfinite(gap):
        gap = float(f'{gap:.10g}')  # drop float noise: 1000.26 - 1000.25 is 0.01, not 0.0099999
    return bucket_signed_gap(gap)


def bucket_string_diff(expected: str, actual: str) -> str:
    limit = min(len(expected), len(actual))
    idx = limit
    for i in range(limit):
        if expected[i] != actual[i]:
            idx = i
            break
    if idx == limit:
        offset_bucket = 'end'  # one is a prefix of the other: truncated or appended, wherever the end falls
    elif idx <= 15:
        offset_bucket = '0-15'
    elif idx <= 63:
        offset_bucket = '16-63'
    elif idx <= 255:
        offset_bucket = '64-255'
    else:
        offset_bucket = '256+'
    len_diff = len(actual) - len(expected)
    len_part = 'len=0' if len_diff == 0 else f'len{bucket_signed_gap(len_diff)}'
    return f'{offset_bucket} {len_part}'


def try_parse_float(value: Any) -> float | None:
    if is_number(value):
        try:
            return float(value) if math.isfinite(value) else None
        except OverflowError:  # an integer past float range has no float form to compare
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = float(text)
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def norm_utc(text: str) -> str:
    return ISO_UTC_RE.sub(r'\1Z', text)


def norm_whitespace(text: str) -> str:
    text = text.replace('\r\n', '\n').replace('\r', '\n').strip()
    return '\n'.join(SPACE_RE.sub(' ', line.strip()) for line in text.split('\n'))


def format_only_detail(expected: Any, actual: Any) -> str | None:
    if isinstance(expected, str) and isinstance(actual, str):
        if norm_utc(expected) == norm_utc(actual):
            return 'utc-suffix'
        if norm_whitespace(expected) == norm_whitespace(actual):
            return 'whitespace'
        if norm_whitespace(norm_utc(expected)) == norm_whitespace(norm_utc(actual)):
            return 'utc-suffix+whitespace'
    # Same number written differently ("1.50" vs 1.5, "42" vs 42). Two numbers that already compare
    # unequal are different values, even when their float forms match: 2**60 and 1152921504606847000
    # are both 1.152921504606847e18 as floats, but the second is a precision bug, not a format.
    if is_number(expected) and is_number(actual):
        return None
    exp_num = try_parse_float(expected)
    act_num = try_parse_float(actual)
    if exp_num is not None and act_num is not None and exp_num == act_num:
        return 'numeric-format'
    return None


def normalize_error(error: str) -> str:
    """Error type plus its message with the input-specific parts (quoted text, numbers) masked, so
    `OrderError: unknown region 'ZZ'` and `... 'QQ'` share a key but `OrderError: bad quantity 0`
    doesn't: one exception type often has several causes."""
    first_line = error.strip().split('\n')[0].strip() if error.strip() else 'unknown'
    cleaned = QUOTED_RE.sub('<str>', first_line)
    cleaned = NUM_RE.sub('<n>', cleaned)
    cleaned = SPACE_RE.sub(' ', cleaned).strip()
    return cleaned[:60] if cleaned else 'unknown'


def first_diff(expected: Any, actual: Any, path: str = '') -> tuple[str, str, str]:
    """Return (field_path, kind, detail) for the first difference between expected and actual."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(set(expected) | set(actual)):
            subpath = f'{path}.{key}' if path else str(key)
            if key not in actual:
                return subpath, 'missing', json_type(expected[key])
            if key not in expected:
                return subpath, 'extra', json_type(actual[key])
            if not exact_equal(expected[key], actual[key]):
                return first_diff(expected[key], actual[key], subpath)
        return path or '-', 'changed', 'object'

    if isinstance(expected, list) and isinstance(actual, list):
        item_path = f'{path}[]' if path else '[]'
        for exp_item, act_item in zip(expected, actual):
            if not exact_equal(exp_item, act_item):
                return first_diff(exp_item, act_item, item_path)
        if len(actual) < len(expected):
            return item_path, 'missing', json_type(expected[len(actual)])
        if len(actual) > len(expected):
            return item_path, 'extra', json_type(actual[len(expected)])
        return path or '-', 'changed', 'array'

    field = path or '-'
    if expected is None and actual is not None:
        return field, 'extra', json_type(actual)
    if expected is not None and actual is None:
        return field, 'missing', json_type(expected)

    fmt = format_only_detail(expected, actual)
    if fmt is not None:
        return field, 'format-only', fmt

    if is_number(expected) and is_number(actual):
        return field, 'changed', bucket_number_gap(expected, actual)
    if isinstance(expected, str) and isinstance(actual, str):
        return field, 'changed', bucket_string_diff(expected, actual)
    if isinstance(expected, bool) and isinstance(actual, bool):
        return field, 'changed', f'{str(expected).lower()}->{str(actual).lower()}'
    return field, 'changed', f'{json_type(expected)}->{json_type(actual)}'


def first_diff_leaf(expected: Any, actual: Any) -> tuple[Any, Any]:
    """Return the (expected, actual) leaf values at the first difference, walking like first_diff."""
    while True:
        if isinstance(expected, dict) and isinstance(actual, dict):
            for key in sorted(set(expected) | set(actual)):
                if key not in actual or key not in expected:
                    return None, None
                if not exact_equal(expected[key], actual[key]):
                    expected, actual = expected[key], actual[key]
                    break
            else:
                return None, None
            continue
        if isinstance(expected, list) and isinstance(actual, list):
            for exp_item, act_item in zip(expected, actual):
                if not exact_equal(exp_item, act_item):
                    expected, actual = exp_item, act_item
                    break
            else:
                return None, None
            continue
        return expected, actual


def record_ratio(record: dict[str, Any]) -> float | None:
    """actual / expected at the first difference, when both are nonzero finite numbers."""
    for stage in record.get('stages', []):
        if stage.get('error'):
            return None
        expected, actual = stage.get('expected'), stage.get('actual')
        if not exact_equal(expected, actual):
            exp_leaf, act_leaf = first_diff_leaf(expected, actual)
            if is_number(exp_leaf) and is_number(act_leaf) and exp_leaf != 0:
                try:
                    if math.isfinite(exp_leaf) and math.isfinite(act_leaf):
                        return act_leaf / exp_leaf
                except OverflowError:  # integers past float range
                    return None
            return None
    return None


def proportional_warnings(grouped: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Keys on one stage and field whose inputs all share one actual/expected ratio: a gap that grows
    with the value, split across gap buckets. Code proposes the merge; a reviewer confirms it."""
    by_field: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for key, items in grouped.items():
        stage, field, kind, detail = key.split(' | ', 3)
        if kind != 'changed' or detail.startswith('x'):
            continue
        ratios = sorted(r for r in (record_ratio(item) for item in items) if r is not None)
        if not ratios:
            continue
        mid = ratios[len(ratios) // 2]
        # A ratio of exactly 0 is "the new side gives 0" (a dropped discount, a missing fee): the gap is
        # the whole expected value, so it lands in a different bucket for every size, like any ratio.
        near = sum(1 for r in ratios if abs(r - mid) <= PROPORTIONAL_TOL * mid)
        # A group can also hold inputs with a second bug on the same field; a majority must agree.
        if mid < 0 or abs(mid - 1) < PROPORTIONAL_TOL or near <= PROPORTIONAL_SHARE * len(items):
            continue
        by_field[f'{stage} | {field}'].append((mid, key))
    warnings = []
    for where in sorted(by_field):
        rows = sorted(by_field[where])
        cluster = [rows[0]]
        for row in rows[1:] + [None]:
            if row is not None and row[0] - cluster[0][0] <= PROPORTIONAL_TOL * cluster[0][0]:
                cluster.append(row)
                continue
            if len(cluster) >= 2:
                keys = sorted(k for _, k in cluster)
                ratio = float(f'{cluster[len(cluster) // 2][0]:.3g}')
                warnings.append({
                    'type': 'PROPORTIONAL',
                    'keys': keys,
                    'ratio': ratio,
                    'message': (
                        f'PROPORTIONAL: {len(keys)} keys on {where} all have actual = expected x {ratio:g}; '
                        'probably one bug whose gap grows with the value'
                    ),
                })
            if row is not None:
                cluster = [row]
    return warnings


def shifted_warnings(grouped: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Two or more changed string keys on one stage and field sharing a length gap and differing only
    in offset bucket: probably one bug at different positions. len=0 counts too: padded or fixed-width
    output (a right-aligned amount missing its comma) keeps the length while the position moves."""
    by_len: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for key in grouped:
        stage, field, kind, detail = key.split(' | ', 3)
        if kind != 'changed':
            continue
        parts = detail.split()
        if len(parts) != 2:
            continue
        offset_bucket, len_part = parts
        if offset_bucket not in OFFSET_BUCKETS or not len_part.startswith('len'):
            continue
        by_len[(stage, field, len_part)].append(key)

    warnings: list[dict[str, Any]] = []
    for (stage, field, len_part), keys in sorted(by_len.items()):
        if len(keys) >= 2:
            sorted_keys = sorted(keys)
            warnings.append({
                'type': 'SHIFTED',
                'keys': sorted_keys,
                'stage': stage,
                'field': field,
                'len_gap': len_part,
                'message': (
                    f'SHIFTED: {len(sorted_keys)} keys on {stage} | {field} share {len_part} '
                    'and differ only in offset bucket; probably one bug at different positions'
                ),
            })
    return warnings


def universal_warnings(groups_out: list[dict[str, Any]], total: int) -> list[dict[str, Any]]:
    """One key covering at least 95% of all inputs: likely a global difference or checkpoint noise."""
    if total < 2:
        return []
    warnings: list[dict[str, Any]] = []
    for group in groups_out:
        count = group['count']
        if count >= 2 and (count / total) >= UNIVERSAL_SHARE:
            warnings.append({
                'type': 'UNIVERSAL',
                'key': group['key'],
                'count': count,
                'total': total,
                'message': (
                    f'UNIVERSAL: {group["key"]} covers {count}/{total} ({format_pct(count / total)}) inputs: '
                    'every input fails the same way; probably a global difference (a setting, a header) '
                    "or noise in the checkpoint; check the checkpoint's view/ignore before assigning a worker"
                ),
            })
    return warnings


CALL_INDEX_RE = re.compile(r'#\d+$')


def stage_base(name: str) -> str:
    """A per-item stage is recorded as name#1, name#2, ...; the key uses the stage, not which call."""
    return CALL_INDEX_RE.sub('', name)


def first_failing_stage(record: dict[str, Any]) -> str | None:
    """The full name (with any #n) of the first stage that errors or differs."""
    for stage in record.get('stages', []):
        if (stage.get('error') not in (None, '')) or not exact_equal(stage.get('expected'), stage.get('actual')):
            return stage.get('name')
    return None


def fingerprint_record(record: dict[str, Any]) -> str | None:
    """Return the fingerprint key for a failing record, or None if all stages pass."""
    stages = record.get('stages')
    if not isinstance(stages, list):
        raise FingerprintError(f'record {record.get("id")!r}: "stages" must be a list')
    for stage in stages:
        if not isinstance(stage, dict) or not isinstance(stage.get('name'), str):
            raise FingerprintError(f'record {record.get("id")!r}: each stage needs a string "name"')
        name = stage_base(stage['name'])
        error = stage.get('error')
        if error is not None and error != '':
            if not isinstance(error, str):
                error = str(error)
            return f'{name} | - | error | {normalize_error(error)}'
        expected = stage.get('expected')
        actual = stage.get('actual')
        if not exact_equal(expected, actual):
            field, kind, detail = first_diff(expected, actual)
            return f'{name} | {field} | {kind} | {detail}'
    return None


def record_size(record: dict[str, Any]) -> int:
    return len(json.dumps(record.get('stages', []), sort_keys=True, separators=(',', ':')))


def parse_jsonl(lines: list[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for lineno, raw in enumerate(lines, 1):
        text = raw.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise FingerprintError(f'line {lineno}: invalid JSON: {exc}') from exc
        if not isinstance(obj, dict) or not isinstance(obj.get('id'), str):
            raise FingerprintError(f'line {lineno}: expected JSON object with string "id"')
        tags = obj.get('tags', [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise FingerprintError(f'line {lineno}: "tags" must be a list of strings')
        records.append(obj)
    return records


def validate_run(run: Any, source: str) -> dict[str, Any]:
    if not isinstance(run, dict) or not isinstance(run.get('groups'), list):
        raise FingerprintError(f'--since {source}: must be JSON produced by fingerprint.py --json (or a JSON array of runs)')
    return run


def load_history(paths: list[str]) -> list[dict[str, Any]]:
    history: list[dict[str, Any]] = []
    for raw_path in paths:
        try:
            data = json.loads(Path(raw_path).read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            raise FingerprintError(f'cannot read --since {raw_path}: {exc}') from exc
        if isinstance(data, list):
            for idx, item in enumerate(data):
                history.append(validate_run(item, f'{raw_path}[{idx}]'))
        else:
            history.append(validate_run(data, raw_path))
    return history


def run_key_counts(run: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for group in run.get('groups', []):
        if isinstance(group, dict) and isinstance(group.get('key'), str):
            count = group.get('count')
            if not isinstance(count, int):
                count = len(group.get('ids', []))
            counts[group['key']] = count
    return counts


def compute_warnings(
    groups_out: list[dict[str, Any]],
    history: list[dict[str, Any]],
    stuck_runs: int = DEFAULT_STUCK_RUNS,
    too_fine_limit: int = DEFAULT_TOO_FINE_LIMIT,
    same_inputs: bool = True,
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    current_counts = {g['key']: g['count'] for g in groups_out}
    history_counts = [run_key_counts(run) for run in history]

    if history_counts:
        all_counts = [*history_counts, current_counts]
        for key in sorted(current_counts):
            streak = 0
            for counts in reversed(all_counts):
                if counts.get(key, 0) > 0:
                    streak += 1
                else:
                    break
            if streak >= stuck_runs:
                warnings.append({
                    'type': 'STUCK',
                    'key': key,
                    'runs': streak,
                    'message': f'STUCK: {key} present in {streak} consecutive runs (key may be too coarse or fix is wrong)',
                })

        prev_counts = history_counts[-1]
        if not same_inputs:
            warnings.append({
                'type': 'INPUTS DIFFER',
                'message': (
                    'INPUTS DIFFER: the previous run used different inputs; rerun that batch '
                    '(same seed) to check SPLIT, MERGE and masking versus regression'
                ),
            })
            prev_counts = {}
        for key in sorted(current_counts):
            prev_count = prev_counts.get(key, 0)
            cur_count = current_counts[key]
            if 0 < cur_count < prev_count:
                warnings.append({
                    'type': 'SPLIT',
                    'key': key,
                    'previous_count': prev_count,
                    'current_count': cur_count,
                    'message': (
                        f'SPLIT: {key} dropped from {prev_count} to {cur_count} '
                        '(leftovers may be a second bug; consider splitting)'
                    ),
                })

        vanished = sorted(k for k, cnt in prev_counts.items() if cnt > 0 and current_counts.get(k, 0) == 0)
        if len(vanished) >= 2:
            warnings.append({
                'type': 'MERGE',
                'keys': vanished,
                'message': (
                    f'MERGE: {len(vanished)} keys went to 0 together ({", ".join(vanished)}); '
                    'they were probably one bug'
                ),
            })

    small_count = sum(1 for g in groups_out if g['count'] <= 2)
    if small_count > too_fine_limit:
        warnings.append({
            'type': 'TOO FINE',
            'count': small_count,
            'threshold': too_fine_limit,
            'message': (
                f'TOO FINE: {small_count} keys have count 1 or 2 (limit {too_fine_limit}); '
                'key likely still holds input-specific detail'
            ),
        })

    return warnings


def summarize(
    records: list[dict[str, Any]],
    history: list[dict[str, Any]] | None = None,
    stuck_runs: int = DEFAULT_STUCK_RUNS,
    too_fine_limit: int = DEFAULT_TOO_FINE_LIMIT,
) -> dict[str, Any]:
    pass_ids: list[str] = []
    pass_tag_counts: Counter[str] = Counter()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for rec in records:
        key = fingerprint_record(rec)
        if key is None:
            pass_ids.append(rec['id'])
            for tag in set(rec.get('tags', [])):
                pass_tag_counts[tag] += 1
        else:
            grouped[key].append(rec)

    pass_ids.sort()
    total_passes = len(pass_ids)

    runs = history or []
    prev_run = runs[-1] if runs else None
    prev_keys: set[str] = set()
    prev_fail_ids: set[str] = set()
    prev_fail_stage: dict[str, str] = {}
    prev_pass_ids: set[str] = set()
    if prev_run is not None:
        validate_run(prev_run, 'previous')
        for prev_group in prev_run['groups']:
            if isinstance(prev_group, dict) and isinstance(prev_group.get('key'), str):
                prev_keys.add(prev_group['key'])
                exact = prev_group.get('first_stage') if isinstance(prev_group.get('first_stage'), dict) else {}
                for pid in prev_group.get('ids', []):
                    if isinstance(pid, str):
                        prev_fail_ids.add(pid)
                        prev_fail_stage[pid] = exact.get(pid) or prev_group['key'].split(' | ', 1)[0]
        for pid in prev_run.get('pass_ids', []):
            if isinstance(pid, str):
                prev_pass_ids.add(pid)
    current_ids = {rec['id'] for rec in records}
    same_inputs = prev_run is None or current_ids == (prev_fail_ids | prev_pass_ids)
    if not same_inputs:
        prev_fail_ids = set()
        prev_fail_stage = {}
        prev_pass_ids = set()

    groups_out: list[dict[str, Any]] = []
    for key, items in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        count = len(items)
        ids = sorted(item['id'] for item in items)
        shortest = min(items, key=lambda item: (record_size(item), item['id']))['id']

        group_tag_counts: Counter[str] = Counter()
        for item in items:
            for tag in set(item.get('tags', [])):
                group_tag_counts[tag] += 1

        ranked_tags = []
        for tag, tag_count in group_tag_counts.items():
            fail_rate = tag_count / count
            pass_rate = (pass_tag_counts[tag] / total_passes) if total_passes > 0 else 0.0
            delta = fail_rate - pass_rate
            if fail_rate > pass_rate and (delta >= MIN_TAG_DELTA or total_passes == 0):
                ranked_tags.append((delta, fail_rate, tag, pass_rate))
        ranked_tags.sort(key=lambda row: (-row[0], -row[1], row[2]))
        top_tags = [
            {'tag': tag, 'fail_rate': round(fail_rate, 4), 'pass_rate': round(pass_rate, 4)}
            for _, fail_rate, tag, pass_rate in ranked_tags[:MAX_TAGS_PER_GROUP]
        ]

        entry: dict[str, Any] = {
            'key': key,
            'count': count,
            'shortest_id': shortest,
            'ids': ids,
            'tags': top_tags,
            # Exact first stage per input (with #n), so a later run can order per-item stages.
            'first_stage': {item['id']: first_failing_stage(item) for item in sorted(items, key=lambda i: i['id'])},
        }
        if prev_run is not None:
            if key in prev_keys:
                entry['status'] = 'SEEN'
            else:
                # Masking: it failed last run at an earlier stage, so this stage was "can't tell".
                # Regression: it passed last run, or failed at a later stage, so this stage used to match.
                # Same stage: it failed here before too, in a different way.
                since = {'masking': 0, 'regression': 0, 'same_stage': 0, 'unknown': 0}
                for item in items:
                    order = [st.get('name') for st in item['stages']]
                    stage = first_failing_stage(item)
                    before = prev_fail_stage.get(item['id'])
                    if before is not None and before not in order and stage_base(before) == before:
                        # An older run without exact stages: compare by stage, first call.
                        order = [stage_base(n) for n in order]
                        stage = stage_base(stage)
                    if item['id'] in prev_pass_ids:
                        since['regression'] += 1
                    elif before is None or before not in order:
                        since['unknown'] += 1
                    elif order.index(before) < order.index(stage):
                        since['masking'] += 1
                    elif order.index(before) > order.index(stage):
                        since['regression'] += 1
                    else:
                        since['same_stage'] += 1
                entry['status'] = 'NEW'
                entry['since'] = since
        groups_out.append(entry)

    warnings = compute_warnings(groups_out, runs, stuck_runs=stuck_runs, too_fine_limit=too_fine_limit,
                                same_inputs=same_inputs)
    warnings.extend(proportional_warnings(grouped))
    warnings.extend(shifted_warnings(grouped))
    warnings.extend(universal_warnings(groups_out, len(records)))

    return {
        'total': len(records),
        'passes': total_passes,
        'failures': len(records) - total_passes,
        'pass_ids': pass_ids,
        'groups': groups_out,
        'warnings': warnings,
    }


def format_pct(rate: float) -> str:
    return f'{round(rate * 100)}%'


def format_table(result: dict[str, Any], has_since: bool) -> str:
    header_line = (
        f'Total: {result["total"]}  Passes: {result["passes"]}  '
        f'Failures: {result["failures"]}  Groups: {len(result["groups"])}'
    )
    lines = [header_line]
    if result['groups']:
        columns = ['count', 'key', 'shortest', 'tags']
        if has_since:
            columns.insert(0, 'status')

        rows: list[list[str]] = []
        for group in result['groups']:
            tags_text = ', '.join(
                f'{t["tag"]} ({format_pct(t["fail_rate"])} vs {format_pct(t["pass_rate"])})'
                for t in group['tags']
            ) or '-'
            row = [str(group['count']), group['key'], group['shortest_id'], tags_text]
            if has_since:
                if group['status'] == 'SEEN':
                    status_text = 'SEEN'
                else:
                    info = group['since']
                    parts = [f'masking: {info["masking"]}', f'regression: {info["regression"]}']
                    if info['same_stage']:
                        parts.append(f'same stage: {info["same_stage"]}')
                    if info['unknown']:
                        parts.append(f'new: {info["unknown"]}')
                    status_text = f'NEW ({", ".join(parts)})'
                row.insert(0, status_text)
            rows.append(row)

        widths = [max(len(col), *(len(row[i]) for row in rows)) for i, col in enumerate(columns)]
        lines.append('  '.join(col.ljust(widths[i]) for i, col in enumerate(columns)).rstrip())
        lines.append('  '.join('-' * widths[i] for i in range(len(columns))).rstrip())
        for row in rows:
            lines.append('  '.join(row[i].ljust(widths[i]) for i, col in enumerate(columns)).rstrip())

    for warning in result.get('warnings', []):
        lines.append(f'WARNING {warning["message"]}')

    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Group differential-test failures into deterministic bug fingerprints.')
    parser.add_argument('input', nargs='?', help='JSONL file path (default: stdin)')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit JSON instead of a table')
    parser.add_argument(
        '--since',
        action='append',
        metavar='FILE',
        help='Previous --json run output or JSON array history file (repeatable in chronological order)',
    )
    parser.add_argument(
        '--stuck-runs',
        type=int,
        default=DEFAULT_STUCK_RUNS,
        metavar='N',
        help=f'Consecutive runs before a key triggers STUCK (default: {DEFAULT_STUCK_RUNS})',
    )
    parser.add_argument(
        '--too-fine',
        type=int,
        default=DEFAULT_TOO_FINE_LIMIT,
        metavar='N',
        help=f'Max count-1/2 keys before TOO FINE warning (default: {DEFAULT_TOO_FINE_LIMIT})',
    )
    parser.add_argument(
        '--provenance',
        metavar='FILE',
        help='Optional join sidecar (.meta.json) to record provenance hashes in --json output',
    )
    args = parser.parse_args(argv)

    try:
        if args.stuck_runs < 2:
            raise FingerprintError('--stuck-runs must be at least 2')
        if args.too_fine < 1:
            raise FingerprintError('--too-fine must be at least 1')

        if args.input and args.input != '-':
            try:
                raw_bytes = Path(args.input).read_bytes()
            except OSError as exc:
                raise FingerprintError(f'cannot read {args.input}: {exc}') from exc
            # Split on newline only: str.splitlines also breaks on U+2028, U+0085 and others, which
            # are legal inside JSON strings.
            raw_lines = raw_bytes.decode('utf-8').split('\n')
        else:
            raw_text = sys.stdin.read()
            raw_bytes = raw_text.encode('utf-8')
            raw_lines = raw_text.split('\n')

        provenance: dict[str, Any] | None = None
        if args.provenance:
            try:
                prov_bytes = Path(args.provenance).read_bytes()
                json.loads(prov_bytes.decode('utf-8'))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise FingerprintError(f'cannot read --provenance {args.provenance}: {exc}') from exc
            provenance = {
                'input_sha': hashlib.sha256(raw_bytes).hexdigest(),
                'join_meta_sha': hashlib.sha256(prov_bytes).hexdigest(),
                'since': [str(Path(p).resolve()) for p in (args.since or [])],
                'stuck_runs': args.stuck_runs,
                'too_fine': args.too_fine,
            }

        history = load_history(args.since) if args.since else []
        records = parse_jsonl(raw_lines)
        result = summarize(
            records,
            history=history,
            stuck_runs=args.stuck_runs,
            too_fine_limit=args.too_fine,
        )
        if provenance is not None:
            result['provenance'] = provenance
    except FingerprintError as exc:
        print(f'fingerprint.py: {exc}', file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(format_table(result, has_since=bool(history)), end='')
    return 0


if __name__ == '__main__':
    sys.exit(main())
