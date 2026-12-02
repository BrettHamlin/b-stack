#!/usr/bin/env python3
"""Run a whole regression sweep in one command, from a clean checkout of the PR head.

The old side is a clean detached worktree at the merge-base of HEAD and origin/<base>; the new side is this
checkout. For run/, directed/ and (unless the contract sets "isolation": "none") isolated/ it generates inputs,
stamps and captures the old side with verify.py --cmd, captures the new side, joins, fingerprints, and writes a
groups.json skeleton: one entry per key with no "intended" key, and every audited fingerprint warning with an empty
decision, so a person or agent decides both. When run/ has groups it writes one brief per group in briefs/; when any
folder has groups it writes WORKERS.md, which batches them by stage and field.

    python3 sweep.py --contract checkpoints.json --base main --work ../sweep-work --python-path src [--seed N]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EPILOG = """exit codes:
  0    no groups anywhere: the old and new sides agree on every input; record it.
  1    the sweep worked and found changes; decide every group and warning, then record.
  2    refused before creating anything (dirty tree, base not fetched, no sweep_samples, --work exists, ...), or a
       step failed, after removing the old-side worktree.
  130  interrupted, after the same cleanup.

The last line of output on exit 0 or 1 is a `gate record sweep` command for full-send's merge gate from tstack
(skills/full-send/scripts/gate). Check the hand-back by itself with: python3 <checkpoints>/audit.py --handback <work>
"""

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
MAX_VALUE_CHARS = 2000
# Brief file names: a key slug up to NAME_MAX characters; a longer one keeps NAME_KEEP characters plus a hash.
NAME_MAX = 80
NAME_KEEP = 69
# Warning types audit.py requires a decision for (fingerprint's SKILL.md, groups.json format).
AUDITED_WARNINGS = ('PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE')
# Every Python run ignores the caller's PYTHON* variables (-E: no PYTHONPATH can supply the code under test) and
# writes no bytecode into either checkout (-B). The capture templates carry the same flags, so the audit's and the
# gate's replays run the same way.
PY = [sys.executable, '-E', '-B']
PY_CMD = f'{shlex.quote(sys.executable)} -E -B'

# For each dotted target, with capture_py.py's path (its own folder first, then --path): the file of the module it
# imports from and the file its object is DEFINED in (a re-export can define it elsewhere). The result goes to a file,
# so whatever the imported code prints cannot garble it.
RESOLVE = r'''
import importlib, inspect, json, sys
out_path, here, python_path = sys.argv[1:4]
sys.path[0] = here
sys.path.insert(0, python_path)


def defined_in(obj):
    try:
        obj = inspect.unwrap(obj)
    except Exception:
        pass
    try:
        found = inspect.getsourcefile(obj)
        if found:
            return found
    except TypeError:
        pass
    code = getattr(obj, '__code__', None) or getattr(getattr(obj, '__func__', None), '__code__', None)
    if code is not None:
        return code.co_filename
    if inspect.isclass(obj):
        try:
            return inspect.getfile(obj)
        except TypeError:
            return None
    return None


result = {}
for target in sys.argv[4:]:
    parts = [p for p in target.split('.') if p]
    entry = {'module_file': None, 'defined': None, 'error': 'no such module'}
    for i in range(len(parts), 0, -1):
        mod_name = '.'.join(parts[:i])
        try:
            obj = importlib.import_module(mod_name)
        except ModuleNotFoundError as e:
            if e.name == mod_name or (e.name and mod_name.startswith(e.name + '.')):
                continue
            entry['error'] = f'import error: {type(e).__name__}: {e}'
            break
        except Exception as e:
            entry['error'] = f'import error: {type(e).__name__}: {e}'
            break
        entry['module_file'] = getattr(obj, '__file__', None)
        try:
            for attr in parts[i:]:
                obj = getattr(obj, attr)
        except AttributeError as e:
            entry['error'] = f'AttributeError: {e}'
            break
        entry['defined'], entry['error'] = defined_in(obj), None
        break
    result[target] = entry
with open(out_path, 'w', encoding='utf-8') as f:
    json.dump(result, f)
'''


class Refused(Exception):
    """Setup is wrong; nothing was created."""


class Failed(Exception):
    """A step of the sweep failed after the old-side worktree was created."""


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

    def old_python_path(self, old_root: Path) -> Path:
        return old_root / self.python_path.relative_to(self.root)


def tool_env() -> dict[str, str]:
    """The environment for every tool run: no stray CHECKPOINTS_* settings (a leftover CHECKPOINTS_PERTURB would
    plant a change), and no PYTHONPATH, PYTHONSTARTUP or PYTHONHOME (the runs also pass -E; old-side runs have the
    merge-base worktree as their working folder)."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith('CHECKPOINTS_') and k not in ('PYTHONPATH', 'PYTHONSTARTUP', 'PYTHONHOME')}
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, env=tool_env())


