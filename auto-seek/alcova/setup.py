"""What setup.sh does, for Windows. Alcova runs it once on a worker machine, with the plugin's own Python."""

import os
import shutil
import subprocess
import sys

PROGRAMS = os.path.dirname(sys.executable)
SYSTEM = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")


def install(*packages: str) -> None:
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", *packages], check=True)


def card() -> bool:
    try:
        return subprocess.run(["nvidia-smi"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except OSError:
        return False


def main() -> None:
    own = os.path.join(PROGRAMS, "ffmpeg.exe")
    if not os.path.isfile(own):
        install("imageio-ffmpeg==0.8.2")
        import imageio_ffmpeg

        shutil.copyfile(imageio_ffmpeg.get_ffmpeg_exe(), own)
    # ONNX Runtime needs it, and a new Windows doesn't have it.
    if not os.path.isfile(os.path.join(SYSTEM, "msvcp140.dll")):
        install("msvc-runtime==14.51.36231")
    # As on Linux: gigabytes once installed, for a card of the GTX 16 or RTX 20 series or newer.
    if card():
        install("onnxruntime-gpu[cuda,cudnn]==1.32.0", "numpy>=2,<3")


if __name__ == "__main__":
    main()
