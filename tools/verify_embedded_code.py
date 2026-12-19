"""Read the frozen archive and compare code; never execute bundled modules."""
from datetime import datetime, timezone
import hashlib
import json
import marshal
from pathlib import Path
import runpy
import sys
from types import CodeType

from PyInstaller.archive.readers import CArchiveReader


ROOT = Path(__file__).resolve().parents[1]
VERSION = runpy.run_path(str(ROOT / "portable_console/version.py"))["VERSION"]
EXE = ROOT / "便携版" / VERSION / "LabConsole.exe"
OUTPUT = ROOT / "artifacts" / ("revision" + VERSION.replace(".", "")) / "embedded-code-verification.json"


def code_tree(code):
    fields = ("co_argcount", "co_posonlyargcount", "co_kwonlyargcount",
              "co_nlocals", "co_stacksize", "co_flags", "co_code", "co_consts",
              "co_names", "co_varnames", "co_filename", "co_name", "co_qualname",
              "co_firstlineno", "co_linetable", "co_exceptiontable",
              "co_freevars", "co_cellvars")
    return {field: constant(getattr(code, field)) for field in fields if hasattr(code, field)}


def constant(value):
    if isinstance(value, CodeType):
        return {"code": code_tree(value)}
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, tuple):
        return {"tuple": [constant(part) for part in value]}
    if isinstance(value, frozenset):
        return {"frozenset": sorted((constant(part) for part in value),
                                    key=lambda part: json.dumps(part, sort_keys=True))}
    return {"type": type(value).__name__, "repr": repr(value)}


def digest(tree):
    return hashlib.sha256(json.dumps(tree, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


archive = CArchiveReader(str(EXE))
pyz_names = [name for name, item in archive.toc.items() if item[-1] == "z"]
assert len(pyz_names) == 1, pyz_names
pyz = archive.open_embedded_archive(pyz_names[0])
results = []
for name in ("agent.ipc", "portable_console.usage", "portable_console.service", "portable_console.process_group",
             "portable_console.monitor_service", "portable_console.solver_ledger", "portable_console.passive_monitor",
             "portable_console.progress_evidence", "portable_console.report_interactions",
             "portable_console.live_migration", "portable_console.legacy_boot", "portable_console.autostart",
             "portable_console.host_guard", "portable_console.solver_usage_dialog", "portable_console.usage_widgets",
             "portable_console.platform",
             "portable_console.runtime", "portable_console.gate", "portable_console.settings", "portable_console.fluent_events",
             "portable_console.version", "portable_console.updates", "local_usage.store",
             "portable_console.boot_identity",
             "portable_console.app", "portable_console.client_diagnostics",
             "portable_console.launch", "portable_console.launch_observation", "portable_console.task_details",
             "portable_console.task_core_sampling", "portable_console.legacy_recovery", "portable_console.legacy_handoff", "portable_console.recovery_cli",
             "portable_console.entry"):
    if name == "portable_console.entry":
        # Verify the script that the bootloader actually executes, rather than
        # a second importable copy of the entry module in PYZ.
        scripts=[key for key,item in archive.toc.items() if item[-1]=="s" and key=="entry"]
        assert len(scripts)==1, scripts
        frozen=marshal.loads(archive.extract(scripts[0]))
        container="CArchive executed entry script"
    else:
        frozen = pyz.extract(name)
        container="PYZ module"
    assert isinstance(frozen, CodeType), name
    source = ROOT.joinpath(*name.split(".")).with_suffix(".py")
    data = source.read_bytes()
    expected = compile(data, frozen.co_filename, "exec", dont_inherit=True, optimize=0)
    frozen_tree, source_tree = code_tree(frozen), code_tree(expected)
    matches = frozen_tree == source_tree
    results.append({"module": name, "source": str(source), "source_matches": matches,"container":container,
                    "source_sha256": hashlib.sha256(data).hexdigest(),
                    "embedded_filename": frozen.co_filename,
                    "embedded_code_sha256": digest(frozen_tree),
                    "compiled_source_code_sha256": digest(source_tree)})

report = {"verified_at_utc": datetime.now(timezone.utc).isoformat(),
          "exe": str(EXE), "exe_sha": hashlib.sha256(EXE.read_bytes()).hexdigest(),
          "python": sys.version.split()[0], "embedded_archive": pyz_names[0],
          "comparison": "Recursive code attributes and constants, including bytecode, line tables, exception tables and nested code; source compiled with the embedded filename and optimize=0.",
          "executed_extracted_code": False, "connected_to_production_service": False,
          "source_matches": all(item["source_matches"] for item in results),
          "retired_task_name_dialog_absent": "portable_console.task_name_dialog" not in pyz.toc,
          "retired_task_details_dialog_absent": "portable_console.task_details_dialog" not in pyz.toc,
          "modules": results}
OUTPUT.parent.mkdir(parents=True, exist_ok=True)
OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps(report, ensure_ascii=False, indent=2))
assert report["source_matches"], "The packaged executable does not match current source"
assert report["retired_task_name_dialog_absent"], "Retired per-case name dialog is still bundled"
assert report["retired_task_details_dialog_absent"], "Retired task dialog is still bundled"
