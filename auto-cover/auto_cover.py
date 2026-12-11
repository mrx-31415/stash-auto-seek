#!/usr/bin/env python3
"""Auto Cover backend: picks the best frames of a scene for its cover, on the server.

Stash runs this once per plugin operation, task and hook with the raw
interface: a JSON request on stdin ({"args": {"op": ...}}) and a JSON reply on
stdout ({"output": ...} or {"error": ...}). Only the standard library is used.

Picking (``cover_engine.py``): a frame every 10 seconds, cut by Stash's own
ffmpeg, goes through one image model (ONNX, run through ONNX Runtime's C API by
``ort_session.py``) that scores it as a cover, scores its best face and gives
it a preference score (a re-ranker trained on people's judgements of
candidate covers). The best frames at least 20 s apart are the suggestions:
the first is the most preferred of the top four (one with a clear face if it
has none), the rest are re-ranked with
the face score. Results are kept per scene in ``data/cache.sqlite3``.

Finishing (``cover_grade.py``): a person model looks at the frames within
1.5 s of the chosen one and swaps in the sharpest of the same moment, if one
is clearly sharper; a grade model then gives it, 720 px high, the look of a
real cover (skin-aware white balance, levels and tone curve, then a little
local contrast and sharpening). The "Use the frame as it is" setting skips
the grade.

Covers: setting one first keeps a copy of the scene's current cover in
``data/backup``, so "Restore" can put it back. Covers are only ever set by an
explicit choice on the scene page, by the "Generate missing covers" task (for
scenes without a cover), by the "Replace default covers" task (also for
scenes whose cover is the one Stash made itself: the frame at 20 % of the
scene; scraped or hand-picked covers are never touched), or, when switched
on, for new scenes without a cover or with Stash's own.

Files: the three models and the ONNX Runtime build for this platform are downloaded
on first use into ``data/files`` by a detached child process
(``auto_cover.py <dir> download``), resuming partial files and checking each
against its pinned SHA-256 (the same scheme as Auto Seek).
"""

import array
import base64
import contextlib
import glob
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import UTC, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cover_engine
import cover_grade
import cover_media
import ort_session

PLUGIN_ID = "auto-cover"
PLUGIN_DIR = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(__file__))
DATA_DIR = os.path.join(PLUGIN_DIR, "data")
FILES_DIR = os.path.join(DATA_DIR, "files")
BACKUP_DIR = os.path.join(DATA_DIR, "backup")
PROGRESS_DIR = os.path.join(DATA_DIR, "progress")
STATE_PATH = os.path.join(DATA_DIR, "download.json")
LOCK_PATH = os.path.join(DATA_DIR, "download.lock")
ENHANCE_STATE_PATH = os.path.join(DATA_DIR, "download-enhance.json")
ENHANCE_LOCK_PATH = os.path.join(DATA_DIR, "download-enhance.lock")
VERIFIED_PATH = os.path.join(DATA_DIR, "verified.json")
CACHE_PATH = os.path.join(DATA_DIR, "cache.sqlite3")
WORKER_LOCK_PATH = os.path.join(DATA_DIR, "worker.lock")

# The model: an image model (ViT-B/16) with a cover scorer (five seeds), a
# face branch (its last three blocks tuned on a face detector's labels) and a
# preference output (a linear re-ranker on the image embedding), fp16 weights
# computed in float, raw RGB bytes in. AUTO_COVER_MODEL_URL overrides the URL
# for testing; the sha256 pin holds for any copy.
MODEL = {
    "path": "models/auto-cover-v3.onnx",
    "url": os.environ.get(
        "AUTO_COVER_MODEL_URL",
        "https://huggingface.co/mrx-31415/stash-models/resolve/f32869baba51a5a657a9e2191edd2b4946cf0d5c/auto-cover/auto-cover-v3.onnx",
    ),
    "sha256": "a05e8ace74cd8cc24a51014e4eb828ac7e13dcce5d03ad44c4bc23aa881d6cd3",
    "size": 217138116,
    "id": "cover-v3",
}

# The finishing models, fp16 weights computed in float, same placeholder URL
# arrangement as the model above. The person model (DeepLabV3-MobileNetV3,
# COCO/VOC person class) masks the people in a burst of frames and measures
# how sharp they are, for the sharpest same-moment swap; the grade does the
# pixel work, using the chosen frame's person mask.
PERSON = {
    "path": "models/auto-cover-person.onnx",
    "url": os.environ.get(
        "AUTO_COVER_PERSON_URL",
        "https://huggingface.co/mrx-31415/stash-models/resolve/f32869baba51a5a657a9e2191edd2b4946cf0d5c/auto-cover/auto-cover-person.onnx",
    ),
    "sha256": "3690732b0e601c6a2ae9bc138f06fc06403bf9c094addab4430e83db01044e65",
    "size": 22130725,
    "id": "person-1",
}
GRADE = {
    "path": "models/auto-cover-grade-e7.onnx",
    "url": os.environ.get(
        "AUTO_COVER_GRADE_URL",
        "https://huggingface.co/mrx-31415/stash-models/resolve/f32869baba51a5a657a9e2191edd2b4946cf0d5c/auto-cover/auto-cover-grade-e7.onnx",
    ),
    "sha256": "c48760ea7cb07fce6ca25f1bdc373de957153b333c3104bb4ef93b6636e83f73",
    "size": 10724500,
    "id": "grade-e7",
}
MODELS = (MODEL, PERSON, GRADE)
# Cached picks are kept under the model and the ranking rule that made them:
# a new rule re-ranks from the stored frame scores instead of serving old picks
# (spread-2: some picks were saved as spread-1 by a stale copy of the old rule).
PICKS_KEY = f"{MODEL['id']}/spread-2"

# The optional enhance step: Philip Hofmann's 4xNomosWebPhoto_RealPLKSR
# super-resolution model (CC BY 4.0), weights unchanged, wrapped so it takes
# the uint8 frame and area-resize matrices: the frame is shrunk to half size,
# upscaled 4x and shrunk back, which at cover size mostly removes compression
# blocking. Some 15-25 s a frame on a CPU, so it runs only when asked for, and
# it is downloaded the first time it is (not with the files above).
ENHANCE = {
    "path": "models/auto-cover-enhance.onnx",
    "url": os.environ.get(
        "AUTO_COVER_ENHANCE_URL",
        "https://huggingface.co/mrx-31415/stash-models/resolve/f32869baba51a5a657a9e2191edd2b4946cf0d5c/auto-cover/auto-cover-enhance.onnx",
    ),
    "sha256": "8db8b28491b76fd1e52663cb5880555ed817cca5725472c0a692109f219a8e4c",
    "size": 29832577,
    "id": "enhance-1",
}

# ONNX Runtime per platform: the same archives Auto Seek downloads, from the shared repo.
RUNTIME_HF = (
    "https://huggingface.co/mrx-31415/stash-models/resolve/f32869baba51a5a657a9e2191edd2b4946cf0d5c/runtime/"
)
RUNTIME_GH = "https://github.com/mrx-31415/stash-auto-seek/releases/download/auto-seek-runtime-v2/"
MUSL = "https://github.com/mrx-31415/stash-curator/releases/download/auto-seek-runtime-v1/"


def hosted(name: str, *more: str) -> dict:
    return {"url": RUNTIME_HF + name, "mirrors": [RUNTIME_GH + name, *more]}


RUNTIMES = {
    "linux-x64-glibc": {
        "path": "runtime/ort-1.31.1-linux-x64",
        **hosted("onnxruntime-linux-x64-1.31.1.tgz"),
        "sha256": "659b4c6285679cc379638bd41f74b883ed89b1b9c73f66cf3908c06fa10a71cb",
        "size": 11146837,
        "members": {
            "onnxruntime-linux-x64-1.31.1/lib/libonnxruntime.so.1.31.1": "libonnxruntime.so",
            "onnxruntime-linux-x64-1.31.1/LICENSE": "LICENSE",
            "onnxruntime-linux-x64-1.31.1/ThirdPartyNotices.txt": "ThirdPartyNotices.txt",
        },
        "library": "libonnxruntime.so",
    },
    "linux-arm64-glibc": {
        "path": "runtime/ort-1.31.1-linux-arm64",
        **hosted("onnxruntime-linux-aarch64-1.31.1.tgz"),
        "sha256": "1a4417ca669e2bf8a35ac3081f837cf621b1a1c757ce13c0cb836ed9191c4cbf",
        "size": 10100924,
        "members": {
            "onnxruntime-linux-aarch64-1.31.1/lib/libonnxruntime.so.1.31.1": "libonnxruntime.so",
            "onnxruntime-linux-aarch64-1.31.1/LICENSE": "LICENSE",
            "onnxruntime-linux-aarch64-1.31.1/ThirdPartyNotices.txt": "ThirdPartyNotices.txt",
        },
        "library": "libonnxruntime.so",
    },
    "macos-arm64": {
        "path": "runtime/ort-1.31.1-macos-arm64",
        **hosted("onnxruntime-osx-arm64-1.31.1.tgz"),
        "sha256": "61b9e38c3693672e13c31b7f7fb9b8cb56a7a1805be22042489668f82493fc94",
        "size": 12557151,
        "members": {
            "onnxruntime-osx-arm64-1.31.1/lib/libonnxruntime.1.31.1.dylib": "libonnxruntime.dylib",
            "onnxruntime-osx-arm64-1.31.1/LICENSE": "LICENSE",
            "onnxruntime-osx-arm64-1.31.1/ThirdPartyNotices.txt": "ThirdPartyNotices.txt",
        },
        "library": "libonnxruntime.dylib",
    },
    "windows-x64": {
        "path": "runtime/ort-1.31.1-windows-x64",
        **hosted("onnxruntime-win-x64-1.31.1.zip"),
        "sha256": "b9104684d2d7aebfbc202e3f805c0132e1983e7d899dec2384a6dc49935f3deb",
        "size": 6366379,
        "members": {
            "onnxruntime-win-x64-1.31.1/lib/onnxruntime.dll": "onnxruntime.dll",
            "onnxruntime-win-x64-1.31.1/LICENSE": "LICENSE",
            "onnxruntime-win-x64-1.31.1/ThirdPartyNotices.txt": "ThirdPartyNotices.txt",
        },
        "library": "onnxruntime.dll",
    },
    "windows-arm64": {
        "path": "runtime/ort-1.31.1-windows-arm64",
        **hosted("onnxruntime-win-arm64-1.31.1.zip"),
        "sha256": "b4753da5c49991eec1c814f2245d34628b78f5d6eda2410fbdde99546f37b463",
        "size": 6342438,
        "members": {
            "onnxruntime-win-arm64-1.31.1/lib/onnxruntime.dll": "onnxruntime.dll",
            "onnxruntime-win-arm64-1.31.1/LICENSE": "LICENSE",
            "onnxruntime-win-arm64-1.31.1/ThirdPartyNotices.txt": "ThirdPartyNotices.txt",
        },
        "library": "onnxruntime.dll",
    },
    "linux-x64-musl": {
        "path": "runtime/ort-alpine-3.23-x64",
        **hosted("onnxruntime-alpine-3.23-x86_64.tar.gz", MUSL + "onnxruntime-alpine-3.23-x86_64.tar.gz"),
        "sha256": "0534728cbec0ee55f04a57487b362c70f132951d9cc3d93b1ab4cb46ff5a3dd5",
        "size": 8956690,
        "members": "*",
        "library": "libonnxruntime.so",
    },
    "linux-arm64-musl": {
        "path": "runtime/ort-alpine-3.23-arm64",
        **hosted("onnxruntime-alpine-3.23-aarch64.tar.gz", MUSL + "onnxruntime-alpine-3.23-aarch64.tar.gz"),
        "sha256": "1d1f351097f96aae6b3e8e0e8ed04500830cda45529addcbb5b5eb5b2227287c",
        "size": 7904545,
        "members": "*",
        "library": "libonnxruntime.so",
    },
    "linux-armv7-musl": {
        "path": "runtime/ort-alpine-3.23-armv7",
        **hosted("onnxruntime-alpine-3.23-armv7.tar.gz", MUSL + "onnxruntime-alpine-3.23-armv7.tar.gz"),
        "sha256": "99fdc41382c08f5afeb9f067d2e236fe435103366bc8b9d23233f4793ee8f297",
        "size": 7822880,
        "members": "*",
        "library": "libonnxruntime.so",
    },
}


