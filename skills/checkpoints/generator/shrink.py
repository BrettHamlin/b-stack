"""Fingerprint-key-preserving delta-debugging shrinker (bounded reduction).

Given a failing JSON input, its fingerprint key, and an oracle `fn(candidate) -> key | None`,
performs a bounded reduction (up to `max_evals` oracle calls) to a smaller input that still
produces the exact same fingerprint key.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
import json
import math
from typing import Any, Callable, Iterator


@dataclass
class ShrinkResult:
    original: Any
    minimized: Any
    target_key: str
    evals: int
    accepted_steps: int
    original_size: tuple[int, int, float]
    minimized_size: tuple[int, int, float]


def _count_nodes_and_mag(value: Any) -> tuple[int, float]:
    if value is None or isinstance(value, bool):
        return 1, 0.0
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return 1, 1e300
        try:
            mag = float(abs(value))
        except OverflowError:
            mag = 1e300
        return 1, min(mag, 1e300)
    if isinstance(value, str):
        return 1, float(len(value))
    if isinstance(value, list):
        nodes = 1
        mag = 0.0
        for item in value:
            n, m = _count_nodes_and_mag(item)
            nodes += n
            mag += m
        return nodes, min(mag, 1e300)
    if isinstance(value, dict):
        nodes = 1
        mag = 0.0
        for k, v in value.items():
            n, m = _count_nodes_and_mag(v)
            nodes += 1 + n
            mag += len(str(k)) + m
        return nodes, min(mag, 1e300)
    return 1, 0.0


def complexity(value: Any) -> tuple[int, int, float]:
    """Deterministic size tuple; smaller is simpler."""
    try:
        jlen = len(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False))
    except (TypeError, ValueError):
        jlen = len(repr(value))
    nodes, mag = _count_nodes_and_mag(value)
    return (jlen, nodes, mag)


def _set_path(root: Any, path: tuple[str | int, ...], val: Any) -> Any:
    if not path:
        return copy.deepcopy(val)
    cloned = copy.deepcopy(root)
    cur = cloned
    for step in path[:-1]:
        cur = cur[step]
    cur[path[-1]] = copy.deepcopy(val)
    return cloned


def _get_path(root: Any, path: tuple[str | int, ...]) -> Any:
    cur = root
    for step in path:
        cur = cur[step]
    return cur


def _del_path(root: Any, path: tuple[str | int, ...]) -> Any:
    cloned = copy.deepcopy(root)
    cur = cloned
    for step in path[:-1]:
        cur = cur[step]
    del cur[path[-1]]
    return cloned


def _number_shrink_candidates(val: int | float) -> list[int | float]:
    cands: list[int | float] = []
    if isinstance(val, float):
        if not math.isfinite(val):
            return [0, 1]
        for v in (0, 1, -1):
            cands.append(v)
        if val < 0:
            cands.append(-val)
        as_int = int(val)
        if as_int != val:
            cands.append(as_int)
        for digits in (0, 1, 2):
            r = round(val, digits)
            if r != val:
                cands.append(r)
        if abs(val) > 1e-9:
            cands.append(val / 2.0)
        return cands

    # Integer shrinking: 0, 1, -1, abs, and binary steps toward 0.
    for v in (0, 1, -1):
        if v != val:
            cands.append(v)
    if val < 0:
        cands.append(-val)
    if abs(val) > 1:
        step = val // 2 if val > 0 else -((-val) // 2)
        if step != val and step not in cands:
            cands.append(step)
        # Also try stepping slightly closer to 0 for boundary values (e.g. 2^53+1 -> 2^53).
        near = val - 1 if val > 0 else val + 1
        if near != val and near not in cands:
            cands.append(near)
    return cands


def _string_shrink_candidates(val: str) -> Iterator[str]:
    if not val:
        return
    seen: set[str] = {val}

    def _fresh(cand: str) -> bool:
        if cand in seen:
            return False
        seen.add(cand)
        return True

    for c in ('', 'a', '0'):
        if _fresh(c):
            yield c
    n = len(val)
    if n > 1:
        mid = n // 2
        for c in (val[:mid], val[mid:]):
            if _fresh(c):
                yield c
        if n > 4:
            q = n // 4
            for c in (val[:n - q], val[q:]):
                if _fresh(c):
                    yield c
        # Yield one deletion per run of identical characters so repeated chars never duplicate work.
        for i in range(n):
            if i > 0 and val[i] == val[i - 1]:
                continue
            c = val[:i] + val[i + 1:]
            if _fresh(c):
                yield c
        if n <= 16:
            for i, ch in enumerate(val):
                rep = '0' if ch.isdigit() else 'a'
                if ch != rep:
                    c = val[:i] + rep + val[i + 1:]
                    if _fresh(c):
                        yield c


def shrink_input(
    value: Any,
    target_key: str,
    oracle: Callable[[Any], str | None],
    *,
    max_evals: int = 500,
) -> ShrinkResult:
    """Shrink `value` to a minimal value for which `oracle(cand) == target_key`."""
    best = copy.deepcopy(value)
    orig_size = complexity(best)
    best_size = orig_size
    evals = 0
    accepted = 0
    seen_json: set[str] = set()

    def _key_for(v: Any) -> str:
        try:
            return json.dumps(v, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        except (TypeError, ValueError):
            return repr(v)

    seen_json.add(_key_for(best))

    def try_candidate(cand: Any) -> bool:
        nonlocal best, best_size, evals, accepted
        if evals >= max_evals:
            return False
        cand_size = complexity(cand)
        if cand_size >= best_size:
            return False
        ck = _key_for(cand)
        if ck in seen_json:
            return False
        seen_json.add(ck)
        evals += 1
        if oracle(cand) == target_key:
            best = cand
            best_size = cand_size
            accepted += 1
            return True
        return False

    def shrink_at(path: tuple[str | int, ...]) -> bool:
        """Try one round of shrinking at `path`. Returns True if `best` improved."""
        if evals >= max_evals:
            return False
        try:
            cur = _get_path(best, path)
        except (KeyError, IndexError, TypeError):
            return False

        improved = False

        if isinstance(cur, list):
            if cur and try_candidate(_set_path(best, path, [])):
                return True
            # Try keeping a single element first (often collapses multi-item orders immediately).
            if len(cur) > 1:
                for item in cur:
                    if try_candidate(_set_path(best, path, [item])):
                        return True
                # Binary chunk removal (ddmin).
                chunk = max(1, len(cur) // 2)
                while chunk >= 1 and evals < max_evals:
                    cur_now = _get_path(best, path)
                    if not isinstance(cur_now, list) or len(cur_now) <= 1:
                        break
                    step_improved = False
                    i = 0
                    while i < len(cur_now) and evals < max_evals:
                        reduced = cur_now[:i] + cur_now[i + chunk:]
                        if reduced and try_candidate(_set_path(best, path, reduced)):
                            cur_now = _get_path(best, path)
                            improved = True
                            step_improved = True
                            continue
                        i += chunk
                    if not step_improved:
                        chunk //= 2
            # Shrink remaining elements recursively.
            cur_now = _get_path(best, path)
            if isinstance(cur_now, list):
                for idx in range(len(cur_now)):
                    if evals >= max_evals:
                        break
                    if shrink_at(path + (idx,)):
                        improved = True
            return improved

        if isinstance(cur, dict):
            if cur and try_candidate(_set_path(best, path, {})):
                return True
            # Try deleting each key, or nulling it.
            for k in sorted(list(cur.keys())):
                if evals >= max_evals:
                    break
                cur_now = _get_path(best, path)
                if not isinstance(cur_now, dict) or k not in cur_now:
                    continue
                if try_candidate(_del_path(best, path + (k,))):
                    improved = True
                    continue
                if cur_now[k] is not None and try_candidate(_set_path(best, path + (k,), None)):
                    improved = True
                    continue
            # Recursively shrink remaining key values.
            cur_now = _get_path(best, path)
            if isinstance(cur_now, dict):
                for k in sorted(list(cur_now.keys())):
                    if evals >= max_evals:
                        break
                    if shrink_at(path + (k,)):
                        improved = True
            return improved

        if isinstance(cur, (int, float)) and not isinstance(cur, bool):
            # Binary search toward 0 for large ints after trying quick candidates.
            for cand_num in _number_shrink_candidates(cur):
                if evals >= max_evals:
                    break
                if try_candidate(_set_path(best, path, cand_num)):
                    improved = True
                    cur = _get_path(best, path)
                    if not isinstance(cur, (int, float)) or isinstance(cur, bool):
                        break
            # If still an int with |cur| > 2, do targeted binary search between 0 and cur.
            if isinstance(cur, int) and not isinstance(cur, bool) and abs(cur) > 2 and evals < max_evals:
                lo = 0
                hi = cur
                for _ in range(40):
                    if evals >= max_evals or abs(hi - lo) <= 1:
                        break
                    mid = (lo + hi) // 2 if hi > 0 else -(((-lo) + (-hi)) // 2)
                    if mid == hi or mid == lo:
                        break
                    if try_candidate(_set_path(best, path, mid)):
                        hi = mid
                        improved = True
                    else:
                        lo = mid
            return improved

        if isinstance(cur, str):
            if evals >= max_evals:
                return False
            for cand_str in _string_shrink_candidates(cur):
                if try_candidate(_set_path(best, path, cand_str)):
                    return True
                if evals >= max_evals:
                    break
            return improved

        return False

    # Fixed-point loop: repeat passes until no move shrinks `best` further.
    while evals < max_evals:
        if not shrink_at(()):
            break

    return ShrinkResult(
        original=value,
        minimized=best,
        target_key=target_key,
        evals=evals,
        accepted_steps=accepted,
        original_size=orig_size,
        minimized_size=best_size,
    )
