#!/usr/bin/env python3
"""Summarize Node.js NODE_V8_COVERAGE JSON into {lines_hit, lines_total, branches_hit, branches_total, uncovered}.

Usage:
  NODE_V8_COVERAGE=v8_cov node old_harness.ts run/checkpoints.json run/inputs.jsonl run/old.jsonl
  python3 coverage_v8.py v8_cov [--include PATH_OR_DIR ...]
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
import json
from pathlib import Path
import sys
from typing import Any
from urllib.parse import unquote, urlparse


def _url_to_path(url: str) -> Path | None:
    if not url.startswith('file://'):
        return None
    parsed = urlparse(url)
    return Path(unquote(parsed.path)).resolve()


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for idx, ch in enumerate(text):
        if ch == '\n':
            starts.append(idx + 1)
    return starts


def _offset_to_line(starts: list[int], offset: int) -> int:
    return bisect_right(starts, offset)


def _format_path(path: Path, base_dir: Path | None = None) -> str:
    resolved = path.resolve()
    root = (base_dir or Path.cwd()).resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return resolved.as_posix()


def summarize_v8_coverage(
    cov_dir: Path,
    includes: list[Path] | None = None,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    by_file: dict[Path, list[dict[str, Any]]] = {}
    for jf in sorted(cov_dir.glob('*.json')):
        data = json.loads(jf.read_text(encoding='utf-8'))
        for script in data.get('result', []):
            path = _url_to_path(str(script.get('url', '')))
            if path is None or not path.is_file():
                continue
            if includes:
                if not any(path == inc or inc in path.parents for inc in includes):
                    continue
            elif path.name == 'record.ts':
                continue
            by_file.setdefault(path, []).extend(script.get('functions', []))

    if includes and not by_file:
        raise ValueError(f'--include matched no files in {cov_dir}')

    lines_total = 0
    lines_hit = 0
    branches_total = 0
    branches_hit = 0
    uncovered: list[str] = []

    for fpath in sorted(by_file):
        text = fpath.read_text(encoding='utf-8')
        starts = _line_starts(text)
        file_lines = text.splitlines()
        line_count: dict[int, int] = {}

        for fn in by_file[fpath]:
            ranges = fn.get('ranges', [])
            if not ranges:
                continue
            # Sort widest range first so nested ranges override outer counts on their span.
            ordered = sorted(ranges, key=lambda r: (r['startOffset'], -r['endOffset']))
            for idx, r in enumerate(ordered):
                cnt = int(r.get('count', 0))
                if idx > 0 and fn.get('isBlockCoverage', True):
                    branches_total += 1
                    if cnt > 0:
                        branches_hit += 1
                s_line = _offset_to_line(starts, int(r['startOffset']))
                e_off = max(int(r['startOffset']), int(r['endOffset']) - 1)
                e_line = _offset_to_line(starts, e_off)
                for ln in range(s_line, min(e_line, len(file_lines)) + 1):
                    stripped = file_lines[ln - 1].strip()
                    if not stripped or stripped.startswith('//') or stripped in ('{', '}', '};', ');'):
                        continue
                    prev = line_count.get(ln)
                    if idx == 0:
                        line_count[ln] = max(prev or 0, cnt)
                    else:
                        line_count[ln] = cnt if prev is None else (min(prev, cnt) if cnt == 0 else max(prev, cnt))

        label = _format_path(fpath, base_dir)
        for ln in sorted(line_count):
            lines_total += 1
            if line_count[ln] > 0:
                lines_hit += 1
            else:
                uncovered.append(f'{label}:{ln}')

    return {
        'lines_hit': lines_hit,
        'lines_total': lines_total,
        'branches_hit': branches_hit,
        'branches_total': branches_total,
        'uncovered': uncovered,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Summarize NODE_V8_COVERAGE JSON into checkpoints coverage format.')
    parser.add_argument('cov_dir', help='Directory written by NODE_V8_COVERAGE')
    parser.add_argument('--include', action='append', default=[], metavar='PATH',
                        help='Source file or directory to include (repeatable)')
    parser.add_argument('--root', help='Base directory for relative uncovered paths (default: --include dir or cwd)')
    args = parser.parse_args(argv)
    cov_path = Path(args.cov_dir)
    if not cov_path.is_dir():
        print(f'coverage_v8.py: directory not found: {cov_path}', file=sys.stderr)
        return 2
    includes = [Path(p).resolve() for p in args.include] if args.include else None
    if args.root:
        base_dir: Path | None = Path(args.root).resolve()
    elif includes and len(includes) == 1 and includes[0].is_dir():
        base_dir = includes[0]
    else:
        base_dir = Path.cwd().resolve()
    try:
        summary = summarize_v8_coverage(cov_path, includes, base_dir=base_dir)
    except ValueError as exc:
        print(f'coverage_v8.py: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
