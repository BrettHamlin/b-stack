#!/usr/bin/env python3
"""Capture checkpoint outputs from a Python implementation using checkpoints.json.

Usage:
  python3 capture_py.py checkpoints.json inputs.jsonl [--path DIR ...] [-o OUT.jsonl]

Each output JSONL line has:
  {"id": str, "checkpoints": [{"name": str, "value": ..., "error": str|null}]}

Repeated calls to the same checkpoint within one input become name#1, name#2, ...
If a checkpoint raises, its error is recorded and that input stops. If the entry
raises outside any checkpoint, the error is recorded on a final "__entry__" checkpoint.

Under verify.py --cmd (CHECKPOINTS_CONTRACT, _INPUTS and _OUT name this run's files) no verify stamp is
required, and CHECKPOINTS_PERTURB perturbs a plain return stage live, as verify.py --path does; the
sidecar's perturb_mode says which.

Exit 0 on success, 2 on usage or input error.
"""
from __future__ import annotations

import argparse
import ast
import copy
import functools
import inspect
import json
import math
import os
from pathlib import Path
import sys
from typing import Any, Callable
import xml.etree.ElementTree as ET

from common import (
    CheckpointsError,
    DEFAULT_MAX_DEPTH,
    FEEDING_CHANGED_REASON,
    NEW_GLUE_REASON,
    OLD_GLUE_REASON,
    OLD_NO_INPUT_SHA_REASON,
    RootGuard,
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
    stage_base,
    sha256_file,
    verify_stamp_path,
)


class _RunState:
    def __init__(
        self,
        max_depth: int,
        perturb_spec: tuple[str, int | None] | None = None,
        old_checkpoints: list[dict[str, Any]] | None = None,
    ) -> None:
        self.max_depth = max_depth
        self.perturb_spec = perturb_spec
        self.old_checkpoints = old_checkpoints
        self.call_counts: dict[str, int] = {}
        self.perturb_counts: dict[str, int] = {}
        self.events: list[dict[str, Any]] = []
        self.error_recorded = False
        # Checkpointed calls in progress (innermost last): an event's depth is how many were running when it was
        # called. An isolated run stops at the first nested call, with abort holding the message.
        self.stack: list[str] = []
        self.input_id: Any = None
        self.abort: str | None = None
        # Set when any checkpointed call starts inside another, even after an error has stopped recording events,
        # so a record can show nesting that none of its recorded events shows.
        self.nested = False
        self.fed: list[str] = []
        # Set when a checkpointed call starts inside another after a stage was fed in this input: feeding may have
        # changed control flow, so the input's events are replaced with one marker per old event.
        self.feeding_changed: str | None = None
        self.not_isolated: dict[str, str] = {}
        # Most recently completed new-side stage in this input: (name, call_num, serialized_captured_value),
        # or None if no stage has completed with a value (e.g. before the first stage or after an error).
        self.last_stage: tuple[str, int, Any] | None = None
        self.live_perturbs = 0
        self.recorded_perturbs = 0


class _NestedCallAbort(BaseException):
    """Raised inside an isolated run when a checkpointed call starts inside another one. A BaseException, so
    the code under test cannot swallow it with `except Exception`."""


class _NoLivePerturbation(Exception):
    """The real value has no deterministic live perturbation; perturb the recorded value instead."""


def _last_in_serialized_order(items: Any, max_depth: int) -> Any:
    """The set element that sorts last by canonical JSON of its serialized form, keyed at the depth the
    recorder serializes a returned set's elements (1). A tie for last would leave the choice to
    iteration order, so it raises _NoLivePerturbation."""
    keyed = sorted(((canonical_json(serialize(item, max_depth=max_depth, _depth=1)), idx, item)
                    for idx, item in enumerate(items)), key=lambda t: t[0])
    if len(keyed) > 1 and keyed[-1][0] == keyed[-2][0]:
        raise _NoLivePerturbation
    return keyed[-1][2]


