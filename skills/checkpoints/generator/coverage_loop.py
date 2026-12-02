"""Old-side branch tracing (Python sys.settrace or external --coverage-cmd), AST dictionary,
coverage-guided corpus growth, and automatic branch tagging.

Python tracing mirrors skills/checkpoints/capture_py.py's line/branch accounting so coverage
numbers match 1-to-1, while also producing per-input conditional branch tags for fingerprint.py.
Non-Python old implementations can plug in via CommandCoverageAdapter (`--coverage-cmd`).
"""
from __future__ import annotations

import ast
from collections import Counter
import copy
from dataclasses import dataclass, field
import json
from pathlib import Path
import random
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

from ..common import resolve_dotted
from .mutate import mutate_random


class CoverageCommandError(ValueError):
    """Raised when --coverage-cmd exits 0 but fails to write a valid JSON list of strings."""


@dataclass
class TraceResult:
    lines: frozenset[tuple[str, int]]
    arcs: frozenset[tuple[str, int, int]]
    cond_arcs: frozenset[tuple[str, int, int]]
    error: str | None
    tags: list[str]
    branch_ids: frozenset[str] = frozenset()


@dataclass
class CorpusEntry:
    value: Any
    trace: TraceResult
    source: str = 'seed'


@dataclass
class GrowthStats:
    evals: int = 0
    kept: int = 0
    stale_rounds: int = 0
    elapsed_s: float = 0.0
    coverage: dict[str, Any] = field(default_factory=dict)


def _in_packages(mod_name: str, prefixes: set[str]) -> bool:
    return any(mod_name == p or mod_name.startswith(p + '.') for p in prefixes)


def _package_prefixes(contract: dict[str, Any]) -> set[str]:
    prefixes = {contract['entry'].split('.', 1)[0]}
    for cp in contract.get('checkpoints', []):
        prefixes.add(cp['target'].split('.', 1)[0])
    return prefixes


def _extract_int_const(expr: ast.expr) -> int | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, int) and not isinstance(expr.value, bool):
        return expr.value
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.USub, ast.UAdd)):
        if isinstance(expr.operand, ast.Constant) and isinstance(expr.operand.value, int) and not isinstance(expr.operand.value, bool):
            return -expr.operand.value if isinstance(expr.op, ast.USub) else expr.operand.value
    return None


