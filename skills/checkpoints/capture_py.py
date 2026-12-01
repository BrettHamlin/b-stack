#!/usr/bin/env python3
"""Capture checkpoint outputs from a Python implementation using checkpoints.json.

Usage:
  python3 capture_py.py checkpoints.json inputs.jsonl [--path DIR ...] [-o OUT.jsonl]

Each output JSONL line has:
  {"id": str, "checkpoints": [{"name": str, "value": ..., "error": str|null}]}

Repeated calls to the same checkpoint within one input become name#1, name#2, ...
If a checkpoint raises, its error is recorded and that input stops. If the entry
raises outside any checkpoint, the error is recorded on a final "__entry__" checkpoint.

Exit 0 on success, 2 on usage or input error.
"""
from __future__ import annotations

import argparse
import ast
import copy
import functools
import inspect
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable

from common import (
    CheckpointsError,
    DEFAULT_MAX_DEPTH,
    NESTED_CALL_REASON,
    RECURSIVE_CALL_REASON,
    UNFINISHED_PREVIOUS_REASON,
    add_sys_paths,
    apply_ignore,
    apply_view,
    canonical_json,
    contract_sha,
    load_contract,
    load_jsonl,
    meta_path,
    number_checkpoints,
    parse_perturb_spec,
    perturb_serialized_value,
    resolve_dotted,
    serialize,
    sha256_bytes,
    sha256_file,
    verify_stamp_path,
)


class _RunState:
    def __init__(
        self,
        max_depth: int,
        perturb: dict[str, Callable[[Any], Any]] | None = None,
        perturb_serialized: dict[str, Callable[[Any], Any]] | None = None,
        perturb_spec: tuple[str, int | None] | None = None,
        old_checkpoints: list[dict[str, Any]] | None = None,
        never_feed: frozenset[str] = frozenset(),
    ) -> None:
        self.max_depth = max_depth
        self.perturb = perturb or {}
        self.perturb_serialized = perturb_serialized or {}
        self.perturb_spec = perturb_spec
        self.old_checkpoints = old_checkpoints
        self.call_counts: dict[str, int] = {}
        # Checkpointed calls in progress, and how many times each name has returned or raised, so an
        # isolated sweep never feeds a stage called inside another one or before its predecessor finished.
        self.depth = 0
        self.finished_counts: dict[str, int] = {}
        # Names never fed in this run, and names whose fed call returned as a different occurrence than it was
        # entered as (it called itself), which sends the input round again with them in never_feed.
        self.never_feed = never_feed
        self.mismatched: set[str] = set()
        self.not_isolated: dict[str, str] = {}
        self.perturb_counts: dict[str, int] = {}
        self.events: list[dict[str, Any]] = []
        self.error_recorded = False


def _is_plain_json_value(value: Any) -> bool:
    if value is None or isinstance(value, (bool, int, float)):
        return True
    if isinstance(value, str):
        return not (value.startswith('<cycle:') or value.startswith('<max_depth:'))
    if isinstance(value, list):
        return all(_is_plain_json_value(v) for v in value)
    if isinstance(value, dict):
        if '__type__' in value:
            return False
        return all(_is_plain_json_value(v) for v in value.values())
    return False


def _recorded_through_view_or_ignore(spec_by_name: dict[str, dict[str, Any]], cp: dict[str, Any]) -> bool:
    """True when a recorded checkpoint value is a view or has ignored paths, so it is not the real value."""
    spec = spec_by_name.get(_split_numbered(str(cp.get('name', '')), spec_by_name)[0], {})
    return bool(spec.get('view') or spec.get('ignore'))


