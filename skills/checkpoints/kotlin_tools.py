#!/usr/bin/env python3
"""Pinned Kotlin compiler (kotlinc) for the checkpoints skill, downloaded into the b-stack cache folder
and verified by SHA-256. Never installs globally or builds on the internal drive.

Usage:
  python3 kotlin_tools.py kotlinc   print path to the pinned kotlinc launcher
  python3 kotlin_tools.py java      print path to the pinned java binary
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


def _cache_root() -> Path | None:
    paths_dir = REPO_ROOT / 'starters/ios/template/scripts'
    if paths_dir.is_dir():
        sys.path.insert(0, str(paths_dir))
        try:
            import paths as bstack_paths
            return bstack_paths.cache_root()
        finally:
            sys.path.remove(str(paths_dir))
    return None


def tools_dir() -> Path:
    if os.environ.get('BSTACK_TOOLS_DIR'):
        return Path(os.environ['BSTACK_TOOLS_DIR'])
    cache = _cache_root()
    return cache / 'tools' if cache else REPO_ROOT / '.tools'


def jdk_home() -> Path:
    tools_py = REPO_ROOT / 'starters/android/template/scripts/tools.py'
    proc = subprocess.run([sys.executable, str(tools_py), 'jdk'], capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f'pinned JDK unavailable: {proc.stderr.strip()[-400:]}')
    return Path(proc.stdout.strip().splitlines()[-1])


def java_bin() -> Path:
    return jdk_home() / 'bin' / 'java'


def kotlinc_home() -> Path:
    """Path to the unpacked kotlinc folder, downloading and SHA-256-verifying it if needed."""
    folder = tools_dir() / f'kotlinc-{KOTLIN_VERSION}'
    home = folder / 'kotlinc'
    if (folder / '.complete').is_file():
        return home
    folder.parent.mkdir(parents=True, exist_ok=True)
    with (folder.parent / 'kotlinc.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (folder / '.complete').is_file():
            return home
        staging = Path(tempfile.mkdtemp(dir=folder.parent, prefix='.kotlinc-'))
        try:
            archive = staging / f'kotlin-compiler-{KOTLIN_VERSION}.zip'
            with urllib.request.urlopen(KOTLIN_URL) as response, archive.open('wb') as out:
                shutil.copyfileobj(response, out)
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            if digest != KOTLIN_SHA256:
                raise RuntimeError(
                    f'kotlinc: checksum mismatch (expected {KOTLIN_SHA256}, got {digest}). Refusing to use it.'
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


def kotlinc_bin() -> Path:
    return kotlinc_home() / 'bin' / 'kotlinc'


def kotlin_env() -> dict[str, str]:
    jdk = jdk_home()
    env = {k: v for k, v in os.environ.items() if not k.startswith(('JAVA_', 'KOTLIN_'))}
    env['JAVA_HOME'] = str(jdk)
    env['PATH'] = os.pathsep.join([str(jdk / 'bin'), env.get('PATH', '')])
    return env


def compile_kotlin(sources: list[Path], out_jar: Path) -> Path:
    """Compile Kotlin source files into a runnable fat jar using the pinned kotlinc and JDK."""
    out_jar.parent.mkdir(parents=True, exist_ok=True)
    if out_jar.is_file():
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
    if len(sys.argv) != 2 or sys.argv[1] not in ('kotlinc', 'java'):
        sys.exit(__doc__)
    print(kotlinc_bin() if sys.argv[1] == 'kotlinc' else java_bin())