def platform_key() -> str | None:
    """Which ONNX Runtime build runs here, or None if there is none."""
    arch = {
        "x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64",
        "armv7l": "armv7", "armv7": "armv7",
    }.get(platform.machine().lower())  # fmt: skip
    if sys.platform.startswith("linux"):
        musl = bool(glob.glob("/lib/ld-musl-*")) or platform.libc_ver()[0] != "glibc"
        key = f"linux-{arch}-{'musl' if musl else 'glibc'}"
    elif sys.platform == "win32":
        key = f"windows-{arch}"
    elif sys.platform == "darwin":
        key = f"macos-{arch}"
    else:
        return None
    return key if arch and key in RUNTIMES else None


def files_needed() -> tuple[dict, ...]:
    key = platform_key()
    return (*MODELS, RUNTIMES[key]) if key in RUNTIMES else MODELS


FILES = files_needed()


def kit(name: str = "main") -> tuple[tuple[dict, ...], str, str]:
    """A set of files downloaded together, with its state and lock files:
    "main" (the models and ONNX Runtime) or "enhance" (fetched on demand)."""
    if name == "enhance":
        return (ENHANCE,), ENHANCE_STATE_PATH, ENHANCE_LOCK_PATH
    return FILES, STATE_PATH, LOCK_PATH
LOCK_STALE_SECONDS = 120
RETRY_SECONDS = 300
CHUNK = 1 << 20


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as source:
            return json.load(source)
    except (OSError, ValueError):
        return default


def write_json(path: str, value) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.{os.getpid()}.tmp"
    with open(temporary, "w", encoding="utf-8") as out:
        json.dump(value, out)
    os.replace(temporary, path)


# ── download (as Auto Seek) ───────────────────────────────────────────────


def target_of(entry: dict) -> str:
    if "members" in entry:
        return os.path.join(FILES_DIR, entry["path"], entry["library"])
    return os.path.join(FILES_DIR, entry["path"])


def file_ready(entry: dict, verified: dict) -> bool:
    target = target_of(entry)
    return (
        verified.get(entry["path"]) == entry["sha256"]
        and os.path.isfile(target)
        and ("members" in entry or os.path.getsize(target) == entry["size"])
    )


def lock_alive(name: str = "main") -> bool:
    try:
        return time.time() - os.path.getmtime(kit(name)[2]) < LOCK_STALE_SECONDS
    except OSError:
        return False


def status(name: str = "main") -> dict:
    files, state_path, _ = kit(name)
    verified = read_json(VERIFIED_PATH, {})
    missing = [entry for entry in files if not file_ready(entry, verified)]
    state = read_json(state_path, {})
    downloading = bool(missing) and lock_alive(name)
    total = sum(entry["size"] for entry in files)
    done = total - sum(entry["size"] for entry in missing)
    if downloading:
        done += int(state.get("received", 0))
    return {
        "supported": platform_key() in RUNTIMES,
        "platform": platform_key() or f"{sys.platform}-{platform.machine()}",
        "ready": not missing and platform_key() in RUNTIMES,
        "downloading": downloading,
        "received": min(done, total),
        "total": total,
        "error": None if downloading or not missing else state.get("error"),
    }


