#!/usr/bin/env python3
"""Run a whole regression sweep in one command, from a clean checkout of the PR head.

The old side is a clean detached worktree at the merge-base of HEAD and origin/<base>; the new side is this
checkout. For run/, directed/ and (unless the contract sets "isolation": "none") isolated/ it generates inputs,
stamps and captures the old side with verify.py --cmd, captures the new side, joins, fingerprints, and writes a
groups.json skeleton (no "intended" key: a person or agent decides intent) plus one brief per run/ group.

    python3 sweep.py --contract checkpoints.json --base main --work ../sweep-work --python-path src [--seed N]

Exit 0: no groups anywhere. Exit 1: groups to explain or fix (see <work>/briefs/). Exit 2: refused before creating
anything (dirty tree, base not fetched, no sweep_samples, --work exists, ...) or a step failed. The last line of
standard output is the `gate record sweep` command that records the sweep.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CAPTURE_PY = HERE / 'capture_py.py'
VERIFY = HERE / 'verify.py'
JOIN = HERE / 'join.py'
GENERATE = HERE / 'generator' / 'generate.py'
FINGERPRINT = HERE.parent / 'fingerprint' / 'fingerprint.py'

RUN_COUNT = 200
PROBE_COUNT = 12
# Generated probes use a second seed derived from --seed, so they differ from run/'s inputs but repeat run to run.
PROBE_SEED_OFFSET = 7919
FOLDER_FILES = ('checkpoints.json', 'inputs.jsonl', 'old.jsonl', 'new.jsonl', 'sweep.jsonl', 'fingerprint.json',
                'groups.json')
MAX_VALUE_CHARS = 2000


class Refused(Exception):
    """Setup is wrong; nothing was created."""


class Failed(Exception):
    """A step of the sweep failed after the work folder was created."""


@dataclass
class Plan:
    root: Path
    contract: Path
    contract_data: dict[str, Any]
    samples: Path
    probes: Path | None
    python_path: Path
    work: Path
    base: str
    old_commit: str
    seed: int

    @property
    def isolated(self) -> bool:
        return self.contract_data.get('isolation') != 'none'

    @property
    def folders(self) -> tuple[str, ...]:
        return ('run', 'isolated', 'directed') if self.isolated else ('run', 'directed')


def tool_env() -> dict[str, str]:
    """The environment for every tool run: no stray CHECKPOINTS_* settings (a leftover CHECKPOINTS_PERTURB would
    plant a change), and no __pycache__ written into either checkout."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('CHECKPOINTS_')}
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, env=tool_env())


def in_repo(root: Path, raw: str) -> Path:
    p = Path(raw)
    return (p if p.is_absolute() else root / p).resolve()


