"""Shared serialization, contract loading, and dotted-path resolution for skills/checkpoints."""
from __future__ import annotations

import datetime
import hashlib
import importlib
import importlib.util
import json
import math
from pathlib import Path
import re
import sys
from typing import Any
import xml.etree.ElementTree as ET

TOOL_VERSION = '1'
DEFAULT_MAX_DEPTH = 6
MEM_ADDR_RE = re.compile(r'0x[0-9a-fA-F]{6,16}\b')
TIMESTAMP_RE = re.compile(r'\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}')
ARG_CAPTURE_RE = re.compile(r'^arg:(\d+|[A-Za-z_][A-Za-z0-9_]*)$')
CALL_SUFFIX_RE = re.compile(r'^(.*)#(\d+)$')
# isolated_reason of a marker event: an isolated run discarded an input because feeding changed which stages it
# called. A marker names one of the old capture's events and has no value and no depth.
FEEDING_CHANGED_REASON = 'feeding changed control flow'


def is_marker(cp: dict[str, Any]) -> bool:
    return cp.get('isolated_reason') == FEEDING_CHANGED_REASON


def stage_base(event_name: str, contract_names: Any = ()) -> str:
    """The contract stage an event belongs to: an exact contract name first (a stage may be named "parse#1"),
    otherwise the name without its "#<call>" suffix."""
    if event_name in contract_names:
        return event_name
    m = CALL_SUFFIX_RE.match(event_name)
    return m.group(1) if m else event_name


class CheckpointsError(Exception):
    pass


# The checkpoints tools' own folder: its files may sit in a forbidden root (b-stack sweeping itself) and are not the
# code under test. The interpreter's own install (sys.prefix, sys.base_prefix) is exempt too, so a virtualenv kept in
# the checkout still works; an editable install's link into the root is not exempt.
TOOL_DIR = Path(__file__).resolve().parent
_TOOL_PATH_ENTRIES = {TOOL_DIR, TOOL_DIR.parent, TOOL_DIR.parent / 'fingerprint'}


class RootGuard:
    """Refuse to let this process use any file inside a forbidden root (the PR head, when capturing the old side).

    install() checks sys.path and adds an audit hook that refuses import, open, exec/compile and ctypes.dlopen
    events for paths inside the root; finish() also checks every loaded module's __file__, __path__ and
    __spec__.origin. A refused event raises inside the old code, which may catch it, so every hit is also kept and
    finish() fails on any. Child processes the old code starts are not covered. Paths are compared with symlinks
    resolved on both sides."""

    def __init__(self, root: str, allow_files: list[str] | None = None) -> None:
        self.root = Path(root).resolve()
        self.exempt = [TOOL_DIR] + sorted({Path(p).resolve() for p in (sys.prefix, sys.base_prefix)})
        self.allow = {Path(f).resolve() for f in (allow_files or []) if f}
        self.hits: list[str] = []
        self._cache: dict[str, bool] = {}
        self._busy = False

    def _inside(self, raw: Any) -> str | None:
        """The resolved path when raw names a forbidden file, else None."""
        if raw is None or isinstance(raw, int):
            return None
        try:
            text = raw if isinstance(raw, str) else (raw.decode() if isinstance(raw, bytes) else str(raw))
        except (UnicodeDecodeError, TypeError, ValueError):
            return None
        if not text or text.startswith('<'):
            return None
        if text in self._cache:
            return str(Path(text).resolve()) if self._cache[text] else None
        resolved = Path(text).resolve()
        bad = ((resolved == self.root or self.root in resolved.parents) and resolved not in self.allow
               and not any(resolved == d or d in resolved.parents for d in self.exempt))
        self._cache[text] = bad
        return str(resolved) if bad else None

    def _record(self, path: str) -> str:
        """Keep a hit, naming a module's source file rather than the cached bytecode the loader tries first (the
        audit event fires before the open, whether or not the .pyc exists)."""
        if '__pycache__' in path and path.endswith('.pyc'):
            try:
                path = importlib.util.source_from_cache(path)
            except ValueError:
                pass
        if path not in self.hits:
            self.hits.append(path)
        return path

    def _refuse(self, path: str, how: str) -> None:
        raise CheckpointsError(self.message(self._record(path), how))

    def message(self, path: str, how: str) -> str:
        return (f'old-side code {how} {path}, which is inside the forbidden root {self.root} '
                '(--forbid-root): the old side must run only the base\'s code')

    def _hook(self, event: str, args: tuple) -> None:
        if self._busy:
            return
        self._busy = True
        try:
            if event == 'open':
                found, how = self._inside(args[0] if args else None), 'opened'
            elif event == 'import':
                found, how = self._inside(args[1] if len(args) > 1 else None), 'imported'
            elif event == 'exec':
                code = args[0] if args else None
                found, how = self._inside(getattr(code, 'co_filename', None)), 'ran code from'
            elif event == 'compile':
                found, how = self._inside(args[1] if len(args) > 1 else None), 'compiled'
            elif event == 'ctypes.dlopen':
                found, how = self._inside(args[0] if args else None), 'loaded the library'
            else:
                return
        finally:
            self._busy = False
        if found:
            self._refuse(found, how)

    def install(self) -> None:
        for entry in list(sys.path):
            if not entry:
                continue
            resolved = Path(entry).resolve()
            if resolved in _TOOL_PATH_ENTRIES:
                continue
            found = self._inside(entry)
            if found:
                raise CheckpointsError(self.message(self._record(found), 'has on sys.path'))
        sys.addaudithook(self._hook)

    def finish(self) -> None:
        """Fail if anything was refused or any loaded module comes from the root. Call before writing output."""
        for name, mod in list(sys.modules.items()):
            spec = getattr(mod, '__spec__', None)
            places = [getattr(mod, '__file__', None), getattr(spec, 'origin', None)]
            try:
                places += list(getattr(mod, '__path__', None) or [])
            except TypeError:
                pass
            for place in places:
                found = self._inside(place) if isinstance(place, str) else None
                if found:
                    self._record(found)
        if self.hits:
            more = f'; also {", ".join(self.hits[1:4])}' if len(self.hits) > 1 else ''
            raise CheckpointsError(self.message(self.hits[0], 'used') + more)