def failed_recently(name: str = "main") -> bool:
    state = read_json(kit(name)[1], {})
    if state.get("state") != "error":
        return False
    try:
        failed = datetime.strptime(state["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= (datetime.now(UTC) - failed).total_seconds() < RETRY_SECONDS


def detached(arguments: list[str], stdin=subprocess.DEVNULL) -> subprocess.Popen:
    options: dict = {"stdin": stdin, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True}
    if sys.platform == "win32":
        options["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    return subprocess.Popen([sys.executable, os.path.abspath(__file__), PLUGIN_DIR, *arguments], **options)


def ensure(name: str = "main") -> dict:
    """Start the background download of a kit unless everything is present,
    one is running, or the last one failed only just now. Returns at once."""
    _, state_path, lock_path = kit(name)
    current = status(name)
    if current["ready"] or current["downloading"] or not current["supported"] or failed_recently(name):
        return current
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as lock:
        lock.write(str(os.getpid()))
    write_json(state_path, {"state": "starting", "received": 0, "updated_at": now()})
    detached(["download", name])
    return {**status(name), "downloading": True}


def fetch(entry: dict, progress) -> None:
    archive = "members" in entry
    target = os.path.join(FILES_DIR, entry["path"])
    partial = (
        os.path.join(FILES_DIR, "downloads", os.path.basename(entry["url"]) + ".part")
        if archive
        else target + ".part"
    )
    os.makedirs(os.path.dirname(partial), exist_ok=True)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    errors = []
    urls = [entry["url"], *entry.get("mirrors", ())]
    for url in urls:
        try:
            fetch_from(url, entry, partial, progress)
            break
        except (OSError, ValueError) as error:
            errors.append(error)
    else:
        if len(errors) == 1:
            raise errors[0]
        hosts = (urllib.parse.urlsplit(url).netloc for url in urls)
        raise OSError("; ".join(f"{host}: {error}" for host, error in zip(hosts, errors)))
    if archive:
        unpack(entry, partial)
        os.remove(partial)
    else:
        os.replace(partial, target)


def fetch_from(url: str, entry: dict, partial: str, progress) -> None:
    offset = os.path.getsize(partial) if os.path.isfile(partial) else 0
    if offset > entry["size"]:
        os.remove(partial)
        offset = 0
    if offset < entry["size"]:
        request = urllib.request.Request(url, headers={"User-Agent": "stash-auto-cover"})
        if offset:
            request.add_header("Range", f"bytes={offset}-")
        with urllib.request.urlopen(request, timeout=60) as response:
            if offset and response.status != 206:
                offset = 0
            with open(partial, "ab" if offset else "wb") as out:
                received = offset
                while chunk := response.read(CHUNK):
                    out.write(chunk)
                    received += len(chunk)
                    progress(received)
    digest = hashlib.sha256()
    with open(partial, "rb") as source:
        while block := source.read(CHUNK):
            digest.update(block)
    if digest.hexdigest() != entry["sha256"]:
        os.remove(partial)
        raise ValueError(f"{entry['path']} failed its checksum; it will be fetched again")


def unpack(entry: dict, archive: str) -> None:
    target = os.path.join(FILES_DIR, entry["path"])
    staging = target + ".tmp"
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging)
    wanted = entry["members"]

    def keep(name: str) -> str | None:
        if wanted == "*":
            base = os.path.basename(name)
            return base if base and not base.startswith(".") else None
        return wanted.get(name)

    def write(name: str, source) -> None:
        with open(os.path.join(staging, name), "wb") as out:
            shutil.copyfileobj(source, out, CHUNK)

    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                name = keep(info.filename)
                if name and not info.is_dir():
                    with bundle.open(info) as source:
                        write(name, source)
    else:
        with tarfile.open(archive, "r:*") as bundle:
            for member in bundle.getmembers():
                name = keep(member.name)
                if name and member.isfile():
                    write(name, bundle.extractfile(member))
    if not os.path.isfile(os.path.join(staging, entry["library"])):
        shutil.rmtree(staging, ignore_errors=True)
        raise ValueError(f"{os.path.basename(entry['url'])} lacks {entry['library']}")
    shutil.rmtree(target, ignore_errors=True)
    os.replace(staging, target)


def download(name: str = "main") -> None:
    files, state_path, lock_path = kit(name)
    verified = read_json(VERIFIED_PATH, {})
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(lock_path, "a", encoding="utf-8"):
        pass
    try:
        for entry in files:
            if file_ready(entry, verified):
                continue
            last = 0.0

            def progress(received: int, path: str = entry["path"]) -> None:
                nonlocal last
                if time.time() - last >= 1:
                    last = time.time()
                    write_json(state_path, {"state": "downloading", "file": path, "received": received, "updated_at": now()})
                    os.utime(lock_path)

            progress(0)
            try:
                fetch(entry, progress)
            except Exception as error:
                what = "ONNX Runtime" if "members" in entry else "the grade model" if entry is GRADE else "the person model" if entry is PERSON else "the enhance model" if entry is ENHANCE else "the model"
                raise RuntimeError(f"Couldn't download {what} ({error})") from error
            verified = {**read_json(VERIFIED_PATH, {}), entry["path"]: entry["sha256"]}  # the other kit may have written meanwhile
            write_json(VERIFIED_PATH, verified)
        write_json(state_path, {"state": "ready", "received": 0, "updated_at": now()})
    except Exception as error:
        write_json(state_path, {"state": "error", "error": str(error), "received": 0, "updated_at": now()})
    finally:
        with contextlib.suppress(OSError):
            os.remove(lock_path)


# ── cache ─────────────────────────────────────────────────────────────────


def cache() -> sqlite3.Connection:
    os.makedirs(DATA_DIR, exist_ok=True)
    connection = sqlite3.connect(CACHE_PATH, timeout=30)
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS picks (
            scene_id TEXT PRIMARY KEY, model TEXT NOT NULL, duration_s REAL NOT NULL,
            frames TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS covers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, scene_id TEXT NOT NULL, time_s REAL NOT NULL,
            backup TEXT, how TEXT NOT NULL, set_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS pending (
            scene_id TEXT PRIMARY KEY, added_at TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS failure (
            scene_id TEXT PRIMARY KEY, model TEXT NOT NULL, error TEXT, failed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS frame_scores (
            scene_id TEXT PRIMARY KEY, model TEXT NOT NULL, duration_s REAL NOT NULL, frames BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS previews (
            scene_id TEXT PRIMARY KEY, name TEXT NOT NULL, model TEXT NOT NULL, files TEXT NOT NULL,
            done_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS preview_pending (
            scene_id TEXT PRIMARY KEY, due_at REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS default_check (
            scene_id TEXT PRIMARY KEY, cover_sha TEXT NOT NULL, is_default INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS choices (
            id INTEGER PRIMARY KEY AUTOINCREMENT, scene_id TEXT NOT NULL, model TEXT NOT NULL,
            shown TEXT NOT NULL, chosen_t REAL NOT NULL, chosen_rank INTEGER, chosen_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS swaps (
            scene_id TEXT NOT NULL, time_s REAL NOT NULL, model TEXT NOT NULL, used_s REAL NOT NULL,
            gain REAL NOT NULL, PRIMARY KEY (scene_id, time_s, model));
        CREATE TABLE IF NOT EXISTS reviews (
            scene_id TEXT PRIMARY KEY, verdict TEXT NOT NULL, reviewed_at TEXT NOT NULL);
        """
    )
    if "source" not in {row[1] for row in connection.execute("PRAGMA table_info(choices)")}:
        connection.execute("ALTER TABLE choices ADD COLUMN source TEXT")  # dialog, review or kept
    return connection


def cached_picks(scene_id: str) -> dict | None:
    if not os.path.isfile(CACHE_PATH):
        return None
    with contextlib.closing(cache()) as connection:
        row = connection.execute(
            "SELECT model, duration_s, frames FROM picks WHERE scene_id = ?", (scene_id,)
        ).fetchone()
    if row is None or row[0] != PICKS_KEY:
        return None
    picks = json.loads(row[2])
    if not all("stats" in pick for pick in picks):
        return None
    return {"duration": row[1], "picks": picks}



# Every scored frame of a scene, kept so that covers and previews (which share
# the 10 s grid) score each frame once. Packed: t, the seeds, face, range, pref.
FRAME_FIELDS = cover_engine.SEEDS + 4


def stored_frames(scene_id: str, duration: float) -> dict:
    """{round(t, 2): frame} scored earlier for this scene (without stats)."""
    if not os.path.isfile(CACHE_PATH):
        return {}
    with contextlib.closing(cache()) as connection:
        row = connection.execute(
            "SELECT model, duration_s, frames FROM frame_scores WHERE scene_id = ?", (scene_id,)
        ).fetchone()
    if row is None or row[0] != MODEL["id"] or abs(row[1] - duration) > 0.5:
        return {}
    values = array.array("f")
    values.frombytes(row[2])
    frames = {}
    for i in range(0, len(values) - FRAME_FIELDS + 1, FRAME_FIELDS):
        t, *scores, face, spread, pref = values[i : i + FRAME_FIELDS]
        t = round(t, 2)
        frames[t] = {"t": t, "scores": list(scores), "face": face, "range": spread, "pref": pref}
    return frames


def store_frames(scene_id: str, duration: float, frames: dict) -> None:
    values = array.array("f")
    for t in sorted(frames):
        f = frames[t]
        values.extend([t, *f["scores"], f["face"], f["range"], f["pref"]])
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO frame_scores (scene_id, model, duration_s, frames) VALUES (?, ?, ?, ?)",
            (scene_id, MODEL["id"], duration, values.tobytes()),
        )

# ── Stash ─────────────────────────────────────────────────────────────────

FRAME_TIMEOUT_SECONDS = 60
FFMPEG_SLOTS = 4
SLOT_WAIT_SECONDS = 120
FINISH_SLOTS = 2
SCENE_QUERY = """
query AutoCoverScene($id: ID!) {
  findScene(id: $id) { id files { path duration } }
  configuration { general { ffmpegPath } plugins(include: ["auto-cover"]) }
}
"""
SETTINGS_QUERY = '{ configuration { plugins(include: ["auto-cover"]) } }'
MISSING_QUERY = """
query AutoCoverMissing($page: Int!) {
  findScenes(
    scene_filter: { is_missing: "cover" }
    filter: { page: $page, per_page: 200, sort: "created_at", direction: DESC }
  ) { count scenes { id } }
}
"""
ALL_QUERY = """
query AutoCoverAll($page: Int!) {
  findScenes(filter: { page: $page, per_page: 200, sort: "created_at", direction: DESC }) { count scenes { id } }
}
"""
PREVIEW_QUERY = """
query AutoCoverPreview($id: ID!) {
  findScene(id: $id) { id files { path duration fingerprints { type value } } }
  configuration { general {
    ffmpegPath generatedPath videoFileNamingAlgorithm previewSegments previewSegmentDuration
    previewExcludeStart previewExcludeEnd previewPreset previewAudio
  } plugins(include: ["auto-cover"]) }
}
"""
# One scene: `ids` would make Stash ignore the filter, so the id is a criterion.
HAS_NO_COVER_QUERY = """
query AutoCoverHasNone($id: Int!) {
  findScenes(scene_filter: { is_missing: "cover", id: { value: $id, modifier: EQUALS } }) { count }
}
"""
UPDATE_COVER = "mutation AutoCoverSet($id: ID!, $image: String!) { sceneUpdate(input: {id: $id, cover_image: $image}) { id } }"


def base_url(server: dict) -> str:
    host = server.get("Host") or "127.0.0.1"
    if host == "0.0.0.0":
        host = "127.0.0.1"
    return f"{server.get('Scheme') or 'http'}://{host}:{server.get('Port') or 9999}"


def open_stash(server: dict, request: urllib.request.Request, timeout: float = 30):
    cookie = server.get("SessionCookie") or {}
    if cookie.get("Name") and cookie.get("Value"):
        request.add_header("Cookie", f"{cookie['Name']}={cookie['Value']}")
    # Stash passes its proxy settings to plugins; a call to itself must not use them.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(request, timeout=timeout)


def stash_query(server: dict, query: str, variables: dict) -> dict:
    request = urllib.request.Request(
        base_url(server) + "/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with open_stash(server, request) as response:
        payload = json.load(response)
    if payload.get("errors"):
        raise ValueError(payload["errors"][0].get("message") or "Stash query failed")
    return payload["data"]


def plugin_settings(config: dict) -> dict:
    return (config.get("plugins") or {}).get(PLUGIN_ID) or {}


def settings_now(server: dict) -> dict:
    return plugin_settings(stash_query(server, SETTINGS_QUERY, {})["configuration"])


def threads_setting(settings: dict) -> int:
    try:
        return max(1, min(16, int(settings.get("threads") or 2)))
    except (TypeError, ValueError):
        return 2


def find_ffmpeg(configured: str, server: dict) -> str:
    candidates = [configured, shutil.which("ffmpeg")]
    if server.get("Dir"):
        candidates.append(os.path.join(server["Dir"], "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"))
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    raise ValueError("ffmpeg was not found")


def try_lock(handle) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def held_slot(name: str, count: int, busy: str):
    """Hold one of ``count`` lock files named ``name`` for the duration."""
    os.makedirs(DATA_DIR, exist_ok=True)
    deadline = time.monotonic() + SLOT_WAIT_SECONDS
    while True:
        for slot in range(count):
            handle = open(os.path.join(DATA_DIR, f"{name}-{slot}.lock"), "a+b")  # noqa: SIM115
            if try_lock(handle):
                try:
                    yield
                finally:
                    handle.close()
                return
            handle.close()
        if time.monotonic() > deadline:
            raise TimeoutError(busy)
        time.sleep(0.05)


@contextlib.contextmanager
def ffmpeg_slot():
    """Hold one of FFMPEG_SLOTS lock files while ffmpeg runs (each decoder
    holds 60-120 MB; unbounded runs can exhaust a NAS's memory)."""
    yield from held_slot("ffmpeg", FFMPEG_SLOTS, "The server is busy cutting frames; try again shortly")


@contextlib.contextmanager
def finish_slot():
    """Hold one of FINISH_SLOTS lock files while a cover is finished (the
    person and grade models take a few hundred MB each; the scene page asks
    for five covers at once)."""
    yield from held_slot("finish", FINISH_SLOTS, "The server is busy making covers; try again shortly")


def scene_info(scene_id: str, server: dict) -> tuple[str, float, str, dict]:
    data = stash_query(server, SCENE_QUERY, {"id": scene_id})
    scene = data["findScene"]
    if not scene or not scene["files"]:
        raise ValueError("The scene has no video file")
    file = scene["files"][0]
    config = data["configuration"]
    ffmpeg = find_ffmpeg(config["general"].get("ffmpegPath") or "", server)
    return file["path"], float(file["duration"] or 0), ffmpeg, plugin_settings(config)


def jpeg_at(ffmpeg: str, path: str, t: float, width: int) -> bytes:
    """The frame at ``t`` as a JPEG, ``width`` px wide at most."""
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-ss", f"{t:.3f}", "-i", path, "-frames:v", "1", "-an", "-sn",
        "-vf", f"scale='min({width},iw)':-2", "-q:v", "2", "-f", "image2pipe", "-vcodec", "mjpeg", "-",
    ]  # fmt: skip
    with ffmpeg_slot():
        result = subprocess.run(command, capture_output=True, timeout=FRAME_TIMEOUT_SECONDS, check=False)
    if not result.stdout.startswith(b"\xff\xd8"):
        raise ValueError(f"No frame at {t:.1f} s")
    return result.stdout


def ppm_frames(data: bytes) -> tuple[int, int, list[bytes]]:
    """The frames of a stream of PPM images (ffmpeg's ppm pipe) as (w, h,
    [RGB bytes, ...]); every frame has the first one's size."""
    frames, w, h, start = [], 0, 0, 0
    while start < len(data):
        fields = []
        while len(fields) < 4 and start < len(data):  # "P6", width, height, maxval
            while start < len(data) and data[start : start + 1].isspace():
                start += 1
            end = start
            while end < len(data) and not data[end : end + 1].isspace():
                end += 1
            fields.append(data[start:end])
            start = end
        if len(fields) < 4 or fields[0] != b"P6" or fields[3] != b"255":
            break
        fw, fh = int(fields[1]), int(fields[2])
        if frames and (fw, fh) != (w, h):
            break
        w, h = fw, fh
        pixels = data[start + 1 : start + 1 + w * h * 3]
        if len(pixels) != w * h * 3:
            break
        frames.append(pixels)
        start += 1 + w * h * 3
    return w, h, frames


def rgb_at(ffmpeg: str, path: str, t: float, height: int) -> tuple[int, int, bytes]:
    """The frame at ``t``, ``height`` px high at most, as (w, h, RGB bytes)."""
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-ss", f"{t:.3f}", "-i", path, "-frames:v", "1", "-an", "-sn",
        "-vf", f"scale=-2:'min({height},ih)'", "-f", "image2pipe", "-vcodec", "ppm", "-",
    ]  # fmt: skip
    with ffmpeg_slot():
        result = subprocess.run(command, capture_output=True, timeout=FRAME_TIMEOUT_SECONDS, check=False)
    w, h, frames = ppm_frames(result.stdout)
    if not frames:
        raise ValueError(f"No frame at {t:.1f} s")
    return w, h, frames[0]


def burst_at(ffmpeg: str, path: str, t: float, height: int) -> tuple[float, int, int, list[bytes]]:
    """The frames around ``t`` (BURST_SECONDS either side, BURST_FPS a second,
    ``height`` px high at most) as (time of the first, w, h, [RGB bytes])."""
    start = max(t - cover_grade.BURST_SECONDS, 0.0)
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-ss", f"{start:.2f}", "-i", path, "-t", f"{2 * cover_grade.BURST_SECONDS + 0.1:.2f}", "-an", "-sn",
        "-vf", f"fps={cover_grade.BURST_FPS},scale=-2:'min({height},ih)'", "-f", "image2pipe", "-vcodec", "ppm", "-",
    ]  # fmt: skip
    with ffmpeg_slot():
        result = subprocess.run(command, capture_output=True, timeout=FRAME_TIMEOUT_SECONDS, check=False)
    w, h, frames = ppm_frames(result.stdout)
    return start, w, h, frames


def jpeg_from_rgb(ffmpeg: str, rgb: bytes, w: int, h: int) -> bytes:
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-i", "-",
        "-frames:v", "1", "-q:v", "2", "-f", "image2pipe", "-vcodec", "mjpeg", "-",
    ]  # fmt: skip
    with ffmpeg_slot():
        result = subprocess.run(command, input=rgb, capture_output=True, timeout=FRAME_TIMEOUT_SECONDS, check=False)
    if not result.stdout.startswith(b"\xff\xd8"):
        raise ValueError("Couldn't encode the cover")
    return result.stdout


# ── picking ───────────────────────────────────────────────────────────────

_SESSION: dict = {}


class FilesMissing(ValueError):
    """The model or ONNX Runtime isn't on the server (yet)."""


class StillDownloading(FilesMissing):
    """The files are on their way: worth waiting for, not an error."""


class EnhanceDownloading(StillDownloading):
    """The enhance model is on its way (the other files are there)."""


def model_bytes(entry: dict) -> bytes:
    """A model, from a local temporary copy when there is one (plugin folders
    often sit on a network share)."""
    local = os.path.join(tempfile.gettempdir(), "auto-cover", entry["sha256"][:16] + ".onnx")
    with contextlib.suppress(OSError):
        if os.path.getsize(local) == entry["size"]:
            with open(local, "rb") as source:
                return source.read()
    with open(target_of(entry), "rb") as source:
        model = source.read()
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(local), mode=0o700, exist_ok=True)
        temporary = f"{local}.{os.getpid()}.tmp"
        with open(temporary, "wb") as out:
            out.write(model)
        os.replace(temporary, local)
    return model


def session(settings: dict, entry: dict = MODEL) -> ort_session.Session:
    threads = threads_setting(settings)
    key = (entry["id"], threads)
    if key not in _SESSION:
        runtime = RUNTIMES.get(platform_key() or "")
        if runtime is None:
            raise ValueError(f"Auto Cover can't run on this server ({sys.platform}, {platform.machine()})")
        verified = read_json(VERIFIED_PATH, {})
        if not all(file_ready(needed, verified) for needed in (*MODELS, runtime)):
            if settings.get("disableDownload") is True:
                raise FilesMissing("The model isn't downloaded: downloads are turned off in Auto Cover's settings")
            current = ensure()
            if current.get("error") and not current.get("downloading"):
                raise FilesMissing(f"{current['error']}; Auto Cover tries again in a few minutes")
            raise StillDownloading("The model is still downloading on the server")
        _SESSION[key] = ort_session.Session(target_of(runtime), model_bytes(entry), threads)
    return _SESSION[key]


def enhance_session(settings: dict) -> ort_session.Session:
    """The enhance model's session, starting its download the first time."""
    key = (ENHANCE["id"], threads_setting(settings))
    if key not in _SESSION:
        if not file_ready(ENHANCE, read_json(VERIFIED_PATH, {})):
            if settings.get("disableDownload") is True:
                raise FilesMissing("The enhance model isn't downloaded: downloads are turned off in Auto Cover's settings")
            current = ensure("enhance")
            if current.get("error") and not current.get("downloading"):
                raise FilesMissing(f"{current['error']}; Auto Cover tries again in a few minutes")
            raise EnhanceDownloading("The enhance model is still downloading on the server")
        session(settings)  # the runtime and the main models must be there too
        _SESSION[key] = ort_session.Session(target_of(RUNTIMES[platform_key()]), model_bytes(ENHANCE), key[1])
    return _SESSION[key]


def progress_path(scene_id: str) -> str:
    return os.path.join(PROGRESS_DIR, f"{scene_id}.json")


def preview_dir(scene_id: str) -> str:
    return os.path.join(PROGRESS_DIR, scene_id)


def pick_scene(scene_id: str, server: dict, fresh: bool = False) -> dict:
    """Score the scene and cache its best frames: {"duration", "picks": [{t,
    score, face}, ...]} best first. Frames scored before (for its preview,
    say) are reused unless ``fresh``."""
    path, duration, ffmpeg, settings = scene_info(scene_id, server)
    if duration < 2:
        raise ValueError("The scene is too short")
    scorer = session(settings)
    previews = preview_dir(scene_id)
    shutil.rmtree(previews, ignore_errors=True)
    os.makedirs(previews, exist_ok=True)

    def grab_at(t: float):
        # the same decode writes the picture the scene page's live view shows
        with ffmpeg_slot():
            return cover_engine.grab(ffmpeg, path, t, FRAME_TIMEOUT_SECONDS, os.path.join(previews, f"{t:.2f}.jpg"))

    def on_frame(done: int, total: int, frames: list[dict]) -> None:
        live = [
            {"t": f["t"], "value": v, "face": f["face"], "pref": f["pref"]}
            for f, v in zip(frames, cover_engine.ensemble(frames))
        ]
        write_json(progress_path(scene_id), {
            "done": done, "total": total, "duration": duration,
            "frames": [{"t": f["t"], "score": round(f["value"] + f["face"], 2)} for f in live],
            "top": [f["t"] for f in cover_engine.ranked(live, count=5)] if len(live) >= 3 else [],
            "updated_at": now(),
        })  # fmt: skip

    known = {} if fresh else stored_frames(scene_id, duration)
    try:
        frames = cover_engine.analyse(scorer, grab_at, duration, on_frame, known=known)
        store_frames(scene_id, duration, known)
        best = cover_engine.ranked(frames, count=5)
        for f in best:  # stats (for grading) aren't stored: score the five again
            if "stats" not in f:
                pixels = grab_at(f["t"])
                if pixels is None:
                    raise ValueError(f"Can't read the frame at {f['t']} s")
                f["stats"] = cover_engine.score_frame(scorer, pixels, f["t"], duration)["stats"]
    finally:
        with contextlib.suppress(OSError):
            os.remove(progress_path(scene_id))
        shutil.rmtree(previews, ignore_errors=True)
    if len(frames) < 3:
        raise ValueError("Too few usable frames in this scene")
    picks = [
        {"t": f["t"], "score": round(f["value"], 3), "face": round(f["face"], 3), "stats": [round(v, 6) for v in f["stats"]]}
        for f in best
    ]
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO picks (scene_id, model, duration_s, frames, updated_at) VALUES (?, ?, ?, ?, ?)",
            (scene_id, PICKS_KEY, duration, json.dumps(picks), now()),
        )
        connection.execute("DELETE FROM failure WHERE scene_id = ?", (scene_id,))
    return {"duration": duration, "picks": picks}


def without_stats(found: dict) -> dict:
    return {**found, "picks": [{k: v for k, v in pick.items() if k != "stats"} for pick in found["picks"]]}


def suggest(args: dict, server: dict) -> dict:
    """The scene page's request: the cached suggestions, or ones worked out now."""
    scene_id = str(args["scene_id"])
    known = None if args.get("force") else cached_picks(scene_id)
    if known:
        return without_stats(known)
    if args.get("peek"):
        return {"missing": True}
    try:
        return without_stats(pick_scene(scene_id, server, fresh=bool(args.get("force"))))
    except StillDownloading:
        return {"downloading": True, **status()}


LIVE_IMAGES = 16  # previews per progress reply; the page asks again for the rest


def scan_progress(args: dict) -> dict:
    """The live view of a running pick: frames scored so far with their
    current scores, the running top five, and previews of the frames from
    index ``since`` on (PNG data URLs)."""
    scene_id = str(args["scene_id"])
    state = read_json(progress_path(scene_id), {})
    since = max(0, int(args.get("since") or 0))
    images = {}
    for frame in state.get("frames", [])[since : since + LIVE_IMAGES]:
        with contextlib.suppress(OSError), open(os.path.join(preview_dir(scene_id), f"{frame['t']:.2f}.jpg"), "rb") as source:
            images[f"{frame['t']:.2f}"] = "data:image/jpeg;base64," + base64.b64encode(source.read()).decode()
    return {**state, "images": images}


def frame(args: dict, server: dict) -> dict:
    """One frame as a JPEG data URL, for the suggestions' thumbnails: as the
    cover would be (``cover``: the sharpest same moment, graded, kept for a
    moment so choosing it is instant; ``t_used`` says which frame that was),
    or the plain frame ``width`` px wide."""
    scene_id, t = str(args["scene_id"]), float(args["t"])
    used = t
    if args.get("cover"):
        data, used = cover_image(scene_id, t, server, keep=True)
    else:
        path, _, ffmpeg, _ = scene_info(scene_id, server)
        data = jpeg_at(ffmpeg, path, t, max(64, min(1280, int(args.get("width") or 480))))
    return {"image": "data:image/jpeg;base64," + base64.b64encode(data).decode(), "t_used": used}


# ── covers ────────────────────────────────────────────────────────────────

COVER_WIDTH = 1920  # covers without the grade
GRADED_DIR = os.path.join(DATA_DIR, "graded")
GRADED_KEEP_SECONDS = 24 * 3600


def stats_at(scene_id: str, t: float, path: str, ffmpeg: str, duration: float, settings: dict) -> list[float]:
    """The picker's 58 pixel statistics of the grid frame at ``t`` (they set
    the grade's levels): from the cached picks, else measured now."""
    for pick in (cached_picks(scene_id) or {}).get("picks", []):
        if abs(pick["t"] - t) < 0.01:
            return pick["stats"]
    with ffmpeg_slot():
        pixels = cover_engine.grab(ffmpeg, path, t, FRAME_TIMEOUT_SECONDS)
    if pixels is None:
        raise ValueError(f"No frame at {t:.1f} s")
    return cover_engine.score_frame(session(settings), pixels, t, duration)["stats"]


# Kept swaps and graded covers from before finishing was anchored on the
# scored frame (see finish_frame) aren't used again.
SWAP_KEY = f"{PERSON['id']}-anchored"


def graded_path(scene_id: str, t: float, enhance: bool = False) -> str:
    extra = f"-{ENHANCE['id']}" if enhance else ""
    return os.path.join(GRADED_DIR, f"{scene_id}-{t:.2f}-{GRADE['id']}-{SWAP_KEY}{extra}.jpg")


def prune_graded() -> None:
    cutoff = time.time() - GRADED_KEEP_SECONDS
    for old in glob.glob(os.path.join(GRADED_DIR, "*.jpg")):
        with contextlib.suppress(OSError):
            if os.path.getmtime(old) < cutoff:
                os.remove(old)


def known_swap(scene_id: str, t: float) -> tuple[float, float] | None:
    with contextlib.closing(cache()) as connection:
        row = connection.execute(
            "SELECT used_s, gain FROM swaps WHERE scene_id = ? AND time_s = ? AND model = ?",
            (scene_id, round(t, 2), SWAP_KEY),
        ).fetchone()
    return (row[0], row[1]) if row else None


def finish_frame(scene_id: str, t: float, path: str, ffmpeg: str, settings: dict) -> tuple[float, float, int, int, bytes, bytes]:
    """The sharpest same moment as the frame at ``t`` (see cover_grade):
    (time used, sharpness gain, w, h, RGB bytes, person map)."""
    # The frame as it was scored and shown (a seek straight to ``t``) is the
    # centre. On some files that seek lands on the next keyframe, seconds
    # past the burst's ``t``; then no burst frame is the same moment and the
    # frame stays as it is, rather than a sharper one of a different shot.
    w, h, rgb = rgb_at(ffmpeg, path, t, cover_grade.HEIGHT)
    start, bw, bh, burst = burst_at(ffmpeg, path, t, cover_grade.HEIGHT)
    if len(burst) < 3 or (bw, bh) != (w, h):  # the very end of a scene: just the frame
        start, burst = t, []
    frames = [*burst, rgb]
    times = [start + i / cover_grade.BURST_FPS for i in range(len(burst))] + [t]
    centre = len(frames) - 1
    best, gain, person = cover_grade.sharpest_frame(session(settings, PERSON), frames, w, h, centre)
    used = round(times[best], 2)
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO swaps (scene_id, time_s, model, used_s, gain) VALUES (?, ?, ?, ?, ?)",
            (scene_id, round(t, 2), SWAP_KEY, used, round(gain, 3)),
        )
    return used, gain, w, h, frames[best], person


def cover_image(scene_id: str, t: float, server: dict, keep: bool = False, enhance: bool = False) -> tuple[bytes, float]:
    """The cover made from the picked frame at ``t``: the sharpest same moment
    near it, graded and 720 px high, or as it is in the video when the grade
    is switched off. Returns the JPEG and the time of the frame used.
    ``keep`` holds a graded image on disk for a day (the scene page shows it,
    then may choose it). ``enhance`` runs the enhance model on the frame
    before the grade (not on ungraded covers)."""
    path, duration, ffmpeg, settings = scene_info(scene_id, server)
    if not 0 <= t <= duration:
        raise ValueError("The time lies outside the scene")
    known = known_swap(scene_id, t)
    if settings.get("rawCovers") is True:
        if not known:
            with finish_slot():
                known = finish_frame(scene_id, t, path, ffmpeg, settings)[:2]
        return jpeg_at(ffmpeg, path, known[0], COVER_WIDTH), known[0]
    if enhance:
        enhance_session(settings)  # before the slow work: it may still be downloading
    kept = graded_path(scene_id, t, enhance)
    if known:
        with contextlib.suppress(OSError), open(kept, "rb") as source:
            return source.read(), known[0]
    stats = stats_at(scene_id, t, path, ffmpeg, duration, settings)  # the picked frame's: they set the levels
    with finish_slot():
        used, _, w, h, rgb, person = finish_frame(scene_id, t, path, ffmpeg, settings)
        if enhance:
            rgb = cover_grade.enhance(enhance_session(settings), rgb, w, h)
        graded, _ = cover_grade.grade(session(settings, GRADE), rgb, w, h, stats, person)
        del person
    image = jpeg_from_rgb(ffmpeg, graded, w, h)
    if keep:
        os.makedirs(GRADED_DIR, exist_ok=True)
        prune_graded()
        temporary = f"{kept}.{os.getpid()}.tmp"
        with open(temporary, "wb") as out:
            out.write(image)
        os.replace(temporary, kept)
    return image, used


def current_cover(scene_id: str, server: dict) -> bytes | None:
    """The scene's cover as Stash serves it, or None when it has none."""
    if not has_cover(scene_id, server):
        return None
    request = urllib.request.Request(f"{base_url(server)}/scene/{scene_id}/screenshot")
    with open_stash(server, request, timeout=60) as response:
        return response.read()


def backup_cover(scene_id: str, server: dict) -> str | None:
    image = current_cover(scene_id, server)
    if not image:
        return None
    os.makedirs(BACKUP_DIR, exist_ok=True)
    name = f"{scene_id}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}-{hashlib.sha256(image).hexdigest()[:8]}.jpg"
    with open(os.path.join(BACKUP_DIR, name), "wb") as out:
        out.write(image)
    return name


def put_cover(scene_id: str, image: bytes, server: dict) -> None:
    data = "data:image/jpeg;base64," + base64.b64encode(image).decode()
    stash_query(server, UPDATE_COVER, {"id": scene_id, "image": data})


def set_cover_at(scene_id: str, t: float, server: dict, how: str, enhance: bool = False) -> dict:
    """Make the frame at ``t`` the scene's cover, keeping the old one."""
    image, used = cover_image(scene_id, t, server, keep=how == "chosen", enhance=enhance)
    backup = backup_cover(scene_id, server)
    put_cover(scene_id, image, server)
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT INTO covers (scene_id, time_s, backup, how, set_at) VALUES (?, ?, ?, ?, ?)",
            (scene_id, used, backup, how, now()),
        )
    return {"scene_id": scene_id, "t": used, "backup": backup is not None}


def log_choice(scene_id: str, t: float, source: str = "dialog") -> None:
    """Keep the suggestions the page showed and which one was chosen, best
    first with their scores: the choices are the data for learning which of
    close candidates the user prefers. ``source``: the scene page's dialog,
    the review page (a different frame) or kept (the review page's "Looks
    good": the first suggestion, which the library task set)."""
    known = cached_picks(scene_id)
    if not known:
        return
    frames = stored_frames(scene_id, known["duration"])
    shown = [
        {"t": p["t"], "score": p["score"], "face": p["face"], "pref": frames.get(round(p["t"], 2), {}).get("pref")}
        for p in known["picks"]
    ]
    rank = next((i + 1 for i, p in enumerate(shown) if abs(p["t"] - t) < 0.01), None)
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT INTO choices (scene_id, model, shown, chosen_t, chosen_rank, chosen_at, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (scene_id, PICKS_KEY, json.dumps(shown), t, rank, now(), source),
        )


def refinish(args: dict, server: dict) -> dict:
    """Make the scene's cover again from the same suggestion (after a fix to
    finishing); the old one is kept, the review page shows it again."""
    scene_id = str(args["scene_id"])
    with contextlib.closing(cache()) as connection:
        row = connection.execute("SELECT time_s, how FROM covers WHERE scene_id = ? ORDER BY id DESC LIMIT 1", (scene_id,)).fetchone()
    t = float(args["t"]) if "t" in args else None
    if t is None:
        known = cached_picks(scene_id)
        near = [p["t"] for p in (known or {}).get("picks", []) if row and abs(p["t"] - row[0]) <= cover_grade.BURST_SECONDS + 0.01]
        if not near:
            raise ValueError("No suggestion matches this scene's cover")
        t = min(near, key=lambda n: abs(n - row[0]))
    return set_cover_at(scene_id, t, server, row[1] if row else "chosen")


def mark_reviewed(scene_id: str, verdict: str) -> None:
    """The review page's verdict on the scene's cover: kept, picked or restored."""
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO reviews (scene_id, verdict, reviewed_at) VALUES (?, ?, ?)", (scene_id, verdict, now())
        )


def keep(args: dict) -> dict:
    """The review page's "Looks good": the cover stays, and that counts as
    choosing the suggestion it was made from."""
    scene_id = str(args["scene_id"])
    known = cached_picks(scene_id)
    with contextlib.closing(cache()) as connection:
        row = connection.execute("SELECT time_s FROM covers WHERE scene_id = ? ORDER BY id DESC LIMIT 1", (scene_id,)).fetchone()
    # the suggestion the cover now is (it may be one chosen since; its frame
    # may be a sharper one up to a burst away)
    near = [p["t"] for p in (known or {}).get("picks", []) if row and abs(p["t"] - row[0]) <= cover_grade.BURST_SECONDS + 0.01]
    if near:
        with contextlib.suppress(Exception):
            log_choice(scene_id, min(near, key=lambda t: abs(t - row[0])), "kept")
    mark_reviewed(scene_id, "kept")
    return {"scene_id": scene_id, "verdict": "kept"}


def set_cover(args: dict, server: dict) -> dict:
    """The scene page's choice; with ``enhance``, the answer is
    ``{"downloading": ...}`` while the enhance model is still on its way."""
    scene_id, t = str(args["scene_id"]), float(args["t"])
    try:
        done = set_cover_at(scene_id, t, server, "chosen", enhance=bool(args.get("enhance")))
    except EnhanceDownloading:
        return {"downloading": True, **status("enhance")}
    review = bool(args.get("review"))
    with contextlib.suppress(Exception):  # the log must never cost the user their cover
        log_choice(scene_id, t, "review" if review else "dialog")
    if review:
        mark_reviewed(scene_id, "picked")
    return done


def restore(args: dict, server: dict) -> dict:
    """Put back the cover the scene had before Auto Cover last set one, or,
    with ``original`` (the review page), the one it had before Auto Cover
    first changed it."""
    scene_id = str(args["scene_id"])
    original = bool(args.get("original"))
    with contextlib.closing(cache()) as connection:
        row = connection.execute(
            f"SELECT id, backup FROM covers WHERE scene_id = ? ORDER BY id {'ASC' if original else 'DESC'} LIMIT 1", (scene_id,)
        ).fetchone()
    if row is None:
        raise ValueError("Auto Cover hasn't changed this scene's cover")
    if not row[1]:
        raise ValueError("The scene had no cover before Auto Cover set one")
    with open(os.path.join(BACKUP_DIR, row[1]), "rb") as source:
        put_cover(scene_id, source.read(), server)
    with contextlib.closing(cache()) as connection, connection:
        if original:
            connection.execute("DELETE FROM covers WHERE scene_id = ?", (scene_id,))
            connection.execute(
                "INSERT OR REPLACE INTO reviews (scene_id, verdict, reviewed_at) VALUES (?, 'restored', ?)", (scene_id, now())
            )
        else:
            connection.execute("DELETE FROM covers WHERE id = ?", (row[0],))
    return {"scene_id": scene_id, "restored": row[1]}


def history(args: dict) -> dict:
    """Whether Auto Cover set this scene's cover (so the page can offer Restore)."""
    scene_id = str(args["scene_id"])
    if not os.path.isfile(CACHE_PATH):
        return {"changed": False}
    with contextlib.closing(cache()) as connection:
        row = connection.execute(
            "SELECT time_s, backup, how, set_at FROM covers WHERE scene_id = ? ORDER BY id DESC LIMIT 1",
            (scene_id,),
        ).fetchone()
    if row is None:
        return {"changed": False}
    return {"changed": True, "t": row[0], "restorable": bool(row[1]), "how": row[2], "set_at": row[3]}


REVIEW_PAGE = 24
# By how Auto Cover first changed the scene, so a bulk cover you replace on
# the review page stays under "Set automatically".
FIRST_HOW = "(SELECT how FROM covers WHERE scene_id = c.scene_id ORDER BY id LIMIT 1)"
REVIEW_KINDS = {"all": "", "bulk": f"AND {FIRST_HOW} IN ('missing', 'default')", "chosen": f"AND {FIRST_HOW} = 'chosen'"}
VERDICT = "(SELECT verdict FROM reviews r WHERE r.scene_id = c.scene_id AND r.reviewed_at >= c.set_at)"


def changes(args: dict) -> dict:
    """The review page: the scenes whose cover Auto Cover set, newest first,
    each with its latest change and whether the cover it had before Auto
    Cover first changed it can be put back; ``kind`` bulk (the library tasks
    and the new-scene hook) or chosen (on the scene page), by how it was
    first changed; ``todo``: only those not reviewed since."""
    where = REVIEW_KINDS.get(args.get("kind") or "all", "")
    if args.get("todo"):  # only the ones not reviewed since their cover was set
        where += f" AND {VERDICT} IS NULL"
    page = max(1, int(args.get("page") or 1))
    if not os.path.isfile(CACHE_PATH):
        return {"total": 0, "page": page, "per_page": REVIEW_PAGE, "items": []}
    latest = f"FROM covers c WHERE c.id = (SELECT MAX(id) FROM covers WHERE scene_id = c.scene_id) {where}"
    with contextlib.closing(cache()) as connection:
        total = connection.execute(f"SELECT COUNT(*) {latest}").fetchone()[0]
        rows = connection.execute(
            "SELECT scene_id, time_s, (SELECT backup FROM covers WHERE scene_id = c.scene_id ORDER BY id LIMIT 1), how, set_at,"
            f" (SELECT COUNT(*) FROM covers WHERE scene_id = c.scene_id), {VERDICT}, {FIRST_HOW} {latest} ORDER BY c.id DESC LIMIT ? OFFSET ?",
            (REVIEW_PAGE, (page - 1) * REVIEW_PAGE),
        ).fetchall()
    items = [{"scene_id": r[0], "t": r[1], "restorable": bool(r[2]), "how": r[3], "set_at": r[4], "changes": r[5], "verdict": r[6], "origin": r[7]} for r in rows]
    return {"total": total, "page": page, "per_page": REVIEW_PAGE, "items": items}


def old_cover(args: dict) -> dict:
    """The cover the scene had before Auto Cover first changed it, as a data URL."""
    scene_id = str(args["scene_id"])
    with contextlib.closing(cache()) as connection:
        row = connection.execute(
            "SELECT backup FROM covers WHERE scene_id = ? ORDER BY id LIMIT 1", (scene_id,)
        ).fetchone()
    if not row or not row[0]:
        return {"image": None}
    with open(os.path.join(BACKUP_DIR, row[0]), "rb") as source:
        return {"image": "data:image/jpeg;base64," + base64.b64encode(source.read()).decode()}


# ── background ────────────────────────────────────────────────────────────


def lower_priority() -> None:
    with contextlib.suppress(AttributeError, OSError):
        os.nice(10)


def progress(fraction: float, message: str | None = None) -> None:
    """Stash's plugin log protocol: task progress and info lines on stderr."""
    if message:
        sys.stderr.write(f"\x01i\x02{message}\n")
    sys.stderr.write(f"\x01p\x02{max(0.0, min(1.0, fraction)):.4f}\n")
    sys.stderr.flush()


def has_cover(scene_id: str, server: dict) -> bool:
    found = stash_query(server, HAS_NO_COVER_QUERY, {"id": int(scene_id)})["findScenes"]["count"]
    return found == 0


def scene_ids(server: dict, query: str) -> list[str]:
    found_ids: list[str] = []
    page = 1
    while True:
        found = stash_query(server, query, {"page": page})["findScenes"]
        found_ids += [scene["id"] for scene in found["scenes"]]
        if not found["scenes"] or len(found_ids) >= found["count"]:
            return found_ids
        page += 1


# Stash makes a scene's own cover from the frame at 20 % of its length (at the
# video's size). Stash keeps no note of where a cover came from, so a cover
# that is that frame counts as Stash's default; anything else (scraped,
# uploaded, set by hand or by Auto Cover) is left alone.
DEFAULT_COVER_AT = 0.2
DEFAULT_MATCH = 0.98  # correlation of 64 x 36 grey thumbnails


def grey_thumb(ffmpeg: str, source: list[str], data: bytes | None = None) -> list[float] | None:
    """A 64 x 36 grey thumbnail of the first frame of ``source`` (ffmpeg input
    arguments), zero mean and unit length, or None."""
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1", *source,
        "-frames:v", "1", "-an", "-sn", "-vf", "scale=64:36:flags=area,format=gray", "-f", "rawvideo", "-",
    ]  # fmt: skip
    with ffmpeg_slot():
        result = subprocess.run(command, input=data, capture_output=True, timeout=FRAME_TIMEOUT_SECONDS, check=False)
    if len(result.stdout) != 64 * 36:
        return None
    mean = sum(result.stdout) / len(result.stdout)
    values = [v - mean for v in result.stdout]
    norm = sum(v * v for v in values) ** 0.5
    return [v / norm for v in values] if norm > 1e-6 else None


def is_default_cover(scene_id: str, image: bytes, server: dict) -> bool:
    """Whether ``image``, the scene's cover, is the one Stash made itself.
    The verdict is kept per cover, so a scene is checked again only once its
    cover changes."""
    digest = hashlib.sha256(image).hexdigest()
    with contextlib.closing(cache()) as connection:
        row = connection.execute("SELECT cover_sha, is_default FROM default_check WHERE scene_id = ?", (scene_id,)).fetchone()
    if row and row[0] == digest:
        return bool(row[1])
    path, duration, ffmpeg, _ = scene_info(scene_id, server)
    cover = grey_thumb(ffmpeg, ["-f", "image2pipe", "-i", "-"], image)
    frame = grey_thumb(ffmpeg, ["-ss", f"{duration * DEFAULT_COVER_AT:.3f}", "-i", path])
    verdict = bool(cover and frame and sum(a * b for a, b in zip(cover, frame)) >= DEFAULT_MATCH)
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO default_check (scene_id, cover_sha, is_default) VALUES (?, ?, ?)",
            (scene_id, digest, int(verdict)),
        )
    return verdict


