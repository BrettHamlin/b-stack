#!/usr/bin/env python3
"""Summarize a JaCoCo XML report into {lines_hit, lines_total, branches_hit, branches_total, uncovered}.

Usage:
  python3 coverage_jacoco.py cov.xml
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any
import xml.etree.ElementTree as ET


def summarize_jacoco_xml(xml_path: Path) -> dict[str, Any]:
    tree = ET.parse(xml_path)
    root = tree.getroot()

    lines_hit = 0
    lines_total = 0
    branches_hit = 0
    branches_total = 0
    uncovered: list[str] = []

    for pkg in root.iter('package'):
        pkg_name = (pkg.get('name') or '').strip('/')
        for sf in pkg.findall('sourcefile'):
            sf_name = sf.get('name') or ''
            label = f'{pkg_name}/{sf_name}' if pkg_name else sf_name
            for counter in sf.findall('counter'):
                ctype = counter.get('type')
                missed = int(counter.get('missed', '0'))
                covered = int(counter.get('covered', '0'))
                if ctype == 'LINE':
                    lines_hit += covered
                    lines_total += missed + covered
                elif ctype == 'BRANCH':
                    branches_hit += covered
                    branches_total += missed + covered
            for line in sf.findall('line'):
                nr = line.get('nr')
                mi = int(line.get('mi', '0'))
                mb = int(line.get('mb', '0'))
                if nr and (mi > 0 or mb > 0):
                    uncovered.append(f'{label}:{nr}')

    def _unc_key(item: str) -> tuple[str, int]:
        path_part, line_part = item.rsplit(':', 1)
        return (path_part, int(line_part))

    return {
        'lines_hit': lines_hit,
        'lines_total': lines_total,
        'branches_hit': branches_hit,
        'branches_total': branches_total,
        'uncovered': sorted(uncovered, key=_unc_key),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Summarize JaCoCo XML into checkpoints coverage format.')
    parser.add_argument('xml_path', help='Path to JaCoCo XML report (e.g. cov.xml)')
    args = parser.parse_args(argv)
    p = Path(args.xml_path)
    if not p.is_file():
        print(f'coverage_jacoco.py: file not found: {p}', file=sys.stderr)
        return 2
    try:
        summary = summarize_jacoco_xml(p)
    except ET.ParseError as exc:
        print(f'coverage_jacoco.py: invalid XML in {p}: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
