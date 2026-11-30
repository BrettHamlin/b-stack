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
  strings      first-differing offset bucket (0-15, 16-63, 64-255, 256+) and
               length gap (len=0, len+1, len-10, ...)
  error        error type before ':' or normalised first line
  other        JSON type name or transition (e.g. string->number, true->false)

Exit 0 on success, 2 on usage or input error.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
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
        if math.isnan(a) and math.isnan(b):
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
    if math.isnan(diff) or math.isinf(diff):
        return str(diff)
    sign = '+' if diff > 0 else '-'
    mag = abs(diff)
    exp = math.floor(math.log10(mag))
    unit = 10 ** exp
    lead = int(mag / unit + 1e-12)
    if lead >= 10:
        lead = 1
        exp += 1
    if exp > 9 or exp < -6:
        return f'{sign}{lead}e{exp}'
    if exp >= 0:
        return f'{sign}{lead * (10 ** exp)}'
    return f'{sign}{lead * (10 ** exp):.{abs(exp)}f}'


def bucket_number_gap(expected: int | float, actual: int | float) -> str:
    if expected != 0 and actual != 0 and math.isfinite(expected) and math.isfinite(actual):
        ratio = actual / expected
        if math.isclose(ratio, -1.0, rel_tol=1e-9, abs_tol=0.0):
            return 'x-1'
        for exp in RATIO_EXPONENTS:
            target = 10 ** exp
            if math.isclose(ratio, target, rel_tol=1e-9, abs_tol=0.0):
                return f'x{target:g}' if exp < 0 else f'x{target}'
    return bucket_signed_gap(actual - expected)


def bucket_string_diff(expected: str, actual: str) -> str:
    limit = min(len(expected), len(actual))
    idx = limit
    for i in range(limit):
        if expected[i] != actual[i]:
            idx = i
            break
    if idx <= 15:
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
        return float(value) if math.isfinite(value) else None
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
    exp_num = try_parse_float(expected)
    act_num = try_parse_float(actual)
    if exp_num is not None and act_num is not None and exp_num == act_num:
        return 'numeric-format'
    return None


def normalize_error(error: str) -> str:
    first_line = error.strip().splitlines()[0].strip() if error.strip() else 'unknown'
    if ':' in first_line:
        prefix = first_line.split(':', 1)[0].strip()
        if prefix and len(prefix) <= 40 and ' ' not in prefix:
            return prefix
    cleaned = QUOTED_RE.sub('<str>', first_line)
    cleaned = NUM_RE.sub('<n>', cleaned)
    cleaned = SPACE_RE.sub(' ', cleaned).strip()
    return cleaned[:40] if cleaned else 'unknown'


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


def fingerprint_record(record: dict[str, Any]) -> str | None:
    """Return the fingerprint key for a failing record, or None if all stages pass."""
    stages = record.get('stages')
    if not isinstance(stages, list):
        raise FingerprintError(f'record {record.get("id")!r}: "stages" must be a list')
    for stage in stages:
        if not isinstance(stage, dict) or not isinstance(stage.get('name'), str):
            raise FingerprintError(f'record {record.get("id")!r}: each stage needs a string "name"')
        name = stage['name']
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


def summarize(records: list[dict[str, Any]], since: dict[str, Any] | None = None) -> dict[str, Any]:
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

    prev_keys: set[str] = set()
    prev_fail_ids: set[str] = set()
    prev_pass_ids: set[str] = set()
    if since is not None:
        if not isinstance(since, dict) or not isinstance(since.get('groups'), list):
            raise FingerprintError('--since file must be JSON produced by fingerprint.py --json')
        for prev_group in since['groups']:
            if isinstance(prev_group, dict) and isinstance(prev_group.get('key'), str):
                prev_keys.add(prev_group['key'])
                for pid in prev_group.get('ids', []):
                    if isinstance(pid, str):
                        prev_fail_ids.add(pid)
        for pid in since.get('pass_ids', []):
            if isinstance(pid, str):
                prev_pass_ids.add(pid)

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
        }
        if since is not None:
            if key in prev_keys:
                entry['status'] = 'SEEN'
            else:
                from_failing = sum(1 for i in ids if i in prev_fail_ids)
                from_passing = sum(1 for i in ids if i in prev_pass_ids)
                unknown = count - from_failing - from_passing
                entry['status'] = 'NEW'
                entry['since'] = {
                    'from_failing': from_failing,
                    'from_passing': from_passing,
                    'unknown': unknown,
                }
        groups_out.append(entry)

    return {
        'total': len(records),
        'passes': total_passes,
        'failures': len(records) - total_passes,
        'pass_ids': pass_ids,
        'groups': groups_out,
    }


def format_pct(rate: float) -> str:
    return f'{round(rate * 100)}%'


def format_table(result: dict[str, Any], has_since: bool) -> str:
    header_line = (
        f'Total: {result["total"]}  Passes: {result["passes"]}  '
        f'Failures: {result["failures"]}  Groups: {len(result["groups"])}'
    )
    if not result['groups']:
        return header_line + '\n'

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
                parts = [f'masking: {info["from_failing"]}', f'regression: {info["from_passing"]}']
                if info['unknown']:
                    parts.append(f'new: {info["unknown"]}')
                status_text = f'NEW ({", ".join(parts)})'
            row.insert(0, status_text)
        rows.append(row)

    widths = [max(len(col), *(len(row[i]) for row in rows)) for i, col in enumerate(columns)]
    lines = [
        header_line,
        '  '.join(col.ljust(widths[i]) for i, col in enumerate(columns)).rstrip(),
        '  '.join('-' * widths[i] for i in range(len(columns))).rstrip(),
    ]
    for row in rows:
        lines.append('  '.join(row[i].ljust(widths[i]) for i, col in enumerate(columns)).rstrip())
    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Group differential-test failures into deterministic bug fingerprints.')
    parser.add_argument('input', nargs='?', help='JSONL file path (default: stdin)')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit JSON instead of a table')
    parser.add_argument('--since', metavar='FILE', help='Previous --json output to classify NEW vs SEEN groups')
    args = parser.parse_args(argv)

    try:
        if args.input and args.input != '-':
            try:
                raw_lines = Path(args.input).read_text(encoding='utf-8').splitlines()
            except OSError as exc:
                raise FingerprintError(f'cannot read {args.input}: {exc}') from exc
        else:
            raw_lines = sys.stdin.read().splitlines()

        since_data = None
        if args.since:
            try:
                since_data = json.loads(Path(args.since).read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError) as exc:
                raise FingerprintError(f'cannot read --since {args.since}: {exc}') from exc

        records = parse_jsonl(raw_lines)
        result = summarize(records, since=since_data)
    except FingerprintError as exc:
        print(f'fingerprint.py: {exc}', file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(format_table(result, has_since=args.since is not None), end='')
    return 0


if __name__ == '__main__':
    sys.exit(main())
