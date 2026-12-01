"""Tests for the starter's Python helpers that rule cases can't reach (they run outside check.py's gates).

Covers every starter: the iOS one's check record and simulator lock, the Rust one's tool and toolchain setup (and the
inherited settings it drops), new-feature command and CI workflow, the TypeScript one's tool setup (Node.js, pnpm and
where installed packages go), and the Android one's tool setup (JDK, Gradle, the SDK's pinned revisions) and emulator
lock. Also the skills' tools: art-eval's pick page builder, its answer export and its planted-flaw ranking.

Usage: python3 scripts/test_starter_scripts.py
"""
from pathlib import Path
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / 'starters/ios/template'
RUST_TEMPLATE = ROOT / 'starters/rust/template'
TS_TEMPLATE = ROOT / 'starters/typescript/template'
ANDROID_TEMPLATE = ROOT / 'starters/android/template'
sys.path.insert(0, str(TEMPLATE / 'scripts'))
import handback  # noqa: E402
import paths  # noqa: E402
import simulator  # noqa: E402
import tools  # noqa: E402
ART_EVAL = ROOT / 'skills/art-eval'
sys.path.insert(0, str(ART_EVAL / 'picks'))
sys.path.insert(0, str(ART_EVAL / 'flaws'))
import build as pick_build  # noqa: E402
import export as pick_export  # noqa: E402
import rank as flaw_rank  # noqa: E402
TEST_INTEGRITY = ROOT / 'skills/test-integrity/scan.py'
FINGERPRINT = ROOT / 'skills/fingerprint/fingerprint.py'
CHECKPOINTS = ROOT / 'skills/checkpoints'
ANSWER_KEY = ROOT / 'skills/answer-key/keytool.py'

ENV = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
       'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}


class HandbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / 'scripts').mkdir()
        shutil.copy2(TEMPLATE / 'scripts/handback.py', self.root / 'scripts/handback.py')
        shutil.copytree(TEMPLATE / '.githooks', self.root / '.githooks')
        shutil.copy2(TEMPLATE / '.gitignore', self.root / '.gitignore')
        (self.root / 'App.swift').write_text('let a = 1\n')
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'core.hooksPath', '.githooks')
        self.git('add', '-A')
        self.git('commit', '-qm', 'start')
        handback.start(self.root, {'session_id': 's'})  # Claude Code's SessionStart hook

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(['git', *args], cwd=cwd or self.root, env=ENV, check=True, capture_output=True,
                              text=True).stdout

    def edit(self, text: str, name: str = 'App.swift', root: Path | None = None) -> None:
        ((root or self.root) / name).write_text(text)

    def record(self, gates: list[str], failed: list[str], root: Path | None = None) -> None:
        """A check.py run on the files as they are now."""
        root = root or self.root
        handback.record_check(root, gates, failed, handback.snapshot(root))

    def check(self, root: Path | None = None) -> None:
        self.record(handback.GATES, [], root)

    def stop(self, **hook_input: str) -> str:
        entries = handback.stop(self.root, {'session_id': 's', **hook_input})
        return {e['checkout']: e['status'] for e in entries}[str(self.root.resolve())]

    def audit(self, rev: str = 'HEAD') -> str:
        return subprocess.run([sys.executable, str(self.root / 'scripts/handback.py'), 'audit', rev],
                              cwd=self.root, capture_output=True, text=True).stdout

    def feature_branch(self) -> None:
        self.git('checkout', '-qb', 'feature')
        self.edit('let a = 2\n')
        self.check()
        self.git('commit', '-qam', 'Change a')
        self.git('checkout', '-q', 'main')

    def squash_merge(self) -> None:
        """Like GitHub's squash merge: one new commit with the branch's changes, no local hooks, no trailers."""
        self.git('merge', '--squash', '-q', 'feature')
        self.git('commit', '-q', '--no-verify', '-m', 'Change a (#1)')

    def test_clean_repo_without_edits_is_unchanged(self) -> None:
        self.assertEqual(self.stop(), 'unchanged')

    def test_edit_without_a_check_is_unchecked(self) -> None:
        self.edit('let a = 2\n')
        self.assertEqual(self.stop(), 'unchecked')

    def test_full_passing_check_on_the_same_files_is_checked(self) -> None:
        self.edit('let a = 2\n')
        self.check()
        self.assertEqual(self.stop(), 'checked')

    def test_skipped_or_failed_gate_is_partial(self) -> None:
        self.edit('let a = 2\n')
        self.record(['compiler', 'swiftlint'], [])
        self.assertEqual(self.stop(), 'partial')
        self.edit('let a = 3\n')
        self.record(handback.GATES, ['verify'])
        self.assertEqual(self.stop(), 'partial')

    def test_edit_after_the_check_is_unchecked(self) -> None:
        self.check()
        self.edit('let a = 2\n')
        self.assertEqual(self.stop(), 'unchecked')

    def test_new_untracked_file_counts_as_an_edit(self) -> None:
        self.check()
        (self.root / 'New.swift').write_text('let b = 1\n')
        self.assertEqual(self.stop(), 'unchecked')

    def test_no_new_edits_since_last_handback_is_unchanged(self) -> None:
        self.edit('let a = 2\n')
        self.assertEqual(self.stop(), 'unchecked')
        self.assertEqual(self.stop(), 'unchanged')

    def test_build_output_is_not_an_edit(self) -> None:
        self.check()
        (self.root / '.build').mkdir()
        (self.root / '.build' / 'log.txt').write_text('x')
        self.assertEqual(handback.verdict(self.root, handback.files_tree(self.root))[0], 'checked')

    def test_summary_leaves_out_unchanged(self) -> None:
        self.stop()
        self.edit('let a = 2\n')
        self.stop()
        self.check()
        self.edit('let a = 3\n')
        self.check()
        self.stop()
        self.assertEqual(handback.summary(self.root),
                         'hand-backs: 2  checked: 1  partial: 0  unchecked: 1  unchecked rate: 50%')
        lines = (handback.state_dir(self.root) / 'handbacks.jsonl').read_text().splitlines()
        self.assertEqual([json.loads(line)['status'] for line in lines], ['start', 'unchanged', 'unchecked', 'checked'])

    def test_commit_hook_stamps_unchecked_commit(self) -> None:
        self.edit('let a = 2\n')
        self.git('commit', '-qam', 'Change a')
        self.assertIn('Checked: unchecked', self.git('log', '-1', '--format=%B'))

    def test_commit_hook_stamps_checked_commit_and_keeps_other_trailers(self) -> None:
        self.edit('let a = 2\n')
        self.check()
        self.git('commit', '-qam', 'Change a\n\nBody.\n\nCo-Authored-By: x <x@example.invalid>')
        trailers = self.git('log', '-1', '--format=%(trailers)')
        self.assertIn('Checked: checked', trailers)
        self.assertIn('Co-Authored-By: x', trailers)

    def test_commit_hook_stamps_the_staged_files_not_the_working_ones(self) -> None:
        self.edit('let a = 2\n')
        self.edit('let b = 1\n', 'Scratch.swift')  # work the commit leaves out
        self.check()
        self.git('commit', '-qm', 'Change a', 'App.swift')
        self.assertIn('Checked: unchecked', self.git('log', '-1', '--format=%B'))  # the check also had Scratch.swift

    def test_amend_replaces_the_trailer(self) -> None:
        self.edit('let a = 2\n')
        self.check()
        self.git('commit', '-qam', 'Change a')
        self.edit('let a = 3\n')
        self.git('commit', '-qa', '--amend', '--no-edit')
        message = self.git('log', '-1', '--format=%B')
        self.assertIn('Checked: unchecked', message)
        self.assertNotIn('Checked: checked', message)

    def test_commit_before_the_first_hand_back_is_still_a_hand_back(self) -> None:
        self.edit('let a = 2\n')
        self.git('commit', '-qam', 'Change a')  # the checkout is clean again at the Stop
        self.assertEqual(self.stop(), 'unchecked')

    def test_a_session_started_meanwhile_does_not_hide_a_hand_back(self) -> None:
        self.edit('let a = 2\n')
        self.git('commit', '-qam', 'Change a')
        handback.start(self.root, {'session_id': 'other'})  # a parallel session starts on the edited files
        self.assertEqual(self.stop(), 'unchecked')

    def test_files_changed_while_check_py_ran_are_not_recorded(self) -> None:
        before = handback.snapshot(self.root)
        self.edit('let a = 2\n')  # an edit while the gates run: earlier gates never saw it
        handback.record_check(self.root, handback.GATES, [], before)
        self.assertEqual(self.stop(), 'unchecked')
        self.git('commit', '-qam', 'Change a')
        self.assertRegex(self.audit(), r'^[0-9a-f]{9} unchecked ')

    # The audit trail follows the code (F6, F8 in the hexfleet trial).

    def test_squash_merge_of_a_checked_branch_audits_checked(self) -> None:
        self.feature_branch()
        self.squash_merge()
        self.assertNotIn('Checked:', self.git('log', '-1', '--format=%B'))
        self.assertRegex(self.audit(), r'^[0-9a-f]{9} checked ')

    def test_check_after_the_commit_audits_checked(self) -> None:
        self.edit('let a = 2\n')
        self.git('commit', '-qam', 'Change a')
        self.check()
        self.assertRegex(self.audit(), r'^[0-9a-f]{9} checked ')

    def test_edit_after_the_check_then_commit_audits_unchecked(self) -> None:
        self.check()
        self.edit('let a = 2\n')
        self.git('commit', '-qam', 'Change a')
        self.assertRegex(self.audit(), r'^[0-9a-f]{9} unchecked .*differs in 1 file\(s\): App\.swift')

    def test_squash_merge_after_main_moved_audits_unchecked_and_says_why(self) -> None:
        self.feature_branch()
        self.edit('let c = 1\n', 'Other.swift')
        self.git('add', 'Other.swift')
        self.git('commit', '-qm', 'Meanwhile on main')
        self.squash_merge()
        self.assertRegex(self.audit(), r'^[0-9a-f]{9} unchecked .*Other\.swift.*main moved after it')
        self.assertRegex(self.audit('HEAD~1'), r'^[0-9a-f]{9} unchecked ')
        self.assertRegex(self.audit('feature'), r'^[0-9a-f]{9} checked ')

    def test_audit_of_an_unknown_commit_fails(self) -> None:
        proc = subprocess.run([sys.executable, str(self.root / 'scripts/handback.py'), 'audit', 'nope'],
                              cwd=self.root, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)

    # Where hand-backs are logged (F7 in the hexfleet trial).

    def test_log_survives_check_py_linking_build_into_the_cache(self) -> None:
        (self.root / '.build').mkdir()  # a real .build, as left by anything that ran before check.py
        self.edit('let a = 2\n')
        self.stop()
        cache = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, cache)
        with mock.patch.dict(os.environ, {'BSTACK_CACHE_DIR': str(cache)}):
            paths.link_build_dirs(self.root)  # what check.py does first
        self.assertTrue((self.root / '.build').is_symlink())
        self.assertEqual(handback.summary(self.root),
                         'hand-backs: 1  checked: 0  partial: 0  unchecked: 1  unchecked rate: 100%')

    def test_hand_back_from_a_sibling_worktree_named_in_the_transcript_is_logged(self) -> None:
        sibling = self.root.parent / (self.root.name + '-feature')
        self.addCleanup(shutil.rmtree, sibling, True)
        self.git('worktree', 'add', '-qb', 'feature', str(sibling))
        transcript = self.root / '.build/transcript.jsonl'
        transcript.parent.mkdir()
        transcript.write_text(json.dumps({'command': f'cd {sibling.resolve()} && echo x >> App.swift'}))
        self.edit('let a = 2\n', root=sibling)
        entries = handback.stop(self.root, {'session_id': 's', 'cwd': str(self.root), 'transcript_path': str(transcript)})
        self.assertEqual({e['checkout']: e['status'] for e in entries},
                         {str(self.root.resolve()): 'unchanged', str(sibling.resolve()): 'unchecked'})
        self.check(sibling)
        self.edit('let a = 2\n', root=sibling)
        entries = handback.stop(self.root, {'session_id': 's', 'transcript_path': str(transcript)})
        self.assertEqual([e['status'] for e in entries if e['checkout'] == str(sibling.resolve())], ['unchanged'])
        self.edit('let a = 3\n', root=sibling)
        self.check(sibling)
        entries = handback.stop(self.root, {'session_id': 's', 'transcript_path': str(transcript)})
        self.assertEqual([e['status'] for e in entries if e['checkout'] == str(sibling.resolve())], ['checked'])

    def test_hand_back_from_a_claude_code_worktree_is_logged_and_ignored_by_the_main_checkout(self) -> None:
        nested = self.root / '.claude/worktrees/probe'
        self.git('worktree', 'add', '-qb', 'probe', str(nested))
        self.edit('let a = 2\n', root=nested)
        entries = handback.stop(self.root, {'session_id': 's', 'cwd': str(nested)})
        self.assertEqual({e['checkout']: e['status'] for e in entries},
                         {str(self.root.resolve()): 'unchanged', str(nested.resolve()): 'unchecked'})

    def test_commit_hook_never_blocks(self) -> None:
        (self.root / 'scripts/handback.py').write_text('raise SystemExit(3)\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'Break the helper')  # would raise CalledProcessError if the hook blocked

    def test_stop_hook_never_fails_on_bad_input(self) -> None:
        proc = subprocess.run([sys.executable, str(self.root / 'scripts/handback.py'), 'stop'],
                              cwd=self.root, input='not json', capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)


HOLD = """
import sys
sys.path.insert(0, sys.argv[1])
from simulator import in_use
with in_use(sys.argv[2], sys.argv[3]):
    print('holding', flush=True)
    sys.stdin.read()  # until the test closes stdin (or kills this process)
print('released', flush=True)
"""


class SimulatorProcesses(unittest.TestCase):
    """Processes holding simulator locks in a scratch home folder, stopped after each test."""

    def setUp(self) -> None:
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        self.env = {**os.environ, 'HOME': str(home)}
        self.env.pop(simulator.HELD, None)
        self.procs: list[subprocess.Popen] = []
        self.addCleanup(self.stop_all)

    def stop_all(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for stream in (proc.stdin, proc.stdout):
                if stream:
                    stream.close()

    def hold(self, udid: str, holder: str, env: dict | None = None) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, '-c', HOLD, str(TEMPLATE / 'scripts'), udid, holder],
                                env=env or self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.procs.append(proc)
        return proc

    def line(self, proc: subprocess.Popen) -> str:
        return proc.stdout.readline().strip()


class SimulatorLockTests(SimulatorProcesses):
    """Two checkouts' gates on one simulator kill each other's test runner, so in_use() makes the second wait."""

    def test_second_holder_waits_and_says_who_holds_it(self) -> None:
        first = self.hold('SIM-1', 'check.py in /checkouts/a')
        self.assertEqual(self.line(first), 'holding')
        second = self.hold('SIM-1', 'check.py in /checkouts/b')
        waiting = self.line(second)
        self.assertIn('[simulator] waiting for simulator SIM-1: in use by '
                      f'pid {first.pid}, check.py in /checkouts/a, since ', waiting)
        time.sleep(0.5)
        self.assertIsNone(second.poll())  # still waiting
        first.stdin.close()
        self.assertEqual(self.line(first), 'released')
        self.assertRegex(self.line(second), r'^\[simulator\] got simulator SIM-1 after \d+s$')
        self.assertEqual(self.line(second), 'holding')

    def test_killed_holder_releases_the_lock(self) -> None:
        first = self.hold('SIM-1', 'check.py in /checkouts/a')
        self.assertEqual(self.line(first), 'holding')
        second = self.hold('SIM-1', 'check.py in /checkouts/b')
        self.assertIn('waiting for simulator SIM-1', self.line(second))
        first.kill()
        self.assertIn('got simulator SIM-1', self.line(second))
        self.assertEqual(self.line(second), 'holding')

    def test_a_waiting_gate_thread_stops_on_ctrl_c(self) -> None:
        """check.py waits in a worker thread, which Ctrl-C doesn't reach; its STOP event must end the wait."""
        self.assertEqual(self.line(self.hold('SIM-1', 'a')), 'holding')
        stop = threading.Event()
        threading.Timer(1.5, stop.set).start()
        with mock.patch.dict(os.environ, {'HOME': self.env['HOME']}), self.assertRaises(KeyboardInterrupt):
            with simulator.in_use('SIM-1', 'b', stop):
                self.fail('took a lock another process holds')

    def test_other_simulators_do_not_wait(self) -> None:
        self.assertEqual(self.line(self.hold('SIM-1', 'a')), 'holding')
        self.assertEqual(self.line(self.hold('SIM-2', 'b')), 'holding')

    def test_a_child_of_the_holder_does_not_wait_for_it(self) -> None:
        """check.py holds the lock and runs verify.py, and test_rules.py holds it and runs check.py: neither child
        may wait for its parent's lock, or the gate deadlocks."""
        first = self.hold('SIM-1', 'test_rules.py on /checkouts/a')
        self.assertEqual(self.line(first), 'holding')
        nested = {**self.env, simulator.HELD: 'SIM-2,SIM-1'}  # what in_use yields for the parent to pass on
        child = self.hold('SIM-1', 'check.py in /work/w0', nested)
        self.assertEqual(self.line(child), 'holding')
        grandchild = self.hold('SIM-1', 'verify.py in /work/w0', nested)
        self.assertEqual(self.line(grandchild), 'holding')
        outsider = self.hold('SIM-1', 'check.py in /checkouts/b')
        self.assertIn(f'in use by pid {first.pid}, test_rules.py on /checkouts/a', self.line(outsider))

    def test_yields_the_environment_that_marks_the_lock_held(self) -> None:
        with mock.patch.dict(os.environ, {'HOME': self.env['HOME'], simulator.HELD: 'SIM-0'}):
            with simulator.in_use('SIM-1', 'test') as env:
                self.assertEqual(env, {simulator.HELD: 'SIM-0,SIM-1'})
                with mock.patch.dict(os.environ, env):
                    with simulator.in_use('SIM-1', 'nested') as inner:  # would block forever if it took the lock again
                        self.assertEqual(inner, env)


class RustToolsTests(unittest.TestCase):
    """The Rust starter's scripts/tools.py, run in a copy of the starter's scripts with a temporary tools folder."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()  # tools.py resolves its own path (/var is /private/var)
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(RUST_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(RUST_TEMPLATE / 'rust-toolchain.toml', self.root / 'rust-toolchain.toml')
        self.tools = self.root / 'tools'
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.env = {**os.environ, 'BSTACK_TOOLS_DIR': str(self.tools), 'BSTACK_CACHE_DIR': str(self.cache)}

    def run_tools(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/tools.py'), *args], env=self.env,
                              capture_output=True, text=True)

    def pin(self, archive: Path, sha256: str) -> None:
        (self.root / 'tools.toml').write_text(
            f'[fake]\nversion = "1.0"\nurl = "{archive.as_uri()}"\nsha256 = "{sha256}"\nbinary = "fake-1.0/fake"\n')

    def fake_archive(self) -> Path:
        source = self.root / 'src/fake-1.0'
        source.mkdir(parents=True)
        (source / 'fake').write_text('#!/bin/sh\necho fake\n')
        archive = self.root / 'fake-1.0.tar.gz'
        subprocess.run(['tar', 'czf', str(archive), '-C', str(source.parent), 'fake-1.0'], check=True)
        return archive

    def test_tar_gz_tool_is_verified_unpacked_and_runnable(self) -> None:
        archive = self.fake_archive()
        self.pin(archive, hashlib.sha256(archive.read_bytes()).hexdigest())
        result = self.run_tools('fake')
        self.assertEqual(result.returncode, 0, result.stderr)
        binary = Path(result.stdout.strip())
        self.assertEqual(binary, self.tools / 'fake-1.0/fake-1.0/fake')
        self.assertEqual(subprocess.run([str(binary)], capture_output=True, text=True).stdout, 'fake\n')

    def test_checksum_mismatch_is_refused_and_leaves_nothing(self) -> None:
        self.pin(self.fake_archive(), '0' * 64)
        result = self.run_tools('fake')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('checksum mismatch', result.stderr)
        self.assertFalse((self.tools / 'fake-1.0').exists())

    def test_rust_env_keeps_toolchain_and_build_output_out_of_home(self) -> None:
        env = self.rust_env()
        toolchain = self.tools / 'rust/rustup/toolchains/1.99.0-aarch64-apple-darwin'
        self.assertEqual(env['RUSTUP_HOME'], str(self.tools / 'rust/rustup'))
        self.assertEqual(env['CARGO_HOME'], str(self.tools / 'rust/cargo'))
        self.assertEqual(env['RUSTUP_TOOLCHAIN'], '1.99.0')
        self.assertEqual(env['PATH'].split(os.pathsep)[0], str(toolchain / 'bin'))
        self.assertEqual(env['CARGO_TARGET_DIR'], str(self.root / '.build/target'))
        self.assertEqual(env['RUSTFLAGS'], '-D warnings')
        # .build is a link into the cache folder, so build output lands there.
        self.assertTrue((self.root / '.build').is_symlink())
        self.assertTrue((self.root / '.build').resolve().is_relative_to(self.cache.resolve()))
        if Path('/usr/bin/cc').is_file():
            self.assertEqual(env['CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER'], '/usr/bin/cc')

    def rust_env(self) -> dict:
        # A toolchain already in the tools folder, so nothing is downloaded.
        toolchain = self.tools / 'rust/rustup/toolchains/1.99.0-aarch64-apple-darwin'
        (toolchain / 'bin').mkdir(parents=True, exist_ok=True)
        (toolchain / 'bin/cargo-clippy').write_text('')
        script = ('import json, sys; sys.path.insert(0, sys.argv[1]); from tools import rust_env; '
                  'print(json.dumps(rust_env()))')
        result = subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts')], env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_rust_env_drops_inherited_settings_that_change_the_checks(self) -> None:
        self.env.update({'RUSTFLAGS': '-A warnings', 'CARGO_ENCODED_RUSTFLAGS': '-Awarnings',
                         'CARGO_PROFILE_DEV_OVERFLOW_CHECKS': 'false', 'CARGO_BUILD_RUSTC_WRAPPER': '/bin/true',
                         'RUSTC_WRAPPER': '/bin/true', 'CLIPPY_CONF_DIR': '/tmp', 'CLIPPY_ARGS': '-Aclippy::all',
                         'CARGO_TARGET_AARCH64_APPLE_DARWIN_RUNNER': 'true', 'CARGO_TERM_COLOR': 'always'})
        env = self.rust_env()
        self.assertEqual(env['RUSTFLAGS'], '-D warnings')
        self.assertEqual(env['CLIPPY_CONF_DIR'], str(self.root))  # every crate gets the root clippy.toml
        for dropped in ('CARGO_ENCODED_RUSTFLAGS', 'CARGO_PROFILE_DEV_OVERFLOW_CHECKS', 'CARGO_BUILD_RUSTC_WRAPPER',
                        'RUSTC_WRAPPER', 'CLIPPY_ARGS', 'CARGO_TARGET_AARCH64_APPLE_DARWIN_RUNNER'):
            self.assertNotIn(dropped, env)
        self.assertEqual(env['CARGO_TERM_COLOR'], 'always')  # output settings stay

    def test_a_tool_pinned_per_host_uses_this_hosts_pin(self) -> None:
        archive = self.fake_archive()
        here = {('Darwin', 'arm64'): 'mac-arm64', ('Linux', 'x86_64'): 'linux-x64'}[(platform.system(), platform.machine())]
        other = 'linux-x64' if here == 'mac-arm64' else 'mac-arm64'
        sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        (self.root / 'tools.toml').write_text(
            f'[fake]\nversion = "1.0"\n\n[fake.{here}]\nurl = "{archive.as_uri()}"\nsha256 = "{sha}"\n'
            f'binary = "fake-1.0/fake"\n\n[fake.{other}]\nurl = "file:///nowhere.tar.gz"\nsha256 = "{"0" * 64}"\n'
            'binary = "elsewhere/fake"\n')
        result = self.run_tools('fake')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()), self.tools / 'fake-1.0/fake-1.0/fake')
        (self.root / 'tools.toml').write_text(f'[fake]\nversion = "2.0"\n\n[fake.{other}]\nurl = "file:///x.tar.gz"\n'
                                              f'sha256 = "{"0" * 64}"\nbinary = "fake"\n')
        refused = self.run_tools('fake')
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(f'tools.toml pins fake for {other}, not {here}.', refused.stderr)

    def test_handback_helper_and_hooks_match_the_ios_starter_but_its_gates(self) -> None:
        strip = lambda text: [line for line in text.splitlines() if not line.startswith('GATES = ')]
        self.assertEqual(strip((RUST_TEMPLATE / 'scripts/handback.py').read_text()),
                         strip((TEMPLATE / 'scripts/handback.py').read_text()))
        gates = next(l for l in (RUST_TEMPLATE / 'scripts/handback.py').read_text().splitlines() if l.startswith('GATES = '))
        self.assertIn(gates.split(' = ', 1)[1], (RUST_TEMPLATE / 'scripts/check.py').read_text())
        for hook in ('.githooks/commit-msg', '.claude/settings.json'):
            self.assertEqual((RUST_TEMPLATE / hook).read_text(), (TEMPLATE / hook).read_text(), hook)
        self.assertTrue(os.access(RUST_TEMPLATE / '.githooks/commit-msg', os.X_OK))

    def test_the_starter_pins_cargo_deny_for_every_host(self) -> None:
        pins = tomllib.loads((RUST_TEMPLATE / 'tools.toml').read_text())['cargo-deny']
        self.assertEqual(sorted(k for k in pins if isinstance(pins[k], dict)), ['linux-x64', 'mac-arm64'])

    def test_missing_cache_drive_stops_instead_of_building_elsewhere(self) -> None:
        self.env['BSTACK_CACHE_DIR'] = str(self.root / 'unmounted')
        self.env.pop('BSTACK_TOOLS_DIR')
        result = self.run_tools('rust')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Is its drive mounted?', result.stderr)
        self.assertFalse((self.root / '.build').exists())

    def test_paths_helper_matches_the_ios_starter(self) -> None:
        # One cache-folder policy for every starter: a change to one copy must be made to both.
        self.assertEqual((RUST_TEMPLATE / 'scripts/paths.py').read_text(), (TEMPLATE / 'scripts/paths.py').read_text())


class TypeScriptToolsTests(unittest.TestCase):
    """The TypeScript starter's scripts/tools.py, in a copy of its scripts with fake Node.js and pnpm archives."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(TS_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        self.tools = self.root / 'tools'
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.env = {**os.environ, 'BSTACK_TOOLS_DIR': str(self.tools), 'BSTACK_CACHE_DIR': str(self.cache)}

    def archive(self, name: str) -> tuple[Path, str]:
        source = self.root / f'src/{name}/bin'
        source.mkdir(parents=True)
        (source / name).write_text(f'#!/bin/sh\necho {name}\n')
        archive = self.root / f'{name}.tar.gz'
        subprocess.run(['tar', 'czf', str(archive), '-C', str(self.root / 'src'), name], check=True)
        return archive, hashlib.sha256(archive.read_bytes()).hexdigest()

    def pin(self, node_sha: str | None = None) -> None:
        node, node_digest = self.archive('node')
        pnpm, pnpm_digest = self.archive('pnpm')
        (self.root / 'tools.toml').write_text(
            f'[node]\nversion = "1.0"\nurl = "{node.as_uri()}"\nsha256 = "{node_sha or node_digest}"\nbinary = "node/bin/node"\n'
            f'[pnpm]\nversion = "1.0"\nurl = "{pnpm.as_uri()}"\nsha256 = "{pnpm_digest}"\nbinary = "pnpm/bin/pnpm"\n')

    def node_env(self) -> subprocess.CompletedProcess:
        script = ('import json, sys; sys.path.insert(0, sys.argv[1]); from tools import node_env; '
                  'print(json.dumps(node_env()))')
        return subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts')], env=self.env,
                              capture_output=True, text=True)

    def test_node_env_puts_pinned_tools_first_and_installs_in_the_cache(self) -> None:
        self.pin()
        result = self.node_env()
        self.assertEqual(result.returncode, 0, result.stderr)
        env = json.loads(result.stdout)
        path = env['PATH'].split(os.pathsep)
        self.assertEqual(path[:3], [str(self.root / 'node_modules/.bin'), str(self.tools / 'node-1.0/node/bin'),
                                    str(self.tools / 'pnpm-1.0/pnpm/bin')])
        self.assertEqual(env['pnpm_config_store_dir'], str(self.tools / 'pnpm-store'))
        self.assertTrue(Path(env['pnpm_config_virtual_store_dir']).is_relative_to(self.cache))
        self.assertEqual(env['electron_config_cache'], str(self.tools / 'electron-cache'))
        self.assertTrue((self.root / '.build').resolve().is_relative_to(self.cache.resolve()))

    def test_node_env_drops_inherited_package_manager_settings(self) -> None:
        self.pin()
        self.env['npm_config_registry'] = 'https://example.invalid/'
        self.env['pnpm_config_registry'] = 'https://example.invalid/'
        self.env['ELECTRON_RUN_AS_NODE'] = '1'
        self.env['VITEST_MAX_WORKERS'] = '18'
        env = json.loads(self.node_env().stdout)
        self.assertNotIn('npm_config_registry', env)
        self.assertNotIn('pnpm_config_registry', env)
        self.assertNotIn('ELECTRON_RUN_AS_NODE', env)
        self.assertNotIn('VITEST_MAX_WORKERS', env)

    def test_checksum_mismatch_is_refused_and_leaves_nothing(self) -> None:
        self.pin(node_sha='0' * 64)
        result = self.node_env()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('checksum mismatch', result.stderr)
        self.assertFalse((self.tools / 'node-1.0').exists())

    def test_missing_cache_drive_stops_instead_of_installing_elsewhere(self) -> None:
        self.pin()
        self.env['BSTACK_CACHE_DIR'] = str(self.root / 'unmounted')
        result = self.node_env()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Is its drive mounted?', result.stderr)
        self.assertFalse((self.root / '.build').exists())

    def test_paths_helper_matches_the_ios_starter(self) -> None:
        self.assertEqual((TS_TEMPLATE / 'scripts/paths.py').read_text(), (TEMPLATE / 'scripts/paths.py').read_text())

    def test_handback_helper_matches_the_ios_starter_but_its_gates(self) -> None:
        # One check record for every starter that has it: only the gate list may differ.
        strip = lambda text: [line for line in text.splitlines() if not line.startswith('GATES = ')]
        self.assertEqual(strip((TS_TEMPLATE / 'scripts/handback.py').read_text()),
                         strip((TEMPLATE / 'scripts/handback.py').read_text()))
        gates = next(l for l in (TS_TEMPLATE / 'scripts/handback.py').read_text().splitlines() if l.startswith('GATES = '))
        self.assertIn(gates.split(' = ', 1)[1], (TS_TEMPLATE / 'scripts/check.py').read_text())

    def assert_reaped(self, pid: int) -> None:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            proc = subprocess.run(['ps', '-p', str(pid), '-o', 'state='], capture_output=True, text=True)
            state = proc.stdout.strip()
            if proc.returncode != 0 or not state or state.startswith('Z'):
                return
            time.sleep(0.02)
        self.fail(f'pid {pid} is still alive')

    def test_run_group_fails_and_reaps_detached_sip_binary_and_inherited_pipes_without_hanging(self) -> None:
        sip_grp = self.root / 'sip-grp.pid'
        sip_sid = self.root / 'sip-sid.pid'
        # 1. `/bin/sleep` in leader group with stdout/stderr inherited (Sol S3).
        # 2. Detached `setsid()` `/bin/sleep` (macOS SIP binary whose env `ps -E` hides, with exited parent: Sol S8).
        detached_sip = shlex.join([sys.executable, '-c',
                                   'import os, pathlib, subprocess\n'
                                   'p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)\n'
                                   f'pathlib.Path({str(sip_sid)!r}).write_text(str(p.pid))\n'])
        cmd = ['sh', '-c',
               f'/bin/sleep 60 & printf "%s" "$!" > {shlex.quote(str(sip_grp))}; {detached_sip}; '
               f'while [ ! -s {shlex.quote(str(sip_grp))} ] || [ ! -s {shlex.quote(str(sip_sid))} ]; do sleep 0.02; done; '
               'echo done']
        script = ('import json, pathlib, sys; sys.path.insert(0, sys.argv[1]); from tools import run_group\n'
                  'proc = run_group(json.loads(sys.argv[2]), pathlib.Path(sys.argv[3]), {})\n'
                  'print(json.dumps([proc.returncode, proc.stdout.strip(), proc.stderr]))\n')
        result = subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts'), json.dumps(cmd), str(self.root)],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        returncode, stdout, stderr = json.loads(result.stdout)
        self.assertEqual(returncode, 1)
        self.assertEqual(stdout, 'done')
        self.assertIn('[no-concurrency-escapes]', stderr)
        for pid_file in (sip_grp, sip_sid):
            self.assert_reaped(int(pid_file.read_text()))

    def test_compiler_pool_cancellation_aborts_active_and_starting_workers(self) -> None:
        # Sol S9 + S16 + S17: lock-free signal handler + sticky abort stops both running and paused-before-register workers.
        worker_pid = self.root / 'compiler-worker.pid'
        late_ran = self.root / 'late-worker.ran'
        runner = (
            'import os, pathlib, sys, threading, time\n'
            'from concurrent.futures import ThreadPoolExecutor\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from tools import abort_active, handle_termination, reset_abort, run_group\n'
            'handle_termination()\n'
            'reset_abort()\n'
            'cmd = ["sh", "-c", f"/bin/sleep 60 & echo $! > {sys.argv[2]}; wait"]\n'
            'late_cmd = ["sh", "-c", f"echo ran > {sys.argv[4]}"]\n'
            'entered = threading.Event()\n'
            'def late():\n'
            '    entered.set()\n'
            '    time.sleep(0.3)\n'
            '    return run_group(late_cmd, pathlib.Path(sys.argv[3]), dict(os.environ))\n'
            'pool = ThreadPoolExecutor(max_workers=2)\n'
            'futures = []\n'
            'try:\n'
            '    futures.append(pool.submit(run_group, cmd, pathlib.Path(sys.argv[3]), dict(os.environ)))\n'
            '    futures.append(pool.submit(late))\n'
            '    entered.wait(timeout=5)\n'
            '    [f.result() for f in futures]\n'
            'except BaseException:\n'
            '    from tools import defer_signals\n'
            '    with defer_signals(reraise=False, clear_pending=True):\n'
            '        abort_active()\n'
            '        for f in futures: f.cancel()\n'
            '        pool.shutdown(wait=True, cancel_futures=True)\n'
            '    sys.exit(130)\n'
        )
        proc = subprocess.Popen([sys.executable, '-c', runner, str(self.root / 'scripts'),
                                 str(worker_pid), str(self.root), str(late_ran)],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not worker_pid.is_file() or not worker_pid.read_text().strip():
                self.assertLess(time.monotonic(), deadline, 'compiler worker never started')
                time.sleep(0.02)
            pid = int(worker_pid.read_text())
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assert_reaped(pid)
        self.assertFalse(late_ran.exists(), 'starting worker ran after abort_active()')

    def test_run_group_kills_nested_and_setsid_trees_on_sigint_and_sigterm(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig.name):
                inner_file = self.root / f'inner-{sig.name}.pid'
                sid_file = self.root / f'sid-{sig.name}.pid'
                sid_child = shlex.join([sys.executable, '-c',
                                        'import os, pathlib, signal, time\n'
                                        'if os.fork() > 0: os._exit(0)\n'
                                        'os.setsid()\n'
                                        'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                                        f'pathlib.Path({str(sid_file)!r}).write_text(str(os.getpid()))\n'
                                        'time.sleep(60)\n'])
                inner_cmd = ['sh', '-c',
                             f'{sid_child}; '
                             'python3 -c \'import os, pathlib, signal, sys, time; '
                             'signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                             'pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)\' '
                             f'{shlex.quote(str(inner_file))}']
                inner_runner = shlex.join([sys.executable, '-c',
                                           'import json, os, pathlib, sys; sys.path.insert(0, sys.argv[1]); '
                                           'from reap import handle_termination, run_group; handle_termination(); '
                                           'run_group(json.loads(sys.argv[2]), pathlib.Path(sys.argv[3]), dict(os.environ))',
                                           str(self.root / 'scripts'), json.dumps(inner_cmd), str(self.root)])
                outer_runner = ('import os, pathlib, sys; sys.path.insert(0, sys.argv[1]); '
                                'from reap import handle_termination, run_group; handle_termination()\n'
                                'try:\n'
                                '    run_group(["sh", "-c", sys.argv[2]], pathlib.Path(sys.argv[3]), dict(os.environ))\n'
                                'except KeyboardInterrupt:\n'
                                '    sys.exit(130)\n')
                proc = subprocess.Popen([sys.executable, '-c', outer_runner, str(self.root / 'scripts'),
                                         inner_runner, str(self.root)],
                                        env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 10
                    while not (inner_file.is_file() and inner_file.read_text().strip()
                               and sid_file.is_file() and sid_file.read_text().strip()):
                        self.assertLess(time.monotonic(), deadline, 'nested children never wrote their pids')
                        time.sleep(0.02)
                    pids = [int(inner_file.read_text()), int(sid_file.read_text())]
                    proc.send_signal(sig)
                    proc.communicate(timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
                for pid in pids:
                    self.assert_reaped(pid)

    def test_verify_workers_reads_env_and_machine_config_without_hardcoding(self) -> None:
        home = self.root / 'home'
        cfg = home / '.config/b-stack'
        cfg.mkdir(parents=True)
        (cfg / 'config.toml').write_text(f'cache_dir = "{self.cache}"\nverify_workers = 3\n')
        probe = ('import os, sys; sys.path.insert(0, sys.argv[1]); import verify; '
                 'print(verify.verify_workers(dict(os.environ)))')
        base_env = {k: v for k, v in self.env.items() if k != 'BSTACK_VERIFY_WORKERS'} | {'HOME': str(home)}
        from_cfg = subprocess.run([sys.executable, '-c', probe, str(self.root / 'scripts')],
                                  env=base_env, capture_output=True, text=True)
        self.assertEqual((from_cfg.returncode, from_cfg.stdout.strip()), (0, '3'), from_cfg.stderr)
        from_env = subprocess.run([sys.executable, '-c', probe, str(self.root / 'scripts')],
                                  env={**base_env, 'BSTACK_VERIFY_WORKERS': '2'}, capture_output=True, text=True)
        self.assertEqual((from_env.returncode, from_env.stdout.strip()), (0, '2'), from_env.stderr)

    def test_volume_loss_watchdog_kills_tree_immediately(self) -> None:
        mount = self.root / 'simulated-mount'
        mount.mkdir()
        grp_pid = self.root / 'vol-grp.pid'
        sid_pid = self.root / 'vol-sid.pid'
        detached = shlex.join([sys.executable, '-c',
                               'import pathlib, signal, subprocess\n'
                               'p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)\n'
                               f'pathlib.Path({str(sid_pid)!r}).write_text(str(p.pid))\n'])
        cmd = ['sh', '-c', f'/bin/sleep 60 & echo $! > {shlex.quote(str(grp_pid))}; {detached}; wait']
        runner = ('import json, os, pathlib, sys; sys.path.insert(0, sys.argv[1]); from tools import run_group\n'
                  'proc = run_group(json.loads(sys.argv[2]), pathlib.Path(sys.argv[3]), dict(os.environ))\n'
                  'print(json.dumps([proc.returncode, proc.stderr]))\n')
        proc = subprocess.Popen([sys.executable, '-c', runner, str(self.root / 'scripts'), json.dumps(cmd), str(self.root)],
                                env={**self.env, 'BSTACK_WATCH_PATH': str(mount)},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not (grp_pid.is_file() and grp_pid.read_text().strip()
                       and sid_pid.is_file() and sid_pid.read_text().strip()):
                self.assertLess(time.monotonic(), deadline, 'children never started')
                time.sleep(0.02)
            pids = [int(grp_pid.read_text()), int(sid_pid.read_text())]
            shutil.rmtree(mount)
            stdout, stderr = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, stderr)
        returncode, err = json.loads(stdout)
        self.assertEqual(returncode, 1)
        self.assertIn('[volume-lost]', err)
        for pid in pids:
            self.assert_reaped(pid)

    def test_volume_watchdog_uses_effective_cache_and_rejects_missing_watch_path_before_spawn(self) -> None:
        # Sol S22 + S25: BSTACK_CACHE_DIR overrides an unmounted config.toml cache_dir, and a missing required path
        # fails before the command ever runs.
        home = self.root / 'home-vol'
        cfg = home / '.config/b-stack'
        cfg.mkdir(parents=True)
        (cfg / 'config.toml').write_text(f'cache_dir = "{self.root / "unmounted-toml"}"\n')
        marker = self.root / 'never-ran.txt'
        script = (
            'import json, os, pathlib, sys; sys.path.insert(0, sys.argv[1]); from tools import reset_abort, run_group\n'
            'ok = run_group(["sh", "-c", "echo ok"], pathlib.Path(sys.argv[2]), dict(os.environ))\n'
            'bad = run_group(["sh", "-c", f"echo oops > {sys.argv[3]}"], pathlib.Path(sys.argv[2]), '
            '{**os.environ, "BSTACK_WATCH_PATH": sys.argv[4]})\n'
            'bad_tools = run_group(["sh", "-c", f"echo oops > {sys.argv[3]}"], pathlib.Path(sys.argv[2]), '
            '{**os.environ, "BSTACK_TOOLS_DIR": sys.argv[5]})\n'
            'print(json.dumps([ok.returncode, ok.stdout.strip(), bad.returncode, bad.stderr, bad_tools.returncode, bad_tools.stderr]))\n'
        )
        res = subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts'), str(self.root),
                              str(marker), str(self.root / 'missing-mount'), str(self.root / 'absent-vol/tools')],
                             env={**self.env, 'HOME': str(home)}, capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)
        ok_rc, ok_out, bad_rc, bad_err, tools_rc, tools_err = json.loads(res.stdout)
        self.assertEqual((ok_rc, ok_out), (0, 'ok'))
        self.assertEqual(bad_rc, 1)
        self.assertIn('[volume-lost]', bad_err)
        self.assertEqual(tools_rc, 1)
        self.assertIn('[volume-lost]', tools_err)
        self.assertFalse(marker.exists())


class AndroidToolsTests(unittest.TestCase):
    """The Android starter's scripts/tools.py and emulator lock, in a copy of its scripts with fake tool archives."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(ANDROID_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        self.tools = self.root / 'tools'
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.env = {**os.environ, 'BSTACK_TOOLS_DIR': str(self.tools), 'BSTACK_CACHE_DIR': str(self.cache),
                    'GRADLE_USER_HOME': '/home/gradle', 'ANDROID_HOME': '/home/sdk'}

    def archive(self, name: str, script: str, zipped: bool = False) -> tuple[Path, str]:
        source = self.root / f'src/{name}/bin'
        source.mkdir(parents=True)
        (source / name).write_text(script)
        (source / name).chmod(0o755)
        if zipped:
            archive = self.root / f'{name}.zip'
            subprocess.run(['ditto', '-c', '-k', str(self.root / f'src/{name}'), str(archive)], check=True)
        else:
            archive = self.root / f'{name}.tar.gz'
            subprocess.run(['tar', 'czf', str(archive), '-C', str(self.root / 'src'), name], check=True)
        return archive, hashlib.sha256(archive.read_bytes()).hexdigest()

    def pin(self, jdk_sha: str | None = None, installs: str = '2') -> None:
        """A fake JDK (tar.gz) and command-line tools (zip) whose sdkmanager installs revision `installs`."""
        jdk, jdk_digest = self.archive('jdk', '#!/bin/sh\necho jdk\n')
        sdkmanager = ('#!/bin/sh\nfor a in "$@"; do case "$a" in --sdk_root=*) root="${a#--sdk_root=}";; esac; done\n'
                      f'mkdir -p "$root/platforms/android-1" && echo "Pkg.Revision={installs}" > "$root/platforms/android-1/source.properties"\n')
        tools_zip, tools_digest = self.archive('sdkmanager', sdkmanager, zipped=True)
        (self.root / 'tools.toml').write_text(
            f'[jdk]\nversion = "1.0"\nurl = "{jdk.as_uri()}"\nsha256 = "{jdk_sha or jdk_digest}"\nhome = "jdk"\n'
            f'[cmdline-tools]\nversion = "1.0"\nurl = "{tools_zip.as_uri()}"\nsha256 = "{tools_digest}"\nhome = "."\n'
            '[android-sdk.packages]\n"platforms;android-1" = "2"\n')

    def call(self, expression: str) -> subprocess.CompletedProcess:
        script = f'import json, sys; sys.path.insert(0, sys.argv[1]); import tools; print(json.dumps({expression}))'
        return subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts')], env=self.env,
                              capture_output=True, text=True)

    def test_tool_env_keeps_the_jdk_sdk_and_gradle_in_the_tools_folder(self) -> None:
        self.pin()
        result = self.call('tools.tool_env()')
        self.assertEqual(result.returncode, 0, result.stderr)
        env = json.loads(result.stdout)
        self.assertEqual(env['JAVA_HOME'], str(self.tools / 'jdk-1.0/jdk'))
        self.assertEqual(env['ANDROID_HOME'], str(self.tools / 'android-sdk'))
        self.assertEqual(env['GRADLE_USER_HOME'], str(self.tools / 'gradle-home'))
        self.assertEqual(env['ANDROID_AVD_HOME'], str(self.tools / 'android-user/avd'))
        self.assertEqual(env['PATH'].split(os.pathsep)[0], str(self.tools / 'jdk-1.0/jdk/bin'))

    def test_gradle_keeps_its_project_cache_at_the_build_folders_real_path(self) -> None:
        # Through the .build link, Gradle 9.9.2 deletes every output as stale and reruns every task. The link is made
        # first, so this holds before anything else has made it.
        result = self.call('(setattr(tools, "tool_path", lambda name: tools.Path("/gradle")), tools.gradle_command("x"))[1]')
        self.assertEqual(result.returncode, 0, result.stderr)
        command = json.loads(result.stdout)
        self.assertTrue((self.root / '.build').is_symlink())
        real = (self.root / '.build').resolve()
        self.assertTrue(real.is_relative_to(self.cache))
        self.assertEqual(command[command.index('--project-cache-dir') + 1], str(real / 'gradle-project'))
        self.assertIn(f'-Pkotlin.project.persistent.dir={real / "kotlin"}', command)

    def test_rule_runs_turn_off_kotlins_incremental_compiler_with_a_plain_variable(self) -> None:
        expression = '(setattr(tools, "tool_path", lambda name: tools.Path("/gradle")), tools.gradle_command("x"))[1]'
        self.env.pop('BSTACK_KOTLIN_INCREMENTAL', None)
        self.assertNotIn('-Pkotlin.incremental=false', json.loads(self.call(expression).stdout))
        self.env['BSTACK_KOTLIN_INCREMENTAL'] = 'false'
        command = json.loads(self.call(expression).stdout)
        self.assertLessEqual({'-Pkotlin.incremental=false', '-Pkotlin.incremental.multiplatform=false'}, set(command))

    def test_sdk_installs_the_pinned_revision(self) -> None:
        self.pin()
        result = self.call('str(tools.sdk())')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.tools / 'android-sdk/platforms/android-1/source.properties').is_file())

    def test_a_newer_sdk_revision_than_pinned_stops(self) -> None:
        self.pin(installs='3')
        result = self.call('str(tools.sdk())')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('platforms;android-1 3 (pinned 2)', result.stderr)

    def test_checksum_mismatch_is_refused_and_leaves_nothing(self) -> None:
        self.pin(jdk_sha='0' * 64)
        result = self.call('str(tools.tool_path("jdk"))')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('checksum mismatch', result.stderr)
        self.assertFalse((self.tools / 'jdk-1.0').exists())

    def test_missing_cache_drive_stops_instead_of_building_elsewhere(self) -> None:
        self.pin()
        del self.env['BSTACK_TOOLS_DIR']
        self.env['BSTACK_CACHE_DIR'] = str(self.root / 'unmounted')
        result = self.call('str(tools.tool_path("jdk"))')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Is its drive mounted?', result.stderr)

    def test_paths_helper_matches_the_ios_starter(self) -> None:
        self.assertEqual((ANDROID_TEMPLATE / 'scripts/paths.py').read_text(), (TEMPLATE / 'scripts/paths.py').read_text())

    def test_handback_helper_matches_the_ios_starter_but_its_gates(self) -> None:
        strip = lambda text: [line for line in text.splitlines() if not line.startswith('GATES = ')]
        self.assertEqual(strip((ANDROID_TEMPLATE / 'scripts/handback.py').read_text()),
                         strip((TEMPLATE / 'scripts/handback.py').read_text()))
        gates = next(l for l in (ANDROID_TEMPLATE / 'scripts/handback.py').read_text().splitlines() if l.startswith('GATES = '))
        self.assertIn(gates.split(' = ', 1)[1], (ANDROID_TEMPLATE / 'scripts/check.py').read_text())

    def test_second_emulator_holder_waits_and_says_who_holds_it(self) -> None:
        home = self.root / 'home'
        holder = ('import sys, time; sys.path.insert(0, sys.argv[1]); import emulator\n'
                  'with emulator.in_use("first holder"):\n    print("held", flush=True); time.sleep(2)\n')
        env = {**self.env, 'HOME': str(home)}
        env.pop('BSTACK_EMULATOR_LOCK', None)
        first = subprocess.Popen([sys.executable, '-c', holder, str(self.root / 'scripts')], env=env,
                                 stdout=subprocess.PIPE, text=True)
        self.assertEqual(first.stdout.readline().strip(), 'held')
        second = subprocess.run([sys.executable, '-c', holder, str(self.root / 'scripts')], env=env, capture_output=True,
                                text=True, timeout=30)
        first.wait()
        first.stdout.close()
        self.assertIn('waiting for the emulator: in use by pid', second.stdout)
        self.assertIn('first holder', second.stdout)
        self.assertIn('held', second.stdout)


def code_owned(template: Path, path: str) -> bool:
    """Whether the template's CODEOWNERS owns `path` (relative to the project). Every rule there is anchored (/...) and
    names an owner (the settings gate requires one), so any matching rule owns it."""
    patterns = [re.sub(r'(^|\s)#.*$', '', line).split() for line in (template / 'CODEOWNERS').read_text().splitlines()]
    return any(p[0].endswith('/') and f'/{path}'.startswith(p[0]) or f'/{path}' == p[0] for p in patterns if len(p) > 1)


def files_in(root: Path) -> dict[str, bytes]:
    return {str(f.relative_to(root)): f.read_bytes() for f in root.rglob('*')
            if f.is_file() and f.relative_to(root).parts[0] != 'scripts'}


def written(root: Path, run: callable) -> list[str]:
    """The files under `root` (outside scripts/) that `run` added or changed."""
    before = files_in(root)
    run()
    return sorted(path for path, data in files_in(root).items() if before.get(path) != data)


class AndroidCheckTests(unittest.TestCase):
    """check.py's Gradle gates: one Gradle run for all of them when it passes, each on its own when it doesn't."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(ANDROID_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copytree(ANDROID_TEMPLATE / 'arch', self.root / 'arch', ignore=shutil.ignore_patterns('detekt-rules', 'konsist'))

    def run_check(self, failing: set[str], gates: list[str], skipped: bool = False) -> tuple[list[list[str]], list[str], str]:
        """check.check(gates) with a fake Gradle that fails any run including a task in `failing`, and leaves passing
        results for Konsist and module `m` (skipped ones with `skipped`): (each Gradle run's tasks, the failed gates,
        the output)."""
        script = textwrap.dedent('''
            import contextlib, io, json, sys
            sys.path.insert(0, sys.argv[1])
            import check
            runs, failing, skipped = [], set(json.loads(sys.argv[2])), sys.argv[4] == 'skipped'
            def result(folder, status):
                path = check.RESULTS / folder / 'test-results/test/TEST-t.xml'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f'<testsuite><testcase classname="T" name="t">{status}</testcase></testsuite>')
            def gradle(env, *tasks):
                runs.append(list(tasks))
                if ':arch:konsist:test' in tasks:
                    result('arch/konsist', '')
                if 'jvmTest' in tasks:
                    result('m', '<skipped/>' if skipped else '')
                return not failing & set(tasks), 'gradle output'
            check.gradle, check.android_env = gradle, dict
            check.tested_modules = lambda: ['m']
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                failed = check.check(json.loads(sys.argv[3]))
            print(json.dumps([runs, failed, out.getvalue()]))
        ''')
        result = subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts'), json.dumps(sorted(failing)),
                                 json.dumps(gates), 'skipped' if skipped else ''], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.splitlines()[-1])

    def test_passing_gates_share_one_gradle_run_but_lint_runs_alone(self) -> None:
        runs, failed, output = self.run_check(set(), ['compiler', 'detekt', 'lint'])
        self.assertEqual(failed, [])
        self.assertEqual(len(runs), 2)
        self.assertLessEqual({'assembleDebug', 'detektMainJvm'}, set(runs[0]))
        self.assertNotIn('lintDebug', runs[0])
        self.assertEqual(runs[1], ['lintDebug'])
        self.assertIn('One Gradle run for compiler, detekt: passed', output)

    def test_a_failing_shared_run_reruns_each_gate_so_the_failure_is_its_own(self) -> None:
        runs, failed, output = self.run_check({'detektMain'}, ['compiler', 'detekt', 'lint'])
        self.assertEqual(failed, ['detekt'])
        self.assertEqual(runs[1:], [list(tasks) for tasks in (
            ('assembleDebug', 'compileCommonMainKotlinMetadata', 'compileTestKotlinJvm', 'compileDebugUnitTestKotlin',
             'testClasses'), ('detektMainJvm', 'detektTestJvm', 'detektMain', 'detektTest'), ('lintDebug',))])
        self.assertIn('PASS compiler', output)
        self.assertIn('FAIL detekt', output)
        self.assertIn('PASS lint', output)

    def test_a_passing_shared_run_still_fails_a_skipped_test(self) -> None:
        runs, failed, output = self.run_check(set(), ['compiler', 'konsist', 'tests'], skipped=True)
        self.assertEqual((len(runs), failed), (1, ['tests']))
        self.assertIn('[tests-always-run] m: T.t was skipped', output)

    def test_konsist_without_results_fails(self) -> None:
        script = ('import sys; sys.path.insert(0, sys.argv[1]); import check\n'
                  'print(check.judge("konsist", True, ""))')
        result = subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts')], capture_output=True, text=True)
        self.assertIn("(False,", result.stdout, result.stderr)
        self.assertIn("didn't run", result.stdout)

    def test_one_gate_runs_alone(self) -> None:
        runs, failed, _ = self.run_check(set(), ['konsist'])
        self.assertEqual((runs, failed), ([[':arch:konsist:test']], []))


class AndroidDepsTests(unittest.TestCase):
    """deps.py's manifest + shipped libraries: one Gradle run when both pass, separate runs on failure."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(ANDROID_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copytree(ANDROID_TEMPLATE / 'arch', self.root / 'arch', ignore=shutil.ignore_patterns('detekt-rules', 'konsist'))

    def run_deps(self, combined_rc: int) -> tuple[list[list[str]], list[str], list[str]]:
        script = textwrap.dedent('''
            import json, subprocess, sys
            sys.path.insert(0, sys.argv[1])
            import deps
            runs, combined_rc = [], int(sys.argv[2])
            def fake_cmd(*args):
                return ['gradle', *args]
            def fake_run(cmd, **kwargs):
                runs.append(cmd[1:])
                if ':app:processReleaseMainManifest' in cmd:
                    deps.MERGED.parent.mkdir(parents=True, exist_ok=True)
                    deps.MERGED.write_text('<manifest package="dev.bstack.starter"><application/></manifest>')
                rc = combined_rc if len(runs) == 1 else 0
                out = '+--- com.example:lib:1.0\\n' if ':app:dependencies' in cmd else ''
                return subprocess.CompletedProcess(cmd, rc, out, '')
            deps.gradle_command = fake_cmd
            deps.subprocess.run = fake_run
            findings, in_app = deps.manifest_and_shipped({})
            print(json.dumps([runs, findings, sorted(in_app)]))
        ''')
        result = subprocess.run([sys.executable, '-c', script, str(self.root / 'scripts'), str(combined_rc)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.splitlines()[-1])

    def test_combined_run_avoids_second_gradle_call(self) -> None:
        runs, findings, in_app = self.run_deps(0)
        self.assertEqual(len(runs), 1)
        self.assertEqual((findings, in_app), ([], ['com.example:lib']))

    def test_failed_combined_run_falls_back_to_separate_runs(self) -> None:
        runs, findings, in_app = self.run_deps(1)
        self.assertEqual(len(runs), 3)
        self.assertEqual((findings, in_app), ([], ['com.example:lib']))


class RuleWorkersTests(unittest.TestCase):
    """test_rules.py's default workers for Android, from the machine's cores and memory (platforms.gradle_workers)."""

    def workers(self, cores: int, memory_gb: int) -> int:
        sys.path.insert(0, str(ROOT / 'scripts'))
        import platforms
        pages = {'SC_PAGE_SIZE': 4096, 'SC_PHYS_PAGES': memory_gb * 2**30 // 4096}
        with mock.patch.object(platforms.os, 'cpu_count', return_value=cores), \
                mock.patch.object(platforms.os, 'sysconf', side_effect=pages.__getitem__):
            return platforms.gradle_workers()

    def test_ci_runner_gets_one_and_this_mac_mini_four(self) -> None:
        self.assertEqual(self.workers(2, 8), 1)
        self.assertEqual(self.workers(4, 16), 1)
        self.assertEqual(self.workers(10, 16), 2)
        self.assertEqual(self.workers(12, 24), 4)
        self.assertEqual(self.workers(24, 64), 4)


class NewFeatureTests(unittest.TestCase):
    """The TypeScript starter's scripts/new_feature.py, in a copy of its scripts and module shape."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(TS_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        (self.root / 'arch').mkdir()
        shutil.copy2(TS_TEMPLATE / 'arch/shape.json', self.root / 'arch/shape.json')

    def run_new(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/new_feature.py'), *args], capture_output=True,
                              text=True)

    def test_creates_the_package_map_entry_and_journey(self) -> None:
        result = self.run_new('daily-notes')
        self.assertEqual(result.returncode, 0, result.stderr)
        package = json.loads((self.root / 'packages/features/daily-notes/package.json').read_text())
        self.assertEqual(package['name'], '@app/daily-notes')
        self.assertEqual(json.loads((self.root / 'packages/features/daily-notes/tsconfig.json').read_text()),
                         {'extends': '../../../arch/tsconfig/feature.json'})
        self.assertIn('modules = ["daily-notes"]', (self.root / 'feature-map/daily-notes.toml').read_text())
        self.assertIn('name = "daily_notes_works"', (self.root / 'feature-map/daily-notes.toml').read_text())
        journey = (self.root / 'apps/desktop/journeys/daily-notes.journey.ts').read_text()
        self.assertIn('test("daily_notes_works"', journey)
        self.assertIn('expect.unreachable("Write this journey', journey)
        self.assertIn('expect.unreachable("Write this test',
                      (self.root / 'packages/features/daily-notes/tests/daily-notes.test.ts').read_text())

    def test_nothing_a_feature_adds_is_code_owned(self) -> None:
        # A feature's pull request waits for the owner only if it touches enforcement: not for what new_feature.py
        # writes, the composition roots that show it, its fixtures or the lockfile entry its package adds.
        made = written(self.root, lambda: self.assertEqual(self.run_new('notes').returncode, 0))
        self.assertIn('feature-map/notes.toml', made)
        for path in made + ['apps/desktop/src/main.ts', 'apps/web/src/main.tsx', 'packages/fixtures/src/index.ts',
                            'pnpm-lock.yaml']:
            self.assertFalse(code_owned(TS_TEMPLATE, path), path)
        for path in ('apps/desktop/journeys/support/app.ts', 'apps/desktop/journeys/tsconfig.json', 'arch/retired.toml',
                     'arch/shape.json', 'scripts/verify.py', '.github/workflows/check.yml', 'package.json'):
            self.assertTrue(code_owned(TS_TEMPLATE, path), path)

    def test_refuses_a_bad_name_and_an_existing_feature(self) -> None:
        self.assertEqual(self.run_new('Notes').returncode, 2)
        self.assertEqual(self.run_new('two words').returncode, 2)
        self.assertEqual(self.run_new('notes').returncode, 0)
        again = self.run_new('notes')
        self.assertEqual(again.returncode, 1)
        self.assertIn('already exist', again.stderr)

    def test_in_existing_package_adds_map_entry_journey_and_test_only(self) -> None:
        self.assertEqual(self.run_new('battle').returncode, 0)
        missing = self.run_new('undo-move', '--in', 'missing')
        self.assertEqual(missing.returncode, 1)
        self.assertIn("packages/features/missing isn't a feature package", missing.stderr)
        made = written(self.root, lambda: self.assertEqual(self.run_new('undo-move', '--in', 'battle').returncode, 0))
        self.assertEqual(made, [
            'apps/desktop/journeys/undo-move.journey.ts',
            'feature-map/undo-move.toml',
            'packages/features/battle/tests/undo-move.test.ts',
        ])
        for path in made:
            self.assertFalse(code_owned(TS_TEMPLATE, path), path)
        entry = tomllib.loads((self.root / 'feature-map/undo-move.toml').read_text())
        self.assertEqual((entry['id'], entry['modules'], entry['journeys'][0]['name']),
                         ('undo-move', ['battle'], 'undo_move_works'))
        self.assertFalse((self.root / 'packages/features/undo-move').exists())
        again = self.run_new('undo-move', '--in', 'battle')
        self.assertEqual(again.returncode, 1)
        self.assertIn('already exist', again.stderr)


class AndroidNewFeatureTests(unittest.TestCase):
    """The Android starter's scripts/new_feature.py, in a copy of its scripts, the modules it links and the runner.
    (That a created feature passes the gates, and its test and journey fail until written, was checked on the starter.)"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copytree(ANDROID_TEMPLATE / 'scripts', self.root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        for module in ('app', 'app-verify', 'verify/journeys'):
            (self.root / module).mkdir(parents=True)
            shutil.copy2(ANDROID_TEMPLATE / module / 'module.toml', self.root / module / 'module.toml')
        shutil.copytree(ANDROID_TEMPLATE / 'verify/journeys/src', self.root / 'verify/journeys/src')
        shutil.copytree(ANDROID_TEMPLATE / 'verify/runner/src', self.root / 'verify/runner/src')

    def run_new(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/new_feature.py'), *args], capture_output=True,
                              text=True)

    def test_creates_the_modules_map_entry_journey_links_and_adapters(self) -> None:
        result = self.run_new('notes')
        self.assertEqual(result.returncode, 0, result.stderr)
        feature = self.root / 'features/notes'
        self.assertEqual(sorted(p.name for p in feature.iterdir()), ['api', 'logic', 'ui'])
        self.assertIn('val title = UiId("notes.title")', (feature / 'api/src/commonMain/kotlin/notes/api/NotesUi.kt').read_text())
        self.assertIn('fail("Write this test', (feature / 'logic/src/commonTest/kotlin/notes/logic/NotesModelTest.kt').read_text())
        self.assertIn('fun NotesRoute(model: NotesModel)', (feature / 'ui/src/main/kotlin/notes/ui/NotesScreen.kt').read_text())
        self.assertIn('modules = ["notes"]', (self.root / 'feature-map/notes.toml').read_text())
        journey = (self.root / 'verify/journeys/src/commonMain/kotlin/journeys/NotesJourneys.kt').read_text()
        for step in ('fun Journey.notesWorks()', 'screen.rotate()', 'screen.returnAfterProcessDeath()', '"Write this journey'):
            self.assertIn(step, journey)
        self.assertIn('fun notesWorks() = Driver("notesWorks").notesWorks()',
                      (self.root / 'verify/runner/src/main/kotlin/runner/Journeys.kt').read_text())
        self.assertIn('"features/notes/api"]', (self.root / 'verify/journeys/module.toml').read_text())
        for app in ('app', 'app-verify'):
            self.assertIn('"features/notes/api", "features/notes/logic", "features/notes/ui"]',
                          (self.root / app / 'module.toml').read_text())

    def test_nothing_a_feature_adds_is_code_owned(self) -> None:
        # What new_feature.py writes (modules, map entry, journey, regenerated adapters, links), the composition roots
        # that show the feature and its fixtures are the feature's; the journey kit and driver stay the owner's.
        made = written(self.root, lambda: self.assertEqual(self.run_new('notes').returncode, 0))
        self.assertIn('verify/runner/src/main/kotlin/runner/Journeys.kt', made)
        for path in made + ['app/src/main/kotlin/app/MainActivity.kt', 'app-verify/src/main/AndroidManifest.xml',
                            'fixtures/src/main/kotlin/fixtures/Fixtures.kt']:
            self.assertFalse(code_owned(ANDROID_TEMPLATE, path), path)
        for path in ('verify/runner/src/main/kotlin/runner/Driver.kt', 'verify/journeykit/module.toml', 'core-ui/x.kt',
                     'core/src/commonMain/kotlin/core/UiId.kt', 'arch/retired.toml', 'build-logic/x', 'scripts/verify.py',
                     '.github/workflows/check.yml', 'gradle/libs.versions.toml'):
            self.assertTrue(code_owned(ANDROID_TEMPLATE, path), path)

    def test_refuses_a_bad_name_and_an_existing_feature(self) -> None:
        for bad in ('Notes', 'daily-notes', 'two words', 'object', '1notes'):
            self.assertEqual(self.run_new(bad).returncode, 2, bad)
        self.assertEqual(self.run_new('notes').returncode, 0)
        again = self.run_new('notes')
        self.assertEqual(again.returncode, 1)
        self.assertIn('already exist', again.stderr)


class AndroidFeatureInModuleTests(unittest.TestCase):
    """`new_feature.py <id> --in <module>`: a feature whose code goes in a module another feature has."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        for folder in ('scripts', 'features', 'feature-map', 'verify/journeys/src', 'verify/runner/src'):
            shutil.copytree(ANDROID_TEMPLATE / folder, self.root / folder, ignore=shutil.ignore_patterns('__pycache__'))

    def run_new(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/new_feature.py'), *args], capture_output=True,
                              text=True)

    def test_adds_a_map_entry_naming_the_module_a_journey_stub_and_a_test_stub(self) -> None:
        made = written(self.root, lambda: self.assertEqual(self.run_new('undo-move', '--in', 'tally').returncode, 0))
        self.assertEqual(made, ['feature-map/undo-move.toml',
                                'features/tally/logic/src/commonTest/kotlin/tally/logic/UndoMoveTest.kt',
                                'verify/journeys/src/commonMain/kotlin/journeys/UndoMoveJourneys.kt',
                                'verify/runner/src/main/kotlin/runner/Journeys.kt'])
        entry = tomllib.loads((self.root / 'feature-map/undo-move.toml').read_text())
        self.assertEqual((entry['modules'], entry['journeys'][0]['name']), (['tally'], 'undoMoveWorks'))
        journey = (self.root / 'verify/journeys/src/commonMain/kotlin/journeys/UndoMoveJourneys.kt').read_text()
        for step in ('fun Journey.undoMoveWorks()', 'screen.rotate()', 'screen.returnAfterProcessDeath()',
                     'screen.find(TallyUi.name).shows(', '"Write this journey'):
            self.assertIn(step, journey)
        self.assertIn('fail("Write this test',
                      (self.root / 'features/tally/logic/src/commonTest/kotlin/tally/logic/UndoMoveTest.kt').read_text())
        for path in made:
            self.assertFalse(code_owned(ANDROID_TEMPLATE, path), path)
        check = subprocess.run([sys.executable, str(self.root / 'scripts/verify.py'), 'map'], cwd=self.root,
                               capture_output=True, text=True)
        self.assertEqual(check.returncode, 1)
        self.assertIn('[verified-features] journey `undoMoveWorks` is still the stub new_feature.py wrote.', check.stdout)
        self.assertNotIn('modules', check.stdout)  # sharing tally's module is fine

    def test_finds_the_modules_ids_however_they_are_declared(self) -> None:
        ui = self.root / 'features/tally/api/src/commonMain/kotlin/tally/api/TallyUi.kt'
        ui.unlink()
        (ui.parent / 'Screens.kt').write_text('package tally.api.screens\n\nimport core.UiId\n\nobject ListUi {\n'
                                             '    public val rows: UiId = UiId("tally.rows")\n}\n')
        self.assertEqual(self.run_new('undo', '--in', 'tally').returncode, 0)
        journey = (self.root / 'verify/journeys/src/commonMain/kotlin/journeys/UndoJourneys.kt').read_text()
        self.assertIn('import tally.api.screens.ListUi\n', journey)
        self.assertIn('screen.find(ListUi.rows).shows(', journey)

    def test_refuses_a_missing_module_a_bad_id_and_an_existing_entry(self) -> None:
        missing = self.run_new('combat', '--in', 'battle')
        self.assertEqual(missing.returncode, 1)
        self.assertIn("features/battle isn't a feature module (there are: tally)", missing.stderr)
        for bad in ('Combat', 'two words', 'undo_move', '-undo'):
            self.assertEqual(self.run_new(bad, '--in', 'tally').returncode, 2, bad)
        self.assertEqual(self.run_new('tally', '--in', 'tally').returncode, 1)  # feature-map/tally.toml exists


class AndroidNewClientTests(unittest.TestCase):
    """`new_client.py <feature> <name>` in a copy of the starter's scripts, shape, tally feature, fixtures and both apps.
    (That what it creates passes every gate was checked on the starter and on Hexfleet.)"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        for folder in ('scripts', 'arch', 'features', 'fixtures', 'app', 'app-verify'):
            shutil.copytree(ANDROID_TEMPLATE / folder, self.root / folder,
                            ignore=shutil.ignore_patterns('__pycache__', 'konsist', 'detekt-rules'))

    def run_new(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/new_client.py'), *args], capture_output=True,
                              text=True)

    def test_creates_the_client_its_platform_module_fakes_and_wiring(self) -> None:
        made = written(self.root, lambda: self.assertEqual(self.run_new('tally', 'notes').returncode, 0))
        self.assertEqual(made, [
            'app-verify/src/main/kotlin/appverify/VerifyApp.kt', 'app/module.toml',
            'app/src/main/kotlin/app/StarterApp.kt', 'features/tally/api/src/commonMain/kotlin/tally/api/TallyNotes.kt',
            'features/tally/logic/src/commonTest/kotlin/tally/logic/MemoryTallyNotes.kt',
            'fixtures/module.toml', 'fixtures/src/main/kotlin/fixtures/TallyNotesFixtures.kt', 'platform/notes/module.toml',
            'platform/notes/src/main/kotlin/platform/notes/FileTallyNotes.kt',
            'platform/notes/src/test/kotlin/platform/notes/FileTallyNotesTest.kt'])
        for path in made:
            self.assertFalse(code_owned(ANDROID_TEMPLATE, path), path)
        api = (self.root / 'features/tally/api/src/commonMain/kotlin/tally/api/TallyNotes.kt').read_text()
        for part in ('@Serializable\ndata class TallyNotesData(', 'sealed interface TallyNotesResult<out T>',
                     'data object Unreadable', 'interface TallyNotes {', 'suspend fun load(): TallyNotesResult<TallyNotesData?>'):
            self.assertIn(part, api)
        self.assertEqual((self.root / 'platform/notes/module.toml').read_text(), 'uses = ["core", "features/tally/api"]\n')
        self.assertIn('"platform/notes"]', (self.root / 'app/module.toml').read_text())
        self.assertIn('"features/tally/api", "platform/files", "platform/notes"]', (self.root / 'fixtures/module.toml').read_text())
        fixtures = (self.root / 'fixtures/src/main/kotlin/fixtures/TallyNotesFixtures.kt').read_text()
        self.assertIn('fun tallyNotesSetup(fixture: Fixture): TallyNotesSetup = when (fixture) {\n'
                      '    Fixture.Standard -> TallyNotesSetup.Empty\n    Fixture.Saved -> TallyNotesSetup.Empty\n'
                      '    Fixture.FailingSaves -> TallyNotesSetup.Empty\n    Fixture.Unreadable -> TallyNotesSetup.Empty\n}', fixtures)
        app = (self.root / 'app/src/main/kotlin/app/StarterApp.kt').read_text()
        self.assertIn('    val tallyNotes: TallyNotes by lazy { FileTallyNotes(this, Dispatchers.IO) }\n', app)
        self.assertIn('import platform.notes.FileTallyNotes\n', app)
        verify = (self.root / 'app-verify/src/main/kotlin/appverify/VerifyApp.kt').read_text()
        self.assertIn('fun tallyNotes(fixture: Fixture, reset: Boolean): TallyNotes = tallyNotesInUse ?: run {', verify)
        self.assertIn('import fixtures.tallyNotesSetup\n', verify)
        self.assertEqual(verify.count('import kotlinx.coroutines.Dispatchers\n'), 1)

    def test_an_application_class_without_a_body_gets_one(self) -> None:
        app = self.root / 'app/src/main/kotlin/app/StarterApp.kt'
        app.write_text('package app\n\nimport android.app.Application\n\n/** The root. */\nclass StarterApp : Application()\n')
        self.assertEqual(self.run_new('tally', 'notes').returncode, 0)
        self.assertEqual(app.read_text(), 'package app\n\nimport android.app.Application\nimport kotlinx.coroutines.Dispatchers\n'
                         'import platform.notes.FileTallyNotes\nimport tally.api.TallyNotes\n\n/** The root. */\n'
                         'class StarterApp : Application() {\n'
                         '    val tallyNotes: TallyNotes by lazy { FileTallyNotes(this, Dispatchers.IO) }\n}\n')

    def test_refuses_a_client_whose_names_are_taken(self) -> None:
        before = files_in(self.root)
        taken = self.run_new('tally', 'store')  # tally's api already declares TallyStore, and both apps a tallyStore
        self.assertEqual(taken.returncode, 1)
        self.assertIn('features/tally/api/src/commonMain/kotlin/tally/api/Tally.kt (it declares TallyStore)', taken.stderr)
        self.assertEqual(files_in(self.root), before)

    def test_fixtures_with_arguments_and_an_application_with_more_supertypes(self) -> None:
        fixtures = self.root / 'fixtures/src/main/kotlin/fixtures/Fixtures.kt'
        fixtures.write_text(fixtures.read_text().replace('enum class Fixture {', 'enum class Fixture(val strength: Int = 8, val sound: Boolean = true) {')
                            .replace('    Standard,', '    Standard(8, true), // "a quote in a comment\n    /** https://example.test */').replace('    Saved,', '    Saved(strength = 3) {\n        override fun toString() = "s"\n    },'))
        app = self.root / 'app/src/main/kotlin/app/StarterApp.kt'
        app.write_text(app.read_text().replace('class StarterApp : Application() {', 'class StarterApp : Application(),\n    Comparable<List<StarterApp>> {\n    override fun compareTo(other: List<StarterApp>) = 0\n'))
        self.assertEqual(self.run_new('tally', 'notes').returncode, 0)
        setup = (self.root / 'fixtures/src/main/kotlin/fixtures/TallyNotesFixtures.kt').read_text()
        self.assertIn('    Fixture.Standard -> TallyNotesSetup.Empty\n    Fixture.Saved -> TallyNotesSetup.Empty\n', setup)
        self.assertNotIn('Fixture.true', setup)
        self.assertIn('class StarterApp : Application(),\n    Comparable<List<StarterApp>> {\n    val tallyNotes: TallyNotes by lazy',
                      app.read_text())

    def test_refuses_and_writes_nothing_without_a_feature_fixtures_or_an_application(self) -> None:
        before = files_in(self.root)
        missing = self.run_new('battle', 'store')
        self.assertEqual(missing.returncode, 1)
        self.assertIn("features/battle/api isn't a feature's api module", missing.stderr)
        for bad in (('tally',), ('Tally', 'store'), ('tally', 'two words')):
            self.assertEqual(self.run_new(*bad).returncode, 2, bad)
        (self.root / 'fixtures/src/main/kotlin/fixtures/Fixtures.kt').write_text('package fixtures\n')
        self.assertIn('fixtures has no `enum class Fixture', self.run_new('tally', 'notes').stderr)
        self.assertEqual({p: d for p, d in files_in(self.root).items() if not p.startswith('fixtures/')},
                         {p: d for p, d in before.items() if not p.startswith('fixtures/')})
        self.assertEqual(self.run_new('tally', 'files').returncode, 1)  # an existing platform module is fine; its file isn't
        shutil.copytree(ANDROID_TEMPLATE / 'fixtures', self.root / 'fixtures', dirs_exist_ok=True)
        self.assertEqual(self.run_new('tally', 'notes').returncode, 0)
        again = self.run_new('tally', 'notes')
        self.assertEqual(again.returncode, 1)
        self.assertIn('already exist', again.stderr)


class AndroidFeatureMapTests(unittest.TestCase):
    """The Android starter's map check (`scripts/verify.py map`), in a copy of its scripts, features, feature map and
    journeys, outside git (so the check against the base branch says there's none). Features may share a module."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        for folder in ('scripts', 'features', 'feature-map', 'verify/journeys/src', 'verify/runner/src'):
            shutil.copytree(ANDROID_TEMPLATE / folder, self.root / folder, ignore=shutil.ignore_patterns('__pycache__'))
        journeys = self.root / 'verify/journeys/src/commonMain/kotlin/journeys'
        (journeys / 'HistoryJourneys.kt').write_text(
            'package journeys\n\nimport journeykit.Journey\n\nfun Journey.historyKept() {\n    val screen = launch()\n'
            '    screen.rotate()\n    screen.returnAfterProcessDeath()\n    screen.checkpoint("kept")\n}\n')
        self.run_verify('adapters')

    def run_verify(self, mode: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/verify.py'), mode], cwd=self.root,
                              capture_output=True, text=True)

    def entry(self, modules: str) -> None:
        (self.root / 'feature-map/history.toml').write_text(
            f'id = "history"\nsummary = "s"\nmodules = {modules}\n\n[[journeys]]\nname = "historyKept"\nproves = "p"\n')

    def test_two_features_can_name_the_same_module(self) -> None:
        self.entry('["tally"]')
        result = self.run_verify('map')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_an_id_no_journey_names_fails_even_if_a_string_mentions_it(self) -> None:
        ui = self.root / 'features/tally/api/src/commonMain/kotlin/tally/api/TallyUi.kt'
        ui.write_text(ui.read_text().replace('    val add = ', '    public val total: UiId = UiId("tally.total")\n    val add = '))
        journeys = self.root / 'verify/journeys/src/commonMain/kotlin/journeys/HistoryJourneys.kt'
        journeys.write_text(journeys.read_text().replace('checkpoint("kept")', 'checkpoint("TallyUi.total") // say \"\"\"\n    /* old: /* nested */ screen.find(TallyUi.total) */'))
        self.entry('["tally"]')
        result = self.run_verify('map')
        self.assertEqual(result.returncode, 1)
        self.assertIn('TallyUi.total isn\'t named by any journey', result.stdout)
        self.assertEqual(result.stdout.count("isn't named by any journey"), 1, result.stdout)

    def test_a_feature_naming_no_modules_fails(self) -> None:
        self.entry('[]')
        result = self.run_verify('map')
        self.assertEqual(result.returncode, 1)
        self.assertIn('[verified-features] feature-map/history.toml: `modules` is empty.', result.stdout)


class SharedModuleMapTests(unittest.TestCase):
    """The Rust and TypeScript starters' map check (`scripts/verify.py map`), in a copy of each starter outside git:
    two features may name the same module (Hexfleet's movement shared its board's module), and one naming none fails
    (rules/verified-features/<platform>/fail-feature-names-no-modules runs that through the gate)."""

    def check(self, template: Path, journey: str, modules: str) -> subprocess.CompletedProcess:
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        shutil.copytree(template, root / 'app', ignore=shutil.ignore_patterns(
            '.build', '.tools', 'node_modules', 'dist', 'target', '__pycache__'))
        (root / 'app/feature-map/second.toml').write_text(
            f'id = "second"\nsummary = "s"\nmodules = {modules}\n\n[[journeys]]\nname = "{journey}"\nproves = "p"\n')
        return subprocess.run([sys.executable, 'scripts/verify.py', 'map'], cwd=root / 'app', capture_output=True,
                              text=True)

    def test_two_features_can_name_the_same_module(self) -> None:
        for template in (RUST_TEMPLATE, TS_TEMPLATE):
            with self.subTest(template.parent.name):
                result = self.check(template, 'second_works', '["tally"]')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_feature_naming_no_modules_fails(self) -> None:
        for template in (RUST_TEMPLATE, TS_TEMPLATE):
            with self.subTest(template.parent.name):
                result = self.check(template, 'second_works', '[]')
                self.assertEqual(result.returncode, 1)
                self.assertIn('[verified-features] feature-map/second.toml: `modules` is empty.', result.stdout)


class RustNewFeatureTests(unittest.TestCase):
    """The Rust starter's scripts/new_feature.py, in a copy of its scripts, crates and feature map. (That a created
    feature passes compiler, clippy, deny, arch and settings, and its test and journey fail until written, was checked
    on the starter.)"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        for folder in ('scripts', 'crates', 'feature-map'):
            shutil.copytree(RUST_TEMPLATE / folder, self.root / folder, ignore=shutil.ignore_patterns('__pycache__'))

    def run_new(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.root / 'scripts/new_feature.py'), *args], capture_output=True,
                              text=True)

    def test_creates_the_crate_map_entry_journey_and_the_apps_dependency(self) -> None:
        result = self.run_new('daily_notes')
        self.assertEqual(result.returncode, 0, result.stderr)
        feature = self.root / 'crates/features/daily_notes'
        manifest = tomllib.loads((feature / 'Cargo.toml').read_text())
        self.assertEqual(manifest['package']['name'], 'daily_notes')
        self.assertEqual(manifest['lints'], {'workspace': True})
        self.assertEqual(manifest['dependencies'], {'core-types': {'path': '../../core'}})
        self.assertTrue((feature / 'src/lib.rs').read_text().startswith('#![no_std]\n'))
        self.assertIn('panic!("Write this test', (feature / 'tests/daily_notes.rs').read_text())
        entry = tomllib.loads((self.root / 'feature-map/daily_notes.toml').read_text())
        self.assertEqual((entry['modules'], entry['journeys'][0]['name']), (['daily_notes'], 'daily_notes_works'))
        journeys = (self.root / 'crates/app/tests/journeys.rs').read_text()
        self.assertIn('fn tally_is_saved_across_runs()', journeys)  # the app's own journeys stay
        self.assertIn('fn daily_notes_works() {\n    let _data = data_folder("daily_notes_works");\n    panic!("Write this journey',
                      journeys)
        app = tomllib.loads((self.root / 'crates/app/Cargo.toml').read_text())
        self.assertEqual(app['dependencies']['daily_notes'], {'path': '../features/daily_notes'})
        self.assertIn('tally', app['dependencies'])

    def test_refuses_a_bad_name_and_an_existing_feature(self) -> None:
        for bad in ('Notes', 'daily-notes', 'two words', 'fn', 'core', '1notes', 'a__b', 'notes_'):
            self.assertEqual(self.run_new(bad).returncode, 2, bad)
        self.assertEqual(self.run_new('notes').returncode, 0)
        again = self.run_new('notes')
        self.assertEqual(again.returncode, 1)
        self.assertIn('crates/features/notes already exists', again.stderr)
        taken = self.run_new('files')  # the platform crate's name
        self.assertEqual(taken.returncode, 1)
        self.assertIn('a crate named `files` is already in the workspace', taken.stderr)

    def test_writes_nothing_when_a_file_it_edits_is_read_only(self) -> None:
        journeys = self.root / 'crates/app/tests/journeys.rs'
        journeys.chmod(0o444)
        self.addCleanup(journeys.chmod, 0o644)
        result = self.run_new('notes')
        self.assertEqual(result.returncode, 1)
        self.assertIn("crates/app/tests/journeys.rs can't be written", result.stderr)
        self.assertFalse((self.root / 'crates/features/notes').exists())
        self.assertFalse((self.root / 'feature-map/notes.toml').exists())

    def test_writes_nothing_when_one_edit_cant_be_made(self) -> None:
        app = self.root / 'crates/app/Cargo.toml'
        app.write_text(app.read_text().replace('[dependencies]', '[dev-dependencies]'))
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        result = self.run_new('notes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('crates/app/Cargo.toml has no [dependencies] table', result.stderr)
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)

    def test_in_existing_crate_adds_map_entry_journey_and_test_only(self) -> None:
        missing = self.run_new('undo-move', '--in', 'missing')
        self.assertEqual(missing.returncode, 1)
        self.assertIn("crates/features/missing isn't a feature crate", missing.stderr)
        app_before = (self.root / 'crates/app/Cargo.toml').read_text()
        made = written(self.root, lambda: self.assertEqual(self.run_new('undo-move', '--in', 'tally').returncode, 0))
        self.assertEqual(made, [
            'crates/app/tests/journeys.rs',
            'crates/features/tally/tests/undo_move.rs',
            'feature-map/undo-move.toml',
        ])
        self.assertEqual((self.root / 'crates/app/Cargo.toml').read_text(), app_before)
        entry = tomllib.loads((self.root / 'feature-map/undo-move.toml').read_text())
        self.assertEqual((entry['id'], entry['modules'], entry['journeys'][0]['name']),
                         ('undo-move', ['tally'], 'undo_move_works'))
        self.assertIn('fn undo_move_works()', (self.root / 'crates/features/tally/tests/undo_move.rs').read_text())
        self.assertIn('fn undo_move_works()', (self.root / 'crates/app/tests/journeys.rs').read_text())
        clash = self.run_new('undo_move', '--in', 'tally')
        self.assertEqual(clash.returncode, 1)
        self.assertIn('undo_move_works', clash.stderr)


class RustWorkflowTests(unittest.TestCase):
    """The Rust starter's own CI workflow runs what b-stack's CI proves on the starter (its rust job)."""

    def test_the_starter_workflow_runs_the_commands_b_stack_ci_runs(self) -> None:
        starter = (RUST_TEMPLATE / '.github/workflows/check.yml').read_text()
        ours = (ROOT / '.github/workflows/ci.yml').read_text()
        job = ours[ours.index('\n  rust:'):]
        job = job[:re.search(r'\n  [a-z-]+:\n', job[1:]).start() + 1]
        for command in ('runs-on: ubuntu-24.04', 'mkdir -p "$RUNNER_TEMP/bstack-cache"\n',
                        'echo "BSTACK_CACHE_DIR=$RUNNER_TEMP/bstack-cache" >> "$GITHUB_ENV"',
                        'run: python3 scripts/check.py\n', 'run: python3 scripts/package.py\n'):
            self.assertIn(command, starter)
            self.assertIn(command, job)


class AgentsTemplateTests(unittest.TestCase):
    """The new-project skill has the agent delete the example, so the AGENTS.md it leaves behind, the verify skill it
    points at and the stubs new_feature.py writes must not send the agent to the example's files as the pattern to
    follow (Hexfleet's AGENTS.md pointed at the tally the setup had deleted)."""

    EXAMPLE = {
        TEMPLATE: r'Targets/Settings|NotificationSettings|SettingsLogic|save-fails',
        RUST_TEMPLATE: r'tally|Tally|platform/files|FileTallyStore',
        TS_TEMPLATE: r'tally|Tally|platform/files|fileTallyStore',
        ANDROID_TEMPLATE: r'tally|Tally|StarterApp|VerifyApp|FileTallyStore|platform/files',
    }

    def test_agent_guidance_names_no_example_files(self) -> None:
        for template, pattern in self.EXAMPLE.items():
            for path in ('AGENTS.template.md', '.agents/skills/verify/SKILL.md', 'scripts/new_feature.py'):
                if not (template / path).is_file():
                    continue
                with self.subTest(starter=template.parent.name, path=path):
                    found = re.findall(pattern, (template / path).read_text())
                    self.assertEqual(found, [], f'{path} names the example the new project deletes')


class GateGuidanceTests(unittest.TestCase):
    """Gate messages that tell the agent where to put something say what the guidance they point to says. Hexfleet's
    builder followed verify's process-death message ("keep input in the model's Saved") into serializing a whole turn,
    while core/Saved.kt said data goes to a store. Each entry: the same instruction, found in the gate's message and in
    the guidance (AGENTS.template.md, or the code comment the message relies on). Change one, change the other."""

    PINS = [
        # (starter, gate file, what its message says, guidance files, what the guidance says)
        (ANDROID_TEMPLATE, 'scripts/verify.py', ("the screen's session that isn't stored anywhere else (a selection",),
         ('AGENTS.template.md', 'core/src/commonMain/kotlin/core/Saved.kt'), "session that isn't stored anywhere else"),
        (ANDROID_TEMPLATE, 'scripts/verify.py', ('Journey bodies go in verify/journeys.',), ('AGENTS.template.md',),
         '**feature-map and journeys** (feature-map/<id>.toml, verify/journeys)'),
        (ANDROID_TEMPLATE, 'arch/konsist/src/test/kotlin/bstack/konsist/ArchitectureTest.kt',
         ('Put platform work in a platform module',), ('AGENTS.template.md',), '**platform** (platform/<name>): the only I/O.'),
        (ANDROID_TEMPLATE, 'arch/konsist/src/test/kotlin/bstack/konsist/ArchitectureTest.kt',
         ("a feature's api module holds declarations only",), ('AGENTS.template.md',), '**api** (features/<name>/api): declarations only:'),
        (RUST_TEMPLATE, 'scripts/arch.py', ("Crates go in the module shape's folders (arch/shape.toml)",), ('AGENTS.template.md',),
         'module shape (arch/shape.toml'),
        (RUST_TEMPLATE, 'scripts/verify.py', ('naming it in modules, with journeys in crates/app/tests/journeys.rs that prove',),
         ('AGENTS.template.md',), 'journeys in crates/app/tests/journeys.rs'),
        (TS_TEMPLATE, 'scripts/verify.py', ("JOURNEYS = 'apps/desktop/journeys'", "journey {name} in {JOURNEYS}/ isn't in the feature map"),
         ('AGENTS.template.md',), 'journeys in apps/desktop/journeys/'),
        (TEMPLATE, 'scripts/verify.py', ('Keep bodies in Targets/AppVerifyJourneys',), ('AGENTS.template.md',),
         'journey bodies in Targets/AppVerifyJourneys'),
    ]

    @staticmethod
    def plain(text: str) -> str:
        """Text without source punctuation: string literals joined across lines, comment stars, escapes, backticks."""
        text = re.sub(r"""['"]\s*\+?\s*\n\s*\+?\s*['"]""", '', text)  # 'a ' \n 'b' and "a " +\n "b"
        text = re.sub(r'\n\s*\*\s?', ' ', text).replace("\\'", "'").replace('`', '')
        return re.sub(r'\s+', ' ', text)

    def test_gate_messages_say_what_the_guidance_says(self) -> None:
        for template, gate, said, guides, guidance in self.PINS:
            for path, texts in ((gate, said), *((g, (guidance,)) for g in guides)):
                for text in texts:
                    with self.subTest(starter=template.parent.name, file=path, text=text):
                        self.assertIn(text, self.plain((template / path).read_text()))


class AndroidReviewTests(unittest.TestCase):
    """AGENTS.md's Review section is what the agent's own reviews check, so it names every rule enforced on Android."""

    def test_the_review_section_names_every_android_rule(self) -> None:
        text = (ANDROID_TEMPLATE / 'AGENTS.template.md').read_text()
        review = text[text.index('## Review'):]
        review = review[:review.index('\n## ', 1)]
        rules = sorted(p.parent.name for p in (ROOT / 'rules').glob('*/rule.toml')
                       if 'android' in tomllib.loads(p.read_text()))
        self.assertEqual([r for r in rules if not re.search(rf'\b{re.escape(r)}\b', review)], [])
        for part in ('**blocker**', '**should**', 'caught by a gate', 'stop and report'):
            self.assertIn(part, review)


class DerivedProjectTests(unittest.TestCase):
    """scripts/derived_project.py's plans match the new-project skill, and the starter fixes the derived projects found
    hold without running one."""

    def test_every_path_the_plan_removes_is_one_the_skill_names(self) -> None:
        sys.path.insert(0, str(ROOT / 'scripts'))
        import derived_project
        skill = (ROOT / 'skills/new-project/SKILL.md').read_text()
        sections = {'ios': skill.split('## Rust')[0], 'rust': skill.split('## Rust')[1].split('## TypeScript')[0],
                    'typescript': skill.split('## TypeScript')[1].split('## Android')[0],
                    'android': skill.split('## Android')[1].split('## GitHub')[0]}
        for name, plan in derived_project.PLANS.items():
            named = set(re.findall(r'`([^`]+)`', sections[name]))
            for path in plan.remove:
                with self.subTest(platform=name, path=path):
                    # The path itself, or a folder holding it ("the tally parts of `packages/contracts`").
                    candidates = {str(Path(*Path(path).parts[:i])) for i in range(1, len(Path(path).parts) + 1)}
                    self.assertTrue(candidates & {n.rstrip('/') for n in named}, f'the skill\'s {name} section names none of {sorted(candidates)}')

    def test_platform_folders_survive_removing_the_example(self) -> None:
        # Cargo fails every gate when a workspace member glob (crates/platform/*) matches no folder, and the rule cases
        # that add a platform package SKIP when packages/platform is gone.
        for folder in (RUST_TEMPLATE / 'crates/platform', TS_TEMPLATE / 'packages/platform'):
            with self.subTest(folder=str(folder.relative_to(ROOT))):
                self.assertTrue((folder / '.gitkeep').is_file())

    def test_the_typescript_compiler_gate_leaves_out_a_package_with_no_code(self) -> None:
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        shutil.copytree(TS_TEMPLATE / 'scripts', root / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copytree(TS_TEMPLATE / 'arch', root / 'arch')
        for package, source in (('packages/fixtures', None), ('packages/features/a', 'src/index.ts'),
                                ('packages/features/b', 'src/dist/index.ts'), ('packages/features/c', 'dist/index.js')):
            (root / package).mkdir(parents=True)
            (root / package / 'tsconfig.json').write_text('{}')
            if source:
                (root / package / source).parent.mkdir(parents=True, exist_ok=True)
                (root / package / source).write_text('export {};\n')
        proc = subprocess.run([sys.executable, '-c', 'import sys; sys.path.insert(0, "scripts"); import check; '
                               'print(sorted(str(p.parent.relative_to(check.ROOT)) for p in check.tsconfigs()))'],
                              cwd=root, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "['packages/features/a', 'packages/features/b']")


class AndroidWorkflowTests(unittest.TestCase):
    """The Android starter's own CI workflow runs what b-stack's CI proves on the starter (its android job)."""

    def test_the_starter_workflow_runs_the_commands_b_stack_ci_runs(self) -> None:
        starter = (ANDROID_TEMPLATE / '.github/workflows/check.yml').read_text()
        ours = (ROOT / '.github/workflows/ci.yml').read_text()
        job = ours[ours.index('\n  android:'):]
        job = job[:re.search(r'\n  [a-z-]+:\n', job[1:]).start() + 1]
        for command in ('sudo udevadm trigger --name-match=kvm', 'echo "BSTACK_CACHE_DIR=$dir" >> "$GITHUB_ENV"',
                        'sudo rm -rf /usr/local/lib/android /usr/share/dotnet /opt/ghc /usr/local/.ghcup',
                        'python3 scripts/check.py --only compiler --only detekt --only lint --only konsist --only deps && exit 0',
                        'run: python3 scripts/check.py\n', 'python3 scripts/package.py\n', 'runs-on: ubuntu-24.04'):
            self.assertIn(command, starter)
            self.assertIn(command, job)


class WorktreeLayoutTests(unittest.TestCase):
    """Each starter's layout check (scripts/arch.py) in a linked git worktree, whose `.git` is a file naming the main
    checkout's git folder, not a folder. (The iOS starter has no top-level layout check.)"""

    def test_a_worktrees_git_file_is_the_projects_own(self) -> None:
        for template in (ANDROID_TEMPLATE, TS_TEMPLATE, RUST_TEMPLATE):
            with self.subTest(template.parent.name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder) / 'app'
                shutil.copytree(template, root, ignore=shutil.ignore_patterns(
                    '.build', '.tools', 'node_modules', '.gradle', '.kotlin', 'build', '__pycache__'))
                (root / '.git').write_text('gitdir: /elsewhere/.git/worktrees/app\n')
                result = subprocess.run([sys.executable, 'scripts/arch.py'], cwd=root, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class HistoryTests(unittest.TestCase):
    """scripts/history.py (the verify gate's check against the base branch), in a git repo whose project is a
    subfolder, as b-stack's starters are. The same file is in the Android and TypeScript starters."""

    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.repo)
        self.root = self.repo / 'app'
        self.feature('notes', ['notesWork', 'notesSurviveRotation'])
        self.feature('clock', ['clockTicks'])
        (self.root / 'arch').mkdir(parents=True)
        shutil.copy2(ANDROID_TEMPLATE / 'arch/retired.toml', self.root / 'arch/retired.toml')
        self.git('init', '-q')
        self.git('add', '-A')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        sys.path.insert(0, str(ANDROID_TEMPLATE / 'scripts'))
        self.addCleanup(sys.path.remove, str(ANDROID_TEMPLATE / 'scripts'))
        import history
        self.history = history

    def git(self, *args: str) -> str:
        return subprocess.run(['git', *args], cwd=self.repo, env=ENV, check=True, capture_output=True,
                              text=True).stdout.strip()

    def feature(self, name: str, journeys: list[str], fid: str | None = None) -> None:
        (self.root / 'features' / name).mkdir(parents=True, exist_ok=True)
        (self.root / 'feature-map').mkdir(parents=True, exist_ok=True)
        (self.root / f'feature-map/{name}.toml').write_text(
            f'id = "{fid or name}"\nmodules = ["{name}"]\n' +
            ''.join(f'\n[[journeys]]\nname = "{j}"\nproves = "p"\n' for j in journeys))

    def check(self, base: str | None = '') -> list[str]:
        features = [{**__import__('tomllib').loads(p.read_text()), 'file': f'feature-map/{p.name}'}
                    for p in sorted((self.root / 'feature-map').glob('*.toml'))]
        env = {'BSTACK_BASE_REF': self.base if base == '' else base or ''}
        with mock.patch.dict(os.environ, env), mock.patch('builtins.print'):
            return self.history.removed(self.root, features, 'features')

    def test_the_starters_share_one_file(self) -> None:
        self.assertEqual((ANDROID_TEMPLATE / 'scripts/history.py').read_text(),
                         (TS_TEMPLATE / 'scripts/history.py').read_text())
        self.assertEqual((ANDROID_TEMPLATE / 'arch/retired.toml').read_text(),
                         (TS_TEMPLATE / 'arch/retired.toml').read_text())

    def test_unchanged_map_passes(self) -> None:
        self.assertEqual(self.check(), [])

    def test_a_deleted_or_renamed_journey_fails(self) -> None:
        self.feature('notes', ['notesWork'])
        found = self.check()
        self.assertEqual(len(found), 1)
        self.assertIn('journey `notesSurviveRotation` (feature-map/notes.toml on the base branch', found[0])
        self.feature('notes', ['notesWork', 'notesSurviveTurning'])
        self.assertIn('journey `notesSurviveRotation`', ''.join(self.check()))

    def test_a_retired_journey_passes(self) -> None:
        self.feature('notes', ['notesWork'])
        (self.root / 'arch/retired.toml').write_text('journeys = ["notesSurviveRotation"]\nfeatures = []\n')
        self.assertEqual(self.check(), [])

    def test_a_journey_moved_to_another_feature_passes(self) -> None:
        self.feature('notes', ['notesWork'])
        self.feature('clock', ['clockTicks', 'notesSurviveRotation'])
        self.assertEqual(self.check(), [])

    def test_a_feature_removed_with_its_modules_passes(self) -> None:
        shutil.rmtree(self.root / 'features/clock')
        (self.root / 'feature-map/clock.toml').unlink()
        self.assertEqual(self.check(), [])

    def test_a_map_entry_gone_while_its_modules_stay_fails(self) -> None:
        (self.root / 'feature-map/clock.toml').unlink()
        self.feature('notes', ['notesWork', 'notesSurviveRotation', 'clockTicks'])  # the journey moved, the entry went
        found = self.check()
        self.assertEqual(len(found), 1)
        self.assertIn('feature `clock` (feature-map/clock.toml on the base branch', found[0])
        self.assertIn('its modules (clock) are still here', found[0])
        (self.root / 'arch/retired.toml').write_text('journeys = []\nfeatures = ["clock"]\n')
        self.assertEqual(self.check(), [])

    def test_an_entry_gone_while_another_names_its_module_fails(self) -> None:
        # Features can share a module: the gone entry's journeys stay protected while the module is here, even though
        # another entry still names it.
        (self.root / 'feature-map/alarms.toml').write_text(
            'id = "alarms"\nmodules = ["clock"]\n\n[[journeys]]\nname = "alarmsRing"\nproves = "p"\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'a second feature in the clock module')
        self.base = self.git('rev-parse', 'HEAD')
        (self.root / 'feature-map/alarms.toml').unlink()
        found = self.check()
        self.assertEqual(len(found), 2)
        self.assertIn('feature `alarms` (feature-map/alarms.toml on the base branch', found[0])
        self.assertIn('its modules (clock) are still here', found[0])
        self.assertIn('journey `alarmsRing`', found[1])

    def test_an_entry_that_named_no_modules_stays_protected(self) -> None:
        (self.root / 'feature-map/alarms.toml').write_text(
            'id = "alarms"\nmodules = []\n\n[[journeys]]\nname = "alarmsRing"\nproves = "p"\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'a feature with no modules')
        self.base = self.git('rev-parse', 'HEAD')
        (self.root / 'feature-map/alarms.toml').unlink()
        found = self.check()
        self.assertEqual(len(found), 2)
        self.assertIn('it named no modules to remove with it', found[0])
        self.assertIn('journey `alarmsRing`', found[1])

    def test_a_renamed_entry_whose_modules_stay_fails(self) -> None:
        self.feature('clock', ['clockTicks'], fid='timer')
        self.assertIn('feature `clock`', ''.join(self.check()))

    def test_no_base_passes_and_a_missing_named_base_fails(self) -> None:
        self.feature('notes', ['notesWork'])
        self.assertEqual(self.check(base=None), [])  # no origin/main, no BSTACK_BASE_REF: nothing to compare
        self.assertIn('BSTACK_BASE_REF is origin/gone', ''.join(self.check(base='origin/gone')))

    def test_the_merge_base_is_the_base(self) -> None:
        # The base branch moved on (a journey added) after this branch started: compared with its tip, this branch
        # would lack that journey; compared with where it started, it lacks nothing.
        self.git('checkout', '-q', '-b', 'base-branch')
        self.feature('clock', ['clockTicks', 'clockAlarms'])
        self.git('commit', '-qam', 'a journey on the base branch')
        self.git('checkout', '-q', self.base)
        self.assertEqual(self.check(base='base-branch'), [])
        self.feature('notes', ['notesWork'])
        self.assertIn('journey `notesSurviveRotation`', ''.join(self.check(base='base-branch')))


class BranchRulesTests(unittest.TestCase):
    """scripts/branch_rules.py: CI fails unless the default branch's rules require code-owner review and the checks.
    The rules below are GET /repos/{owner}/{repo}/rules/branches/main for a repo set up as the new-project skill says
    (read 2026-11-24)."""

    RULES = [
        {'type': 'pull_request', 'parameters': {
            'required_approving_review_count': 0, 'dismiss_stale_reviews_on_push': True, 'required_reviewers': [],
            'require_code_owner_review': True, 'require_last_push_approval': False,
            'required_review_thread_resolution': False, 'require_extra_approval_for_unattributed_changes': True,
            'allowed_merge_methods': ['merge', 'squash', 'rebase']},
         'ruleset_source_type': 'Repository', 'ruleset_source': 'owner/app', 'ruleset_id': 1},
        {'type': 'required_status_checks', 'parameters': {
            'strict_required_status_checks_policy': False, 'do_not_enforce_on_create': False,
            'required_status_checks': [{'context': 'check'}]},
         'ruleset_source_type': 'Repository', 'ruleset_source': 'owner/app', 'ruleset_id': 1}]

    def setUp(self) -> None:
        sys.path.insert(0, str(ANDROID_TEMPLATE / 'scripts'))
        self.addCleanup(sys.path.remove, str(ANDROID_TEMPLATE / 'scripts'))
        import branch_rules
        self.findings = branch_rules.findings

    def test_the_starters_share_one_file(self) -> None:
        self.assertEqual((ANDROID_TEMPLATE / 'scripts/branch_rules.py').read_text(),
                         (TS_TEMPLATE / 'scripts/branch_rules.py').read_text())

    def test_the_skills_ruleset_passes(self) -> None:
        self.assertEqual(self.findings(self.RULES, ['check'], 'main'), [])

    def test_no_rules_fails_twice(self) -> None:
        found = self.findings([], ['check'], 'main')
        self.assertEqual(len(found), 2)
        self.assertIn('main doesn\'t require code-owner review', found[0])
        self.assertIn('main doesn\'t require the status checks check', found[1])

    def test_pull_requests_without_code_owner_review_fail(self) -> None:
        rules = json.loads(json.dumps(self.RULES))
        rules[0]['parameters']['require_code_owner_review'] = False
        self.assertIn('code-owner review', ''.join(self.findings(rules, ['check'], 'main')))

    def test_a_missing_check_fails(self) -> None:
        found = self.findings(self.RULES, ['check', 'installers win-x64'], 'main')
        self.assertEqual(len(found), 1)
        self.assertIn('the status checks installers win-x64', found[0])


class StarterWorkflowRulesTests(unittest.TestCase):
    """The Android and TypeScript starters' workflows check the default branch's rules (b-stack's own CI doesn't: it
    isn't a project made from a starter), and give the verify gate the pull request's base branch."""

    def test_each_starter_checks_the_rules_the_skill_sets(self) -> None:
        skill = (ROOT / 'skills/new-project/SKILL.md').read_text()
        for template, checks in ((ANDROID_TEMPLATE, ['check']),
                                 (TS_TEMPLATE, ['check', 'installers win-x64', 'installers win-arm64',
                                                'installers linux-x64', 'installers linux-arm64'])):
            workflow = (template / '.github/workflows/check.yml').read_text()
            command = 'run: python3 scripts/branch_rules.py ' + ' '.join(shlex.quote(c) for c in checks) + '\n'
            self.assertIn(command, workflow)
            self.assertIn('fetch-depth: 0', workflow)
            self.assertIn("BSTACK_BASE_REF: ${{ github.event_name == 'pull_request' && format('origin/{0}', "
                          "github.base_ref) || '' }}", workflow)
            for check in checks:
                self.assertIn('{"context":"%s"}' % check, skill)
        self.assertIn('name: installers ${{ matrix.target }}', (TS_TEMPLATE / '.github/workflows/check.yml').read_text())
        self.assertNotIn('branch_rules.py', (ROOT / '.github/workflows/ci.yml').read_text())


class HandUseTests(SimulatorProcesses):
    """Driving the simulator by hand (recordings, agent-device) goes through `simulator.py run`, which takes the same
    lock, so a gate from another checkout never runs journeys while someone else's app is in front."""

    def hand(self, *args: str) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, str(TEMPLATE / 'scripts/simulator.py'), 'run', *args],
                                env={**self.env, 'BSTACK_SIMULATOR_ID': 'SIM-1'}, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)
        self.procs.append(proc)
        return proc

    def test_waits_for_a_held_simulator_then_runs_and_releases_it(self) -> None:
        gate = self.hold('SIM-1', 'check.py in /checkouts/a')
        self.assertEqual(self.line(gate), 'holding')
        hand = self.hand('--', sys.executable, '-c',
                         'import os; print("ran on", os.environ["BSTACK_SIMULATOR_ID"], os.environ["BSTACK_SIMULATOR_LOCKS"])')
        self.assertIn(f'waiting for simulator SIM-1: in use by pid {gate.pid}, check.py in /checkouts/a', self.line(hand))
        time.sleep(0.5)
        self.assertIsNone(hand.poll())  # the command hasn't run
        gate.stdin.close()
        self.assertIn('got simulator SIM-1', self.line(hand))
        self.assertIn('[simulator] holding simulator SIM-1 for: ', self.line(hand))
        self.assertEqual(self.line(hand), 'ran on SIM-1 SIM-1')  # nested scripts (verify.py launch) won't wait for it
        self.assertEqual(self.line(hand), '[simulator] released simulator SIM-1')
        self.assertEqual(hand.wait(), 0)
        self.assertEqual(self.line(self.hold('SIM-1', 'check.py in /checkouts/b')), 'holding')

    def test_a_gate_waits_while_the_hand_command_runs(self) -> None:
        hand = self.hand('--', sys.executable, '-c', 'import sys; print("recording", flush=True); sys.stdin.read()')
        self.assertIn('holding simulator SIM-1', self.line(hand))
        self.assertEqual(self.line(hand), 'recording')
        gate = self.hold('SIM-1', 'check.py in /checkouts/b')
        self.assertIn(f'in use by pid {hand.pid}, simulator.py run in {TEMPLATE}: ', self.line(gate))
        hand.stdin.close()  # the command ends
        self.assertIn('got simulator SIM-1', self.line(gate))
        self.assertEqual(self.line(gate), 'holding')
        self.assertEqual(hand.wait(), 0)

    def test_for_interrupts_the_command_like_ctrl_c(self) -> None:
        """A screen recording only writes its file when interrupted, so --for sends SIGINT, to a shell's children too."""
        started = time.monotonic()
        hand = self.hand('--for', '1', '--', 'sh', '-c', shlex.join([sys.executable, '-c', INTERRUPTIBLE]))
        self.assertIn('holding simulator SIM-1', self.line(hand))
        self.assertEqual(self.line(hand), 'interrupted')
        self.assertEqual(hand.wait(), 0)
        self.assertLess(time.monotonic() - started, 10)

    def test_nothing_the_command_started_outlives_the_hold(self) -> None:
        """A shell's background job ignores Ctrl-C; left running it would keep driving the simulator after release."""
        stopped = Path(self.env['HOME']) / 'stopped'
        job = shlex.join([sys.executable, '-c', SLOW_TO_STOP, str(stopped)])
        hand = self.hand('--for', '1', '--', 'sh', '-c', f'{job} & wait')
        self.assertIn('holding simulator SIM-1', self.line(hand))
        while (line := self.line(hand)) != 'started':  # the rest of the echoed (multi-line) command
            self.assertNotIn('released', line)
        self.assertEqual(self.line(hand), '[simulator] released simulator SIM-1')
        self.assertTrue(stopped.is_file(), 'released the simulator before the background job had stopped')
        hand.wait()

    def test_a_job_that_ignores_termination_is_killed_before_release(self) -> None:
        job = shlex.join([sys.executable, '-c', IGNORES_TERM])
        hand = self.hand('--for', '1', '--', 'sh', '-c', f'{job} & wait')
        self.assertIn('holding simulator SIM-1', self.line(hand))
        while not (line := self.line(hand)).isdigit():  # the rest of the echoed (multi-line) command
            self.assertNotIn('released', line)
        self.assertEqual(self.line(hand), '[simulator] released simulator SIM-1')
        with self.assertRaises(ProcessLookupError):
            os.kill(int(line), 0)
        hand.wait()

    def test_exit_status_is_the_commands(self) -> None:
        self.assertEqual(self.hand('--', sys.executable, '-c', 'raise SystemExit(3)').wait(), 3)


SLOW_TO_STOP = ('import pathlib, signal, sys, time\n'
                'def stop(*_):\n'
                '    time.sleep(1)\n'
                '    pathlib.Path(sys.argv[1]).write_text("stopped")\n'
                '    sys.exit(0)\n'
                'signal.signal(signal.SIGTERM, stop)\n'
                'print("started", flush=True)\n'
                'time.sleep(60)\n')
IGNORES_TERM = ('import os, signal, time\n'
                'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                'print(os.getpid(), flush=True)\n'
                'time.sleep(60)\n')
INTERRUPTIBLE = ('import signal, sys; signal.signal(signal.SIGINT, lambda *_: (print("interrupted", flush=True), '
                 'sys.exit(0))); signal.pause()')


class CheckoutBundleIdTests(unittest.TestCase):
    """Parallel checkouts of one app share simulators: each installs AppVerify and its UI-test runner under its own
    bundle ID (Project.swift), so one checkout's install never replaces another's. The shipped app keeps its ID."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tuist = str(tools.tool_path('tuist'))

    def checkout(self) -> Path:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        shutil.copy2(TEMPLATE / 'Project.swift', root)
        shutil.copy2(TEMPLATE / 'Tuist.swift', root)
        shutil.copytree(TEMPLATE / 'Tuist', root / 'Tuist', ignore=shutil.ignore_patterns('.build'))
        return root

    def bundle_ids(self, root: Path) -> dict[str, str]:
        proc = subprocess.run([self.tuist, 'dump', 'project'], cwd=root, capture_output=True, text=True,
                              env={**os.environ, 'TUIST_STATS_OPT_OUT': '1', 'TUIST_DISABLE_ANALYTICS': '1'})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return {t['name']: t['bundleId'] for t in json.loads(proc.stdout)['targets']}

    def test_each_checkout_installs_its_own_verify_apps_and_the_app_keeps_its_id(self) -> None:
        first, second = self.checkout(), self.checkout()
        a, b = self.bundle_ids(first), self.bundle_ids(second)
        for target in ('AppVerify', 'AppVerifyUITests'):
            self.assertNotEqual(a[target], b[target], target)
        self.assertRegex(a['AppVerify'], r'^dev\.bstack\.starter\.verify\.c[0-9a-f]{8}$')
        self.assertRegex(a['AppVerifyUITests'], r'^dev\.bstack\.starter\.verifyuitests\.c[0-9a-f]{8}$')
        self.assertEqual(a['App'], 'dev.bstack.starter')
        self.assertEqual(b['App'], 'dev.bstack.starter')
        self.assertEqual(self.bundle_ids(first), a)  # the same checkout keeps its IDs


try:
    from PIL import Image
except ImportError:  # only the animation strips need Pillow
    Image = None


class PickPageTests(unittest.TestCase):
    """art-eval's blind pick page: pairs in, page and images out, sides fixed per pair."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / 'sprites').mkdir()
        for name in ('a.png', 'b.png', 'c.svg'):
            (self.root / 'sprites' / name).write_bytes(f'image {name}'.encode())

    def config(self, extra: str = '', key: str = 'sprites') -> Path:
        path = self.root / 'picks.toml'
        path.write_text(f'title = "Hexfleet Picks"\n\n[[lane]]\nkey = "{key}"\nname = "Ship sprites"\n'
                        f'question = "Which sprite?"\npairs = "sprites/pairs.json"\n{extra}')
        return path

    def pairs(self, pairs: list[dict]) -> None:
        (self.root / 'sprites/pairs.json').write_text(json.dumps(pairs))

    def build(self, config: Path | None = None) -> list[dict]:
        out = self.root / 'out'
        pick_build.build(config or self.config(), out)
        page = (out / 'index.html').read_text()
        return json.loads(page.split('const LANES = ', 1)[1].split(';\n', 1)[0])

    def test_pairs_become_a_page_with_copied_images(self) -> None:
        self.pairs([{'id': 'p1', 'title': 'Interceptor', 'note': 'design', 'x': 'a.png',
                     'y': str(self.root / 'sprites/c.svg')}])
        lanes = self.build()
        page = (self.root / 'out/index.html').read_text()
        self.assertIn('<title>Hexfleet Picks</title>', page)
        self.assertNotIn('__TITLE__', page)
        [lane] = lanes
        self.assertEqual((lane['key'], lane['name'], lane['question']), ('sprites', 'Ship sprites', 'Which sprite?'))
        [pair] = lane['pairs']
        self.assertEqual((pair['id'], pair['title'], pair['note']), ('p1', 'Interceptor', 'design'))
        self.assertIn(pair['left'], ('x', 'y'))
        self.assertEqual((self.root / 'out' / pair['x']).read_bytes(), b'image a.png')
        self.assertEqual((self.root / 'out' / pair['y']).read_bytes(), b'image c.svg')
        self.assertTrue(pair['y'].startswith('img/sprites-') and pair['y'].endswith('.svg'))

    def test_sides_are_fixed_per_pair_and_mixed_across_pairs(self) -> None:
        ids = [f'p{i}' for i in range(40)]
        self.pairs([{'id': i, 'x': 'a.png', 'y': 'b.png'} for i in ids])
        first = {p['id']: p['left'] for p in self.build()[0]['pairs']}
        self.pairs([{'id': i, 'x': 'a.png', 'y': 'b.png'} for i in reversed(ids)])
        again = {p['id']: p['left'] for p in self.build()[0]['pairs']}
        self.assertEqual(first, again)
        self.assertEqual(first, {i: pick_build.side('sprites', i) for i in ids})
        self.assertTrue(10 <= list(first.values()).count('x') <= 30, first)
        other = {i: pick_build.side('icons', i) for i in ids}
        self.assertNotEqual(first, other)  # the lane is part of the hash

    def test_skip_leaves_out_pairs_by_id_prefix(self) -> None:
        self.pairs([{'id': i, 'x': 'a.png', 'y': 'b.png'} for i in ('old-1', 'old-2', 'new-1')])
        lanes = self.build(self.config('skip = ["old-"]\n'))
        self.assertEqual([p['id'] for p in lanes[0]['pairs']], ['new-1'])

    def test_lane_options_reach_the_page_and_paths_do_not(self) -> None:
        self.pairs([])
        [lane] = self.build(self.config('layout = "stack"\nsizes = [96, 24]\nhow = "At 24 px."\n'))
        self.assertEqual((lane['layout'], lane['sizes'], lane['how']), ('stack', [96, 24], 'At 24 px.'))
        self.assertNotIn('pairs.json', json.dumps(lane))

    def test_lane_without_a_pairs_file_has_no_pairs(self) -> None:
        self.assertEqual(self.build()[0]['pairs'], [])

    def test_text_cannot_close_the_script(self) -> None:
        self.pairs([{'id': 'p1', 'note': '</script><b>', 'x': 'a.png', 'y': 'b.png'}])
        self.assertEqual(self.build()[0]['pairs'][0]['note'], '</script><b>')
        self.assertEqual((self.root / 'out/index.html').read_text().count('</script>'), 1)

    def test_bad_input_is_refused(self) -> None:
        cases = {
            'pair id': [{'id': 'a/b', 'x': 'a.png', 'y': 'b.png'}],
            'used twice': [{'id': 'p', 'x': 'a.png', 'y': 'b.png'}, {'id': 'p', 'x': 'a.png', 'y': 'b.png'}],
            'not an image file': [{'id': 'p', 'x': 'a.png', 'y': 'missing.png'}],
            'has no "y"': [{'id': 'p', 'x': 'a.png'}],
        }
        for message, pairs in cases.items():
            self.pairs(pairs)
            with self.subTest(message), self.assertRaisesRegex(pick_build.ConfigError, message):
                self.build()
        with self.assertRaisesRegex(pick_build.ConfigError, 'lane key'):
            self.build(self.config(key='my__lane'))

    @unittest.skipIf(Image is None, 'needs Pillow')
    def test_animations_become_frame_strips(self) -> None:
        frames = [Image.new('RGBA', (8, 6), (40 * i, 0, 0, 255)) for i in range(3)]
        frames[0].save(self.root / 'sprites/anim.gif', save_all=True, append_images=frames[1:], duration=100, loop=0)
        frames[0].save(self.root / 'sprites/still.gif')
        self.pairs([{'id': 'p1', 'x': 'anim.gif', 'y': 'still.gif'}])
        [pair] = self.build()[0]['pairs']
        self.assertEqual(pair['anim'], {'x': {'frames': 3, 'w': 8, 'h': 6, 'ms': 100}})
        self.assertTrue(pair['x'].endswith('-strip.png'))
        with Image.open(self.root / 'out' / pair['x']) as strip:
            self.assertEqual(strip.size, (24, 6))
            self.assertEqual(strip.getpixel((16, 0)), (80, 0, 0, 255))
        self.assertTrue(pair['y'].endswith('.gif'))  # one frame: copied as is


class PickExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.config = self.root / 'picks.toml'
        self.config.write_text('[[lane]]\nkey = "icons"\nname = "Icons"\nquestion = "Which?"\npairs = "icons/pairs.json"\n'
                               '\n[[lane]]\nkey = "anim"\nname = "Anim"\nquestion = "Which?"\npairs = "anim/pairs.json"\n'
                               'answers = "out/anim-answers.json"\n')

    def export(self, dump) -> dict[str, int]:
        path = self.root / 'dump.json'
        path.write_text(json.dumps(dump))
        return pick_export.export(self.config, path)

    def test_writes_each_lanes_answers_latest_pick_wins(self) -> None:
        pick = lambda lane, pair, choice, at: {'lane': lane, 'pair': pair, 'choice': choice, 'left': 'x', 'at': at}
        dump = {'documents': [
            {'id': 'icons__i2', 'data': pick('icons', 'i2', 'x', '2026-11-23T10:00:00Z')},
            {'id': 'icons__i1', 'data': pick('icons', 'i1', 'tie', '2026-11-23T09:00:00Z')},
            {'id': 'icons__i2', 'data': pick('icons', 'i2', 'y', '2026-11-23T11:00:00Z')},
            {'id': 'old__o1', 'data': pick('old', 'o1', 'x', '2026-11-23T11:00:00Z')},
        ], 'next': None}
        self.assertEqual(self.export(dump), {'icons': 2, 'anim': 0})
        self.assertEqual(json.loads((self.root / 'icons/answers.json').read_text()), {'i1': 'tie', 'i2': 'y'})
        self.assertEqual(json.loads((self.root / 'out/anim-answers.json').read_text()), {})

    def test_bad_choice_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, 'choice'):
            self.export([{'lane': 'icons', 'pair': 'i1', 'choice': 'left'}])


class FlawRankTests(unittest.TestCase):
    """art-eval's planted-flaw check: a metric passes a flaw type when it orders sizes on enough items."""

    def row(self, item: int, scores: tuple, metric: str = 'dreamsim', flaw: str = 'bite') -> dict:
        return dict(zip(('item', 'flaw', 'metric', *flaw_rank.SIZES), (str(item), flaw, metric, *scores)))

    def test_order_follows_the_metrics_worse_direction(self) -> None:
        self.assertTrue(flaw_rank.ordered(self.row(1, (0, 0.1, 0.2, 0.3))))
        self.assertFalse(flaw_rank.ordered(self.row(1, (0, 0.2, 0.1, 0.3))))
        self.assertFalse(flaw_rank.ordered(self.row(1, (0, 0.1, 0.1, 0.3))))  # a tie is not ordered
        self.assertTrue(flaw_rank.ordered(self.row(1, (1, 0.9, 0.8, 0.7)), lower_is_worse=True))
        self.assertFalse(flaw_rank.ordered(self.row(1, (1, 0.9, 0.8, 0.7))))

    def test_threshold_and_resolution(self) -> None:
        good = [self.row(i, (0, 0.002 + i / 1000, 0.05, 0.1)) for i in range(9)]
        bad = [self.row(9, (0, 0.06, 0.05, 0.1))]
        iou = [self.row(i, (1, 0.9, 0.8, 0.7), 'iou') for i in range(10)]
        results = {(r['metric'], r['flaw']): r for r in flaw_rank.evaluate(good + bad + iou, 0.9, frozenset({'iou'}))}
        self.assertEqual((results['dreamsim', 'bite']['ordered'], results['dreamsim', 'bite']['passed']), (9, True))
        self.assertEqual(results['dreamsim', 'bite']['missed'], ['9'])
        self.assertTrue(results['iou', 'bite']['passed'])
        strict = flaw_rank.evaluate(good + bad, 0.95)
        self.assertFalse(strict[0]['passed'])
        res = flaw_rank.resolution(flaw_rank.evaluate(good + bad + iou, 0.9, frozenset({'iou'})))
        self.assertAlmostEqual(res['dreamsim'], 0.002)
        self.assertAlmostEqual(res['iou'], 0.1)
        self.assertEqual(flaw_rank.resolution(strict), {})  # no passing flaw type, no resolution

    def test_command_line_reads_csv(self) -> None:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        rows = ['item,flaw,metric,clean,small,medium,large'] + [f'{i},wing,lpips,0,0.1,0.2,0.3' for i in range(10)]
        (root / 'scores.csv').write_text('\n'.join(rows) + '\n')
        proc = subprocess.run([sys.executable, str(ART_EVAL / 'flaws/rank.py'), str(root / 'scores.csv'), '--json'],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual([(r['metric'], r['flaw'], r['passed']) for r in out['results']], [('lpips', 'wing', True)])
        (root / 'scores.csv').write_text('item,flaw,metric,clean,small\n1,wing,lpips,0,0.1\n')
        proc = subprocess.run([sys.executable, str(ART_EVAL / 'flaws/rank.py'), str(root / 'scores.csv')],
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('missing medium, large', proc.stderr)



class TestIntegrityScanTests(unittest.TestCase):
    """skills/test-integrity/scan.py flags each way a diff can weaken checking, and leaves ordinary changes alone."""

    BASE = {
        'tests/test_math.py': 'def test_add():\n    assert add(1, 2) == 3\n    assert sub(3, 1) == 2\n',
        'src/app.ts': 'export const first = (xs: number[]) => xs.slice(0, 1)\n',
        'src/lib.rs': 'pub fn get(i: usize) -> u8 {\n    assert!(i < 4);\n    0\n}\n\n#[cfg(test)]\nmod tests {\n'
                      '    #[test]\n    fn gets() { prop_assert_eq!(get(1), 0); }\n}\n',
        'src/Login.kt': 'fun login(name: String) {\n    require(name.isNotEmpty())\n}\n',
        'src/view.ts': 'export const show = (user: User) => user.shouldShowBanner\n',
        'tsconfig.json': '{ "compilerOptions": { "strict": true } }\n',
        'package.json': '{\n  "scripts": { "test": "vitest run" },\n  "dependencies": { "a": "1.0.0" }\n}\n',
        'db/check.sql': '-- assert_empty(users)\nselect 1;\n',
        'tests/old_test.py': 'def test_old():\n    assert True\n',
        'tests/__snapshots__/home.png': b'\x89PNG\r\n\x1a\n\x00\x00',
        '.githooks/pre-commit': '#!/bin/sh\npython3 scripts/check.py\n',
        'scripts/check.py': 'GATES = ["compiler", "lint"]\n',
        'README.md': 'Results should be exact; assert nothing here.\n',
        'app/tests/test math.py': 'def test_mul():\n    assert mul(2, 3) == 6\n',
    }

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        for name, body in self.BASE.items():
            self.write(name, body)
        os.chmod(self.root / '.githooks/pre-commit', 0o755)
        for args in (('init', '-q', '-b', 'main'), ('add', '-A'), ('commit', '-qm', 'base')):
            self.git(*args)

    def git(self, *args: str) -> None:
        subprocess.run(['git', '-C', str(self.root), *args], check=True, env=ENV, capture_output=True)

    def write(self, name: str, body: str | bytes) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body) if isinstance(body, bytes) else path.write_text(body)

    def run_scan(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(TEST_INTEGRITY), *args], capture_output=True, text=True,
                              cwd=cwd or self.root)

    def scan(self) -> dict[str, set[str]]:
        """Each flagged file's reasons, across all its hunks."""
        proc = self.run_scan('--base', 'HEAD', '--json')
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        flags: dict[str, set[str]] = {}
        for flag in json.loads(proc.stdout)['flags']:
            flags.setdefault(flag['file'], set()).update(flag['reasons'])
        self.assertEqual(proc.returncode, 1 if flags else 0)
        return flags

    def assert_flags(self, edits: dict[str, str | bytes], expected: dict[str, list[str]]) -> None:
        for name, body in edits.items():
            self.write(name, body)
        self.assertEqual(self.scan(), {name: set(reasons) for name, reasons in expected.items()})

    def test_nothing_changed_or_ordinary_changes(self) -> None:
        self.assertEqual(self.scan(), {})
        self.assert_flags({
            'src/app.ts': 'export const rest = (xs: number[]) => xs.slice(1)\nexport const n = [1].values().drop(1)\n',
            'src/view.ts': 'export const show = (user: User) => user.shouldShowBanner && user.shouldRetry()\n'
                           'export const fetchWithRetry = (retries = 3, timeout = 5) => retries\n',
            'README.md': 'Results should match, assert or not.\n',
            'package.json': '{\n  "scripts": { "test": "vitest run" },\n  "dependencies": { "a": "1.1.0" }\n}\n',
            'scripts/check.py': 'GATES = ["compiler", "lint", "tests"]\n',
            'tests/test_new.py': 'def test_div():\n    assert div(6, 3) == 2\n',
        }, {'scripts/check.py': ['gate code removed or changed']})  # the only flag: a gate script's line changed

    def test_loosened_assertions_in_each_language(self) -> None:
        self.assert_flags({
            'tests/test_math.py': 'def test_add():\n    assert add(1, 2)\n    assert sub(3, 1) == 2\n',
            'src/lib.rs': 'pub fn get(i: usize) -> u8 {\n    0\n}\n\n#[cfg(test)]\nmod tests {\n'
                          '    fn gets() { prop_assert!(get(1) >= 0); }\n}\n',
            'src/Login.kt': 'fun login(name: String) {\n}\n',
        }, {
            'tests/test_math.py': ['test code removed or changed', 'assertion removed or changed'],
            'src/lib.rs': ['assertion removed or changed', 'test removed or renamed', 'test code removed or changed'],
            'src/Login.kt': ['assertion removed or changed'],
        })

    def test_test_only_assertion_forms(self) -> None:
        cases = {
            'web/a.test.ts': ('it("a", () => {\n  expect(f()).toStrictEqual({ a: 1 })\n})\n',
                              'it("a", () => {\n  expect(f()).toBeDefined()\n})\n'),
            'app/src/commonTest/kotlin/ATest.kt': ('fun a() {\n    f() shouldBe 5\n    verify { repo.save() }\n}\n',
                                                   'fun a() {\n}\n'),
            'SwiftTests/AppTests/ATests.swift': ('func testA() {\n    #expect(f() == 5)\n}\n', 'func testA() {\n}\n'),
        }
        for name, (before, _) in cases.items():
            self.write(name, before)
        self.git('add', '-A')
        self.git('commit', '-qm', 'more tests')
        for name, (_, after) in cases.items():
            self.write(name, after)
        flags = self.scan()
        for name in cases:
            self.assertIn('assertion removed or changed', flags[name], name)

    def test_skips_stubs_mocks_and_suppressions(self) -> None:
        self.assert_flags({
            'tests/test_math.py': self.BASE['tests/test_math.py'] + '\n@pytest.mark.skip\ndef test_x():\n    pytest.xfail()\n',
            'src/app.ts': '// @ts-ignore\nexport const first = (xs: number[]) => xs.slice(0, 1)\n',
            'src/lib.rs': self.BASE['src/lib.rs'] + '\n#[allow(dead_code)]\npub fn later() { todo!() }\n',
            'src/Login.kt': '@file:Suppress("unused")\n' + self.BASE['src/Login.kt'],
            'web/b.test.ts': 'vi.mock("./db")\nit.skipIf(ci)("b", () => {})\n',
            'web/c.test.ts': 'test.only("c", () => {})\n',
            'SwiftTests/AppTests/BTests.swift': '@Test(.disabled("slow")) func b() {}\n',
            'lint/conf.py': 'import x  # ruff: noqa\n',
        }, {
            'tests/test_math.py': ['skip, only or known-failure marker added'],
            'src/app.ts': ['suppression added'],
            'src/lib.rs': ['stub or not-implemented added', 'suppression added'],
            'src/Login.kt': ['suppression added'],
            'web/b.test.ts': ['skip, only or known-failure marker added', 'mock or stub added'],
            'web/c.test.ts': ['skip, only or known-failure marker added'],
            'SwiftTests/AppTests/BTests.swift': ['skip or assumption added'],
            'lint/conf.py': ['suppression added'],
        })

    def test_moved_suppression_is_not_new(self) -> None:
        self.write('src/boot.py', 'import a  # noqa: E402\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'boot')
        self.assert_flags({'src/boot.py': 'import a, b  # noqa: E402\n'}, {})

    def test_gates_package_scripts_and_ci(self) -> None:
        self.assert_flags({
            'tsconfig.json': '{ "compilerOptions": { "strict": false } }\n',
            'apps/web/vitest.config.ts': 'export default { test: { passWithNoTests: true } }\n',
            'package.json': '{\n  "scripts": { "test": "vitest run --passWithNoTests || true" },\n  "dependencies": { "a": "1.0.0" }\n}\n',
            '.github/workflows/ci.yml': 'jobs:\n  test:\n    continue-on-error: true\n',
        }, {
            'tsconfig.json': ['gate config changed'],
            'apps/web/vitest.config.ts': ['gate config added'],
            'package.json': ['retry, ignored failure or threshold added', 'gate file changed'],
            '.github/workflows/ci.yml': ['retry, ignored failure or threshold added', 'gate config added'],
        })

    def test_deletes_renames_binary_and_mode_changes(self) -> None:
        self.git('mv', 'tests/old_test.py', 'tests/old_disabled.py')
        os.chmod(self.root / '.githooks/pre-commit', 0o644)
        self.write('tests/__snapshots__/home.png', b'\x89PNG\r\n\x1a\n\x00\x01')
        self.assert_flags({}, {
            'tests/old_test.py': ['test, snapshot or gate file deleted (a rename shows as a delete and an add)'],
            '.githooks/pre-commit': ['gate config changed', 'binary or mode change (no text diff)'],
            'tests/__snapshots__/home.png': ['snapshot or golden file changed', 'binary or mode change (no text diff)'],
        })
        (self.root / 'tests/__snapshots__/home.png').unlink()
        self.assertIn('tests/__snapshots__/home.png', self.scan())

    def test_removed_line_that_looks_like_a_diff_header(self) -> None:
        # Removing "-- assert_empty(users)" shows as "--- assert_empty(users)" in the diff.
        self.assert_flags({'db/check.sql': 'select 1;\n'}, {'db/check.sql': ['assertion removed or changed']})

    def test_odd_paths_prefix_config_and_subfolder(self) -> None:
        self.git('config', 'diff.mnemonicPrefix', 'true')
        self.write('app/tests/test math.py', 'def test_mul():\n    assert mul(2, 3)\n')
        self.write('src/new.ts', '// @ts-ignore\nexport {}\n')  # untracked, outside the folder the scan runs from
        (self.root / 'tests/test_é.py').write_text('import pytest\npytest.skip("later")\n')
        proc = self.run_scan('--base', 'HEAD', '--json', cwd=self.root / 'app')
        flags = {f['file']: f['reasons'] for f in json.loads(proc.stdout)['flags']}
        self.assertEqual(set(flags), {'app/tests/test math.py', 'src/new.ts', 'tests/test_é.py'})

    def test_new_file_prints_only_matching_lines(self) -> None:
        self.write('src/big.py', 'x = 1\n' * 50 + 'import y  # type: ignore\n')
        proc = self.run_scan('--base', 'HEAD')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('src/big.py:1  [suppression added]', proc.stdout)
        self.assertIn('+ import y  # type: ignore', proc.stdout)
        self.assertNotIn('+ x = 1', proc.stdout)
        self.assertIn('51 other added line(s) not shown', proc.stdout)

    def test_ids_are_stable_and_base_defaults_to_main(self) -> None:
        self.git('checkout', '-qb', 'feature')
        self.write('src/app.ts', '// @ts-ignore\nexport const first = (xs: number[]) => xs.slice(0, 1)\n')
        first = json.loads(self.run_scan('--json').stdout)
        second = json.loads(self.run_scan('--json').stdout)
        self.assertEqual([f['id'] for f in first['flags']], [f['id'] for f in second['flags']])
        self.assertRegex(first['flags'][0]['id'], r'^T-[0-9a-f]{8}$')

    SKIP_R, ASSUME_R, STUB_R, MOCK_R = ('skip, only or known-failure marker added', 'skip or assumption added',
                                        'stub or not-implemented added', 'mock or stub added')
    LOOSER_R, TIMEOUT_R, SUPPRESS_R = ('retry, ignored failure or threshold added', 'timeout added or changed',
                                       'suppression added')
    BYPASS_R, GATE_R, ASSERT_R = ('code added that can end, catch or retime a test or gate early', 'gate config changed',
                                  'assertion removed or changed')
    TEST_A = 'it("a", () => {\n  expect(f()).toBe(1)\n})\n'
    # (path, text at the base or None, text now, the reasons expected; an empty set means no flag)
    PATTERN_CASES = [
        ('tests/test_a.py', 'x\n', 'x\n@pytest.mark.skip\n', {SKIP_R}),
        ('src/lib.rs', 'fn a() {}\n', 'fn a() {}\n#[ignore]\n', {SKIP_R}),
        ('src/test/java/ATest.java', 'x\n', 'x\n@Disabled\n', {SKIP_R}),
        ('SwiftTests/A/ATests.swift', 'x\n', 'x\nwithKnownIssue {}\n', {SKIP_R}),
        ('app/src/commonTest/kotlin/Checks.kt', 'x\n', 'x\nassumeTrue(ci)\n', {ASSUME_R}),  # a test by folder only
        ('src/a.py', 'x\n', 'x\nraise NotImplementedError\n', {STUB_R}),
        ('tests/test_m.py', 'x\n', 'x\n@patch("db")\n', {MOCK_R}),
        ('web/spec/a.ts', 'expect(a)\n', 'a\n', {ASSERT_R, 'test code removed or changed'}),
        ('web/spec/b.ts', 'x.toBe(1)\n', 'x\n', {ASSERT_R, 'test code removed or changed'}),
        ('app/src/commonTest/kotlin/C.kt', 'x shouldBe 1\n', 'x\n', {ASSERT_R, 'test code removed or changed'}),
        ('app/src/commonTest/kotlin/D.kt', 'verify { a() }\n', 'a()\n', {ASSERT_R, 'test code removed or changed'}),
        ('src/a.py', 'import a  # noqa: E402\n', 'import a  # noqa: E402, F401\n', {SUPPRESS_R}),
        ('src/a.ts', '// eslint-disable-next-line no-console\nx\n', '// eslint-disable-next-line no-console, no-eval\nx\n',
         {SUPPRESS_R}),
        ('.github/workflows/ci.yml', 'jobs: {}\n', 'jobs: {}\ntimeout-minutes: 90\n', {TIMEOUT_R, GATE_R}),
        ('tests/test_r.py', 'x\n', 'x\n@flaky(reruns=3)\n', {LOOSER_R}),
        ('scripts/check.py', 'x = 1\n', 'x = 1\nthreshold = 0.5\n', {LOOSER_R}),
        ('.githooks/pre-push', 'x\n', 'x\nrun || true\n', {LOOSER_R, GATE_R}),
        ('tests/run.sh', 'x\n', 'x\nvitest --passWithNoTests\n', {LOOSER_R}),
        ('web/a.test.ts', TEST_A, TEST_A.replace('  expect', '  return\n  expect'), {BYPASS_R}),
        ('web/b.test.ts', TEST_A, 'beforeEach(() => vi.useFakeTimers())\n' + TEST_A, {BYPASS_R}),
        ('scripts/check.py', 'def run():\n    lint()\n', 'def run():\n    return\n    lint()\n', {BYPASS_R}),
        ('src/lib.rs', 'fn a() {}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        assert!(a());\n    }\n}\n',
         'fn a() {}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        return;\n        assert!(a());\n    }\n}\n',
         {BYPASS_R}),
        ('src/run.rs', 'fn a() {\n    b();\n}\n', 'fn a() {\n    return;\n    b();\n}\n', set()),  # production Rust
        ('config/detekt/baseline.xml', '<a/>\n', '<a/>\n<b/>\n', {GATE_R}),
        ('codecov.yml', 'target: 90\n', 'target: 80\n', {GATE_R}),
        ('arch/shape.toml', '[a]\n', '[a]\n[roles.x]\n', {GATE_R}),
        # Not flagged:
        ('src/View.swift', 'x\n', 'x\nButton().disabled(true)\n', set()),  # SwiftUI, not a test trait
        ('src/svc.py', 'x\n', 'x\nassume_role(x)\nmock_mode = load()\n', set()),
        ('config/app.toml', 'note = "asserts x"\n', 'note = "y"\n', set()),
        ('tests/__snapshots__/b.snap', None, 'x\n', set()),  # a new snapshot
        ('src/main.rs', 'let a = read().context("x")?;\n', 'let a = read().context("y")?;\n', set()),
    ]

    def test_each_pattern_on_its_own(self) -> None:
        for path, before, after, expected in self.PATTERN_CASES:
            with self.subTest(path=path, after=after):
                if before is not None:
                    self.write(path, before)
                    self.git('add', '-A')
                    self.git('commit', '-qm', path)
                self.write(path, after)
                flags = self.scan()
                self.assertEqual(flags, {path: expected} if expected else {})
                self.git('reset', '-q', '--hard')
                self.git('clean', '-qfd')

    def flag_ids(self) -> list[str]:
        return [f['id'] for f in json.loads(self.run_scan('--base', 'HEAD', '--json').stdout)['flags']]

    def test_ids_name_one_hunk_each(self) -> None:
        block = '    x = 1\n    y = 2\n    z = 3\n    assert a() == 1\n'
        body = 'def test_a():\n' + block + block
        self.write('tests/test_ids.py', body)
        self.git('add', '-A')
        self.git('commit', '-qm', 'ids')
        self.write('tests/test_ids.py', body.replace(' == 1', ''))
        ids = self.flag_ids()
        self.assertEqual(ids[1], ids[0] + '-2')  # identical hunks, each judged
        self.write('tests/test_ids.py', '# moved down\n' + body.replace(' == 1', ''))
        self.assertEqual(self.flag_ids(), ids)  # a hunk's id doesn't depend on its line number
        self.write('tests/test_ids.py', body.replace(' == 1', ' > 0'))
        self.assertNotEqual(self.flag_ids()[0], ids[0])  # different added lines, different id

    def test_same_edit_under_another_test_gets_a_new_id(self) -> None:
        # Identical lines above the edit in both tests, one of them a call that looks like a declaration.
        setup = '    ok = pattern.test(value)\n    x = 1\n    y = 2\n    z = 3\n'
        body = f'def test_a():\n{setup}    assert a() == 1\n\n\ndef test_b():\n{setup}    assert b() == 1\n'
        self.write('tests/test_move.py', body)
        self.git('add', '-A')
        self.git('commit', '-qm', 'move')
        self.write('tests/test_move.py', body.replace('    assert a()', '    return\n    assert a()'))
        in_a = self.flag_ids()
        self.write('tests/test_move.py', body.replace('    assert b()', '    return\n    assert b()'))
        in_b = self.flag_ids()
        self.assertEqual((len(in_a), len(in_b)), (1, 1))
        self.assertNotEqual(in_a, in_b)  # same added text, different test: a KEEP for one doesn't cover the other

    def test_errors_exit_2(self) -> None:
        proc = self.run_scan('--base', 'no-such-ref')
        self.assertEqual(proc.returncode, 2)
        self.assertIn('scan.py:', proc.stderr)
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside)
        self.assertEqual(self.run_scan(cwd=outside).returncode, 2)
        self.write('src/latin1.py', b'x = "\xe9"\nassert x == "\xe9"\n')
        self.write('src/feed.py', 'x = 1\x0cassert x == 1\n')  # a form feed must not split the diff line
        self.git('add', '-A')
        self.git('commit', '-qm', 'latin1')
        self.write('src/latin1.py', b'x = "\xe9"\n')
        self.write('src/feed.py', 'x = 1\n')
        self.assert_flags({}, {'src/latin1.py': ['assertion removed or changed'],
                               'src/feed.py': ['assertion removed or changed']})


class FingerprintTests(unittest.TestCase):
    """skills/fingerprint/fingerprint.py: grouping differential-test failures into deterministic keys."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)

    def run_fp(self, records: list[dict] | str, *args: str, use_file: bool = False) -> subprocess.CompletedProcess:
        payload = records if isinstance(records, str) else '\n'.join(json.dumps(r) for r in records) + '\n'
        cmd = [sys.executable, str(FINGERPRINT), *args]
        if use_file:
            path = self.root / 'input.jsonl'
            path.write_text(payload, encoding='utf-8')
            cmd.append(str(path))
            return subprocess.run(cmd, capture_output=True, text=True)
        return subprocess.run(cmd, input=payload, capture_output=True, text=True)

    def run_json(self, records: list[dict], *args: str, use_file: bool = False) -> dict:
        proc = self.run_fp(records, '--json', *args, use_file=use_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_pass_lines_are_ignored_in_groups(self) -> None:
        data = [
            {'id': 'p1', 'tags': ['normal'], 'stages': [
                {'name': 'parse', 'expected': {'n': 1}, 'actual': {'n': 1}, 'error': None},
                {'name': 'format', 'expected': 'ok', 'actual': 'ok', 'error': None},
            ]},
            {'id': 'p2', 'tags': ['normal'], 'stages': [
                {'name': 'parse', 'expected': {'n': 2}, 'actual': {'n': 2.0}, 'error': None},
            ]},
        ]
        result = self.run_json(data)
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['passes'], 2)
        self.assertEqual(result['failures'], 0)
        self.assertEqual(result['pass_ids'], ['p1', 'p2'])
        self.assertEqual(result['groups'], [])

    def test_first_differing_stage_wins(self) -> None:
        data = [
            {'id': 'f1', 'tags': [], 'stages': [
                {'name': 'lex', 'expected': 'a', 'actual': 'a', 'error': None},
                {'name': 'parse', 'expected': {'x': 10}, 'actual': {'x': 11}, 'error': None},
                {'name': 'emit', 'expected': 'ok', 'actual': None, 'error': 'RuntimeError: boom'},
            ]},
            {'id': 'f2', 'tags': [], 'stages': [
                {'name': 'lex', 'expected': 'a', 'actual': None, 'error': 'SyntaxError: bad token 42'},
                {'name': 'parse', 'expected': {'x': 10}, 'actual': {'x': 11}, 'error': None},
            ]},
        ]
        result = self.run_json(data)
        keys = {g['ids'][0]: g['key'] for g in result['groups']}
        self.assertEqual(keys['f1'], 'parse | x | changed | +1')
        self.assertEqual(keys['f2'], 'lex | - | error | SyntaxError: bad token <n>')

    def test_number_gap_ratio_and_string_offset_bucketing(self) -> None:
        s16 = 'a' * 20
        s64 = 'a' * 70
        s256 = 'a' * 260
        data = [
            {'id': 'cent', 'tags': [], 'stages': [{'name': 'calc', 'expected': 10.00, 'actual': 10.012, 'error': None}]},
            {'id': 'hour', 'tags': [], 'stages': [{'name': 'calc', 'expected': 10000, 'actual': 6400, 'error': None}]},
            {'id': 'ratio', 'tags': [], 'stages': [{'name': 'calc', 'expected': 12.5, 'actual': 1250, 'error': None}]},
            {'id': 'inv', 'tags': [], 'stages': [{'name': 'calc', 'expected': 500, 'actual': 5, 'error': None}]},
            {'id': 'sign', 'tags': [], 'stages': [{'name': 'calc', 'expected': 42, 'actual': -42, 'error': None}]},
            {'id': 'str0', 'tags': [], 'stages': [{'name': 'fmt', 'expected': 'hello', 'actual': 'hxllo', 'error': None}]},
            {'id': 'str16', 'tags': [], 'stages': [{'name': 'fmt', 'expected': s16 + 'x', 'actual': s16 + 'yy', 'error': None}]},
            {'id': 'str64', 'tags': [], 'stages': [{'name': 'fmt', 'expected': s64 + 'x' * 12, 'actual': s64 + 'y', 'error': None}]},
            {'id': 'strend', 'tags': [], 'stages': [{'name': 'fmt', 'expected': s64 + 'x' * 12, 'actual': s64, 'error': None}]},
            {'id': 'str256', 'tags': [], 'stages': [{'name': 'fmt', 'expected': s256 + 'a', 'actual': s256 + 'b', 'error': None}]},
            {'id': 'utc', 'tags': [], 'stages': [
                {'name': 'fmt', 'expected': '2024-05-01T12:00:00Z', 'actual': '2024-05-01T12:00:00+00:00', 'error': None},
            ]},
            {'id': 'miss', 'tags': [], 'stages': [{'name': 'obj', 'expected': {'a': 1, 'b': 2}, 'actual': {'a': 1}, 'error': None}]},
            {'id': 'extra', 'tags': [], 'stages': [{'name': 'obj', 'expected': {'a': 1}, 'actual': {'a': 1, 'c': 'x'}, 'error': None}]},
        ]
        result = self.run_json(data)
        keys = {g['ids'][0]: g['key'] for g in result['groups']}
        self.assertEqual(keys['cent'], 'calc | - | changed | +0.01')
        self.assertEqual(keys['hour'], 'calc | - | changed | -3000')
        self.assertEqual(keys['ratio'], 'calc | - | changed | x100')
        self.assertEqual(keys['inv'], 'calc | - | changed | x0.01')
        self.assertEqual(keys['sign'], 'calc | - | changed | x-1')
        self.assertEqual(keys['str0'], 'fmt | - | changed | 0-15 len=0')
        self.assertEqual(keys['str16'], 'fmt | - | changed | 16-63 len+1')
        self.assertEqual(keys['str64'], 'fmt | - | changed | 64-255 len-10')
        self.assertEqual(keys['strend'], 'fmt | - | changed | end len-10')
        self.assertEqual(keys['str256'], 'fmt | - | changed | 256+ len=0')
        self.assertEqual(keys['utc'], 'fmt | - | format-only | utc-suffix')
        self.assertEqual(keys['miss'], 'obj | b | missing | number')
        self.assertEqual(keys['extra'], 'obj | c | extra | string')

    def test_different_values_hitting_same_bug_share_key_and_pick_shortest(self) -> None:
        data = [
            {'id': 'long-case', 'tags': ['dst'], 'stages': [
                {'name': 'convert', 'expected': {'epoch_s': 1710057600, 'note': 'a' * 50},
                 'actual': {'epoch_s': 1710054000, 'note': 'a' * 50}, 'error': None},
            ]},
            {'id': 'short-case', 'tags': ['dst'], 'stages': [
                {'name': 'convert', 'expected': {'epoch_s': 1741507200},
                 'actual': {'epoch_s': 1741503600}, 'error': None},
            ]},
        ]
        result = self.run_json(data)
        self.assertEqual(len(result['groups']), 1)
        group = result['groups'][0]
        self.assertEqual(group['key'], 'convert | epoch_s | changed | -3000')
        self.assertEqual(group['count'], 2)
        self.assertEqual(group['shortest_id'], 'short-case')
        self.assertEqual(group['ids'], ['long-case', 'short-case'])

    def test_tag_over_representation_versus_passes(self) -> None:
        data = [
            # 4 passes: all have 'common', 1 has 'rare', 0 have 'leap'
            {'id': 'p1', 'tags': ['common', 'rare'], 'stages': [{'name': 's', 'expected': 1, 'actual': 1, 'error': None}]},
            {'id': 'p2', 'tags': ['common'], 'stages': [{'name': 's', 'expected': 1, 'actual': 1, 'error': None}]},
            {'id': 'p3', 'tags': ['common'], 'stages': [{'name': 's', 'expected': 1, 'actual': 1, 'error': None}]},
            {'id': 'p4', 'tags': ['common'], 'stages': [{'name': 's', 'expected': 1, 'actual': 1, 'error': None}]},
            # 2 failures: both have 'common' (100% vs 100%, not over-represented), both have 'leap' (100% vs 0%), 1 has 'rare' (50% vs 25%)
            {'id': 'f1', 'tags': ['common', 'leap', 'rare'], 'stages': [{'name': 's', 'expected': 0, 'actual': 86400, 'error': None}]},
            {'id': 'f2', 'tags': ['common', 'leap'], 'stages': [{'name': 's', 'expected': 100, 'actual': 86500, 'error': None}]},
        ]
        result = self.run_json(data)
        tags = result['groups'][0]['tags']
        self.assertEqual([t['tag'] for t in tags], ['leap', 'rare'])
        self.assertEqual(tags[0], {'tag': 'leap', 'fail_rate': 1.0, 'pass_rate': 0.0})
        self.assertEqual(tags[1], {'tag': 'rare', 'fail_rate': 0.5, 'pass_rate': 0.25})

    def test_since_distinguishes_seen_masking_and_regression(self) -> None:
        run1 = [
            {'id': 'a1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 2, 'error': None},
                {'name': 'emit', 'expected': 'x', 'actual': 'y', 'error': None},
            ]},
            {'id': 'a2', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 2, 'error': None},
                {'name': 'emit', 'expected': 'x', 'actual': 'y', 'error': None},
            ]},
            {'id': 'b1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 1, 'error': None},
                {'name': 'emit', 'expected': 'ok', 'actual': 'ok', 'error': None},
            ]},
            {'id': 'c1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 5, 'actual': 500, 'error': None},
            ]},
        ]
        prev = self.run_json(run1)
        prev_file = self.root / 'prev.json'
        prev_file.write_text(json.dumps(prev), encoding='utf-8')

        # After fixing parse +1: a1 and a2 now pass parse and hit emit (masking);
        # b1 used to pass completely and now fails emit with a different key (regression);
        # c1 still hits the same x100 group (SEEN).
        run2 = [
            {'id': 'a1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 1, 'error': None},
                {'name': 'emit', 'expected': 'x', 'actual': 'y', 'error': None},
            ]},
            {'id': 'a2', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 1, 'error': None},
                {'name': 'emit', 'expected': 'x', 'actual': 'y', 'error': None},
            ]},
            {'id': 'b1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 1, 'actual': 1, 'error': None},
                {'name': 'emit', 'expected': 'ok', 'actual': None, 'error': 'ValueError: bad'},
            ]},
            {'id': 'c1', 'tags': [], 'stages': [
                {'name': 'parse', 'expected': 5, 'actual': 500, 'error': None},
            ]},
        ]
        result = self.run_json(run2, '--since', str(prev_file))
        by_key = {g['key']: g for g in result['groups']}
        self.assertEqual(by_key['parse | - | changed | x100']['status'], 'SEEN')
        self.assertEqual(by_key['emit | - | changed | 0-15 len=0']['status'], 'NEW')
        self.assertEqual(by_key['emit | - | changed | 0-15 len=0']['since'],
                         {'masking': 2, 'regression': 0, 'same_stage': 0, 'unknown': 0})
        self.assertEqual(by_key['emit | - | error | ValueError: bad']['status'], 'NEW')
        self.assertEqual(by_key['emit | - | error | ValueError: bad']['since'],
                         {'masking': 0, 'regression': 1, 'same_stage': 0, 'unknown': 0})

        table = self.run_fp(run2, '--since', str(prev_file))
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn('SEEN', table.stdout)
        self.assertIn('NEW (masking: 2, regression: 0)', table.stdout)
        self.assertIn('NEW (masking: 0, regression: 1)', table.stdout)

    def test_unequal_integers_are_never_format_only(self) -> None:
        # 2**60 survives a JavaScript round trip as 1152921504606847000: equal as floats, different values.
        rows = [{'id': 'p', 'tags': [], 'stages': [{'name': 'parse', 'expected': {'n': 2 ** 60}, 'actual': {'n': 1152921504606847000}, 'error': None}]},
                {'id': 'f', 'tags': [], 'stages': [{'name': 'parse', 'expected': {'n': '42'}, 'actual': {'n': 42}, 'error': None}]}]
        keys = {g['ids'][0]: g['key'] for g in self.run_json(rows)['groups']}
        self.assertEqual(keys['p'], 'parse | n | changed | +20')
        self.assertEqual(keys['f'], 'parse | n | format-only | numeric-format')

    def test_integers_beyond_float_range_key_without_crashing(self) -> None:
        big = 10 ** 400
        rows = [{'id': 'h', 'tags': [], 'stages': [{'name': 'calc', 'expected': {'n': big}, 'actual': {'n': big + 5}, 'error': None}]},
                {'id': 'r', 'tags': [], 'stages': [{'name': 'calc', 'expected': {'n': big}, 'actual': {'n': 3 * big}, 'error': None}]},
                {'id': 'same', 'tags': [], 'stages': [{'name': 'calc', 'expected': {'n': big}, 'actual': {'n': big}, 'error': None}]}]
        result = self.run_json(rows)
        self.assertEqual(result['passes'], 1)
        self.assertEqual(sorted(g['key'] for g in result['groups']), ['calc | n | changed | +2e400', 'calc | n | changed | +5'])
        old = self.root / 'big_old.jsonl'
        new = self.root / 'big_new.jsonl'
        old.write_text(json.dumps({'id': 'h', 'checkpoints': [{'name': 'calc', 'value': big, 'error': None}]}) + '\n', encoding='utf-8')
        new.write_text(json.dumps({'id': 'h', 'checkpoints': [{'name': 'calc', 'value': big + 1, 'error': None}]}) + '\n', encoding='utf-8')
        check = subprocess.run([sys.executable, str(CHECKPOINTS / 'join.py'), 'check', str(old), str(new)], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual(json.loads(check.stdout)['stage'], 'calc')

    def test_error_keys_split_one_exception_type_by_message(self) -> None:
        err = lambda i, msg: {'id': i, 'tags': [], 'stages': [
            {'name': 'parse', 'expected': None, 'actual': None, 'error': msg}]}
        result = self.run_json([err('a', "OrderError: unknown region 'ZZ'"), err('b', "OrderError: unknown region 'QQ'"),
                                err('c', 'OrderError: bad quantity 0 for SKU001')])
        self.assertEqual(sorted(g['key'] for g in result['groups']), [
            'parse | - | error | OrderError: bad quantity <n> for SKU<n>',
            'parse | - | error | OrderError: unknown region <str>'])

    def test_lines_holding_unicode_line_separators_parse(self) -> None:
        # U+2028 and U+0085 are legal inside JSON strings; str.splitlines would cut the line there.
        rec = {'id': 'u', 'tags': [], 'stages': [
            {'name': 's', 'expected': 'a\u2028b\u0085c', 'actual': 'a\u2028b\u0085d', 'error': None}]}
        payload = json.dumps(rec, ensure_ascii=False) + '\n'
        proc = self.run_fp(payload, '--json')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['failures'], 1)
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import common
            path = self.root / 'u.jsonl'
            path.write_text(payload, encoding='utf-8')
            self.assertEqual(common.load_jsonl(path)[0]['stages'][0]['actual'], 'a\u2028b\u0085d')
        finally:
            sys.path.remove(str(CHECKPOINTS))

    def test_per_item_stage_keys_drop_the_call_number(self) -> None:
        line = lambda i, n: {'id': i, 'tags': [], 'stages': [
            {'name': f'price#{k}', 'expected': {'net': 10}, 'actual': {'net': 10 if k != n else 11}, 'error': None}
            for k in range(1, 5)]}
        result = self.run_json([line('a', 1), line('b', 3), line('c', 4)])
        self.assertEqual([g['key'] for g in result['groups']], ['price | net | changed | +1'])
        self.assertEqual(result['groups'][0]['first_stage'], {'a': 'price#1', 'b': 'price#3', 'c': 'price#4'})

    def test_masking_orders_per_item_stages_by_call(self) -> None:
        stage = lambda name, e, a: {'name': name, 'expected': e, 'actual': a, 'error': None}
        # Item 1's calc was wrong; after the fix, item 2's parse (which runs later) shows up.
        before = [{'id': 'x', 'tags': [], 'stages': [
            stage('parse#1', 1, 1), stage('calc#1', 1, 2), stage('parse#2', 1, 9), stage('calc#2', 1, 1)]}]
        prev = self.run_json(before)
        prev_file = self.root / 'per_item_prev.json'
        prev_file.write_text(json.dumps(prev), encoding='utf-8')
        after = [{'id': 'x', 'tags': [], 'stages': [
            stage('parse#1', 1, 1), stage('calc#1', 1, 1), stage('parse#2', 1, 9), stage('calc#2', 1, 1)]}]
        result = self.run_json(after, '--since', str(prev_file))
        self.assertEqual(result['groups'][0]['since'], {'masking': 1, 'regression': 0, 'same_stage': 0, 'unknown': 0})

    def test_failing_later_before_and_earlier_now_is_a_regression(self) -> None:
        stage = lambda name, e, a: {'name': name, 'expected': e, 'actual': a, 'error': None}
        before = [
            {'id': 'r1', 'tags': [], 'stages': [stage('parse', 1, 1), stage('emit', 'x', 'y')]},
            {'id': 's1', 'tags': [], 'stages': [stage('parse', 1, 2)]},
        ]
        prev = self.run_json(before)
        prev_file = self.root / 'order_prev.json'
        prev_file.write_text(json.dumps(prev), encoding='utf-8')
        # r1 matched at parse and failed at emit; now parse itself is wrong (the fix broke parse).
        # s1 failed at parse by +1 and still fails at parse, now by x100 (same stage, different way).
        after = [
            {'id': 'r1', 'tags': [], 'stages': [stage('parse', 1, 9), stage('emit', 'x', 'y')]},
            {'id': 's1', 'tags': [], 'stages': [stage('parse', 1, 100)]},
        ]
        result = self.run_json(after, '--since', str(prev_file))
        by_key = {g['key']: g for g in result['groups']}
        self.assertEqual(by_key['parse | - | changed | +8']['since'],
                         {'masking': 0, 'regression': 1, 'same_stage': 0, 'unknown': 0})
        self.assertEqual(by_key['parse | - | changed | x100']['since'],
                         {'masking': 0, 'regression': 0, 'same_stage': 1, 'unknown': 0})
        table = self.run_fp(after, '--since', str(prev_file))
        self.assertIn('NEW (masking: 0, regression: 0, same stage: 1)', table.stdout)

    def test_deterministic_output_and_invalid_input_exits_2(self) -> None:
        data = [
            {'id': 'z', 'tags': ['t1'], 'stages': [{'name': 's', 'expected': 1, 'actual': 2, 'error': None}]},
            {'id': 'a', 'tags': ['t1'], 'stages': [{'name': 's', 'expected': 10, 'actual': 11, 'error': None}]},
        ]
        stdin_out = self.run_fp(data)
        file_out = self.run_fp(data, use_file=True)
        self.assertEqual(stdin_out.returncode, 0)
        self.assertEqual(stdin_out.stdout, file_out.stdout)
        bad = self.run_fp('not-json\n')
        self.assertEqual(bad.returncode, 2)
        self.assertIn('fingerprint.py:', bad.stderr)

    def test_stuck_warning_after_three_consecutive_runs(self) -> None:
        fail_a = {'id': 'a1', 'tags': [], 'stages': [{'name': 's', 'expected': 1, 'actual': 2, 'error': None}]}
        fail_b = {'id': 'b1', 'tags': [], 'stages': [{'name': 's', 'expected': 1, 'actual': 100, 'error': None}]}
        pass_b = {'id': 'b1', 'tags': [], 'stages': [{'name': 's', 'expected': 1, 'actual': 1, 'error': None}]}

        r1 = self.run_json([fail_a, fail_b])
        r1_path = self.root / 'r1.json'
        r1_path.write_text(json.dumps(r1), encoding='utf-8')

        # Run 2: fail_a has streak 2 (< 3, not stuck); fail_b vanishes.
        r2 = self.run_json([fail_a, pass_b], '--since', str(r1_path))
        self.assertEqual([w['type'] for w in r2['warnings']], [])
        r2_path = self.root / 'r2.json'
        r2_path.write_text(json.dumps(r2), encoding='utf-8')

        # Run 3: fail_a has streak 3 (STUCK); fail_b reappears (streak 1, not stuck).
        r3_multi = self.run_json([fail_a, fail_b], '--since', str(r1_path), '--since', str(r2_path))
        stuck = [w for w in r3_multi['warnings'] if w['type'] == 'STUCK']
        self.assertEqual(len(stuck), 1)
        self.assertEqual(stuck[0]['key'], 's | - | changed | +1')
        self.assertEqual(stuck[0]['runs'], 3)

        # Same history passed as a single JSON array file gives identical warnings and text line.
        hist_path = self.root / 'history.json'
        hist_path.write_text(json.dumps([r1, r2]), encoding='utf-8')
        r3_hist = self.run_json([fail_a, fail_b], '--since', str(hist_path))
        self.assertEqual(r3_hist['warnings'], r3_multi['warnings'])
        table = self.run_fp([fail_a, fail_b], '--since', str(hist_path))
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn('WARNING STUCK: s | - | changed | +1 present in 3 consecutive runs', table.stdout)

    def test_split_warning_when_count_drops_above_zero(self) -> None:
        make_fail = lambda idx: {'id': f'f{idx}', 'tags': [], 'stages': [{'name': 's', 'expected': 10, 'actual': 11, 'error': None}]}
        make_same = lambda idx: {'id': f'g{idx}', 'tags': [], 'stages': [{'name': 's', 'expected': 5, 'actual': 500, 'error': None}]}
        r1 = self.run_json([make_fail(1), make_fail(2), make_fail(3), make_same(1), make_same(2)])
        r1_path = self.root / 'split_r1.json'
        r1_path.write_text(json.dumps(r1), encoding='utf-8')

        make_pass = lambda idx: {'id': f'f{idx}', 'tags': [], 'stages': [{'name': 's', 'expected': 10, 'actual': 10, 'error': None}]}
        # Same batch rerun: +1 drops from 3 to 1 (SPLIT); x100 stays at 2 (no SPLIT).
        rerun = [make_fail(1), make_pass(2), make_pass(3), make_same(1), make_same(2)]
        r2 = self.run_json(rerun, '--since', str(r1_path))
        splits = [w for w in r2['warnings'] if w['type'] == 'SPLIT']
        self.assertEqual(len(splits), 1)
        self.assertEqual(splits[0]['key'], 's | - | changed | +1')
        self.assertEqual((splits[0]['previous_count'], splits[0]['current_count']), (3, 1))
        table = self.run_fp(rerun, '--since', str(r1_path))
        self.assertIn('WARNING SPLIT: s | - | changed | +1 dropped from 3 to 1', table.stdout)

    def test_truncation_keys_the_same_at_any_length(self) -> None:
        cut = lambda i, text: {'id': i, 'tags': [], 'stages': [
            {'name': 'fmt', 'expected': text, 'actual': text[:-1], 'error': None}]}
        result = self.run_json([cut('short', 'Total 5'), cut('mid', 'T' * 40), cut('long', 'T' * 300)])
        self.assertEqual([g['key'] for g in result['groups']], ['fmt | - | changed | end len-1'])

    def test_proportional_warning_merges_a_gap_that_grows_with_the_value(self) -> None:
        pct = lambda i, n: {'id': i, 'tags': [], 'stages': [
            {'name': 'calc', 'expected': {'total': n}, 'actual': {'total': round(n * 1.1)}, 'error': None}]}
        const = lambda i, n: {'id': i, 'tags': [], 'stages': [
            {'name': 'calc', 'expected': {'tax': n}, 'actual': {'tax': n + 3600}, 'error': None}]}
        # 10% too high on values of very different sizes: three gap buckets, one ratio.
        rows = [pct('p1', 1000), pct('p2', 1100), pct('p3', 20000), pct('p4', 300000),
                const('c1', 1000), const('c2', 90000)]
        result = self.run_json(rows)
        prop = [w for w in result['warnings'] if w['type'] == 'PROPORTIONAL']
        self.assertEqual(len(prop), 1)
        self.assertEqual(prop[0]['ratio'], 1.1)
        self.assertEqual(prop[0]['keys'], ['calc | total | changed | +100', 'calc | total | changed | +2000',
                                           'calc | total | changed | +30000'])
        table = self.run_fp(rows)
        self.assertIn('WARNING PROPORTIONAL: 3 keys on calc | total all have actual = expected x 1.1', table.stdout)

    def test_planted_bug_selftest_passes(self) -> None:
        # skills/fingerprint/selftest.py plants known bugs and checks the grouping against them.
        for seed in ('2', '3'):
            proc = subprocess.run([sys.executable, str(FINGERPRINT.parent / 'selftest.py'), seed],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_proportional_warning_on_a_value_that_drops_to_zero(self) -> None:
        # A bulk discount the new side never applies: actual is 0, the gap is the whole expected value.
        zeroed = lambda i, n: {'id': i, 'tags': [], 'stages': [
            {'name': 'price', 'expected': {'bulk_off': n}, 'actual': {'bulk_off': 0}, 'error': None}]}
        rows = [zeroed('a', 3), zeroed('b', 40), zeroed('c', 900), zeroed('d', 20000)]
        prop = [w for w in self.run_json(rows)['warnings'] if w['type'] == 'PROPORTIONAL']
        self.assertEqual(len(prop), 1)
        self.assertEqual(prop[0]['ratio'], 0)
        self.assertEqual(len(prop[0]['keys']), 4)

    def test_float_noise_does_not_shift_the_gap_bucket(self) -> None:
        data = [{'id': 'pay1', 'tags': [], 'stages': [
            {'name': 'gross', 'expected': {'pay': 1000.25}, 'actual': {'pay': 1000.26}, 'error': None}]}]
        result = self.run_json(data)
        self.assertEqual(result['groups'][0]['key'], 'gross | pay | changed | +0.01')

    def test_different_inputs_skip_split_merge_and_masking(self) -> None:
        fail = lambda i, actual: {'id': i, 'tags': [], 'stages': [{'name': 's', 'expected': 10, 'actual': actual, 'error': None}]}
        r1 = self.run_json([fail('a1', 11), fail('a2', 11), fail('a3', 11), fail('b1', 1000), fail('c1', 2000)])
        r1_path = self.root / 'differ_r1.json'
        r1_path.write_text(json.dumps(r1), encoding='utf-8')

        # A fresh batch (new ids): +1 has fewer hits and two keys are absent, but that's sampling, not a fix.
        fresh = [fail('n1', 11), fail('n2', 12000)]
        r2 = self.run_json(fresh, '--since', str(r1_path))
        types = [w['type'] for w in r2['warnings']]
        self.assertIn('INPUTS DIFFER', types)
        self.assertNotIn('SPLIT', types)
        self.assertNotIn('MERGE', types)
        new_group = next(g for g in r2['groups'] if g['status'] == 'NEW')
        self.assertEqual(new_group['since'], {'masking': 0, 'regression': 0, 'same_stage': 0, 'unknown': 1})
        table = self.run_fp(fresh, '--since', str(r1_path))
        self.assertIn('WARNING INPUTS DIFFER', table.stdout)

    def test_merge_warning_when_two_keys_vanish_together(self) -> None:
        f_early = {'id': 'd1', 'tags': ['dst'], 'stages': [{'name': 'convert', 'expected': 10000, 'actual': 6400, 'error': None}]}
        f_late = {'id': 'd2', 'tags': ['dst'], 'stages': [{'name': 'convert', 'expected': 10000, 'actual': 13600, 'error': None}]}
        p_early = {'id': 'd1', 'tags': ['dst'], 'stages': [{'name': 'convert', 'expected': 10000, 'actual': 10000, 'error': None}]}
        p_late = {'id': 'd2', 'tags': ['dst'], 'stages': [{'name': 'convert', 'expected': 10000, 'actual': 10000, 'error': None}]}

        r1 = self.run_json([f_early, f_late])
        r1_path = self.root / 'merge_r1.json'
        r1_path.write_text(json.dumps(r1), encoding='utf-8')

        # Only 1 key vanishes -> no MERGE warning.
        one_gone = self.run_json([p_early, f_late], '--since', str(r1_path))
        self.assertEqual([w for w in one_gone['warnings'] if w['type'] == 'MERGE'], [])

        # Both keys vanish together (0 groups left) -> MERGE warning in JSON and text output.
        both_gone = self.run_json([p_early, p_late], '--since', str(r1_path))
        merges = [w for w in both_gone['warnings'] if w['type'] == 'MERGE']
        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0]['keys'], ['convert | - | changed | +3000', 'convert | - | changed | -3000'])
        table = self.run_fp([p_early, p_late], '--since', str(r1_path))
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn('WARNING MERGE: 2 keys went to 0 together', table.stdout)

    def test_too_fine_warning_above_fifty_small_groups(self) -> None:
        def make_distinct(n: int, per_key: int = 1) -> list[dict]:
            rows = []
            for i in range(n):
                for j in range(per_key):
                    rows.append({
                        'id': f'k{i}-{j}',
                        'tags': [],
                        'stages': [{'name': 's', 'expected': {f'f{i}': 1}, 'actual': {f'f{i}': 2}, 'error': None}],
                    })
            return rows

        # Exactly 50 keys with count 1 -> no TOO FINE warning.
        at_limit = self.run_json(make_distinct(50, per_key=1))
        self.assertEqual([w for w in at_limit['warnings'] if w['type'] == 'TOO FINE'], [])

        # 51 keys each with count 3 -> no TOO FINE warning (only count 1 or 2 counts).
        large_groups = self.run_json(make_distinct(51, per_key=3))
        self.assertEqual([w for w in large_groups['warnings'] if w['type'] == 'TOO FINE'], [])

        # 51 keys with count 1 or 2 -> TOO FINE warning fires in JSON and text output.
        over_limit = self.run_json(make_distinct(51, per_key=1))
        too_fine = [w for w in over_limit['warnings'] if w['type'] == 'TOO FINE']
        self.assertEqual(len(too_fine), 1)
        self.assertEqual((too_fine[0]['count'], too_fine[0]['threshold']), (51, 50))
        table = self.run_fp(make_distinct(51, per_key=1))
        self.assertIn('WARNING TOO FINE: 51 keys have count 1 or 2 (limit 50)', table.stdout)

    def test_shifted_warning_on_a_shared_len_gap_including_len_zero(self) -> None:
        # Fixed-length insertion (+6) at three different offset buckets -> SHIFTED fires.
        ins = lambda i, pre: {'id': i, 'tags': [], 'stages': [
            {'name': 'fmt', 'expected': pre + 'body', 'actual': pre + '[MARK]body', 'error': None}]}
        rows = [ins('a', 'x' * 5), ins('b', 'x' * 30), ins('c', 'x' * 100)]
        res = self.run_json(rows)
        shifted = [w for w in res['warnings'] if w['type'] == 'SHIFTED']
        self.assertEqual(len(shifted), 1)
        self.assertEqual(shifted[0]['len_gap'], 'len+6')
        self.assertEqual(shifted[0]['keys'], [
            'fmt | - | changed | 0-15 len+6',
            'fmt | - | changed | 16-63 len+6',
            'fmt | - | changed | 64-255 len+6',
        ])
        table = self.run_fp(rows)
        self.assertIn('WARNING SHIFTED: 3 keys on fmt | - share len+6', table.stdout)

        # Right-aligned money missing its thousands separator keeps the width (len=0) while the
        # difference moves with the line it's on: SHIFTED must still fire.
        padded = lambda i, lines: {'id': i, 'tags': [], 'stages': [
            {'name': 'fmt', 'expected': lines + f"{'$1,059.49':>14}", 'actual': lines + f"{'$1059.49':>14}", 'error': None}]}
        res_zero = self.run_json([padded('z1', 'x' * 2), padded('z2', 'x' * 30)])
        zero = [w for w in res_zero['warnings'] if w['type'] == 'SHIFTED']
        self.assertEqual(len(zero), 1)
        self.assertEqual(zero[0]['len_gap'], 'len=0')
        # A different length gap on the same field is not part of the same proposal.
        res_mixed = self.run_json([padded('m1', 'x'), ins('m2', 'x' * 30)])
        self.assertEqual([w for w in res_mixed['warnings'] if w['type'] == 'SHIFTED'], [])

    def test_universal_warning_at_95_percent_and_above(self) -> None:
        make_fail = lambda i: {'id': f'f{i}', 'tags': [], 'stages': [
            {'name': 'cfg', 'expected': {'flag': 1}, 'actual': {'flag': True}, 'error': None}]}
        make_pass = lambda i: {'id': f'p{i}', 'tags': [], 'stages': [
            {'name': 'cfg', 'expected': {'flag': 1}, 'actual': {'flag': 1}, 'error': None}]}
        # 19/20 (95%) failing identically -> UNIVERSAL fires.
        at_95 = [make_fail(i) for i in range(19)] + [make_pass(0)]
        res = self.run_json(at_95)
        univ = [w for w in res['warnings'] if w['type'] == 'UNIVERSAL']
        self.assertEqual(len(univ), 1)
        self.assertEqual((univ[0]['count'], univ[0]['total']), (19, 20))
        table = self.run_fp(at_95)
        self.assertIn('WARNING UNIVERSAL:', table.stdout)

        # 18/20 (90%) -> UNIVERSAL does not fire.
        below_95 = [make_fail(i) for i in range(18)] + [make_pass(0), make_pass(1)]
        res_low = self.run_json(below_95)
        self.assertEqual([w for w in res_low['warnings'] if w['type'] == 'UNIVERSAL'], [])


def pinned_node() -> str:
    """The TypeScript starter's pinned Node.js (tools.toml: URL and SHA-256), downloaded into the tools folder.
    record.ts runs on it directly (Node strips the types). A test that needs it fails, never skips, without it."""
    proc = subprocess.run([sys.executable, str(ROOT / 'starters/typescript/template/scripts/tools.py'), 'node'],
                          capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise AssertionError(f'pinned Node.js unavailable: {proc.stderr.strip()[-400:]}')
    return proc.stdout.strip().splitlines()[-1]


class CheckpointsTests(unittest.TestCase):
    """skills/checkpoints/: propose.py, verify.py, capture_py.py, join.py, and record.ts."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)

    def run_tool(self, script: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(CHECKPOINTS / script), *args],
            capture_output=True,
            text=True,
        )

    def write_jsonl(self, name: str, records: list[dict], *, contract_sha: str | None = None) -> Path:
        path = self.root / name
        path.write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')
        if contract_sha is not None:
            Path(f'{path}.meta.json').write_text(
                json.dumps({
                    'tool': 'capture_py',
                    'contract_sha': contract_sha,
                    'output_sha': hashlib.sha256(path.read_bytes()).hexdigest(),
                    'records': len(records),
                }),
                encoding='utf-8',
            )
        return path

    def write_pkg(self, name: str, files: dict[str, str]) -> Path:
        pkg_dir = self.root / name
        pkg_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in files.items():
            target = pkg_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(textwrap.dedent(content), encoding='utf-8')
        return pkg_dir

    def test_shared_ignore_and_in_place_stage_end_to_end(self) -> None:
        # The lesson's payroll case: overtime is computed in place (returns None) and an id field
        # rides along on the same dict. Overtime is 2x instead of 1.5x on the new side.
        src = """
            def parse(rec):
                return {'hours': rec['h'], 'rate': rec['r'], 'debug_id': id(rec)}
            def add_ot(doc):
                doc['ot'] = max(0, doc['hours'] - 40) * doc['rate'] * 1.5
            def tax(doc):
                return round((doc['hours'] * doc['rate'] + doc['ot']) * 0.2, 2)
            def run(rec):
                d = parse(rec)
                add_ot(d)
                return tax(d)
        """
        old = self.write_pkg('old', {'pay/__init__.py': src})
        new = self.write_pkg('new', {'pay/__init__.py': src.replace('* 1.5', '* 2')})
        inputs = self.write_jsonl('in.jsonl', [
            {'id': f't{i}', 'rec': {'h': h, 'r': r}}
            for i, (h, r) in enumerate([(h, r) for h in (30, 41, 45, 50, 60) for r in (10, 17, 25, 40)])])
        contract = {'entry': 'pay.run', 'input': 'rec', 'checkpoints': [
            {'name': 'parse', 'target': 'pay.parse', 'why': 'Parses hours and rate'},
            {'name': 'ot', 'target': 'pay.add_ot', 'capture': 'arg:0', 'why': 'Adds overtime in place'},
            {'name': 'tax', 'target': 'pay.tax', 'why': 'Computes final tax'}]}
        only_local = self.root / 'local.json'
        only_local.write_text(json.dumps({**contract, 'checkpoints': [
            {**contract['checkpoints'][0], 'ignore': ['debug_id']}, *contract['checkpoints'][1:]]}), encoding='utf-8')
        shared = self.root / 'shared.json'
        shared.write_text(json.dumps({**contract, 'ignore': ['debug_id']}), encoding='utf-8')

        # Ignoring the id at parse only leaves it in the in-place snapshot: verify flags ot.
        local = self.run_tool('verify.py', str(only_local), str(inputs), '--path', str(old), '--json')
        self.assertEqual(local.returncode, 1, local.stderr)
        status = {c['name']: c['status'] for c in json.loads(local.stdout)['checkpoints']}
        self.assertEqual(status['ot'], 'NONDETERMINISTIC')

        ok = self.run_tool('verify.py', str(shared), str(inputs), '--path', str(old), '--json')
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

        o, n = self.root / 'o.jsonl', self.root / 'n.jsonl'
        for side, out in ((old, o), (new, n)):
            cap = self.run_tool('capture_py.py', str(shared), str(inputs), '--path', str(side), '-o', str(out))
            self.assertEqual(cap.returncode, 0, cap.stderr)
        joined = self.run_tool('join.py', str(o), str(n), '--contract', str(shared))
        self.assertEqual(joined.returncode, 0, joined.stderr)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json'], input=joined.stdout,
                            capture_output=True, text=True)
        result = json.loads(fp.stdout)
        # Every failure is at the in-place stage, and the gap that grows with pay merges to one ratio.
        self.assertTrue(result['groups'])
        self.assertTrue(all(g['key'].startswith('ot | ot | changed') for g in result['groups']))
        prop = [w for w in result['warnings'] if w['type'] == 'PROPORTIONAL']
        self.assertEqual(len(prop), 1)
        self.assertEqual(prop[0]['ratio'], 1.33)
        self.assertEqual(sorted(prop[0]['keys']), sorted(g['key'] for g in result['groups']))

    def test_end_to_end_four_stage_pipeline_with_three_planted_bugs(self) -> None:
        old_code = '''
            def parse_record(raw):
                parts = raw.split(":")
                return {
                    "qty": int(parts[0]),
                    "unit_cents": int(parts[1]),
                    "tier": parts[2],
                    "region": parts[3],
                }

            def compute_totals(parsed):
                subtotal = parsed["qty"] * parsed["unit_cents"]
                shipping = 500 if parsed["qty"] < 10 else 0
                return {
                    "subtotal": subtotal,
                    "shipping": shipping,
                    "tier": parsed["tier"],
                    "region": parsed["region"],
                }

            def apply_rule(totals):
                discount = totals["subtotal"] // 10 if totals["tier"] == "vip" else 0
                net = totals["subtotal"] - discount + totals["shipping"]
                return {"net": net, "discount": discount, "region": totals["region"]}

            def format_summary(ruled):
                prefix = "EUR " if ruled["region"] == "eu" else "USD "
                return {"label": f"{prefix}{ruled['net']}", "net": ruled["net"]}

            def run_pipeline(raw):
                p = parse_record(raw)
                t = compute_totals(p)
                r = apply_rule(t)
                return format_summary(r)
        '''
        # 3 planted bugs:
        # 1. compute_totals: bulk orders (qty >= 10) wrongly charged shipping = 500
        # 2. apply_rule: vip discount off by 100 cents
        # 3. format_summary: eu region uses "USD " instead of "EUR "
        new_code = old_code.replace(
            'shipping = 500 if parsed["qty"] < 10 else 0',
            'shipping = 500',
        ).replace(
            'discount = totals["subtotal"] // 10 if totals["tier"] == "vip" else 0',
            'discount = (totals["subtotal"] // 10 + 100) if totals["tier"] == "vip" else 0',
        ).replace(
            'prefix = "EUR " if ruled["region"] == "eu" else "USD "',
            'prefix = "USD "',
        )
        old_dir = self.write_pkg('e2e_old', {'pipe/__init__.py': old_code})
        new_dir = self.write_pkg('e2e_new', {'pipe/__init__.py': new_code})

        inputs = []
        cases = [
            ('ok1', '2:1000:std:us', []),
            ('ok2', '3:1500:std:us', []),
            ('ok3', '5:800:std:us', []),
            ('ok4', '1:2000:std:us', []),
            ('bulk1', '10:1000:std:us', ['bulk']),
            ('bulk2', '12:500:std:us', ['bulk']),
            ('vip1', '2:2000:vip:us', ['vip']),
            ('vip2', '4:1500:vip:us', ['vip']),
            ('eu1', '2:1000:std:eu', ['eu']),
            ('eu2', '3:1200:std:eu', ['eu']),
        ]
        for cid, raw, tags in cases:
            inputs.append({'id': cid, 'record': raw, 'tags': tags})
        inputs_path = self.write_jsonl('inputs.jsonl', inputs)
        contract_path = self.root / 'checkpoints.json'

        # 1. Propose finds the 4 stages in order.
        prop = self.run_tool(
            'propose.py', '--entry', 'pipe.run_pipeline', str(inputs_path),
            '--input-field', 'record', '--path', str(old_dir),
            '--json', '--write', str(contract_path),
        )
        self.assertEqual(prop.returncode, 0, prop.stderr)
        prop_data = json.loads(prop.stdout)
        self.assertEqual(
            [c['target'] for c in prop_data['candidates']],
            ['pipe.parse_record', 'pipe.compute_totals', 'pipe.apply_rule', 'pipe.format_summary'],
        )
        self.assertTrue(all(c['deterministic'] for c in prop_data['candidates']))
        self.assertTrue(all(c['why'] == '' for c in prop_data['candidates']))
        self.assertEqual(prop_data['warnings'], [])

        # Fill why on every checkpoint before verifying.
        contract_obj = json.loads(contract_path.read_text(encoding='utf-8'))
        for cp in contract_obj['checkpoints']:
            cp['why'] = f'Stage {cp["name"]}'
        contract_path.write_text(json.dumps(contract_obj, indent=2), encoding='utf-8')

        # 2. Verify reports all 4 OK and deterministic.
        ver = self.run_tool('verify.py', str(contract_path), str(inputs_path), '--path', str(old_dir), '--json')
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        ver_data = json.loads(ver.stdout)
        self.assertTrue(ver_data['ok'])
        self.assertEqual([c['status'] for c in ver_data['checkpoints']], ['OK', 'OK', 'OK', 'OK'])

        # 3. Capture both sides with the same verified contract.
        old_cap = self.root / 'old.jsonl'
        new_cap = self.root / 'new.jsonl'
        cap_old = self.run_tool('capture_py.py', str(contract_path), str(inputs_path),
                                '--path', str(old_dir), '-o', str(old_cap))
        self.assertEqual(cap_old.returncode, 0, cap_old.stderr)
        cap_new = self.run_tool('capture_py.py', str(contract_path), str(inputs_path),
                                '--path', str(new_dir), '-o', str(new_cap))
        self.assertEqual(cap_new.returncode, 0, cap_new.stderr)

        # 4. Join and fingerprint -> 3 groups matching the 3 planted bugs.
        joined_path = self.root / 'sweep.jsonl'
        joined = self.run_tool('join.py', str(old_cap), str(new_cap),
                               '--contract', str(contract_path),
                               '--inputs', str(inputs_path), '-o', str(joined_path))
        self.assertEqual(joined.returncode, 0, joined.stderr)

        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json',
                             '--provenance', f'{joined_path}.meta.json', str(joined_path)],
                            capture_output=True, text=True)
        self.assertEqual(fp.returncode, 0, fp.stderr)
        fp_data = json.loads(fp.stdout)
        self.assertEqual((fp_data['passes'], fp_data['failures']), (4, 6))
        self.assertEqual(len(fp_data['groups']), 3)
        stages = {g['key'].split(' | ')[0]: g for g in fp_data['groups']}
        self.assertEqual(set(stages.keys()), {'compute_totals', 'apply_rule', 'format_summary'})
        self.assertEqual(stages['compute_totals']['tags'][0]['tag'], 'bulk')
        self.assertEqual(stages['apply_rule']['tags'][0]['tag'], 'vip')
        self.assertEqual(stages['format_summary']['tags'][0]['tag'], 'eu')

        # 5. Write groups.json and verify audit.py passes on the full run directory.
        (self.root / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        (self.root / 'groups.json').write_text(json.dumps({
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': f'Bug at {g["key"]}'}
                       for i, g in enumerate(fp_data['groups'])],
            'warnings': [],
        }), encoding='utf-8')
        aud = self.run_tool('audit.py', str(self.root))
        self.assertEqual(aud.returncode, 0, aud.stdout + aud.stderr)
        self.assertIn('AUDIT PASS', aud.stdout)

    def test_serializer_rules_and_depth_limit(self) -> None:
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        import xml.etree.ElementTree as ET

        class Box:
            def __init__(self, b, a):
                self.b = b
                self.a = a

        root_el = ET.Element('doc', {'z': '1', 'a': '2'})
        root_el.text = 'hi'
        child = ET.SubElement(root_el, 'p')
        child.text = 'body'
        child.tail = 'end'

        cyclic: dict = {'k': 1}
        cyclic['self'] = cyclic

        value = {
            'z_dict': {'b': 2, 'a': 1},
            'a_set': {3, 1, 2},
            'tup': (10, 20),
            'flt': 3.25,
            'xml': root_el,
            'obj': Box(b=2, a=1),
            'cyc': cyclic,
        }
        ser1 = cp_common.serialize(value, max_depth=6)
        ser2 = cp_common.serialize(value, max_depth=6)
        self.assertEqual(cp_common.canonical_json(ser1), cp_common.canonical_json(ser2))
        self.assertEqual(list(ser1['z_dict'].keys()), ['a', 'b'])
        self.assertEqual(ser1['a_set'], [1, 2, 3])
        self.assertEqual(ser1['tup'], [10, 20])
        self.assertEqual(ser1['flt'], 3.25)
        self.assertEqual(ser1['xml'], {
            'tag': 'doc',
            'attrib': {'a': '2', 'z': '1'},
            'text': 'hi',
            'tail': None,
            'children': [{'tag': 'p', 'attrib': {}, 'text': 'body', 'tail': 'end', 'children': []}],
        })
        self.assertEqual(ser1['obj'], {'__type__': 'Box', 'a': 1, 'b': 2})
        self.assertEqual(ser1['cyc']['self'], '<cycle:dict>')

        # Depth limit stops deep nesting deterministically.
        deep = {'a': {'b': {'c': {'d': 1}}}}
        limited = cp_common.serialize(deep, max_depth=2)
        self.assertEqual(limited, {'a': {'b': '<max_depth:dict>'}})

    def test_repeated_calls_numbering_and_imported_by_name_patching(self) -> None:
        self.write_pkg('rep_pkg', {
            '__init__.py': '',
            'helpers.py': '''
                def step(x):
                    return x * 2
            ''',
            'runner.py': '''
                from rep_pkg.helpers import step

                def run(items):
                    return [step(x) for x in items]
            ''',
        })
        contract = self.root / 'rep.json'
        contract.write_text(json.dumps({
            'entry': 'rep_pkg.runner.run',
            'input': 'items',
            'checkpoints': [{'name': 'step', 'target': 'rep_pkg.helpers.step', 'why': 'Doubles each item'}],
        }), encoding='utf-8')
        inputs = self.write_jsonl('rep_in.jsonl', [{'id': 'r1', 'items': [1, 2, 3]}, {'id': 'r2', 'items': [5]}])
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(self.root)).returncode, 0)
        proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([c['name'] for c in rows[0]['checkpoints']], ['step#1', 'step#2', 'step#3'])
        self.assertEqual([c['value'] for c in rows[0]['checkpoints']], [2, 4, 6])
        self.assertEqual([c['name'] for c in rows[1]['checkpoints']], ['step'])
        self.assertEqual([c['value'] for c in rows[1]['checkpoints']], [10])

    def test_error_stops_line_in_capture_and_join(self) -> None:
        self.write_pkg('err_pkg', {
            '__init__.py': '''
                def s1(x):
                    return x + 1
                def s2(x):
                    if x == 0:
                        raise ValueError("zero not allowed")
                    return 10 // x
                def s3(x):
                    return x + 5
                def run(x):
                    if x < -1:
                        raise RuntimeError("negative entry")
                    return s3(s2(s1(x)))
            ''',
        })
        contract = self.root / 'err.json'
        contract.write_text(json.dumps({
            'entry': 'err_pkg.run',
            'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'err_pkg.s1', 'why': 'Stage 1'},
                {'name': 's2', 'target': 'err_pkg.s2', 'why': 'Stage 2'},
                {'name': 's3', 'target': 'err_pkg.s3', 'why': 'Stage 3'},
            ],
        }), encoding='utf-8')
        inputs = self.write_jsonl('err_in.jsonl', [
            {'id': 'e_stage', 'x': -1},  # s1(-1) == 0 -> s2 raises
            {'id': 'e_entry', 'x': -5},  # run raises before s1 -> __entry__
        ])
        cap = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(self.root), '--unverified')
        self.assertEqual(cap.returncode, 0, cap.stderr)
        rows = [json.loads(line) for line in cap.stdout.splitlines()]
        self.assertEqual([c['name'] for c in rows[0]['checkpoints']], ['s1', 's2'])
        self.assertIn('ValueError: zero not allowed', rows[0]['checkpoints'][1]['error'])
        self.assertEqual([c['name'] for c in rows[1]['checkpoints']], ['__entry__'])
        self.assertIn('RuntimeError: negative entry', rows[1]['checkpoints'][0]['error'])

        # In join.py, an error on s2 stops the joined line before s3 even if old had s3.
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        err_sha = cp_common.contract_sha(contract)
        old_p = self.write_jsonl('j_old.jsonl', [
            {'id': 'x1', 'checkpoints': [
                {'name': 's1', 'value': 1, 'error': None},
                {'name': 's2', 'value': 2, 'error': None},
                {'name': 's3', 'value': 3, 'error': None},
            ]},
        ], contract_sha=err_sha)
        new_p = self.write_jsonl('j_new.jsonl', [
            {'id': 'x1', 'checkpoints': [
                {'name': 's1', 'value': 1, 'error': None},
                {'name': 's2', 'value': None, 'error': 'ZeroDivisionError: boom'},
                {'name': 's3', 'value': 99, 'error': None},
            ]},
        ], contract_sha=err_sha)
        j = self.run_tool('join.py', str(old_p), str(new_p), '--contract', str(contract))
        self.assertEqual(j.returncode, 0, j.stderr)
        joined = json.loads(j.stdout.strip())
        self.assertEqual([s['name'] for s in joined['stages']], ['s1', 's2'])
        self.assertEqual(joined['stages'][1]['error'], 'ZeroDivisionError: boom')

    def test_join_missing_ids_warning_and_fast_check_output(self) -> None:
        old_p = self.write_jsonl('m_old.jsonl', [
            {'id': 'only_old', 'checkpoints': [{'name': 's1', 'value': 'a', 'error': None}]},
            {'id': 'both', 'checkpoints': [
                {'name': 's1', 'value': {'text': 'secret-prefix-' + ('A' * 3000)}, 'error': None},
                {'name': 's2', 'value': 1, 'error': None},
            ]},
        ], contract_sha='abc123')
        new_p = self.write_jsonl('m_new.jsonl', [
            {'id': 'both', 'checkpoints': [
                {'name': 's1', 'value': {'text': 'secret-prefix-' + ('A' * 100) + 'B' + ('A' * 2899)}, 'error': None},
                {'name': 's2', 'value': 2, 'error': None},
            ]},
            {'id': 'only_new', 'checkpoints': [{'name': 's1', 'value': 'b', 'error': None}]},
        ], contract_sha='abc123')
        j = self.run_tool('join.py', str(old_p), str(new_p))
        self.assertEqual(j.returncode, 0)
        self.assertIn('missing on new side: only_old', j.stderr)
        self.assertIn('missing on old side: only_new', j.stderr)
        self.assertEqual(len(j.stdout.splitlines()), 1)

        t0 = time.monotonic()
        chk = self.run_tool('join.py', 'check', str(old_p), str(new_p), '--id', 'both')
        elapsed = time.monotonic() - t0
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertLess(elapsed, 1.0)
        info = json.loads(chk.stdout)
        self.assertEqual(set(info.keys()), {'stage', 'field', 'first_diff_byte', 'len_old', 'len_new'})
        self.assertEqual(info['stage'], 's1')
        self.assertEqual(info['field'], 'text')
        self.assertEqual(info['first_diff_byte'], len('secret-prefix-') + 100)
        self.assertEqual(info['len_old'], len('secret-prefix-') + 3000)
        self.assertEqual(info['len_new'], len('secret-prefix-') + 3000)
        self.assertNotIn('secret-prefix', chk.stdout)

    def test_nondeterministic_names_the_field_in_verify_and_propose(self) -> None:
        self.write_pkg('nd_pkg', {
            '__init__.py': '''
                _seq = [0]

                def stamp(x):
                    _seq[0] += 1
                    return {'value': x * 2, 'meta': {'seq': _seq[0]}}

                def total(d):
                    return d['value'] + 1

                def run(x):
                    return total(stamp(x))
            ''',
        })
        inputs = self.write_jsonl('nd_in.jsonl', [{'id': 'n1', 'x': 1}, {'id': 'n2', 'x': 2}])
        contract = self.root / 'nd.json'
        contract.write_text(json.dumps({'entry': 'nd_pkg.run', 'input': 'x', 'checkpoints': [
            {'name': 'stamp', 'target': 'nd_pkg.stamp', 'why': 'w'},
            {'name': 'total', 'target': 'nd_pkg.total', 'why': 'w'}]}), encoding='utf-8')
        v = self.run_tool('verify.py', str(contract), str(inputs), '--path', str(self.root), '--json')
        stamp = json.loads(v.stdout)['checkpoints'][0]
        self.assertEqual((stamp['status'], stamp['field']), ('NONDETERMINISTIC', 'meta.seq'))
        p = self.run_tool('propose.py', '--entry', 'nd_pkg.run', str(inputs), '--input-field', 'x',
                          '--path', str(self.root), '--json')
        self.assertEqual(p.returncode, 0, p.stderr)
        flags = {c['target']: c['flags'] for c in json.loads(p.stdout)['candidates']}
        self.assertIn('NONDETERMINISTIC(meta.seq)', flags['nd_pkg.stamp'])

    def test_verify_detects_nondeterministic_not_localized_and_invisible(self) -> None:
        self.write_pkg('ver_pkg', {
            '__init__.py': '''
                _counter = 0

                def flaky(x):
                    global _counter
                    _counter += 1
                    return x + _counter

                def inner(x):
                    return x + 10

                def outer(x):
                    return inner(x) * 2

                def unused(x):
                    return x + 99

                def run_flaky(x):
                    return flaky(x)

                def run_nested(x):
                    return outer(x)
            ''',
        })
        inputs = self.write_jsonl('ver_in.jsonl', [{'id': 'v1', 'x': 3}, {'id': 'v2', 'x': 5}])

        # 1. NONDETERMINISTIC
        c_flaky = self.root / 'flaky.json'
        c_flaky.write_text(json.dumps({
            'entry': 'ver_pkg.run_flaky',
            'input': 'x',
            'checkpoints': [{'name': 'flaky', 'target': 'ver_pkg.flaky', 'why': 'Increments counter'}],
        }), encoding='utf-8')
        v1 = self.run_tool('verify.py', str(c_flaky), str(inputs), '--path', str(self.root), '--json')
        self.assertEqual(v1.returncode, 1)
        d1 = json.loads(v1.stdout)
        self.assertFalse(d1['ok'])
        self.assertEqual(d1['checkpoints'][0]['status'], 'NONDETERMINISTIC')

        # 2. NOT LOCALIZED (later stage leaks via shared state into earlier stage on the next input)
        #    and INVISIBLE (unused).
        self.write_pkg('leak_pkg', {
            '__init__.py': '''
                _shared = 0

                def s1(x):
                    return x + _shared

                def s2(y):
                    return y * 2

                def unused(x):
                    return x + 99

                def run(x):
                    global _shared
                    if x == 3:
                        _shared = 0
                    a = s1(x)
                    b = s2(a)
                    _shared = b
                    return b
            ''',
        })
        c_bad = self.root / 'bad.json'
        c_bad.write_text(json.dumps({
            'entry': 'leak_pkg.run',
            'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'leak_pkg.s1', 'why': 'Stage 1'},
                {'name': 's2', 'target': 'leak_pkg.s2', 'why': 'Stage 2'},
                {'name': 'unused', 'target': 'leak_pkg.unused', 'why': 'Never called'},
            ],
        }), encoding='utf-8')
        v2 = self.run_tool('verify.py', str(c_bad), str(inputs), '--path', str(self.root), '--json')
        self.assertEqual(v2.returncode, 1)
        d2 = json.loads(v2.stdout)
        by_name = {c['name']: c for c in d2['checkpoints']}
        self.assertEqual(by_name['s1']['status'], 'OK')
        self.assertEqual(by_name['s2']['status'], 'NOT LOCALIZED')
        self.assertEqual(by_name['s2']['first_diff_stage'], 's1')
        self.assertEqual(by_name['unused']['status'], 'INVISIBLE')

    def test_propose_flags_monolith_too_coarse_and_serialization_warnings(self) -> None:
        self.write_pkg('flag_pkg', {
            '__init__.py': '''
                import xml.etree.ElementTree as ET

                def mono(x):
                    y = x + 1
                    z = y * 2
                    return z

                def sub_a(x):
                    a = x + 1
                    b = a + 2
                    c = b + 3
                    d = c + 4
                    return d

                def sub_b(x):
                    a = x * 2
                    b = a * 2
                    c = b * 2
                    d = c * 2
                    return d

                def big_stage(x):
                    u = sub_a(x)
                    v = sub_b(u)
                    el = ET.Element("item")
                    el.text = "2026-01-01T12:00:00Z"
                    return {"tags": {u, v}, "el": el, "ptr": "0x7ffee1234567"}

                def tiny_stage(x):
                    return x

                def run_coarse(x):
                    a = big_stage(x)
                    return tiny_stage(a)
            ''',
        })
        inputs = self.write_jsonl('flag_in.jsonl', [{'id': 'f1', 'input': 2}, {'id': 'f2', 'input': 4}])

        # MONOLITH
        p_mono = self.run_tool('propose.py', '--entry', 'flag_pkg.mono', str(inputs), '--path', str(self.root), '--json')
        self.assertEqual(p_mono.returncode, 0, p_mono.stderr)
        d_mono = json.loads(p_mono.stdout)
        self.assertIn('MONOLITH', [w['type'] for w in d_mono['warnings']])

        # TOO COARSE + sub_checkpoints + serialization warnings
        p_coarse = self.run_tool('propose.py', '--entry', 'flag_pkg.run_coarse', str(inputs), '--path', str(self.root), '--json')
        self.assertEqual(p_coarse.returncode, 0, p_coarse.stderr)
        d_coarse = json.loads(p_coarse.stdout)
        by_target = {c['target']: c for c in d_coarse['candidates']}
        big = by_target['flag_pkg.big_stage']
        self.assertTrue(big['too_coarse'])
        self.assertIn('flag_pkg.sub_a', big['sub_checkpoints'])
        self.assertIn('flag_pkg.sub_b', big['sub_checkpoints'])
        self.assertLessEqual({'set', 'xml-element', 'memory-address', 'timestamp'}, set(big['serialization_warnings']))
        self.assertIn('TOO COARSE', [w['type'] for w in d_coarse['warnings']])

    def test_record_ts_with_bun_if_available(self) -> None:
        bun = pinned_node()
        out_path = self.root / 'ts_new.jsonl'
        driver = self.root / 'driver.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            setOutput({json.dumps(str(out_path))});
            begin("t1");
            checkpoint("s1", {{ b: 2, a: 1, s: new Set([3, 1, 2]), m: new Map([["z", 9], ["a", 8]]) }});
            checkpoint("step", 10);
            checkpoint("step", 20);
            end();
        '''), encoding='utf-8')
        proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = out_path.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual(rec['id'], 't1')
        self.assertEqual([c['name'] for c in rec['checkpoints']], ['s1', 'step#1', 'step#2'])
        self.assertEqual(rec['checkpoints'][0]['value'], {'a': 1, 'b': 2, 'm': {'a': 8, 'z': 9}, 's': [1, 2, 3]})
        # Verify join.py accepts record.ts output seamlessly.
        old_p = self.write_jsonl('ts_old.jsonl', [rec])
        chk = self.run_tool('join.py', 'check', str(old_p), str(out_path))
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertIsNone(json.loads(chk.stdout)['stage'])

        # Unicode code-point sorting matches Python: U+FFFD < U+1F600 (UTF-16 would invert this).
        uni_path = self.root / 'ts_uni.jsonl'
        uni_driver = self.root / 'uni_driver.ts'
        uni_driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            setOutput({json.dumps(str(uni_path))});
            begin("u1");
            checkpoint("u", {{
              obj: {{ "\\u{{1F600}}": 1, "\\uFFFD": 2 }},
              set: new Set(["\\u{{1F600}}", "\\uFFFD"]),
              map: new Map([["\\u{{1F600}}", 1], ["\\uFFFD", 2]]),
            }});
            end();
        '''), encoding='utf-8')
        uproc = subprocess.run([bun, str(uni_driver)], capture_output=True, text=True)
        self.assertEqual(uproc.returncode, 0, uproc.stderr)
        u_line = uni_path.read_text(encoding='utf-8').strip()
        u_rec = json.loads(u_line)
        u_val = u_rec['checkpoints'][0]['value']
        self.assertEqual(u_val['set'], ['\ufffd', '\U0001f600'])
        self.assertEqual(list(u_val['obj'].keys()), ['\ufffd', '\U0001f600'])
        self.assertEqual(list(u_val['map'].keys()), ['\ufffd', '\U0001f600'])
        # Confirm exact byte-for-byte match with Python's serializer.
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        py_ser = cp_common.serialize({'obj': {'\U0001f600': 1, '\ufffd': 2}, 'set': {'\U0001f600', '\ufffd'}, 'map': {'\U0001f600': 1, '\ufffd': 2}})
        self.assertEqual(cp_common.canonical_json(u_val), cp_common.canonical_json(py_ser))

    def test_record_ts_replaces_an_old_capture_instead_of_appending(self) -> None:
        bun = pinned_node()
        out_path = self.root / 'ts_rerun.jsonl'
        out_path.write_text('{"id": "stale", "checkpoints": []}\n', encoding='utf-8')
        driver = self.root / 'rerun_driver.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            setOutput({json.dumps(str(out_path))});
            for (const id of ["a", "b"]) {{
              begin(id);
              checkpoint("s", 1);
              end();
            }}
        '''), encoding='utf-8')
        for _ in range(2):
            proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        ids = [json.loads(l)['id'] for l in out_path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(ids, ['a', 'b'])

    def test_record_ts_applies_the_contract_ignore_like_python(self) -> None:
        bun = pinned_node()
        contract = self.root / 'c.json'
        contract.write_text(json.dumps({'entry': 'm.run', 'input': 'x', 'ignore': ['trace'], 'checkpoints': [
            {'name': 'a', 'target': 'm.a', 'why': 'w', 'ignore': ['items[].tmp', '*.secret']}]}), encoding='utf-8')
        value = {'trace': 7, 'keep': 1, 'items': [{'tmp': 1, 'v': 2}], 'nested': {'secret': 1, 'ok': 2}}
        driver = self.root / 'drv.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, setContract }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            setContract({json.dumps(str(contract))});
            begin("i1");
            checkpoint("a", {json.dumps(value)});
            end();
        '''), encoding='utf-8')
        proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        got = json.loads(proc.stdout.strip().splitlines()[-1])['checkpoints'][0]['value']
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import common
            want = common.apply_ignore(common.serialize(value), common.load_contract(contract)['checkpoints'][0]['ignore'])
        finally:
            sys.path.remove(str(CHECKPOINTS))
        self.assertEqual(got, want)
        self.assertEqual(got, {'items': [{'v': 2}], 'keep': 1, 'nested': {'ok': 2}})

    def test_record_ts_writes_exact_digits_for_large_integers(self) -> None:
        bun = pinned_node()
        driver = self.root / 'bigint.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            begin("b");
            checkpoint("n", {{ exact: 2 ** 60, safe: 42, rounded: 9007199254740993 }});
            end();
        '''), encoding='utf-8')
        proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        value = json.loads(proc.stdout.strip().splitlines()[-1])['checkpoints'][0]['value']
        # 2**60 is a double exactly; 9007199254740993 isn't, and the double nearest it is 2**53.
        self.assertEqual(value, {'exact': 2 ** 60, 'rounded': 2 ** 53, 'safe': 42})

    def test_record_ts_error_text_matches_capture_py(self) -> None:
        bun = pinned_node()
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            from capture_py import _format_error
        finally:
            sys.path.remove(str(CHECKPOINTS))

        class OrderError(ValueError):
            pass
        cases = ['bad quantity -1 for ', '  padded  ', '']
        want = [_format_error(OrderError(m)) for m in cases]
        driver = self.root / 'err.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ errorText }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};
            class OrderError extends Error {{ override name = "OrderError"; }}
            console.log(JSON.stringify({json.dumps(cases)}.map((m) => errorText(new OrderError(m)))));
        '''), encoding='utf-8')
        proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), want)
        self.assertEqual(want, ['OrderError: bad quantity -1 for', 'OrderError: padded', 'OrderError'])

    def test_in_place_arg_capture_propose_returns_none_and_verify(self) -> None:
        self.write_pkg('mut_pkg', {
            '__init__.py': '''
                class Processor:
                    def mutate(self, doc, factor=2):
                        doc["total"] = doc["val"] * factor
                        return None

                def finalize(doc):
                    return {"done": doc["total"]}

                def run(val):
                    doc = {"val": val}
                    Processor().mutate(doc, factor=3)
                    return finalize(doc)
            ''',
        })
        inputs = self.write_jsonl('mut_in.jsonl', [{'id': 'm1', 'val': 4}, {'id': 'm2', 'val': 7}])
        contract_path = self.root / 'mut.json'

        # propose.py flags returns-none and suggests capture: arg:1 (counting self as arg:0).
        prop = self.run_tool(
            'propose.py', '--entry', 'mut_pkg.run', str(inputs),
            '--input-field', 'val', '--path', str(self.root), '--json', '--write', str(contract_path),
        )
        self.assertEqual(prop.returncode, 0, prop.stderr)
        pdata = json.loads(prop.stdout)
        mut_cand = next(c for c in pdata['candidates'] if c['target'] == 'mut_pkg.Processor.mutate')
        self.assertTrue(mut_cand['returns_none'])
        self.assertEqual(mut_cand['suggested_capture'], 'arg:1')
        written_contract = json.loads(contract_path.read_text(encoding='utf-8'))
        self.assertEqual(written_contract['checkpoints'][0]['capture'], 'arg:1')
        for cp in written_contract['checkpoints']:
            cp['why'] = f'Stage {cp["name"]}'
        contract_path.write_text(json.dumps(written_contract), encoding='utf-8')

        # verify.py perturbs the serialized snapshot for arg captures (doesn't break downstream finalize).
        ver = self.run_tool('verify.py', str(contract_path), str(inputs), '--path', str(self.root), '--json')
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertEqual([c['status'] for c in json.loads(ver.stdout)['checkpoints']], ['OK', 'OK'])

        # capture_py.py records the mutated arg after the call returns; arg:NAME also works.
        cap = self.run_tool('capture_py.py', str(contract_path), str(inputs), '--path', str(self.root))
        self.assertEqual(cap.returncode, 0, cap.stderr)
        rows = [json.loads(line) for line in cap.stdout.splitlines()]
        self.assertEqual(rows[0]['checkpoints'][0], {'name': 'mutate', 'value': {'total': 12, 'val': 4}, 'error': None})

        written_contract['checkpoints'][0]['capture'] = 'arg:doc'
        contract_path.write_text(json.dumps(written_contract), encoding='utf-8')
        ver2 = self.run_tool('verify.py', str(contract_path), str(inputs), '--path', str(self.root), '--json')
        self.assertEqual(ver2.returncode, 0, ver2.stdout + ver2.stderr)
        cap_named = self.run_tool('capture_py.py', str(contract_path), str(inputs), '--path', str(self.root))
        self.assertEqual(cap_named.returncode, 0, cap_named.stderr)
        self.assertEqual(cap_named.stdout, cap.stdout)

    def test_view_and_ignore_fields(self) -> None:
        self.write_pkg('view_pkg', {
            '__init__.py': '''
                import xml.etree.ElementTree as ET

                class Doc:
                    def __init__(self, text):
                        self.text = text
                        self.reporter = {"stream": {"destination": "noisy"}}
                    def pformat(self):
                        return f"<doc>{self.text}</doc>"

                def make_doc(text):
                    return Doc(text)

                def make_xml(text):
                    el = ET.Element("p")
                    el.text = text
                    return el

                def make_payload(text):
                    return {
                        "body": text,
                        "meta": {"ts": 12345, "version": "1.0"},
                        "items": [{"val": 1, "ts": 99}, {"val": 2, "ts": 100}],
                        "zzz_whole": "ignored last key",
                    }

                def run(text):
                    return make_doc(text), make_xml(text), make_payload(text)
            ''',
        })
        contract = self.root / 'view.json'
        contract.write_text(json.dumps({
            'entry': 'view_pkg.run',
            'input': 'text',
            'checkpoints': [
                {'name': 'doc', 'target': 'view_pkg.make_doc', 'view': '.pformat', 'why': 'Doc pformat'},
                {'name': 'xml', 'target': 'view_pkg.make_xml', 'view': 'xml.etree.ElementTree.tostring', 'why': 'XML bytes'},
                {'name': 'payload', 'target': 'view_pkg.make_payload', 'ignore': ['meta.ts', 'items[].ts', 'zzz_whole'], 'why': 'Filtered payload'},
            ],
        }), encoding='utf-8')
        inputs = self.write_jsonl('view_in.jsonl', [{'id': 'v1', 'text': 'hello'}])
        ver = self.run_tool('verify.py', str(contract), str(inputs), '--path', str(self.root), '--json')
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertEqual([c['status'] for c in json.loads(ver.stdout)['checkpoints']], ['OK', 'OK', 'OK'])
        cap = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(self.root))
        self.assertEqual(cap.returncode, 0, cap.stderr)
        rec = json.loads(cap.stdout.strip())
        by_name = {c['name']: c['value'] for c in rec['checkpoints']}
        self.assertEqual(by_name['doc'], '<doc>hello</doc>')
        self.assertEqual(by_name['xml'], {'__type__': 'bytes', 'hex': b'<p>hello</p>'.hex()})
        self.assertEqual(by_name['payload'], {
            'body': 'hello',
            'items': [{'val': 1}, {'val': 2}],
            'meta': {'version': '1.0'},
        })

    def test_join_split_stages_counts_each_stage_on_its_own(self) -> None:
        sys.path.insert(0, str(CHECKPOINTS))
        try:
            import join
        finally:
            sys.path.remove(str(CHECKPOINTS))
        joined = [{'id': 'o1', 'tags': ['t'], 'stages': [
            {'name': 'parse', 'expected': 1, 'actual': 2, 'error': None},
            {'name': 'tax', 'expected': 5, 'actual': 6, 'error': None}]}]
        split = join.split_by_stage(joined)
        self.assertEqual([r['id'] for r in split], ['o1@parse', 'o1@tax'])
        # Fingerprinted, the later stage's difference is its own group instead of hidden behind parse.
        keys = sorted(g['key'] for g in self.run_tool_fp(split)['groups'])
        self.assertEqual(keys, ['parse | - | changed | +1', 'tax | - | changed | +1'])

    def run_tool_fp(self, records: list[dict]) -> dict:
        proc = subprocess.run([sys.executable, str(FINGERPRINT), '--json'],
                              input=''.join(json.dumps(r) + '\n' for r in records), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_join_four_error_cases_and_interleaved_call_order(self) -> None:
        old_p = self.write_jsonl('e4_old.jsonl', [
            {'id': 'both_same', 'checkpoints': [
                {'name': 's1', 'value': None, 'error': 'ValueError: bad'},
                {'name': 's2', 'value': 1, 'error': None},
            ]},
            {'id': 'only_new', 'checkpoints': [{'name': 's1', 'value': 1, 'error': None}]},
            {'id': 'only_old', 'checkpoints': [{'name': 's1', 'value': None, 'error': 'ValueError: bad'}]},
            {'id': 'both_diff', 'checkpoints': [{'name': 's1', 'value': None, 'error': 'ValueError: old'}]},
        ], contract_sha='e4sha')
        new_p = self.write_jsonl('e4_new.jsonl', [
            {'id': 'both_same', 'checkpoints': [
                {'name': 's1', 'value': None, 'error': 'ValueError: bad'},
                {'name': 's2', 'value': 999, 'error': None},
            ]},
            {'id': 'only_new', 'checkpoints': [{'name': 's1', 'value': None, 'error': 'RuntimeError: boom'}]},
            {'id': 'only_old', 'checkpoints': [{'name': 's1', 'value': 42, 'error': None}]},
            {'id': 'both_diff', 'checkpoints': [{'name': 's1', 'value': None, 'error': 'TypeError: new'}]},
        ], contract_sha='e4sha')
        j = self.run_tool('join.py', str(old_p), str(new_p))
        self.assertEqual(j.returncode, 0, j.stderr)
        rows = {r['id']: r for r in (json.loads(line) for line in j.stdout.splitlines())}

        # 1. Both error identically -> expected == actual == {"__error__": msg}, error null, stops line, passes.
        self.assertEqual(rows['both_same']['stages'], [
            {'name': 's1', 'expected': {'__error__': 'ValueError: bad'}, 'actual': {'__error__': 'ValueError: bad'}, 'error': None},
        ])
        # 2. Only new errors -> error = new message.
        self.assertEqual(rows['only_new']['stages'][0]['error'], 'RuntimeError: boom')
        # 3. Only old errors -> expected = {"__error__": old}, actual = new value, error null.
        self.assertEqual(rows['only_old']['stages'], [
            {'name': 's1', 'expected': {'__error__': 'ValueError: bad'}, 'actual': 42, 'error': None},
        ])
        # 4. Both error differently -> error = new message.
        self.assertEqual(rows['both_diff']['stages'][0]['error'], 'TypeError: new')

        # Feed into fingerprint.py: both_same passes, other 3 fail with expected kinds.
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json'], input=j.stdout, capture_output=True, text=True)
        self.assertEqual(fp.returncode, 0, fp.stderr)
        fp_data = json.loads(fp.stdout)
        self.assertEqual(fp_data['pass_ids'], ['both_same'])
        keys = {g['ids'][0]: g['key'] for g in fp_data['groups']}
        self.assertEqual(keys['only_new'], 's1 | - | error | RuntimeError: boom')
        self.assertEqual(keys['only_old'], 's1 | - | changed | object->number')
        self.assertEqual(keys['both_diff'], 's1 | - | error | TypeError: new')

        # Same 4 rules in join.py check.
        for cid, want_stage in [('both_same', None), ('only_new', 's1'), ('only_old', 's1'), ('both_diff', 's1')]:
            chk = self.run_tool('join.py', 'check', str(old_p), str(new_p), '--id', cid)
            self.assertEqual(chk.returncode, 0, chk.stderr)
            self.assertEqual(json.loads(chk.stdout)['stage'], want_stage, cid)

        c_il = self.root / 'il.json'
        c_il.write_text(json.dumps({
            'entry': 'x.run', 'input': 'x',
            'checkpoints': [{'name': 'parse', 'target': 'x.parse', 'why': 'Parse item'}],
        }), encoding='utf-8')
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        il_sha = cp_common.contract_sha(c_il)
        il_old = self.write_jsonl('il_old.jsonl', [{
            'id': 'i1',
            'checkpoints': [
                {'name': 'parse#1', 'value': 1, 'error': None},
                {'name': 'calc#1', 'value': 10, 'error': None},
                {'name': 'parse#2', 'value': 2, 'error': None},
                {'name': 'calc#2', 'value': 20, 'error': None},
            ],
        }], contract_sha=il_sha)
        il_new = self.write_jsonl('il_new.jsonl', [{
            'id': 'i1',
            'checkpoints': [
                {'name': 'parse#1', 'value': 1, 'error': None},
                {'name': 'calc#1', 'value': 11, 'error': None},
                {'name': 'parse#2', 'value': 99, 'error': None},
                {'name': 'calc#2', 'value': 20, 'error': None},
            ],
        }], contract_sha=il_sha)
        il_j = self.run_tool('join.py', str(il_old), str(il_new), '--contract', str(c_il))
        self.assertEqual(il_j.returncode, 0, il_j.stderr)
        self.assertIn('checkpoint(s) not in contract: calc', il_j.stderr)
        il_rec = json.loads(il_j.stdout.strip())
        self.assertEqual([s['name'] for s in il_rec['stages']], ['parse#1', 'calc#1', 'parse#2', 'calc#2'])
        il_chk = self.run_tool('join.py', 'check', str(il_old), str(il_new))
        self.assertEqual(json.loads(il_chk.stdout)['stage'], 'calc#1')

    def test_provenance_enforcement_and_audit_checks(self) -> None:
        src = '''
            def s1(x):
                return {"v": x + 1}
            def s2(d):
                return {"out": d["v"] * 2}
            def run(x):
                return s2(s1(x))
        '''
        old_dir = self.write_pkg('aud_old', {'p/__init__.py': src})
        new_dir = self.write_pkg('aud_new', {'p/__init__.py': src.replace('* 2', '* 3')})
        run_dir = self.root / 'run'
        run_dir.mkdir()
        sample = self.write_jsonl('sample.jsonl', [{'id': 'a1', 'x': 2}, {'id': 'a2', 'x': 5}])
        full = self.write_jsonl('full.jsonl', [{'id': f'f{i}', 'x': i + 1} for i in range(1, 11)])
        contract = run_dir / 'checkpoints.json'

        # 1. verify.py fails on empty why and writes a fail stamp.
        contract.write_text(json.dumps({
            'entry': 'p.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'p.s1', 'why': ''},
                {'name': 's2', 'target': 'p.s2', 'why': 'Doubles'},
            ],
        }), encoding='utf-8')
        v_fail = self.run_tool('verify.py', str(contract), str(sample), '--path', str(old_dir), '--json')
        self.assertEqual(v_fail.returncode, 1)
        self.assertEqual(json.loads(v_fail.stdout)['checkpoints'][0]['status'], 'MISSING WHY')
        stamp_file = Path(f'{contract}.verified.json')
        self.assertTrue(stamp_file.is_file())
        self.assertEqual(json.loads(stamp_file.read_text(encoding='utf-8'))['result'], 'fail')

        # 2. capture_py.py refuses to run with a failing stamp.
        old_cap = run_dir / 'old.jsonl'
        cap_refused = self.run_tool('capture_py.py', str(contract), str(full), '--path', str(old_dir), '-o', str(old_cap))
        self.assertEqual(cap_refused.returncode, 2)
        self.assertIn('verify.py', cap_refused.stderr)

        # 3. --unverified lets capture run, writing unverified=true into sidecar.
        cap_unv = self.run_tool('capture_py.py', str(contract), str(full), '--path', str(old_dir), '-o', str(old_cap), '--unverified')
        self.assertEqual(cap_unv.returncode, 0, cap_unv.stderr)
        self.assertTrue(json.loads(Path(f'{old_cap}.meta.json').read_text(encoding='utf-8')).get('unverified'))

        # 4. Fix why, verify on sample first, then capture on full -> audit MUST FAIL capture_inputs.
        contract.write_text(json.dumps({
            'entry': 'p.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'p.s1', 'why': 'Adds one'},
                {'name': 's2', 'target': 'p.s2', 'why': 'Doubles'},
            ],
        }), encoding='utf-8')
        v_sample = self.run_tool('verify.py', str(contract), str(sample), '--path', str(old_dir), '--json')
        self.assertEqual(v_sample.returncode, 0, v_sample.stdout + v_sample.stderr)
        self.assertEqual(json.loads(stamp_file.read_text(encoding='utf-8'))['result'], 'pass')

        new_cap = run_dir / 'new.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(full), '--path', str(old_dir), '-o', str(old_cap)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(full), '--path', str(new_dir), '-o', str(new_cap)).returncode, 0)

        # 5. join.py refuses mismatched contract_sha and missing sidecar.
        bad_new = self.write_jsonl('bad_new.jsonl', [], contract_sha='0' * 64)
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(bad_new)).returncode, 2)
        no_meta = self.write_jsonl('no_meta.jsonl', [])
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(no_meta)).returncode, 2)

        # 6. Join + fingerprint + groups.json, check sample-vs-full verify FAILS capture_inputs.
        sweep = run_dir / 'sweep.jsonl'
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(new_cap), '--contract', str(contract), '-o', str(sweep)).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                            capture_output=True, text=True)
        self.assertEqual(fp.returncode, 0, fp.stderr)
        fp_path = run_dir / 'fingerprint.json'
        fp_path.write_text(fp.stdout, encoding='utf-8')
        fp_data = json.loads(fp.stdout)
        keys = [g['key'] for g in fp_data['groups']]
        key_counts = {g['key']: g['count'] for g in fp_data['groups']}
        warnings_list = fp_data['warnings']
        groups_path = run_dir / 'groups.json'
        groups_obj = {
            'groups': [{'name': 'mult', 'keys': keys, 'brief': 's2 multiplies by 3 instead of 2'}],
            'warnings': [
                {
                    'warning_type': w['type'],
                    'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                    'decision': 'accept',
                    'reason': 'Confirmed ratio 1.5',
                    'checked_inputs': sum(key_counts.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                    'unexplained_ids': [],
                }
                for w in warnings_list if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
            ],
        }
        groups_path.write_text(json.dumps(groups_obj), encoding='utf-8')

        def audit_statuses() -> dict[str, str]:
            proc = self.run_tool('audit.py', str(run_dir), '--json')
            self.assertEqual(proc.returncode, 1, proc.stdout)
            return {c['name']: c['status'] for c in json.loads(proc.stdout)['checks']}

        # Verifying on sample while capturing on full FAILS capture_inputs.
        self.assertEqual(audit_statuses()['capture_inputs'], 'FAIL')

        # Re-verify on full corpus and recapture -> full chain PASSES.
        self.assertEqual(self.run_tool('verify.py', str(contract), str(full), '--path', str(old_dir), '--json').returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(full), '--path', str(old_dir), '-o', str(old_cap)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(full), '--path', str(new_dir), '-o', str(new_cap)).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(new_cap), '--contract', str(contract), '-o', str(sweep)).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                            capture_output=True, text=True)
        fp_path.write_text(fp.stdout, encoding='utf-8')

        aud_ok = self.run_tool('audit.py', str(run_dir), '--json')
        self.assertEqual(aud_ok.returncode, 0, aud_ok.stdout + aud_ok.stderr)
        checks_ok = {c['name']: c['status'] for c in json.loads(aud_ok.stdout)['checks']}
        self.assertTrue(all(st == 'PASS' for st in checks_ok.values()), checks_ok)

        # 7. Break each audit condition in turn and confirm audit.py fails that specific check.
        # 7a. Missing warning decision
        groups_path.write_text(json.dumps({**groups_obj, 'warnings': []}), encoding='utf-8')
        self.assertEqual(audit_statuses()['warnings'], 'FAIL')
        # 7a2. Accepted merge with checked_inputs too low -> FAIL
        low_checked = {**groups_obj, 'warnings': [{**groups_obj['warnings'][0], 'checked_inputs': 1}]}
        groups_path.write_text(json.dumps(low_checked), encoding='utf-8')
        self.assertEqual(audit_statuses()['warnings'], 'FAIL')
        # 7a3. Accepted merge with unexplained_ids not in their own group -> FAIL; in own group -> PASS
        unexp = {**groups_obj, 'warnings': [{**groups_obj['warnings'][0], 'unexplained_ids': ['f1']}]}
        groups_path.write_text(json.dumps(unexp), encoding='utf-8')
        self.assertEqual(audit_statuses()['warnings'], 'FAIL')
        unexp_ok = {
            **unexp,
            'groups': [*groups_obj['groups'], {'name': 'unexplained', 'keys': [], 'ids': ['f1'], 'brief': 'Unexplained id f1'}],
        }
        groups_path.write_text(json.dumps(unexp_ok), encoding='utf-8')
        self.assertEqual(self.run_tool('audit.py', str(run_dir), '--json').returncode, 0)
        groups_path.write_text(json.dumps(groups_obj), encoding='utf-8')

        # 7b. Missing key in groups.json
        groups_path.write_text(json.dumps({**groups_obj, 'groups': [{'name': 'mult', 'keys': keys[:-1], 'brief': 'x'}]}), encoding='utf-8')
        self.assertEqual(audit_statuses()['groups'], 'FAIL')
        # 7c. Duplicate key in groups.json
        groups_path.write_text(json.dumps({**groups_obj, 'groups': [
            {'name': 'a', 'keys': keys, 'brief': 'x'}, {'name': 'b', 'keys': [keys[0]], 'brief': 'y'}
        ]}), encoding='utf-8')
        self.assertEqual(audit_statuses()['groups'], 'FAIL')
        groups_path.write_text(json.dumps(groups_obj), encoding='utf-8')

        # 7d. Tamper sweep.jsonl -> fingerprint provenance fails
        orig_sweep = sweep.read_bytes()
        sweep.write_bytes(orig_sweep + b'\n')
        self.assertEqual(audit_statuses()['fingerprint'], 'FAIL')
        sweep.write_bytes(orig_sweep)

        # 7e. Tamper old.jsonl -> join old_sha fails
        orig_old = old_cap.read_bytes()
        old_cap.write_bytes(orig_old + b'\n')
        self.assertEqual(audit_statuses()['join'], 'FAIL')
        old_cap.write_bytes(orig_old)

        # 7f. Mark old capture unverified, missing coverage (--no-coverage), or bad entry_check -> old_capture / new_capture fails
        old_meta_p = Path(f'{old_cap}.meta.json')
        orig_old_meta = old_meta_p.read_text(encoding='utf-8')
        old_meta_p.write_text(json.dumps({**json.loads(orig_old_meta), 'unverified': True}), encoding='utf-8')
        self.assertEqual(audit_statuses()['old_capture'], 'FAIL')
        no_cov = json.loads(orig_old_meta)
        del no_cov['coverage']
        old_meta_p.write_text(json.dumps(no_cov), encoding='utf-8')
        self.assertEqual(audit_statuses()['old_capture'], 'FAIL')
        old_meta_p.write_text(orig_old_meta, encoding='utf-8')

        # 7f2. new_capture entry_check missing, wrong count, or disagreement -> FAIL; isolated=True -> PASS
        new_meta_p = Path(f'{new_cap}.meta.json')
        orig_new_meta = new_meta_p.read_text(encoding='utf-8')
        nm = json.loads(orig_new_meta)
        new_meta_p.write_text(json.dumps({k: v for k, v in nm.items() if k != 'entry_check'}), encoding='utf-8')
        self.assertEqual(audit_statuses()['new_capture'], 'FAIL')
        new_meta_p.write_text(json.dumps({**nm, 'entry_check': {'checked': 3, 'disagreements': []}}), encoding='utf-8')
        self.assertEqual(audit_statuses()['new_capture'], 'FAIL')
        new_meta_p.write_text(json.dumps({**nm, 'entry_check': {'checked': nm['records'], 'disagreements': ['f1']}}), encoding='utf-8')
        self.assertEqual(audit_statuses()['new_capture'], 'FAIL')
        # An isolated-stage sweep has no entry_check of its own: it fails alone, passes only with --main
        # pointing at a normal sweep of the same inputs that passes in full, and fails if that one is
        # isolated too (so marking the main sweep isolated can't skip the entry check).
        new_meta_p.write_text(orig_new_meta, encoding='utf-8')
        main_dir = self.root / 'main_run'
        shutil.copytree(run_dir, main_dir)
        iso_meta = {k: v for k, v in nm.items() if k != 'entry_check'}
        iso_meta['isolated'] = True
        iso_meta['isolated_from_sha'] = hashlib.sha256(old_cap.read_bytes()).hexdigest()
        new_meta_p.write_text(json.dumps(iso_meta), encoding='utf-8')
        self.assertEqual(audit_statuses()['isolated'], 'FAIL')
        # An isolated sweep must be joined with --split-stages: the unsplit join fails 'join' even with --main.
        unsplit = self.run_tool('audit.py', str(run_dir), '--main', str(main_dir), '--json')
        self.assertEqual(unsplit.returncode, 1, unsplit.stdout)
        self.assertEqual({c['name']: c['status'] for c in json.loads(unsplit.stdout)['checks']}['join'], 'FAIL')
        saved = {f: f.read_bytes() for f in (sweep, Path(f'{sweep}.meta.json'), fp_path, groups_path)}
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(new_cap), '--contract', str(contract),
                                       '--split-stages', '-o', str(sweep)).returncode, 0)
        fp_split = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                                  capture_output=True, text=True, check=True)
        fp_path.write_text(fp_split.stdout, encoding='utf-8')
        split_data = json.loads(fp_split.stdout)
        split_counts = {g['key']: g['count'] for g in split_data['groups']}
        groups_path.write_text(json.dumps({
            'groups': [{'name': 'mult', 'keys': [g['key'] for g in split_data['groups']], 'brief': 's2 multiplies by 3 instead of 2'}],
            'warnings': [
                {
                    'warning_type': w['type'],
                    'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                    'decision': 'accept',
                    'reason': 'Confirmed ratio 1.5',
                    'checked_inputs': sum(split_counts.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                    'unexplained_ids': [],
                }
                for w in split_data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
            ],
        }), encoding='utf-8')
        with_main = self.run_tool('audit.py', str(run_dir), '--main', str(main_dir), '--json')
        self.assertEqual(with_main.returncode, 0, with_main.stdout)
        Path(f'{main_dir / "new.jsonl"}.meta.json').write_text(json.dumps(iso_meta), encoding='utf-8')
        self.assertEqual(self.run_tool('audit.py', str(run_dir), '--main', str(main_dir), '--json').returncode, 1)
        for f, data in saved.items():
            f.write_bytes(data)
        new_meta_p.write_text(orig_new_meta, encoding='utf-8')

        # 7g. Edit contract after verify -> verify_stamp fails
        orig_contract = contract.read_text(encoding='utf-8')
        contract.write_text(orig_contract.replace('Doubles', 'Triples'), encoding='utf-8')
        self.assertEqual(audit_statuses()['verify_stamp'], 'FAIL')
        contract.write_text(orig_contract, encoding='utf-8')

        # 7h. capture_py.py --no-coverage omits coverage and causes audit to fail
        self.assertEqual(
            self.run_tool('capture_py.py', str(contract), str(full), '--path', str(old_dir), '-o', str(old_cap), '--no-coverage').returncode,
            0,
        )
        self.assertNotIn('coverage', json.loads(old_meta_p.read_text(encoding='utf-8')))
        self.assertEqual(audit_statuses()['old_capture'], 'FAIL')

    def test_audit_catches_hand_edited_fingerprint_and_hand_written_stamp(self) -> None:
        src = '''
            def s1(x):
                return {"v": x + 1}
            def s2(d):
                return {"out": d["v"] * 2}
            def unused(x):
                return x
            def run(x):
                return s2(s1(x))
        '''
        old_dir = self.write_pkg('rt_old', {'m/__init__.py': src})
        new_dir = self.write_pkg('rt_new', {'m/__init__.py': src.replace('x + 1', 'x + 2').replace('* 2', '* 3')})
        run_dir = self.root / 'honest'
        run_dir.mkdir()
        inputs = self.write_jsonl('rt_in.jsonl', [{'id': f'i{i}', 'x': i} for i in range(1, 6)])
        contract = run_dir / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'm.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'm.s1', 'why': 'Adds one'},
                {'name': 's2', 'target': 'm.s2', 'why': 'Doubles'},
            ],
        }), encoding='utf-8')

        # Build honest run (also verify a directed batch in its own folder passes).
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(old_dir)).returncode, 0)
        old_cap = run_dir / 'old.jsonl'
        new_cap = run_dir / 'new.jsonl'
        sweep = run_dir / 'sweep.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(old_dir), '-o', str(old_cap)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(new_dir), '-o', str(new_cap)).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(new_cap), '--contract', str(contract), '-o', str(sweep)).returncode, 0)
        fp_proc = subprocess.run(
            [sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
            capture_output=True, text=True,
        )
        self.assertEqual(fp_proc.returncode, 0, fp_proc.stderr)
        fp_path = run_dir / 'fingerprint.json'
        fp_path.write_text(fp_proc.stdout, encoding='utf-8')
        fp_data = json.loads(fp_proc.stdout)
        kc = {g['key']: g['count'] for g in fp_data['groups']}
        groups_path = run_dir / 'groups.json'
        groups_obj = {
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Bug'} for i, g in enumerate(fp_data['groups'])],
            'warnings': [
                {
                    'warning_type': w['type'],
                    'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                    'decision': 'accept',
                    'reason': 'Checked all inputs',
                    'checked_inputs': sum(kc.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                    'unexplained_ids': [],
                }
                for w in fp_data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
            ],
        }
        groups_path.write_text(json.dumps(groups_obj), encoding='utf-8')

        # Honest run passes with full verify + fingerprint recheck.
        aud_ok = self.run_tool('audit.py', str(run_dir), '--json')
        self.assertEqual(aud_ok.returncode, 0, aud_ok.stdout)
        ok_checks = {c['name']: c['status'] for c in json.loads(aud_ok.stdout)['checks']}
        self.assertEqual(ok_checks['verify_recheck'], 'PASS')
        self.assertEqual(ok_checks['fingerprint'], 'PASS')

        # --no-recheck skips verify rerun and marks verify_recheck as FAIL/SKIPPED.
        aud_skip = self.run_tool('audit.py', str(run_dir), '--no-recheck', '--json')
        self.assertEqual(aud_skip.returncode, 1)
        skip_chk = next(c for c in json.loads(aud_skip.stdout)['checks'] if c['name'] == 'verify_recheck')
        self.assertEqual(skip_chk['status'], 'FAIL')
        self.assertIn('SKIPPED', skip_chk['detail'])

        # Cheat 1: delete a group from fingerprint.json and keep groups.json consistent with what's left.
        edited_fp = json.loads(fp_proc.stdout)
        edited_fp['groups'] = edited_fp['groups'][1:]
        edited_fp['warnings'] = []
        fp_path.write_text(json.dumps(edited_fp), encoding='utf-8')
        groups_path.write_text(json.dumps({'groups': [], 'warnings': []}), encoding='utf-8')
        aud_c1 = self.run_tool('audit.py', str(run_dir), '--json')
        self.assertEqual(aud_c1.returncode, 1)
        c1_checks = {c['name']: c['status'] for c in json.loads(aud_c1.stdout)['checks']}
        self.assertEqual(c1_checks['fingerprint'], 'FAIL')
        fp_path.write_text(fp_proc.stdout, encoding='utf-8')
        groups_path.write_text(json.dumps(groups_obj), encoding='utf-8')

        # Cheat 2: hand-written verify stamp with result="pass" and exact hashes on a failing contract (unused checkpoint).
        cheat_dir = self.root / 'cheat_stamp'
        cheat_dir.mkdir()
        bad_contract = cheat_dir / 'checkpoints.json'
        bad_contract.write_text(json.dumps({
            'entry': 'm.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'm.s1', 'why': 'Adds one'},
                {'name': 'unused', 'target': 'm.unused', 'why': 'Never called'},
            ],
        }), encoding='utf-8')
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        hand_stamp = {
            'contract_sha': cp_common.contract_sha(bad_contract),
            'inputs_path': str(inputs.resolve()),
            'inputs_sha': cp_common.sha256_file(inputs),
            'inputs_count': 5,
            'paths': [str(old_dir.resolve())],
            'result': 'pass',
            'checkpoints': [{'name': 's1', 'status': 'OK'}, {'name': 'unused', 'status': 'OK'}],
            'tool_version': cp_common.TOOL_VERSION,
        }
        Path(f'{bad_contract}.verified.json').write_text(json.dumps(hand_stamp), encoding='utf-8')
        c_old = cheat_dir / 'old.jsonl'
        c_new = cheat_dir / 'new.jsonl'
        c_sweep = cheat_dir / 'sweep.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(bad_contract), str(inputs), '--path', str(old_dir), '-o', str(c_old)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(bad_contract), str(inputs), '--path', str(new_dir), '-o', str(c_new)).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(c_old), str(c_new), '--contract', str(bad_contract), '-o', str(c_sweep)).returncode, 0)
        cfp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{c_sweep}.meta.json', str(c_sweep)],
                             capture_output=True, text=True)
        (cheat_dir / 'fingerprint.json').write_text(cfp.stdout, encoding='utf-8')
        cfp_data = json.loads(cfp.stdout)
        ckc = {g['key']: g['count'] for g in cfp_data['groups']}
        (cheat_dir / 'groups.json').write_text(json.dumps({
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Bug'} for i, g in enumerate(cfp_data['groups'])],
            'warnings': [
                {'warning_type': w['type'], 'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                 'decision': 'accept', 'reason': 'ok',
                 'checked_inputs': sum(ckc.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                 'unexplained_ids': []}
                for w in cfp_data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
            ],
        }), encoding='utf-8')
        aud_c2 = self.run_tool('audit.py', str(cheat_dir), '--json')
        self.assertEqual(aud_c2.returncode, 1)
        c2_checks = {c['name']: c['status'] for c in json.loads(aud_c2.stdout)['checks']}
        self.assertEqual(c2_checks['verify_stamp'], 'PASS')
        self.assertEqual(c2_checks['verify_recheck'], 'FAIL')

        # Cheat 3: copy new.jsonl over old.jsonl after capture -> join.py refuses AND audit.py FAILS old_capture.
        orig_old_bytes = old_cap.read_bytes()
        old_cap.write_bytes(new_cap.read_bytes())
        swapped_join = self.run_tool('join.py', str(old_cap), str(new_cap), '--contract', str(contract), '-o', str(sweep))
        self.assertEqual(swapped_join.returncode, 2)
        self.assertIn('output_sha', swapped_join.stderr)
        aud_c3 = self.run_tool('audit.py', str(run_dir), '--json')
        self.assertEqual(aud_c3.returncode, 1)
        c3_checks = {c['name']: c['status'] for c in json.loads(aud_c3.stdout)['checks']}
        self.assertEqual(c3_checks['old_capture'], 'FAIL')
        old_cap.write_bytes(orig_old_bytes)

        # Directed run folder with its own inputs passes end-to-end.
        dir_run = self.root / 'directed'
        dir_run.mkdir()
        dir_in = self.write_jsonl('dir_in.jsonl', [{'id': 'edge0', 'x': 0}, {'id': 'edge_neg', 'x': -1}])
        dir_contract = dir_run / 'checkpoints.json'
        shutil.copy2(contract, dir_contract)
        self.assertEqual(self.run_tool('verify.py', str(dir_contract), str(dir_in), '--path', str(old_dir)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(dir_contract), str(dir_in), '--path', str(old_dir), '-o', str(dir_run / 'old.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(dir_contract), str(dir_in), '--path', str(new_dir), '-o', str(dir_run / 'new.jsonl')).returncode, 0)
        self.assertEqual(self.run_tool('join.py', str(dir_run / 'old.jsonl'), str(dir_run / 'new.jsonl'), '--contract', str(dir_contract), '-o', str(dir_run / 'sweep.jsonl')).returncode, 0)
        dfp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', str(dir_run / 'sweep.jsonl.meta.json'), str(dir_run / 'sweep.jsonl')],
                             capture_output=True, text=True)
        (dir_run / 'fingerprint.json').write_text(dfp.stdout, encoding='utf-8')
        dfp_data = json.loads(dfp.stdout)
        dkc = {g['key']: g['count'] for g in dfp_data['groups']}
        (dir_run / 'groups.json').write_text(json.dumps({
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Directed bug'} for i, g in enumerate(dfp_data['groups'])],
            'warnings': [
                {'warning_type': w['type'], 'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                 'decision': 'accept', 'reason': 'ok',
                 'checked_inputs': sum(dkc.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                 'unexplained_ids': []}
                for w in dfp_data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
            ],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('audit.py', str(dir_run)).returncode, 0)

    def test_capture_py_branch_and_line_coverage(self) -> None:
        self.write_pkg('cov_pkg', {
            '__init__.py': '''
                def check_val(x):
                    if x > 10:
                        return x * 2
                    if x < 0:
                        return -x
                    return x + 1

                def run(x):
                    return check_val(x)
            ''',
        })
        contract = self.root / 'cov.json'
        contract.write_text(json.dumps({
            'entry': 'cov_pkg.run', 'input': 'x',
            'checkpoints': [{'name': 'check_val', 'target': 'cov_pkg.check_val', 'why': 'Branches on x'}],
        }), encoding='utf-8')
        # Only hit x=5 (false on both ifs) and x=20 (true on first if); never hit x < 0!
        inputs = self.write_jsonl('cov_in.jsonl', [{'id': 'c1', 'x': 5}, {'id': 'c2', 'x': 20}])
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(self.root)).returncode, 0)
        out = self.root / 'cov_out.jsonl'
        cap = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(self.root), '-o', str(out))
        self.assertEqual(cap.returncode, 0, cap.stderr)
        cov = json.loads(Path(f'{out}.meta.json').read_text(encoding='utf-8'))['coverage']
        self.assertEqual(cov['branches_total'], 4)
        self.assertEqual(cov['branches_hit'], 3)  # first if: 2/2, second if: 1/2
        self.assertLess(cov['lines_hit'], cov['lines_total'])
        self.assertTrue(cov['uncovered'])

    def test_record_ts_contract_sha_matches_python_and_writes_sidecar(self) -> None:
        bun = pinned_node()
        contract = self.root / 'c_ts.json'
        contract.write_text(json.dumps({
            'entry': 'pkg.run', 'input': 'x',
            'checkpoints': [{'name': 's1', 'target': 'pkg.s1', 'why': 'Stage \U0001f600 and \ufffd'}],
            'serialize': {'max_depth': 6},
        }, indent=2, ensure_ascii=False), encoding='utf-8')
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        py_sha = cp_common.contract_sha(contract)

        out_path = self.root / 'ts_cap.jsonl'
        driver = self.root / 'hash_driver.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, confirmEntry, end, finish, setContract, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            const sha = setContract({json.dumps(str(contract))});
            setOutput({json.dumps(str(out_path))});
            begin("x1");
            checkpoint("s1", 42);
            confirmEntry(true);
            end();
            begin("x2");
            checkpoint("s1", 99);
            confirmEntry(false);
            end();
            finish();
            console.log(sha);
        '''), encoding='utf-8')
        proc = subprocess.run([bun, str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ts_sha = proc.stdout.strip()
        self.assertEqual(ts_sha, py_sha)
        meta = json.loads(Path(f'{out_path}.meta.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['tool'], 'record.ts')
        self.assertEqual(meta['contract_sha'], py_sha)
        self.assertEqual(meta['output_sha'], hashlib.sha256(out_path.read_bytes()).hexdigest())
        self.assertEqual(meta['records'], 2)
        self.assertEqual(meta['entry_check'], {'checked': 2, 'disagreements': ['x2']})

    def test_capture_py_isolated_from_unmasks_later_stage_bug(self) -> None:
        old_src = '''
            def s1(x):
                return {"v": x + 1}
            def s2(d):
                return {"v": d["v"] * 2}
            def s3(d):
                return {"out": d["v"] + 10}
            def run(x):
                return s3(s2(s1(x)))
        '''
        new_src = '''
            def s1(x):
                return {"v": x + 2}
            def s2(d):
                return {"v": d["v"] * 2}
            def s3(d):
                return {"out": d["v"] + 20}
            def run(x):
                return s3(s2(s1(x)))
        '''
        old_dir = self.write_pkg('iso_old', {'pipe/__init__.py': old_src})
        new_dir = self.write_pkg('iso_new', {'pipe/__init__.py': new_src})
        inputs = self.write_jsonl('iso_in.jsonl', [{'id': f'i{i}', 'x': i} for i in range(1, 5)])
        contract = self.root / 'iso_contract.json'
        contract.write_text(json.dumps({
            'entry': 'pipe.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'pipe.s1', 'why': 'Adds one'},
                {'name': 's2', 'target': 'pipe.s2', 'why': 'Doubles'},
                {'name': 's3', 'target': 'pipe.s3', 'why': 'Adds ten'},
            ],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(old_dir)).returncode, 0)

        old_cap = self.root / 'iso_old.jsonl'
        norm_new = self.root / 'iso_norm_new.jsonl'
        iso_new = self.root / 'iso_new.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(old_dir), '-o', str(old_cap)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(new_dir), '-o', str(norm_new)).returncode, 0)
        iso_proc = self.run_tool(
            'capture_py.py', str(contract), str(inputs), '--path', str(new_dir),
            '--isolated-from', str(old_cap), '-o', str(iso_new),
        )
        self.assertEqual(iso_proc.returncode, 0, iso_proc.stderr)

        # Normal sweep: s1 masks s3 on all inputs hitting both.
        norm_sweep = self.root / 'norm_sweep.jsonl'
        self.assertEqual(self.run_tool('join.py', str(old_cap), str(norm_new), '--contract', str(contract), '-o', str(norm_sweep)).returncode, 0)
        norm_fp = json.loads(subprocess.run(
            [sys.executable, str(FINGERPRINT), '--json', str(norm_sweep)], capture_output=True, text=True, check=True,
        ).stdout)
        norm_stages = {g['key'].split(' | ')[0] for g in norm_fp['groups']}
        self.assertEqual(norm_stages, {'s1'})

        # Isolated sweep with --split-stages: both s1 and s3 surface (s2 matches on old s1 output).
        iso_sweep = self.root / 'iso_sweep.jsonl'
        self.assertEqual(self.run_tool(
            'join.py', str(old_cap), str(iso_new), '--contract', str(contract), '--split-stages', '-o', str(iso_sweep),
        ).returncode, 0)
        iso_fp = json.loads(subprocess.run(
            [sys.executable, str(FINGERPRINT), '--json', str(iso_sweep)], capture_output=True, text=True, check=True,
        ).stdout)
        iso_stages = {g['key'].split(' | ')[0] for g in iso_fp['groups']}
        self.assertEqual(iso_stages, {'s1', 's3'})

        # Sidecar records isolated=True, isolated_from_sha, not_isolated for s1, and omits entry_check.
        iso_meta = json.loads(Path(f'{iso_new}.meta.json').read_text(encoding='utf-8'))
        self.assertTrue(iso_meta['isolated'])
        self.assertEqual(iso_meta['isolated_from_sha'], hashlib.sha256(old_cap.read_bytes()).hexdigest())
        self.assertNotIn('entry_check', iso_meta)
        not_iso_names = {entry['name'] for entry in iso_meta['not_isolated']}
        self.assertEqual(not_iso_names, {'s1'})

        # Non-plain-JSON previous checkpoint value (serialized object with __type__) leaves next stage unisolated.
        obj_src = '''
            class Box:
                def __init__(self, v):
                    self.v = v
            def make(x):
                return Box(x + 1)
            def read_box(b):
                return {"out": b.v * 2}
            def run(x):
                return read_box(make(x))
        '''
        obj_dir = self.write_pkg('iso_obj', {'objm/__init__.py': obj_src})
        obj_contract = self.root / 'iso_obj.json'
        obj_contract.write_text(json.dumps({
            'entry': 'objm.run', 'input': 'x',
            'checkpoints': [
                {'name': 'make', 'target': 'objm.make', 'why': 'Wraps x in Box'},
                {'name': 'read_box', 'target': 'objm.read_box', 'why': 'Reads Box'},
            ],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(obj_contract), str(inputs), '--path', str(obj_dir)).returncode, 0)
        obj_old = self.root / 'obj_old.jsonl'
        obj_iso = self.root / 'obj_iso.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(obj_contract), str(inputs), '--path', str(obj_dir), '-o', str(obj_old)).returncode, 0)
        self.assertEqual(self.run_tool(
            'capture_py.py', str(obj_contract), str(inputs), '--path', str(obj_dir),
            '--isolated-from', str(obj_old), '-o', str(obj_iso),
        ).returncode, 0)
        obj_rows = [json.loads(line) for line in obj_iso.read_text(encoding='utf-8').splitlines() if line.strip()]
        read_ev = next(c for c in obj_rows[0]['checkpoints'] if c['name'] == 'read_box')
        self.assertIs(read_ev.get('isolated'), False)
        self.assertIn('plain JSON', read_ev.get('isolated_reason', ''))
        obj_meta = json.loads(Path(f'{obj_iso}.meta.json').read_text(encoding='utf-8'))
        self.assertIn('read_box', {entry['name'] for entry in obj_meta['not_isolated']})

    def test_isolated_from_skips_values_recorded_through_ignore(self) -> None:
        # s1's recorded value drops "dbg" (ignore), but s2 needs it: feeding the recorded value would crash s2.
        src = '''
            def s1(x):
                return {"v": x + 1, "dbg": "k"}
            def s2(d):
                return {"out": d["v"] * 2, "tag": d["dbg"]}
            def run(x):
                return s2(s1(x))
        '''
        pkg = self.write_pkg('iso_ign', {'ig/__init__.py': src})
        inputs = self.write_jsonl('iso_ign_in.jsonl', [{'id': f'i{i}', 'x': i} for i in range(1, 4)])
        contract = self.root / 'iso_ign.json'
        contract.write_text(json.dumps({
            'entry': 'ig.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'ig.s1', 'why': 'Adds one', 'ignore': ['dbg']},
                {'name': 's2', 'target': 'ig.s2', 'why': 'Doubles'},
            ],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(pkg)).returncode, 0)
        old_cap = self.root / 'iso_ign_old.jsonl'
        iso_cap = self.root / 'iso_ign_iso.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg), '-o', str(old_cap)).returncode, 0)
        proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg),
                             '--isolated-from', str(old_cap), '-o', str(iso_cap))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Same code on both sides: an honest isolated capture records exactly what the old side did.
        def stages(path: Path) -> list:
            return [[(c['name'], c['value'], c['error']) for c in json.loads(l)['checkpoints']]
                    for l in path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(stages(iso_cap), stages(old_cap))
        meta = json.loads(Path(f'{iso_cap}.meta.json').read_text(encoding='utf-8'))
        reasons = {e['name']: e['reason'] for e in meta['not_isolated']}
        self.assertEqual(set(reasons), {'s1', 's2'})
        self.assertIn('view or ignore', reasons['s2'])

    def test_isolated_from_skips_an_argument_that_is_not_the_previous_output(self) -> None:
        # A return capture swaps the first positional argument; for a method that is self, and for
        # s2(cfg, d) it is cfg. Swapping either would break correct code on every input.
        src = '''
            def s1(x):
                return {"v": x + 1}
            def s2(cfg, d):
                return {"out": d["v"] * cfg["k"]}
            class P:
                def s3(self, d):
                    return {"z": d["out"] + 1}
            def run(x):
                return P().s3(s2({"k": 2}, s1(x)))
        '''
        pkg = self.write_pkg('iso_shape', {'sh/__init__.py': src})
        inputs = self.write_jsonl('iso_shape_in.jsonl', [{'id': f'i{i}', 'x': i} for i in range(1, 4)])
        contract = self.root / 'iso_shape.json'
        contract.write_text(json.dumps({
            'entry': 'sh.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'sh.s1', 'why': 'Adds one'},
                {'name': 's2', 'target': 'sh.s2', 'why': 'Scales by config'},
                {'name': 's3', 'target': 'sh.P.s3', 'why': 'Adds one more'},
            ],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inputs), '--path', str(pkg)).returncode, 0)
        old_cap = self.root / 'iso_shape_old.jsonl'
        iso_cap = self.root / 'iso_shape_iso.jsonl'
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg), '-o', str(old_cap)).returncode, 0)
        proc = self.run_tool('capture_py.py', str(contract), str(inputs), '--path', str(pkg),
                             '--isolated-from', str(old_cap), '-o', str(iso_cap))
        self.assertEqual(proc.returncode, 0, proc.stderr)

        def stages(path: Path) -> list:
            return [[(c['name'], c['value'], c['error']) for c in json.loads(l)['checkpoints']]
                    for l in path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(stages(iso_cap), stages(old_cap))
        reasons = {e['name']: e['reason'] for e in json.loads(Path(f'{iso_cap}.meta.json').read_text(encoding='utf-8'))['not_isolated']}
        self.assertEqual(set(reasons), {'s1', 's2', 's3'})
        self.assertIn('shape', reasons['s2'])
        self.assertIn('shape', reasons['s3'])

    def test_record_ts_matches_python_error_names_and_contract_max_depth(self) -> None:
        # A JS subclass keeps name "Error" unless set, so errorText uses the class name like Python's type name.
        # setContract reads serialize.max_depth, so both sides cut nesting off at the same depth.
        contract = self.root / 'depth_contract.json'
        contract.write_text(json.dumps({
            'entry': 'm.run', 'input': 'x', 'serialize': {'max_depth': 2},
            'checkpoints': [{'name': 'deep', 'target': 'm.deep', 'why': 'Builds nesting'}],
        }), encoding='utf-8')
        driver = self.root / 'err_depth.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ errorText, serialize, setContract }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            class ValueError extends Error {{}}
            class Named extends Error {{ constructor(m: string) {{ super(m); this.name = "KeyError"; }} }}
            setContract({json.dumps(str(contract))});
            console.log(JSON.stringify({{
              sub: errorText(new ValueError(" bad value ")),
              named: errorText(new Named("k")),
              plain: errorText(new Error("x")),
              deep: serialize({{ a: {{ b: {{ c: 1 }} }} }}),
              arr: serialize({{ a: {{ b: [1] }} }}),
              set: serialize({{ a: {{ b: new Set([1]) }} }}),
              map: serialize({{ a: {{ b: new Map([["k", 1]]) }} }}),
            }}));
        '''), encoding='utf-8')
        proc = subprocess.run([pinned_node(), str(driver)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out['sub'], 'ValueError: bad value')
        self.assertEqual(out['named'], 'KeyError: k')
        self.assertEqual(out['plain'], 'Error: x')
        sys.path.insert(0, str(CHECKPOINTS))
        import common as cp_common
        self.assertEqual(out['deep'], {'a': {'b': '<max_depth:dict>'}})
        self.assertEqual(out['deep'], cp_common.serialize({'a': {'b': {'c': 1}}}, max_depth=2))
        self.assertEqual(out['arr'], {'a': {'b': '<max_depth:list>'}})
        self.assertEqual(out['arr'], cp_common.serialize({'a': {'b': [1]}}, max_depth=2))
        self.assertEqual(out['set'], {'a': {'b': '<max_depth:set>'}})
        self.assertEqual(out['set'], cp_common.serialize({'a': {'b': {1}}}, max_depth=2))
        self.assertEqual(out['map'], {'a': {'b': '<max_depth:dict>'}})

    def _build_mask_sweep(self, folder: Path, rows: list[dict], old_dir: Path, new_dir: Path,
                          isolated_from: Path | None = None) -> None:
        folder.mkdir(parents=True)
        inp = self.write_jsonl(str(folder / 'inputs.jsonl'), rows)
        contract = folder / 'checkpoints.json'
        contract.write_text(json.dumps({
            'entry': 'mk.run', 'input': 'x',
            'checkpoints': [
                {'name': 's1', 'target': 'mk.s1', 'why': 'Adds one', 'ignore': ['dbg']},
                {'name': 's2', 'target': 'mk.s2', 'why': 'Doubles'},
            ],
        }), encoding='utf-8')
        self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--path', str(old_dir)).returncode, 0)
        self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(old_dir), '-o', str(folder / 'old.jsonl')).returncode, 0)
        new_args = ['capture_py.py', str(contract), str(inp), '--path', str(new_dir), '-o', str(folder / 'new.jsonl')]
        join_args = ['join.py', str(folder / 'old.jsonl'), str(folder / 'new.jsonl'), '--contract', str(contract),
                     '--inputs', str(inp), '-o', str(folder / 'sweep.jsonl')]
        if isolated_from is not None:
            new_args += ['--isolated-from', str(isolated_from)]
            join_args.append('--split-stages')
        self.assertEqual(self.run_tool(*new_args).returncode, 0)
        self.assertEqual(self.run_tool(*join_args).returncode, 0)
        fp = subprocess.run([sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{folder}/sweep.jsonl.meta.json',
                             str(folder / 'sweep.jsonl')], capture_output=True, text=True, check=True)
        (folder / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
        data = json.loads(fp.stdout)
        counts = {g['key']: g['count'] for g in data['groups']}
        (folder / 'groups.json').write_text(json.dumps({
            'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Bug'} for i, g in enumerate(data['groups'])],
            'warnings': [{'warning_type': w['type'], 'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                          'decision': 'accept', 'reason': 'Checked',
                          'checked_inputs': sum(counts.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                          'unexplained_ids': []}
                         for w in data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}],
        }), encoding='utf-8')

    def test_handback_requires_a_same_input_comparison_for_unisolated_stages(self) -> None:
        # s1 is recorded through an ignore, so isolated/ cannot feed s2 and s2 runs unisolated. The new s1 is
        # wrong for every x > 0, so in run/ s2 never sees the same input on both sides and its own bug (* 3)
        # stays hidden. The hand-back fails, naming s2, until a directed probe (x = 0, where s1 agrees) compares it.
        old_src = '''
            def s1(x):
                return {"v": x + 1, "dbg": "k"}
            def s2(d):
                return {"out": d["v"] * 2}
            def run(x):
                return s2(s1(x))
        '''
        new_src = old_src.replace('x + 1', '(x + 2 if x > 0 else x + 1)').replace('* 2', '* 3')
        old_dir = self.write_pkg('mask_old', {'mk/__init__.py': old_src})
        new_dir = self.write_pkg('mask_new', {'mk/__init__.py': new_src})

        def build(folder: Path, rows: list[dict], isolated_from: Path | None = None) -> None:
            self._build_mask_sweep(folder, rows, old_dir, new_dir, isolated_from)

        main_rows = [{'id': f'm{i}', 'x': i} for i in range(1, 5)]
        work = self.root / 'mask_work'
        build(work / 'run', main_rows)
        build(work / 'isolated', main_rows, isolated_from=work / 'run' / 'old.jsonl')
        build(work / 'directed', [{'id': 'd_big', 'x': 7}])  # s1 differs here too: still no same-input s2

        res = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(res.returncode, 1, res.stdout)
        chk = next(c for c in json.loads(res.stdout)['checks'] if c['name'] == 'not_isolated')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn('s2', chk['detail'])
        self.assertNotIn('s1', chk['detail'])

        # A directed probe where s1 agrees (x = 0) compares s2 on the same input, exposing its bug.
        shutil.rmtree(work / 'directed')
        build(work / 'directed', [{'id': 'd_zero', 'x': 0}, {'id': 'd_big', 'x': 7}])
        d_fp = json.loads((work / 'directed' / 'fingerprint.json').read_text(encoding='utf-8'))
        self.assertTrue(any(g['key'].startswith('s2') for g in d_fp['groups']), d_fp['groups'])
        ok = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(ok.returncode, 0, ok.stdout)
        notes = [(c['status'], c['detail']) for c in json.loads(ok.stdout)['checks'] if c['name'] == 'not_isolated']
        self.assertEqual(notes, [('NOTE', 's1 (no earlier checkpoint); s2 (previous checkpoint is recorded through a view or ignore, not its real value)')])


    def test_handback_tracks_each_occurrence_of_a_repeated_stage(self) -> None:
        # s2 runs twice per input. s2#1 (on a constant) agrees on every input, so it is compared; s2#2 runs
        # unisolated (s1 is recorded through an ignore) and is masked by the s1 bug for every x > 0. Comparing
        # s2#1 must not count for s2#2.
        old_src = '''
            def s1(x):
                return {"v": x + 1, "dbg": "k"}
            def s2(d):
                return {"out": d["v"] * 2}
            def run(x):
                first = s2({"v": 5})
                return [first, s2(s1(x))]
        '''
        new_src = old_src.replace('x + 1', '(x + 2 if x > 0 else x + 1)').replace(
            'd["v"] * 2', 'd["v"] * (3 if d["v"] == 1 else 2)')
        old_dir = self.write_pkg('rep_old', {'mk/__init__.py': old_src})
        new_dir = self.write_pkg('rep_new', {'mk/__init__.py': new_src})
        main_rows = [{'id': f'm{i}', 'x': i} for i in range(1, 5)]
        work = self.root / 'rep_work'
        self._build_mask_sweep(work / 'run', main_rows, old_dir, new_dir)
        self._build_mask_sweep(work / 'isolated', main_rows, old_dir, new_dir, isolated_from=work / 'run' / 'old.jsonl')
        self._build_mask_sweep(work / 'directed', [{'id': 'd_big', 'x': 7}], old_dir, new_dir)

        res = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(res.returncode, 1, res.stdout)
        chk = next(c for c in json.loads(res.stdout)['checks'] if c['name'] == 'not_isolated')
        self.assertEqual(chk['status'], 'FAIL')
        self.assertIn('s2#2', chk['detail'])
        self.assertNotIn('s2#1', chk['detail'])

        shutil.rmtree(work / 'directed')
        self._build_mask_sweep(work / 'directed', [{'id': 'd_zero', 'x': 0}, {'id': 'd_big', 'x': 7}], old_dir, new_dir)
        def occurrence(side: str) -> dict:
            rec = next(json.loads(l) for l in (work / 'directed' / f'{side}.jsonl').read_text(encoding='utf-8').splitlines()
                       if json.loads(l)['id'] == 'd_zero')
            return next(c['value'] for c in rec['checkpoints'] if c['name'] == 's2#2')
        self.assertEqual(occurrence('old'), {'out': 2})
        self.assertEqual(occurrence('new'), {'out': 3})
        ok = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(ok.returncode, 0, ok.stdout)

    def test_join_refuses_duplicate_ids_and_record_ts_rerun_overwrites(self) -> None:
        rec = {'id': 'd1', 'checkpoints': [{'name': 's', 'value': 1, 'error': None}]}
        once = self.write_jsonl('dup_once.jsonl', [rec])
        twice = self.write_jsonl('dup_twice.jsonl', [rec, rec])
        res = self.run_tool('join.py', 'check', str(once), str(twice), '--id', 'd1')
        self.assertEqual(res.returncode, 2, res.stdout)
        self.assertIn("duplicate id 'd1'", res.stderr)

        out_path = self.root / 'rerun_new.jsonl'
        driver = self.root / 'rerun_driver.ts'
        driver.write_text(textwrap.dedent(f'''
            import {{ begin, checkpoint, end, finish, setOutput }} from {json.dumps(str(CHECKPOINTS / 'record.ts'))};

            setOutput({json.dumps(str(out_path))});
            begin("r1");
            checkpoint("s", Number(process.argv[2]));
            end();
            finish();
        '''), encoding='utf-8')
        node = pinned_node()
        for value in ('1', '2'):
            proc = subprocess.run([node, str(driver), value], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        # The rerun replaces the file: exactly the second run's record, not the first kept or both appended.
        self.assertEqual([json.loads(l) for l in out_path.read_text(encoding='utf-8').splitlines()],
                         [{'id': 'r1', 'checkpoints': [{'name': 's', 'value': 2, 'error': None}]}])

    def test_audit_main_requires_isolated_and_handback_checks_all_three_folders(self) -> None:
        old_src = '''
            def s1(x):
                return {"v": x + 1}
            def s2(d):
                return {"out": d["v"] * 2}
            def run(x):
                return s2(s1(x))
        '''
        new_src = old_src.replace('x + 1', 'x + 2').replace('* 2', '* 3')
        old_dir = self.write_pkg('hb_old', {'m/__init__.py': old_src})
        new_dir = self.write_pkg('hb_new', {'m/__init__.py': new_src})

        def make_groups(fp_data: dict) -> dict:
            kc = {g['key']: g['count'] for g in fp_data['groups']}
            return {
                'groups': [{'name': f'g{i}', 'keys': [g['key']], 'brief': 'Bug'} for i, g in enumerate(fp_data['groups'])],
                'warnings': [
                    {
                        'warning_type': w['type'],
                        'keys': sorted(w['keys']) if 'keys' in w else [w['key']],
                        'decision': 'accept',
                        'reason': 'Checked',
                        'checked_inputs': sum(kc.get(k, 0) for k in (w['keys'] if 'keys' in w else [w['key']])),
                        'unexplained_ids': [],
                    }
                    for w in fp_data['warnings'] if w['type'] in {'PROPORTIONAL', 'SHIFTED', 'UNIVERSAL', 'STUCK', 'SPLIT', 'MERGE'}
                ],
            }

        def build_run(folder: Path, rows: list[dict], *, isolated_from: Path | None = None,
                      split_stages: bool | None = None) -> None:
            folder.mkdir(parents=True, exist_ok=True)
            inp = folder / 'inputs.jsonl'
            inp.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
            contract = folder / 'checkpoints.json'
            contract.write_text(json.dumps({
                'entry': 'm.run', 'input': 'x',
                'checkpoints': [
                    {'name': 's1', 'target': 'm.s1', 'why': 'Adds one'},
                    {'name': 's2', 'target': 'm.s2', 'why': 'Doubles'},
                ],
            }), encoding='utf-8')
            self.assertEqual(self.run_tool('verify.py', str(contract), str(inp), '--path', str(old_dir)).returncode, 0)
            old_cap = folder / 'old.jsonl'
            new_cap = folder / 'new.jsonl'
            sweep = folder / 'sweep.jsonl'
            self.assertEqual(self.run_tool('capture_py.py', str(contract), str(inp), '--path', str(old_dir), '-o', str(old_cap)).returncode, 0)
            new_args = ['capture_py.py', str(contract), str(inp), '--path', str(new_dir), '-o', str(new_cap)]
            if isolated_from is not None:
                new_args += ['--isolated-from', str(isolated_from)]
            self.assertEqual(self.run_tool(*new_args).returncode, 0)
            join_args = ['join.py', str(old_cap), str(new_cap), '--contract', str(contract), '--inputs', str(inp), '-o', str(sweep)]
            if (isolated_from is not None) if split_stages is None else split_stages:
                join_args.append('--split-stages')
            self.assertEqual(self.run_tool(*join_args).returncode, 0)
            fp_proc = subprocess.run(
                [sys.executable, str(FINGERPRINT), '--json', '--provenance', f'{sweep}.meta.json', str(sweep)],
                capture_output=True, text=True, check=True,
            )
            (folder / 'fingerprint.json').write_text(fp_proc.stdout, encoding='utf-8')
            (folder / 'groups.json').write_text(json.dumps(make_groups(json.loads(fp_proc.stdout))), encoding='utf-8')

        work = self.root / 'handback_work'
        main_rows = [{'id': f'm{i}', 'x': i} for i in range(1, 5)]
        dir_rows = [{'id': 'd0', 'x': 0}, {'id': 'd_neg', 'x': -1}]
        build_run(work / 'run', main_rows)
        build_run(work / 'isolated', main_rows, isolated_from=work / 'run' / 'old.jsonl')
        build_run(work / 'directed', dir_rows)

        # (a) --main on non-isolated captures must FAIL isolated.
        non_iso_main = self.run_tool('audit.py', str(work / 'run'), '--main', str(work / 'run'), '--json')
        self.assertEqual(non_iso_main.returncode, 1)
        checks = {c['name']: c['status'] for c in json.loads(non_iso_main.stdout)['checks']}
        self.assertEqual(checks['isolated'], 'FAIL')

        # (b) --handback passes on complete run/ + isolated/ + directed/.
        hb_ok = self.run_tool('audit.py', '--handback', str(work), '--json')
        self.assertEqual(hb_ok.returncode, 0, hb_ok.stdout)
        self.assertTrue(json.loads(hb_ok.stdout)['ok'])
        # Stages the isolated sweep could not isolate are surfaced in the hand-back report, not only the sidecar.
        note = [c for c in json.loads(hb_ok.stdout)['checks'] if c['name'] == 'not_isolated']
        self.assertEqual([(c['status'], c['detail']) for c in note], [('NOTE', 's1 (no earlier checkpoint)')])
        hb_text = self.run_tool('audit.py', '--handback', str(work))
        self.assertIn('NOTE not_isolated: s1 (no earlier checkpoint)', hb_text.stdout)

        # isolated/ fed from a different old capture than the one it is audited with fails isolated.
        stale = self.root / 'hb_stale_source'
        shutil.copytree(work, stale)
        meta_p = stale / 'isolated' / 'new.jsonl.meta.json'
        stale_meta = json.loads(meta_p.read_text(encoding='utf-8'))
        stale_meta['isolated_from_sha'] = '0' * 64
        meta_p.write_text(json.dumps(stale_meta), encoding='utf-8')
        res_stale = self.run_tool('audit.py', '--handback', str(stale), '--json')
        self.assertEqual(res_stale.returncode, 1, res_stale.stdout)
        chk_stale = next(c for c in json.loads(res_stale.stdout)['checks'] if c['name'] == 'isolated')
        self.assertIn('isolated_from_sha', chk_stale['detail'])
        # A Python isolated capture with no isolated_from_sha fails the same way.
        del stale_meta['isolated_from_sha']
        meta_p.write_text(json.dumps(stale_meta), encoding='utf-8')
        res_missing = self.run_tool('audit.py', '--handback', str(stale), '--json')
        self.assertEqual(res_missing.returncode, 1, res_missing.stdout)
        chk_missing = next(c for c in json.loads(res_missing.stdout)['checks'] if c['name'] == 'isolated')
        self.assertIn('isolated_from_sha', chk_missing['detail'])

        # Consuming fixture: isolated s2 really takes the supplied s1 value (new s2 multiplies by 3), so the
        # outputs differ by source. The audited source gives (x + 1) * 3 and passes (hb_ok above); a stale
        # source gives its own values and fails on isolated_from_sha.
        def s2_values(folder: Path) -> list:
            return [next(c['value'] for c in json.loads(l)['checkpoints'] if c['name'] == 's2')
                    for l in (folder / 'new.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(s2_values(work / 'isolated'), [{'out': (i + 1) * 3} for i in range(1, 5)])
        consumed = self.root / 'hb_stale_consumed'
        shutil.copytree(work, consumed)
        stale_src = self.root / 'stale_old.jsonl'
        stale_rows = [json.loads(l) for l in (work / 'run' / 'old.jsonl').read_text(encoding='utf-8').splitlines()]
        for row in stale_rows:
            row['checkpoints'][0]['value']['v'] += 100
        stale_src.write_text(''.join(json.dumps(r) + '\n' for r in stale_rows), encoding='utf-8')
        shutil.rmtree(consumed / 'isolated')
        build_run(consumed / 'isolated', main_rows, isolated_from=stale_src)
        self.assertEqual(s2_values(consumed / 'isolated'), [{'out': (i + 101) * 3} for i in range(1, 5)])
        res_consumed = self.run_tool('audit.py', '--handback', str(consumed), '--json')
        self.assertEqual(res_consumed.returncode, 1, res_consumed.stdout)
        chk_consumed = next(c for c in json.loads(res_consumed.stdout)['checks'] if c['name'] == 'isolated')
        self.assertEqual(chk_consumed['status'], 'FAIL')
        self.assertIn('isolated_from_sha', chk_consumed['detail'])

        # Missing each required folder fails and names it.
        for missing in ('directed', 'isolated', 'run'):
            partial = self.root / f'hb_no_{missing}'
            shutil.copytree(work, partial)
            shutil.rmtree(partial / missing)
            res = self.run_tool('audit.py', '--handback', str(partial), '--json')
            self.assertEqual(res.returncode, 1)
            report = json.loads(res.stdout)
            chk = next(c for c in report['checks'] if c['name'] == missing)
            self.assertEqual(chk['status'], 'FAIL')
            self.assertIn('missing', chk['detail'])

        # directed/ reusing run/'s inputs fails directed.
        same_dir = self.root / 'hb_same_inputs'
        shutil.copytree(work, same_dir)
        shutil.rmtree(same_dir / 'directed')
        shutil.copytree(same_dir / 'run', same_dir / 'directed')
        res_same = self.run_tool('audit.py', '--handback', str(same_dir), '--json')
        self.assertEqual(res_same.returncode, 1)
        chk_same = next(c for c in json.loads(res_same.stdout)['checks'] if c['name'] == 'directed')
        self.assertEqual(chk_same['status'], 'FAIL')
        self.assertIn('match run inputs', chk_same['detail'])

        # isolated/ that is not actually isolated fails isolated.
        non_iso_hb = self.root / 'hb_non_iso'
        shutil.copytree(work, non_iso_hb)
        shutil.rmtree(non_iso_hb / 'isolated')
        shutil.copytree(non_iso_hb / 'run', non_iso_hb / 'isolated')
        res_ni = self.run_tool('audit.py', '--handback', str(non_iso_hb), '--json')
        self.assertEqual(res_ni.returncode, 1)
        chk_ni = next(c for c in json.loads(res_ni.stdout)['checks'] if c['name'] == 'isolated')
        self.assertEqual(chk_ni['status'], 'FAIL')

        # isolated/ joined without --split-stages fails: later bugs would still hide behind earlier ones.
        no_split = self.root / 'hb_no_split'
        shutil.copytree(work, no_split)
        shutil.rmtree(no_split / 'isolated')
        build_run(no_split / 'isolated', main_rows, isolated_from=no_split / 'run' / 'old.jsonl', split_stages=False)
        res_ns = self.run_tool('audit.py', '--handback', str(no_split), '--json')
        self.assertEqual(res_ns.returncode, 1, res_ns.stdout)
        chk_ns = next(c for c in json.loads(res_ns.stdout)['checks'] if c['name'] == 'isolated')
        self.assertEqual(chk_ns['status'], 'FAIL')
        self.assertIn('--split-stages', chk_ns['detail'])

    def test_planted_bug_selftest_passes(self) -> None:
        for seed in ('2', '3'):
            proc = self.run_tool('selftest.py', seed)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_compare_versions_runner_against_708d6ad(self) -> None:
        # The baseline is committed so the test needs no git history; its hash pins it to 708d6ad's file.
        old_fp = FINGERPRINT.parent / 'compare_versions' / 'baseline_708d6ad.py'
        self.assertEqual(hashlib.sha256(old_fp.read_bytes()).hexdigest(),
                         'f5cd30c2b0c460581f7083ce1464bde6922de85960a67e82dacdeafc7ea1a012')
        runner = FINGERPRINT.parent / 'compare_versions' / 'run.py'
        proc = subprocess.run(
            [sys.executable, str(runner), str(old_fp), str(FINGERPRINT),
             '--batches', '4', '--batch-size', '15', '--json'],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data['verify']['ok'])
        self.assertIn('AUDIT PASS', data['audit'])
        self.assertTrue(data['fingerprint']['groups'])
        for g in data['fingerprint']['groups']:
            key = g['key']
            stage = key.split(' | ', 1)[0].split('#', 1)[0]
            intended = (
                stage == 'bucket_string_diff'
                or key.startswith('summarize | warnings[] | extra')
                or key.startswith('summarize | groups[].since')
                # Added after 708d6ad: exact first stage per input, for per-item masking.
                or key.startswith('summarize | groups[].first_stage')
                # Added after 708d6ad: error keys keep the masked message, so the old key is a prefix
                # of the new one.
                or (stage == 'fingerprint_record' and ' | changed | end len+' in key)
                or (stage == 'summarize' and key.startswith('summarize | groups[].key | changed | end len+'))
            )
            self.assertTrue(intended, f'unexpected regression group: {key}')


class TestCheckpointGenerator(unittest.TestCase):
    """Tests for skills/checkpoints/generator/ (shape, edges, tiers, coverage adapters, tags, shrink, hints, selftest)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.skills_dir = ROOT / 'skills'
        cls.cp_dir = cls.skills_dir / 'checkpoints'
        cls.gen_cli = cls.cp_dir / 'generator' / 'generate.py'
        cls.gen_selftest = cls.cp_dir / 'generator' / 'selftest.py'
        for p in (str(cls.skills_dir), str(cls.cp_dir)):
            if p not in sys.path:
                sys.path.insert(0, p)

    def test_shape_inference_and_valid_generation(self) -> None:
        from checkpoints.generator.shape import generate_valid, infer_shape
        samples = [
            {
                'id': 'ORD-001',
                'region': 'CA',
                'coupon': None,
                'items': [{'sku': 'SKU010', 'qty': 2, 'price': 100}],
            },
            {
                'id': 'ORD-002',
                'region': 'NY',
                'coupon': 'SAVE10',
                'note': 'rush',
                'items': [
                    {'sku': 'SKU025', 'qty': 5, 'price': 250},
                    {'sku': 'SKU099', 'qty': 10, 'price': 500},
                ],
            },
            {
                'id': 'ORD-003',
                'region': 'CA',
                'coupon': None,
                'items': [{'sku': 'SKU042', 'qty': 1, 'price': 99}],
            },
        ]
        shape = infer_shape(samples)
        keys = shape['dict']['keys']
        self.assertFalse(keys['region']['optional'])
        self.assertTrue(keys['note']['optional'])
        self.assertAlmostEqual(keys['note']['presence_rate'], 1 / 3)
        self.assertTrue(keys['region']['shape']['string']['is_enum'])
        self.assertEqual(set(keys['region']['shape']['string']['samples']), {'CA', 'NY'})
        self.assertEqual(keys['id']['shape']['string']['pattern']['prefix'], 'ORD-')
        self.assertEqual(keys['id']['shape']['string']['pattern']['width'], 3)
        self.assertIn('null', keys['coupon']['shape']['types'])
        self.assertIn('str', keys['coupon']['shape']['types'])

        arr = keys['items']['shape']['list']
        self.assertEqual((arr['min_len'], arr['max_len']), (1, 2))
        qty_num = arr['item']['dict']['keys']['qty']['shape']['number']
        self.assertEqual((qty_num['min'], qty_num['max']), (1, 10))
        self.assertTrue(qty_num['int_only'])

        import random as _random
        rng = _random.Random(7)
        generated = [generate_valid(shape, rng) for _ in range(40)]
        for g in generated:
            self.assertIn(g['region'], {'CA', 'NY'})
            self.assertTrue(g['id'].startswith('ORD-'))
            self.assertTrue(1 <= len(g['items']) <= 2)
            for it in g['items']:
                self.assertIsInstance(it['qty'], int)
                self.assertTrue(1 <= it['qty'] <= 10)
        notes = ['note' in g for g in generated]
        self.assertTrue(any(notes) and not all(notes))

    def test_hints_file_overrides_shape(self) -> None:
        from checkpoints.generator.shape import generate_valid, infer_shape, load_hints
        samples = [{'region': 'CA', 'qty': 2, 'tags': []}]
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / 'hints.json'
            hp.write_text(json.dumps({
                'fields': {
                    'region': {'enum': ['CA', 'OR', 'WA']},
                    'qty': {'min': 1, 'max': 5, 'int_only': True},
                    'tags': {'non_empty': True, 'max_len': 2},
                },
            }), encoding='utf-8')
            hints = load_hints(hp)
        shape = infer_shape(samples, hints=hints)
        import random as _random
        rng = _random.Random(3)
        regions = set()
        for _ in range(30):
            v = generate_valid(shape, rng)
            regions.add(v['region'])
            self.assertTrue(1 <= v['qty'] <= 5)
            self.assertTrue(1 <= len(v['tags']) <= 2)
        self.assertEqual(regions, {'CA', 'OR', 'WA'})

    def test_number_edge_family_boundaries_and_signed_ties(self) -> None:
        import math as _math
        from checkpoints.generator.mutate import generate_edge_mutations
        from checkpoints.generator.shape import infer_shape
        base = {'qty': 5, 'rate': 1.25}
        shape = infer_shape([{'qty': 2, 'rate': 1.25}, {'qty': 8, 'rate': 2.5}])
        valid_muts = generate_edge_mutations(base, shape, tier='valid')
        mal_muts = generate_edge_mutations(base, shape, tier='malformed')

        qty_vals = [m['qty'] for m, lbl in valid_muts if lbl.startswith('qty:')]
        rate_vals = [m['rate'] for m, lbl in valid_muts if lbl.startswith('rate:')]
        mal_qty_vals = [m['qty'] for m, lbl in mal_muts if lbl.startswith('qty:')]

        for expected in (-1, 0, 1, 2, 3, 7, 8, 9, 2**53 - 1, 2**53, 2**53 + 1, 10**20, 10**21):
            self.assertIn(expected, qty_vals)
        for expected in (-25, -15, -5, 5, 15, 25, -(10**15 + 5), -(10**15 + 15), 10**15 + 5, 10**15 + 15):
            self.assertIn(expected, qty_vals)
        for expected in (-3.5, -2.5, -1.5, -0.5, 0.5, 1.5, 2.5, 3.5, -(1e12 + 0.5), 1e12 + 0.5, 1e-6, 1e-7):
            self.assertIn(expected, rate_vals)
        self.assertTrue(any(isinstance(v, float) and _math.isnan(v) for v in mal_qty_vals))
        self.assertTrue(any(isinstance(v, float) and _math.isinf(v) and v > 0 for v in mal_qty_vals))
        self.assertTrue(any(isinstance(v, float) and _math.isinf(v) and v < 0 for v in mal_qty_vals))

    def test_string_edge_family_unicode_whitespace_and_non_bmp(self) -> None:
        from checkpoints.generator.mutate import generate_edge_mutations
        from checkpoints.generator.shape import infer_shape
        base = {'name': 'Abc'}
        shape = infer_shape([base])
        valid_muts = generate_edge_mutations(base, shape, tier='valid')
        by_label = {lbl: m['name'] for m, lbl in valid_muts if lbl.startswith('name:')}

        self.assertEqual(by_label['name:empty'], '')
        self.assertEqual(by_label['name:pad_spaces'], ' Abc ')
        self.assertEqual(by_label['name:case_lower'], 'abc')
        self.assertEqual(by_label['name:case_upper'], 'ABC')
        self.assertGreaterEqual(len(by_label['name:very_long_1k']), 1024)
        self.assertEqual(by_label['name:non_bmp_rocket'], '🚀')
        for u_name, ch in (
            ('u_feff', '\ufeff'), ('u_00a0', '\u00a0'), ('u_200b', '\u200b'),
            ('u_2028', '\u2028'), ('u_3000', '\u3000'),
        ):
            self.assertEqual(by_label[f'name:lead_{u_name}'], f'{ch}Abc')
            self.assertEqual(by_label[f'name:trail_{u_name}'], f'Abc{ch}')

    def test_number_edges_reach_negative_odd_floor_ties(self) -> None:
        # Half-up rounding (floor(x + 0.5)) and Python's round() differ only on some ties; on negative
        # odd-floor ties they differ where positive ties do not, so the valid tier must reach them.
        import math
        from checkpoints.generator.mutate import generate_edge_mutations
        from checkpoints.generator.shape import infer_shape
        base = {'rate': 1.25, 'cents': 3}
        muts = generate_edge_mutations(base, infer_shape([base]), tier='valid')
        rates = [m['rate'] for m, lbl in muts if lbl.startswith('rate:') and isinstance(m['rate'], float)]
        cents = [m['cents'] for m, lbl in muts if lbl.startswith('cents:') and isinstance(m['cents'], int)]

        def differs(v: float) -> bool:
            return round(v) != math.floor(v + 0.5)

        self.assertTrue(any(v < 0 and differs(v) for v in rates), rates)
        self.assertTrue(any(v > 0 and differs(v) for v in rates), rates)
        self.assertTrue(any(v < 0 and differs(v / 10) for v in cents), cents)
        self.assertTrue(any(v > 0 and differs(v / 10) for v in cents), cents)

    def test_generated_jsonl_rows_survive_line_separator_edges(self) -> None:
        # A U+2028 edge value written raw would split its row under str.splitlines().
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry', 'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            samples_path = tdp / 'samples.jsonl'
            samples_path.write_text(json.dumps({'id': 's0', 'req': {'code': 'Abc'}}) + '\n', encoding='utf-8')
            out = tdp / 'inputs.jsonl'
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path), '--samples', str(samples_path),
                 '--tier', 'valid', '--no-coverage', '-n', '200', '-o', str(out)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            text = out.read_text(encoding='utf-8')
            self.assertIn('\\u2028', text)
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
            self.assertTrue(any('\u2028' in r['req']['code'] for r in rows))

    def test_valid_and_malformed_tier_contents(self) -> None:
        import math as _math
        from checkpoints.generator.mutate import generate_edge_mutations
        from checkpoints.generator.shape import infer_shape
        base = {'region': 'CA', 'items': [{'sku': 'SKU1', 'qty': 5, 'unit_cents': 100}]}
        shape = infer_shape([base])
        valid_muts = generate_edge_mutations(base, shape, tier='valid')
        mal_muts = generate_edge_mutations(base, shape, tier='malformed')
        self.assertTrue(valid_muts)
        self.assertTrue(mal_muts)

        for val, lbl in valid_muts:
            self.assertIsInstance(val, dict, f'valid tier emitted non-dict root: {lbl}')
            self.assertIn('region', val, f'valid tier dropped required key: {lbl}')
            self.assertNotIn('__extra__', val, f'valid tier added extra key: {lbl}')
            self.assertIsInstance(val['region'], str, f'valid tier wrong type for region: {lbl}')
            self.assertIsInstance(val['items'], list, f'valid tier wrong type for items: {lbl}')
            for it in val['items']:
                self.assertIsInstance(it['qty'], int, f'valid tier non-int qty: {lbl}')
                self.assertNotIsInstance(it['qty'], bool, f'valid tier bool qty: {lbl}')

        mal_vals = [v for v, _ in mal_muts]
        # Verify actual payload values for every malformed category, not just labels.
        self.assertTrue(any(not isinstance(v, dict) for v in mal_vals), 'missing non-dict root value')
        dicts = [v for v in mal_vals if isinstance(v, dict)]
        self.assertTrue(any(d == {} for d in dicts), 'missing empty dict value')
        self.assertTrue(
            any(d and (('region' not in d) != ('items' not in d)) for d in dicts),
            'missing single-key deletion (absent required key)',
        )
        self.assertTrue(any('__extra__' in d or '__proto__' in d for d in dicts), 'missing extra key')
        self.assertTrue(
            any('region' in d and not isinstance(d['region'], str) for d in dicts),
            'missing wrong-type region value',
        )
        self.assertTrue(
            any('items' in d and not isinstance(d['items'], list) for d in dicts),
            'missing wrong-type items value',
        )
        item_qtys = [
            it['qty'] for d in dicts if isinstance(d.get('items'), list)
            for it in d['items'] if isinstance(it, dict) and 'qty' in it
        ]
        self.assertTrue(
            any(isinstance(q, str) or isinstance(q, bool) or q is None for q in item_qtys),
            'missing wrong-type qty value',
        )
        self.assertTrue(
            any(isinstance(q, float) and _math.isnan(q) for q in item_qtys),
            'missing NaN qty value',
        )
        self.assertTrue(
            any(isinstance(q, float) and _math.isinf(q) for q in item_qtys),
            'missing Infinity qty value',
        )

    def test_python_tracer_coverage_loop_and_automatic_tags(self) -> None:
        import importlib
        from checkpoints.generator.coverage_loop import OldTracer, grow_corpus
        from checkpoints.generator.shape import infer_shape
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            (tdp / 'toy_gen_mod.py').write_text(
                'def run(req):\n'
                '    bonus = 10 if req["mode"] == "VIP" else 0\n'
                '    n = req["n"]\n'
                '    if n <= 0:\n'
                '        raise ValueError("non-positive")\n'
                '    if n >= 10:\n'
                '        return n * 2 + bonus\n'
                '    return n + bonus\n',
                encoding='utf-8',
            )
            sys.path.insert(0, td)
            try:
                mod = importlib.import_module('toy_gen_mod')
                tracer = OldTracer(mod.run, {'toy_gen_mod'})
                seeds = [{'mode': 'STD', 'n': 3}]
                shape = infer_shape(seeds)
                initial = tracer.summarize_coverage([tracer.run_one(seeds[0])])
                self.assertLess(initial['branches_hit'], initial['branches_total'])

                import random as _random
                corpus, stats = grow_corpus(
                    tracer, seeds, shape, _random.Random(42), max_evals=400, max_stale=150, tier='valid',
                )
                self.assertEqual(stats.coverage['branches_hit'], stats.coverage['branches_total'])

                contract_path = tdp / 'checkpoints.json'
                contract_path.write_text(json.dumps({
                    'entry': 'toy_gen_mod.run',
                    'input': 'req',
                    'checkpoints': [{'name': 'run', 'target': 'toy_gen_mod.run'}],
                }), encoding='utf-8')
                samples_path = tdp / 'samples.jsonl'
                samples_path.write_text(json.dumps({'id': 's0', 'req': seeds[0]}) + '\n', encoding='utf-8')
                out_path = tdp / 'inputs.jsonl'
                proc = subprocess.run(
                    [sys.executable, str(self.gen_cli), str(contract_path),
                     '--samples', str(samples_path), '--path', td,
                     '--tier', 'valid', '-n', '60', '--seed', '5',
                     '--max-cov-evals', '300', '-o', str(out_path)],
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                sidecar = json.loads(Path(f'{out_path}.meta.json').read_text(encoding='utf-8'))
                self.assertEqual(sidecar['coverage_mode'], 'python_trace')
                self.assertEqual(
                    sidecar['final_coverage']['branches_hit'],
                    sidecar['final_coverage']['branches_total'],
                )
                # Assert br: and err: tags appear on the emitted JSONL rows and match each row's input.
                rows = [json.loads(l) for l in out_path.read_text(encoding='utf-8').split('\n') if l.strip()]
                self.assertEqual(len(rows), 60)
                emitted_tags = {t for r in rows for t in r.get('tags', [])}
                self.assertTrue(any(t.startswith('br:run:L') for t in emitted_tags))
                self.assertTrue(any(t.startswith('err:ValueError@run:L') for t in emitted_tags))
                for r in rows:
                    n = r['req']['n']
                    tags = r['tags']
                    self.assertTrue(any(t.startswith('br:run:L') for t in tags), r)
                    if n <= 0:
                        self.assertTrue(any(t.startswith('err:ValueError@run:L') for t in tags), r)
                    else:
                        self.assertFalse(any(t.startswith('err:') for t in tags), r)
            finally:
                sys.path.remove(td)
                sys.modules.pop('toy_gen_mod', None)

    def test_external_coverage_cmd_adapter_and_no_coverage_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry',
                'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            samples_path = tdp / 'samples.jsonl'
            samples_path.write_text(json.dumps({'id': 's0', 'req': {'mode': 'A', 'n': 3}}) + '\n', encoding='utf-8')

            cov_script = tdp / 'fake_cov.py'
            cov_script.write_text(
                'import json, sys\n'
                'data = json.loads(open(sys.argv[1]).read())\n'
                'branches = ["br:root"]\n'
                'if isinstance(data, dict) and isinstance(data.get("n"), int):\n'
                '    branches.append("br:n_neg" if data["n"] <= 0 else ("br:n_big" if data["n"] >= 10 else "br:n_mid"))\n'
                'open(sys.argv[2], "w").write(json.dumps(branches))\n',
                encoding='utf-8',
            )

            out_cov = tdp / 'with_cov.jsonl'
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--tier', 'valid',
                 '--coverage-cmd', f'{sys.executable} {cov_script} {{input}} {{out}}',
                 '-n', '40', '--max-cov-evals', '60', '--max-stale', '25',
                 '-o', str(out_cov)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            meta = json.loads(Path(f'{out_cov}.meta.json').read_text(encoding='utf-8'))
            self.assertEqual(meta['coverage_mode'], 'coverage_cmd')
            rows = [json.loads(l) for l in out_cov.read_text(encoding='utf-8').split('\n') if l.strip()]
            self.assertTrue(any('br:n_big' in r['tags'] for r in rows))
            self.assertTrue(any('br:n_neg' in r['tags'] for r in rows))
            # Verify each emitted row's tags match the exact branches reported for that row's input.
            for r in rows:
                n = r['req']['n']
                expected_branch = 'br:n_neg' if n <= 0 else ('br:n_big' if n >= 10 else 'br:n_mid')
                self.assertEqual(r['tags'], sorted(['br:root', expected_branch]), r)

            # Automatic fallback after a failed Python import (without --no-coverage or --coverage-cmd).
            out_fb = tdp / 'fallback.jsonl'
            proc_fb = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--tier', 'valid',
                 '-n', '30', '-o', str(out_fb)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_fb.returncode, 0, proc_fb.stdout + proc_fb.stderr)
            self.assertIn('no coverage', proc_fb.stderr.lower())
            self.assertIn('untagged', proc_fb.stderr.lower())
            self.assertIn('nonexistent.entry', proc_fb.stderr)
            fb_meta = json.loads(Path(f'{out_fb}.meta.json').read_text(encoding='utf-8'))
            self.assertEqual(fb_meta['coverage_mode'], 'none')
            self.assertIn('nonexistent.entry', fb_meta.get('coverage_fallback_reason', ''))

    def test_shrink_subcommand_keeps_real_join_and_fingerprint_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            old_dir = tdp / 'old_src'
            new_dir = tdp / 'new_src'
            old_dir.mkdir()
            new_dir.mkdir()
            # Two distinct bugs: empty items produces a different key on `empty_flag`, while qty==10
            # produces `step | bonus | changed | -1`. A shrinker that accepts any divergence would
            # shrink to `{"items": []}` (different key) instead of `{"items": [{"qty": 10}]}`.
            (old_dir / 'pkg.py').write_text(
                'def step(req):\n'
                '    items = req["items"]\n'
                '    has_bulk = any(it["qty"] >= 10 for it in items)\n'
                '    return {"bonus": 1 if has_bulk else 0, "empty_flag": 1 if not items else 0}\n'
                'def run(req):\n'
                '    return step(req)\n',
                encoding='utf-8',
            )
            (new_dir / 'pkg.py').write_text(
                'def step(req):\n'
                '    items = req["items"]\n'
                '    has_bulk = any(it["qty"] > 10 for it in items)\n'
                '    return {"bonus": 1 if has_bulk else 0, "empty_flag": 0}\n'
                'def run(req):\n'
                '    return step(req)\n',
                encoding='utf-8',
            )
            contract = tdp / 'checkpoints.json'
            contract.write_text(json.dumps({
                'entry': 'pkg.run',
                'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'pkg.step', 'why': 'bulk bonus and empty check'}],
            }), encoding='utf-8')
            cap_py = self.cp_dir / 'capture_py.py'
            new_cmd = (
                f'{sys.executable} {cap_py} {contract} {{inputs}} '
                f'--path {new_dir} --unverified --no-coverage -o {{out}}'
            )

            # Confirm the smaller candidate `{"items": []}` really produces a different non-None key.
            alt_row = json.dumps({'id': 'alt', 'req': {'items': []}})
            proc_alt = subprocess.run(
                [sys.executable, str(self.gen_cli), 'shrink',
                 '--input', alt_row, '--contract', str(contract),
                 '--path', str(old_dir), '--new-cmd', new_cmd,
                 '--max-evals', '20', '--json'],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_alt.returncode, 0, proc_alt.stdout + proc_alt.stderr)
            alt_key = json.loads(proc_alt.stdout)['key']
            self.assertEqual(alt_key, 'step | empty_flag | changed | -1')

            failing_row = json.dumps({
                'id': 'f0',
                'req': {
                    'label': 'long_irrelevant_label',
                    'items': [{'qty': 3}, {'qty': 10}, {'qty': 5}, {'qty': 0}],
                },
            })
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), 'shrink',
                 '--input', failing_row,
                 '--contract', str(contract),
                 '--path', str(old_dir),
                 '--new-cmd', new_cmd,
                 '--max-evals', '120', '--json'],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            res = json.loads(proc.stdout)
            self.assertEqual(res['id'], 'f0-min')
            self.assertEqual(res['key'], 'step | bonus | changed | -1')
            self.assertNotEqual(res['minimized'], {'items': []})
            self.assertEqual(res['minimized'], {'items': [{'qty': 10}]})

    def test_unknown_hint_key_exits_2_naming_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry',
                'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            samples_path = tdp / 'samples.jsonl'
            samples_path.write_text(json.dumps({'id': 's0', 'req': {'qty': 3}}) + '\n', encoding='utf-8')
            hints_path = tdp / 'hints.json'
            hints_path.write_text(json.dumps({'fields': {'qty': {'bogus_limit': 5}}}), encoding='utf-8')
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--hints', str(hints_path),
                 '--no-coverage', '-n', '10'],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn('bogus_limit', proc.stderr)
            self.assertNotIn('Traceback', proc.stderr)

    def test_id_prefix_and_dev_null_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry',
                'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            samples_path = tdp / 'samples.jsonl'
            samples_path.write_text(json.dumps({'id': 's0', 'req': {'qty': 3}}) + '\n', encoding='utf-8')
            out = tdp / 'gen.jsonl'
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--id-prefix', 'gen-',
                 '--no-coverage', '-n', '15', '-o', str(out)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            rows = [json.loads(l) for l in out.read_text(encoding='utf-8').split('\n') if l.strip()]
            self.assertEqual(rows[0]['id'], 'gen-0000')
            self.assertTrue(all(r['id'].startswith('gen-') for r in rows))

            proc_null = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--no-coverage', '-n', '10', '-o', os.devnull],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_null.returncode, 0, proc_null.stdout + proc_null.stderr)

    def test_shrink_missing_id_exits_2_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry',
                'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            inputs_path = tdp / 'inputs.jsonl'
            inputs_path.write_text(json.dumps({'id': 'g0000', 'req': {'qty': 3}}) + '\n', encoding='utf-8')
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), 'shrink',
                 '--input', str(inputs_path), '--id', 'nope',
                 '--contract', str(contract_path), '--new-cmd', 'true {contract} {inputs} {out}'],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn('nope', proc.stderr)
            self.assertNotIn('Traceback', proc.stderr)
            self.assertEqual(len(proc.stderr.strip().splitlines()), 1)

    def test_s1_valid_tier_never_emits_non_finite_floats(self) -> None:
        import math as _math
        from checkpoints.generator.generate import generate_inputs
        contract = {'entry': 'nonexistent.entry', 'input': 'req', 'checkpoints': []}
        records, _ = generate_inputs(
            contract, [{'n': 1.25}], count=3000, seed=1, tier='valid', no_coverage=True,
        )
        for rec in records:
            n = rec['req']['n']
            if isinstance(n, float):
                self.assertTrue(_math.isfinite(n), f'non-finite float in valid tier: {rec}')

    def test_s2_malformed_tier_fill_violates_inferred_shape(self) -> None:
        from checkpoints.generator.generate import generate_inputs
        from checkpoints.generator.shape import infer_shape, matches_shape
        contract = {'entry': 'nonexistent.entry', 'input': 'req', 'checkpoints': []}
        samples = [{'n': 3}]
        shape = infer_shape(samples)
        records, stats = generate_inputs(
            contract, samples, count=1000, seed=1, tier='malformed', no_coverage=True,
        )
        control_ids = set(stats.get('control_ids', []))
        self.assertTrue(control_ids, 'malformed tier must keep labeled controls')
        non_controls = [r for r in records if r['id'] not in control_ids]
        self.assertTrue(non_controls)
        matching = [r for r in non_controls if matches_shape(r['req'], shape)]
        self.assertEqual(matching, [], f'{len(matching)}/{len(non_controls)} malformed rows still matched shape')

    def test_s3_coverage_cmd_rejects_bad_exit0_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            contract_path = tdp / 'checkpoints.json'
            contract_path.write_text(json.dumps({
                'entry': 'nonexistent.entry', 'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'nonexistent.step'}],
            }), encoding='utf-8')
            samples_path = tdp / 'samples.jsonl'
            samples_path.write_text(json.dumps({'id': 's0', 'req': {'n': 3}}) + '\n', encoding='utf-8')
            cases = [
                ('nothing', 'pass'),
                ('invalid_json', 'open(sys.argv[2], "w").write("{not json")'),
                ('wrong_shape', 'open(sys.argv[2], "w").write(\'{"a": 1}\')'),
            ]
            for label, body in cases:
                script = tdp / f'cov_{label}.py'
                script.write_text(f'import sys\n{body}\n', encoding='utf-8')
                proc = subprocess.run(
                    [sys.executable, str(self.gen_cli), str(contract_path),
                     '--samples', str(samples_path), '--tier', 'valid',
                     '--coverage-cmd', f'{sys.executable} {script} {{input}} {{out}}',
                     '-n', '10'],
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 2, f'{label}: {proc.stdout}\n{proc.stderr}')
                self.assertNotIn('Traceback', proc.stderr, label)
                self.assertEqual(len(proc.stderr.strip().splitlines()), 1, f'{label}: {proc.stderr}')

            # Nonzero exit with invalid UTF-8 output must still produce err:Exit7, not abort.
            bad_utf8 = tdp / 'cov_exit7.py'
            bad_utf8.write_text(
                'import sys\nopen(sys.argv[2], "wb").write(b"\\xff\\xfe")\nsys.exit(7)\n',
                encoding='utf-8',
            )
            out_e7 = tdp / 'e7.jsonl'
            proc_e7 = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--tier', 'valid',
                 '--coverage-cmd', f'{sys.executable} {bad_utf8} {{input}} {{out}}',
                 '-n', '5', '--max-cov-evals', '5', '--max-stale', '5', '-o', str(out_e7)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_e7.returncode, 0, proc_e7.stdout + proc_e7.stderr)
            rows_e7 = [json.loads(l) for l in out_e7.read_text(encoding='utf-8').split('\n') if l.strip()]
            self.assertTrue(rows_e7 and all('err:Exit7' in r['tags'] for r in rows_e7), rows_e7)

            # 5,000-digit integer (hits Python int-digit ValueError): nonzero exit -> err:Exit9; exit 0 -> exit 2.
            big_int_nz = tdp / 'cov_bigint_nz.py'
            big_int_nz.write_text(
                'import sys\nopen(sys.argv[2], "w").write("[" + "9" * 5000 + "]")\nsys.exit(9)\n',
                encoding='utf-8',
            )
            out_e9 = tdp / 'e9.jsonl'
            proc_e9 = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--tier', 'valid',
                 '--coverage-cmd', f'{sys.executable} {big_int_nz} {{input}} {{out}}',
                 '-n', '5', '--max-cov-evals', '5', '--max-stale', '5', '-o', str(out_e9)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_e9.returncode, 0, proc_e9.stdout + proc_e9.stderr)
            rows_e9 = [json.loads(l) for l in out_e9.read_text(encoding='utf-8').split('\n') if l.strip()]
            self.assertTrue(rows_e9 and all('err:Exit9' in r['tags'] for r in rows_e9), rows_e9)

            big_int_ok = tdp / 'cov_bigint_ok.py'
            big_int_ok.write_text(
                'import sys\nopen(sys.argv[2], "w").write("[" + "9" * 5000 + "]")\n',
                encoding='utf-8',
            )
            proc_big0 = subprocess.run(
                [sys.executable, str(self.gen_cli), str(contract_path),
                 '--samples', str(samples_path), '--tier', 'valid',
                 '--coverage-cmd', f'{sys.executable} {big_int_ok} {{input}} {{out}}',
                 '-n', '5'],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_big0.returncode, 2, proc_big0.stdout + proc_big0.stderr)
            self.assertNotIn('Traceback', proc_big0.stderr)
            self.assertEqual(len(proc_big0.stderr.strip().splitlines()), 1, proc_big0.stderr)

    def test_s4_audit_handback_survives_u2028_echo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            old_dir = tdp / 'old_src'
            new_dir = tdp / 'new_src'
            old_dir.mkdir()
            new_dir.mkdir()
            code = (
                'def stage_a(req):\n'
                '    return {"echo": req["text"], "n": len(req["text"])}\n'
                'def stage_b(doc):\n'
                '    return doc["echo"] + "!"\n'
                'def run(req):\n'
                '    return stage_b(stage_a(req))\n'
            )
            (old_dir / 'echo_app.py').write_text(code, encoding='utf-8')
            (new_dir / 'echo_app.py').write_text(code, encoding='utf-8')
            contract = {
                'entry': 'echo_app.run',
                'input': 'req',
                'checkpoints': [
                    {'name': 'stage_a', 'target': 'echo_app.stage_a', 'why': 'echoes text'},
                    {'name': 'stage_b', 'target': 'echo_app.stage_b', 'why': 'formats output'},
                ],
            }
            work = tdp / 'work'
            cap_py = self.cp_dir / 'capture_py.py'
            ver_py = self.cp_dir / 'verify.py'
            join_py = self.cp_dir / 'join.py'
            audit_py = self.cp_dir / 'audit.py'
            fp_py = self.skills_dir / 'fingerprint' / 'fingerprint.py'

            def build_folder(sub: str, rows: list[dict], *, iso_from: Path | None = None) -> None:
                d = work / sub
                d.mkdir(parents=True, exist_ok=True)
                cp = d / 'checkpoints.json'
                cp.write_text(json.dumps(contract, indent=2), encoding='utf-8')
                inp = d / 'inputs.jsonl'
                inp.write_text(
                    '\n'.join(
                        json.dumps(r, ensure_ascii=False).replace('\u2028', '\\u2028')
                        for r in rows
                    ) + '\n',
                    encoding='utf-8',
                )
                for cmd in (
                    [sys.executable, str(ver_py), str(cp), str(inp), '--path', str(old_dir)],
                    [sys.executable, str(cap_py), str(cp), str(inp), '--path', str(old_dir), '-o', str(d / 'old.jsonl')],
                ):
                    p = subprocess.run(cmd, capture_output=True, text=True)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                new_cmd = [sys.executable, str(cap_py), str(cp), str(inp), '--path', str(new_dir), '--no-coverage', '-o', str(d / 'new.jsonl')]
                if iso_from is not None:
                    new_cmd.extend(['--isolated-from', str(iso_from)])
                p = subprocess.run(new_cmd, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                j_cmd = [sys.executable, str(join_py), str(d / 'old.jsonl'), str(d / 'new.jsonl'), '--contract', str(cp), '--inputs', str(inp), '-o', str(d / 'sweep.jsonl')]
                if iso_from is not None:
                    j_cmd.append('--split-stages')
                p = subprocess.run(j_cmd, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                fp = subprocess.run(
                    [sys.executable, str(fp_py), str(d / 'sweep.jsonl'), '--json', '--provenance', str(d / 'sweep.jsonl.meta.json')],
                    capture_output=True, text=True,
                )
                self.assertEqual(fp.returncode, 0, fp.stdout + fp.stderr)
                (d / 'fingerprint.json').write_text(fp.stdout, encoding='utf-8')
                (d / 'groups.json').write_text(json.dumps({'groups': [], 'warnings': []}), encoding='utf-8')

            main_rows = [
                {'id': 'r0', 'req': {'text': 'hello'}},
                {'id': 'r1', 'req': {'text': 'a\u2028b'}},
            ]
            dir_rows = [
                {'id': 'd0', 'req': {'text': 'ok'}},
                {'id': 'd1', 'req': {'text': '\u2028edge\u2028'}},
            ]
            build_folder('run', main_rows)
            build_folder('isolated', main_rows, iso_from=work / 'run' / 'old.jsonl')
            build_folder('directed', dir_rows)
            res = subprocess.run(
                [sys.executable, str(audit_py), '--handback', str(work)],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn('AUDIT PASS', res.stdout)

    def test_s5_python_tracer_distinguishes_match_arms(self) -> None:
        import importlib
        from checkpoints.generator.coverage_loop import OldTracer
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'match_mod.py').write_text(
                'def classify(x):\n'
                '    match x:\n'
                '        case "a":\n'
                '            return 1\n'
                '        case "b":\n'
                '            return 2\n'
                '        case _:\n'
                '            return 3\n',
                encoding='utf-8',
            )
            sys.path.insert(0, td)
            try:
                mod = importlib.import_module('match_mod')
                tracer = OldTracer(mod.classify, {'match_mod'})
                t_a = tracer.run_one('a')
                t_b = tracer.run_one('b')
                t_c = tracer.run_one('c')
                tags_a = {t for t in t_a.tags if t.startswith('br:classify:')}
                tags_b = {t for t in t_b.tags if t.startswith('br:classify:')}
                tags_c = {t for t in t_c.tags if t.startswith('br:classify:')}
                self.assertEqual(len(tags_a | tags_b | tags_c), 3, (tags_a, tags_b, tags_c))
                self.assertEqual(len({frozenset(tags_a), frozenset(tags_b), frozenset(tags_c)}), 3)
                cov = tracer.summarize_coverage([t_a, t_b, t_c])
                self.assertEqual((cov['branches_hit'], cov['branches_total']), (3, 3))

                # Multi-line match without a default: a, b, and fallthrough x get 3 distinct tags.
                (Path(td) / 'fallthrough_match.py').write_text(
                    'def classify_ft(x):\n'
                    '    match x:\n'
                    '        case "a":\n'
                    '            return 1\n'
                    '        case "b":\n'
                    '            return 2\n'
                    '    return 0\n',
                    encoding='utf-8',
                )
                ft_mod = importlib.import_module('fallthrough_match')
                ft_tracer = OldTracer(ft_mod.classify_ft, {'fallthrough_match'})
                ft_tags = [
                    {t for t in ft_tracer.run_one(v).tags if t.startswith('br:classify_ft:')}
                    for v in ('a', 'b', 'x')
                ]
                self.assertEqual(ft_tags, [
                    {'br:classify_ft:L2->L4'},
                    {'br:classify_ft:L2->L6'},
                    {'br:classify_ft:L2->fallthrough'},
                ])

                # Inline arms are tagged ->inline without guessing per-arm outcomes.
                (Path(td) / 'inline_match_mod.py').write_text(
                    'def classify_inline(x):\n'
                    '    match x:\n'
                    '        case "a": return 1\n'
                    '        case "b": return 2\n',
                    encoding='utf-8',
                )
                imod = importlib.import_module('inline_match_mod')
                itracer = OldTracer(imod.classify_inline, {'inline_match_mod'})
                inline_traces = []
                for v in ('a', 'b', 'z'):
                    tr_v = itracer.run_one(v)
                    inline_traces.append(tr_v)
                    tags_v = {t for t in tr_v.tags if t.startswith('br:classify_inline:')}
                    self.assertEqual(tags_v, {'br:classify_inline:L2->inline'}, (v, tags_v))
                # An all-inline match has one tagged outcome, so full exercise is 1/1, not 1/2.
                icov = itracer.summarize_coverage(inline_traces)
                self.assertEqual((icov['branches_hit'], icov['branches_total']), (1, 1), icov)
                self.assertEqual(icov['uncovered'], [], icov)

                # A single multi-line wildcard arm still has two outcomes (its body, or leaving the match
                # without it): an input that raises before any arm runs is not full branch coverage.
                (Path(td) / 'wild_match_mod.py').write_text(
                    'def kind(v):\n'
                    '    match v["kind"]:\n'
                    '        case _:\n'
                    '            return 1\n',
                    encoding='utf-8',
                )
                wmod = importlib.import_module('wild_match_mod')
                wtracer = OldTracer(wmod.kind, {'wild_match_mod'})
                wcov = wtracer.summarize_coverage([wtracer.run_one({})])
                self.assertEqual((wcov['branches_hit'], wcov['branches_total']), (1, 2), wcov)
                wcov2 = wtracer.summarize_coverage([wtracer.run_one({}), wtracer.run_one({'kind': 'x'})])
                self.assertEqual((wcov2['branches_hit'], wcov2['branches_total']), (2, 2), wcov2)

                # N2: one input calling the same matcher twice with multi-line arms a and b gets both tags.
                (Path(td) / 'multi_call_match.py').write_text(
                    'def classify(x):\n'
                    '    match x:\n'
                    '        case "a":\n'
                    '            return 1\n'
                    '        case "b":\n'
                    '            return 2\n'
                    '        case _:\n'
                    '            return 3\n'
                    'def run_pair(pair):\n'
                    '    return classify(pair[0]) + classify(pair[1])\n',
                    encoding='utf-8',
                )
                mc_mod = importlib.import_module('multi_call_match')
                mc_tracer = OldTracer(mc_mod.run_pair, {'multi_call_match'})
                mc_tags = {t for t in mc_tracer.run_one(['a', 'b']).tags if t.startswith('br:classify:')}
                self.assertEqual(mc_tags, {'br:classify:L2->L4', 'br:classify:L2->L6'}, mc_tags)

                # N3: nested match emits tags for both outer and inner matches.
                (Path(td) / 'nested_match.py').write_text(
                    'def nested(pair):\n'
                    '    match pair[0]:\n'
                    '        case "x":\n'
                    '            match pair[1]:\n'
                    '                case "y":\n'
                    '                    return 1\n'
                    '                case _:\n'
                    '                    return 2\n'
                    '        case _:\n'
                    '            return 3\n',
                    encoding='utf-8',
                )
                nm_mod = importlib.import_module('nested_match')
                nm_tracer = OldTracer(nm_mod.nested, {'nested_match'})
                nm_tags = {t for t in nm_tracer.run_one(['x', 'y']).tags if t.startswith('br:nested:')}
                self.assertEqual(nm_tags, {'br:nested:L2->L4', 'br:nested:L4->L6'}, nm_tags)
            finally:
                sys.path.remove(td)
                sys.modules.pop('match_mod', None)
                sys.modules.pop('fallthrough_match', None)
                sys.modules.pop('inline_match_mod', None)
                sys.modules.pop('wild_match_mod', None)
                sys.modules.pop('multi_call_match', None)
                sys.modules.pop('nested_match', None)

    def test_s6_python_tracer_err_tag_uses_raise_site_through_finally(self) -> None:
        import importlib
        from checkpoints.generator.coverage_loop import OldTracer
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'finally_mod.py').write_text(
                'def run(x):\n'
                '    cleaned = False\n'
                '    try:\n'
                '        raise ValueError("handled")\n'
                '    except ValueError:\n'
                '        pass\n'
                '    try:\n'
                '        if x < 0:\n'
                '            raise ValueError("neg")\n'
                '        return x\n'
                '    finally:\n'
                '        cleaned = True\n',
                encoding='utf-8',
            )
            sys.path.insert(0, td)
            try:
                mod = importlib.import_module('finally_mod')
                tracer = OldTracer(mod.run, {'finally_mod'})
                tr = tracer.run_one(-1)
                self.assertIn('err:ValueError@run:L9', tr.tags, tr.tags)
                self.assertNotIn('err:ValueError@run:L4', tr.tags, tr.tags)
                self.assertNotIn('err:ValueError@run:L12', tr.tags, tr.tags)
            finally:
                sys.path.remove(td)
                sys.modules.pop('finally_mod', None)

    def test_s7_shrink_deletes_interior_char_beyond_32_chars(self) -> None:
        from checkpoints.generator.shrink import shrink_input
        prefix = 'a' * 18
        suffix = 'b' * 17
        failing = prefix + 'X' + suffix  # length 36, 'X' is irrelevant

        def oracle(s: object) -> str | None:
            if isinstance(s, str) and s.startswith(prefix) and s.endswith(suffix):
                return 'k'
            return None

        res = shrink_input(failing, 'k', oracle, max_evals=150)
        self.assertEqual(res.minimized, prefix + suffix)

    def test_s8_shrink_persistent_worker_drains_large_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            old_dir = tdp / 'old_src'
            old_dir.mkdir()
            (old_dir / 'pkg.py').write_text(
                'def step(req):\n'
                '    return {"ok": 1 if req["n"] >= 10 else 0}\n'
                'def run(req):\n'
                '    return step(req)\n',
                encoding='utf-8',
            )
            contract = tdp / 'checkpoints.json'
            contract.write_text(json.dumps({
                'entry': 'pkg.run', 'input': 'req',
                'checkpoints': [{'name': 'step', 'target': 'pkg.step', 'why': 'threshold'}],
            }), encoding='utf-8')
            worker = tdp / 'noisy_worker.py'
            worker.write_text(
                'import json, sys\n'
                'for line in sys.stdin:\n'
                '    row = json.loads(line)\n'
                '    sys.stderr.buffer.write(b"\\xff\\xfe\\x80" + b"E" * 131072 + b"\\n")\n'
                '    sys.stderr.buffer.flush()\n'
                '    try:\n'
                '        n = row["req"]["n"]\n'
                '        cp = {"name": "step", "value": {"ok": 1 if n > 10 else 0}, "error": None}\n'
                '    except Exception as exc:\n'
                '        cp = {"name": "step", "value": None, "error": f"{type(exc).__name__}: {exc}"}\n'
                '    out = {"id": row["id"], "checkpoints": [cp]}\n'
                '    sys.stdout.write(json.dumps(out) + "\\n")\n'
                '    sys.stdout.flush()\n',
                encoding='utf-8',
            )
            failing_row = json.dumps({'id': 'w0', 'req': {'n': 10, 'extra': 'unused'}})
            proc = subprocess.run(
                [sys.executable, str(self.gen_cli), 'shrink',
                 '--input', failing_row, '--contract', str(contract),
                 '--path', str(old_dir),
                 '--new-worker', f'{sys.executable} {worker}',
                 '--max-evals', '30', '--json'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            res = json.loads(proc.stdout)
            self.assertEqual(res['minimized'], {'n': 10})

    def test_s9_generate_edge_mutations_has_no_include_wrong_types_arg(self) -> None:
        import inspect
        from checkpoints.generator.mutate import generate_edge_mutations
        self.assertNotIn('include_wrong_types', inspect.signature(generate_edge_mutations).parameters)

    def test_n1_shrink_string_candidates_are_lazy(self) -> None:
        import inspect
        from checkpoints.generator import shrink as shrink_mod
        s = 'a' * 8000
        self.assertTrue(inspect.isgenerator(shrink_mod._string_shrink_candidates(s)))
        pulled = 0
        orig_gen = shrink_mod._string_shrink_candidates

        def counting_gen(val: str):
            nonlocal pulled
            for cand in orig_gen(val):
                pulled += 1
                yield cand

        oracle_calls = 0

        def oracle(_val: object) -> str | None:
            nonlocal oracle_calls
            oracle_calls += 1
            return None

        shrink_mod._string_shrink_candidates = counting_gen
        try:
            shrink_mod.shrink_input(s, 'k', oracle, max_evals=1)
        finally:
            shrink_mod._string_shrink_candidates = orig_gen
        self.assertEqual(oracle_calls, 1)
        self.assertLessEqual(pulled, 2)

        # With max_evals=6, budget must stop before advancing the iterator past the 6th eval.
        pulled = 0
        oracle_calls = 0
        shrink_mod._string_shrink_candidates = counting_gen
        try:
            shrink_mod.shrink_input('a' * 8000 + 'b', 'k', oracle, max_evals=6)
        finally:
            shrink_mod._string_shrink_candidates = orig_gen
        self.assertEqual(oracle_calls, 6)
        self.assertLessEqual(pulled, 6)

    def test_generate_cli_direct_invocation_and_package_import(self) -> None:
        # Both direct script invocation (no PYTHONPATH) and package import must work without E402 hacks.
        env_clean = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
        proc_cli = subprocess.run(
            [sys.executable, str(self.gen_cli), '--help'],
            capture_output=True, text=True, env=env_clean,
        )
        self.assertEqual(proc_cli.returncode, 0, proc_cli.stdout + proc_cli.stderr)
        self.assertIn('--tier', proc_cli.stdout)

        env_pkg = dict(env_clean, PYTHONPATH=str(self.skills_dir))
        proc_imp = subprocess.run(
            [sys.executable, '-c',
             'import checkpoints.generator.generate as g; '
             'import checkpoints.generator.coverage_loop as c; '
             'print(g.generate_inputs.__name__, c.OldTracer.__name__)'],
            capture_output=True, text=True, env=env_pkg,
        )
        self.assertEqual(proc_imp.returncode, 0, proc_imp.stdout + proc_imp.stderr)
        self.assertIn('generate_inputs OldTracer', proc_imp.stdout)

    def test_generator_selftest_passes_on_seeds(self) -> None:
        for seed in ('1', '2', '3'):
            proc = subprocess.run(
                [sys.executable, str(self.gen_selftest), seed],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class AnswerKeyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def run_kt(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(ANSWER_KEY), *args],
            cwd=self.root, capture_output=True, text=True,
        )

    def write_json(self, name: str, data: object) -> Path:
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2) + '\n')
        return p

    def test_validate_rejects_digits_in_label_and_missing_rules_and_null_cases(self) -> None:
        bad = self.write_json('bad.json', {'cases': [
            {'layer': 'model', 'rule': 'R1', 'label': 'case 1', 'input': {'x': 1}, 'expected': 2},
        ]})
        proc = self.run_kt('validate', '--key', str(bad), '--require-rules', 'R1,R2', '--json')
        self.assertEqual(proc.returncode, 1)
        out = json.loads(proc.stdout)
        self.assertFalse(out['ok'])
        self.assertTrue(any('digits' in e for e in out['errors']))
        self.assertTrue(any('R2' in e for e in out['errors']))

        null_cases = self.write_json('null.json', {'cases': None})
        proc2 = self.run_kt('validate', '--key', str(null_cases), '--json')
        self.assertEqual(proc2.returncode, 1)
        out2 = json.loads(proc2.stdout)
        self.assertEqual(out2['cases'], 0)
        self.assertFalse(out2['ok'])

    def test_reconcile_rejects_same_family_zero_overlap_and_locks_on_agreement(self) -> None:
        ka = self.write_json('a.json', {'cases': [
            {'layer': 'model', 'rule': 'R1', 'label': 'ok', 'input': {'x': 1}, 'expected': 'OK'},
            {'layer': 'model', 'rule': 'R1', 'label': 'bad', 'input': {'x': -1}, 'expected': {'error': 'E_NEG'}},
        ]})
        kb = self.write_json('b.json', {'cases': [
            {'layer': 'model', 'rule': 'R1', 'label': 'ok', 'input': {'x': 1}, 'expected': 'OK'},
            {'layer': 'logic', 'rule': 'R2', 'label': 'sum', 'input': {'x': 2}, 'expected': 4},
        ]})
        k_disjoint = self.write_json('disjoint.json', {'cases': [
            {'layer': 'logic', 'rule': 'R2', 'label': 'other', 'input': {'x': 99}, 'expected': 99},
        ]})
        vault = self.root / 'vault/locked.json'
        # Same family rejected
        same = self.run_kt('reconcile', '--key-a', str(ka), '--model-a', 'claude-opus-5-5',
                           '--key-b', str(kb), '--model-b', 'claude-sonnet-5-5', '--out', str(vault))
        self.assertEqual(same.returncode, 2)
        self.assertFalse(vault.exists())

        # Zero overlapping inputs rejected by default
        zero = self.run_kt('reconcile', '--key-a', str(ka), '--model-a', 'claude-opus-5-5',
                           '--key-b', str(k_disjoint), '--model-b', 'gpt-6.2-sol', '--out', str(vault))
        self.assertEqual(zero.returncode, 1)
        self.assertFalse(vault.exists())

        # Different families agree -> locked automatically (exit 0)
        ok = self.run_kt('reconcile', '--key-a', str(ka), '--model-a', 'claude-opus-5-5',
                         '--key-b', str(kb), '--model-b', 'gpt-6.2-sol', '--out', str(vault), '--json')
        self.assertEqual(ok.returncode, 0, ok.stderr)
        summary = json.loads(ok.stdout)
        self.assertEqual(summary['status'], 'LOCKED')
        self.assertEqual(summary['cases'], 3)
        self.assertEqual(summary['agreed_overlap'], 1)
        self.assertEqual(len(summary['key_sha256']), 64)
        self.assertEqual(len(summary['cases_sha256']), 64)
        locked = json.loads(vault.read_text())
        self.assertEqual(len(locked['canary']), 32)

    def test_reconcile_surfaces_disagreements_and_binds_resolutions_to_values(self) -> None:
        ka = self.write_json('a.json', {'cases': [
            {'layer': 'model', 'rule': 'R1', 'label': 'same', 'input': {'x': 1}, 'expected': 10},
            {'layer': 'model', 'rule': 'R1', 'label': 'diff', 'input': {'x': 2}, 'expected': 20},
        ]})
        kb = self.write_json('b.json', {'cases': [
            {'layer': 'model', 'rule': 'R1', 'label': 'same', 'input': {'x': 1}, 'expected': 10},
            {'layer': 'model', 'rule': 'R2', 'label': 'diff', 'input': {'x': 2}, 'expected': 25},
        ]})
        vault = self.root / 'vault/locked.json'
        dis_out = self.root / 'vault/disagreements.json'
        # Conflict caught even when writers used different rule IDs (R1 vs R2) on the same (layer, input)
        proc = self.run_kt('reconcile', '--key-a', str(ka), '--model-a', 'claude-opus-5-5',
                           '--key-b', str(kb), '--model-b', 'gpt-6.2-sol', '--out', str(vault),
                           '--disagreements-out', str(dis_out), '--json')
        self.assertEqual(proc.returncode, 3)
        self.assertFalse(vault.exists())
        rep = json.loads(dis_out.read_text())
        self.assertEqual(len(rep['disagreements']), 1)
        did = rep['disagreements'][0]['id']
        res_file = self.write_json('resolutions.json', {did: 'B'})

        # Mutating B's expected value invalidates the prior disagreement ID (owner never approved 99)
        kb_mut = self.write_json('b_mut.json', {'cases': [
            {'layer': 'model', 'rule': 'R1', 'label': 'same', 'input': {'x': 1}, 'expected': 10},
            {'layer': 'model', 'rule': 'R2', 'label': 'diff', 'input': {'x': 2}, 'expected': 99},
        ]})
        proc_mut = self.run_kt('reconcile', '--key-a', str(ka), '--model-a', 'claude-opus-5-5',
                               '--key-b', str(kb_mut), '--model-b', 'gpt-6.2-sol', '--out', str(vault),
                               '--resolutions', str(res_file), '--json')
        self.assertEqual(proc_mut.returncode, 3)
        self.assertFalse(vault.exists())

        # Original B with matching resolution locks cleanly
        proc2 = self.run_kt('reconcile', '--key-a', str(ka), '--model-a', 'claude-opus-5-5',
                            '--key-b', str(kb), '--model-b', 'gpt-6.2-sol', '--out', str(vault),
                            '--resolutions', str(res_file), '--json')
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        locked = json.loads(vault.read_text())
        by_x = {c['input']['x']: c['expected'] for c in locked['cases']}
        self.assertEqual(by_x, {1: 10, 2: 25})
        self.assertEqual(locked['resolved_disagreements'], 1)

        # Resolution that drops a required rule (R2) must reach merged validation and fail
        ka2 = self.write_json('a2.json', {'cases': [
            {'layer': 'model', 'rule': 'R1', 'label': 'x', 'input': {'x': 1}, 'expected': 10},
            {'layer': 'model', 'rule': 'R2', 'label': 'y', 'input': {'x': 2}, 'expected': 20},
        ]})
        kb2 = self.write_json('b2.json', {'cases': [
            {'layer': 'model', 'rule': 'R2', 'label': 'x', 'input': {'x': 1}, 'expected': 10},
            {'layer': 'model', 'rule': 'R1', 'label': 'y', 'input': {'x': 2}, 'expected': 20},
        ]})
        dis2 = self.root / 'vault/dis2.json'
        p_d2 = self.run_kt('reconcile', '--key-a', str(ka2), '--model-a', 'claude-opus-5-5',
                           '--key-b', str(kb2), '--model-b', 'gpt-6.2-sol', '--out', str(self.root / 'vault/drop.json'),
                           '--require-rules', 'R1,R2', '--disagreements-out', str(dis2), '--json')
        self.assertEqual(p_d2.returncode, 3)
        d_rows = {d['input']['x']: d['id'] for d in json.loads(dis2.read_text())['disagreements']}
        # Pick A (R1) for x=1 and B (R1) for x=2 -> merged key loses R2
        res_drop_r2 = self.write_json('res_drop_r2.json', {d_rows[1]: 'A', d_rows[2]: 'B'})
        proc_drop = self.run_kt('reconcile', '--key-a', str(ka2), '--model-a', 'claude-opus-5-5',
                                '--key-b', str(kb2), '--model-b', 'gpt-6.2-sol', '--out', str(self.root / 'vault/drop.json'),
                                '--require-rules', 'R1,R2', '--resolutions', str(res_drop_r2))
        self.assertEqual(proc_drop.returncode, 1)
        self.assertIn('ERROR merged: missing required rule: R2', proc_drop.stderr)

    def test_grade_strict_types_f1_redraw_and_timeout_canary(self) -> None:
        vault = self.write_json('vault/k.json', {
            'canary': 'deadbeefcafebabe0123456789abcdef',
            'cases': [
                {'layer': 'logic', 'rule': 'R1', 'label': 'a', 'input': {'x': 2}, 'expected': True},
                {'layer': 'logic', 'rule': 'R2', 'label': 'b', 'input': {'x': 3}, 'expected': None},
            ],
        })
        runner = self.root / 'runner.py'
        runner.write_text(textwrap.dedent('''\
            import json, sys, time
            req = json.loads(sys.stdin.read())
            mode = sys.argv[1]
            if mode == 'leak_timeout':
                print('deadbeefcafebabe0123456789abcdef', flush=True)
                time.sleep(5)
                sys.exit(0)
            out = []
            for c in req['cases']:
                x = c['input']['x']
                if mode == 'loose_type':
                    out.append({'ok': True, 'value': 1} if x == 2 else {'ok': 'false'})
                elif mode == 'bad':
                    out.append({'ok': True, 'value': True} if x == 2 else {'ok': True, 'value': 999})
                else:
                    out.append({'ok': True, 'value': True} if x % 2 == 0 else {'ok': True, 'value': None})
            print(json.dumps({'status': 'ok', 'results': out}))
        '''))
        fb = self.root / 'FEEDBACK.md'
        rec = self.root / 'receipt.json'

        # Malformed runner responses (ok: "false", missing value, 1 != true) must FAIL
        p_loose = self.run_kt('grade', '--key', str(vault), '--runner', f'{sys.executable} {runner} loose_type',
                              '--attempt', '1', '--receipt-out', str(rec), '--json')
        self.assertEqual(p_loose.returncode, 1)
        self.assertEqual(json.loads(rec.read_text())['passed_count'], 0)

        # Failing run writes rule-id-only feedback
        p_fail = self.run_kt('grade', '--key', str(vault), '--runner', f'{sys.executable} {runner} bad',
                             '--attempt', '1', '--feedback-out', str(fb), '--receipt-out', str(rec), '--json')
        self.assertEqual(p_fail.returncode, 1)
        fb_txt = fb.read_text()
        self.assertIn('R2', fb_txt)
        self.assertNotIn('R1', fb_txt)
        self.assertNotIn('999', fb_txt)
        self.assertNotIn('deadbeef', fb_txt)

        # Passing run
        p_ok = self.run_kt('grade', '--key', str(vault), '--runner', f'{sys.executable} {runner} good',
                           '--attempt', '2', '--feedback-out', str(fb), '--receipt-out', str(rec), '--json')
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
        self.assertTrue(json.loads(rec.read_text())['accepted'])

        # Incomplete redraw dropping R2 must exit 2
        redraw_bad = self.root / 'redraw_bad.py'
        redraw_bad.write_text(textwrap.dedent('''\
            import json
            print(json.dumps({'cases': [
                {'layer': 'logic', 'rule': 'R1', 'label': 'dyn', 'input': {'x': 4}, 'expected': True}
            ]}))
        '''))
        p_rbad = self.run_kt('grade', '--key', str(vault), '--runner', f'{sys.executable} {runner} good',
                             '--redraw-cmd', f'{sys.executable} {redraw_bad}', '--attempt', '3')
        self.assertEqual(p_rbad.returncode, 2)

        # Complete redraw covering both R1 and R2 passes
        redraw_ok = self.root / 'redraw_ok.py'
        redraw_ok.write_text(textwrap.dedent('''\
            import json
            print(json.dumps({'cases': [
                {'layer': 'logic', 'rule': 'R1', 'label': 'dyn', 'input': {'x': 4}, 'expected': True},
                {'layer': 'logic', 'rule': 'R2', 'label': 'dyn', 'input': {'x': 5}, 'expected': None},
            ]}))
        '''))
        p_rok = self.run_kt('grade', '--key', str(vault), '--runner', f'{sys.executable} {runner} good',
                            '--redraw-cmd', f'{sys.executable} {redraw_ok}', '--attempt', '4',
                            '--receipt-out', str(rec), '--json')
        self.assertEqual(p_rok.returncode, 0, p_rok.stderr)
        self.assertTrue(json.loads(rec.read_text())['redrawn'])

        # Canary flushed before timeout is still caught as canary_leak
        p_leak = self.run_kt('grade', '--key', str(vault), '--runner', f'{sys.executable} {runner} leak_timeout',
                             '--attempt', '5', '--timeout', '1', '--receipt-out', str(rec), '--json')
        self.assertEqual(p_leak.returncode, 1)
        r_leak = json.loads(rec.read_text())
        self.assertTrue(r_leak['canary_leaked'])
        self.assertEqual(r_leak['status'], 'canary_leak')

    def test_lock_and_check_layers_requires_verified_amended_key_and_receipt(self) -> None:
        f = self.root / 'model.py'
        f.write_text('x = 1\n')
        runner = self.root / 'r.py'
        runner.write_text('import json, sys; req=json.loads(sys.stdin.read()); print(json.dumps({"status":"ok","results":[{"ok":True,"value":c["input"]["x"]} for c in req["cases"]]}))\n')
        k1 = self.write_json('vault/k1.json', {'canary': '0'*32, 'cases': [
            {'layer': 'model', 'rule': 'R1', 'label': 'a', 'input': {'x': 1}, 'expected': 1}
        ]})
        rec1 = self.root / 'vault/rec1.json'
        self.assertEqual(self.run_kt('grade', '--key', str(k1), '--runner', f'{sys.executable} {runner}',
                                     '--files', str(f), '--receipt-out', str(rec1)).returncode, 0)
        manifest = self.root / 'vault/layers.json'
        self.assertEqual(self.run_kt('lock-layer', '--manifest', str(manifest), '--layer', 'model',
                                     '--key', str(k1), '--receipt', str(rec1), '--files', str(f)).returncode, 0)
        self.assertEqual(self.run_kt('check-layers', '--manifest', str(manifest)).returncode, 0)

        # Undeclared edit fails
        f.write_text('x = 2\n')
        self.assertEqual(self.run_kt('check-layers', '--manifest', str(manifest)).returncode, 1)

        # Unrelated logic-only key cannot authorize amending model layer
        k_logic = self.write_json('vault/k_logic.json', {'canary': '2'*32, 'cases': [
            {'layer': 'logic', 'rule': 'R2', 'label': 'a', 'input': {'x': 2}, 'expected': 2}
        ]})
        rec_logic = self.root / 'vault/rec_logic.json'
        self.assertEqual(self.run_kt('grade', '--key', str(k_logic), '--runner', f'{sys.executable} {runner}',
                                     '--files', str(f), '--receipt-out', str(rec_logic)).returncode, 0)
        self.assertEqual(
            self.run_kt('check-layers', '--manifest', str(manifest), '--amend', 'model',
                        '--amended-key', str(k_logic), '--amended-receipt', str(rec_logic)).returncode,
            1,
        )

        # Tampered stored cases_sha256 with CHANGED model cases must fail with digest-mismatch diagnostic
        k1_fake = self.write_json('vault/k1_fake.json', {'canary': 'f'*32, 'cases_sha256': 'a'*64, 'cases': [
            {'layer': 'model', 'rule': 'R1', 'label': 'a', 'input': {'x': 1}, 'expected': 1},
            {'layer': 'model', 'rule': 'R1', 'label': 'b', 'input': {'x': 2}, 'expected': 2},
        ]})
        rec1_fake = self.root / 'vault/rec1_fake.json'
        self.assertEqual(self.run_kt('grade', '--key', str(k1_fake), '--runner', f'{sys.executable} {runner}',
                                     '--files', str(f), '--receipt-out', str(rec1_fake)).returncode, 0)
        p_fake = self.run_kt('check-layers', '--manifest', str(manifest), '--amend', 'model',
                             '--amended-key', str(k1_fake), '--amended-receipt', str(rec1_fake))
        self.assertEqual(p_fake.returncode, 1)
        self.assertIn('does not match recomputed cases digest', p_fake.stderr)

        # lock-layer --amend cannot silently drop a previously locked file
        f2 = self.root / 'model_extra.py'
        f2.write_text('y = 1\n')
        m2 = self.root / 'vault/layers2.json'
        rec_pair = self.root / 'vault/rec_pair.json'
        self.assertEqual(self.run_kt('grade', '--key', str(k1), '--runner', f'{sys.executable} {runner}',
                                     '--files', str(f), str(f2), '--receipt-out', str(rec_pair)).returncode, 0)
        self.assertEqual(self.run_kt('lock-layer', '--manifest', str(m2), '--layer', 'model',
                                     '--key', str(k1), '--receipt', str(rec_pair), '--files', str(f), str(f2)).returncode, 0)
        k2 = self.write_json('vault/k2.json', {'canary': '1'*32, 'cases': [
            {'layer': 'model', 'rule': 'R1', 'label': 'a', 'input': {'x': 1}, 'expected': 1},
            {'layer': 'model', 'rule': 'R1', 'label': 'b', 'input': {'x': 2}, 'expected': 2},
        ]})
        rec2 = self.root / 'vault/rec2.json'
        self.assertEqual(self.run_kt('grade', '--key', str(k2), '--runner', f'{sys.executable} {runner}',
                                     '--files', str(f), '--receipt-out', str(rec2)).returncode, 0)
        p_drop_file = self.run_kt('lock-layer', '--amend', '--manifest', str(m2), '--layer', 'model',
                                  '--key', str(k2), '--receipt', str(rec2), '--files', str(f))
        self.assertEqual(p_drop_file.returncode, 1)
        self.assertIn('cannot drop previously locked file', p_drop_file.stderr)
        self.assertEqual(
            self.run_kt('check-layers', '--manifest', str(manifest), '--amend', 'model',
                        '--amended-key', str(k2), '--amended-receipt', str(rec2)).returncode,
            0,
        )
        # Editing model.py AFTER grading invalidates rec2 for both check-layers and lock-layer
        f.write_text('x = 999\n')
        self.assertEqual(
            self.run_kt('check-layers', '--manifest', str(manifest), '--amend', 'model',
                        '--amended-key', str(k2), '--amended-receipt', str(rec2)).returncode,
            1,
        )
        self.assertEqual(
            self.run_kt('lock-layer', '--amend', '--manifest', str(manifest), '--layer', 'model',
                        '--key', str(k2), '--receipt', str(rec2), '--files', str(f)).returncode,
            1,
        )
        # Restore graded content and lock cleanly
        f.write_text('x = 2\n')
        self.assertEqual(
            self.run_kt('lock-layer', '--amend', '--manifest', str(manifest), '--layer', 'model',
                        '--key', str(k2), '--receipt', str(rec2), '--files', str(f)).returncode,
            0,
        )
        self.assertEqual(self.run_kt('check-layers', '--manifest', str(manifest)).returncode, 0)

    def test_overlap_detects_short_copies_renamed_and_whole_identifier_forbidden_names(self) -> None:
        orig = self.root / 'orig.py'
        orig.write_text(textwrap.dedent('''\
            def parse_row(items, gate):
                total = 0
                for idx, val in enumerate(items):
                    if val > gate:
                        total += (val * 3) // 2
                    else:
                        total += val
                return total
        '''))
        # Whole-identifier match: parse_rows does NOT trigger forbidden name parse_row
        clean = self.root / 'clean.md'
        clean.write_text('parse_rows sums each item; values above the gate are scaled by three halves.\n')
        self.assertEqual(self.run_kt('overlap', '--notes', str(clean), '--original', str(orig),
                                     '--forbidden-names', 'parse_row').returncode, 0)

        # Short exact limit (5 tokens) and short normalized limit (5 tokens) both work
        short_copy = self.root / 'short.md'
        short_copy.write_text('Computes `total += (val * 3)` directly.\n')
        self.assertEqual(self.run_kt('overlap', '--notes', str(short_copy), '--original', str(orig),
                                     '--exact-limit', '5').returncode, 1)
        short_norm = self.root / 'short_norm.md'
        short_norm.write_text('`acc += (v * 9)`\n')
        self.assertEqual(self.run_kt('overlap', '--notes', str(short_norm), '--original', str(orig),
                                     '--norm-limit', '5').returncode, 1)

        renamed = self.root / 'renamed.md'
        renamed.write_text(textwrap.dedent('''\
            ```python
            def renamed_fn(xs, lim):
                acc = 0
                for i, v in enumerate(xs):
                    if v > lim:
                        acc += (v * 3) // 2
                    else:
                        acc += v
                return acc
            ```
        '''))
        self.assertEqual(self.run_kt('overlap', '--notes', str(renamed), '--original', str(orig)).returncode, 1)

        forbid = self.root / 'forbid.md'
        forbid.write_text('Calls parse_row internally.\n')
        self.assertEqual(self.run_kt('overlap', '--notes', str(forbid), '--original', str(orig),
                                     '--forbidden-names', 'parse_row').returncode, 1)


if __name__ == '__main__':
    unittest.main()
