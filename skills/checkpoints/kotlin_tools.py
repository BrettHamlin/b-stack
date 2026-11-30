#!/usr/bin/env python3
"""Pinned Kotlin compiler (kotlinc) and JaCoCo tools for the checkpoints skill.

Downloads pinned archives into `<cache_dir>/tools/` (configured by `$BSTACK_CACHE_DIR` or
`cache_dir` in `~/.config/b-stack/config.toml`) and verifies every archive by SHA-256.
If no cache folder is configured or the configured folder is unavailable, stops with an error
rather than writing tools into the checkout or installing globally.

Usage:
  python3 kotlin_tools.py jdk       print path to the pinned JDK home
  python3 kotlin_tools.py java      print path to the pinned java binary
  python3 kotlin_tools.py kotlinc   print path to the pinned kotlinc launcher
  python3 kotlin_tools.py jacoco    print path to the pinned JaCoCo lib folder (jacocoagent.jar, jacococli.jar)
"""
from __future__ import annotations

import fcntl
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.request

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent

KOTLIN_VERSION = '2.4.21'
KOTLIN_URL = f'https://github.com/JetBrains/kotlin/releases/download/v{KOTLIN_VERSION}/kotlin-compiler-{KOTLIN_VERSION}.zip'
KOTLIN_SHA256 = '7cc140e76daf416a0424a5557f99afd7ca89ebd463ea1101261e3e01c33e75cd'

JACOCO_VERSION = '0.8.16'
JACOCO_URL = f'https://github.com/jacoco/jacoco/releases/download/v{JACOCO_VERSION}/jacoco-{JACOCO_VERSION}.zip'
JACOCO_SHA256 = 'a7b90535b30a7159dab62d8db0b276ed1f7bc73b7c2354d314503cd34b9c00ba'


def _cache_root() -> Path:
    paths_dir = REPO_ROOT / 'starters/ios/template/scripts'
    if paths_dir.is_dir():
        sys.path.insert(0, str(paths_dir))
        try:
            import paths as bstack_paths
            root = bstack_paths.cache_root()
        finally:
            sys.path.remove(str(paths_dir))
        if root is not None:
            return root
    sys.exit(
        'No b-stack cache folder is configured (set $BSTACK_CACHE_DIR or cache_dir in '
        '~/.config/b-stack/config.toml). Refusing to download Kotlin tools into the checkout.'
    )


def tools_dir() -> Path:
    return _cache_root() / 'tools'


def jdk_home() -> Path:
    cache = _cache_root()
    tools_py = REPO_ROOT / 'starters/android/template/scripts/tools.py'
    env = {k: v for k, v in os.environ.items() if k != 'BSTACK_TOOLS_DIR'}
    env['BSTACK_CACHE_DIR'] = str(cache)
    proc = subprocess.run([sys.executable, str(tools_py), 'jdk'], env=env, capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f'pinned JDK unavailable: {proc.stderr.strip()[-400:]}')
    return Path(proc.stdout.strip().splitlines()[-1])


def java_bin() -> Path:
    return jdk_home() / 'bin' / 'java'


def _fetch_zip_tool(name: str, version: str, url: str, sha256: str, subdir: str) -> Path:
    folder = tools_dir() / f'{name}-{version}'
    home = folder / subdir if subdir else folder
    if (folder / '.complete').is_file():
        return home
    folder.parent.mkdir(parents=True, exist_ok=True)
    with (folder.parent / f'{name}.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (folder / '.complete').is_file():
            return home
        staging = Path(tempfile.mkdtemp(dir=folder.parent, prefix=f'.{name}-'))
        try:
            archive = staging / url.rsplit('/', 1)[-1]
            with urllib.request.urlopen(url) as response, archive.open('wb') as out:
                shutil.copyfileobj(response, out)
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            if digest != sha256:
                raise RuntimeError(
                    f'{name}: checksum mismatch (expected {sha256}, got {digest}). Refusing to use it.'
                )
            unpacked = staging / 'tool'
            unzip = (
                ['ditto', '-x', '-k', str(archive), str(unpacked)]
                if platform.system() == 'Darwin'
                else ['unzip', '-q', str(archive), '-d', str(unpacked)]
            )
            subprocess.run(unzip, check=True)
            (unpacked / '.complete').write_text(digest, encoding='utf-8')
            if folder.exists():
                shutil.rmtree(folder)
            unpacked.rename(folder)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return home


def kotlinc_home() -> Path:
    """Path to the unpacked kotlinc folder, downloading and SHA-256-verifying it if needed."""
    return _fetch_zip_tool('kotlinc', KOTLIN_VERSION, KOTLIN_URL, KOTLIN_SHA256, 'kotlinc')


def kotlinc_bin() -> Path:
    return kotlinc_home() / 'bin' / 'kotlinc'


def jacoco_lib() -> Path:
    """Path to the unpacked JaCoCo lib folder (jacocoagent.jar, jacococli.jar)."""
    return _fetch_zip_tool('jacoco', JACOCO_VERSION, JACOCO_URL, JACOCO_SHA256, 'lib')


def kotlin_env() -> dict[str, str]:
    jdk = jdk_home()
    env = {k: v for k, v in os.environ.items() if not k.startswith(('JAVA_', 'KOTLIN_'))}
    env['JAVA_HOME'] = str(jdk)
    env['PATH'] = os.pathsep.join([str(jdk / 'bin'), env.get('PATH', '')])
    return env


def compile_kotlin(sources: list[Path], out_jar: Path) -> Path:
    """Compile Kotlin source files into a runnable fat jar using the pinned kotlinc and JDK.
    Rebuilds automatically if any source file is newer than an existing `out_jar`."""
    out_jar.parent.mkdir(parents=True, exist_ok=True)
    if out_jar.is_file():
        jar_mtime = out_jar.stat().st_mtime
        if all(s.stat().st_mtime <= jar_mtime for s in sources):
            return out_jar
    tmp_jar = out_jar.with_name(f'.{out_jar.name}.{os.getpid()}.tmp.jar')
    try:
        proc = subprocess.run(
            [str(kotlinc_bin()), *(str(s) for s in sources), '-include-runtime', '-d', str(tmp_jar)],
            env=kotlin_env(),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f'kotlinc failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}')
        tmp_jar.replace(out_jar)
    finally:
        if tmp_jar.exists():
            tmp_jar.unlink(missing_ok=True)
    return out_jar


if __name__ == '__main__':
    commands = {
        'jdk': jdk_home,
        'java': java_bin,
        'kotlinc': kotlinc_bin,
        'jacoco': jacoco_lib,
    }
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    print(commands[sys.argv[1]]())
