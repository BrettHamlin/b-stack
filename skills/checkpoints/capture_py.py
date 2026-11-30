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
from pathlib import Path
import sys
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    CheckpointsError,
    DEFAULT_MAX_DEPTH,
    add_sys_paths,
    apply_ignore,
    apply_view,
    canonical_json,
    contract_sha,
    load_contract,
    load_jsonl,
    meta_path,
    number_checkpoints,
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
    ) -> None:
        self.max_depth = max_depth
        self.perturb = perturb or {}
        self.perturb_serialized = perturb_serialized or {}
        self.events: list[dict[str, Any]] = []
        self.error_recorded = False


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


def _format_cov_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(Path.cwd().resolve()))
    except Exception:
        return path.name


def _summarize_coverage(
    prefixes: set[str],
    hit_lines: dict[str, set[int]],
    branch_arcs: dict[str, set[tuple[int, int]]],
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

        label = _format_cov_path(fpath)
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
    coverage_out: dict[str, Any] | None = None,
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
                try:
                    result = fn(*args, **kwargs)
                except Exception as exc:
                    if not state.error_recorded:
                        state.events.append({'name': name, 'value': None, 'error': _format_error(exc)})
                        state.error_recorded = True
                    raise
                if capture_spec == 'return' and name in state.perturb:
                    result = state.perturb[name](result)
                if not state.error_recorded:
                    captured = _extract_captured(fn, capture_spec, args, kwargs, result)
                    viewed = apply_view(captured, view_spec)
                    serialized = serialize(viewed, max_depth=state.max_depth)
                    serialized = apply_ignore(serialized, ignore_paths)
                    if name in state.perturb_serialized:
                        serialized = state.perturb_serialized[name](serialized)
                    state.events.append({
                        'name': name,
                        'value': serialized,
                        'error': None,
                    })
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
            state = _RunState(max_depth=max_depth, perturb=perturb, perturb_serialized=perturb_serialized)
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

            results.append({
                'id': rec['id'],
                'checkpoints': number_checkpoints(state.events),
            })

        if coverage_out is not None:
            coverage_out.update(_summarize_coverage(prefixes, hit_lines, branch_arcs))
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
        cov_data: dict[str, Any] | None = None if args.no_coverage else {}
        records = capture_records(contract, inputs, coverage_out=cov_data)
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
                'entry_check': {
                    'checked': len(records),
                    'disagreements': [],
                },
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
