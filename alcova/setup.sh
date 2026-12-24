#!/bin/sh
# Alcova runs this once on a worker machine, after it made the plugin's venv.
set -eu
cd "$(dirname "$0")"
# Looked for only where the plugin looks when it runs (see run), not in whatever this shell has.
if ! PATH=/usr/local/bin:/usr/bin:/bin command -v ffmpeg >/dev/null 2>&1 && [ ! -x venv/bin/ffmpeg ]; then
  venv/bin/python -m pip install -q imageio-ffmpeg==0.8.2
  ln -sf "$(venv/bin/python -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())')" venv/bin/ffmpeg
fi
