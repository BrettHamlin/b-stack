#!/usr/bin/env python3
"""Propose candidate checkpoints by profiling and tracing a Python entry point.

Usage:
  python3 propose.py --entry pkg.run inputs.jsonl [--input-field input] [--path DIR ...]
                     [--package PKG] [--depth 1] [--json] [--write checkpoints.json]

Runs the entry point twice per input (under sys.setprofile, then sys.settrace)
and reports package functions called from it in first-call order:
  - order, dotted name, defining file:line
  - calls per input (min/median/max) and share of inputs that reach it
  - output type and median serialized size in bytes
  - determinism across two runs
  - share of the package's executed lines running under it (TOO COARSE if > 50%,
    with direct callees suggested as sub-checkpoints)
  - serialization warnings (object, set, xml-element, memory-address, timestamp)
  - MONOLITH warning when fewer than 2 package functions are called

Exit 0 on success, 2 on usage or input error.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import copy
import json
from pathlib import Path
import statistics
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    diff_path,
    CheckpointsError,
    DEFAULT_MAX_DEPTH,
    add_sys_paths,
    canonical_json,
    detect_serialization_warnings,
    load_jsonl,
    resolve_dotted,
    serialize,
)

SKIP_QUALNAME_TOKENS = ('<locals>', '<lambda>', '<listcomp>', '<dictcomp>', '<setcomp>', '<genexpr>', '<module>')
TOO_COARSE_THRESHOLD = 0.50


def _in_package(mod_name: str, package: str) -> bool:
    return mod_name == package or mod_name.startswith(package + '.')


def _frame_dotted(frame: Any, package: str) -> tuple[str, str, int] | None:
    mod_name = frame.f_globals.get('__name__', '')
    if not isinstance(mod_name, str) or not _in_package(mod_name, package):
        return None
    code = frame.f_code
    name = code.co_name
    if name.startswith('__') and name.endswith('__'):
        return None
    qualname = getattr(code, 'co_qualname', name)
    if any(tok in qualname for tok in SKIP_QUALNAME_TOKENS):
        return None
    dotted = f'{mod_name}.{qualname}'
    return dotted, code.co_filename, code.co_firstlineno


def _short_names(targets: list[str]) -> list[str]:
    base_counts = Counter(t.rsplit('.', 1)[-1] for t in targets)
    used: set[str] = set()
    names: list[str] = []
    for target in targets:
        parts = target.split('.')
        short = parts[-1]
        if base_counts[short] > 1 and len(parts) >= 2:
            short = f'{parts[-2]}_{parts[-1]}'
        candidate = short
        suffix = 2
        while candidate in used:
            candidate = f'{short}_{suffix}'
            suffix += 1
        used.add(candidate)
        names.append(candidate)
    return names


def _format_location(filename: str, lineno: int) -> str:
    try:
        rel = Path(filename).resolve().relative_to(Path.cwd().resolve())
        return f'{rel}:{lineno}'
    except Exception:
        return f'{filename}:{lineno}'


def _median_int(values: list[int]) -> int:
    if not values:
        return 0
    return int(round(statistics.median(values)))


def propose(
    entry_dotted: str,
    inputs: list[dict[str, Any]],
    *,
    input_field: str = 'input',
    package: str | None = None,
    depth: int = 1,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> dict[str, Any]:
    if depth < 1:
        raise CheckpointsError('--depth must be at least 1')
    _, _, entry_fn = resolve_dotted(entry_dotted)
    if not callable(entry_fn):
        raise CheckpointsError(f'entry {entry_dotted!r} is not callable')

    target_pkg = package or entry_dotted.split('.', 1)[0]
    entry_code = getattr(entry_fn, '__code__', None)

    for idx, rec in enumerate(inputs, 1):
        if input_field not in rec:
            raise CheckpointsError(f'input record {rec["id"]!r} (row {idx}): missing field {input_field!r}')

    # Pass 1: sys.setprofile for call order, counts, types, sizes, warnings, sub-callees, pass-1 outputs.
    first_order: list[str] = []
    seen_candidates: set[str] = set()
    locations: dict[str, tuple[str, int]] = {}
    calls_per_input: dict[str, list[int]] = defaultdict(list)
    output_types: dict[str, Counter[str]] = defaultdict(Counter)
    output_sizes: dict[str, list[int]] = defaultdict(list)
    ser_warnings: dict[str, set[str]] = defaultdict(set)
    direct_callees: dict[str, list[str]] = defaultdict(list)
    direct_callees_seen: dict[str, set[str]] = defaultdict(set)
    pass1_outputs: dict[str, list[list[str]]] = defaultdict(list)
    none_returns: Counter[str] = Counter()
    total_returns: Counter[str] = Counter()
    mutated_args: dict[str, Counter[int]] = defaultdict(Counter)
    arg_snap_depth = min(max_depth, 3)

    for rec in inputs:
        arg = copy.deepcopy(rec[input_field])
        frame_stack: list[tuple[Any, str | None, list[tuple[int, str, str]] | None]] = []
        in_entry = False
        entry_depth = 0
        input_counts: Counter[str] = Counter()
        input_outputs: dict[str, list[str]] = defaultdict(list)

        def profiler(frame: Any, event: str, event_arg: Any) -> None:
            nonlocal in_entry, entry_depth
            if event == 'call':
                if not in_entry:
                    if entry_code is None or frame.f_code is entry_code:
                        in_entry = True
                        entry_depth = 0
                        frame_stack.append((frame, None, None))
                    return
                entry_depth += 1
                info = _frame_dotted(frame, target_pkg)
                dotted = info[0] if info is not None else None
                parent_dotted = frame_stack[-1][1] if frame_stack else None

                if dotted is not None and parent_dotted is not None and parent_dotted in seen_candidates:
                    if dotted not in direct_callees_seen[parent_dotted]:
                        direct_callees_seen[parent_dotted].add(dotted)
                        direct_callees[parent_dotted].append(dotted)

                if dotted is not None and 1 <= entry_depth <= depth:
                    if dotted not in seen_candidates:
                        seen_candidates.add(dotted)
                        first_order.append(dotted)
                        locations[dotted] = (info[1], info[2])
                    input_counts[dotted] += 1
                    arg_snaps: list[tuple[int, str, str]] = []
                    code = frame.f_code
                    for idx_a in range(code.co_argcount):
                        pname = code.co_varnames[idx_a]
                        if pname in frame.f_locals:
                            try:
                                snap = canonical_json(serialize(frame.f_locals[pname], max_depth=arg_snap_depth))
                                arg_snaps.append((idx_a, pname, snap))
                            except Exception:
                                pass
                    frame_stack.append((frame, dotted, arg_snaps))
                else:
                    frame_stack.append((frame, None, None))
            elif event == 'return':
                if not in_entry or not frame_stack:
                    return
                top_frame, dotted, arg_snaps = frame_stack[-1]
                if top_frame is not frame:
                    return
                frame_stack.pop()
                if entry_depth == 0:
                    in_entry = False
                    return
                entry_depth -= 1
                if dotted is not None:
                    total_returns[dotted] += 1
                    if event_arg is None:
                        none_returns[dotted] += 1
                        if arg_snaps:
                            for idx_a, pname, before_snap in arg_snaps:
                                if pname in frame.f_locals:
                                    try:
                                        after_snap = canonical_json(serialize(frame.f_locals[pname], max_depth=arg_snap_depth))
                                        if after_snap != before_snap:
                                            mutated_args[dotted][idx_a] += 1
                                    except Exception:
                                        pass
                    ser = serialize(event_arg, max_depth=max_depth)
                    encoded = canonical_json(ser)
                    output_types[dotted][type(event_arg).__name__] += 1
                    output_sizes[dotted].append(len(encoded.encode('utf-8')))
                    for w in detect_serialization_warnings(event_arg, ser, max_depth=max_depth):
                        ser_warnings[dotted].add(w)
                    input_outputs[dotted].append(encoded)

        sys.setprofile(profiler)
        try:
            entry_fn(arg)
        except Exception:
            pass
        finally:
            sys.setprofile(None)

        for dotted in first_order:
            calls_per_input[dotted].append(input_counts.get(dotted, 0))
            pass1_outputs[dotted].append(input_outputs.get(dotted, []))
        # Backfill inputs seen before a newly discovered candidate.
        n_seen_so_far = len(calls_per_input[first_order[0]]) if first_order else 0
        for dotted in first_order:
            while len(calls_per_input[dotted]) < n_seen_so_far:
                calls_per_input[dotted].insert(0, 0)
                pass1_outputs[dotted].insert(0, [])

    # Pass 2: sys.settrace for line coverage ("code under it") and determinism check.
    total_pkg_lines: set[tuple[str, int]] = set()
    candidate_lines: dict[str, set[tuple[str, int]]] = defaultdict(set)
    pass2_outputs: dict[str, list[list[str]]] = defaultdict(list)

    for rec in inputs:
        arg = copy.deepcopy(rec[input_field])
        active_candidates: list[str] = []
        frame_tags: dict[int, str | None] = {}
        in_entry = False
        entry_depth = 0
        input_outputs2: dict[str, list[str]] = defaultdict(list)

        def tracer(frame: Any, event: str, event_arg: Any) -> Any:
            nonlocal in_entry, entry_depth
            if event == 'call':
                if not in_entry:
                    if entry_code is None or frame.f_code is entry_code:
                        in_entry = True
                        entry_depth = 0
                        frame_tags[id(frame)] = '__entry__'
                        return tracer
                    return None
                entry_depth += 1
                info = _frame_dotted(frame, target_pkg)
                dotted = info[0] if (info is not None and 1 <= entry_depth <= depth and info[0] in seen_candidates) else None
                frame_tags[id(frame)] = dotted
                if dotted is not None:
                    active_candidates.append(dotted)
                return tracer
            if event == 'line':
                mod_name = frame.f_globals.get('__name__', '')
                if isinstance(mod_name, str) and _in_package(mod_name, target_pkg):
                    line_key = (frame.f_code.co_filename, frame.f_lineno)
                    total_pkg_lines.add(line_key)
                    for cand in active_candidates:
                        candidate_lines[cand].add(line_key)
                return tracer
            if event == 'return':
                tag = frame_tags.pop(id(frame), None)
                if tag == '__entry__':
                    in_entry = False
                    return None
                if in_entry and entry_depth > 0:
                    entry_depth -= 1
                if tag is not None:
                    if active_candidates and active_candidates[-1] == tag:
                        active_candidates.pop()
                    elif tag in active_candidates:
                        active_candidates.remove(tag)
                    ser = serialize(event_arg, max_depth=max_depth)
                    input_outputs2[tag].append(canonical_json(ser))
                return None
            return tracer

        sys.settrace(tracer)
        try:
            entry_fn(arg)
        except Exception:
            pass
        finally:
            sys.settrace(None)

        for dotted in first_order:
            pass2_outputs[dotted].append(input_outputs2.get(dotted, []))

    total_inputs = len(inputs)
    total_lines_count = len(total_pkg_lines)
    short_names = _short_names(first_order)

    candidates: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    if len(first_order) < 2:
        warnings.append({
            'type': 'MONOLITH',
            'count': len(first_order),
            'message': (
                f'MONOLITH: entry {entry_dotted} calls {len(first_order)} package function(s) at depth {depth}; '
                'add seams or refactor into stages first (or try --depth 2)'
            ),
        })

    for idx, (dotted, short_name) in enumerate(zip(first_order, short_names), 1):
        counts = calls_per_input[dotted]
        min_calls = min(counts) if counts else 0
        med_calls = _median_int(counts)
        max_calls = max(counts) if counts else 0
        reached = sum(1 for c in counts if c > 0)
        reach = (reached / total_inputs) if total_inputs > 0 else 0.0
        out_type = output_types[dotted].most_common(1)[0][0] if output_types[dotted] else 'NoneType'
        med_size = _median_int(output_sizes[dotted])
        deterministic = pass1_outputs[dotted] == pass2_outputs[dotted]
        code_share = (len(candidate_lines[dotted]) / total_lines_count) if total_lines_count > 0 else 0.0
        too_coarse = code_share > TOO_COARSE_THRESHOLD
        sub_checkpoints = direct_callees.get(dotted, []) if too_coarse else []
        returns_none = total_returns[dotted] > 0 and (none_returns[dotted] / total_returns[dotted]) > 0.5
        suggested_capture: str | None = None
        if returns_none and mutated_args[dotted]:
            best_idx = sorted(mutated_args[dotted].items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            suggested_capture = f'arg:{best_idx}'

        flags: list[str] = []
        if not deterministic:
            # Name the field that changed between runs, so it can go straight into "ignore".
            field = None
            for runs1, runs2 in zip(pass1_outputs[dotted], pass2_outputs[dotted]):
                for e1, e2 in zip(runs1, runs2):
                    if e1 != e2:
                        field = diff_path(json.loads(e1), json.loads(e2))
                        break
                if field:
                    break
            flags.append(f'NONDETERMINISTIC({field})' if field else 'NONDETERMINISTIC')
        if too_coarse:
            flags.append('TOO COARSE')
        if returns_none:
            flags.append(f'returns-none(capture:{suggested_capture})' if suggested_capture else 'returns-none')
        cand_ser_warnings = sorted(ser_warnings[dotted])
        if cand_ser_warnings:
            flags.append('ser:' + ','.join(cand_ser_warnings))

        if too_coarse:
            sub_text = ', '.join(sub_checkpoints) if sub_checkpoints else 'none observed (refactor or inspect)'
            warnings.append({
                'type': 'TOO COARSE',
                'target': dotted,
                'code_share': round(code_share, 4),
                'sub_checkpoints': sub_checkpoints,
                'message': (
                    f'TOO COARSE: {dotted} covers {round(code_share * 100)}% of executed package lines '
                    f'(> 50%); consider sub-checkpoints: {sub_text}'
                ),
            })

        filename, lineno = locations[dotted]
        candidates.append({
            'order': idx,
            'name': short_name,
            'target': dotted,
            'location': _format_location(filename, lineno),
            'calls': {'min': min_calls, 'median': med_calls, 'max': max_calls},
            'reach': round(reach, 4),
            'output_type': out_type,
            'size_bytes': med_size,
            'deterministic': deterministic,
            'code_share': round(code_share, 4),
            'too_coarse': too_coarse,
            'returns_none': returns_none,
            'suggested_capture': suggested_capture,
            'sub_checkpoints': sub_checkpoints,
            'serialization_warnings': cand_ser_warnings,
            'flags': flags,
            'why': '',
        })

    return {
        'entry': entry_dotted,
        'input': input_field,
        'package': target_pkg,
        'depth': depth,
        'inputs': total_inputs,
        'executed_package_lines': total_lines_count,
        'candidates': candidates,
        'warnings': warnings,
    }


def build_contract(result: dict[str, Any], *, max_depth: int = DEFAULT_MAX_DEPTH) -> dict[str, Any]:
    checkpoints = []
    for c in result['candidates']:
        entry: dict[str, Any] = {
            'name': c['name'],
            'target': c['target'],
            'why': c['why'],
        }
        if c.get('suggested_capture'):
            entry['capture'] = c['suggested_capture']
        checkpoints.append(entry)
    return {
        'entry': result['entry'],
        'input': result['input'],
        'serialize': {
            'max_depth': max_depth,
        },
        'checkpoints': checkpoints,
    }


def format_table(result: dict[str, Any]) -> str:
    lines = [
        f'Entry: {result["entry"]}  Package: {result["package"]}  Depth: {result["depth"]}  '
        f'Inputs: {result["inputs"]}  Candidates: {len(result["candidates"])}'
    ]
    if result['candidates']:
        columns = ['order', 'target', 'location', 'calls', 'reach', 'type', 'size', 'det', 'code%', 'flags', 'why']
        rows: list[list[str]] = []
        for c in result['candidates']:
            calls = c['calls']
            calls_text = f'{calls["min"]}/{calls["median"]}/{calls["max"]}'
            rows.append([
                str(c['order']),
                c['target'],
                c['location'],
                calls_text,
                f'{round(c["reach"] * 100)}%',
                c['output_type'],
                f'{c["size_bytes"]}B',
                'yes' if c['deterministic'] else 'NO',
                f'{round(c["code_share"] * 100)}%',
                ' '.join(c['flags']) or '-',
                c['why'],
            ])
        widths = [max(len(col), *(len(row[i]) for row in rows)) for i, col in enumerate(columns)]
        lines.append('  '.join(col.ljust(widths[i]) for i, col in enumerate(columns)).rstrip())
        lines.append('  '.join('-' * widths[i] for i in range(len(columns))).rstrip())
        for row in rows:
            lines.append('  '.join(row[i].ljust(widths[i]) for i, col in enumerate(columns)).rstrip())

    for w in result['warnings']:
        lines.append(f'WARNING {w["message"]}')
    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Propose candidate checkpoints from a Python entry point.')
    parser.add_argument('--entry', required=True, help='Dotted path of the entry function (e.g. payroll.run)')
    parser.add_argument('inputs', help='Sample inputs JSONL path')
    parser.add_argument('--input-field', default='input', help='JSONL field passed as the single argument (default: input)')
    parser.add_argument('--path', action='append', default=[], metavar='DIR',
                        help='Directory to prepend to sys.path (repeatable)')
    parser.add_argument('--package', help='Target package prefix to inspect (default: top-level package of --entry)')
    parser.add_argument('--depth', type=int, default=1, metavar='N',
                        help='Call depth from entry to inspect (default: 1)')
    parser.add_argument('--max-depth', type=int, default=DEFAULT_MAX_DEPTH, metavar='N',
                        help=f'Serializer recursion depth limit (default: {DEFAULT_MAX_DEPTH})')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit JSON instead of a table')
    parser.add_argument('--write', metavar='FILE', help='Write proposed contract to FILE (e.g. checkpoints.json)')
    args = parser.parse_args(argv)

    try:
        add_sys_paths(args.path)
        inputs = load_jsonl(args.inputs)
        result = propose(
            args.entry,
            inputs,
            input_field=args.input_field,
            package=args.package,
            depth=args.depth,
            max_depth=args.max_depth,
        )
        if args.write:
            contract = build_contract(result, max_depth=args.max_depth)
            Path(args.write).write_text(json.dumps(contract, indent=2) + '\n', encoding='utf-8')
    except (CheckpointsError, OSError) as exc:
        print(f'propose.py: {exc}', file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(format_table(result), end='')
    return 0


if __name__ == '__main__':
    sys.exit(main())
