"""Unexpected dialogs fail verification instead of blocking the user's desktop."""
import pytest


@pytest.fixture
def native_python(tmp_path):
    """Use a real Python root, retaining this test runner's ABI-matched deps.

    A Windows venv python.exe is a redirector: its PID is not the script PID.
    Native Job/parent assertions need the base executable, with the active
    runner's paths supplied explicitly rather than a version-specific cache.
    """
    import os
    from pathlib import Path
    import sys
    from types import SimpleNamespace

    bootstrap = tmp_path / "native-python-bootstrap"
    bootstrap.mkdir()
    # PYTHONPATH does not process the venv's pywin32.pth. Loading pywintypes
    # first lets its own loader locate the matching pywin32_system32 DLL.
    (bootstrap / "sitecustomize.py").write_text("import pywintypes\n", encoding="utf-8")
    project = Path(__file__).resolve().parents[1]
    paths = [str(bootstrap), str(project)]
    for value in sys.path:
        if value and Path(value).exists() and str(Path(value).resolve()) not in paths:
            paths.append(str(Path(value).resolve()))
    overrides = {"PYTHONPATH": os.pathsep.join(paths)}
    return SimpleNamespace(executable=str(Path(sys._base_executable).resolve()),
                           overrides=overrides, environment={**os.environ, **overrides})


@pytest.fixture(autouse=True)
def isolated_migration_root(monkeypatch, tmp_path):
    # Default lookups must never observe a real host's activation marker.
    # Explicit ledger paths and activation scenarios still use their own data.
    monkeypatch.setattr("portable_console.live_migration.data_dir", lambda:tmp_path/"test-console")


@pytest.fixture(autouse=True)
def fail_on_unexpected_message_box(monkeypatch):
    from tkinter import messagebox
    def unexpected(title, message, *args, **kwargs):
        raise AssertionError(f"Unexpected application dialog: {title}: {message}")
    for name in ("showerror", "showwarning", "showinfo", "askyesno"):
        monkeypatch.setattr(messagebox, name, unexpected)