def cover_scene(scene_id: str, server: dict, replace_default: bool) -> str:
    """Pick and set the best frame for a scene that has no cover, or (with
    ``replace_default``) only Stash's own one. Returns what happened; a
    failure is recorded, not raised (except missing files)."""
    try:
        image = current_cover(scene_id, server)
        if image is not None and not (replace_default and is_default_cover(scene_id, image, server)):
            return "has cover"
        known = cached_picks(scene_id) or pick_scene(scene_id, server)
        set_cover_at(scene_id, known["picks"][0]["t"], server, "missing" if image is None else "default")
        return "covered"
    except Exception as error:
        if isinstance(error, FilesMissing) or "can't run" in str(error):
            raise
        with contextlib.closing(cache()) as connection, connection:
            connection.execute(
                "INSERT OR REPLACE INTO failure (scene_id, model, error, failed_at) VALUES (?, ?, ?, ?)",
                (scene_id, MODEL["id"], str(error)[:500], now()),
            )
        return "failed"


def failed_ids() -> set[str]:
    if not os.path.isfile(CACHE_PATH):
        return set()
    with contextlib.closing(cache()) as connection:
        rows = connection.execute("SELECT scene_id FROM failure WHERE model = ?", (MODEL["id"],)).fetchall()
    return {row[0] for row in rows}