def _analyze_module_ast(
    path: Path,
) -> tuple[set[int], dict[int, int], dict[int, set[int]], dict[int, str], list[str], list[int | float], list[int]]:
    """Analyze a Python source file for executable lines, conditional lines, match cases, function names, and constants."""
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    except (OSError, SyntaxError):
        return set(), {}, {}, {}, [], [], []

    exec_lines: set[int] = set()
    cond_outcomes: dict[int, int] = {}
    match_cases: dict[int, set[int]] = {}
    line_to_func: dict[int, str] = {}

    def walk_body(stmts: list[ast.stmt], fn_name: str, *, is_fn_body: bool = False) -> None:
        for idx, stmt in enumerate(stmts):
            if (is_fn_body and idx == 0 and isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)):
                continue
            exec_lines.add(stmt.lineno)
            line_to_func.setdefault(stmt.lineno, fn_name)
            if isinstance(stmt, ast.If):
                cond_outcomes[stmt.lineno] = 2
                walk_body(stmt.body, fn_name)
                walk_body(stmt.orelse, fn_name)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                cond_outcomes[stmt.lineno] = 2
                walk_body(stmt.body, fn_name)
                walk_body(stmt.orelse, fn_name)
            elif hasattr(ast, 'Match') and isinstance(stmt, ast.Match):
                has_wildcard = any(
                    isinstance(c.pattern, ast.MatchAs) and c.pattern.pattern is None and c.guard is None
                    for c in stmt.cases
                )
                multiline_bodies: set[int] = set()
                has_inline = False
                for case in stmt.cases:
                    if not case.body:
                        continue
                    pat_ln = getattr(case.pattern, 'lineno', case.body[0].lineno)
                    body_ln = case.body[0].lineno
                    if pat_ln == body_ln:
                        has_inline = True
                    else:
                        multiline_bodies.add(body_ln)
                outcomes = len(multiline_bodies) + (1 if has_inline else (0 if has_wildcard else 1))
                # An all-inline match has a single tagged outcome (->inline), so it expects one; any
                # match with a multi-line arm can also leave without it, so it expects at least two.
                cond_outcomes[stmt.lineno] = 1 if (has_inline and not multiline_bodies) else max(2, outcomes)
                end_ln = getattr(stmt, 'end_lineno', stmt.lineno) or stmt.lineno
                match_cases[stmt.lineno] = (end_ln, multiline_bodies, has_inline)
                for case in stmt.cases:
                    walk_body(case.body, fn_name)
            elif isinstance(stmt, ast.Try):
                walk_body(stmt.body, fn_name)
                for handler in stmt.handlers:
                    exec_lines.add(handler.lineno)
                    line_to_func.setdefault(handler.lineno, fn_name)
                    walk_body(handler.body, fn_name)
                walk_body(stmt.orelse, fn_name)
                walk_body(stmt.finalbody, fn_name)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                walk_body(stmt.body, fn_name)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk_body(stmt.body, stmt.name, is_fn_body=True)
            elif isinstance(stmt, ast.ClassDef):
                walk_body(stmt.body, stmt.name)

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            walk_body(node.body, node.name, is_fn_body=True)

    str_consts: list[str] = []
    num_consts: list[int | float] = []
    boundary_set: set[int] = set()
    seen_s: set[str] = set()
    seen_n: set[Any] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant):
            v = node.value
            if isinstance(v, str) and 0 < len(v) <= 64 and '\n' not in v and v not in seen_s:
                seen_s.add(v)
                str_consts.append(v)
            elif isinstance(v, (int, float)) and not isinstance(v, bool) and v not in seen_n:
                seen_n.add(v)
                num_consts.append(v)
        elif isinstance(node, ast.Compare):
            lefts = [node.left, *node.comparators[:-1]]
            for left_expr, op, right_expr in zip(lefts, node.ops, node.comparators):
                if isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)):
                    for side in (left_expr, right_expr):
                        iv = _extract_int_const(side)
                        if iv is not None:
                            boundary_set.add(iv)

    return exec_lines, cond_outcomes, match_cases, line_to_func, str_consts, num_consts, sorted(boundary_set)