def in_repo(root: Path, raw: str) -> Path:
    p = Path(raw)
    return (p if p.is_absolute() else root / p).resolve()


def rel_to(path: Path, root: Path) -> str | None:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return None


def tracked_at_head(root: Path, path: Path) -> bool:
    rel = rel_to(path, root)
    return rel is not None and git('cat-file', '-t', f'HEAD:{rel}', cwd=root).stdout.strip() == 'blob'


def preflight(args: argparse.Namespace) -> Plan:
    """Check everything the sweep and the gate need before creating anything."""
    top = git('rev-parse', '--show-toplevel', cwd=Path.cwd())
    if top.returncode != 0:
        raise Refused('run sweep.py from inside a git checkout of the PR head')
    root = Path(top.stdout.strip()).resolve()
    work = Path(args.work).expanduser().resolve()
    if work.exists():
        raise Refused(f'--work {work} already exists; pick a folder that does not exist yet (it is left as it is)')
    if not work.parent.is_dir():
        raise Refused(f'the parent of --work ({work.parent}) does not exist')
    if rel_to(work, root) is not None:
        raise Refused(f'--work {work} is inside the checkout; put it outside. The old-side worktree goes next to it, '
                      'and the old side\'s capture refuses code from inside the checkout (--forbid-root), so neither '
                      'can live there')
    prefix = Path(sys.prefix).resolve()
    if rel_to(prefix, root) is not None:
        raise Refused(f'the Python running sweep.py ({prefix}) is a virtualenv inside the checkout; the old side must '
                      'not load it. Create the venv outside the checkout and rerun with its python.')
    if git('status', '--porcelain', cwd=root).stdout.strip():
        raise Refused('the working tree has uncommitted changes; commit first, so the sweep covers the head')
    if git('symbolic-ref', '-q', 'HEAD', cwd=root).returncode != 0:
        raise Refused('HEAD is detached; check out the PR branch, so the gate can record the sweep on it')
    ref = f'refs/remotes/origin/{args.base}'
    if git('rev-parse', '--verify', '--quiet', ref, cwd=root).returncode != 0:
        raise Refused(f'{ref} does not exist; fetch the base first (git fetch origin {args.base})')
    mb = git('merge-base', 'HEAD', ref, cwd=root)
    if mb.returncode != 0 or not mb.stdout.strip():
        raise Refused(f'cannot find a merge base of HEAD and {ref} (shallow clone or unrelated history)')
    old_commit = mb.stdout.strip()
    if old_commit == git('rev-parse', 'HEAD', cwd=root).stdout.strip():
        raise Refused(f'HEAD is the merge-base with {ref}: this branch has no commits to sweep')
    contract = in_repo(root, args.contract)
    try:
        data = json.loads(contract.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        raise Refused(f'cannot read the contract {args.contract}: {e}') from None
    if not isinstance(data, dict):
        raise Refused(f'the contract {args.contract} is not a JSON object')
    if not tracked_at_head(root, contract):
        raise Refused(f'the contract {args.contract} is not tracked at HEAD; commit it (git add -f if git ignores it)')
    samples_raw = data.get('sweep_samples')
    if not isinstance(samples_raw, str) or not samples_raw.strip():
        raise Refused(f'the contract {args.contract} names no "sweep_samples" (a tracked JSONL file of sample '
                      'inputs, relative to the repo root) to generate inputs from')
    samples = in_repo(root, samples_raw)
    if not samples.is_file():
        raise Refused(f'the contract\'s sweep_samples file {samples_raw} does not exist')
    if not tracked_at_head(root, samples):
        raise Refused(f'the contract\'s sweep_samples file {samples_raw} is not tracked at HEAD; commit it (git add -f if git ignores it)')
    probes: Path | None = None
    if 'sweep_probes' in data:
        probes_raw = data['sweep_probes']
        if not isinstance(probes_raw, str) or not probes_raw.strip():
            raise Refused('"sweep_probes" must name a tracked JSONL file of directed probe inputs')
        probes = in_repo(root, probes_raw)
        if not probes.is_file():
            raise Refused(f'the contract\'s sweep_probes file {probes_raw} does not exist')
        if not tracked_at_head(root, probes):
            raise Refused(f'the contract\'s sweep_probes file {probes_raw} is not tracked at HEAD; commit it (git add -f if git ignores it)')
    python_path = in_repo(root, args.python_path)
    pp_rel = rel_to(python_path, root)
    if pp_rel is None:
        raise Refused(f'--python-path {args.python_path} must be inside the checkout')
    if not python_path.is_dir():
        raise Refused(f'--python-path {args.python_path} is not a folder in the checkout')
    if pp_rel != '.' and git('cat-file', '-t', f'{old_commit}:{pp_rel}', cwd=root).stdout.strip() != 'tree':
        raise Refused(f'--python-path {args.python_path} does not exist at the merge-base ({old_commit[:12]}), so the '
                      'old side has no code to import there; sweep with a path both commits have')
    return Plan(root=root, contract=contract, contract_data=data, samples=samples, probes=probes,
                python_path=python_path, work=work, base=args.base, old_commit=old_commit, seed=args.seed)


def run_step(what: str, cmd: list[Any] | str, *, cwd: Path, stdout_to: Path | None = None) -> str:
    shell = isinstance(cmd, str)
    proc = subprocess.run(cmd if shell else [str(c) for c in cmd], cwd=cwd, shell=shell, capture_output=True,
                          text=True, env=tool_env())
    if proc.returncode != 0:
        detail = '\n'.join(x for x in (proc.stdout.strip(), proc.stderr.strip()) if x)
        raise Failed(f'{what} exited {proc.returncode}:\n{detail[-4000:]}')
    if stdout_to is not None:
        stdout_to.write_text(proc.stdout, encoding='utf-8')
    return proc.stdout


def fill(template: str, folder: Path, out: Path, name: str) -> str:
    """Substitute a capture template the way verify.py and the gate do."""
    return (template.replace('{contract}', shlex.quote(str(folder / 'checkpoints.json')))
            .replace('{inputs}', shlex.quote(str(folder / 'inputs.jsonl')))
            .replace('{out}', shlex.quote(str(out)))
            .replace('{folder}', name))


# The two capture commands. Both are templates with verify.py's placeholders ({contract} {inputs} {out}; the new
# side also {folder}), so --old-cmd and --new-cmd options for other languages can replace these two functions.
# Each carries its own run settings, so a replay from any shell runs the same way.
def old_cmd_template(plan: Plan, old_root: Path) -> str:
    # No `env -u CHECKPOINTS_PERTURB` here: verify.py plants its changes through that variable.
    # --forbid-root: the capture process itself catches accidental leakage of the head's code, so every replay
    # (verify, audit, gate) is guarded the same way.
    return (f'{PY_CMD} {shlex.quote(str(CAPTURE_PY))} {{contract}} {{inputs}} '
            f'--path {shlex.quote(str(plan.old_python_path(old_root)))} '
            f'--forbid-root {shlex.quote(str(plan.root))} -o {{out}}')


def new_cmd_template(plan: Plan) -> str:
    iso_old = shlex.quote(str(plan.work / 'isolated' / 'old.jsonl'))
    return (f'if test {{folder}} = isolated; then set -- --isolated-from {iso_old}; else set --; fi; '
            f'env -u CHECKPOINTS_PERTURB {PY_CMD} {shlex.quote(str(CAPTURE_PY))} {{contract}} {{inputs}} '
            f'--path {shlex.quote(str(plan.python_path))} -o {{out}} "$@"')


def check_targets(plan: Plan, checkout: Path, python_path: Path, side: str) -> None:
    """Fail unless the contract's entry and every checkpoint target import from, and are defined in, files inside
    checkout. A target whose defining file cannot be told is refused too."""
    targets = [plan.contract_data.get('entry')] + [cp.get('target') for cp in plan.contract_data.get('checkpoints', [])
                                                    if isinstance(cp, dict)]
    targets = list(dict.fromkeys(t for t in targets if isinstance(t, str) and t))
    with tempfile.TemporaryDirectory(prefix='sweep-resolve-') as td:
        out = Path(td) / 'targets.json'
        run_step(f'resolving the {side} side\'s targets', [*PY, '-c', RESOLVE, out, HERE, python_path, *targets],
                 cwd=checkout)
        found = json.loads(out.read_text(encoding='utf-8'))
    home = checkout.resolve()

    def inside(raw: str) -> bool:
        return rel_to((checkout / raw).resolve(), home) is not None

    for target in targets:
        info = found.get(target) or {}
        module_file = info.get('module_file')
        if module_file and not inside(module_file):
            raise Failed(f'{target} resolves outside the {side} checkout ({module_file}), so the {side} side would '
                         f'not run the code in {checkout}; check --python-path and the contract\'s targets')
        if info.get('error'):
            err = info['error']
            missing = err == 'no such module' or err.startswith('AttributeError:')
            hint = (f'. If {target} is new on this branch, land it in a separate PR to {plan.base}, '
                    f'run `git fetch origin {plan.base}`, and rebase first (the old side runs the merge-base with '
                    f'origin/{plan.base})') if (side == 'old' and missing) else ''
            raise Failed(f'the {side} side cannot import {target} from {python_path}: {err}{hint}')
        defined = info.get('defined')
        if not defined:
            raise Failed(f'cannot tell which file defines {target} on the {side} side, so the sweep cannot show it '
                         f'runs the code in {checkout}; point the contract at a plain function, method or class')
        if not inside(defined):
            raise Failed(f'{target} is defined outside the {side} checkout ({defined}), though it is imported from '
                         f'{module_file}, so the {side} side would not run the code in {checkout}; check for a '
                         're-export from an installed package')


def generate(plan: Plan, old_root: Path, folder: Path, count: int, seed: int, id_prefix: str | None) -> None:
    cmd = [*PY, GENERATE, folder / 'checkpoints.json', '--samples', plan.samples, '--tier', 'valid',
           '--path', plan.old_python_path(old_root), '--forbid-root', plan.root, '-n', str(count), '--seed', str(seed),
           '-o', folder / 'inputs.jsonl']
    if id_prefix:
        cmd += ['--id-prefix', id_prefix]
    run_step(f'generate.py for {folder.name}/', cmd, cwd=old_root)


def stamp_and_capture_old(plan: Plan, old_root: Path, folder: Path, template: str) -> None:
    contract, inputs = folder / 'checkpoints.json', folder / 'inputs.jsonl'
    # capture_py.py runs under verify.py --cmd with no earlier stamp, so no --path stamp comes first.
    run_step(f'verify.py --cmd for {folder.name}/', [*PY, VERIFY, contract, inputs, '--cmd', template], cwd=old_root)
    # Capture with the exact stamped command from cmd_cwd, as audit.py replays it.
    run_step(f'old-side capture for {folder.name}/', fill(template, folder, folder / 'old.jsonl', folder.name),
             cwd=old_root)


def join_and_fingerprint(folder: Path, split_stages: bool) -> dict[str, Any]:
    cmd = [*PY, JOIN, folder / 'old.jsonl', folder / 'new.jsonl', '--contract', folder / 'checkpoints.json',
           '--inputs', folder / 'inputs.jsonl', '-o', folder / 'sweep.jsonl']
    if split_stages:
        cmd.append('--split-stages')
    run_step(f'join.py for {folder.name}/', cmd, cwd=folder)
    run_step(f'fingerprint.py for {folder.name}/',
             [*PY, FINGERPRINT, '--json', '--provenance', folder / 'sweep.jsonl.meta.json', folder / 'sweep.jsonl'],
             cwd=folder, stdout_to=folder / 'fingerprint.json')
    return json.loads((folder / 'fingerprint.json').read_text(encoding='utf-8'))


def brief_name(key: str, used: set[str]) -> str:
    """A bounded, file-safe name for a group key: ' | ' becomes '__', '+' becomes 'plus', anything else outside
    [A-Za-z0-9._-] a '-'. Past NAME_MAX characters, or when it matches an earlier name ignoring case (`Rate` and
    `rate` are one file on a case-insensitive drive), it keeps NAME_KEEP plus 10 hex digits of the key's SHA-256.
    So `total | - | changed | +20` is `total__-__changed__plus20`. used holds the case-folded names so far."""
    name = re.sub(r'[^A-Za-z0-9._-]+', '-', key.replace(' | ', '__').replace('+', 'plus')).strip('-.') or 'group'
    if len(name) > NAME_MAX or name.casefold() in used:
        name = name[:NAME_KEEP].rstrip('-.') + '-' + hashlib.sha256(key.encode('utf-8')).hexdigest()[:10]
    base, n = name, 2
    while name.casefold() in used:
        name, n = f'{base}-{n}', n + 1
    used.add(name.casefold())
    return name


def short_json(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= MAX_VALUE_CHARS else text[:MAX_VALUE_CHARS] + f'... ({len(text)} chars)'


def key_parts(key: str) -> tuple[str, str, str, str]:
    parts = [p.strip() for p in key.split(' | ')]
    stage, field, kind, detail = (parts + ['', '', '', ''])[:4]
    return stage, field, kind, detail


def describe(group: dict[str, Any], joined: dict[str, Any], targets: dict[str, str]) -> dict[str, Any]:
    """The facts a per-bug brief holds, taken from this run's files."""
    stage_base, field, kind, detail = key_parts(group['key'])
    shortest = group.get('shortest_id')
    stage_name = (group.get('first_stage') or {}).get(shortest) or stage_base
    example = next((s for s in (joined.get(shortest) or {}).get('stages', []) if s.get('name') == stage_name), {})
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


def warning_keys(w: dict[str, Any]) -> list[str]:
    if isinstance(w.get('keys'), list):
        return sorted(str(k) for k in w['keys'])
    return [w['key']] if isinstance(w.get('key'), str) else []


def write_groups(plan: Plan, folder: Path, fp: dict[str, Any], briefs: Path | None) -> list[dict[str, Any]]:
    """Write the groups.json skeleton (and, for run/, one brief per key). Returns [{key, name, count}]."""
    targets = {cp.get('name'): cp.get('target') for cp in plan.contract_data.get('checkpoints', [])
               if isinstance(cp, dict)}
    joined: dict[str, Any] = {}
    for line in (folder / 'sweep.jsonl').read_text(encoding='utf-8').split('\n'):
        if line.strip():
            rec = json.loads(line)
            joined[rec.get('id')] = rec
    used: set[str] = set()
    entries, written = [], []
    for group in fp.get('groups', []):
        name = brief_name(group['key'], used)
        facts = describe(group, joined, targets)
        brief = one_line(facts)
        if briefs is not None:
            briefs.mkdir(exist_ok=True)
            (briefs / f'{name}.md').write_text(brief_text(group['key'], facts), encoding='utf-8')
            brief += f'; see briefs/{name}.md'
        entries.append({'name': name, 'keys': [group['key']], 'brief': brief})
        written.append({'key': group['key'], 'name': name, 'count': group.get('count', 0)})
    # Each audited warning needs a decision ("accept" or "reject") and a reason before the audit passes.
    warnings = [{'warning_type': w['type'], 'keys': warning_keys(w), 'message': w.get('message'), 'decision': None,
                 'reason': None}
                for w in fp.get('warnings', []) if isinstance(w, dict) and w.get('type') in AUDITED_WARNINGS]
    (folder / 'groups.json').write_text(json.dumps({'groups': entries, 'warnings': warnings}, indent=2) + '\n',
                                        encoding='utf-8')
    return written


def write_workers(path: Path, groups: list[dict[str, Any]], warnings: list[dict[str, Any]],
                  elsewhere: dict[str, int]) -> int:
    """WORKERS.md: run/'s briefs batched by stage and field, one worker per likely bug, plus a pointer to groups
    only other folders found (elsewhere: folder -> group count). Returns the worker count."""
    batches: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for g in groups:
        batches.setdefault(key_parts(g['key'])[:2], []).append(g)
    order = sorted(batches.items(), key=lambda kv: (-sum(g['count'] for g in kv[1]), kv[0]))
    lines = ['# Workers', '',
             'run/ groups batched by stage and field: keys that share both are probably one bug, so send one worker',
             '(one subagent or person) per batch with its briefs. Split a batch when a fix leaves some of its keys',
             'behind.', '']
    if warnings:
        lines += ['Decide these fingerprint warnings in run/groups.json first (they can merge or split batches):', '']
        lines += [f'- {w["warning_type"]}: {w.get("message") or ", ".join(w["keys"])}' for w in warnings]
        lines.append('')
    if not groups:
        lines += ['run/ has no groups, so there are no briefs. The changes show only in '
                  + ', '.join(f'{name}/ ({count} group(s))' for name, count in elsewhere.items() if count)
                  + ': read each group\'s "brief" in that folder\'s groups.json and give each likely bug a worker.', '']
    for n, ((stage, field), members) in enumerate(order, 1):
        lines += [f'## Worker {n}: stage `{stage}`, field `{field}`', '',
                  f'{sum(g["count"] for g in members)} inputs over {len(members)} key(s):', '']
        lines += [f'- `briefs/{g["name"]}.md`: `{g["key"]}` ({g["count"]} inputs)' for g in members]
        lines.append('')
    path.write_text('\n'.join(lines), encoding='utf-8')
    return len(order)


def sweep(plan: Plan, old_root: Path) -> tuple[dict[str, int], int, list[str]]:
    check_targets(plan, old_root, plan.old_python_path(old_root), 'old')
    check_targets(plan, plan.root, plan.python_path, 'new')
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
    fps: dict[str, dict[str, Any]] = {}
    for name in plan.folders:
        folder = work / name
        run_step(f'new-side capture for {name}/', fill(new_tpl, folder, folder / 'new.jsonl', name), cwd=plan.root)
        fps[name] = join_and_fingerprint(folder, split_stages=(name == 'isolated'))
    any_groups = any(fp.get('groups') for fp in fps.values())
    briefs = work / 'briefs'
    counts: dict[str, int] = {}
    workers = 0
    run_written: list[dict[str, Any]] = []
    for name in plan.folders:
        written = write_groups(plan, work / name, fps[name], briefs if name == 'run' else None)
        counts[name] = len(written)
        if name == 'run':
            run_written = written
    if any_groups:
        # Whenever anything changed, so the path printed at the end always exists.
        run_warnings = json.loads((work / 'run' / 'groups.json').read_text(encoding='utf-8'))['warnings']
        workers = write_workers(work / 'WORKERS.md', run_written, run_warnings,
                                {name: counts[name] for name in plan.folders if name != 'run'})
    notes = [f'{name}/: {w.get("message")}' for name in plan.folders for w in fps[name].get('warnings', [])
             if isinstance(w, dict) and w.get('type') not in AUDITED_WARNINGS]
    return counts, workers, notes


def cleanup(plan: Plan, old_root: Path) -> str | None:
    """Remove the old-side worktree and its registration; say what is left, or None."""
    git('worktree', 'remove', '--force', str(old_root), cwd=plan.root)
    shutil.rmtree(old_root, ignore_errors=True)
    git('worktree', 'prune', cwd=plan.root)
    listed = git('worktree', 'list', '--porcelain', cwd=plan.root).stdout
    left = [p for p, bad in ((str(old_root), old_root.exists()),
                             (f'worktree entry {old_root}', f'worktree {old_root}' in listed)) if bad]
    return ', '.join(left) if left else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0], epilog=EPILOG,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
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
    old_root = Path(tempfile.mkdtemp(prefix=f'{plan.work.name}-old-', dir=plan.work.parent)).resolve()
    try:
        added = git('worktree', 'add', '--detach', str(old_root), plan.old_commit, cwd=plan.root)
        if added.returncode != 0:
            raise Failed(f'cannot create the old-side worktree: {added.stderr.strip()}')
        counts, workers, notes = sweep(plan, old_root)
    except BaseException as e:  # every failure, Ctrl-C and exit included, removes the old-side worktree first
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # a second Ctrl-C must not stop the cleanup halfway
        left = cleanup(plan, old_root)
        if isinstance(e, KeyboardInterrupt):
            print('sweep.py: interrupted', file=sys.stderr)
        else:
            print(f'sweep.py: {e}' if isinstance(e, Failed) else f'sweep.py: {type(e).__name__}: {e}',
                  file=sys.stderr)
        state = (f'{plan.work} holds partial output' if plan.work.exists() else f'{plan.work} was not created')
        removed = (f'the old-side worktree could not be removed ({left}); remove it with: git worktree remove --force '
                   f'{shlex.quote(str(old_root))} && git worktree prune' if left else
                   'the old-side worktree was removed')
        again = ('rerun with a new --work folder (or delete this one first)' if plan.work.exists() else
                 'rerun with the same --work folder')
        print(f'sweep.py: stopped; {state} and {removed}. To sweep again: commit any fix, then {again}.',
              file=sys.stderr)
        if isinstance(e, SystemExit):
            raise
        return 130 if isinstance(e, KeyboardInterrupt) else 2

    for name in plan.folders:
        print(f'{name}/: {counts[name]} group(s)')
    if not plan.isolated:
        print('isolated/: left out, the contract sets "isolation": "none"')
    for note in notes:
        print(f'note: {note}')
    total = sum(counts.values())
    q_old, q_work = shlex.quote(str(old_root)), shlex.quote(str(plan.work))
    if total:
        print('exit 1: the sweep worked and found changes; decide every group and warning, then record.')
        if counts.get('run'):
            print(f'- one brief per run/ group in {plan.work / "briefs"}')
        print(f'- {plan.work / "WORKERS.md"} batches the groups for {workers} worker(s) (a worker is one subagent or '
              'person fixing one batch) and names the folders that have groups')
        print('- decide: in each folder\'s groups.json, mark every group "intended": true with a "reason", and give '
              'every warning a "decision" ("accept" or "reject") and a "reason"; the fingerprint skill\'s '
              '"groups.json format (AI-reads-the-groups output)" section says what an accept needs')
        print(f'- to sweep again after fixing code: commit the fix, remove the old worktree (git worktree remove '
              f'{q_old}), and sweep into a new --work folder')
    else:
        print('exit 0: no groups; the old and new sides agree on every input. Record it.')
    print(f'check the hand-back by itself: python3 {HERE / "audit.py"} --handback {q_work}')
    print("the last line records the sweep with full-send's merge gate from tstack (skills/full-send/scripts/gate); "
          'run it from this checkout; if the gate refuses, fix what it names and sweep again (commit, remove the old '
          'worktree, new --work folder)')
    print(f'old side: {old_root} (detached at {plan.old_commit[:12]}); keep it until the sweep is recorded, '
          f'then: git worktree remove {q_old}')
    gate = find_gate()
    if gate:
        print(f'gate is {gate}; run the line below as: {gate} record sweep ...')
    else:
        print("full-send's gate was not found (set TSTACK_GATE, or link tstack's skills into ~/.claude/skills, "
              '~/.codex/skills or ~/.agents/skills); run the line below with its path in place of gate')
    print(f'gate record sweep --dir {shlex.quote(str(plan.work))} --new-cmd {shlex.quote(new_cmd_template(plan))} '
          f'--base {shlex.quote(plan.base)}')
    return 1 if total else 0


def find_gate() -> Path | None:
    """full-send's gate script: $TSTACK_GATE, else the full-send skill linked under ~/.claude, ~/.codex or
    ~/.agents (the places the gate itself looks for the checkpoints audit)."""
    given = os.environ.get('TSTACK_GATE')
    candidates = [Path(given)] if given else [Path.home() / d / 'skills/full-send/scripts/gate'
                                              for d in ('.claude', '.codex', '.agents')]
    return next((c for c in candidates if c.is_file()), None)


if __name__ == '__main__':
    sys.exit(main())