def library_task(args: dict, server: dict) -> dict:
    """Tasks → Generate missing covers (every scene without a cover) or
    Replace default covers (also every scene with Stash's own cover): newest
    first, one at a time at low priority. Stopping it loses nothing."""
    lower_priority()
    replace = args.get("op") == "defaults"
    failed = failed_ids()
    todo = [scene_id for scene_id in scene_ids(server, ALL_QUERY if replace else MISSING_QUERY) if scene_id not in failed]
    covered = errors = 0
    started = time.monotonic()
    what = "scenes to check" if replace else "scenes without a cover"
    progress(0, f"Auto Cover: {len(todo)} {what}")
    for n, scene_id in enumerate(todo, 1):
        did = cover_scene(scene_id, server, replace)
        covered += did == "covered"
        errors += did == "failed"
        rate = (time.monotonic() - started) / n
        progress(n / len(todo), f"Auto Cover: {n}/{len(todo)} scenes, {covered} covered, {rate:.0f} s each")
    if covered:
        progress(1, f"Auto Cover: {covered} covers set; review them at /plugins/auto-cover")
    elif not todo and not replace:
        progress(1, "Auto Cover: every scene has a cover; Replace default covers also swaps the ones Stash made itself")
    return {"covered": covered, "failed": errors, "total": len(todo)}


