"""Build one portable EXE; do not package any campus network code or credentials."""
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import os

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from portable_console.version import VERSION

BUILD = ROOT/"build"/"portable"
DIST = ROOT/"便携版"/VERSION


def main():
    BUILD.mkdir(parents=True, exist_ok=True)
    DIST.mkdir(parents=True,exist_ok=True)
    for name in ("console-task.ps1", "recover-gate.ps1"):
        (BUILD/name).write_text((ROOT/"deploy/windows"/name).read_text(encoding="utf-8-sig"), encoding="utf-8-sig")
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed", "--noupx", "--name", "LabConsole", "--paths", str(ROOT), "--distpath", str(DIST), "--workpath", str(BUILD/"pyi"), "--specpath", str(BUILD), "--exclude-module", "fastapi", "--exclude-module", "playwright", "--exclude-module", "pytest"]
    for name in ("console-task.ps1", "recover-gate.ps1"):
        command += ["--add-data", str(BUILD/name)+";."]
    assets = ROOT/"portable_console"/"assets"
    command += ["--icon", str(assets/"logo.ico"), "--add-data", str(assets)+";assets"]
    command += ["--hidden-import","ansys.api.fluent.v0.events_pb2",
                "--hidden-import","ansys.api.fluent.v0.events_pb2_grpc",
                "--hidden-import","grpc._cython.cygrpc"]
    command.append("portable_console/entry.py")
    environment = dict(os.environ)
    native = Path(sys.base_prefix)/"Library"/"bin"
    if native.is_dir():
        environment["PATH"] = str(native)+os.pathsep+environment.get("PATH", "")
        for name in ("tcl86t.dll", "tk86t.dll", "ffi.dll", "sqlite3.dll", "libmpdec-4.dll"):
            dependency = native/name
            if dependency.is_file():
                command[-1:-1] = ["--add-binary", str(dependency)+";."]
    with (BUILD/"build.log").open("w", encoding="utf-8") as log:
        subprocess.run(command, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT, check=True)
    exe = DIST/"LabConsole.exe"
    exe.with_suffix(".exe.sha256").write_text(hashlib.sha256(exe.read_bytes()).hexdigest()+"  "+exe.name+"\n", encoding="ascii")
    shutil.copyfile(BUILD/"recover-gate.ps1", DIST/"解除ANSYS门禁.ps1")
    print(f"Built portable EXE: {exe.stat().st_size} bytes")


if __name__ == "__main__":
    main()
