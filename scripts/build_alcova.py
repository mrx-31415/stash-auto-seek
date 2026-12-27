#!/usr/bin/env python3
"""Package Auto Seek for Alcova, and write the list Alcova installs it from.

    scripts/build_alcova.py [FOLDER]            FOLDER/auto-seek-alcova.zip and .toml (default: dist)
    scripts/build_alcova.py --beside [FOLDER]   the same, with a list that names the zip beside it, to try it

A release attaches both, so this is always the newest version's list, to name
as a source in Alcova's plugins.toml:

    https://github.com/mrx-31415/stash-auto-seek/releases/latest/download/auto-seek-alcova.toml
"""

from __future__ import annotations

import argparse
import json
import tomllib
import zipfile
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "auto-seek"
REPO = "https://github.com/mrx-31415/stash-auto-seek"
NAME = "auto-seek-alcova"
FILES = {
    "plugin.toml": PLUGIN / "alcova" / "plugin.toml",
    # Alcova takes the scripts of the shell on Linux and Mac, and those beside them in Python on Windows.
    "run": PLUGIN / "alcova" / "run",
    "run.py": PLUGIN / "alcova" / "run.py",
    "setup.sh": PLUGIN / "alcova" / "setup.sh",
    "setup.py": PLUGIN / "alcova" / "setup.py",
    "gpu.py": PLUGIN / "alcova" / "gpu.py",
    "worker.py": PLUGIN / "alcova" / "worker.py",
    "auto_seek.py": PLUGIN / "auto_seek.py",
    "ort_api.py": PLUGIN / "ort_api.py",
    "LICENSE": ROOT / "LICENSE",
}
ABOUT = "Goes through a scene's video and shows what happens when: a timeline, moments and tags to add, and where the intro ends."
SYSTEMS = ["linux-x86_64", "linux-aarch64", "macos-aarch64", "windows-x86_64"]


def package(out: Path) -> None:
    """The same files always make the same zip."""
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, path in FILES.items():
            info = zipfile.ZipInfo(f"auto-seek/{name}", (2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o100755 if name in ("run", "setup.sh") else 0o100644) << 16
            z.writestr(info, path.read_bytes())


def listing(manifest: dict, digest: str, file: str) -> str:
    """The list, with what the manifest asks for word for word: Alcova
    refuses a package that asks for anything else."""
    entry = {"id": manifest["id"], "name": manifest["name"], "version": manifest["version"], "needs": manifest["protocol"], "file": file, "sha256": digest}
    entry |= {key: manifest[key] for key in ("adds", "reads", "store", "sites", "gpu") if key in manifest}
    entry |= {"about": ABOUT, "page": REPO, "systems": SYSTEMS}
    # Strings, numbers, booleans and lists of strings are written alike in JSON and TOML.
    lines = [f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in entry.items()]
    return "\n".join(['source = 1', f'name = "{manifest["name"]}"', "", "[[plugin]]", *lines, ""])


def build(folder: Path, beside: bool = False) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    archive, index = folder / f"{NAME}.zip", folder / f"{NAME}.toml"
    package(archive)
    manifest = tomllib.loads(FILES["plugin.toml"].read_text("utf-8"))
    # The release's own file: a list read a moment before the next release still fits its checksum.
    file = archive.name if beside else f"{REPO}/releases/download/auto-seek-v{manifest['version']}/{archive.name}"
    index.write_text(listing(manifest, sha256(archive.read_bytes()).hexdigest(), file), "utf-8")
    return archive, index


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", nargs="?", type=Path, default=ROOT / "dist")
    parser.add_argument("--beside", action="store_true")
    given = parser.parse_args()
    print(*build(given.folder, given.beside), sep="\n")


if __name__ == "__main__":
    main()