# ── previews ───────────────────────────────────────────────────────────────


def file_sha(path: str) -> str | None:
    try:
        with open(path, "rb") as source:
            return hashlib.sha256(source.read()).hexdigest()
    except OSError:
        return None


# Settled by blind A/B reviews of fresh scenes: clips placed freely (not one
# per even window) and a bonus for a clear face both won.
PREVIEW_FACE_WEIGHT = 1.0  # how much a clear face counts in preview moments
FREE_PREVIEWS = True  # clips anywhere, not one per window (see cover_media.preview_starts)


def score_times(scene_id: str, path: str, ffmpeg: str, duration: float, settings: dict, times: list[float], on_frame=None) -> dict:
    """The cover model's ensemble score plus PREVIEW_FACE_WEIGHT x its face
    score at each of ``times`` (usable frames only): {round(t, 3): score}.
    Frames scored before (for the cover, say) aren't scored again."""
    scorer = session(settings)

    def grab_at(t: float):
        with ffmpeg_slot():
            return cover_engine.grab(ffmpeg, path, t, FRAME_TIMEOUT_SECONDS)

    known = stored_frames(scene_id, duration)
    frames = cover_engine.analyse(scorer, grab_at, duration, times=times, known=known, on_frame=on_frame)
    store_frames(scene_id, duration, known)
    return {round(f["t"], 3): f["value"] + PREVIEW_FACE_WEIGHT * f["face"] for f in frames}