def _replace_input_arg(
    fn: Any,
    capture_spec: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Any,
) -> tuple[tuple[Any, ...], dict[str, Any], Any] | None:
    if capture_spec == 'return':
        if args:
            return (replacement, *args[1:]), kwargs, args[0]
        params = list(inspect.signature(fn).parameters.keys())
        if params and params[0] in kwargs:
            return args, {**kwargs, params[0]: replacement}, kwargs[params[0]]
        return None
    arg_key = capture_spec[4:]
    if arg_key.isdigit():
        idx = int(arg_key)
        if idx < len(args):
            new_args = list(args)
            new_args[idx] = replacement
            return tuple(new_args), kwargs, args[idx]
        params = list(inspect.signature(fn).parameters.keys())
        if idx < len(params) and params[idx] in kwargs:
            return args, {**kwargs, params[idx]: replacement}, kwargs[params[idx]]
        return None
    if arg_key in kwargs:
        return args, {**kwargs, arg_key: replacement}, kwargs[arg_key]
    params = list(inspect.signature(fn).parameters.keys())
    if arg_key in params:
        idx = params.index(arg_key)
        if idx < len(args):
            new_args = list(args)
            new_args[idx] = replacement
            return tuple(new_args), kwargs, args[idx]
    return None


def _same_shape(real: Any, recorded: Any) -> bool:
    """True when the argument being replaced looks like the recorded value: same JSON type, same dict keys."""
    if isinstance(real, dict) and isinstance(recorded, dict):
        return set(real) == set(recorded)
    if not isinstance(real, bool) and not isinstance(recorded, bool) and \
            isinstance(real, (int, float)) and isinstance(recorded, (int, float)):
        return True
    return type(real) is type(recorded)


def _find_old_checkpoint_pos(old_cps: list[dict[str, Any]], name: str, call_num: int) -> int | None:
    numbered = f'{name}#{call_num}'
    for idx, cp in enumerate(old_cps):
        if cp.get('name') == numbered:
            return idx
    if call_num == 1:
        for idx, cp in enumerate(old_cps):
            if cp.get('name') == name:
                return idx
    return None


def _input_sha(args: tuple[Any, ...], kwargs: dict[str, Any], max_depth: int) -> str | None:
    """Digest of a call's serialized arguments, or None when serialization cut something off."""
    ser = {'args': [serialize(a, max_depth=max_depth) for a in args],
           'kwargs': {k: serialize(v, max_depth=max_depth) for k, v in kwargs.items()}}

    def cut(v: Any) -> bool:
        if isinstance(v, str):
            return v.startswith('<cycle:') or v.startswith('<max_depth:')
        if isinstance(v, list):
            return any(cut(x) for x in v)
        if isinstance(v, dict):
            return any(cut(x) for x in v.values())
        return False

    return None if cut(ser) else sha256_bytes(canonical_json(ser).encode('utf-8'))


def _split_numbered(event_name: str, contract_names: Any) -> tuple[str, int]:
    """'name#k' -> ('name', k); a plain 'name' is its first call. A contract name is read as written first,
    so a stage named 'parse#1' is not the first call of 'parse'."""
    if event_name in contract_names:
        return event_name, 1
    base, sep, num = event_name.rpartition('#')
    if sep and num.isdigit():
        return base, int(num)
    return event_name, 1


def _extract_captured(fn: Any, capture_spec: str, args: tuple[Any, ...], kwargs: dict[str, Any], result: Any) -> Any:
    if capture_spec == 'return':
        return result
    arg_key = capture_spec[4:]
    if arg_key.isdigit():
        idx = int(arg_key)
        if idx < len(args):
            return args[idx]
        sig = inspect.signature(fn)
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        param_names = list(sig.parameters.keys())
        if idx >= len(param_names):
            raise CheckpointsError(f'capture {capture_spec!r}: index {idx} out of range for {fn.__qualname__}')
        return bound.arguments[param_names[idx]]
    sig = inspect.signature(fn)
    bound = sig.bind(*args, **kwargs)
    bound.apply_defaults()
    if arg_key in bound.arguments:
        return bound.arguments[arg_key]
    if arg_key in kwargs:
        return kwargs[arg_key]
    raise CheckpointsError(f'capture {capture_spec!r}: parameter {arg_key!r} not found in {fn.__qualname__}')


def _format_error(exc: BaseException) -> str:
    msg = str(exc).strip()
    return f'{type(exc).__name__}: {msg}' if msg else type(exc).__name__


