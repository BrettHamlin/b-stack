"""Shared, language-agnostic input generator and shrinker for differential verification.

Components:
  - shape: infer JSON input shape from samples (+ optional per-project hints) and generate valid inputs
  - mutate: two-tier type-aware edge mutations (valid vs malformed) with boundary controls
  - coverage_loop: old-side Python sys.settrace or external --coverage-cmd tracing, AST constant
    dictionary, coverage-guided corpus growth, and automatic branch tagging
  - shrink: fingerprint-key-preserving delta-debugging shrinker
  - generate: CLI tying shape inference, coverage growth, edge mutation, tagging, and shrink together
"""
from __future__ import annotations

from .coverage_loop import CommandCoverageAdapter, OldTracer, TraceResult, grow_corpus
from .mutate import generate_boundary_mutations, generate_edge_mutations, mutate_random
from .shape import generate_valid, infer_shape, load_hints
from .shrink import ShrinkResult, shrink_input

__all__ = [
    'CommandCoverageAdapter',
    'OldTracer',
    'ShrinkResult',
    'TraceResult',
    'generate_boundary_mutations',
    'generate_edge_mutations',
    'generate_valid',
    'grow_corpus',
    'infer_shape',
    'load_hints',
    'mutate_random',
    'shrink_input',
]