def preview_scores(scene_id: str, path: str, ffmpeg: str, duration: float, settings: dict, general: dict, progress=None) -> dict:
    """Scores for choosing clips: the cover's 10 s grid first, then more
    moments around the promising ones (about half the frames of an even
    fine grid for nearly the same choice)."""
    coarse = cover_media.coarse_times(cover_engine.grid_times(duration), duration, general)
    report = progress.scoring if progress else None
    scores = score_times(scene_id, path, ffmpeg, duration, settings, coarse, report and (lambda *a: report("scoring", *a)))
    fine = cover_media.refine_times(duration, general, scores, FREE_PREVIEWS)
    if not fine:
        return scores
    return score_times(scene_id, path, ffmpeg, duration, settings, coarse + fine, report and (lambda *a: report("refining", *a)))


class PreviewProgress:
    """What a running preview job is doing, for the scene page: a JSON file
    the page polls (see preview_progress). Writes are throttled except when
    the stage changes."""

    def __init__(self, scene_id: str, duration: float, general: dict):
        self.path = os.path.join(PROGRESS_DIR, f"preview-{scene_id}.json")
        self.state = {
            "duration": duration, "clip": cover_media.clip_length(general), "stage": "starting", "done": 0, "total": 0,
            "scores": [], "stash": cover_media.stash_starts(duration, general), "starts": [], "cuts": [], "started_at": time.time(),
        }  # fmt: skip
        self.written = 0.0
        self.update(stage="starting")

    def update(self, **values) -> None:
        stage_changed = values.get("stage") not in (None, self.state["stage"])
        self.state.update(values)
        if stage_changed or time.time() - self.written >= 0.5 or values.get("stage") == "starting":
            self.state["updated_at"] = time.time()
            write_json(self.path, self.state)
            self.written = time.time()

    def scoring(self, stage: str, done: int, total: int, frames: list) -> None:
        if time.time() - self.written < 0.5 and done < total and stage == self.state["stage"]:
            return
        values = cover_engine.ensemble(frames)
        scores = [[round(f["t"], 2), round(v + PREVIEW_FACE_WEIGHT * f["face"], 3)] for f, v in zip(frames, values)]
        self.update(stage=stage, done=done, total=total, scores=scores)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            os.remove(self.path)


PREVIEW_BACKUP_DIR = os.path.join(DATA_DIR, "preview_backup")


def preview_target(scene_id: str, server: dict) -> dict | str:
    """What improving the scene's preview works with, or why it can't."""
    data = stash_query(server, PREVIEW_QUERY, {"id": scene_id})
    scene, general = data["findScene"], data["configuration"]["general"]
    if not scene or not scene["files"]:
        return "no file"
    file = scene["files"][0]
    duration = float(file["duration"] or 0)
    if duration <= 0:
        return "no file"
    kind = "md5" if (general.get("videoFileNamingAlgorithm") or "").upper() == "MD5" else "oshash"
    name = next((f["value"] for f in file["fingerprints"] if f["type"] == kind), None)
    generated = general.get("generatedPath") or ""
    if not name or not generated:
        return "not ready"  # an MD5 comes after the scan
    with contextlib.closing(cache()) as connection:
        row = connection.execute("SELECT name, model, files FROM previews WHERE scene_id = ?", (scene_id,)).fetchone()
    paths = cover_media.stash_files(generated, name)
    return {
        "data": data, "general": general, "path": file["path"], "duration": duration, "name": name, "paths": paths,
        "done": json.loads(row[2]) if row and row[0] == name and row[1] == MODEL["id"] else {},
        "backup": {k: os.path.join(PREVIEW_BACKUP_DIR, scene_id, os.path.basename(p)) for k, p in paths.items()},
    }  # fmt: skip


def remember_preview(scene_id: str, name: str, files: dict) -> None:
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO previews (scene_id, name, model, files, done_at) VALUES (?, ?, ?, ?, ?)",
            (scene_id, name, MODEL["id"], json.dumps(files), now()),
        )


def choose_starts(scene_id: str, target: dict, current: str | None, server: dict, progress=None):
    """The clip starts (and clip length, None for Stash's) for the scene, or
    a reason it keeps Stash's preview: remembered moments when there are
    some, else scored and chosen now."""
    general, path, duration, done = (target[k] for k in ("general", "path", "duration", "done"))
    ffmpeg = find_ffmpeg(general.get("ffmpegPath") or "", server)
    if not cover_media.previews_apply(duration, general):
        if current is not None:
            return "left to Stash"
        whole = cover_media.whole_scene(duration, general)
        return ([0.0] if whole else cover_media.stash_starts(duration, general)), (duration if whole else None)
    if done.get("starts"):
        return done["starts"], None
    settings = {**plugin_settings(target["data"]["configuration"]), **general}
    scores = preview_scores(scene_id, path, ffmpeg, duration, settings, general, progress)
    looked = []

    def cuts_at(at: float) -> list[float]:
        found = cover_media.cuts_near(ffmpeg, path, at)
        if progress:
            looked.append(at)
            progress.update(stage="cuts", done=len(looked), total=0, cuts=sorted({*progress.state["cuts"], *(round(c, 2) for c in found)}))
        return found

    if progress:
        first = cover_media.preview_starts(duration, general, sorted(scores), scores, FREE_PREVIEWS)
        progress.update(stage="choosing", starts=[round(t, 2) for t in first])
    starts = cover_media.preview_plan(duration, general, scores, FREE_PREVIEWS, cuts_at)
    if progress:
        progress.update(starts=[round(t, 2) for t in starts])
    return starts, None


def build_preview_files(target: dict, starts: list[float], clip, has_webp: bool, work: str, server: dict, progress=None) -> dict:
    """The preview (and, with ``has_webp``, its animated image) in ``work``."""
    general = target["general"]
    ffmpeg = find_ffmpeg(general.get("ffmpegPath") or "", server)
    on_clip = (lambda done, total: progress.update(stage="encoding", done=done, total=total)) if progress else None
    with finish_slot():
        files = {"preview": cover_media.build_preview(ffmpeg, target["path"], starts, general, work, clip, on_clip)}
        if has_webp:
            if progress:
                progress.update(stage="animating", done=0, total=0)
            files["webp"] = cover_media.build_webp(ffmpeg, files["preview"], work)
    return files


def keep_stash_files(scene_id: str, target: dict, current: str | None) -> None:
    """Keep Stash's own files (not ones Auto Cover wrote) for restore_preview."""
    if current is None or current == target["done"].get("preview"):
        return
    for k, p in target["paths"].items():
        if os.path.isfile(p):
            os.makedirs(os.path.dirname(target["backup"][k]), exist_ok=True)
            shutil.copyfile(p, target["backup"][k])


def improve_preview(scene_id: str, server: dict, keep: bool = False) -> str:
    """Make the scene's preview video (and, where Stash has made one, its
    animated image) from the best moments (see cover_media): in place of
    Stash's, or from scratch where there is none. Scenes too short for a
    choice get Stash's own preview, from scratch only. What was written is
    remembered: a later run leaves it alone, or, if Stash made its own again,
    writes the same moments again without rescoring. A preview put back with
    restore_preview is left alone too, unless ``keep``, which also keeps
    Stash's files for restore_preview. Returns what happened."""
    target = preview_target(scene_id, server)
    if isinstance(target, str):
        return target
    paths, done = target["paths"], target["done"]
    current = file_sha(paths["preview"])
    if done.get("kept") and keep:
        done = target["done"] = {}
    if done and current == done.get("preview"):
        return "done"
    chosen = choose_starts(scene_id, target, current, server)
    if isinstance(chosen, str):
        return chosen
    starts, clip = chosen
    if keep:
        keep_stash_files(scene_id, target, current)
    work = cover_media.scratch()
    try:
        files = build_preview_files(target, starts, clip, os.path.isfile(paths["webp"]), work, server)
        if "webp" in files:
            cover_media.replace(files["webp"], paths["webp"])
        cover_media.replace(files["preview"], paths["preview"])
    finally:
        shutil.rmtree(work, ignore_errors=True)
    remember_preview(scene_id, target["name"], {"starts": starts, "preview": file_sha(paths["preview"])})
    if done:
        return "rewritten"
    return "improved" if current is not None else "made"


# ── the scene page: a draft to compare before it replaces anything ──

PREVIEW_DRAFT_DIR = os.path.join(DATA_DIR, "preview_draft")


def draft_dir(scene_id: str) -> str:
    return os.path.join(PREVIEW_DRAFT_DIR, scene_id)


def current_draft(scene_id: str, name: str) -> dict | None:
    meta = read_json(os.path.join(draft_dir(scene_id), "draft.json"), None)
    if not meta or meta.get("name") != name or not os.path.isfile(os.path.join(draft_dir(scene_id), "preview.mp4")):
        return None
    return meta


def draft_preview(args: dict, server: dict) -> dict:
    """Make the new preview beside the current one (nothing is replaced;
    preview_apply puts it in place), reporting progress as it goes."""
    scene_id = str(args["scene_id"])
    target = preview_target(scene_id, server)
    if isinstance(target, str):
        return {"did": target, **preview_state(args, server)}
    os.makedirs(PROGRESS_DIR, exist_ok=True)
    with open(os.path.join(PROGRESS_DIR, f"preview-{scene_id}.lock"), "a+b") as handle:
        if not try_lock(handle):
            return {"did": "running", **preview_state(args, server)}
        paths = target["paths"]
        current = file_sha(paths["preview"])
        if target["done"].get("kept") or current != target["done"].get("preview"):
            target["done"] = {k: v for k, v in target["done"].items() if k == "starts" and not target["done"].get("kept")}
        progress = PreviewProgress(scene_id, target["duration"], target["general"])
        try:
            chosen = choose_starts(scene_id, target, current, server, progress)
            if isinstance(chosen, str):
                return {"did": chosen, **preview_state(args, server)}
            starts, clip = chosen
            work = cover_media.scratch()
            try:
                files = build_preview_files(target, starts, clip, os.path.isfile(paths["webp"]), work, server, progress)
                shutil.rmtree(draft_dir(scene_id), ignore_errors=True)
                os.makedirs(draft_dir(scene_id))
                for k, f in files.items():
                    shutil.copyfile(f, os.path.join(draft_dir(scene_id), os.path.basename(paths[k]).replace(target["name"], k)))
                write_json(os.path.join(draft_dir(scene_id), "draft.json"),
                           {"name": target["name"], "starts": starts, "base": current, "made_at": now(),
                            "seconds": round(time.time() - progress.state["started_at"]),
                            "scores": progress.state["scores"], "cuts": progress.state["cuts"]})  # fmt: skip
            finally:
                shutil.rmtree(work, ignore_errors=True)
        finally:
            progress.close()
    return {"did": "drafted", **preview_state(args, server)}