class OldTracer:
    """Traces an old Python entry function with sys.settrace for coverage and automatic branch tags."""

    mode = 'python_trace'

    def __init__(
        self,
        entry_fn: Callable[[Any], Any],
        prefixes: set[str],
    ) -> None:
        self.entry_fn = entry_fn
        self.prefixes = prefixes
        self._file_cache: dict[str, str] = {}
        self._pkg_files: dict[str, Path] = {}
        self._exec_lines: dict[str, set[int]] = {}
        self._cond_outcomes: dict[str, dict[int, int]] = {}
        self._match_cases: dict[str, dict[int, set[int]]] = {}
        self._line_to_func: dict[str, dict[int, str]] = {}
        self.dictionary: dict[str, list[Any]] = {'strings': [], 'numbers': [], 'boundaries': []}
        self._refresh_modules()

    @classmethod
    def from_contract(cls, contract: dict[str, Any]) -> OldTracer:
        _, _, entry_fn = resolve_dotted(contract['entry'])
        if not callable(entry_fn):
            raise ValueError(f'entry {contract["entry"]!r} is not callable')
        for cp in contract.get('checkpoints', []):
            resolve_dotted(cp['target'])
        return cls(entry_fn, _package_prefixes(contract))

    def _refresh_modules(self) -> None:
        seen_s = set(self.dictionary['strings'])
        seen_n = set(self.dictionary['numbers'])
        seen_b = set(self.dictionary['boundaries'])
        for mod_name, mod in list(sys.modules.items()):
            if mod is None or not _in_packages(mod_name, self.prefixes):
                continue
            mod_file = getattr(mod, '__file__', None)
            if isinstance(mod_file, str) and mod_file.endswith('.py'):
                p = Path(mod_file).resolve()
                fkey = str(p)
                if fkey not in self._pkg_files and p.is_file():
                    self._pkg_files[fkey] = p
                    el, co, mc, l2f, sc, nc, bc = _analyze_module_ast(p)
                    self._exec_lines[fkey] = el
                    self._cond_outcomes[fkey] = co
                    self._match_cases[fkey] = mc
                    self._line_to_func[fkey] = l2f
                    for s in sc:
                        if s not in seen_s:
                            seen_s.add(s)
                            self.dictionary['strings'].append(s)
                    for n in nc:
                        if n not in seen_n:
                            seen_n.add(n)
                            self.dictionary['numbers'].append(n)
                    seen_b.update(bc)
        self.dictionary['boundaries'] = sorted(seen_b)

    def _format_branch_tag(self, fkey: str, src: int, dst: int) -> str:
        fn = self._line_to_func.get(fkey, {}).get(src, Path(fkey).stem)
        if dst == -1:
            dst_s = 'ret'
        elif dst == -2:
            dst_s = 'fallthrough'
        elif dst == -3:
            dst_s = 'inline'
        else:
            dst_s = f'L{dst}'
        return f'br:{fn}:L{src}->{dst_s}'

    def run_one(self, value: Any) -> TraceResult:
        """Execute entry_fn on a deep copy of value, returning lines, arcs, error, and branch tags."""
        prefixes = self.prefixes
        file_cache = self._file_cache
        hit_lines: set[tuple[str, int]] = set()
        hit_arcs: set[tuple[str, int, int]] = set()
        match_outcomes: set[tuple[str, int, int]] = set()
        last_loc: list[tuple[str, int] | None] = [None]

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
            prev: list[int | None] = [None]
            file_matches = self._match_cases.get(fkey, {})
            # Per-frame stack of active match statements so nested matches keep outer outcomes:
            # - multi-line arm (body on its own line): tagged by the body line reached
            # - match with any inline arm and no multi-line body reached: tagged ->inline
            # - all-multiline match with no arm reached: tagged ->fallthrough
            match_stack: list[list[Any]] = []

            def _pop_match() -> None:
                mln, _end, _bodies, has_inline, taken = match_stack.pop()
                dst = taken if taken is not None else (-3 if has_inline else -2)
                match_outcomes.add((fkey, mln, dst))

            def trace_local(f: Any, ev: str, _arg_ev: Any) -> Any:
                if ev == 'line':
                    ln = f.f_lineno
                    hit_lines.add((fkey, ln))
                    last_loc[0] = (fkey, ln)
                    if prev[0] is not None:
                        hit_arcs.add((fkey, prev[0], ln))
                    while match_stack and (ln == match_stack[-1][0] or ln < match_stack[-1][0] or ln > match_stack[-1][1]):
                        _pop_match()
                    for entry in match_stack:
                        if entry[4] is None and ln in entry[2]:
                            entry[4] = ln
                    if ln in file_matches:
                        end_ln, bodies, has_inline = file_matches[ln]
                        match_stack.append([ln, end_ln, bodies, has_inline, None])
                    prev[0] = ln
                elif ev == 'return':
                    while match_stack:
                        _pop_match()
                    if prev[0] is not None:
                        hit_arcs.add((fkey, prev[0], -1))
                return trace_local

            return trace_local

        arg = copy.deepcopy(value)
        err: str | None = None
        exc_site: tuple[str, int] | None = None
        sys.settrace(trace_call)
        try:
            self.entry_fn(arg)
        except Exception as exc:
            err = type(exc).__name__
            # Walk the escaping exception's own traceback to the innermost traced frame so
            # prior handled exceptions or finally cleanup lines cannot shadow the raise site.
            tb = exc.__traceback__
            while tb is not None:
                mod_name = tb.tb_frame.f_globals.get('__name__', '')
                if isinstance(mod_name, str) and _in_packages(mod_name, prefixes):
                    raw_f = tb.tb_frame.f_code.co_filename
                    fk = file_cache.get(raw_f)
                    if fk is None:
                        fk = str(Path(raw_f).resolve())
                        file_cache[raw_f] = fk
                    exc_site = (fk, tb.tb_lineno)
                tb = tb.tb_next
        finally:
            sys.settrace(None)

        # Replace raw match-header arcs with the per-execution recorded outcomes (unioned across calls).
        norm_arcs: set[tuple[str, int, int]] = set()
        for fkey, src, dst in hit_arcs:
            if src in self._match_cases.get(fkey, {}):
                continue
            norm_arcs.add((fkey, src, dst))
        norm_arcs.update(match_outcomes)
        hit_arcs = norm_arcs

        cond_arcs: set[tuple[str, int, int]] = set()
        tags: set[str] = set()
        for fkey, src, dst in hit_arcs:
            if src != dst and src in self._cond_outcomes.get(fkey, {}):
                cond_arcs.add((fkey, src, dst))
                tags.add(self._format_branch_tag(fkey, src, dst))
        if err is not None:
            site = exc_site if exc_site is not None else last_loc[0]
            if site is not None:
                fkey, ln = site
                fn = self._line_to_func.get(fkey, {}).get(ln, Path(fkey).stem)
                tags.add(f'err:{err}@{fn}:L{ln}')
            else:
                tags.add(f'err:{err}')

        branch_ids = set(tags)
        for fkey, src, dst in hit_arcs:
            branch_ids.add(f'arc:{fkey}:{src}->{dst}')
        for fkey, ln in hit_lines:
            branch_ids.add(f'line:{fkey}:{ln}')

        return TraceResult(
            lines=frozenset(hit_lines),
            arcs=frozenset(hit_arcs),
            cond_arcs=frozenset(cond_arcs),
            error=err,
            tags=sorted(tags),
            branch_ids=frozenset(branch_ids),
        )

    def summarize_coverage(self, traces: list[TraceResult]) -> dict[str, Any]:
        """Compute capture_py-compatible line and branch coverage across a list of TraceResults."""
        self._refresh_modules()
        all_lines: dict[str, set[int]] = {}
        all_arcs: dict[str, set[tuple[int, int]]] = {}
        for tr in traces:
            for fkey, ln in tr.lines:
                all_lines.setdefault(fkey, set()).add(ln)
            for fkey, src, dst in tr.arcs:
                all_arcs.setdefault(fkey, set()).add((src, dst))

        lines_total = 0
        lines_hit = 0
        branches_total = 0
        branches_hit = 0
        uncovered: list[str] = []

        for fkey in sorted(self._pkg_files):
            fpath = self._pkg_files[fkey]
            exec_lines = self._exec_lines.get(fkey, set())
            cond_outcomes = self._cond_outcomes.get(fkey, {})
            f_hits = all_lines.get(fkey, set())
            f_arcs = all_arcs.get(fkey, set())

            lines_total += len(exec_lines)
            lines_hit += len(exec_lines & f_hits)
            uncov = set(exec_lines - f_hits)

            for cond_line, expected in sorted(cond_outcomes.items()):
                branches_total += expected
                targets = {dst for src, dst in f_arcs if src == cond_line and dst != cond_line}
                observed = min(len(targets), expected)
                branches_hit += observed
                if observed < expected:
                    uncov.add(cond_line)

            for ln in sorted(uncov):
                uncovered.append(f'{fpath.name}:{ln}')

        return {
            'lines_hit': lines_hit,
            'lines_total': lines_total,
            'branches_hit': branches_hit,
            'branches_total': branches_total,
            'uncovered': uncovered,
        }