def _package_prefixes(entry: str, checkpoints: list[dict[str, Any]]) -> set[str]:
    prefixes = {entry.split('.', 1)[0]}
    for cp in checkpoints:
        prefixes.add(cp['target'].split('.', 1)[0])
    return prefixes


def _in_packages(mod_name: str, prefixes: set[str]) -> bool:
    return any(mod_name == p or mod_name.startswith(p + '.') for p in prefixes)


def _analyze_source(path: Path) -> tuple[set[int], dict[int, int]]:
    """Return (executable_lines_in_functions, {conditional_line: expected_branch_outcomes})."""
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    except (OSError, SyntaxError):
        return set(), {}

    exec_lines: set[int] = set()
    cond_outcomes: dict[int, int] = {}

    def walk_body(stmts: list[ast.stmt], *, is_fn_body: bool = False) -> None:
        for idx, stmt in enumerate(stmts):
            if (is_fn_body and idx == 0 and isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)):
                continue
            exec_lines.add(stmt.lineno)
            if isinstance(stmt, ast.If):
                cond_outcomes[stmt.lineno] = 2
                walk_body(stmt.body)
                walk_body(stmt.orelse)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                cond_outcomes[stmt.lineno] = 2
                walk_body(stmt.body)
                walk_body(stmt.orelse)
            elif hasattr(ast, 'Match') and isinstance(stmt, ast.Match):
                cond_outcomes[stmt.lineno] = max(2, len(stmt.cases))
                for case in stmt.cases:
                    walk_body(case.body)
            elif isinstance(stmt, ast.Try):
                walk_body(stmt.body)
                for handler in stmt.handlers:
                    exec_lines.add(handler.lineno)
                    walk_body(handler.body)
                walk_body(stmt.orelse)
                walk_body(stmt.finalbody)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                walk_body(stmt.body)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk_body(stmt.body, is_fn_body=True)
            elif isinstance(stmt, ast.ClassDef):
                walk_body(stmt.body)

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            walk_body(node.body, is_fn_body=True)
    return exec_lines, cond_outcomes


def _format_cov_path(path: Path, base_dir: Path | None = None) -> str:
    resolved = path.resolve()
    root = (base_dir or Path.cwd()).resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return resolved.as_posix()


def _summarize_coverage(
    prefixes: set[str],
    hit_lines: dict[str, set[int]],
    branch_arcs: dict[str, set[tuple[int, int]]],
    base_dir: Path | None = None,
) -> dict[str, Any]:
    pkg_files: dict[str, Path] = {}
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or not _in_packages(mod_name, prefixes):
            continue
        mod_file = getattr(mod, '__file__', None)
        if isinstance(mod_file, str) and mod_file.endswith('.py'):
            p = Path(mod_file).resolve()
            if p.is_file():
                pkg_files[str(p)] = p

    lines_total = 0
    lines_hit = 0
    branches_total = 0
    branches_hit = 0
    uncovered: list[str] = []

    for fkey in sorted(pkg_files):
        fpath = pkg_files[fkey]
        exec_lines, cond_outcomes = _analyze_source(fpath)
        file_hits = hit_lines.get(fkey, set())
        file_arcs = branch_arcs.get(fkey, set())

        lines_total += len(exec_lines)
        lines_hit += len(exec_lines & file_hits)

        label = _format_cov_path(fpath, base_dir)
        uncov_set: set[int] = set(exec_lines - file_hits)

        for cond_line, expected in sorted(cond_outcomes.items()):
            branches_total += expected
            targets = {dst for src, dst in file_arcs if src == cond_line and dst != cond_line}
            observed = min(len(targets), expected)
            branches_hit += observed
            if observed < expected:
                uncov_set.add(cond_line)

        for lineno in sorted(uncov_set):
            uncovered.append(f'{label}:{lineno}')

    return {
        'lines_hit': lines_hit,
        'lines_total': lines_total,
        'branches_hit': branches_hit,
        'branches_total': branches_total,
        'uncovered': uncovered,
    }


