#!/usr/bin/env python3
"""Does the package for Alcova work on this computer? python scripts/try_alcova.py

Packs it, sets it up as a worker machine does, and has it go through a made-up
video, started the way Alcova starts it: without an environment. Fetches the
Fast model, about 120 MB. Works on Linux, Mac and Windows."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        out = Path(folder)
        subprocess.run([sys.executable, str(ROOT / "scripts" / "build_alcova.py"), str(out)], check=True)
        with zipfile.ZipFile(out / "auto-seek-alcova.zip") as z:
            z.extractall(out)
        here = out / "auto-seek"
        subprocess.run([sys.executable, "-m", "venv", str(here / "venv")], check=True)
        programs = here / "venv" / ("Scripts" if WINDOWS else "bin")
        python = programs / ("python.exe" if WINDOWS else "python")
        subprocess.run([str(python), str(here / "setup.py")] if WINDOWS else ["sh", str(here / "setup.sh")], check=True)
        own = programs / ("ffmpeg.exe" if WINDOWS else "ffmpeg")
        ffmpeg = str(own) if own.exists() else "ffmpeg"
        # A name that isn't plain, as many videos have.
        video = out / "straße ü.mp4"
        subprocess.run([ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=640x360:d=60", "-pix_fmt", "yuv420p", str(video)], check=True)
        (here / "store").mkdir()
        command = [str(python), "-X", "utf8", "-u", str(here / "run.py")] if WINDOWS else ["sh", str(here / "run")]
        env = {k: os.environ[k] for k in ("SystemRoot", "SystemDrive", "TEMP", "TMP", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE") if WINDOWS and k in os.environ}
        worker = subprocess.Popen(command, cwd=here, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
        try:
            assert json.loads(worker.stdout.readline()) == {"type": "ready", "protocol": 1}
            began = time.monotonic()
            given = {"kind": "moments", "video": str(video), "length": 60.0, "understands": ["more", "detail"], "store": str(here / "store"), "out": str(out)}
            worker.stdin.write(json.dumps({"type": "start", "job": "one", "input": given, "settings": {}}, ensure_ascii=False) + "\n")
            worker.stdin.flush()
            for line in worker.stdout:
                said = json.loads(line)
                if said["type"] != "progress":
                    break
            assert said["type"] == "result", said
            assert said["tracks"]["spacing"] == 10 and isinstance(said["moments"], list), said
            print(f"It works: a minute of video in {time.monotonic() - began:.0f} s, with fetching the model")
        finally:
            worker.stdin.close()
            try:
                worker.wait(20)
            except subprocess.TimeoutExpired:
                worker.kill()


if __name__ == "__main__":
    main()
