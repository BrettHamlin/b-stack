"""Shared serialization, contract loading, and dotted-path resolution for skills/checkpoints."""
from __future__ import annotations

import datetime
import hashlib
import importlib
import json
import math
import os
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
INPUT_SHA_RE = re.compile(r'[0-9a-f]{64}')
# isolated_reason of a marker event: an isolated run discarded an input because feeding changed which stages it
# called. A marker names one of the old capture's events and has no value and no depth.
FEEDING_CHANGED_REASON = 'feeding changed control flow'
OLD_NO_INPUT_SHA_REASON = "old capture has no input_sha, so it cannot show this stage's input was the previous stage's output"
OLD_GLUE_REASON = "old pipeline changed the previous stage's output before this stage"
NEW_GLUE_REASON = "new pipeline changed the previous stage's output before this stage"


def is_marker(cp: dict[str, Any]) -> bool:
    return cp.get('isolated_reason') == FEEDING_CHANGED_REASON


def is_valid_input_sha(val: Any) -> bool:
    return val is None or (isinstance(val, str) and INPUT_SHA_RE.fullmatch(val) is not None)


def stage_base(event_name: str, contract_names: Any = ()) -> str:
    """The contract stage an event belongs to: an exact contract name first (a stage may be named "parse#1"),
    otherwise the name without its "#<call>" suffix."""
    if event_name in contract_names:
        return event_name
    m = CALL_SUFFIX_RE.match(event_name)
    return m.group(1) if m else event_name


class CheckpointsError(Exception):
    pass


# The checkpoints tools' own files, which may sit in a forbidden root when b-stack sweeps itself and are not the
# code under test: exactly these files, and the folders the tools themselves put on sys.path.
TOOL_DIR = Path(__file__).resolve().parent
TOOL_FILES = tuple(TOOL_DIR / f for f in (
    'capture_py.py', 'common.py', 'generator/__init__.py', 'generator/generate.py', 'generator/shape.py',
    'generator/coverage_loop.py', 'generator/mutate.py', 'generator/shrink.py'))
TOOL_PATH_ENTRIES = (TOOL_DIR, TOOL_DIR.parent, TOOL_DIR.parent / 'fingerprint', TOOL_DIR / 'generator')


def _file_id(path: Any) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except (OSError, TypeError, ValueError):
        return None
    return (st.st_dev, st.st_ino)


class RootGuard:
    """Catch accidental leakage of the PR's code into the old side: fail if this process uses code from inside a
    forbidden root (the PR head checkout).

    check() looks at every sys.path entry, every sys.meta_path finder and sys.path_hooks entry (by the file of the
    module that defines it, which catches editable-install finders), and every loaded module (by __file__,
    __spec__.origin, and the co_filename of its module-level functions and class methods). Call it once after site
    startup, so .pth effects are visible, and again before writing output. Containment is decided by filesystem
    identity: the candidate's resolved ancestors are compared with the root by (st_dev, st_ino), so symlinks,
    /tmp and /private/tmp, and case aliases on a case-insensitive volume all count.

    It is not a sandbox against a hostile PR author. It does not see code run from a string with exec, files opened
    with os.open and dir_fd, subprocesses, native code, or data files the old code reads."""

    def __init__(self, root: str) -> None:
        self.root = Path(root)
        self.root_id = _file_id(root)
        if self.root_id is None:
            raise CheckpointsError(f'--forbid-root {root} does not exist')
        self.exempt_files = {i for i in map(_file_id, TOOL_FILES) if i}
        self.exempt_entries = {i for i in map(_file_id, TOOL_PATH_ENTRIES) if i}
        self._inside_by_id: dict[tuple[int, int], bool] = {}

    def inside(self, raw: Any) -> str | None:
        """The resolved path when raw names something inside the root (and not an exempt tool file), else None."""
        try:
            text = os.fsdecode(raw)
        except TypeError:
            return None
        if not text or text.startswith('<'):
            return None
        node = Path(os.path.realpath(text))
        while _file_id(node) is None:  # a path that no longer exists: judge it by its nearest existing ancestor
            if node.parent == node:
                return None
            node = node.parent
        if _file_id(node) in self.exempt_files:
            return None
        seen: list[tuple[int, int]] = []
        result = False
        while True:
            key = _file_id(node)
            if key is None:
                break
            if key in self._inside_by_id:
                result = self._inside_by_id[key]
                break
            seen.append(key)
            if key == self.root_id:
                result = True
                break
            if node.parent == node:
                break
            node = node.parent
        for key in seen:
            self._inside_by_id[key] = result
        return str(Path(os.path.realpath(text))) if result else None

    @staticmethod
    def _defining_file(obj: Any) -> str | None:
        """The file that defines an import finder or path hook: its code for a function or method, else its
        class's module."""
        func = getattr(obj, '__func__', obj)
        code = getattr(func, '__code__', None)
        if code is not None:
            return getattr(code, 'co_filename', None)
        cls = obj if isinstance(obj, type) else type(obj)
        return getattr(sys.modules.get(getattr(cls, '__module__', '') or ''), '__file__', None)

    def _module_places(self, mod: Any) -> list[str]:
        places = [getattr(mod, '__file__', None), getattr(getattr(mod, '__spec__', None), 'origin', None)]
        try:
            values = list(vars(mod).values())
        except TypeError:
            values = []
        for value in values:
            code = getattr(value, '__code__', None)
            if code is not None:
                places.append(getattr(code, 'co_filename', None))
            elif isinstance(value, type):
                try:
                    members = list(vars(value).values())
                except TypeError:
                    members = []
                for member in members:
                    func = getattr(member, '__func__', member)
                    code = getattr(func, '__code__', None)
                    if code is not None:
                        places.append(getattr(code, 'co_filename', None))
        return [p for p in places if isinstance(p, str)]

    def check(self, when: str) -> None:
        """Raise CheckpointsError naming the first use of the root found now (when: 'at start' or 'before writing')."""
        hits: list[tuple[str, str]] = []

        def note(found: str | None, how: str) -> None:
            if found and all(found != h for h, _ in hits):
                hits.append((found, how))

        for entry in list(sys.path):
            if entry and _file_id(entry) not in self.exempt_entries:
                note(self.inside(entry), 'has on sys.path')
        for finder in list(sys.meta_path) + list(sys.path_hooks):
            note(self.inside(self._defining_file(finder)), 'uses an import finder or path hook from')
        checked: set[str] = set()
        for mod in list(sys.modules.values()):
            for place in self._module_places(mod):
                if place not in checked:
                    checked.add(place)
                    note(self.inside(place), 'loaded code from')
        if hits:
            path, how = hits[0]
            more = f'; also {", ".join(h for h, _ in hits[1:4])}' if len(hits) > 1 else ''
            raise CheckpointsError(
                f'old-side code {how} {path}, which is inside the forbidden root {self.root} (--forbid-root), '
                f'found {when}: the PR\'s code leaked into the old side{more}')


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
