"""Offline update tests. No UAC, network, service changes or solver launches."""
from types import SimpleNamespace
from pathlib import Path
import hashlib
import json
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from portable_console import updates as u


@pytest.fixture
def signed(monkeypatch):
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(u, "PUBLIC_KEY", key.public_key().public_bytes_raw().hex())
    data = b"fictional executable"
    m = dict(repo=u.REPO, asset="LabConsole.exe", version="2.6.10",
             sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    m["signature"] = key.sign(u.signed_bytes(m)).hex()
    def fake(url, limit):
        if url.endswith("/latest"):
            return b'{"tag_name":"v2.6.10","draft":false,"prerelease":false}'
        if url.endswith(".json"):
            return json.dumps(m).encode()
        assert url.endswith("/download/v2.6.10/LabConsole.exe")
        return data
    monkeypatch.setattr(u, "fetch", fake)
    return m, data


def test_verified_download_and_numeric_versions(signed):
    assert u.latest() == signed[0]
    assert u.version("2.6.10") > u.version("2.6.9")
    assert u.download(u.latest()) == signed[1]


def test_signed_live_update_does_not_prepare_or_replace_legacy_service(monkeypatch,signed,tmp_path):
    from portable_console import platform,live_migration
    monkeypatch.setattr(u.sys,"frozen",True,raising=False)
    monkeypatch.setattr(platform,"admin",lambda:True)
    monkeypatch.setattr(platform,"data_dir",lambda:tmp_path)
    monkeypatch.setattr(platform,"write_protected_file",lambda path,data:path.write_bytes(data))
    monkeypatch.setattr(platform,"validate_protected_tree",lambda root,expected:None)
    monkeypatch.setattr(platform,"prepare_data",lambda:pytest.fail("must leave legacy directory alone"))
    monkeypatch.setattr(u,"process_names",lambda:["fluent.exe","python.exe","runwb2.exe"])
    (tmp_path/"runtime").mkdir()
    marker=tmp_path/"runtime"/live_migration.MARKER
    marker.write_text("1"*32)
    original=tmp_path/"usage.db"
    original.write_bytes(b"unmodified")
    commands=[]
    def run(command,**options):
        assert options["check"] and Path(command[0]).read_bytes()==signed[1]
        commands.append(command[1:])
        exe=u.installed_path(signed[0])
        exe.parent.mkdir()
        exe.write_bytes(signed[1])
    monkeypatch.setattr(u.subprocess,"run",run)
    u.install(signed[0]["version"],signed[0]["sha256"])
    assert commands==[["--migrate-live"]]
    assert marker.read_text()=="1"*32 and original.read_bytes()==b"unmodified"


def test_offline_does_not_start_setup(monkeypatch):
    def offline(*a, **kw):
        raise OSError("offline")
    monkeypatch.setattr(u.request, "build_opener", lambda *a: SimpleNamespace(open=offline))
    with pytest.raises(u.UpdateError, match="无法连接"):
        u.latest()


def test_no_automatic_service_switch_on_refresh():
    import inspect
    from portable_console.app import ConsoleApp
    for method in (ConsoleApp.request, ConsoleApp.refresh):
        assert ".setup(" not in inspect.getsource(method)


@pytest.mark.parametrize("key,value", [("sha256","0"*64), ("size",1), ("version","2.6.11"),
                                        ("repo","other/fork"), ("asset","other.exe"), ("signature","00")])
def test_tampering(signed, key, value):
    with pytest.raises(u.UpdateError):
        u.verify_manifest({**signed[0],key:value}, "2.6.10")


def test_corrupted_asset_and_prerelease(monkeypatch, signed):
    monkeypatch.setattr(u, "fetch", lambda *a:b'{"tag_name":"v2.6.10","draft":false,"prerelease":true}')
    with pytest.raises(u.UpdateError):
        u.latest()
    with pytest.raises(u.UpdateError):
        u.download(signed[0])


@pytest.mark.parametrize("bad", ["http://github.com", "https://github.com.invalid", "https://a@github.com",
                                "https://127.0.0.1", "file:///C:/test"])
def test_redirect_must_remain_on_github(bad):
    with pytest.raises(u.UpdateError):
        u._trusted(bad)


@pytest.mark.parametrize("name", ["fluent.exe", "FL_MPI2420.EXE", "cx2520.exe", "fl2420.exe",
    "python.exe", "pythonw.exe", "python3.12.exe", "runwb2.exe", "ansyswbu.exe",
    "hydra_pmi_proxy.exe", "mpiexec.exe", None])
def test_busy_or_unknown_postpones_before_mutations(monkeypatch, name):
    from portable_console import runtime
    monkeypatch.setattr(u,"process_names",lambda: [name])
    monkeypatch.setattr(runtime,"ensure_runtime",lambda:pytest.fail("must not install"))
    with pytest.raises(u.UpdateError):
        runtime.setup_host()


def test_recheck_after_download_defers_before_any_write(monkeypatch, signed, tmp_path):
    from portable_console import platform
    # This simulates an unmigrated host even when the developer machine is live.
    monkeypatch.setattr(platform, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(u.sys, "frozen", True, raising=False)
    monkeypatch.setattr(platform, "admin", lambda: True)
    monkeypatch.setattr(platform, "prepare_data", lambda: pytest.fail("busy"))
    scans = iter(["explorer.exe","python.exe"])
    monkeypatch.setattr(u, "process_names", lambda: [next(scans)])
    with pytest.raises(u.UpdateError, match="暂缓"):
        u.install("2.6.10",signed[0]["sha256"])


def test_signed_helper_stages_only_verified_bytes(monkeypatch, signed, tmp_path):
    from portable_console import platform
    monkeypatch.setattr(u.sys, "frozen", True, raising=False)
    monkeypatch.setattr(platform, "admin", lambda: True)
    monkeypatch.setattr(platform, "prepare_data", lambda: tmp_path)
    monkeypatch.setattr(platform, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(platform, "write_protected_file", lambda path, data:path.write_bytes(data))
    monkeypatch.setattr(u, "require_idle", lambda: None)
    def run(command, **kwargs):
        assert command[1:]==["--setup-host"] and kwargs["check"]
        assert Path(command[0]).parent == tmp_path
        assert Path(command[0]).read_bytes()==signed[1]
        installed = u.installed_path(signed[0])
        installed.parent.mkdir(parents=True)
        installed.write_bytes(signed[1])
    monkeypatch.setattr(u.subprocess, "run", run)
    u.install("2.6.10",signed[0]["sha256"])
    assert not list(tmp_path.glob("*.exe"))
    with pytest.raises(u.UpdateError):
        u.install("2.6.0",signed[0]["sha256"])