def preview_progress(args: dict) -> dict:
    state = read_json(os.path.join(PROGRESS_DIR, f"preview-{args['scene_id']}.json"), None)
    if not state or time.time() - state.get("updated_at", 0) > 300:
        return {"running": False}
    return {"running": True, **state}


def draft_video(args: dict, server: dict) -> dict:
    """The draft preview as a data URL, for the page to play beside Stash's."""
    scene_id = str(args["scene_id"])
    target = preview_target(scene_id, server)
    if isinstance(target, str) or not current_draft(scene_id, target["name"]):
        raise ValueError("There is no new preview to show")
    with open(os.path.join(draft_dir(scene_id), "preview.mp4"), "rb") as source:
        video = "data:video/mp4;base64," + base64.b64encode(source.read()).decode()
    general, duration = target["general"], target["duration"]
    meta = current_draft(scene_id, target["name"])
    return {
        "video": video, "starts": meta["starts"], "scores": meta.get("scores", []), "cuts": meta.get("cuts", []), "duration": duration,
        "clip": cover_media.clip_length(general), "stash": cover_media.stash_starts(duration, general),
    }  # fmt: skip


def apply_preview(args: dict, server: dict) -> dict:
    """Put the draft in place of the current preview (Stash's kept for
    restore_preview)."""
    scene_id = str(args["scene_id"])
    target = preview_target(scene_id, server)
    meta = None if isinstance(target, str) else current_draft(scene_id, target["name"])
    if not meta:
        raise ValueError("There is no new preview to use")
    paths, folder = target["paths"], draft_dir(scene_id)
    keep_stash_files(scene_id, target, file_sha(paths["preview"]))
    webp = os.path.join(folder, "webp.webp")
    if os.path.isfile(webp) and os.path.isfile(paths["webp"]):
        cover_media.replace(webp, paths["webp"])
    cover_media.replace(os.path.join(folder, "preview.mp4"), paths["preview"])
    remember_preview(scene_id, target["name"], {"starts": meta["starts"], "preview": file_sha(paths["preview"])})
    shutil.rmtree(folder, ignore_errors=True)
    return preview_state(args, server)


def discard_preview(args: dict, server: dict) -> dict:
    shutil.rmtree(draft_dir(str(args["scene_id"])), ignore_errors=True)
    return preview_state(args, server)


def preview_state(args: dict, server: dict) -> dict:
    """The scene page's view: is the preview Auto Cover's, can Stash's be put
    back, is there a draft to compare, is one being made."""
    scene_id = str(args["scene_id"])
    target = preview_target(scene_id, server)
    if isinstance(target, str):
        return {"available": False, "reason": target}
    current = file_sha(target["paths"]["preview"])
    ours = bool(target["done"]) and not target["done"].get("kept") and current == target["done"].get("preview")
    draft = current_draft(scene_id, target["name"])
    return {
        "available": True, "exists": current is not None, "ours": ours,
        "restorable": ours and os.path.isfile(target["backup"]["preview"]),
        "draft": bool(draft), "draft_seconds": (draft or {}).get("seconds"),
        "running": preview_progress({"scene_id": scene_id})["running"],
    }  # fmt: skip


def restore_preview(args: dict, server: dict) -> dict:
    """Put Stash's own preview (kept when a new one went in from the scene
    page) back, and leave it be from then on (the page can improve it
    again)."""
    scene_id = str(args["scene_id"])
    target = preview_target(scene_id, server)
    if isinstance(target, str) or not os.path.isfile(target["backup"]["preview"]):
        raise ValueError("There is no earlier preview to put back")
    for k, p in target["paths"].items():
        if os.path.isfile(target["backup"][k]):
            cover_media.replace(target["backup"][k], p)
    shutil.rmtree(os.path.join(PREVIEW_BACKUP_DIR, scene_id), ignore_errors=True)
    remember_preview(scene_id, target["name"], {"preview": file_sha(target["paths"]["preview"]), "kept": True})
    return preview_state(args, server)


def previews_task(args: dict, server: dict) -> dict:
    """Tasks → Improve previews: every scene, newest first, at low priority.
    Finished ones cost nothing on a later run; stopping it loses nothing."""
    lower_priority()
    todo = scene_ids(server, ALL_QUERY)
    counts: dict = {}
    started = time.monotonic()
    progress(0, f"Auto Cover: {len(todo)} scenes to check")
    for n, scene_id in enumerate(todo, 1):
        try:
            did = improve_preview(scene_id, server)
        except FilesMissing:
            raise
        except Exception as error:  # one bad file mustn't stop the library
            did = "failed"
            progress((n - 1) / len(todo), f"Auto Cover: scene {scene_id}: {error}")
        counts[did] = counts.get(did, 0) + 1
        rate = (time.monotonic() - started) / n
        progress(n / len(todo), f"Auto Cover: {n}/{len(todo)} scenes, {rate:.0f} s each")
    return {"total": len(todo), **counts}


def hook(args: dict, server: dict) -> dict:
    """Scene.Create.Post: when switched on, queue the new scene; the worker
    covers it if, when its turn comes, it has no cover or Stash's own, and
    makes its preview."""
    scene_id = str((args.get("hookContext") or {}).get("id") or "")
    if not scene_id:
        return {}
    settings = settings_now(server)
    covers, previews = settings.get("coverNewScenes") is True, settings.get("improvePreviews") is True
    if not (covers or previews) or not status()["ready"]:
        return {"queued": False}
    with contextlib.closing(cache()) as connection, connection:
        if covers:
            connection.execute("INSERT OR IGNORE INTO pending (scene_id, added_at) VALUES (?, ?)", (scene_id, now()))
        if previews:
            connection.execute(
                "INSERT OR IGNORE INTO preview_pending (scene_id, due_at) VALUES (?, ?)",
                (scene_id, time.time() + WORKER_DELAY_SECONDS),
            )
    start_worker(server)
    return {"queued": True}


def start_worker(server: dict) -> None:
    """A detached worker unless one holds the lock. The connection details go
    over stdin, so the session cookie never touches the disk."""
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(WORKER_LOCK_PATH, "a+b") as handle:
        if not try_lock(handle):
            return
    child = detached(["worker"], stdin=subprocess.PIPE)
    child.stdin.write(json.dumps(server).encode())
    child.stdin.close()


# A new scene's cover is made by the scan after the scene is created; give the
# scan time to finish before deciding the scene has none.
WORKER_DELAY_SECONDS = 60


# A preview job looks again after PREVIEW_RETRY_SECONDS, at most PREVIEW_TRIES
# times: when the scene wasn't ready (no MD5 yet), and once more after writing,
# in case a Generate that was already running put Stash's own back.
PREVIEW_RETRY_SECONDS = 600
PREVIEW_TRIES = 18
PREVIEW_FINAL = {"done", "no file", "left to Stash", "failed"}


def next_preview(connection) -> tuple[str | None, float | None]:
    """The preview job that is due, or how long until the next one."""
    row = connection.execute("SELECT scene_id, due_at FROM preview_pending ORDER BY due_at LIMIT 1").fetchone()
    if row is None:
        return None, None
    return (row[0], None) if row[1] <= time.time() else (None, row[1] - time.time())


def worker() -> None:
    server = json.loads(sys.stdin.read() or "{}")
    lower_priority()
    with open(WORKER_LOCK_PATH, "a+b") as handle:
        if not try_lock(handle):
            return
        time.sleep(WORKER_DELAY_SECONDS)
        while True:
            with contextlib.closing(cache()) as connection:
                row = connection.execute(
                    "SELECT scene_id FROM pending ORDER BY priority DESC, added_at LIMIT 1"
                ).fetchone()
                job, wait = next_preview(connection)
            if row is not None:
                try:
                    cover_scene(row[0], server, replace_default=True)
                except FilesMissing:
                    return
                with contextlib.closing(cache()) as connection, connection:
                    connection.execute("DELETE FROM pending WHERE scene_id = ?", (row[0],))
                continue
            if job is not None:
                try:
                    did = improve_preview(job, server)
                except FilesMissing:
                    return
                except Exception:
                    did = "failed"
                with contextlib.closing(cache()) as connection, connection:
                    if did in PREVIEW_FINAL:
                        connection.execute("DELETE FROM preview_pending WHERE scene_id = ?", (job,))
                    else:
                        connection.execute(
                            "UPDATE preview_pending SET tries = tries + 1, due_at = ? WHERE scene_id = ?",
                            (time.time() + PREVIEW_RETRY_SECONDS, job),
                        )
                        connection.execute("DELETE FROM preview_pending WHERE scene_id = ? AND tries >= ?", (job, PREVIEW_TRIES))
                continue
            if wait is None:
                return
            time.sleep(min(wait, PREVIEW_RETRY_SECONDS))


OPERATIONS = {
    "status": lambda args, server: status(),
    "ensure": lambda args, server: ensure(),
    "suggest": suggest,
    "progress": lambda args, server: scan_progress(args),
    "frame": frame,
    "set": set_cover,
    "restore": restore,
    "history": lambda args, server: history(args),
    "changes": lambda args, server: changes(args),
    "old_cover": lambda args, server: old_cover(args),
    "keep": lambda args, server: keep(args),
    "refinish": refinish,
    "library": library_task,
    "defaults": library_task,
    "previews": previews_task,
    "preview": lambda args, server: {"did": improve_preview(str(args["scene_id"]), server, keep=True), **preview_state(args, server)},
    "preview_state": preview_state,
    "preview_draft": draft_preview,
    "preview_progress": lambda args, server: preview_progress(args),
    "preview_draft_video": draft_video,
    "preview_apply": apply_preview,
    "preview_discard": discard_preview,
    "preview_restore": restore_preview,
    "hook": hook,
}


def main() -> None:
    if len(sys.argv) > 2 and sys.argv[2] == "download":
        download(sys.argv[3] if len(sys.argv) > 3 else "main")
        return
    if len(sys.argv) > 2 and sys.argv[2] == "worker":
        worker()
        return
    try:
        request = json.loads(sys.stdin.read() or "{}")
        args = request.get("args") or {}
        handler = OPERATIONS.get(args.get("op"))
        if handler is None:
            raise ValueError(f"unknown operation: {args.get('op')!r}")
        reply = {"output": handler(args, request.get("server_connection") or {})}
    except Exception as error:
        reply = {"error": str(error)}
    sys.stdout.write(json.dumps(reply))


if __name__ == "__main__":
    main()