def capture_records(
    contract: dict[str, Any],
    inputs: list[dict[str, Any]],
    *,
    perturb: dict[str, Callable[[Any], Any]] | None = None,
    perturb_serialized: dict[str, Callable[[Any], Any]] | None = None,
    perturb_spec: tuple[str, int | None] | None = None,
    coverage_out: dict[str, Any] | None = None,
    coverage_base_dir: Path | None = None,
    isolated_from_map: dict[str, list[dict[str, Any]]] | None = None,
    not_isolated_out: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Run contract['entry'] over inputs while recording all configured checkpoints."""
    entry_dotted = contract['entry']
    input_field = contract['input']
    cp_specs = contract['checkpoints']
    max_depth = contract.get('serialize', {}).get('max_depth', DEFAULT_MAX_DEPTH)

    _, _, entry_fn = resolve_dotted(entry_dotted)
    if not callable(entry_fn):
        raise CheckpointsError(f'entry {entry_dotted!r} is not callable')

    prefixes = _package_prefixes(entry_dotted, cp_specs)
    spec_by_name = {sp['name']: sp for sp in cp_specs}
    active_state: list[_RunState | None] = [None]
    patches: list[tuple[Any, str, Any]] = []

    try:
        # Resolve all targets first before patching.
        resolved_targets: list[tuple[dict[str, Any], Any, str, Any]] = []
        for spec in cp_specs:
            parent, attr_name, target_obj = resolve_dotted(spec['target'])
            if not callable(target_obj):
                raise CheckpointsError(f'checkpoint target {spec["target"]!r} is not callable')
            resolved_targets.append((spec, parent, attr_name, target_obj))

        def _make_wrapper(fn: Any, spec: dict[str, Any]) -> Any:
            name = spec['name']
            capture_spec = spec.get('capture', 'return')
            view_spec = spec.get('view')
            ignore_paths = spec.get('ignore')

            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                state = active_state[0]
                if state is None:
                    return fn(*args, **kwargs)
                iso_flag: bool | None = None
                iso_reason: str | None = None
                entered_as = 0
                if state.old_checkpoints is not None:
                    state.call_counts[name] = state.call_counts.get(name, 0) + 1
                    entered_as = state.call_counts[name]
                    pos = _find_old_checkpoint_pos(state.old_checkpoints, name, state.call_counts[name])
                    if pos is None:
                        iso_flag, iso_reason = False, 'checkpoint not found in old capture'
                    elif pos == 0:
                        iso_flag, iso_reason = False, 'no earlier checkpoint'
                    elif state.depth > 0:
                        iso_flag, iso_reason = False, NESTED_CALL_REASON
                    elif name in state.never_feed:
                        iso_flag, iso_reason = False, RECURSIVE_CALL_REASON
                    else:
                        prev_cp = state.old_checkpoints[pos - 1]
                        prev_name, prev_num = _split_numbered(prev_cp.get('name', ''), spec_by_name)
                        if state.finished_counts.get(prev_name, 0) < prev_num:
                            iso_flag, iso_reason = False, UNFINISHED_PREVIOUS_REASON
                        elif prev_cp.get('error'):
                            iso_flag, iso_reason = False, 'previous checkpoint errored'
                        elif _recorded_through_view_or_ignore(spec_by_name, prev_cp):
                            iso_flag, iso_reason = False, 'previous checkpoint is recorded through a view or ignore, not its real value'
                        elif not _is_plain_json_value(prev_cp.get('value')):
                            iso_flag, iso_reason = False, 'previous value is not plain JSON data'
                        else:
                            replaced = _replace_input_arg(
                                fn, capture_spec, args, kwargs, copy.deepcopy(prev_cp.get('value')),
                            )
                            if replaced is None:
                                iso_flag, iso_reason = False, 'target has no replaceable input argument'
                            elif not _same_shape(serialize(replaced[2], max_depth=state.max_depth), prev_cp.get('value')):
                                iso_flag, iso_reason = False, (
                                    "the argument it would replace does not have the previous stage's shape "
                                    '(self, or not the previous output: use capture "arg:NAME")'
                                )
                            else:
                                args, kwargs, _ = replaced
                                iso_flag = True
                    if iso_flag is False and iso_reason is not None:
                        state.not_isolated.setdefault(name, iso_reason)
                input_sha = _input_sha(args, kwargs, state.max_depth)
                state.depth += 1
                try:
                    result = fn(*args, **kwargs)
                except Exception as exc:
                    if not state.error_recorded:
                        ev: dict[str, Any] = {'name': name, 'value': None, 'error': _format_error(exc)}
                        if input_sha is not None:
                            ev['input_sha'] = input_sha
                        if iso_flag is True:
                            ev['isolated'] = True
                        elif iso_flag is False:
                            ev['isolated'] = False
                            ev['isolated_reason'] = iso_reason
                        state.events.append(ev)
                        state.error_recorded = True
                    raise
                finally:
                    state.depth -= 1
                    state.finished_counts[name] = state.finished_counts.get(name, 0) + 1
                    if iso_flag is True and state.finished_counts[name] != entered_as:
                        state.mismatched.add(name)
                if capture_spec == 'return' and name in state.perturb:
                    result = state.perturb[name](result)
                if not state.error_recorded:
                    captured = _extract_captured(fn, capture_spec, args, kwargs, result)
                    viewed = apply_view(captured, view_spec)
                    serialized = serialize(viewed, max_depth=state.max_depth)
                    serialized = apply_ignore(serialized, ignore_paths)
                    state.perturb_counts[name] = state.perturb_counts.get(name, 0) + 1
                    if name in state.perturb_serialized:
                        serialized = state.perturb_serialized[name](serialized)
                    elif state.perturb_spec is not None:
                        p_name, p_occ = state.perturb_spec
                        if p_name == name and (p_occ is None or p_occ == state.perturb_counts[name]):
                            serialized = perturb_serialized_value(serialized)
                    ev = {
                        'name': name,
                        'value': serialized,
                        'error': None,
                    }
                    if input_sha is not None:
                        ev['input_sha'] = input_sha
                    if iso_flag is True:
                        ev['isolated'] = True
                    elif iso_flag is False:
                        ev['isolated'] = False
                        ev['isolated_reason'] = iso_reason
                    state.events.append(ev)
                return result
            return wrapper

        for spec, parent, attr_name, target_obj in resolved_targets:
            raw_descriptor = parent.__dict__.get(attr_name) if isinstance(parent, type) else None
            is_static = isinstance(raw_descriptor, staticmethod)
            is_class = isinstance(raw_descriptor, classmethod)
            func_to_wrap = raw_descriptor.__func__ if (is_static or is_class) else target_obj

            wrapped_fn = _make_wrapper(func_to_wrap, spec)
            if is_static:
                replacement: Any = staticmethod(wrapped_fn)
                original_for_restore: Any = raw_descriptor
            elif is_class:
                replacement = classmethod(wrapped_fn)
                original_for_restore = raw_descriptor
            else:
                replacement = wrapped_fn
                original_for_restore = target_obj

            patches.append((parent, attr_name, original_for_restore))
            setattr(parent, attr_name, replacement)

            # Patch any module in the target package(s) that imported this function by name.
            if not isinstance(parent, type):
                for mod_name, mod in list(sys.modules.items()):
                    if mod is None or not _in_packages(mod_name, prefixes):
                        continue
                    try:
                        mod_dict = vars(mod)
                    except TypeError:
                        continue
                    for k, v in list(mod_dict.items()):
                        if v is target_obj and not (mod is parent and k == attr_name):
                            patches.append((mod, k, v))
                            setattr(mod, k, replacement)

        # Re-fetch entry_fn in case entry itself was patched or is in a patched module.
        _, _, entry_fn = resolve_dotted(entry_dotted)

        hit_lines: dict[str, set[int]] = {}
        branch_arcs: dict[str, set[tuple[int, int]]] = {}
        file_cache: dict[str, str] = {}

        def _make_tracer() -> Callable[[Any, str, Any], Any]:
            def trace_call(frame: Any, event: str, _arg: Any) -> Any:
                if event != 'call':
                    return None
                mod_name = frame.f_globals.get('__name__', '')
                if not isinstance(mod_name, str) or not _in_packages(mod_name, prefixes):
                    return None
                raw_file = frame.f_code.co_filename
                fkey = file_cache.get(raw_file)
                if fkey is None:
                    fkey = str(Path(raw_file).resolve())
                    file_cache[raw_file] = fkey
                f_hits = hit_lines.setdefault(fkey, set())
                f_arcs = branch_arcs.setdefault(fkey, set())
                prev = [None]

                def trace_local(f: Any, ev: str, _a: Any) -> Any:
                    if ev == 'line':
                        ln = f.f_lineno
                        f_hits.add(ln)
                        if prev[0] is not None:
                            f_arcs.add((prev[0], ln))
                        prev[0] = ln
                    elif ev == 'return':
                        if prev[0] is not None:
                            f_arcs.add((prev[0], -1))
                    return trace_local

                return trace_local

            return trace_call

        tracer = _make_tracer() if coverage_out is not None else None

        results: list[dict[str, Any]] = []
        for idx, rec in enumerate(inputs, 1):
            if input_field not in rec:
                raise CheckpointsError(f'input record {rec["id"]!r} (row {idx}): missing field {input_field!r}')
            old_cps = isolated_from_map.get(rec['id'], []) if isolated_from_map is not None else None
            never_feed: frozenset[str] = frozenset()
            while True:
                state = _RunState(
                    max_depth=max_depth,
                    perturb=perturb,
                    perturb_serialized=perturb_serialized,
                    perturb_spec=perturb_spec,
                    old_checkpoints=old_cps,
                    never_feed=never_feed,
                )
                active_state[0] = state
                arg = copy.deepcopy(rec[input_field])
                if tracer is not None:
                    sys.settrace(tracer)
                try:
                    entry_fn(arg)
                except Exception as exc:
                    if not state.error_recorded:
                        state.events.append({'name': '__entry__', 'value': None, 'error': _format_error(exc)})
                        state.error_recorded = True
                finally:
                    if tracer is not None:
                        sys.settrace(None)
                    active_state[0] = None
                # A fed call matched by entry order returned as another occurrence (it called itself), so it was
                # fed some other call's old input. Discard this run and run the input again with it never fed.
                if not state.mismatched:
                    break
                never_feed = never_feed | state.mismatched
            if not_isolated_out is not None:
                for nm, reason in state.not_isolated.items():
                    not_isolated_out.setdefault(nm, reason)

            results.append({
                'id': rec['id'],
                'checkpoints': number_checkpoints(state.events),
            })

        if coverage_out is not None:
            coverage_out.update(_summarize_coverage(prefixes, hit_lines, branch_arcs, base_dir=coverage_base_dir))
        return results
    finally:
        for parent, attr_name, original in reversed(patches):
            try:
                setattr(parent, attr_name, original)
            except Exception:
                pass


def _check_verify_stamp(contract_path: str | Path, c_sha: str) -> str:
    stamp_file = verify_stamp_path(contract_path)
    if not stamp_file.is_file():
        raise CheckpointsError(
            f'contract {contract_path} has no verify stamp ({stamp_file}); '
            'run verify.py first (or pass --unverified for propose-time experiments)'
        )
    try:
        stamp = json.loads(stamp_file.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise CheckpointsError(
            f'invalid verify stamp {stamp_file}: {exc}; rerun verify.py'
        ) from exc
    if stamp.get('contract_sha') != c_sha:
        raise CheckpointsError(
            f'verify stamp {stamp_file} is stale (contract changed since verify.py ran); '
            'rerun verify.py before capturing'
        )
    if stamp.get('result') != 'pass':
        raise CheckpointsError(
            f'verify stamp {stamp_file} recorded result={stamp.get("result")!r}; '
            'fix failing checkpoints and rerun verify.py'
        )
    return sha256_file(stamp_file)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Capture checkpoint values from a Python target.')
    parser.add_argument('contract', help='Path to checkpoints.json')
    parser.add_argument('inputs', help='Path to inputs JSONL')
    parser.add_argument('--path', action='append', default=[], metavar='DIR',
                        help='Directory to prepend to sys.path (repeatable)')
    parser.add_argument('-o', '--out', metavar='FILE', help='Output JSONL path (default: stdout)')
    parser.add_argument('--unverified', action='store_true',
                        help='Allow capture without a passing verify stamp (for propose-time experiments only; fails audit.py)')
    parser.add_argument('--no-coverage', action='store_true',
                        help='Disable line/branch coverage tracing (fails audit.py for the old capture)')
    parser.add_argument('--isolated-from', metavar='OLD.jsonl',
                        help='Feed each checkpoint the previous checkpoint value from OLD.jsonl (isolated-stage sweep)')
    args = parser.parse_args(argv)

    try:
        add_sys_paths(args.path)
        contract = load_contract(args.contract)
        c_sha = contract_sha(args.contract)
        stamp_sha: str | None = None
        if not args.unverified:
            stamp_sha = _check_verify_stamp(args.contract, c_sha)
        else:
            stamp_file = verify_stamp_path(args.contract)
            if stamp_file.is_file():
                stamp_sha = sha256_file(stamp_file)
        in_sha = sha256_file(args.inputs)
        inputs = load_jsonl(args.inputs)
        isolated_from_map: dict[str, list[dict[str, Any]]] | None = None
        isolated_from_sha: str | None = None
        not_isolated: dict[str, str] = {}
        if args.isolated_from:
            isolated_from_sha = sha256_file(args.isolated_from)
            old_records = load_jsonl(args.isolated_from)
            isolated_from_map = {r['id']: r.get('checkpoints', []) for r in old_records}
        cov_data: dict[str, Any] | None = None if args.no_coverage else {}
        env_perturb = parse_perturb_spec(os.environ.get('CHECKPOINTS_PERTURB'))
        cov_base: Path | None = Path(args.path[0]).resolve() if args.path else None
        if cov_base is None:
            stamp_file = verify_stamp_path(args.contract)
            if stamp_file.is_file():
                try:
                    stamp_obj = json.loads(stamp_file.read_text(encoding='utf-8'))
                    stamp_cwd = stamp_obj.get('cmd_cwd') if isinstance(stamp_obj, dict) else None
                    if isinstance(stamp_cwd, str) and stamp_cwd:
                        cov_base = Path(stamp_cwd).resolve()
                except (OSError, json.JSONDecodeError):
                    pass
        records = capture_records(
            contract,
            inputs,
            perturb_spec=env_perturb,
            coverage_out=cov_data,
            coverage_base_dir=cov_base,
            isolated_from_map=isolated_from_map,
            not_isolated_out=not_isolated if isolated_from_map is not None else None,
        )
    except CheckpointsError as exc:
        print(f'capture_py.py: {exc}', file=sys.stderr)
        return 2

    lines = [canonical_json(rec) for rec in records]
    payload = ('\n'.join(lines) + '\n') if lines else ''
    if args.out:
        try:
            out_bytes = payload.encode('utf-8')
            Path(args.out).write_bytes(out_bytes)
            meta: dict[str, Any] = {
                'tool': 'capture_py',
                'contract_sha': c_sha,
                'verify_stamp_sha': stamp_sha,
                'inputs_sha': in_sha,
                'output_sha': sha256_bytes(out_bytes),
                'records': len(records),
            }
            if isolated_from_map is not None:
                meta['isolated'] = True
                meta['isolated_from_sha'] = isolated_from_sha
                meta['not_isolated'] = [{'name': k, 'reason': v} for k, v in sorted(not_isolated.items())]
            else:
                meta['entry_check'] = {
                    'checked': len(records),
                    'disagreements': [],
                }
            if cov_data is not None:
                meta['coverage'] = cov_data
            if args.unverified:
                meta['unverified'] = True
            meta_path(args.out).write_text(json.dumps(meta, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        except OSError as exc:
            print(f'capture_py.py: cannot write {args.out}: {exc}', file=sys.stderr)
            return 2
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == '__main__':
    sys.exit(main())
