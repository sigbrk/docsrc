"""Pin Docsrc's same-origin dashboard assets to a dardatech/ui commit."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


UPSTREAM = "https://github.com/dardatech/ui"
DESTINATION = Path(__file__).resolve().parents[1] / "src/docsrc/server/static/vendor/dardatech-ui"
LOCK = "upstream.json"
ASSET_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.-]*\Z")


def git(source: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(source), *args])


def read_assets(source: Path, revision: str) -> tuple[str, dict[str, bytes]]:
    commit = git(source, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").decode().strip()
    listing = git(source, "ls-tree", "-rz", commit, "assets").split(b"\0")
    assets = {}
    for item in filter(None, listing):
        metadata, path = item.decode().split("\t", 1)
        mode, kind, oid = metadata.split()
        name = path.removeprefix("assets/")
        if mode not in {"100644", "100755"} or kind != "blob" or not ASSET_NAME.fullmatch(name) or name == LOCK:
            raise ValueError(f"Unexpected library asset: {path}")
        assets[name] = git(source, "cat-file", "blob", oid)
    if not {"ui.css", "dashboard.css", "dashboard.js"} <= assets.keys():
        raise ValueError("Commit is missing the dashboard distribution")
    return commit, assets


def sync(source: Path, revision: str) -> None:
    commit, assets = read_assets(source, revision)
    lock = {"source": UPSTREAM, "revision": commit, "files": {name: sha256(data).hexdigest() for name, data in assets.items()}}
    DESTINATION.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=DESTINATION.parent) as directory:
        staged = Path(directory) / "assets"
        staged.mkdir()
        for name, contents in assets.items():
            (staged / name).write_bytes(contents)
        (staged / LOCK).write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        previous = Path(directory) / "previous"
        if DESTINATION.exists():
            DESTINATION.rename(previous)
        try:
            staged.rename(DESTINATION)
        except OSError:
            if previous.exists():
                previous.rename(DESTINATION)
            raise
    print(f"Pinned {UPSTREAM} at {commit}")


def check() -> None:
    lock = json.loads((DESTINATION / LOCK).read_text(encoding="utf-8"))
    if lock["source"] != UPSTREAM or not re.fullmatch(r"[0-9a-f]{40}", lock["revision"]):
        raise ValueError("Invalid dashboard library pin")
    assets = {file.name: sha256(file.read_bytes()).hexdigest() for file in DESTINATION.iterdir() if file.name != LOCK}
    if assets != lock["files"]:
        raise ValueError("Dashboard assets differ from the pinned snapshot. Resync from dardatech/ui.")
    print(f"Dashboard asset snapshot matches {lock['revision']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, nargs="?", help="local dardatech/ui checkout")
    parser.add_argument("--revision", default="HEAD", help="reviewed commit, tag or branch in that checkout")
    parser.add_argument("--check", action="store_true", help="verify the pinned snapshot without network access")
    args = parser.parse_args()
    if args.check:
        check()
    elif args.source:
        sync(args.source, args.revision)
    else:
        parser.error("specify a local dardatech/ui checkout or --check")


if __name__ == "__main__":
    main()
