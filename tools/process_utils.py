"""Manage only the processes and files owned by a local verification script."""
from pathlib import Path
import time

import psutil


def replace_fixture_file(source, target, fixture_root, timeout=1.0):
    """Atomically update an owned fixture despite brief Windows reader locks."""
    source, target, root = Path(source).resolve(), Path(target).resolve(), Path(fixture_root).resolve()
    if source.parent != root or target.parent != root:
        raise ValueError("Fixture replacement must stay inside its explicit fixture directory")
    deadline = time.monotonic() + timeout
    while True:
        try:
            return source.replace(target)
        except OSError as exc:
            remaining = deadline - time.monotonic()
            if getattr(exc, "winerror", None) not in (5, 32, 33) or remaining <= 0:
                raise
            time.sleep(min(0.01, remaining))


def stop_tree(process):
    if process is None:
        return
    if process.poll() is not None:
        process.wait(timeout=10)
        return
    try:
        parent = psutil.Process(process.pid)
        targets = parent.children(recursive=True) + [parent]
        if process.poll() is not None:
            process.wait(timeout=10)
            return
    except psutil.NoSuchProcess:
        process.wait(timeout=10)
        return
    for target in reversed(targets):
        try:
            target.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(targets, timeout=10)
    for target in alive:
        try:
            target.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(alive, timeout=5)
    process.wait(timeout=10)
