#!/usr/bin/env python3
"""npm for the tests: global installs into --prefix, from an npm pack file or a
synthetic registry package (FAKE_REGISTRY_VERSION, default 9.9.9) whose pi
(FAKE_REGISTRY_BIN, default pi) prints "registry-pi VERSION" and knows no provider sign-in. With
FAKE_NPM_KEEP_SAME=1 it leaves an installed equal version in place, as npm can.
FAKE_NPM_FAIL_OFFLINE makes a --prefer-offline install fail: "exit" before
it touches anything (a registry that went away), "nobin" after it installed
the package without its bin links. Each call is appended to $HOME/npm.log as
a JSON list."""
import json
import os
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile

args = sys.argv[1:]
with open(Path(os.environ["HOME"]) / "npm.log", "a") as fh:
    fh.write(json.dumps(args) + "\n")
if args[:2] == ["prefix", "--global"]:
    print(Path(os.environ["HOME"]) / ".local")
    sys.exit(0)
if args[:1] == ["config"]:
    sys.exit(0)
prefix = Path(args[args.index("--prefix") + 1])
modules = prefix / "lib/node_modules"
if args[0] == "uninstall":
    shutil.rmtree(modules / args[-1], ignore_errors=True)
    for link in (prefix / "bin").glob("*"):
        if link.is_symlink() and not link.exists():
            link.unlink()
    sys.exit(0)
if args[0] != "install":
    sys.exit(3)
failing = os.environ.get("FAKE_NPM_FAIL_OFFLINE", "") if "--prefer-offline" in args else ""
if failing == "exit":
    sys.exit(7)
spec = args[-1]
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "package"
    if spec.endswith(".tgz"):
        with tarfile.open(spec) as tar:
            tar.extractall(tmp, filter="data")
    else:
        version = os.environ.get("FAKE_REGISTRY_VERSION", "9.9.9")
        (root / "dist").mkdir(parents=True)
        bin_name = os.environ.get("FAKE_REGISTRY_BIN", "pi")
        (root / "package.json").write_text(json.dumps({"name": spec.rsplit("@", 1)[0], "version": version, "bin": {bin_name: "dist/cli.js"}}))
        (root / "dist/cli.js").write_text("#!/bin/sh\necho registry-pi " + version + "\n")
    manifest = json.loads((root / "package.json").read_text())
    dest = modules / manifest["name"]
    current = dest / "package.json"
    if os.environ.get("FAKE_NPM_KEEP_SAME") == "1" and current.exists() and json.loads(current.read_text())["version"] == manifest["version"]:
        sys.exit(0)
    shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(root, dest)
    if failing == "nobin":
        for name in manifest["bin"]:
            (prefix / "bin" / name).unlink(missing_ok=True)
        sys.exit(0)
    for name, rel in manifest["bin"].items():
        (dest / rel).chmod(0o755)
        link = prefix / "bin" / name
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(os.path.relpath(dest / rel, link.parent))