def _perturb_real_value(value: Any, max_depth: int) -> Any:
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    if isinstance(value, str):
        return value + 'x'
    if isinstance(value, bytes):
        return value + b'x'
    if isinstance(value, bytearray):
        return bytearray(value) + b'x'
    if isinstance(value, list):
        return value[:-1] if value else ['__perturbed__']
    if isinstance(value, tuple):
        return value[:-1] if value else ('__perturbed__',)
    if isinstance(value, dict):
        out = dict(value)
        if out:
            drop_key = sorted(out.keys(), key=str)[-1]
            del out[drop_key]
        else:
            out['__perturbed__'] = 1
        return out
    if isinstance(value, set):
        out_set = set(value)
        if out_set:
            out_set.remove(_last_in_serialized_order(out_set, max_depth))
        else:
            out_set.add('__perturbed__')
        return out_set
    if isinstance(value, frozenset):
        if value:
            drop = _last_in_serialized_order(value, max_depth)
            return frozenset(x for x in value if x != drop)
        return frozenset({'__perturbed__'})
    if value is None:
        return '__perturbed__'
    if isinstance(value, ET.Element):
        cloned = copy.deepcopy(value)
        cloned.attrib['__perturbed__'] = '1'
        return cloned
    try:
        cloned = copy.copy(value)
        if hasattr(cloned, '__dict__'):
            setattr(cloned, '__perturbed__', 1)
            return cloned
    except Exception:
        pass
    return '__perturbed__'


def perturb_live_value(value: Any, *, max_depth: int = DEFAULT_MAX_DEPTH) -> tuple[Any, bool]:
    """Perturb a stage's real return value for verify.py --path and CHECKPOINTS_PERTURB alike.

    Returns (perturbed, True), or (value, False) when the value cannot change in place (a non-finite
    float, a set whose last element ties with another, or a perturbation whose serialized form is
    unchanged, like dropping NaN from a set), so the caller perturbs the recorded value instead (FORMAT.md).
    """
    if isinstance(value, float) and not math.isfinite(value):
        return value, False
    before = canonical_json(serialize(value, max_depth=max_depth))
    try:
        perturbed = _perturb_real_value(value, max_depth)
    except _NoLivePerturbation:
        return value, False
    if canonical_json(serialize(perturbed, max_depth=max_depth)) == before:
        return value, False
    return perturbed, True


def live_perturb_stage(spec: dict[str, Any] | None) -> bool:
    """True when perturbing this stage may change the returned value, not just the recording."""
    return bool(spec) and spec.get('capture', 'return') == 'return' and not spec.get('view') and not spec.get('ignore')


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
    spec = spec_by_name.get(stage_base(str(cp.get('name', '')), spec_by_name), {})
    return bool(spec.get('view') or spec.get('ignore'))


