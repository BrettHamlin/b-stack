"""Old-side Python branch tracing (sys.settrace), AST dictionary, coverage-guided growth, and auto-tags.

Mirrors skills/checkpoints/capture_py.py's line/branch accounting so coverage numbers match
1-to-1, while also producing per-input conditional branch tags for fingerprint.py.
"""
from __future__ import annotations

import ast
from collections import Counter
import copy
from dataclasses import dataclass, field
from pathlib import Path
import random
import sys
import time
from typing import Any, Callable

# Import common helpers from skills/checkpoints/common.py when invoked either as package or script.
_CHECKPOINTS_DIR = Path(__file__).resolve().parents[1]
if str(_CHECKPOINTS_DIR) not in sys.path:
    sys.path.insert(0, str(_CHECKPOINTS_DIR))

from common import resolve_dotted  # noqa: E402

from .mutate import mutate_random  # noqa: E402


@dataclass
class TraceResult:
    lines: frozenset[tuple[str, int]]
    arcs: frozenset[tuple[str, int, int]]
    cond_arcs: frozenset[tuple[str, int, int]]
    error: str | None
    tags: list[str]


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


def _analyze_module_ast(
    path: Path,
) -> tuple[set[int], dict[int, int], dict[int, str], list[str], list[int | float]]:
    """Analyze a Python source file for executable lines, conditional lines, function names, and constants."""
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    except (OSError, SyntaxError):
        return set(), {}, {}, [], []

    exec_lines: set[int] = set()
    cond_outcomes: dict[int, int] = {}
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
                cond_outcomes[stmt.lineno] = max(2, len(stmt.cases))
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

    # Extract string & numeric constants as a general-purpose fuzzer dictionary.
    str_consts: list[str] = []
    num_consts: list[int | float] = []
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

    return exec_lines, cond_outcomes, line_to_func, str_consts, num_consts


