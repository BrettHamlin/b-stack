"""Shared, language-agnostic input generator prototype for differential verification.

Components:
  - shape: infer JSON input shape from samples (+ optional per-project hints) and generate valid inputs
  - mutate: type-aware edge mutations with controls on each side of each boundary
  - coverage_loop: old-side Python branch tracing (sys.settrace), AST constant dictionary,
    coverage-guided corpus growth, and automatic branch tagging
  - shrink: fingerprint-key-preserving delta-debugging shrinker
  - generate: CLI tying shape inference, coverage growth, edge mutation, and tagging together
"""
from __future__ import annotations

from .coverage_loop import OldTracer, TraceResult, grow_corpus
from .mutate import generate_edge_mutations, mutate_random
from .shape import generate_valid, infer_shape, load_hints
from .shrink import ShrinkResult, shrink_input

__all__ = [
    'OldTracer',
    'ShrinkResult',
    'TraceResult',
    'generate_edge_mutations',
    'generate_valid',
    'grow_corpus',
    'infer_shape',
    'load_hints',
    'mutate_random',
    'shrink_input',
]