def _get_input_arg(
    fn: Any,
    capture_spec: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> tuple[bool, Any]:
    """Return (found, value) for the argument _replace_input_arg would replace."""
    if capture_spec == 'return':
        if args:
            return True, args[0]
        params = list(inspect.signature(fn).parameters.keys())
        if params and params[0] in kwargs:
            return True, kwargs[params[0]]
        return False, None
    arg_key = capture_spec[4:]
    if arg_key.isdigit():
        idx = int(arg_key)
        if idx < len(args):
            return True, args[idx]
        params = list(inspect.signature(fn).parameters.keys())
        if idx < len(params) and params[idx] in kwargs:
            return True, kwargs[params[idx]]
        return False, None
    if arg_key in kwargs:
        return True, kwargs[arg_key]
    params = list(inspect.signature(fn).parameters.keys())
    if arg_key in params:
        idx = params.index(arg_key)
        if idx < len(args):
            return True, args[idx]
    return False, None


def _input_sha_of(
    fn: Any,
    capture_spec: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    max_depth: int,
) -> str | None:
    """SHA-256 of canonical JSON of serialize(arg, max_depth) for the replaceable argument, or None."""
    has_arg, arg_val = _get_input_arg(fn, capture_spec, args, kwargs)
    if not has_arg:
        return None
    return sha256_bytes(canonical_json(serialize(arg_val, max_depth=max_depth)).encode('utf-8'))


def _matches_old_event_name(old_name: Any, name: str, call_num: int) -> bool:
    if old_name == f'{name}#{call_num}':
        return True
    return call_num == 1 and old_name == name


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
    perturb_spec: tuple[str, int | None] | None = None,
    coverage_out: dict[str, Any] | None = None,
    coverage_base_dir: Path | None = None,
    isolated_from_map: dict[str, list[dict[str, Any]]] | None = None,
    not_isolated_out: dict[str, str] | None = None,
    perturb_mode_out: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Run contract['entry'] over inputs while recording all configured checkpoints.

    With perturb_spec ((name, occurrence) from CHECKPOINTS_PERTURB or verify.py --path), a stage that
    live_perturb_stage accepts has its real return value perturbed by perturb_live_value and passed
    on; otherwise, and always in an isolated sweep, only the recorded value changes. When anything
    was perturbed, perturb_mode_out['mode'] is "live" if every perturbation was live, else "recorded".
    """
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
            live_capable = live_perturb_stage(spec)

            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                state = active_state[0]
                if state is None:
                    return fn(*args, **kwargs)
                if state.abort is not None or state.feeding_changed is not None:
                    # An earlier nested call already stopped this input; the code caught that, so stop again
                    # before this stage's body or any perturbation runs.
                    raise _NestedCallAbort()
                depth = len(state.stack)
                if depth > 0:
                    state.nested = True
                if state.old_checkpoints is not None and depth > 0:
                    if state.fed:
                        state.feeding_changed = _feeding_changed_message(state.input_id, name, state.stack[-1], state.fed)
                    else:
                        state.abort = _nested_abort_message(state.input_id, name, state.stack[-1])
                    raise _NestedCallAbort()
                iso_flag: bool | None = None
                iso_reason: str | None = None
                call_num = state.call_counts.get(name, 0) + 1
                state.call_counts[name] = call_num
                if state.old_checkpoints is not None:
                    pos = _find_old_checkpoint_pos(state.old_checkpoints, name, call_num)
                    if pos is None:
                        iso_flag, iso_reason = False, 'checkpoint not found in old capture'
                    elif pos == 0:
                        iso_flag, iso_reason = False, 'no earlier checkpoint'
                    else:
                        old_cp = state.old_checkpoints[pos]
                        prev_cp = state.old_checkpoints[pos - 1]
                        if prev_cp.get('error'):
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
                            else:
                                new_arg_ser = serialize(replaced[2], max_depth=state.max_depth)
                                if not _same_shape(new_arg_ser, prev_cp.get('value')):
                                    iso_flag, iso_reason = False, (
                                        "the argument it would replace does not have the previous stage's shape "
                                        '(self, or not the previous output: use capture "arg:NAME")'
                                    )
                                elif 'input_sha' not in old_cp:
                                    iso_flag, iso_reason = False, OLD_NO_INPUT_SHA_REASON
                                elif old_cp.get('input_sha') != sha256_bytes(
                                    canonical_json(prev_cp.get('value')).encode('utf-8')
                                ):
                                    iso_flag, iso_reason = False, OLD_GLUE_REASON
                                elif (
                                    state.last_stage is None
                                    or not _matches_old_event_name(prev_cp.get('name'), state.last_stage[0], state.last_stage[1])
                                    or canonical_json(new_arg_ser) != canonical_json(state.last_stage[2])
                                ):
                                    iso_flag, iso_reason = False, NEW_GLUE_REASON
                                else:
                                    args, kwargs, _ = replaced
                                    iso_flag = True
                                    if name not in state.fed:
                                        state.fed.append(name)
                    if iso_flag is False and iso_reason is not None:
                        state.not_isolated.setdefault(name, iso_reason)
                input_sha = _input_sha_of(fn, capture_spec, args, kwargs, state.max_depth)
                state.stack.append(name)
                try:
                    result = fn(*args, **kwargs)
                except Exception as exc:
                    state.last_stage = None
                    if not state.error_recorded:
                        ev: dict[str, Any] = {
                            'name': name,
                            'value': None,
                            'error': _format_error(exc),
                            'depth': depth,
                            'input_sha': input_sha,
                        }
                        if iso_flag is True:
                            ev['isolated'] = True
                        elif iso_flag is False:
                            ev['isolated'] = False
                            ev['isolated_reason'] = iso_reason
                        state.events.append(ev)
                        state.error_recorded = True
                    raise
                finally:
                    state.stack.pop()
                # Every call counts and is perturbed, even after the program caught an earlier stage's
                # error (nothing more is recorded then, but a leak into the next input still shows).
                state.perturb_counts[name] = state.perturb_counts.get(name, 0) + 1
                hit = False
                if state.perturb_spec is not None:
                    p_name, p_occ = state.perturb_spec
                    hit = p_name == name and (p_occ is None or p_occ == state.perturb_counts[name])
                live_hit = False
                # An isolated sweep feeds the next stage the old value, so keep perturbations in the recording.
                if hit and live_capable and state.old_checkpoints is None:
                    result, live_hit = perturb_live_value(result, max_depth=state.max_depth)
                    state.live_perturbs += live_hit
                if not state.error_recorded:
                    captured = _extract_captured(fn, capture_spec, args, kwargs, result)
                    viewed = apply_view(captured, view_spec)
                    serialized = serialize(viewed, max_depth=state.max_depth)
                    serialized = apply_ignore(serialized, ignore_paths)
                    if state.old_checkpoints is not None:
                        # Stages with view/ignore are ineligible for feeding anyway; avoid traversing raw data a view omits.
                        state.last_stage = None if (view_spec or ignore_paths) else (name, call_num, serialized)
                    if hit and not live_hit:
                        serialized = perturb_serialized_value(serialized)
                        state.recorded_perturbs += 1
                    ev = {
                        'name': name,
                        'value': serialized,
                        'error': None,
                        'depth': depth,
                        'input_sha': input_sha,
                    }
                    if iso_flag is True:
                        ev['isolated'] = True
                    elif iso_flag is False:
                        ev['isolated'] = False
                        ev['isolated_reason'] = iso_reason
                    state.events.append(ev)
                elif state.old_checkpoints is not None:
                    state.last_stage = None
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
        live_perturbs = recorded_perturbs = 0
        for idx, rec in enumerate(inputs, 1):
            if input_field not in rec:
                raise CheckpointsError(f'input record {rec["id"]!r} (row {idx}): missing field {input_field!r}')
            old_cps = isolated_from_map.get(rec['id'], []) if isolated_from_map is not None else None
            state = _RunState(
                max_depth=max_depth,
                perturb_spec=perturb_spec,
                old_checkpoints=old_cps,
            )
            state.input_id = rec['id']
            active_state[0] = state
            arg = copy.deepcopy(rec[input_field])
            if tracer is not None:
                sys.settrace(tracer)
            try:
                entry_fn(arg)
            except _NestedCallAbort:
                pass
            except Exception as exc:
                if not state.error_recorded:
                    state.events.append({
                        'name': '__entry__',
                        'value': None,
                        'error': _format_error(exc),
                        'depth': 0,
                        'input_sha': None,
                    })
                    state.error_recorded = True
            finally:
                if tracer is not None:
                    sys.settrace(None)
                active_state[0] = None
            # Checked after the run too, in case the code caught the abort with a bare except.
            if state.abort is not None:
                raise CheckpointsError(state.abort)
            if state.feeding_changed is not None:
                # Nothing this input recorded can be trusted: one marker per old event, in old order, same names.
                print(f'capture_py.py: warning: {state.feeding_changed}', file=sys.stderr)
                results.append({'id': rec['id'], 'checkpoints': [
                    {'name': cp['name'], 'isolated': False, 'isolated_reason': FEEDING_CHANGED_REASON}
                    for cp in old_cps or []]})
                if not_isolated_out is not None:
                    for cp in old_cps or []:
                        not_isolated_out.setdefault(stage_base(str(cp['name']), spec_by_name), FEEDING_CHANGED_REASON)
                continue
            if not_isolated_out is not None:
                for nm, reason in state.not_isolated.items():
                    not_isolated_out.setdefault(nm, reason)

            live_perturbs += state.live_perturbs
            recorded_perturbs += state.recorded_perturbs
            result = {'id': rec['id'], 'checkpoints': number_checkpoints(state.events)}
            if state.nested:
                result['nested'] = True
            results.append(result)

        if perturb_mode_out is not None and live_perturbs + recorded_perturbs:
            perturb_mode_out['mode'] = 'recorded' if recorded_perturbs else 'live'

        if coverage_out is not None:
            coverage_out.update(_summarize_coverage(prefixes, hit_lines, branch_arcs, base_dir=coverage_base_dir))
        return results
    finally:
        for parent, attr_name, original in reversed(patches):
            try:
                setattr(parent, attr_name, original)
            except Exception:
                pass


_NESTS_FIX = ('add "isolation": "none" to checkpoints.json in run/ and directed/ (this changes the contract hash, so '
              'run verify.py and the captures again), leave out isolated/, and make sure directed/ compares every '
              'stage instead')


def _nested_abort_message(input_id: Any, name: str, outer: str) -> str:
    return (f'input {input_id!r}: stage {name!r} was called inside {outer!r} before any stage had been fed in this '
            'input, so the new code itself nests stages and an isolated sweep cannot feed them. Stopped with exit code 2 and '
            'no output file: '
            + _NESTS_FIX)


def _feeding_changed_message(input_id: Any, name: str, outer: str, fed: list[str]) -> str:
    return (f'input {input_id!r}: stage {name!r} was called inside {outer!r} after these stages were fed: '
            f'{", ".join(fed)}. Feeding may have changed which stages the code calls, so this input\'s events are '
            'replaced with markers ("feeding changed control flow") that have no values; compare them in run/ or '
            'directed/ instead. If run/new.jsonl, the normal capture of the new code, shows a depth above 0 or '
            f'"nested": true for this input, the new code nests by itself: {_NESTS_FIX}. If it shows no nesting, '
            'the code is flat but a fed stage\'s first argument is not the previous stage\'s output, so its old value '
            'sent the code down another path; no contract change is needed')


def _refuse_nested_old_capture(path: str, old_records: list[dict[str, Any]]) -> None:
    """An isolated sweep feeds each stage the previous stage's old value, which is only its input when stages do
    not call each other. Refuse an old capture that nests, or that cannot show whether it does."""
    nested: tuple[Any, str, Any] | None = None
    for rec in old_records:
        for cp in rec.get('checkpoints') or []:
            depth = cp.get('depth')
            if not isinstance(depth, int) or isinstance(depth, bool) or depth < 0:
                raise CheckpointsError(
                    f'{path}: input {rec.get("id")!r} event {cp.get("name")!r} has no valid "depth" (a whole number 0 '
                    'or more), so this old capture cannot show whether its stages call each other, and '
                    'capture_py.py --isolated-from needs one that does. For a Python old side, capture it again with '
                    'this capture_py.py. A custom recorder must write depth (0 on a flat contract); it can then run '
                    'isolated/ through its own harness. For an old side from record.ts, record.swift or record.kt, '
                    'leave out isolated/ and cover every stage in directed/; no "isolation" field is needed for those '
                    'three, since the audit sees their missing depth'
                )
            if depth > 0 and nested is None:
                nested = (rec.get('id'), str(cp.get('name')), depth)
    for rec in old_records:
        if rec.get('nested') is True and nested is None:
            raise CheckpointsError(
                f'{path}: input {rec.get("id")!r} has "nested": true: a checkpointed stage ran inside another after '
                'an earlier error stopped recording, so the old pipeline nests and an isolated sweep cannot feed its '
                f'stages: {_NESTS_FIX}'
            )
    if nested is not None:
        rec_id, name, depth = nested
        raise CheckpointsError(
            f'{path}: input {rec_id!r} stage {name!r} ran inside another checkpointed call (depth {depth}), so the '
            f'old pipeline nests and an isolated sweep cannot feed its stages: {_NESTS_FIX}'
        )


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


def _run_by_verify(contract_path: str, inputs_path: str, out_path: str | None) -> bool:
    """True when verify.py --cmd runs this capture: its CHECKPOINTS_CONTRACT, CHECKPOINTS_INPUTS and
    CHECKPOINTS_OUT name this run's contract, inputs and output."""
    pairs = (('CHECKPOINTS_CONTRACT', contract_path), ('CHECKPOINTS_INPUTS', inputs_path), ('CHECKPOINTS_OUT', out_path))
    try:
        return all(os.environ.get(var) and given and Path(os.environ[var]).resolve() == Path(given).resolve()
                   for var, given in pairs)
    except OSError:
        return False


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
    parser.add_argument('--forbid-root', metavar='DIR',
                        help='Catch accidental leakage of the PR\'s code into the old side: fail, writing no output, '
                             'if a sys.path entry, an import finder or path hook, or a loaded module (its file or '
                             'its functions\' code) is inside DIR, checked at start and before writing. Pass the PR '
                             'head checkout (sweep.py does). Not a sandbox: it does not see exec of strings, os.open '
                             'with dir_fd, subprocesses, native code or data-file reads')
    args = parser.parse_args(argv)

    guard: RootGuard | None = None
    try:
        add_sys_paths(args.path)
        if args.forbid_root:
            guard = RootGuard(args.forbid_root)
            guard.check('at start')
        contract = load_contract(args.contract)
        c_sha = contract_sha(args.contract)
        stamp_sha: str | None = None
        if _run_by_verify(args.contract, args.inputs, args.out):
            # verify.py --cmd is writing the stamp this run checks against, so none is required yet.
            try:
                stamp_sha = _check_verify_stamp(args.contract, c_sha)
            except CheckpointsError:
                stamp_sha = None
        elif not args.unverified:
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
            if contract.get('isolation') == 'none':
                raise CheckpointsError(
                    f'{args.contract} sets "isolation": "none" because its stages call each other, so it has no '
                    'isolated sweep: leave out isolated/ and make sure directed/ compares every stage instead. If its '
                    'stages no longer call each other, remove the field from checkpoints.json in run/ and directed/ '
                    '(this changes the contract hash, so run verify.py and the captures again)'
                )
            isolated_from_sha = sha256_file(args.isolated_from)
            old_records = load_jsonl(args.isolated_from)
            _refuse_nested_old_capture(args.isolated_from, old_records)
            isolated_from_map = {r['id']: r.get('checkpoints', []) for r in old_records}
        cov_data: dict[str, Any] | None = None if args.no_coverage else {}
        env_perturb = parse_perturb_spec(os.environ.get('CHECKPOINTS_PERTURB'),
                                         {cp['name'] for cp in contract['checkpoints']})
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
        perturb_mode: dict[str, str] = {}
        records = capture_records(
            contract,
            inputs,
            perturb_spec=env_perturb,
            perturb_mode_out=perturb_mode,
            coverage_out=cov_data,
            coverage_base_dir=cov_base,
            isolated_from_map=isolated_from_map,
            not_isolated_out=not_isolated if isolated_from_map is not None else None,
        )
        if guard is not None:
            guard.check('before writing output')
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
            if 'mode' in perturb_mode:
                meta['perturb_mode'] = perturb_mode['mode']
            meta_path(args.out).write_text(json.dumps(meta, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        except OSError as exc:
            print(f'capture_py.py: cannot write {args.out}: {exc}', file=sys.stderr)
            return 2
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == '__main__':
    sys.exit(main())
