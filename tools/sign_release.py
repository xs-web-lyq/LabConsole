"""Windows release maintainer tool. Never stores the signing key in the repo."""
from pathlib import Path
import sys
import hashlib
import os
import json
import win32crypt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
KEY = Path(os.environ["LOCALAPPDATA"])/"LabConsolePublisher"/"release.ed25519.dpapi"


def load_key():
    secret = win32crypt.CryptUnprotectData(KEY.read_bytes(), None, None, None, 1)[1]
    return Ed25519PrivateKey.from_private_bytes(secret)


def main():
    if sys.argv[1:] == ["--init"]:
        key = Ed25519PrivateKey.generate()
        KEY.parent.mkdir(parents=True, exist_ok=True)
        with KEY.open("xb") as stream:
            stream.write(win32crypt.CryptProtectData(
                key.private_bytes_raw(), "LabConsole release signing", None, None, None, 1))
        print(load_key().public_key().public_bytes_raw().hex())
        return
    if sys.argv[1:]:
        raise SystemExit("Usage: sign_release.py [--init]")
    from portable_console.updates import verify_manifest, signed_bytes, REPO
    from portable_console.version import VERSION
    folder = ROOT/"便携版"/VERSION
    data = (folder/"LabConsole.exe").read_bytes()
    manifest = dict(repo=REPO, version=VERSION, asset="LabConsole.exe", size=len(data),
                    sha256=hashlib.sha256(data).hexdigest())
    manifest["signature"] = load_key().sign(signed_bytes(manifest)).hex()
    verify_manifest(manifest, VERSION)
    (folder/"LabConsole.update.json").write_text(json.dumps(manifest, indent=2), encoding="ascii")
    print("Verified release", VERSION, manifest["sha256"])


if __name__ == "__main__":
    main()