class CommandCoverageAdapter:
    """External coverage adapter for non-Python old implementations.

    Runs `cmd_template` once per candidate with `{input}` (temp JSON file holding the
    candidate value) and `{out}` (temp JSON file where the command writes a JSON list
    of branch ID strings reached).
    """

    mode = 'coverage_cmd'

    def __init__(self, cmd_template: str) -> None:
        if '{input}' not in cmd_template or '{out}' not in cmd_template:
            raise ValueError('coverage_cmd must contain both {input} and {out} placeholders')
        self.cmd_template = cmd_template
        self.dictionary: dict[str, list[Any]] = {'strings': [], 'numbers': [], 'boundaries': []}

    def run_one(self, value: Any) -> TraceResult:
        with tempfile.TemporaryDirectory() as td:
            in_path = Path(td) / 'input.json'
            out_path = Path(td) / 'branches.json'
            in_path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
            parts = [
                p.replace('{input}', str(in_path)).replace('{out}', str(out_path))
                for p in shlex.split(self.cmd_template)
            ]
            proc = subprocess.run(parts, capture_output=True, text=True)
            err: str | None = None
            branches: list[str] = []
            if proc.returncode != 0:
                if out_path.is_file():
                    try:
                        raw = json.loads(out_path.read_text(encoding='utf-8'))
                        if isinstance(raw, list) and all(isinstance(b, str) for b in raw):
                            branches = sorted({b for b in raw if b})
                    except (OSError, UnicodeDecodeError, ValueError):
                        pass
                err = f'Exit{proc.returncode}'
                branches = sorted(set(branches) | {f'err:{err}'})
            else:
                if not out_path.is_file():
                    raise CoverageCommandError(f'coverage-cmd exited 0 without writing {out_path.name}')
                text = out_path.read_text(encoding='utf-8').strip()
                if not text:
                    raise CoverageCommandError('coverage-cmd exited 0 with empty output file')
                try:
                    raw = json.loads(text)
                except ValueError as exc:
                    raise CoverageCommandError(f'coverage-cmd wrote invalid JSON: {exc}') from exc
                if not isinstance(raw, list) or not all(isinstance(b, str) for b in raw):
                    raise CoverageCommandError('coverage-cmd output must be a JSON list of strings')
                branches = sorted({b for b in raw if b})
            return TraceResult(
                lines=frozenset(),
                arcs=frozenset(),
                cond_arcs=frozenset(),
                error=err,
                tags=branches,
                branch_ids=frozenset(branches),
            )

    def summarize_coverage(self, traces: list[TraceResult]) -> dict[str, Any]:
        all_ids = sorted({bid for tr in traces for bid in tr.branch_ids if not bid.startswith('err:')})
        return {
            'branches_hit': len(all_ids),
            'branches_total': None,
            'branch_ids': all_ids,
        }


