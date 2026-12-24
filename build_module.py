"""Rebuild the independent-update archive from a Git checkout: python build_module.py 1.0.1."""
import argparse
import ast
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parent
PROTECTED = {".git", ".deploy", ".ssh", ".codex", ".agents", ".aws", ".venv", "venv",
             "bot_settings", "bot_data", "module_settings", "module_data", "logs", "__pycache__",
             "artifacts", "temp", "modules_off", "modules_clients", "modules_removed"}
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}\Z")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="strictly newer X.Y.Z package version")
    args = parser.parse_args()
    manifest_path = ROOT / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    module = manifest["module"]
    if not VERSION.fullmatch(args.version) or tuple(map(int, args.version.split("."))) <= tuple(map(int, manifest["version"].split("."))):
        parser.error("a strictly newer X.Y.Z version is required")
    names = subprocess.check_output(["git", "ls-files", "-z", "--", module], cwd=ROOT).decode("utf-8").split("\0")
    source = {}
    for name in sorted(set(filter(None, names))):
        parts = PurePosixPath(name).parts
        if len(parts) < 2 or parts[0] != module or any(
            part == ".." or part in PROTECTED or part.startswith(".env") or part.endswith(
                (".pem", ".key", ".token", ".pyc", ".pyo", ".log", ".db", ".sqlite", ".sqlite3")) for part in parts
        ) or ":" in name or "\\" in name:
            parser.error(f"protected or unsafe source path: {name}")
        path = ROOT / name
        if not path.is_file() or path.is_symlink() or any((ROOT / PurePosixPath(*parts[:i])).is_symlink() for i in range(1, len(parts))):
            parser.error(f"source is not a regular file: {name}")
        source[name] = path.read_bytes()
        if name.endswith(".py"):
            ast.parse(source[name], filename=name)
    if module + "/__init__.py" not in source:
        parser.error("missing module entry point; stage all source files with git add before building")
    if len(source) > 1000 or sum(map(len, source.values())) > 100 * 1024 * 1024:
        parser.error("module exceeds updater limits")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in source.items():
            archive.writestr(name, data)
    payload = out.getvalue()
    if len(payload) > 50 * 1024 * 1024:
        parser.error("archive exceeds updater limit")
    manifest.update(version=args.version, sha256=hashlib.sha256(payload).hexdigest())
    (ROOT / "module.zip").write_bytes(payload)
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Built {module} {args.version} with {len(source)} tracked source files. SHA-256: {manifest['sha256']}")


if __name__ == "__main__":
    main()