class OldTracer:
    """Traces an old Python entry function with sys.settrace for coverage & automatic branch tags."""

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
        self._line_to_func: dict[str, dict[int, str]] = {}
        self.dictionary: dict[str, list[Any]] = {'strings': [], 'numbers': []}
        self._refresh_modules()

    @classmethod
    def from_contract(cls, contract: dict[str, Any]) -> OldTracer:
        _, _, entry_fn = resolve_dotted(contract['entry'])
        if not callable(entry_fn):
            raise ValueError(f'entry {contract["entry"]!r} is not callable')
        # Ensure checkpoint target modules are loaded too so AST analysis sees them.
        for cp in contract.get('checkpoints', []):
            resolve_dotted(cp['target'])
        return cls(entry_fn, _package_prefixes(contract))

    def _refresh_modules(self) -> None:
        seen_s = set(self.dictionary['strings'])
        seen_n = set(self.dictionary['numbers'])
        for mod_name, mod in list(sys.modules.items()):
            if mod is None or not _in_packages(mod_name, self.prefixes):
                continue
            mod_file = getattr(mod, '__file__', None)
            if isinstance(mod_file, str) and mod_file.endswith('.py'):
                p = Path(mod_file).resolve()
                fkey = str(p)
                if fkey not in self._pkg_files and p.is_file():
                    self._pkg_files[fkey] = p
                    el, co, l2f, sc, nc = _analyze_module_ast(p)
                    self._exec_lines[fkey] = el
                    self._cond_outcomes[fkey] = co
                    self._line_to_func[fkey] = l2f
                    for s in sc:
                        if s not in seen_s:
                            seen_s.add(s)
                            self.dictionary['strings'].append(s)
                    for n in nc:
                        if n not in seen_n:
                            seen_n.add(n)
                            self.dictionary['numbers'].append(n)

    def _format_branch_tag(self, fkey: str, src: int, dst: int) -> str:
        fn = self._line_to_func.get(fkey, {}).get(src, Path(fkey).stem)
        dst_s = 'ret' if dst == -1 else f'L{dst}'
        return f'br:{fn}:L{src}->{dst_s}'

    def run_one(self, value: Any) -> TraceResult:
        """Execute entry_fn on a deep copy of value, returning lines, arcs, error, and branch tags."""
        prefixes = self.prefixes
        file_cache = self._file_cache
        hit_lines: set[tuple[str, int]] = set()
        hit_arcs: set[tuple[str, int, int]] = set()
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

            def trace_local(f: Any, ev: str, _a: Any) -> Any:
                if ev == 'line':
                    ln = f.f_lineno
                    hit_lines.add((fkey, ln))
                    last_loc[0] = (fkey, ln)
                    if prev[0] is not None:
                        hit_arcs.add((fkey, prev[0], ln))
                    prev[0] = ln
                elif ev == 'return':
                    if prev[0] is not None:
                        hit_arcs.add((fkey, prev[0], -1))
                return trace_local

            return trace_local

        arg = copy.deepcopy(value)
        err: str | None = None
        sys.settrace(trace_call)
        try:
            self.entry_fn(arg)
        except Exception as exc:
            err = type(exc).__name__
        finally:
            sys.settrace(None)

        cond_arcs: set[tuple[str, int, int]] = set()
        tags: set[str] = set()
        for fkey, src, dst in hit_arcs:
            if src != dst and src in self._cond_outcomes.get(fkey, {}):
                cond_arcs.add((fkey, src, dst))
                tags.add(self._format_branch_tag(fkey, src, dst))
        if err is not None:
            if last_loc[0] is not None:
                fkey, ln = last_loc[0]
                fn = self._line_to_func.get(fkey, {}).get(ln, Path(fkey).stem)
                tags.add(f'err:{err}@{fn}:L{ln}')
            else:
                tags.add(f'err:{err}')

        return TraceResult(
            lines=frozenset(hit_lines),
            arcs=frozenset(hit_arcs),
            cond_arcs=frozenset(cond_arcs),
            error=err,
            tags=sorted(tags),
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


def grow_corpus(
    tracer: OldTracer,
    seeds: list[Any],
    shape: dict[str, Any],
    rng: random.Random,
    *,
    max_evals: int = 1500,
    max_stale: int = 250,
    use_dictionary: bool = True,
) -> tuple[list[CorpusEntry], GrowthStats]:
    """Coverage-guided corpus growth against the old Python implementation.

    Keeps seeds plus every mutated candidate that reaches a new arc, new line, or new
    error site, stopping once coverage stops growing (`max_stale` consecutive non-novel
    evaluations) or `max_evals` is reached.
    """
    t0 = time.monotonic()
    corpus: list[CorpusEntry] = []
    seen_lines: set[tuple[str, int]] = set()
    seen_arcs: set[tuple[str, int, int]] = set()
    seen_errors: set[str] = set()
    arc_freq: Counter[tuple[str, int, int]] = Counter()

    def _record_novel(value: Any, tr: TraceResult, source: str, *, force_keep: bool = False) -> bool:
        err_tags = {t for t in tr.tags if t.startswith('err:')}
        novel = bool(
            (tr.arcs - seen_arcs)
            or (tr.lines - seen_lines)
            or (err_tags - seen_errors)
        )
        if novel or force_keep:
            seen_lines.update(tr.lines)
            seen_arcs.update(tr.arcs)
            seen_errors.update(err_tags)
            for arc in tr.cond_arcs:
                arc_freq[arc] += 1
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
        # Weight parent selection toward entries that cover rarer conditional arcs.
        weights: list[float] = []
        for entry in corpus:
            if entry.trace.cond_arcs:
                rarity = sum(1.0 / max(1, arc_freq[a]) for a in entry.trace.cond_arcs)
            else:
                rarity = 0.25
            weights.append(rarity)
        parent = rng.choices(corpus, weights=weights, k=1)[0]
        corpus_vals = [e.value for e in corpus]
        cand = mutate_random(parent.value, shape, rng, corpus=corpus_vals, dictionary=dictionary)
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