def preflight(args: argparse.Namespace) -> Plan:
    """Check everything the sweep needs before creating anything."""
    top = git('rev-parse', '--show-toplevel', cwd=Path.cwd())
    if top.returncode != 0:
        raise Refused('run sweep.py from inside a git checkout of the PR head')
    root = Path(top.stdout.strip()).resolve()
    work = Path(args.work).expanduser().resolve()
    if work.exists():
        raise Refused(f'--work {work} already exists; pick a folder that does not exist yet (it is left as it is)')
    if not work.parent.is_dir():
        raise Refused(f'the parent of --work ({work.parent}) does not exist')
    if git('status', '--porcelain', cwd=root).stdout.strip():
        raise Refused('the working tree has uncommitted changes; commit first, so the sweep covers the head')
    ref = f'refs/remotes/origin/{args.base}'
    if git('rev-parse', '--verify', '--quiet', ref, cwd=root).returncode != 0:
        raise Refused(f'{ref} does not exist; fetch the base first (git fetch origin {args.base})')
    mb = git('merge-base', 'HEAD', ref, cwd=root)
    if mb.returncode != 0 or not mb.stdout.strip():
        raise Refused(f'cannot find a merge base of HEAD and {ref} (shallow clone or unrelated history)')
    contract = in_repo(root, args.contract)
    try:
        data = json.loads(contract.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        raise Refused(f'cannot read the contract {args.contract}: {e}') from None
    if not isinstance(data, dict):
        raise Refused(f'the contract {args.contract} is not a JSON object')
    samples_raw = data.get('sweep_samples')
    if not isinstance(samples_raw, str) or not samples_raw.strip():
        raise Refused(f'the contract {args.contract} names no "sweep_samples" (a tracked JSONL file of sample '
                      'inputs, relative to the repo root) to generate inputs from')
    samples = in_repo(root, samples_raw)
    if not samples.is_file():
        raise Refused(f'the contract\'s sweep_samples file {samples_raw} does not exist')
    probes: Path | None = None
    if 'sweep_probes' in data:
        probes_raw = data['sweep_probes']
        if not isinstance(probes_raw, str) or not probes_raw.strip():
            raise Refused('"sweep_probes" must name a tracked JSONL file of directed probe inputs')
        probes = in_repo(root, probes_raw)
        if not probes.is_file():
            raise Refused(f'the contract\'s sweep_probes file {probes_raw} does not exist')
    python_path = in_repo(root, args.python_path)
    if not python_path.is_dir():
        raise Refused(f'--python-path {args.python_path} is not a folder in the checkout')
    try:
        python_path.relative_to(root)
    except ValueError:
        raise Refused(f'--python-path {args.python_path} must be inside the checkout') from None
    return Plan(root=root, contract=contract, contract_data=data, samples=samples, probes=probes,
                python_path=python_path, work=work, base=args.base, old_commit=mb.stdout.strip(), seed=args.seed)


def run_step(what: str, cmd: list[str] | str, *, cwd: Path, ok_codes: tuple[int, ...] = (0,),
             stdout_to: Path | None = None) -> subprocess.CompletedProcess:
    shell = isinstance(cmd, str)
    proc = subprocess.run(cmd if shell else [str(c) for c in cmd], cwd=cwd, shell=shell, capture_output=True,
                          text=True, env=tool_env())
    if proc.returncode not in ok_codes:
        detail = '\n'.join(x for x in (proc.stdout.strip(), proc.stderr.strip()) if x)
        raise Failed(f'{what} exited {proc.returncode}:\n{detail[-4000:]}')
    if stdout_to is not None:
        stdout_to.write_text(proc.stdout, encoding='utf-8')
    return proc


def fill(template: str, folder: Path, out: Path, name: str) -> str:
    """Substitute a capture template the way verify.py and the gate do."""
    return (template.replace('{contract}', shlex.quote(str(folder / 'checkpoints.json')))
            .replace('{inputs}', shlex.quote(str(folder / 'inputs.jsonl')))
            .replace('{out}', shlex.quote(str(out)))
            .replace('{folder}', name))


# The two capture commands. Both are templates with verify.py's placeholders ({contract} {inputs} {out}; the new
# side also {folder}), so --old-cmd and --new-cmd options for other languages can replace these two functions.
def old_cmd_template(plan: Plan, old_root: Path) -> str:
    old_pp = old_root / plan.python_path.relative_to(plan.root)
    return (f'{shlex.quote(sys.executable)} {shlex.quote(str(CAPTURE_PY))} {{contract}} {{inputs}} '
            f'--path {shlex.quote(str(old_pp))} -o {{out}}')


def new_cmd_template(plan: Plan) -> str:
    iso_old = shlex.quote(str(plan.work / 'isolated' / 'old.jsonl'))
    return (f'if test {{folder}} = isolated; then set -- --isolated-from {iso_old}; else set --; fi; '
            f'{shlex.quote(sys.executable)} {shlex.quote(str(CAPTURE_PY))} {{contract}} {{inputs}} '
            f'--path {shlex.quote(str(plan.python_path))} -o {{out}} "$@"')


def generate(plan: Plan, old_root: Path, folder: Path, count: int, seed: int, id_prefix: str | None) -> None:
    old_pp = old_root / plan.python_path.relative_to(plan.root)
    cmd = [sys.executable, GENERATE, folder / 'checkpoints.json', '--samples', plan.samples, '--tier', 'valid',
           '--path', old_pp, '-n', str(count), '--seed', str(seed), '-o', folder / 'inputs.jsonl']
    if id_prefix:
        cmd += ['--id-prefix', id_prefix]
    run_step(f'generate.py for {folder.name}/', cmd, cwd=old_root)


def stamp_and_capture_old(plan: Plan, old_root: Path, folder: Path, template: str) -> None:
    old_pp = old_root / plan.python_path.relative_to(plan.root)
    contract, inputs = folder / 'checkpoints.json', folder / 'inputs.jsonl'
    # Bootstrap: main's capture_py.py refuses to capture without a passing stamp, and verify.py --cmd runs it, so
    # stamp once with --path first. Once capture_py.py no longer needs a stamp under --cmd (PR #52), this step is
    # unnecessary but harmless: the --cmd stamp below replaces it.
    run_step(f'verify.py --path (bootstrap) for {folder.name}/',
             [sys.executable, VERIFY, contract, inputs, '--path', old_pp], cwd=old_root)
    run_step(f'verify.py --cmd for {folder.name}/', [sys.executable, VERIFY, contract, inputs, '--cmd', template],
             cwd=old_root)
    # Capture with the exact stamped command from cmd_cwd, as audit.py replays it.
    run_step(f'old-side capture for {folder.name}/', fill(template, folder, folder / 'old.jsonl', folder.name),
             cwd=old_root)


def join_and_fingerprint(folder: Path, split_stages: bool) -> dict[str, Any]:
    cmd = [sys.executable, JOIN, folder / 'old.jsonl', folder / 'new.jsonl', '--contract', folder / 'checkpoints.json',
           '--inputs', folder / 'inputs.jsonl', '-o', folder / 'sweep.jsonl']
    if split_stages:
        cmd.append('--split-stages')
    run_step(f'join.py for {folder.name}/', cmd, cwd=folder)
    run_step(f'fingerprint.py for {folder.name}/',
             [sys.executable, FINGERPRINT, '--json', '--provenance', folder / 'sweep.jsonl.meta.json',
              folder / 'sweep.jsonl'], cwd=folder, stdout_to=folder / 'fingerprint.json')
    return json.loads((folder / 'fingerprint.json').read_text(encoding='utf-8'))


def slug(text: str) -> str:
    """A file-safe name for a group key: `total | - | changed | +20` becomes `total__-__changed__plus20`."""
    text = text.replace(' | ', '__').replace('+', 'plus')
    return re.sub(r'[^A-Za-z0-9._-]+', '-', text).strip('-.') or 'group'


def short_json(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= MAX_VALUE_CHARS else text[:MAX_VALUE_CHARS] + f'... ({len(text)} chars)'


def describe(group: dict[str, Any], folder: Path, targets: dict[str, str]) -> dict[str, Any]:
    """The facts a per-bug brief holds, taken from this run's files."""
    parts = [p.strip() for p in group['key'].split(' | ')]
    stage_base, field, kind, detail = (parts + ['', '', '', ''])[:4]
    shortest = group.get('shortest_id')
    stage_name = (group.get('first_stage') or {}).get(shortest) or stage_base
    example: dict[str, Any] = {}
    for line in (folder / 'sweep.jsonl').read_text(encoding='utf-8').split('\n'):
        if line.strip():
            rec = json.loads(line)
            if rec.get('id') == shortest:
                example = next((s for s in rec.get('stages', []) if s.get('name') == stage_name), {})
                break
    return {'stage': stage_base, 'stage_name': stage_name, 'field': field, 'kind': kind, 'detail': detail,
            'target': targets.get(stage_base) or targets.get(stage_name.split('#')[0]), 'shortest': shortest,
            'old': example.get('expected'), 'new': example.get('actual'), 'error': example.get('error'),
            'count': group.get('count'), 'ids': group.get('ids', []), 'tags': group.get('tags', [])}


def one_line(facts: dict[str, Any]) -> str:
    err = f', new error {facts["error"]}' if facts['error'] else ''
    return (f'{facts["count"]} inputs first differ at stage {facts["stage"]}, field {facts["field"]} '
            f'({facts["kind"]} {facts["detail"]}); shortest {facts["shortest"]}: old {short_json(facts["old"])}, '
            f'new {short_json(facts["new"])}{err}')


def brief_text(key: str, facts: dict[str, Any]) -> str:
    tags = ', '.join(f'{t["tag"]} ({t["fail_rate"]:.0%} of failures, {t["pass_rate"]:.0%} of passes)'
                     for t in facts['tags']) or 'none over-represented'
    lines = [
        f'# {key}',
        '',
        'A group of inputs whose output changed between the base (old side) and the PR head (new side) in run/.',
        'Decide whether the change is intended. If it is, mark the group in run/groups.json with "intended": true and',
        'a "reason". If not, it is a regression: say what differs, not how to fix it.',
        '',
        f'- Stage: `{facts["stage"]}`' + (f' (first failing call `{facts["stage_name"]}`)'
                                          if facts['stage_name'] != facts['stage'] else ''),
        f'- Old-code target: `{facts["target"]}`' if facts['target'] else '- Old-code target: not in the contract',
        f'- Field: `{facts["field"]}`',
        f'- Kind: `{facts["kind"]}`',
        f'- Detail: `{facts["detail"]}`',
        f'- Inputs: {facts["count"]}',
        f'- Over-represented tags: {tags}',
        f'- Shortest example: `{facts["shortest"]}`',
        f'  - Old: `{short_json(facts["old"])}`',
        f'  - New: `{short_json(facts["new"])}`',
    ]
    if facts['error']:
        lines.append(f'  - New error: `{facts["error"]}`')
    lines += ['', '## Member ids', '', ', '.join(facts['ids']), '']
    return '\n'.join(lines)


def write_groups(plan: Plan, folder: Path, fp: dict[str, Any], briefs: Path | None) -> int:
    """Write the groups.json skeleton (and, for run/, one brief per group). Returns the number of groups."""
    targets = {cp.get('name'): cp.get('target') for cp in plan.contract_data.get('checkpoints', [])
               if isinstance(cp, dict)}
    used: set[str] = set()
    entries = []
    for group in fp.get('groups', []):
        name = slug(group['key'])
        n = 2
        while name in used:
            name, n = f'{slug(group["key"])}-{n}', n + 1
        used.add(name)
        facts = describe(group, folder, targets)
        brief = one_line(facts)
        if briefs is not None:
            briefs.mkdir(exist_ok=True)
            (briefs / f'{name}.md').write_text(brief_text(group['key'], facts), encoding='utf-8')
            brief += f'; see briefs/{name}.md'
        entries.append({'name': name, 'keys': [group['key']], 'brief': brief})
    (folder / 'groups.json').write_text(json.dumps({'groups': entries, 'warnings': []}, indent=2) + '\n',
                                        encoding='utf-8')
    return len(entries)


def sweep(plan: Plan, old_root: Path) -> dict[str, int]:
    work = plan.work
    work.mkdir()
    for name in ('run', 'directed'):
        (work / name).mkdir()
        shutil.copyfile(plan.contract, work / name / 'checkpoints.json')
    run_dir, directed = work / 'run', work / 'directed'

    generate(plan, old_root, run_dir, RUN_COUNT, plan.seed, None)
    if plan.probes is not None:
        shutil.copyfile(plan.probes, directed / 'inputs.jsonl')
    else:
        generate(plan, old_root, directed, PROBE_COUNT, plan.seed + PROBE_SEED_OFFSET, 'probe-')

    old_tpl = old_cmd_template(plan, old_root)
    for folder in (run_dir, directed):
        stamp_and_capture_old(plan, old_root, folder, old_tpl)

    if plan.isolated:
        # Section 4 of SKILL.md: isolated/ reuses run/'s contract, stamp, inputs and old capture.
        iso = work / 'isolated'
        iso.mkdir()
        for name in ('checkpoints.json', 'checkpoints.json.verified.json', 'inputs.jsonl', 'inputs.jsonl.meta.json',
                     'old.jsonl', 'old.jsonl.meta.json'):
            if (run_dir / name).is_file():
                shutil.copyfile(run_dir / name, iso / name)

    new_tpl = new_cmd_template(plan)
    counts: dict[str, int] = {}
    briefs = work / 'briefs'
    fps: dict[str, dict[str, Any]] = {}
    for name in plan.folders:
        folder = work / name
        run_step(f'new-side capture for {name}/', fill(new_tpl, folder, folder / 'new.jsonl', name), cwd=plan.root)
        fps[name] = join_and_fingerprint(folder, split_stages=(name == 'isolated'))
    any_groups = any(fp.get('groups') for fp in fps.values())
    for name in plan.folders:
        counts[name] = write_groups(plan, work / name, fps[name], briefs if any_groups and name == 'run' else None)
    if any_groups:
        briefs.mkdir(exist_ok=True)
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--contract', required=True, help='Tracked checkpoints.json, relative to the repo root')
    parser.add_argument('--base', required=True, help='The branch the PR merges into (old side: its merge-base)')
    parser.add_argument('--work', required=True, help='Work folder to create; must not exist yet')
    parser.add_argument('--python-path', required=True,
                        help='Folder, relative to the repo root, put on the Python path when capturing either side')
    parser.add_argument('--seed', type=int, default=1, help='Input generator seed (default: 1)')
    args = parser.parse_args(argv)

    try:
        plan = preflight(args)
    except Refused as e:
        print(f'sweep.py: refused: {e}', file=sys.stderr)
        return 2

    # The old side: a clean detached worktree at the merge-base, next to --work (same drive) and outside it.
    old_root = Path(tempfile.mkdtemp(prefix=f'{plan.work.name}-old-', dir=plan.work.parent))
    added = git('worktree', 'add', '--detach', str(old_root), plan.old_commit, cwd=plan.root)
    if added.returncode != 0:
        shutil.rmtree(old_root, ignore_errors=True)
        print(f'sweep.py: cannot create the old-side worktree: {added.stderr.strip()}', file=sys.stderr)
        return 2
    try:
        counts = sweep(plan, old_root)
    except Failed as e:
        git('worktree', 'remove', '--force', str(old_root), cwd=plan.root)
        shutil.rmtree(old_root, ignore_errors=True)
        print(f'sweep.py: {e}', file=sys.stderr)
        print(f'sweep.py: stopped; {plan.work} holds what was done so far, and the old-side worktree was removed',
              file=sys.stderr)
        return 2

    for name in plan.folders:
        print(f'{name}/: {counts[name]} group(s)')
    if not plan.isolated:
        print('isolated/: left out, the contract sets "isolation": "none"')
    total = sum(counts.values())
    if total:
        print(f'{total} group(s) to explain or fix: one brief per run/ group in {plan.work / "briefs"}; mark each '
              'intended group in groups.json with "intended": true and a "reason", or fix the regression')
    else:
        print('no groups: the old and new sides agree on every input')
    print(f'old side: {old_root} (detached at {plan.old_commit[:12]}); keep it until the sweep is recorded, '
          f'then: git worktree remove {shlex.quote(str(old_root))}')
    print(f'gate record sweep --dir {shlex.quote(str(plan.work))} --new-cmd {shlex.quote(new_cmd_template(plan))} '
          f'--base {shlex.quote(plan.base)}')
    return 1 if total else 0


if __name__ == '__main__':
    sys.exit(main())