def parse_ignore_path(pattern: str) -> list[str]:
    """Parse a dot/[]/* ignore path (matching fingerprint.py's field syntax) into tokens."""
    tokens: list[str] = []
    for part in pattern.split('.'):
        if not part:
            continue
        while part.endswith('[]'):
            prefix = part[:-2]
            if prefix:
                tokens.append(prefix)
                part = '[]'
            break
        if part == '[]':
            tokens.append('[]')
        elif '[]' in part:
            # Handle chained arrays like items[][] or a[]b
            idx = 0
            while idx < len(part):
                pos = part.find('[]', idx)
                if pos == -1:
                    if part[idx:]:
                        tokens.append(part[idx:])
                    break
                if pos > idx:
                    tokens.append(part[idx:pos])
                tokens.append('[]')
                idx = pos + 2
        else:
            tokens.append(part)
    return tokens


def _drop_path(value: Any, tokens: list[str]) -> Any:
    if not tokens:
        return value
    head, rest = tokens[0], tokens[1:]
    if head == '[]':
        if isinstance(value, list):
            if not rest:
                return []
            return [_drop_path(item, rest) for item in value]
        return value
    if isinstance(value, dict):
        if not rest:
            if head == '*':
                return {}
            return {k: v for k, v in value.items() if k != head}
        if head == '*':
            return {k: _drop_path(v, rest) for k, v in value.items()}
        return {k: (_drop_path(v, rest) if k == head else v) for k, v in value.items()}
    return value


def diff_path(a: Any, b: Any, path: str = '') -> str | None:
    """Path of the first difference between two serialized values, in the syntax ignore uses
    (dot-separated keys, [] for list items, - for the value itself), or None when they're equal."""
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b), key=str):
            sub = f'{path}.{key}' if path else str(key)
            if key not in a or key not in b:
                return sub
            found = diff_path(a[key], b[key], sub)
            if found is not None:
                return found
        return None
    if isinstance(a, list) and isinstance(b, list):
        item = f'{path}[]' if path else '[]'
        for x, y in zip(a, b):
            found = diff_path(x, y, item)
            if found is not None:
                return found
        return item if len(a) != len(b) else None
    if type(a) is type(b) and a == b:
        return None
    return path or '-'


def apply_ignore(value: Any, patterns: list[str] | None) -> Any:
    """Drop field paths from a serialized value."""
    if not patterns:
        return value
    out = value
    for pat in patterns:
        tokens = parse_ignore_path(pat)
        if tokens:
            out = _drop_path(out, tokens)
    return out