def grow_corpus(
    tracer: OldTracer | CommandCoverageAdapter,
    seeds: list[Any],
    shape: dict[str, Any],
    rng: random.Random,
    *,
    max_evals: int = 1500,
    max_stale: int = 250,
    use_dictionary: bool = True,
    tier: str = 'valid',
) -> tuple[list[CorpusEntry], GrowthStats]:
    """Coverage-guided corpus growth against the old implementation.

    Keeps seeds plus every mutated candidate that reaches a new branch ID, arc, line, or
    error site, stopping once coverage stops growing (`max_stale` consecutive non-novel
    evaluations) or `max_evals` is reached.
    """
    t0 = time.monotonic()
    corpus: list[CorpusEntry] = []
    seen_ids: set[str] = set()
    id_freq: Counter[str] = Counter()

    def _record_novel(value: Any, tr: TraceResult, source: str, *, force_keep: bool = False) -> bool:
        novel = bool(tr.branch_ids - seen_ids)
        if novel or force_keep:
            seen_ids.update(tr.branch_ids)
            for tag in tr.tags:
                id_freq[tag] += 1
            corpus.append(CorpusEntry(value=value, trace=tr, source=source))
            return novel
        return False

    stats = GrowthStats()
    for seed in seeds:
        tr = tracer.run_one(seed)
        stats.evals += 1
        _record_novel(seed, tr, 'seed', force_keep=True)
    stats.kept = len(corpus)

    dictionary = tracer.dictionary if use_dictionary else None
    stale = 0
    while stats.evals < max_evals and stale < max_stale and corpus:
        weights: list[float] = []
        for entry in corpus:
            if entry.trace.tags:
                rarity = sum(1.0 / max(1, id_freq[t]) for t in entry.trace.tags)
            else:
                rarity = 0.25
            weights.append(rarity)
        parent = rng.choices(corpus, weights=weights, k=1)[0]
        corpus_vals = [e.value for e in corpus]
        cand = mutate_random(
            parent.value, shape, rng, corpus=corpus_vals, dictionary=dictionary, tier=tier,
        )
        tr = tracer.run_one(cand)
        stats.evals += 1
        if _record_novel(cand, tr, 'coverage'):
            stats.kept += 1
            stale = 0
        else:
            stale += 1

    stats.stale_rounds = stale
    stats.elapsed_s = round(time.monotonic() - t0, 4)
    stats.coverage = tracer.summarize_coverage([e.trace for e in corpus])
    return corpus, stats
