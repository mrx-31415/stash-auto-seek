#!/bin/sh
# Alcova runs this once on a worker machine, after it made the plugin's venv.
set -eu
cd "$(dirname "$0")"
# Looked for only where the plugin looks when it runs (see run), not in whatever this shell has.
if ! PATH=/usr/local/bin:/usr/bin:/bin command -v ffmpeg >/dev/null 2>&1 && [ ! -x venv/bin/ffmpeg ]; then
  venv/bin/python -m pip install -q imageio-ffmpeg==0.8.2
  ln -sf "$(venv/bin/python -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())')" venv/bin/ffmpeg
fi
# About 2.4 GB once installed. CUDA 13 needs a card of the GTX 16 or RTX 20 series or newer; on an older one the processor is used.
if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1 && [ "$(uname -s) $(uname -m)" = "Linux x86_64" ]; then
  venv/bin/python -m pip install -q 'onnxruntime-gpu[cuda,cudnn]==1.32.0' 'numpy>=2,<3'
fi