def apply_view(value: Any, view_spec: str | None) -> Any:
    """Transform a captured value using '.method' or a dotted function path before serialization."""
    if not view_spec:
        return value
    if view_spec.startswith('.'):
        method_name = view_spec[1:]
        if not method_name or not hasattr(value, method_name):
            raise CheckpointsError(f'view {view_spec!r}: {type(value).__name__} has no method {method_name!r}')
        method = getattr(value, method_name)
        if not callable(method):
            raise CheckpointsError(f'view {view_spec!r}: attribute {method_name!r} is not callable')
        return method()
    _, _, fn = resolve_dotted(view_spec)
    if not callable(fn):
        raise CheckpointsError(f'view {view_spec!r} is not callable')
    return fn(value)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    try:
        return sha256_bytes(Path(path).read_bytes())
    except OSError as exc:
        raise CheckpointsError(f'cannot read {path}: {exc}') from exc


def contract_sha(path: str | Path) -> str:
    """SHA-256 of the contract file's canonical JSON (sorted keys, compact UTF-8)."""
    try:
        raw = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise CheckpointsError(f'cannot read contract {path}: {exc}') from exc
    return sha256_bytes(canonical_json(raw).encode('utf-8'))


def verify_stamp_path(contract_path: str | Path) -> Path:
    return Path(f'{contract_path}.verified.json')


def meta_path(file_path: str | Path) -> Path:
    return Path(f'{file_path}.meta.json')


def _slot_attrs(obj: Any) -> dict[str, Any] | None:
    slots: list[str] = []
    for cls in type(obj).__mro__:
        cls_slots = cls.__dict__.get('__slots__')
        if isinstance(cls_slots, str):
            slots.append(cls_slots)
        elif isinstance(cls_slots, (tuple, list)):
            slots.extend(s for s in cls_slots if isinstance(s, str))
    if not slots:
        return None
    attrs: dict[str, Any] = {}
    for name in slots:
        if name in ('__dict__', '__weakref__'):
            continue
        if hasattr(obj, name):
            try:
                attrs[name] = getattr(obj, name)
            except Exception:
                pass
    return attrs


