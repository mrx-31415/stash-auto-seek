#!/usr/bin/env python3
"""Package Auto Seek for Alcova: scripts/build_alcova.py [dist/auto-seek-alcova.zip]

The zip holds one folder, auto-seek, to put in Alcova's data/plugins.
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = {
    "plugin.toml": ROOT / "alcova" / "plugin.toml",
    "run": ROOT / "alcova" / "run",
    "setup.sh": ROOT / "alcova" / "setup.sh",
    "gpu.py": ROOT / "alcova" / "gpu.py",
    "worker.py": ROOT / "alcova" / "worker.py",
    "auto_seek.py": ROOT / "auto-seek" / "auto_seek.py",
    "ort_api.py": ROOT / "auto-seek" / "ort_api.py",
}


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "dist" / "auto-seek-alcova.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, path in FILES.items():
            info = zipfile.ZipInfo(f"auto-seek/{name}", (2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if name in ("run", "setup.sh") else 0o644) << 16
            z.writestr(info, path.read_bytes())
    print(out)


if __name__ == "__main__":
    main()