def serialize(value: Any, *, max_depth: int = DEFAULT_MAX_DEPTH, _depth: int = 0, _seen: frozenset[int] = frozenset()) -> Any:
    """Deterministically convert Python values into JSON-compatible data."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return str(value)
        return value
    if isinstance(value, (bytes, bytearray)):
        return {'__type__': 'bytes', 'hex': bytes(value).hex()}

    obj_id = id(value)
    if obj_id in _seen:
        return f'<cycle:{type(value).__name__}>'
    if _depth >= max_depth:
        return f'<max_depth:{type(value).__name__}>'

    next_seen = _seen | {obj_id}
    next_depth = _depth + 1

    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda kv: str(kv[0]))
        return {str(k): serialize(v, max_depth=max_depth, _depth=next_depth, _seen=next_seen) for k, v in items}
    if isinstance(value, (list, tuple)):
        return [serialize(v, max_depth=max_depth, _depth=next_depth, _seen=next_seen) for v in value]
    if isinstance(value, (set, frozenset)):
        serialized = [serialize(v, max_depth=max_depth, _depth=next_depth, _seen=next_seen) for v in value]
        serialized.sort(key=canonical_json)
        return serialized
    if isinstance(value, ET.Element):
        attrib = {
            str(k): serialize(v, max_depth=max_depth, _depth=next_depth, _seen=next_seen)
            for k, v in sorted(value.attrib.items(), key=lambda kv: str(kv[0]))
        }
        return {
            'tag': value.tag,
            'attrib': attrib,
            'text': value.text,
            'tail': value.tail,
            'children': [serialize(c, max_depth=max_depth, _depth=next_depth, _seen=next_seen) for c in value],
        }
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return {'__type__': type(value).__name__, 'iso': value.isoformat()}

    attrs: dict[str, Any] | None = None
    if hasattr(value, '__dict__'):
        attrs = dict(vars(value))
    else:
        attrs = _slot_attrs(value)

    if attrs is not None:
        out: dict[str, Any] = {'__type__': type(value).__name__}
        for k, v in sorted(attrs.items(), key=lambda kv: str(kv[0])):
            out[str(k)] = serialize(v, max_depth=max_depth, _depth=next_depth, _seen=next_seen)
        return out

    return {'__type__': type(value).__name__, 'repr': repr(value)}


def detect_serialization_warnings(raw_value: Any, serialized_value: Any, *, max_depth: int = DEFAULT_MAX_DEPTH) -> list[str]:
    """Inspect a return value for common serialization hazards."""
    warnings: set[str] = set()

    def walk(val: Any, depth: int, seen: set[int]) -> None:
        if val is None or isinstance(val, (bool, int, float, str, bytes, bytearray)):
            return
        if depth > max_depth or id(val) in seen:
            return
        seen.add(id(val))
        if isinstance(val, (set, frozenset)):
            warnings.add('set')
            for item in val:
                walk(item, depth + 1, seen)
        elif isinstance(val, ET.Element):
            warnings.add('xml-element')
            for child in val:
                walk(child, depth + 1, seen)
        elif isinstance(val, (datetime.datetime, datetime.date, datetime.time)):
            warnings.add('timestamp')
        elif isinstance(val, dict):
            for k, v in val.items():
                walk(k, depth + 1, seen)
                walk(v, depth + 1, seen)
        elif isinstance(val, (list, tuple)):
            for item in val:
                walk(item, depth + 1, seen)
        else:
            warnings.add('object')
            if hasattr(val, '__dict__'):
                for v in vars(val).values():
                    walk(v, depth + 1, seen)

    walk(raw_value, 0, set())
    encoded = canonical_json(serialized_value)
    if MEM_ADDR_RE.search(encoded):
        warnings.add('memory-address')
    if TIMESTAMP_RE.search(encoded):
        warnings.add('timestamp')
    return sorted(warnings)


def add_sys_paths(paths: list[str] | None) -> None:
    if not paths:
        return
    for raw in reversed(paths):
        resolved = str(Path(raw).resolve())
        if resolved not in sys.path:
            sys.path.insert(0, resolved)


def resolve_dotted(dotted: str) -> tuple[Any, str, Any]:
    """Import and resolve a dotted path to (parent_object, attr_name, target_object)."""
    parts = [p for p in dotted.split('.') if p]
    if len(parts) < 2:
        raise CheckpointsError(f'target {dotted!r} must be a dotted path like module.func')

    module = None
    split_at = 0
    for idx in range(len(parts) - 1, 0, -1):
        mod_name = '.'.join(parts[:idx])
        try:
            module = importlib.import_module(mod_name)
            split_at = idx
            break
        except ModuleNotFoundError as exc:
            # Only swallow when the missing module is the candidate itself (or a prefix of it).
            if exc.name and not mod_name.startswith(exc.name):
                raise CheckpointsError(f'cannot import {mod_name!r}: {exc}') from exc
            continue
        except Exception as exc:
            raise CheckpointsError(f'cannot import {mod_name!r}: {exc}') from exc

    if module is None:
        raise CheckpointsError(f'cannot import module for {dotted!r}')

    parent: Any = module
    for attr in parts[split_at:-1]:
        if not hasattr(parent, attr):
            raise CheckpointsError(f'{dotted!r}: {parent!r} has no attribute {attr!r}')
        parent = getattr(parent, attr)

    attr_name = parts[-1]
    if not hasattr(parent, attr_name):
        raise CheckpointsError(f'{dotted!r}: {parent!r} has no attribute {attr_name!r}')
    return parent, attr_name, getattr(parent, attr_name)


def load_contract(path: str | Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise CheckpointsError(f'cannot read contract {path}: {exc}') from exc
    if not isinstance(data, dict):
        raise CheckpointsError(f'contract {path}: expected a JSON object')
    if not isinstance(data.get('entry'), str) or not data['entry'].strip():
        raise CheckpointsError(f'contract {path}: missing string "entry"')
    if not isinstance(data.get('input'), str) or not data['input'].strip():
        raise CheckpointsError(f'contract {path}: missing string "input"')
    checkpoints = data.get('checkpoints')
    if not isinstance(checkpoints, list):
        raise CheckpointsError(f'contract {path}: "checkpoints" must be a list')
    seen_names: set[str] = set()
    for idx, item in enumerate(checkpoints):
        if not isinstance(item, dict) or not isinstance(item.get('name'), str) or not isinstance(item.get('target'), str):
            raise CheckpointsError(f'contract {path}: checkpoints[{idx}] needs string "name" and "target"')
        if item['name'] in seen_names:
            raise CheckpointsError(f'contract {path}: duplicate checkpoint name {item["name"]!r}')
        seen_names.add(item['name'])
    # A stage called more than once records name#1, name#2, ..., so a stage literally named "parse#1" next to a
    # stage "parse" would share event names with it.
    for name in sorted(seen_names):
        m = CALL_SUFFIX_RE.match(name)
        if m and m.group(1) in seen_names:
            raise CheckpointsError(
                f'contract {path}: checkpoint name {name!r} looks like call {m.group(2)} of stage {m.group(1)!r}, '
                f'whose repeated calls are recorded as {m.group(1)}#1, {m.group(1)}#2, ...; rename one of them'
            )
    isolation = data.get('isolation')
    if isolation is not None and isolation != 'none':
        raise CheckpointsError(f'contract {path}: "isolation" can only be "none" (leave it out for an isolated sweep)')
    for idx, item in enumerate(checkpoints):
        capture = item.get('capture', 'return')
        if not isinstance(capture, str) or (capture != 'return' and not ARG_CAPTURE_RE.match(capture)):
            raise CheckpointsError(
                f'contract {path}: checkpoints[{idx}].capture must be "return", "arg:N", or "arg:NAME"'
            )
        ignore = item.get('ignore')
        if ignore is not None and (not isinstance(ignore, list) or not all(isinstance(p, str) and p.strip() for p in ignore)):
            raise CheckpointsError(f'contract {path}: checkpoints[{idx}].ignore must be a list of non-empty strings')
        view = item.get('view')
        if view is not None and (not isinstance(view, str) or not view.strip()):
            raise CheckpointsError(f'contract {path}: checkpoints[{idx}].view must be a non-empty string')
    # A top-level "ignore" applies to every checkpoint: noise like ids or caches usually rides along
    # with the same object from stage to stage.
    shared_ignore = data.get('ignore')
    if shared_ignore is not None:
        if not isinstance(shared_ignore, list) or not all(isinstance(p, str) and p.strip() for p in shared_ignore):
            raise CheckpointsError(f'contract {path}: "ignore" must be a list of non-empty strings')
        for item in checkpoints:
            own = item.get('ignore') or []
            item['ignore'] = list(shared_ignore) + [p for p in own if p not in shared_ignore]
    ser = data.get('serialize', {})
    if not isinstance(ser, dict):
        raise CheckpointsError(f'contract {path}: "serialize" must be an object')
    max_depth = ser.get('max_depth', DEFAULT_MAX_DEPTH)
    if not isinstance(max_depth, int) or max_depth < 1:
        raise CheckpointsError(f'contract {path}: serialize.max_depth must be an integer >= 1')
    return data


def load_jsonl(path: str | Path) -> list[dict[str, Any]]:
    try:
        # Newline only: str.splitlines also splits on U+2028 and U+0085, which JSON strings may hold.
        raw_lines = Path(path).read_text(encoding='utf-8').split('\n')
    except OSError as exc:
        raise CheckpointsError(f'cannot read {path}: {exc}') from exc
    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(raw_lines, 1):
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CheckpointsError(f'{path}:{lineno}: invalid JSON: {exc}') from exc
        if not isinstance(obj, dict) or not isinstance(obj.get('id'), str):
            raise CheckpointsError(f'{path}:{lineno}: expected JSON object with string "id"')
        records.append(obj)
    return records


def parse_perturb_spec(spec: str | None, contract_names: Any = ()) -> tuple[str, int | None] | None:
    """Parse CHECKPOINTS_PERTURB ('name' or 'name#n' with 1-based n) into (name, occurrence). An exact contract
    name such as "parse#1" is that stage, not call 1 of "parse"."""
    if not spec or not spec.strip():
        return None
    raw = spec.strip()
    if raw in contract_names:
        return raw, None
    if '#' in raw:
        name, occ_str = raw.rsplit('#', 1)
        if name and occ_str.isdigit() and int(occ_str) >= 1:
            return name, int(occ_str)
    return raw, None


def perturb_serialized_value(value: Any) -> Any:
    """Deterministic type-aware perturbation on a serialized JSON value (see FORMAT.md)."""
    if value is None:
        return '__perturbed__'
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    if isinstance(value, str):
        return value + 'x'
    if isinstance(value, list):
        return value[:-1] if value else ['__perturbed__']
    if isinstance(value, dict):
        out = dict(value)
        if out:
            drop_key = sorted(out.keys(), key=str)[-1]
            del out[drop_key]
        else:
            out['__perturbed__'] = 1
        return out
    return '__perturbed__'


def number_checkpoints(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn repeated checkpoint names into name#1, name#2, ... in call order."""
    totals: dict[str, int] = {}
    for ev in events:
        name = ev['name']
        totals[name] = totals.get(name, 0) + 1
    seen: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for ev in events:
        name = ev['name']
        if totals[name] > 1:
            seen[name] = seen.get(name, 0) + 1
            final_name = f'{name}#{seen[name]}'
        else:
            final_name = name
        item = {'name': final_name, 'value': ev['value'], 'error': ev['error']}
        for k, v in ev.items():
            if k not in item:
                item[k] = v
        out.append(item)
    return out
