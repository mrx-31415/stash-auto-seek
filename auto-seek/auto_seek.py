#!/usr/bin/env python3
"""Auto Seek backend: finds where the action starts in each scene, on the server.

Stash runs this once per plugin operation, task and hook with the raw
interface: a JSON request on stdin ({"args": {"op": ...}}) and a JSON reply on
stdout ({"output": ...} or {"error": ...}). Only the standard library is used,
so the plugin needs nothing beyond the Python that Stash already runs plugins
with.

Scoring: Stash's own ffmpeg cuts frames as raw RGB, and a tuned CLIP image
model (int8 ONNX, CLIP's preprocessing inside the graph) scores each one
through ONNX Runtime's C API (``ort_api.py``). The search samples the scene at
the preview's segment times, scans the stretch where the score changes, and
bisects to the first frame past the threshold (see ``search``). Results are
kept per scene in ``data/cache.sqlite3``; the player reads them.

Files: the model and the ONNX Runtime build for this platform are downloaded
on first use into ``data/files``. The download runs in a detached child
process (``auto_seek.py <dir> download``) so the operation that starts it
returns at once. A lock file, refreshed while bytes arrive, keeps a second
download from starting; a lock that stops being refreshed counts as
abandoned. Partial files resume with HTTP Range requests, and every file is
checked against its pinned SHA-256 before it is used.

Background work: the "Find start points" task works through the library, and
a hook on new scenes queues them for a detached worker
(``auto_seek.py <dir> worker``), which runs one at a time at low priority.
"""

import base64
import contextlib
import glob
import hashlib
import json
import math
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
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ort_api

PLUGIN_ID = "auto-seek"
PLUGIN_DIR = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(__file__))
DATA_DIR = os.path.join(PLUGIN_DIR, "data")


def plugin_version() -> str:
    """The installed version, from the plugin's own .yml ('' if unreadable)."""
    with contextlib.suppress(OSError):
        with open(os.path.join(PLUGIN_DIR, "auto-seek.yml"), encoding="utf-8") as file:
            for line in file:
                if line.startswith("version:"):
                    return line.split(":", 1)[1].split("#", 1)[0].strip()
    return ""
FILES_DIR = os.path.join(DATA_DIR, "files")
STATE_PATH = os.path.join(DATA_DIR, "download.json")
LOCK_PATH = os.path.join(DATA_DIR, "download.lock")
VERIFIED_PATH = os.path.join(DATA_DIR, "verified.json")
CACHE_PATH = os.path.join(DATA_DIR, "cache.sqlite3")
WORKER_LOCK_PATH = os.path.join(DATA_DIR, "worker.lock")

# The models: image models with their last blocks tuned to tell which acts a
# frame shows, int8 weights (the layers int8 distorts most kept in float), raw
# RGB bytes in, each with a timeline head that reads a frame together with the
# frames 10 s either side. Pinned to a commit of
# https://huggingface.co/mrx-31415/auto-seek.
HF = "https://huggingface.co/mrx-31415/auto-seek/resolve/0bf40de679030db9b2033bd75ad2816f8a61837d/"
MODELS = {
    # v2: CLIP ViT-B/32 (LAION-2B) trained on the current hand-checked frames
    # (AUC .785 against .763 for v1), its patch layer kept in float.
    "fast": {
        "path": "models/auto-seek-acts-b32-jtf.onnx",
        "url": HF + "auto-seek-acts-b32-jtf.onnx",
        "sha256": "d61a92f67e44346c30f059fb8e09409fb0c3dcd2dc5c7df68198ff39c9ecb125",
        "size": 113276548,
        "id": "acts-b32-jtf",
        # JTF: retrained on acts and scene tags together, as the accurate
        # model; it writes only the scene tags that passed its own check.
        # "Seen here" strips: the same tags read on single timeline frames
        # (not greyed), a layer of its own; only the tags that passed a hand
        # check of the frames it lights have a bar.
        "strip": {
            "path": "models/auto-seek-strip-b32-jtf.onnx",
            "url": HF + "auto-seek-strip-b32-jtf.onnx",
            "sha256": "6cc5cdc5b27aa6dc330867f42a0d2c259eab1cd80336abe609fba0c0c6f6a5a7",
            "size": 140340,
            "classes": {
                "path": "models/auto-seek-strip-b32-jtf.json",
                "url": HF + "auto-seek-strip-b32-jtf.json",
                "sha256": "951242b2d545eb3a4d2580ae68a86176cd728dec41583595f16062af1143f4fc",
                "size": 1452,
            },
        },
        "scene": {
            "path": "models/auto-seek-scene-b32-jtf.onnx",
            "url": HF + "auto-seek-scene-b32-jtf.onnx",
            "sha256": "829e86405ee33693eeae7c042a21b758c5afa2e39093617427c16dc9a7e7490e",
            "size": 140848,
            "classes": {
                "path": "models/auto-seek-scene-b32-jtf.json",
                "url": HF + "auto-seek-scene-b32-jtf.json",
                "sha256": "e733093f054d9adcf1c3eb2daab1daaef907674234d9ea9cfd30d1497bdbbd16",
                "size": 1818,
            },
        },
        "embedding": 512,
        "head": {
            "path": "models/auto-seek-acts-b32-jtf-head.onnx",
            "url": HF + "auto-seek-acts-b32-jtf-head.onnx",
            "sha256": "474fd5c1f214f3bb39541f63aa93eab96f7f86d75560550d85f210ea0ea30340",
            "size": 2166005,
            "classes": {
                "path": "models/auto-seek-acts-b32-jtf-head.json",
                "url": HF + "auto-seek-acts-b32-jtf-head.json",
                "sha256": "f606451c09539d5b0e68783cfd0cf439097dbce523101a11ba35d566fd2cbb42",
                "size": 476,
            },
        },
    },
    # v5: Meta's Perception Encoder (PE-Core-B/16), the same tuning, retrained
    # on cleaned labels: a mouth on him is a blowjob whatever the hands do, and
    # finish means cum is visible (not the build-up). Fewer handjob calls during
    # blowjobs and fewer early finishes; as many starts found.
    "accurate": {
        "path": "models/auto-seek-acts-pecb16-jt2.onnx",
        "url": HF + "auto-seek-acts-pecb16-jt2.onnx",
        "sha256": "efdab113531439ceb7ace57bc9cd03a01e323737d6c91d5081a90fbb9ec3bf3b",
        "size": 147503082,
        "id": "acts-pecb16-jt2",
        # JT2: the backbone was retrained on acts and scene tags together.
        # Scene tags (places, clothes, POV) from 16 frames of the scene, each
        # scored on its own and combined (a smooth maximum); the frames'
        # top and bottom strips greyed out as in training, so studio logos
        # don't count. Its json names the tags and the score each needs;
        # only tags that passed a random check have one.
        # "Seen here" strips: the same tags read on single timeline frames
        # (not greyed), a layer of its own; only the tags that passed a hand
        # check of the frames it lights have a bar.
        "strip": {
            "path": "models/auto-seek-strip-pecb16-jt2.onnx",
            "url": HF + "auto-seek-strip-pecb16-jt2.onnx",
            "sha256": "204044ac041e5f078ba9a44f6969b6151b708a3b2c24ce9dc193e230b933d432",
            "size": 279604,
            "classes": {
                "path": "models/auto-seek-strip-pecb16-jt2.json",
                "url": HF + "auto-seek-strip-pecb16-jt2.json",
                "sha256": "db455bdcb682a7db376a2b66c1dc8be8e7b444c2325a91a157abc468a5eb3be2",
                "size": 1513,
            },
        },
        "scene": {
            "path": "models/auto-seek-scene-pecb16-jt2.onnx",
            "url": HF + "auto-seek-scene-pecb16-jt2.onnx",
            "sha256": "551c2ef49df673101c1a86a7cd18e7b9dd0cc7caf84694f7a2cf54313cf57af6",
            "size": 280113,
            "classes": {
                "path": "models/auto-seek-scene-pecb16-jt2.json",
                "url": HF + "auto-seek-scene-pecb16-jt2.json",
                "sha256": "7c9bfb563d7761a9696768906588da8f06a0fb4ed64650a2b50ca835e29af559",
                "size": 1942,
            },
        },
        "embedding": 1024,
        # v3g: the same model with a timeline head that also tells the subacts
        # apart (reverse cowgirl, standing doggy, face sitting, ...), trained on
        # every frame of a subact's stretch so it stays on through it; its class
        # names come with it, so the outputs are read by name.
        "head": {
            "path": "models/auto-seek-acts-pecb16-jt2-head.onnx",
            "url": HF + "auto-seek-acts-pecb16-jt2-head.onnx",
            "sha256": "9f2245ef73d2426c04f2c8bc9bb90583dcf6d6cb0ab466c5383305a9dd9ae454",
            "size": 4263157,
            "classes": {
                "path": "models/auto-seek-acts-pecb16-jt2-head.json",
                "url": HF + "auto-seek-acts-pecb16-jt2-head.json",
                "sha256": "f606451c09539d5b0e68783cfd0cf439097dbce523101a11ba35d566fd2cbb42",
                "size": 476,
            },
        },
    },
    # Experimental: Meta's Perception Encoder PE-Core-L/14 (at 224 px) with its
    # last 12 blocks tuned the same way, in place of SigLIP2 SO400M: tells acts
    # apart a little better on hand-checked frames (AUC .842 against .830),
    # finds as many starts, and is smaller (400 MB against 537 MB) and quicker.
    # Still about four times as long per frame as the accurate model.
    # The MatMuls int8 distorts most stay in float.
    "large": {
        "path": "models/auto-seek-acts-pecl14-jtl.onnx",
        "url": HF + "auto-seek-acts-pecl14-jtl.onnx",
        "sha256": "31a4ee47dbb299c14c0384d9c3390cbc548403fe028517f7e90f91fbf040e39a",
        "size": 412155513,
        "id": "acts-pecl14-jtl",
        # JTL: retrained on acts and scene tags together, as the accurate
        # model; it writes only the scene tags that passed its own check.
        # "Seen here" strips: the same tags read on single timeline frames
        # (not greyed), a layer of its own; only the tags that passed a hand
        # check of the frames it lights have a bar.
        "strip": {
            "path": "models/auto-seek-strip-pecl14-jtl.onnx",
            "url": HF + "auto-seek-strip-pecl14-jtl.onnx",
            "sha256": "f5d7d7301d8e9b904b5f97d954cf96a50ffdd9fe7e748fba3f72c5ab00e20423",
            "size": 279604,
            "classes": {
                "path": "models/auto-seek-strip-pecl14-jtl.json",
                "url": HF + "auto-seek-strip-pecl14-jtl.json",
                "sha256": "7826716c8156f3c3a07a844d72fe4f209e9e1333b4e2b08d985bff3b96eb3ac1",
                "size": 1451,
            },
        },
        "scene": {
            "path": "models/auto-seek-scene-pecl14-jtl.onnx",
            "url": HF + "auto-seek-scene-pecl14-jtl.onnx",
            "sha256": "fbad4b8c41d90a3de3c05ddf82d61e20113a023829c0a4a2ead805811ce16820",
            "size": 280113,
            "classes": {
                "path": "models/auto-seek-scene-pecl14-jtl.json",
                "url": HF + "auto-seek-scene-pecl14-jtl.json",
                "sha256": "938c61363d5efc4c88b8c84d76863aeecf0b517f0e9d600a3e7bb46d71da39c2",
                "size": 1886,
            },
        },
        "embedding": 1024,
        "head": {
            "path": "models/auto-seek-acts-pecl14-jtl-head.onnx",
            "url": HF + "auto-seek-acts-pecl14-jtl-head.onnx",
            "sha256": "ad8d5e1db13b50ccaf428a801f93d830de4b1562251511203341dd1e22de7217",
            "size": 4263157,
            "classes": {
                "path": "models/auto-seek-acts-pecl14-jtl-head.json",
                "url": HF + "auto-seek-acts-pecl14-jtl-head.json",
                "sha256": "f606451c09539d5b0e68783cfd0cf439097dbce523101a11ba35d566fd2cbb42",
                "size": 476,
            },
        },
    },
}
# The timeline head's neighbours: the frames this far either side (a neighbour
# outside the scene or blank counts as the frame itself, as in training).
HEAD_S = 10
# Every act the plugin knows: (name, label, colour, use). The models' own acts
# come first, in the order of their outputs; acts only a timeline head scores
# follow, appended so that a new one never moves the others. A head says which
# acts its outputs are (its "classes" file); acts it doesn't score read 0, and
# a lane that never scores isn't shown. Adding an act = one row here (and its
# class in the head's training); a row may end with {"tags": the Stash tag
# names its markers use, first found wins, "parent": the act it is a subact
# of, "bar": a subact's own tag bar instead of SUBACT_BAR}. use:
#   "marker"    a timeline lane and markers
#   "timeline"  a lane, no markers (a seed check found most of them wrong;
#               see the notes at UNMARKED)
#   "dropped"   scored, but too unreliable to count toward a start or show
#   "internal"  not something a viewer sees ("nothing yet")
# The colours: a shade per act within its group's colour, so the lanes and the
# top-act strip read by group at a glance and neighbouring acts still part.
MODEL_ACT_TABLE = (
    ("nothing yet", "Nothing yet", "#8b949e", "internal"),
    ("kissing", "Kissing", "#ff5fa2", "marker"),
    ("striptease / tease", "Striptease / tease", "#ff7a59", "marker", {"tags": ["Striptease"]}),
    ("massage / oil", "Massage / oil", "#fc8ea5", "marker", {"tags": ["Massage", "Oil"]}),
    ("breast worship", "Breast worship", "#cb348c", "marker", {"tags": ["Tit Worship", "Breast Worship"]}),
    ("ass worship", "Ass worship", "#a50e54", "marker"),
    ("masturbation / toys", "Masturbation / toys", "#a3e635", "marker", {"tags": ["Masturbation"]}),
    ("oral on him", "Blowjob", "#ffb81f", "marker"),
    ("oral on her", "Eating pussy", "#d68b01", "marker", {"tags": ["Pussy Licking", "Cunnilingus"]}),
    ("69", "69", "#d9ae21", "marker"),
    ("rimming", "Rimming", "#8b949e", "dropped"),
    ("handjob", "Handjob", "#2dd4bf", "timeline"),
    ("fingering", "Fingering", "#3ee7e2", "timeline", {"tags": ["Pussy Fingering", "Fingering"]}),
    ("titjob", "Titjob", "#1ba88b", "marker"),
    ("cowgirl", "Cowgirl", "#0579d0", "marker"),
    ("missionary", "Missionary", "#5b9dff", "marker"),
    ("doggy style", "Doggy style", "#90adfb", "marker"),
    ("prone bone", "Prone bone", "#2150ae", "marker"),
    ("side/spoon", "Spooning", "#1291e5", "marker", {"tags": ["Side Fuck", "Spooning"]}),
    ("ballerina", "Ballerina", "#90c0fd", "marker", {"tags": ["Ballerina Position", "Ballerina"]}),
    ("stand & carry", "Stand & carry", "#465ec3", "marker", {"tags": ["Stand and Carry"]}),
    ("pile driving", "Pile driver", "#54adfc", "marker", {"tags": ["Pile Driving", "Piledriver"]}),
    ("scissoring", "Scissoring", "#4e7ade", "marker"),
    ("facial", "Facial", "#b98cff", "marker"),
    ("in mouth", "Cum in mouth", "#8568d9", "marker"),
    ("on body", "Cum on body", "#d79ffe", "marker", {"tags": ["Cum on Body", "Cumshot"]}),
    ("creampie", "Creampie", "#7640ab", "marker"),
    ("foot play", "Foot play", "#e04faa", "marker", {"tags": ["Foot Fetish", "Foot Play"]}),
)  # fmt: skip
EXTRA_ACT_TABLE = (
    ("fingers during sex", "Fingers during sex", "#0e9aa7", "timeline"),
    ("reverse cowgirl", "Reverse cowgirl", "#2b6cc4", "marker", {"parent": "cowgirl", "tags": ["Reverse Cowgirl"], "split": True}),
    ("standing doggy", "Standing doggy", "#7d98e6", "marker", {"parent": "doggy style", "tags": ["Standing Doggy Style", "Standing Doggy"], "bar": 0.7}),
    ("deepthroat", "Deepthroat", "#e89a10", "timeline", {"parent": "oral on him", "tags": ["Deepthroat"]}),
    ("face fuck", "Face fuck", "#c98a1a", "timeline", {"parent": "oral on him", "tags": ["Face Fuck"]}),
    ("blowjob with hand", "Blowjob with hand", "#f2c94c", "timeline", {"parent": "oral on him", "tags": ["Blowjob with Hand"]}),
    ("face sitting", "Face sitting", "#b87503", "marker", {"parent": "oral on her", "tags": ["Face Sitting"], "split": True}),
    ("self-touch", "Self-touch", "#7cc423", "timeline", {"tags": ["Self-touch"]}),
)  # fmt: skip
MODEL_ACTS = tuple(row[0] for row in MODEL_ACT_TABLE)
EXTRA_ACTS = tuple(row[0] for row in EXTRA_ACT_TABLE)
ACTS = MODEL_ACTS + EXTRA_ACTS
ACT_INFO = {row[0]: {"label": row[1], "colour": row[2], "use": row[3], **(row[4] if len(row) > 4 else {})} for row in MODEL_ACT_TABLE + EXTRA_ACT_TABLE}
# A subact ("parent" in its row) is never a marker of its own: with "marker" as
# its use, its parent's markers get it as a second tag where it is the likeliest
# of the parent's subacts and scores at least SUBACT_BAR (as a cum shot gets its
# kind); with "timeline", it is a lane only.
SUBACTS = {act: tuple(a for a in ACTS if ACT_INFO[a].get("parent") == act) for act in ACTS}
SUBACT_BAR = 0.5
ACT_INDEX = {name: j for j, name in enumerate(ACTS)}
DROPPED = tuple(act for act in ACTS if ACT_INFO[act]["use"] == "dropped")
FOREPLAY = ("kissing", "striptease / tease", "massage / oil", "breast worship", "ass worship",
            "masturbation / toys")  # fmt: skip
POSITIONS = ("cowgirl", "missionary", "doggy style", "prone bone", "side/spoon", "ballerina",
             "stand & carry", "pile driving", "scissoring")  # fmt: skip
LATER = ("oral on him", "oral on her", "69", "handjob", "fingering", "titjob",
         *POSITIONS, "facial", "in mouth", "on body", "creampie")  # fmt: skip
# Where the action counts as started: a frame's score is the chance that it
# shows any of the stage's acts. The first two are experimental (foreplay is
# the least reliable to tell apart from an intro).
STAGES = {
    "anything": FOREPLAY + LATER,
    "foreplay": tuple(act for act in FOREPLAY if act != "striptease / tease") + LATER,
    "kissing": ("kissing", *LATER),
    "oral": LATER,
    "sex": POSITIONS,
}
DEFAULT_STAGE = "oral"
CHOICE_PATH = os.path.join(DATA_DIR, "choice.json")


def stage_of(settings: dict) -> str:
    """The start-stage setting: a free-text field, read leniently ("Kissing
    or later", "sex positions", ...), or the settings page's own pick of acts
    ("acts: kissing, cowgirl"), kept as "acts:" and their indexes in ACTS. A
    pick that matches a stage is that stage, so its starts stay cached."""
    text = str(settings.get("startStage") or "").strip().lower()
    if text.startswith("acts:"):
        names = {name.strip() for name in text[5:].split(",")}
        picked = tuple(act for act in MODEL_ACTS[1:] if act in names and act not in DROPPED)  # the start search has no head
        if not picked:
            return DEFAULT_STAGE
        same = next((key for key, acts in STAGES.items() if set(acts) == set(picked)), None)
        return same or "acts:" + "-".join(str(ACTS.index(act)) for act in picked)
    for key in ("anything", "foreplay", "kissing", "oral", "sex", "position"):
        if text.startswith(key) or key in text.split():
            return "sex" if key == "position" else key
    return DEFAULT_STAGE


def size_of(settings: dict) -> str:
    if settings.get("largeModel") is True:
        return "large"
    return "accurate" if settings.get("accurateModel") is True else "fast"


def model_id(size: str, stage: str) -> str:
    """Part of every cached result: another model, stage or rule recomputes
    older results."""
    return f"{MODELS[size]['id']}/{stage}+t80p10d1w5"  # d1: rimming dropped, w5: walk back


def chosen_size() -> str:
    """The model size the settings asked for when last read; downloads and
    the status follow it."""
    size = read_json(CHOICE_PATH, {}).get("size")
    return size if size in MODELS else "fast"


def choose(size: str) -> None:
    """Remember the model size and switch the files to fetch to it."""
    global MODEL, FILES
    if chosen_size() != size or not os.path.isfile(CHOICE_PATH):
        with contextlib.suppress(OSError):
            write_json(CHOICE_PATH, {"size": size})
    MODEL = MODELS[size]
    FILES = files_needed()


# ONNX Runtime per platform: Microsoft's builds (repacked from the NuGet
# package by scripts/package_ort_runtime.py, in the layout of Microsoft's
# release archives, since their GitHub repository went away in November 2026),
# and for musl (Stash's Docker image is Alpine) Alpine's own build with the
# libraries it needs. Only the files named in "members" are kept, under "path".
# Hosted next to the models, pinned to a commit, with a GitHub release as the
# fallback: the sha256 pin holds for every copy.
RUNTIME_HF = (
    "https://huggingface.co/mrx-31415/auto-seek/resolve/6ef5904e145a7e07ce3c67629126993641366a49/runtime/"
)
RUNTIME_GH = "https://github.com/mrx-31415/stash-auto-seek/releases/download/auto-seek-runtime-v2/"
MUSL = "https://github.com/mrx-31415/stash-curator/releases/download/auto-seek-runtime-v1/"


def hosted(name: str, *more: str) -> dict:
    """Where a runtime archive is fetched from, in order."""
    return {"url": RUNTIME_HF + name, "mirrors": [RUNTIME_GH + name, *more]}


RUNTIMES = {
    "linux-x64-glibc": {
        "path": "runtime/ort-1.31.1-linux-x64",
        **hosted("onnxruntime-linux-x64-1.31.1.tgz"),
        "sha256": "659b4c6285679cc379638bd41f74b883ed89b1b9c73f66cf3908c06fa10a71cb",
        # Microsoft's own archive, as earlier versions fetched it.
        "replaces": "c849e36a1ef3e22d4ff217b9d1ce4a3cf5b9467b975610913ae959ad5b16bdc9",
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
        # Microsoft's own archive, as earlier versions fetched it.
        "replaces": "5317505e2da99be65f8e2775ba3c2afd6d2961fd78aba1bd8f56159f48820c78",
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
        # Microsoft's own archive, as earlier versions fetched it.
        "replaces": "2e1344a1926ee50eb25b38153cb6992c3567515aef0e677a1a520a1798896d6f",
        "size": 12557151,
        "members": {
            "onnxruntime-osx-arm64-1.31.1/lib/libonnxruntime.1.31.1.dylib": "libonnxruntime.dylib",
            "onnxruntime-osx-arm64-1.31.1/LICENSE": "LICENSE",
            "onnxruntime-osx-arm64-1.31.1/ThirdPartyNotices.txt": "ThirdPartyNotices.txt",
        },
        "library": "libonnxruntime.dylib",
    },
    # Microsoft's own archive: 1.23 was the last with a build for Intel Macs
    # (macOS 13.4 or later), so this one stays there.
    "macos-x64": {
        "path": "runtime/ort-1.23.2-macos-x64",
        **hosted("onnxruntime-osx-x86_64-1.23.2.tgz"),
        "sha256": "d10359e16347b57d9959f7e80a225a5b4a66ed7d7e007274a15cae86836485a6",
        "size": 11676322,
        "members": {
            "./onnxruntime-osx-x86_64-1.23.2/lib/libonnxruntime.1.23.2.dylib": "libonnxruntime.dylib",
            "./onnxruntime-osx-x86_64-1.23.2/LICENSE": "LICENSE",
            "./onnxruntime-osx-x86_64-1.23.2/ThirdPartyNotices.txt": "ThirdPartyNotices.txt",
        },
        "library": "libonnxruntime.dylib",
    },
    "windows-x64": {
        "path": "runtime/ort-1.31.1-windows-x64",
        **hosted("onnxruntime-win-x64-1.31.1.zip"),
        "sha256": "b9104684d2d7aebfbc202e3f805c0132e1983e7d899dec2384a6dc49935f3deb",
        # Microsoft's own archive, as earlier versions fetched it.
        "replaces": "5869e26bb25314375f2d5ef1877e3ea06b1543d6c710e6e4a1ec2f7177ab4b2c",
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
        # Microsoft's own archive, as earlier versions fetched it.
        "replaces": "817f4129073f84f81cde3ff92b1a4e06d007691e7208deed08a8b6d6df143f7f",
        "size": 6342438,
        "members": {
            "onnxruntime-win-arm64-1.31.1/lib/onnxruntime.dll": "onnxruntime.dll",
            "onnxruntime-win-arm64-1.31.1/LICENSE": "LICENSE",
            "onnxruntime-win-arm64-1.31.1/ThirdPartyNotices.txt": "ThirdPartyNotices.txt",
        },
        "library": "onnxruntime.dll",
    },
    # Built by scripts/build_auto_seek_runtime.sh (Alpine 3.23, ONNX Runtime 1.23).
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
    model = (MODEL, *head_files(MODEL))
    return (*model, RUNTIMES[key]) if key in RUNTIMES else model


def head_files(model: dict) -> tuple[dict, ...]:
    """A model's timeline head, scene-tag head and seen-here strip layer,
    with the files naming their outputs, as far as it has them."""
    out: tuple[dict, ...] = ()
    for key in ("head", "scene", "strip"):
        part = model.get(key)
        if part is not None:
            out += (part, part["classes"]) if "classes" in part else (part,)
    return out


LOCK_STALE_SECONDS = 120
# After a failed download, wait this long before ensure() tries again: every
# open player asks, and a host that is down won't be back in two seconds.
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


MODEL = MODELS[chosen_size()]
FILES = files_needed()


# ── download ──────────────────────────────────────────────────────────────


def target_of(entry: dict) -> str:
    """The file a download provides: the model itself, or the library
    unpacked from a runtime archive."""
    if "members" in entry:
        return os.path.join(FILES_DIR, entry["path"], entry["library"])
    return os.path.join(FILES_DIR, entry["path"])


def file_ready(entry: dict, verified: dict) -> bool:
    """A file counts as ready when it is in place (with the pinned size, for a
    plain file) and was hashed once after download (hashing 89 MB on every
    status call would cost more than the call itself). A runtime unpacked from
    the archive an entry `replaces` holds the same library, so it counts too."""
    target = target_of(entry)
    return (
        verified.get(entry["path"]) in (entry["sha256"], entry.get("replaces"))
        and os.path.isfile(target)
        and ("members" in entry or os.path.getsize(target) == entry["size"])
    )


def lock_alive() -> bool:
    try:
        return time.time() - os.path.getmtime(LOCK_PATH) < LOCK_STALE_SECONDS
    except OSError:
        return False


def status() -> dict:
    verified = read_json(VERIFIED_PATH, {})
    missing = [entry for entry in FILES if not file_ready(entry, verified)]
    state = read_json(STATE_PATH, {})
    downloading = bool(missing) and lock_alive()
    total = sum(entry["size"] for entry in FILES)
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
        "files": {entry["path"]: entry["sha256"][:12] for entry in FILES},
        "dev": "+dev" in plugin_version(),  # a development install: the player offers Re-analyse
    }


def failed_recently() -> bool:
    """The last download of the files needed now failed less than
    RETRY_SECONDS ago."""
    state = read_json(STATE_PATH, {})
    if state.get("state") != "error" or state.get("files") != [e["path"] for e in FILES]:
        return False
    try:
        failed = datetime.strptime(state["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= (datetime.now(UTC) - failed).total_seconds() < RETRY_SECONDS


def ensure() -> dict:
    """Start the background download unless everything is present, a
    download is already running, or the last one failed only just now.
    Returns at once."""
    current = status()
    if current["ready"] or current["downloading"] or not current["supported"]:
        return current
    if failed_recently():
        return current
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(LOCK_PATH, "w", encoding="utf-8") as lock:
        lock.write(str(os.getpid()))
    write_json(STATE_PATH, {"state": "starting", "received": 0, "updated_at": now()})
    arguments = [sys.executable, os.path.abspath(__file__), PLUGIN_DIR, "download"]
    options: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        # Not DETACHED_PROCESS: a venv's python.exe starts the real Python, which
        # without a console to inherit opens a window of its own.
        options["creationflags"] = 0x08000000 | 0x00000200  # NO_WINDOW | NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    subprocess.Popen(arguments, **options)
    return {**status(), "downloading": True}


def sources(entry: dict) -> list[str]:
    return [entry["url"], *entry.get("mirrors", ())]


def fetch(entry: dict, progress) -> None:
    """Download one file, resuming a partial copy, verify its hash, and put it
    in place (unpacking the wanted members of an archive). Each host is tried
    in turn: the hash is pinned, so any of them will do."""
    archive = "members" in entry
    target = os.path.join(FILES_DIR, entry["path"])
    if archive:
        partial = os.path.join(FILES_DIR, "downloads", os.path.basename(entry["url"]) + ".part")
    else:
        partial = target + ".part"
    os.makedirs(os.path.dirname(partial), exist_ok=True)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    errors = []
    for url in sources(entry):
        try:
            fetch_from(url, entry, partial, progress)
            break
        except (OSError, ValueError) as error:  # URLError and HTTPError are OSErrors
            errors.append(error)
    else:
        if len(errors) == 1:
            raise errors[0]
        raise OSError("; ".join(f"{host_of(url)}: {error}" for url, error in zip(sources(entry), errors)))
    if archive:
        unpack(entry, partial)
        os.remove(partial)
    else:
        os.replace(partial, target)


def host_of(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc


def fetch_from(url: str, entry: dict, partial: str, progress) -> None:
    """Bring `partial` up to the whole file from one host and check its hash
    (a copy that fails it is removed, so the next host starts afresh)."""
    offset = os.path.getsize(partial) if os.path.isfile(partial) else 0
    if offset > entry["size"]:
        os.remove(partial)
        offset = 0
    if offset < entry["size"]:
        request = urllib.request.Request(url, headers={"User-Agent": "stash-auto-seek"})
        if offset:
            request.add_header("Range", f"bytes={offset}-")
        with urllib.request.urlopen(request, timeout=60) as response:
            if offset and response.status != 206:
                offset = 0  # the server ignored the range; start over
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
    """Copy the archive members the entry names (all regular files, flattened,
    for "*") into its folder, replacing an older copy as a whole."""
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

    if archive.endswith(".zip.part") or zipfile.is_zipfile(archive):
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
    missing = [
        name
        for name in ([entry["library"]] if wanted == "*" else wanted.values())
        if not os.path.isfile(os.path.join(staging, name))
    ]
    if missing:
        shutil.rmtree(staging, ignore_errors=True)
        raise ValueError(f"{os.path.basename(entry['url'])} lacks {', '.join(missing)}")
    shutil.rmtree(target, ignore_errors=True)
    os.replace(staging, target)


KEEP_PATH = os.path.join(DATA_DIR, "keep-all")  # there while every model size is tried


def remove_unused(verified: dict) -> None:
    """Delete downloads an earlier version pinned (an older model, or the
    other model size), so a switch doesn't leave 120 MB or more behind."""
    wanted = {entry["path"] for entry in FILES}
    root = os.path.realpath(FILES_DIR)
    for path in [path for path in verified if path not in wanted]:
        target = os.path.realpath(os.path.join(FILES_DIR, path))
        if target.startswith(root + os.sep):
            if os.path.isdir(target):
                shutil.rmtree(target, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    os.remove(target)
        del verified[path]
    write_json(VERIFIED_PATH, verified)


def download() -> None:
    verified = read_json(VERIFIED_PATH, {})
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(LOCK_PATH, "a", encoding="utf-8"):
        pass  # refreshed while bytes arrive; ensure() normally made it already
    try:
        for entry in FILES:
            if file_ready(entry, verified):
                continue
            last = 0.0

            def progress(received: int, path: str = entry["path"]) -> None:
                nonlocal last
                if time.time() - last >= 1:
                    last = time.time()
                    write_json(
                        STATE_PATH,
                        {
                            "state": "downloading",
                            "file": path,
                            "received": received,
                            "updated_at": now(),
                        },
                    )
                    os.utime(LOCK_PATH)

            progress(0)
            try:
                fetch(entry, progress)
            except Exception as error:
                what = "ONNX Runtime" if "members" in entry else "the model"
                raise RuntimeError(f"Couldn't download {what} ({error})") from error
            verified[entry["path"]] = entry["sha256"]
            write_json(VERIFIED_PATH, verified)
        if not os.path.exists(KEEP_PATH):
            remove_unused(verified)
        write_json(STATE_PATH, {"state": "ready", "received": 0, "updated_at": now()})
    except Exception as error:  # reported to the UI through status()
        write_json(
            STATE_PATH,
            {
                "state": "error",
                "error": str(error),
                "files": [entry["path"] for entry in FILES],
                "received": 0,
                "updated_at": now(),
            },
        )
    finally:
        with contextlib.suppress(OSError):
            os.remove(LOCK_PATH)


# ── start-point cache ─────────────────────────────────────────────────────


def cache() -> sqlite3.Connection:
    os.makedirs(DATA_DIR, exist_ok=True)
    connection = sqlite3.connect(CACHE_PATH, timeout=10)
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version < 1:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS start_point (
                scene_id TEXT PRIMARY KEY,
                start_s REAL NOT NULL,
                duration_s REAL NOT NULL,
                model TEXT NOT NULL,
                scores TEXT NOT NULL DEFAULT '[]',
                computed_at TEXT NOT NULL
            );
            PRAGMA user_version = 1;
            """
        )
    if version < 2:
        # Starts the viewer marked by hand. Kept apart from the computed ones,
        # which a new model replaces, and preferred over them; together with
        # the computed start at the time they are labels for a better model.
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_start (
                scene_id TEXT PRIMARY KEY,
                start_s REAL NOT NULL,
                duration_s REAL NOT NULL,
                computed_start_s REAL,
                computed_model TEXT,
                marked_at TEXT NOT NULL
            );
            PRAGMA user_version = 2;
            """
        )
    if version < 3:
        # Scenes the analysis failed on, so the library task doesn't retry them
        # with the same model on every run; and new scenes waiting for the
        # background worker.
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS failure (
                scene_id TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                error TEXT NOT NULL,
                failed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pending (
                scene_id TEXT PRIMARY KEY,
                added_at TEXT NOT NULL
            );
            PRAGMA user_version = 3;
            """
        )
    if version < 4:
        # The act timeline: every act's score on frames across the whole
        # scene and where each act first shows (state: 0 scanning, 1 done,
        # 2 failed, 3 waiting: frames from the start search, or a scan
        # paused for another scene); and pending scenes a page is waiting
        # for go first (priority: when the page asked).
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS timeline (
                scene_id TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                duration_s REAL NOT NULL,
                frames TEXT NOT NULL DEFAULT '[]',
                firsts TEXT NOT NULL DEFAULT '{}',
                state INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                updated_at TEXT NOT NULL
            );
            ALTER TABLE pending ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
            PRAGMA user_version = 4;
            """
        )
    if version < 5:
        # The viewer's verdicts on the timeline: an act is or isn't on the
        # frame at `t`, with the model and its score then; labels for training
        # a better model. Written by the development plugin (auto-seek-dev/,
        # not in releases); kept here so its marks live in this one cache.
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS act_review (
                scene_id TEXT NOT NULL,
                t REAL NOT NULL,
                act TEXT NOT NULL,
                verdict INTEGER NOT NULL,
                model TEXT NOT NULL,
                score REAL,
                marked_at TEXT NOT NULL,
                PRIMARY KEY (scene_id, t, act)
            );
            PRAGMA user_version = 5;
            """
        )
    if version < 6:
        # Block starts narrowed with the model (op "refine"): kept apart from
        # the timeline's frames, so a frame scored for one act's start moves
        # only that start and never starts or joins another act's block.
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS refined_start (
                scene_id TEXT NOT NULL,
                model TEXT NOT NULL,
                act TEXT NOT NULL,
                grid_s REAL NOT NULL,
                start_s REAL NOT NULL,
                PRIMARY KEY (scene_id, model, act, grid_s)
            );
            PRAGMA user_version = 6;
            """
        )
    if version < 7:
        # What Auto Seek added to each scene (markers, scene tags), so Undo
        # and the Remove task can take exactly that back, and a scene gets
        # its markers once: ones the viewer deleted don't come back. And
        # scenes a page asked to mark (the Scenes page selection), worked
        # through by the background worker after their scan.
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS marker_run (
                scene_id TEXT PRIMARY KEY,
                markers TEXT NOT NULL DEFAULT '[]',
                tags TEXT NOT NULL DEFAULT '[]',
                markers_at TEXT,
                tags_at TEXT,
                undone_at TEXT
            );
            CREATE TABLE IF NOT EXISTS marker_queue (
                scene_id TEXT PRIMARY KEY,
                markers INTEGER NOT NULL,
                tags INTEGER NOT NULL,
                added_at TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued',
                result TEXT
            );
            PRAGMA user_version = 7;
            """
        )
    if version < 8:
        # Which model and marker rules made a scene's markers (made_by), the
        # markers the viewer took back or deleted (rejected: [act, seconds]),
        # and queue entries that replace older markers (refresh).
        connection.executescript(
            """
            ALTER TABLE marker_run ADD COLUMN made_by TEXT;
            ALTER TABLE marker_run ADD COLUMN rejected TEXT NOT NULL DEFAULT '[]';
            ALTER TABLE marker_queue ADD COLUMN refresh INTEGER NOT NULL DEFAULT 0;
            PRAGMA user_version = 8;
            """
        )
    if version < 9:
        # Runs: a set of scenes the viewer asked to mark in one go (a Stash
        # filter or a selection), so their progress is one count and what
        # each run wrote can be found again (marker_run.run_id).
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS run (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT '{}',
                markers INTEGER NOT NULL,
                tags INTEGER NOT NULL,
                total INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            ALTER TABLE marker_queue ADD COLUMN run_id INTEGER;
            ALTER TABLE marker_run ADD COLUMN run_id INTEGER;
            PRAGMA user_version = 9;
            """
        )
    if version < 10:
        # When the viewer went through a scene's markers on the Check page.
        connection.executescript(
            """
            ALTER TABLE marker_run ADD COLUMN checked_at TEXT;
            PRAGMA user_version = 10;
            """
        )
    if version < 11:
        # Scene-tag scores per scene and the scene head that gave them.
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS scene_score (
                scene_id TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                first_s REAL,
                scores TEXT NOT NULL,
                computed_at TEXT NOT NULL
            );
            PRAGMA user_version = 11;
            """
        )
    if version < 12:
        # "Seen here" strips: per timeline grid frame, the strip layer's
        # score (percent) for each tag it shows (state: 0 partly done,
        # 1 done, 2 failed).
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS strip (
                scene_id TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                frames TEXT NOT NULL DEFAULT '[]',
                state INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                updated_at TEXT NOT NULL
            );
            PRAGMA user_version = 12;
            """
        )
    return connection


ADOPTED_PATH = os.path.join(DATA_DIR, "adopted.json")


def earlier_caches() -> list[str]:
    """Caches left by Auto Seek installed from another plugin source.

    Stash installs a package into <plugins>/<source folder>/<id>, and
    uninstalling deletes only the files the package shipped, so an earlier
    install's data/ stays behind next to this one."""
    own = os.path.realpath(CACHE_PATH)
    parent = os.path.dirname(PLUGIN_DIR)
    found = set()
    for root in {parent, os.path.dirname(parent)}:
        for pattern in ("auto-seek", os.path.join("*", "auto-seek")):
            for path in glob.glob(os.path.join(root, pattern, "data", "cache.sqlite3")):
                if os.path.realpath(path) != own:
                    found.add(os.path.realpath(path))
    return sorted(found, key=os.path.getmtime)


def adopt_earlier_install() -> None:
    """Once per install: bring over the start points and marks of an earlier
    install from another source, so switching sources keeps them. What this
    install already has wins, except a newer mark."""
    if os.path.exists(ADOPTED_PATH):
        return
    adopted = []
    for path in earlier_caches():
        try:
            with contextlib.closing(cache()) as connection:
                connection.execute("ATTACH DATABASE ? AS earlier", (path,))
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM earlier.sqlite_master WHERE type = 'table'"
                    )
                }
                with connection:
                    if "start_point" in tables:
                        connection.execute(
                            "INSERT OR IGNORE INTO start_point "
                            "(scene_id, start_s, duration_s, model, scores, computed_at) "
                            "SELECT scene_id, start_s, duration_s, model, scores, computed_at "
                            "FROM earlier.start_point"
                        )
                    if "user_start" in tables:
                        connection.execute(
                            "INSERT INTO user_start (scene_id, start_s, duration_s, "
                            "computed_start_s, computed_model, marked_at) "
                            "SELECT scene_id, start_s, duration_s, computed_start_s, "
                            "computed_model, marked_at FROM earlier.user_start WHERE true "
                            "ON CONFLICT(scene_id) DO UPDATE SET start_s = excluded.start_s, "
                            "duration_s = excluded.duration_s, "
                            "computed_start_s = excluded.computed_start_s, "
                            "computed_model = excluded.computed_model, "
                            "marked_at = excluded.marked_at "
                            "WHERE excluded.marked_at > user_start.marked_at"
                        )
            adopted.append(path)
        except sqlite3.Error as error:
            sys.stderr.write(f"\x01w\x02Auto Seek couldn't read an earlier cache {path}: {error}\n")
    write_json(ADOPTED_PATH, {"from": adopted, "at": now()})
    if adopted:
        sys.stderr.write(
            f"\x01i\x02Auto Seek kept the start points and marks of an earlier install: "
            f"{', '.join(adopted)}\n"
        )


def chart(scores: str) -> dict:
    """The frames behind a start point, for the player's chart: [time, score]
    pairs and the threshold they were judged against. Results saved before
    times were kept (bare scores) have none."""
    try:
        samples = [pair for pair in json.loads(scores or "[]") if isinstance(pair, list)]
    except ValueError:
        samples = []
    return {"samples": samples, "threshold": RULE["threshold"]} if samples else {}


def get_points(args: dict) -> dict:
    ids = [str(value) for value in args.get("scene_ids") or []][:500]
    if not ids or not os.path.isfile(CACHE_PATH):
        return {}
    marks = ",".join("?" * len(ids))
    with contextlib.closing(cache()) as connection:
        rows = connection.execute(
            "SELECT scene_id, start_s, duration_s, model, computed_at, scores FROM start_point "
            f"WHERE scene_id IN ({marks})",
            ids,
        ).fetchall()
        marked = connection.execute(
            "SELECT scene_id, start_s, duration_s, marked_at FROM user_start "
            f"WHERE scene_id IN ({marks})",
            ids,
        ).fetchall()
    points = {
        scene_id: {
            "start": start,
            "duration": duration,
            "model": model,
            "computed_at": computed_at,
            **chart(scores),
        }
        for scene_id, start, duration, model, computed_at, scores in rows
    }
    # A start the viewer marked wins over a computed one, whatever the model.
    for scene_id, start, duration, marked_at in marked:
        points[scene_id] = {
            **points.get(scene_id, {}),
            "start": start,
            "duration": duration,
            "model": "user",
            "computed_at": marked_at,
        }
    return points


def put_point(args: dict) -> dict:
    scene_id = str(args["scene_id"])
    start = float(args["start"])
    duration = float(args["duration"])
    if not 0 <= start <= duration:
        raise ValueError("start must lie within the scene")
    # Every frame the search looked at, as [time, score]: the player draws them.
    scores = json.dumps(
        [[round(float(t), 2), round(float(p), 4)] for t, p in args.get("scores") or []][:200]
    )
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT INTO start_point (scene_id, start_s, duration_s, model, scores, computed_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(scene_id) DO UPDATE SET "
            "start_s = excluded.start_s, duration_s = excluded.duration_s, model = excluded.model, "
            "scores = excluded.scores, computed_at = excluded.computed_at",
            (scene_id, start, duration, str(args.get("model") or ""), scores, now()),
        )
    return {"scene_id": scene_id, "start": start}


# ── frames ────────────────────────────────────────────────────────────────

FRAMES_PER_RUN = 3
FRAME_TIMEOUT_SECONDS = 30
# ffmpeg runs allowed at once across every operation on this server. Each
# input holds a decoder: about 60 MB at 1080p with one thread, twice that with
# ffmpeg's default thread count. Unbounded, a burst of requests can exhaust
# a NAS's memory and take Stash down with it.
FFMPEG_SLOTS = 4
SLOT_WAIT_SECONDS = 60
SCENE_QUERY = """
query AutoSeekScene($id: ID!) {
  findScene(id: $id) { files { path duration } }
  configuration {
    general { ffmpegPath previewSegments previewExcludeStart previewExcludeEnd }
    plugins(include: ["auto-seek"])
  }
}
"""


def stash_query(server: dict, query: str, variables: dict) -> dict:
    """One GraphQL call back to the Stash that started this process."""
    host = server.get("Host") or "127.0.0.1"
    if host == "0.0.0.0":
        host = "127.0.0.1"
    url = f"{server.get('Scheme') or 'http'}://{host}:{server.get('Port') or 9999}/graphql"
    request = urllib.request.Request(
        url,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Content-Type": "application/json"},
    )
    cookie = server.get("SessionCookie") or {}
    if cookie.get("Name") and cookie.get("Value"):
        request.add_header("Cookie", f"{cookie['Name']}={cookie['Value']}")
    # Stash passes its own proxy settings to plugins; a call to itself must
    # not go through them.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=30) as response:
        payload = json.load(response)
    if payload.get("errors"):
        raise ValueError(payload["errors"][0].get("message") or "Stash query failed")
    return payload["data"]


def find_ffmpeg(configured: str, server: dict) -> str:
    """Stash's configured ffmpeg, else the one on PATH, else the copy Stash
    downloads into its config folder."""
    candidates = [configured, shutil.which("ffmpeg")]
    if server.get("Dir"):
        name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
        candidates.append(os.path.join(server["Dir"], name))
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


@contextlib.contextmanager
def ffmpeg_slot():
    """Hold one of FFMPEG_SLOTS lock files while ffmpeg runs. The operating
    system drops the lock when the holder exits, even if it crashes."""
    os.makedirs(DATA_DIR, exist_ok=True)
    deadline = time.monotonic() + SLOT_WAIT_SECONDS
    while True:
        for slot in range(FFMPEG_SLOTS):
            handle = open(os.path.join(DATA_DIR, f"ffmpeg-{slot}.lock"), "a+b")  # noqa: SIM115
            if try_lock(handle):
                try:
                    yield
                finally:
                    handle.close()  # closing releases the lock
                return
            handle.close()
        if time.monotonic() > deadline:
            raise TimeoutError("The server is busy cutting frames; try again shortly")
        time.sleep(0.05)


def grab_frames(ffmpeg: str, path: str, times: list[float]) -> list[bytes | None]:
    """The frames at `times` as the model takes them: short side scaled to
    224, centre square, raw RGB. One ffmpeg run, one input per time, each
    seeking on its own; None where the video has no frame. A time past the end
    fails only its own output, so every file is read on its own and the exit
    status is not trusted."""
    size = ort_api.FRAME_SIZE
    with tempfile.TemporaryDirectory(prefix="auto-seek-") as folder:
        inputs: list[str] = []
        outputs: list[str] = []
        for i, time_s in enumerate(times):
            inputs += ["-threads", "1", "-ss", f"{time_s:.3f}", "-i", path]
            outputs += [
                "-map", f"{i}:v:0", "-frames:v", "1", "-an", "-sn",
                "-vf", f"scale={size}:{size}:force_original_aspect_ratio=increase,"
                f"crop={size}:{size}",
                "-pix_fmt", "rgb24", "-f", "rawvideo", os.path.join(folder, f"{i}.rgb"),
            ]  # fmt: skip
        command = [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *inputs,
            *outputs,
        ]
        with ffmpeg_slot(), contextlib.suppress(subprocess.TimeoutExpired):
            subprocess.run(command, capture_output=True, timeout=FRAME_TIMEOUT_SECONDS, check=False)
        frames: list[bytes | None] = []
        for i in range(len(times)):
            try:
                with open(os.path.join(folder, f"{i}.rgb"), "rb") as image:
                    data = image.read()
            except OSError:
                data = b""
            frames.append(data if len(data) == ort_api.FRAME_BYTES else None)
        return frames


def frame_preview(args: dict, server: dict) -> dict:
    """One exact frame as a small JPEG, for the strip's hover preview."""
    scene_id = str(int(args["scene_id"]))
    time_s = max(0.0, float(args["time"]))
    data = stash_query(server, SCENE_QUERY, {"id": scene_id})
    files = (data.get("findScene") or {}).get("files") or []
    if not files:
        raise ValueError("This scene has no video file")
    general = data["configuration"].get("general") or {}
    ffmpeg = find_ffmpeg(general.get("ffmpegPath") or "", server)
    with tempfile.TemporaryDirectory(prefix="auto-seek-") as folder:
        out = os.path.join(folder, "frame.jpg")
        command = [
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-threads", "1", "-ss", f"{time_s:.3f}", "-i", files[0]["path"],
            "-frames:v", "1", "-an", "-sn", "-vf", "scale=320:-2", "-q:v", "5", out,
        ]  # fmt: skip
        with ffmpeg_slot(), contextlib.suppress(subprocess.TimeoutExpired):
            subprocess.run(command, capture_output=True, timeout=FRAME_TIMEOUT_SECONDS, check=False)
        try:
            with open(out, "rb") as image:
                return {"time": time_s, "jpeg": base64.b64encode(image.read()).decode()}
        except OSError:
            return {"time": time_s, "jpeg": None}


def masked(pixels: bytes, mask: dict) -> bytes:
    """A 224 x 224 RGB frame with its top and bottom rows in the fill colour."""
    row = 224 * 3
    fill = bytes(mask["fill"]) * 224
    top, bottom = int(mask["top"]), int(mask["bottom"])
    return fill * top + pixels[top * row : (224 - bottom) * row] + fill * bottom


def blank(pixels: bytes) -> bool:
    """A grab whose RGB values barely vary (all black, or one flat colour)
    says nothing about the scene. Every 16th pixel is enough."""
    sample = pixels[0::48] + pixels[1::48] + pixels[2::48]
    return max(sample) - min(sample) < 12


# ── the search ────────────────────────────────────────────────────────────

# Tuned on hand-checked start points with the real search below and the act
# models (210 scenes; "oral, hands or sex": 82% within 60 s of the checked
# start, against 67% for the previous model).
RULE = {
    "threshold": 0.8,  # a frame at or above this counts as started
    # A frame counts only as sure as the one this many seconds later: a single
    # frame that looks like the stage (a cutaway, a teaser in the intro) no
    # longer passes for the start (+4 points, +12 for "kissing or later").
    "pair_s": 10,
    # At least one coarse frame per this many seconds, so a long scene isn't
    # sampled more thinly than a short one.
    "segment_s": 90,
    "window_low": 0.5,  # the scan widens back over coarse frames this likely
    # A "maybe" frame just before the jump: the start may lie before it, so the
    # scan starts one sample earlier (+2 points on the checked scenes, 4 won,
    # 0 lost, under half a frame more per scene).
    "maybe": 0.3,
    "window_high": 0.8,  # ...and forward over ones not yet this sure
    "scan_min_step_s": 15,
    "scan_max_frames": 8,
    "refine_depth": 3,  # bisection rounds between the last miss and first hit
    # After the start is found, step back while the stage stays this likely
    # (one dip below it is bridged): an opening that is only fairly clear (a
    # first touch, fingering) comes before the clear act the search stops at.
    # Landing a little early, in the end of the build-up, beats skipping the
    # opening (checked starts of 396 scenes: 88.6% -> 92.4% found).
    "walk_low": 0.5,
    "walk_step_s": 10,
    "walk_max_s": 600,
}
EMPTY_FRAMES = "Too many frames of this scene came out blank to analyse it"


def parse_exclude(value, duration: float) -> float:
    """Stash's preview exclusions are seconds ("12") or a share ("5%")."""
    text = str(value if value is not None else "0").strip()
    try:
        number = float(text.rstrip("%") or 0)
    except ValueError:
        number = 0.0
    return duration * number / 100 if text.endswith("%") else number


def coarse_times(duration: float, config: dict, rule: dict = RULE) -> list[float]:
    """Where Stash's preview samples the scene: its segments (more for a long
    scene, see "segment_s"), spaced evenly between the exclusions."""
    segments = max(1, int(config.get("previewSegments") or 12))
    if rule.get("segment_s"):
        segments = max(segments, math.ceil(duration / rule["segment_s"]))
    start = parse_exclude(config.get("previewExcludeStart"), duration)
    end = parse_exclude(config.get("previewExcludeEnd"), duration)
    step = max(0.0, duration - start - end) / segments
    return [start + i * step for i in range(segments)]


def change_point(probs: list[float]) -> int:
    """The split that best separates "not started" from "started": the index
    that maximises the log-likelihood of all earlier frames being intro and
    all later ones action."""
    clipped = [min(1 - 1e-4, max(1e-4, p)) for p in probs]
    best, best_score = 0, -math.inf
    for i in range(len(clipped)):
        score = sum(math.log(1 - p) if j < i else math.log(p) for j, p in enumerate(clipped))
        if score > best_score:
            best, best_score = i, score
    return best


def scan_window(
    times: list[float], probs: list[float], rule: dict, origin: float | None = None
) -> tuple[float, float]:
    """The stretch to scan: from the change point, widened backwards over
    frames that already look likely and forwards over ones not yet sure.
    When the jump is already at the first frame scored, the start may lie
    anywhere before it, so the scan begins at `origin` (where sampling
    began, usually 0:00; the first sample can be a blank opening frame).
    The change point is the first frame that is clearly started, when there
    is one: with acts that come and go, a later dip no longer pulls the split
    past the real start."""
    index = next((i for i, p in enumerate(probs) if p >= rule["window_high"]), None)
    if index is None:
        index = change_point(probs)
    if index == 0 and origin is not None and origin < times[0]:
        high = 0
        while high < len(probs) - 1 and probs[high] < rule["window_high"]:
            high += 1
        return origin, times[high]
    low = index - 1
    while low > 0 and probs[low - 1] >= rule["window_low"]:
        low -= 1
    if low > 0 and probs[low] >= rule.get("maybe", 1.0):
        low -= 1
    high = index
    while high < len(probs) - 1 and probs[high] < rule["window_high"]:
        high += 1
    return times[max(low, 0)], times[high]


def scan_times(start: float, end: float, rule: dict) -> list[float]:
    """Evenly spaced frames from `start` to `end`, both included: the end is
    the coarse frame that already looked started, and a step that stopped
    short of it left the start on that coarse frame, never bisected (16% of
    120 traced scenes)."""
    if not end > start:
        return [end]
    step = max(rule["scan_min_step_s"], (end - start) / rule["scan_max_frames"])
    times, t = [], start
    while t < end - 1e-6 and len(times) < rule["scan_max_frames"]:
        times.append(t)
        t += step
    return [*times, end]


def bisect_times(miss: float, hit: float, depth: int) -> list[float]:
    """The points a bisection `depth` rounds deep could visit between a frame
    below the threshold and the next above it; none when they are close."""
    if hit - miss < 8:
        return []
    parts = 2**depth
    return [miss + (hit - miss) * (i + 1) / parts for i in range(parts - 1)]


def search(
    score_at,
    duration: float,
    config: dict,
    rule: dict = RULE,
    eager: bool = False,
    on_phase=None,
) -> tuple[float, list[tuple[float, float]]]:
    """The start point, and every frame it looked at as (time, score). `score_at(times)` cuts
    and scores frames, returning None for a blank one; it is called in time
    order with small batches, so the search can stop early. `eager` (someone
    is watching) asks for a few more frames per batch, so they can be cut in
    parallel: the same answer. `on_phase(name)` hears which pass is running:
    sampling, zooming, pinpointing."""
    seen: list[tuple[float, float]] = []
    phase = on_phase or (lambda name: None)
    size = FFMPEG_SLOTS if eager else FRAMES_PER_RUN

    def frames(times: list[float]):
        for i in range(0, len(times), size):
            batch = times[i : i + size]
            yield from zip(batch, score_at(batch), strict=True)

    phase("sampling")
    # Coarse pass, up to the first frame that looks started: the window below
    # never reads a coarse frame after it, so the later ones were wasted work
    # (24 of the 37 frames a watched scene scored, on 120 traced scenes).
    coarse_t: list[float] = []
    coarse: list[float] = []
    looked = 0
    for t, score in frames(coarse_times(duration, config, rule)):
        looked += 1
        if score is not None:
            coarse_t.append(t)
            coarse.append(score)
            if score >= rule["window_high"]:
                break
    # With too many blank grabs the answer would come from position alone.
    if len(coarse) * 2 < looked and not (coarse and coarse[-1] >= rule["window_high"]):
        raise ValueError(EMPTY_FRAMES)
    seen += list(zip(coarse_t, coarse, strict=True))
    phase("zooming")
    # Fine pass over the window, in time order, stopping at the first hit.
    plan = coarse_times(duration, config, rule)
    low, high = scan_window(coarse_t, coarse, rule, origin=plan[0] if plan else None)
    start, last_miss = high, None
    found = False
    for t, score in frames(scan_times(low, high, rule)):
        if score is None:
            continue
        seen.append((t, score))
        if score >= rule["threshold"]:
            start, found = t, True
            break
        last_miss = t
    # The start lies between the last miss and the first hit: bisect the gap.
    if found and last_miss is not None:
        phase("pinpointing")
        # One frame per round: three rounds score fewer frames than all seven
        # points at once, and scoring, not cutting, is the slow part.
        points = bisect_times(last_miss, start, rule["refine_depth"])
        low_i, high_i = 0, len(points) - 1
        while low_i <= high_i:
            middle = (low_i + high_i) // 2
            point = points[middle]
            score = score_at([point])[0]
            if score is not None:
                seen.append((point, score))
            if score is not None and score >= rule["threshold"]:
                start = point
                high_i = middle - 1
            else:
                low_i = middle + 1
    # No frame anywhere looked started: there is no start to skip to. Falling
    # back to the end of the window jumped to near the end of the scene, and
    # this happens most when the action runs from the first frame.
    if not found and all(score < rule["threshold"] for _, score in seen):
        start = plan[0] if plan else 0.0
    return start, seen


def walk_back(start: float, score_one, rule: dict = RULE) -> float:
    """The start moved back over the frames before it whose stage score is at
    least `walk_low`, one frame below it bridged. `score_one(t)` scores one
    frame (None for a blank one, bridged like a dip)."""
    low = rule.get("walk_low")
    if not low:
        return start
    step, t, dipped = rule["walk_step_s"], start, False
    for _ in range(int(rule["walk_max_s"] // step)):
        before = round(t - step, 2)
        if before < 0:
            break
        score = score_one(before)
        if score is not None and score >= low:
            t, dipped = before, False
            continue
        earlier = round(before - step, 2)
        if not dipped and earlier >= 0:
            again = score_one(earlier)
            if again is not None and again >= low:
                t, dipped = earlier, True
                continue
        break
    return t


# ── analysis ──────────────────────────────────────────────────────────────

_scorer: dict = {}
LOAD_TIMES: dict = {}  # how long the model took to load in this process


def model_bytes() -> bytes:
    """The model, from a copy in the system's temporary folder when there is
    one. Plugin folders often sit on a network share (Stash's config volume on
    a NAS), where reading 89 MB took 9 s against a fraction of a second from
    local disk, and every player request is a new process that reads it again."""
    local = os.path.join(tempfile.gettempdir(), "auto-seek", MODEL["sha256"][:16] + ".onnx")
    with contextlib.suppress(OSError):
        if os.path.getsize(local) == MODEL["size"]:
            with open(local, "rb") as source:
                return source.read()
    with open(target_of(MODEL), "rb") as source:
        model = source.read()
    with contextlib.suppress(OSError):  # no local copy: read from the share next time too
        os.makedirs(os.path.dirname(local), mode=0o700, exist_ok=True)
        temporary = f"{local}.{os.getpid()}.tmp"
        with open(temporary, "wb") as out:
            out.write(model)
        os.replace(temporary, local)
        for name in os.listdir(os.path.dirname(local)):  # an older model's copy
            if name.endswith(".onnx") and name != os.path.basename(local):
                os.remove(os.path.join(os.path.dirname(local), name))
    return model


class FilesMissing(ValueError):
    """The model or ONNX Runtime isn't on the server (yet)."""


class StillDownloading(FilesMissing):
    """The files are on their way: worth waiting for, not an error."""


def scorer(threads: int, download: bool = True) -> ort_api.Session:
    """The chosen model, loaded once per process. Missing files start the
    download unless `download` is off (the viewer turned downloads off)."""
    key = (MODEL["path"], threads)
    if key not in _scorer:
        started = time.monotonic()
        verified = read_json(VERIFIED_PATH, {})
        runtime = RUNTIMES.get(platform_key() or "")
        if runtime is None:
            raise ValueError(
                f"Auto Seek can't run on this server ({sys.platform}, {platform.machine()})"
            )
        needed = (MODEL, runtime, *head_files(MODEL))
        if not all(file_ready(entry, verified) for entry in needed):
            if not download:
                raise FilesMissing(
                    "The model isn't downloaded: downloads are turned off in Auto Seek's settings"
                )
            current = ensure()
            if current.get("error") and not current.get("downloading"):
                # Not "still downloading": the player stops waiting and says why.
                raise FilesMissing(f"{current['error']}; Auto Seek tries again in a few minutes")
            raise StillDownloading("The model is still downloading on the server")
        model = model_bytes()
        read = time.monotonic()
        _scorer.clear()
        _scorer[key] = ort_api.Session(
            target_of(runtime), model, threads, len(MODEL_ACTS), MODEL.get("embedding", 0)
        )
        LOAD_TIMES.update(read=read - started, session=time.monotonic() - read)
    return _scorer[key]


def head_scorer() -> ort_api.Head:
    """The chosen model's timeline head (call after scorer(): same files)."""
    key = ("head", MODEL["head"]["path"])
    if key not in _scorer:
        runtime = RUNTIMES[platform_key() or ""]
        with open(target_of(MODEL["head"]), "rb") as source:
            _scorer[key] = ort_api.Head(target_of(runtime), source.read(), 1, len(head_classes()))
    return _scorer[key]


SCENE_WINDOWS = ("settings", "pov", "undress", "before")
SCENE_FRAMES = 4  # frames per window, at the same places as in the head's training
SCENE_POSITIONS = (0.125, 0.375, 0.625, 0.875)  # where in a window, unless the head's json says


def scene_windows(duration: float, first: float | None) -> dict:
    """The four parts of a scene the scene head reads (as in its training):
    the action (settings), the whole scene (POV), the undressing around the
    first act, and before it. `first`: when the first act starts."""
    d = duration
    if first is not None and first >= 40:
        return {"settings": (first, d - 5), "pov": (10, d - 5), "undress": (0.5 * first, min(d - 5, first + 120)),
                "before": (max(10, 0.05 * first), 0.9 * first)}  # fmt: skip
    return {"settings": (0.15 * d, d - 5), "pov": (10, d - 5), "undress": (0.05 * d, 0.25 * d), "before": (10, 0.15 * d)}


def scene_times(duration: float, first: float | None) -> dict:
    windows = scene_windows(duration, first)
    at = scene_info().get("positions") or SCENE_POSITIONS
    return {w: [round(lo + (hi - lo) * k, 2) for k in at] for w, (lo, hi) in windows.items()}


def scene_info() -> dict:
    """The chosen model's scene head's json: its outputs' tags and the bars."""
    entry = MODEL.get("scene", {}).get("classes")
    return read_json(target_of(entry), {}) if entry else {}


def scene_scorer() -> ort_api.Head:
    key = ("scene", MODEL["scene"]["path"])
    if key not in _scorer:
        runtime = RUNTIMES[platform_key() or ""]
        with open(target_of(MODEL["scene"]), "rb") as source:
            _scorer[key] = ort_api.Head(target_of(runtime), source.read(), 1, len(scene_info()["tags"]))
    return _scorer[key]


def scene_first(row: dict) -> float | None:
    """When a scanned scene's first act starts: its earliest act start."""
    starts = [float(t) for act, t in (row.get("firsts") or {}).items() if t is not None and act in ACT_INFO]
    return min(starts) if starts else None


def scene_features(frames: "Frames", duration: float, first: float | None) -> list[float]:
    """The scene head's input: each window's mean embedding, in order; or,
    for a head that reads frames, the 16 frames' embeddings in order (a
    blank grab takes the nearest good frame's place)."""
    times = scene_times(duration, first)
    frames.score([t for w in SCENE_WINDOWS for t in times[w]])
    if scene_info().get("input") == "frames":
        order = [t for w in SCENE_WINDOWS for t in times[w]]
        good = [t for t in order if frames.emb.get(t) is not None]
        if not good:
            raise ValueError("no frame to read scene tags from")
        return [v for t in order for v in frames.emb[min(good, key=lambda g: abs(g - t))]]
    out: list[float] = []
    for w in SCENE_WINDOWS:
        got = [frames.emb[t] for t in times[w] if frames.emb.get(t) is not None]
        width = len(got[0]) if got else MODEL.get("embedding", 0)
        out += [sum(e[i] for e in got) / len(got) for i in range(width)] if got else [0.0] * width
    return out


def scene_scores(scene_id: str, server: dict, settings: dict) -> dict | None:
    """A scanned scene's scene-tag scores ({tag: 0..1}), worked out once per
    scene head from 16 frames of its own (the timeline isn't touched)."""
    if "scene" not in MODEL:
        return None
    row = load_timeline(scene_id)
    if not row or row["state"] != 1:
        return None
    head = MODEL["scene"]["path"]
    with contextlib.closing(cache()) as connection:
        got = connection.execute("SELECT model, scores FROM scene_score WHERE scene_id = ?", (scene_id,)).fetchone()
    if got and got[0] == head:
        return json.loads(got[1])
    data = stash_query(server, SCENE_QUERY, {"id": scene_id})
    files = (data.get("findScene") or {}).get("files") or []
    if not files or not files[0].get("duration"):
        return None
    path, duration = files[0]["path"], float(files[0]["duration"])
    session = scorer(threads_setting(settings), settings.get("disableDownload") is not True)
    ffmpeg = find_ffmpeg((data["configuration"].get("general") or {}).get("ffmpegPath") or "", server)
    first = scene_first(row)
    mask = scene_info().get("mask")
    x = scene_features(Frames(session, ffmpeg, path, duration, embed=True, mask=mask), duration, first)
    tags = scene_info()["tags"]
    scores = {t: round(float(v), 4) for t, v in zip(tags, scene_scorer().scores([x])[0], strict=True)}
    with contextlib.closing(cache()) as connection, connection:
        connection.execute("INSERT OR REPLACE INTO scene_score (scene_id, model, first_s, scores, computed_at) VALUES (?, ?, ?, ?, ?)",
                           (scene_id, head, first, json.dumps(scores), now()))  # fmt: skip
    return scores


def scene_scores_cached(scene_id: str) -> dict:
    """The scene-tag scores already worked out for a scene by the current scene head, if any."""
    if not os.path.isfile(CACHE_PATH):
        return {}
    with contextlib.closing(cache()) as connection:
        got = connection.execute("SELECT model, scores FROM scene_score WHERE scene_id = ?", (scene_id,)).fetchone()
    return json.loads(got[1]) if got and got[0] == MODEL.get("scene", {}).get("path") else {}


def scene_tags_for(scene_id: str, server: dict, settings: dict) -> list[str]:
    """The scene tags to add with a scene's act tags. Never in the way of
    those: without the scene head's files, or if working them out fails,
    none (and the act tags and markers go ahead)."""
    if "scene" not in MODEL or not all(os.path.isfile(target_of(f)) for f in (MODEL["scene"], MODEL["scene"]["classes"])):
        return []
    try:
        return scene_tag_picks(scene_scores(scene_id, server, settings))
    except FilesMissing:
        raise
    except Exception as error:  # noqa: BLE001 - scene tags are extra
        sys.stderr.write(f"\x01w\x02Auto Seek couldn't work out scene tags for scene {scene_id}: {error}\n")
        return []


def scene_tag_picks(scores: dict | None) -> list[str]:
    """The scene tags whose score reaches their bar (tags without a bar aren't written)."""
    bars = scene_info().get("bars") or {}
    return [t for t, b in bars.items() if scores and scores.get(t, 0) >= b["bar"]]


# ── "seen here" strips ─────────────────────────────────────────────────────
# A worn item (or POV) the model sees on a timeline frame lights that part of
# its strip. Only lit parts mean something: a frame below the bar may still
# show it (a hand check found the strip misses it on many frames, while a lit
# frame was right 94-99% of the time), so the page never reads dark as "not
# there". Places get no strip: a scene is usually in one room throughout.


def strip_ready() -> bool:
    return "strip" in MODEL and all(os.path.isfile(target_of(f)) for f in (MODEL["strip"], MODEL["strip"]["classes"]))


def strip_info() -> dict:
    """The strip layer's json: its outputs' tags and, for the tags it shows, the bar."""
    entry = MODEL.get("strip", {}).get("classes")
    return read_json(target_of(entry), {}) if entry else {}


def strip_tags() -> list[str]:
    """The tags the strips show (those with a bar), in output order."""
    info = strip_info()
    bars = info.get("bars") or {}
    return [t for t in info.get("tags") or () if t in bars]


def strip_scorer() -> ort_api.Head:
    key = ("strip", MODEL["strip"]["path"])
    if key not in _scorer:
        runtime = RUNTIMES[platform_key() or ""]
        with open(target_of(MODEL["strip"]), "rb") as source:
            _scorer[key] = ort_api.Head(target_of(runtime), source.read(), 1, len(strip_info()["tags"]))
    return _scorer[key]


def strip_scores(embeddings: list[list[float]]) -> list[list[int]]:
    """Each frame's score (percent) for each shown tag, from its embedding."""
    if not embeddings:
        return []
    tags = strip_info()["tags"]
    keep = [tags.index(t) for t in strip_tags()]
    return [[round(100 * out[j]) for j in keep] for out in strip_scorer().scores(embeddings)]


def save_strips(scene_id: str, frames: dict, state: int, error: str | None = None) -> None:
    rows = [[t, s] for t, s in sorted(frames.items())]
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO strip (scene_id, model, frames, state, error, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (str(scene_id), MODEL["strip"]["path"], json.dumps(rows, separators=(",", ":")), state, error, now()),
        )  # fmt: skip


def load_strips(scene_id: str) -> dict | None:
    """The scene's strip scores from the current strip layer, if any:
    {"frames": {t: [percent per shown tag]}, "state", "error"}."""
    if "strip" not in MODEL or not os.path.isfile(CACHE_PATH):
        return None
    with contextlib.closing(cache()) as connection:
        row = connection.execute("SELECT model, frames, state, error FROM strip WHERE scene_id = ?", (str(scene_id),)).fetchone()
    if row is None or row[0] != MODEL["strip"]["path"]:
        return None
    return {"frames": {float(t): s for t, s in json.loads(row[1])}, "state": row[2], "error": row[3]}


def strips_wanted(scene_id: str, settings: dict) -> bool:
    """A scanned scene whose strips aren't worked out (or failed) yet."""
    if not timeline_on(settings) or not strip_ready():
        return False
    row = load_timeline(scene_id)
    if not row or row["state"] != 1:
        return False
    got = load_strips(scene_id)
    return not got or got["state"] == 0


def scan_strips(scene_id: str, server: dict, yields: bool = False) -> dict:
    """Strips for a scene scanned before they existed (or a scan that
    couldn't keep them): the timeline's grid frames cut again, each read once
    for its embedding. Saved as it goes; `yields` as for scan_timeline."""
    data = stash_query(server, SCENE_QUERY, {"id": scene_id})
    files = (data.get("findScene") or {}).get("files") or []
    if not files or not files[0].get("duration"):
        raise ValueError("This scene has no video file")
    path, duration = files[0]["path"], float(files[0]["duration"])
    config = data["configuration"]
    settings = plugin_settings(config)
    current_choice(settings)
    got = load_strips(scene_id)
    done = dict(got["frames"]) if got else {}
    todo = [t for t in timeline_grid(duration, timeline_spacing(settings)) if t not in done]
    session = scorer(threads_setting(settings), settings.get("disableDownload") is not True)
    ffmpeg = find_ffmpeg((config.get("general") or {}).get("ffmpegPath") or "", server)
    frames = Frames(session, ffmpeg, path, duration, embed=True)
    try:
        for i in range(0, len(todo), TIMELINE_BATCH):
            batch = todo[i : i + TIMELINE_BATCH]
            frames.score(batch)
            good = [t for t in batch if frames.emb.get(t) is not None]
            done.update({t: None for t in batch if t not in good})
            done.update(zip(good, strip_scores([frames.emb[t] for t in good]), strict=True))
            save_strips(scene_id, done, 0)
            if yields and page_waiting(scene_id):
                raise Paused(scene_id)
        save_strips(scene_id, done, 1)
    except (FilesMissing, Paused):
        raise
    except Exception as error:
        save_strips(scene_id, done, 2, str(error)[:500])
        raise
    return load_strips(scene_id) or {}


def seen_view(scene_id: str, timeline_state: str) -> dict | None:
    """The page's "seen here" strips: the tags, their bars (percent) and
    each grid frame's scores; None without a strip layer."""
    if "strip" not in MODEL or not strip_ready():
        return None
    got = load_strips(scene_id)
    state = "pending" if timeline_state == "done" else "waiting"
    if got and got["state"] in (1, 2):
        state = "done" if got["state"] == 1 else "failed"
    bars = strip_info().get("bars") or {}
    tags = strip_tags()
    return {
        "state": state,
        "tags": tags,
        "bars": [round(100 * bars[t]["bar"]) for t in tags],
        "frames": [[t, s] for t, s in sorted(got["frames"].items()) if s is not None] if got else [],
    }


def head_classes() -> tuple[str, ...]:
    """The acts the chosen model's head outputs, in order: its classes file
    (written when the head is exported), else the model's own acts."""
    entry = MODEL.get("head", {}).get("classes")
    if entry is None:
        return MODEL_ACTS
    key = ("classes", entry["path"])
    if key not in _scorer:
        classes = tuple(read_json(target_of(entry), {}).get("classes") or ())
        if classes[: len(MODEL_ACTS)] != MODEL_ACTS:
            raise ValueError(f"{os.path.basename(entry['path'])} doesn't start with the model's own acts")
        _scorer[key] = classes
    return _scorer[key]


def all_acts(scores: list[float] | None, names: tuple[str, ...] = MODEL_ACTS) -> list[float] | None:
    """Scores per ACTS from outputs named `names` (a model's or a head's): an
    act they don't name reads 0; a name the plugin doesn't know is skipped."""
    if scores is None:
        return None
    out = [0.0] * len(ACTS)
    for name, value in zip(names, scores, strict=False):
        if name in ACT_INDEX:
            out[ACT_INDEX[name]] = value
    return out


def stage_acts(stage: str) -> tuple[str, ...]:
    """The acts a stage from stage_of() counts as started."""
    if stage.startswith("acts:"):
        return tuple(ACTS[int(index)] for index in stage[5:].split("-"))
    return STAGES[stage]


def stage_score(acts: list[float], stage: str) -> float:
    """The chance that a frame shows any of the stage's acts, from the
    model's chance for each act."""
    missing = 1.0
    for act in stage_acts(stage):
        missing *= 1 - acts[ACTS.index(act)]
    return 1 - missing


def current_choice(settings: dict) -> tuple[str, str, str]:
    """The model size, the stage and the id results are cached under, and
    the download switched to that size."""
    size, stage = size_of(settings), stage_of(settings)
    choose(size)
    return size, stage, model_id(size, stage)


def plugin_settings(config: dict) -> dict:
    return (config.get("plugins") or {}).get(PLUGIN_ID) or {}


def threads_setting(settings: dict) -> int:
    try:
        return max(1, min(16, int(settings.get("threads") or 2)))
    except (TypeError, ValueError):
        return 2


class Frames:
    """Cuts frames of one scene and scores every act on them, each frame
    once; `acts[t]` is the scores (None for a blank grab)."""

    def __init__(self, session, ffmpeg: str, path: str, duration: float, embed: bool = False, mask: dict | None = None):
        self.session, self.ffmpeg, self.path, self.duration = session, ffmpeg, path, duration
        # With `mask` ({top, bottom, fill}): those rows of each frame set to
        # the fill colour before scoring (a scene head trained that way).
        self.mask = mask
        self.acts: dict[float, list[float] | None] = {}
        # With `embed`, each frame's embedding too (for the timeline head).
        self.embed, self.emb = embed, {}
        self.timings = {"cut": 0.0, "score": 0.0}
        self.on_frame = None  # called after each frame is scored

    def score(self, times, again: bool = False) -> None:
        """Score frames not scored yet; `again`: those whose embedding is
        missing too (scored before a paused scan stopped), keeping the
        scores already there."""
        done = set(self.emb) if again else set(self.acts)
        times = sorted({round(t, 2) for t in times} - done)
        if not times:
            return
        t0 = time.monotonic()
        groups = [times[i : i + FRAMES_PER_RUN] for i in range(0, len(times), FRAMES_PER_RUN)]
        if len(groups) > 1:
            with ThreadPoolExecutor(min(FFMPEG_SLOTS, len(groups))) as pool:
                batches = pool.map(lambda group: grab_frames(self.ffmpeg, self.path, group), groups)
                grabs = [frame for batch in batches for frame in batch]
        else:
            grabs = grab_frames(self.ffmpeg, self.path, times)
        t1 = time.monotonic()
        d = self.duration
        for t, pixels in zip(times, grabs, strict=True):
            acts = emb = None
            if pixels is not None and not blank(pixels):
                if self.mask:
                    pixels = masked(pixels, self.mask)
                features = [t / d, t / 60, d / 3600]
                if self.embed:
                    _, acts, emb = self.session.score_embedding(pixels, features)
                    acts = all_acts(list(acts))
                else:
                    acts = all_acts(list(self.session.score(pixels, features)[1]))
            if self.embed:
                self.emb[t] = emb
            if not (again and t in self.acts):
                self.acts[t] = acts
            if self.on_frame:
                self.on_frame()
        self.timings["cut"] += t1 - t0
        self.timings["score"] += time.monotonic() - t1


# ── act timeline ──────────────────────────────────────────────────────────

# After the start, the background worker scores frames across the whole
# scene, left to right, saving every few frames so the page follows it, and finds
# where each act first shows: its first frame past the threshold (as sure as
# the frame `pair_s` later, as for the start), narrowed down by bisection.
TIMELINE = {
    "spacing_s": 10,
    "threshold": RULE["threshold"],
    "pair_s": RULE["pair_s"],
    "refine_s": 2.5,
}
TIMELINE_BATCH = FFMPEG_SLOTS  # saved after every few frames, so the page follows closely


def timeline_spacing(settings: dict) -> float:
    try:
        value = float(settings.get("timelineSpacing") or TIMELINE["spacing_s"])
    except (TypeError, ValueError):
        value = TIMELINE["spacing_s"]
    return max(2.0, min(120.0, value))


def timeline_on(settings: dict) -> bool:
    return settings.get("disableTimeline") is not True


def head_on(size: str, spacing: float) -> bool:
    """Whether the timeline uses the model's head: it needs the frames HEAD_S
    either side, which only a spacing that divides HEAD_S puts on the grid."""
    steps = HEAD_S / spacing
    return "head" in MODELS[size] and abs(steps - round(steps)) < 1e-9


def timeline_id(size: str, spacing: float) -> str:
    head = "+nb" if head_on(size, spacing) else ""
    return f"{MODELS[size]['id']}{head}/x{spacing:g}+t80p10"


def timeline_grid(duration: float, spacing: float) -> list[float]:
    """The scan's frames, left to right (the page shows where it has got to)."""
    count = max(1, math.ceil((duration - 1) / spacing))
    return [round(k * spacing, 2) for k in range(count)]


def partner_of(t: float, duration: float, pair: float) -> float:
    return round(max(t, min(t + pair, duration - 1)), 2)


def act_hits(acts: dict, duration: float, rule: dict = TIMELINE) -> dict[str, tuple]:
    """For each act: (last frame before its first hit, first hit), from the
    frames scored so far. A hit is a frame past the threshold whose partner
    (if scored and not blank) is too."""
    times = sorted(t for t, a in acts.items() if a is not None)
    out = {}
    for j, act in enumerate(ACTS):
        if j == 0 or act in DROPPED:
            continue  # "nothing yet" has no start
        before = None
        for t in times:
            later = acts.get(partner_of(t, duration, rule["pair_s"]))
            score = acts[t][j] if later is None else min(acts[t][j], later[j])
            if score >= rule["threshold"]:
                out[act] = (before, t)
                break
            before = t
    return out


def save_timeline(scene_id, model, duration, acts, firsts, state, error=None) -> None:
    frames = [
        [t, None if a is None else [round(100 * v) for v in a]] for t, a in sorted(acts.items())
    ]
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO timeline (scene_id, model, duration_s, frames, firsts, state, "
            "error, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(scene_id), model, duration, json.dumps(frames, separators=(",", ":")),
                json.dumps(firsts), state, error, now(),
            ),
        )  # fmt: skip


def load_timeline(scene_id: str) -> dict | None:
    if not os.path.isfile(CACHE_PATH):
        return None
    with contextlib.closing(cache()) as connection:
        row = connection.execute(
            "SELECT model, duration_s, frames, firsts, state, error, updated_at FROM timeline "
            "WHERE scene_id = ?",
            (str(scene_id),),
        ).fetchone()
    if row is None:
        return None
    model, duration, frames, firsts, state, error, updated = row
    return {
        "model": model,
        "duration": duration,
        # Saved before an act was added: its frames have fewer values; the new acts read 0.
        "frames": [[t, all_acts(a, ACTS)] for t, a in json.loads(frames)],
        "firsts": json.loads(firsts),
        "state": state,
        "error": error,
        "updated_at": updated,
    }


def stored_acts(row: dict | None, model: str) -> dict:
    """The act scores a saved timeline holds, if the same model made them
    (another spacing or rule still reuses its frames)."""
    if not row or row["model"].split("/")[0] != model.split("/")[0]:
        return {}
    return {t: None if a is None else [v / 100 for v in a] for t, a in row["frames"]}


class Paused(Exception):
    """A page asked for another scene's timeline: this scan waits."""


def page_waiting(scene_id: str) -> bool:
    """Whether a page asked for another scene since this one was queued."""
    with contextlib.closing(cache()) as connection:
        own = connection.execute(
            "SELECT priority FROM pending WHERE scene_id = ?", (scene_id,)
        ).fetchone()
        top = connection.execute(
            "SELECT scene_id, priority FROM pending ORDER BY priority DESC, added_at LIMIT 1"
        ).fetchone()
    return bool(top and top[0] != scene_id and top[1] > (own[0] if own else 0))


def scan_timeline(scene_id: str, server: dict, yields: bool = False) -> dict:
    """Score the whole scene for the act timeline, saving as it goes so the
    page can draw it live. `yields` (the background worker): stop for a
    scene a page asked for since, keeping the frames for later."""
    data = stash_query(server, SCENE_QUERY, {"id": scene_id})
    files = (data.get("findScene") or {}).get("files") or []
    if not files or not files[0].get("duration"):
        raise ValueError("This scene has no video file")
    path, duration = files[0]["path"], float(files[0]["duration"])
    config = data["configuration"]
    settings = plugin_settings(config)
    size, _, _ = current_choice(settings)
    spacing = timeline_spacing(settings)
    model = timeline_id(size, spacing)
    row = load_timeline(scene_id)
    if row and row["model"] == model and row["state"] == 1:
        return row
    session = scorer(threads_setting(settings), settings.get("disableDownload") is not True)
    ffmpeg = find_ffmpeg((config.get("general") or {}).get("ffmpegPath") or "", server)
    head = head_on(size, spacing)
    frames = Frames(session, ffmpeg, path, duration, embed=head)
    stored = stored_acts(row, model)
    frames.acts.update(stored)
    pair = TIMELINE["pair_s"]
    grid = timeline_grid(duration, spacing)
    on_grid = set(grid)
    # With the head, a grid frame's scores are the head's (it and the frames
    # HEAD_S either side); frames between grid points (narrowing a start
    # down) keep the model's own. A grid frame is saved once the head has
    # scored it, so a paused scan's saved grid frames are the head's.
    headed = {t: a for t, a in stored.items() if t in on_grid} if head else {}
    # "Seen here" strips from the same embeddings (never in the scan's way).
    strip = head and strip_ready()
    striped = dict((load_strips(scene_id) or {}).get("frames") or {}) if strip else {}

    def shown() -> dict:
        if not head:
            return frames.acts
        return {
            t: headed[t] if t in on_grid else a
            for t, a in frames.acts.items()
            if t in headed or t not in on_grid
        }

    def score_head(times: list[float]) -> None:
        todo = [t for t in times if t not in headed]
        last = duration - 1
        around = {round(u, 2) for t in todo for u in (t - HEAD_S, t, t + HEAD_S) if 0 <= u <= last}
        frames.score(around)
        frames.score(around, again=True)  # embeddings a paused scan didn't keep
        rows = []
        for t in todo:
            centre = frames.emb.get(t)
            if centre is None:
                headed[t] = None  # blank
                continue
            sides = [frames.emb.get(round(t + d, 2)) for d in (-HEAD_S, HEAD_S)]
            sides = [centre if side is None else side for side in sides]
            mean = [(a + b + c) / 3 for a, b, c in zip(sides[0], centre, sides[1], strict=True)]
            rows.append((t, centre + mean))
        names = head_classes()
        for (t, _), acts in zip(rows, head_scorer().scores([x for _, x in rows]), strict=True):
            headed[t] = all_acts(list(acts), names)
        nonlocal strip
        if strip:
            try:
                striped.update({t: None for t in todo if frames.emb.get(t) is None})
                good = [t for t, _ in rows]
                striped.update(zip(good, strip_scores([frames.emb[t] for t in good]), strict=True))
            except Exception as error:  # noqa: BLE001 - strips are extra
                sys.stderr.write(f"\x01w\x02Auto Seek couldn't work out the seen-here strips for scene {scene_id}: {error}\n")
                strip = False

    try:
        for i in range(0, len(grid), TIMELINE_BATCH):
            batch = grid[i : i + TIMELINE_BATCH]
            frames.score([*batch, *(partner_of(t, duration, pair) for t in batch)])
            if head:
                score_head(batch)
            save_timeline(scene_id, model, duration, shown(), {}, 0)
            if strip:
                save_strips(scene_id, striped, 0)
            if yields and page_waiting(scene_id):
                save_timeline(scene_id, model, duration, shown(), {}, 3)
                raise Paused(scene_id)
        # Narrow each act's first hit down to a few seconds: one middle frame
        # per act and round, all acts' frames cut together.
        spans = {act: list(span) for act, span in act_hits(shown(), duration).items()}
        while True:
            open_spans = {
                act: span
                for act, span in spans.items()
                if span[0] is not None and span[1] - span[0] > TIMELINE["refine_s"]
            }
            if not open_spans:
                break
            middles = {act: round((lo + hi) / 2, 2) for act, (lo, hi) in open_spans.items()}
            frames.score(
                [*middles.values(), *(partner_of(t, duration, pair) for t in middles.values())]
            )
            j_of = {act: ACTS.index(act) for act in middles}
            for act, t in middles.items():
                a, later = frames.acts.get(t), frames.acts.get(partner_of(t, duration, pair))
                if a is None:
                    spans[act][0] = t  # blank: can't tell; look later
                    continue
                score = a[j_of[act]] if later is None else min(a[j_of[act]], later[j_of[act]])
                spans[act][1 if score >= TIMELINE["threshold"] else 0] = t
        firsts = {act: span[1] for act, span in sorted(spans.items(), key=lambda kv: kv[1][1])}
        save_timeline(scene_id, model, duration, shown(), firsts, 1)
        if strip:  # done once every grid frame has its strip scores (else scan_strips finishes them)
            save_strips(scene_id, striped, 1 if all(t in striped for t in grid) else 0)
    except (FilesMissing, Paused):
        raise
    except Exception as error:
        save_timeline(scene_id, model, duration, shown(), {}, 2, str(error)[:500])
        raise
    return load_timeline(scene_id) or {}


REFINE_ROUNDS = 2  # 10 s narrowed to 2.5 s: about 1 s off on densely rescanned scenes
REFINE_MAX = 80  # starts per call


def refine_starts(args: dict, server: dict) -> dict:
    """Narrow the starts of a scanned timeline's blocks with the model's own
    scores. The page sends each as [act, lo, hi]: the last grid frame below
    the line and the first one past it. Each round scores the middle frame
    of every start at once and keeps the half the act begins in. The starts
    are kept (refined_start) and returned as [act, hi, start]; the timeline
    lists them from then on."""
    return {"starts": narrow_starts(str(int(args["scene_id"])), args.get("spans") or [], server)}


def narrow_starts(scene_id: str, items: list, server: dict) -> list:
    """refine_starts' work: [act, lo, hi] spans in, [act, hi, start] out."""
    data = stash_query(server, SCENE_QUERY, {"id": scene_id})
    files = (data.get("findScene") or {}).get("files") or []
    if not files or not files[0].get("duration"):
        raise ValueError("This scene has no video file")
    path, duration = files[0]["path"], float(files[0]["duration"])
    config = data["configuration"]
    settings = plugin_settings(config)
    size, _, _ = current_choice(settings)
    model = timeline_id(size, timeline_spacing(settings))
    row = load_timeline(scene_id)
    if not row or row["model"] != model or row["state"] != 1:
        return []
    spans = []
    for item in items[:REFINE_MAX]:
        try:
            act, lo, hi = str(item[0]), float(item[1]), float(item[2])
        except (TypeError, ValueError, IndexError):
            continue
        if act in SHOWN_ACTS and act not in DROPPED and 0 <= lo < hi <= duration:
            spans.append([act, lo, hi, hi])
    if not spans:
        return []
    session = scorer(threads_setting(settings), settings.get("disableDownload") is not True)
    ffmpeg = find_ffmpeg((config.get("general") or {}).get("ffmpegPath") or "", server)
    frames = Frames(session, ffmpeg, path, duration)
    for _ in range(REFINE_ROUNDS):
        middles = [round((lo + hi) / 2, 2) for _, lo, hi, _ in spans]
        frames.score(middles)
        for span, t in zip(spans, middles, strict=True):
            scores = frames.acts.get(t)
            if scores is None:
                span[1] = t  # blank: can't tell; look later
            else:
                span[2 if act_score(span[0], scores) >= TIMELINE["threshold"] else 1] = t
    starts = [[act, grid, start] for act, _, start, grid in spans]
    with contextlib.closing(cache()) as connection, connection:
        connection.executemany(
            "INSERT OR REPLACE INTO refined_start (scene_id, model, act, grid_s, start_s) "
            "VALUES (?, ?, ?, ?, ?)",
            [(scene_id, model, act, grid, start) for act, grid, start in starts],
        )
    return starts


def refined_starts(scene_id: str, model: str) -> list:
    """The starts op "refine" narrowed for this timeline: [act, grid_s, start_s]."""
    if not os.path.isfile(CACHE_PATH):
        return []
    with contextlib.closing(cache()) as connection:
        rows = connection.execute(
            "SELECT act, grid_s, start_s FROM refined_start WHERE scene_id = ? AND model = ?",
            (scene_id, model),
        ).fetchall()
    return [list(row) for row in rows if row[0] not in DROPPED]


# ── markers and scene tags ────────────────────────────────────────────────
#
# From a scanned timeline: a marker where each act clearly starts (one sex
# position at a time; every other act's blocks of at least 30 s), and a scene
# tag for each act with one. The review panel (op "markers"), the setting to
# add them after each scan, the Scenes page selection (op "bulk_markers") and
# the tasks all propose and save them here, so they always agree.

AUTO_TAG = "Auto Seek"  # on every marker Auto Seek adds
AUTO_FIELD = "auto_seek_tags"  # the scene custom field naming the scene tags it added
MARK_POSITIONS = ("cowgirl", "missionary", "doggy style", "prone bone", "side/spoon", "ballerina",
                  "stand & carry", "pile driving")  # fmt: skip
FINISH = ("facial", "in mouth", "on body", "creampie")
# Acts shown on the timeline but not written as markers ("timeline" in the act
# table), because a seed check found most of their markers wrong: handjob (12
# of 16; the model still calls blowjob with her hand on him "handjob") and
# fingering (23 of 37 even with the acts-pecb16-v3d head: mostly fingers
# during sex or oral on her). Fingers during sex is new and not checked as a
# marker yet.
UNMARKED = tuple(act for act in ACTS if ACT_INFO[act]["use"] == "timeline")
# Acts written as markers only when they start strongly: the mean score on the
# grid frames at the marker's start and 10 and 20 s on. Breast worship: weak
# starts were mostly her own hands or kissing; with this, 28 of 33 markers on
# fresh seed scenes were right (against about half without).
START_FLOOR = {"breast worship": 0.80}
# The four finishes look alike in the seconds around a cum shot, so the model
# often scores several at once. The timeline and markers show one act for
# them, scored as the most likely finish; the likeliest kind goes on its
# markers as a second tag.
CUMSHOT = "cumshot"
ACT_INFO[CUMSHOT] = {"label": "Cumshot", "colour": "#b98cff", "use": "marker", "tags": ["Cumshot", "Cum Shot", "Cum"]}  # the four finishes as one


def marked_acts() -> list[str]:
    """The acts a marker can have: those Auto Seek writes markers for (a
    subact only when it's split out as a marker of its own), cum shot as one."""
    return [a for a in SHOWN_ACTS if a == CUMSHOT or (ACT_INFO.get(a, {}).get("use") == "marker"
            and (not ACT_INFO[a].get("parent") or ACT_INFO[a].get("split")))]  # fmt: skip
FINISH_COLS = tuple(ACTS.index(a) for a in FINISH)
SHOWN_ACTS = tuple(a for a in ACTS if a not in FINISH) + (CUMSHOT,)


def act_score(act: str, scores: list) -> float:
    """An act's score on one frame (percent per ACTS), the cum shot's being
    its likeliest finish."""
    return max(scores[j] for j in FINISH_COLS) if act == CUMSHOT else scores[ACTS.index(act)]


def shown_scores(scores: list | None) -> list | None:
    """A frame's scores per ACTS as the timeline shows them (SHOWN_ACTS)."""
    if scores is None:
        return None
    return [v for j, v in enumerate(scores) if j not in FINISH_COLS] + [act_score(CUMSHOT, scores)]


def shown_firsts(firsts: dict) -> dict:
    """Each act's first hit as the timeline shows them: the cum shot's is
    its earliest finish's."""
    out = {act: t for act, t in firsts.items() if act not in FINISH}
    finishes = [t for act, t in firsts.items() if act in FINISH and t is not None]
    if finishes:
        out[CUMSHOT] = min(finishes)
    return out


def finish_kind(rows: list, a: float, b: float) -> str:
    """The finish a cum shot block from `a` to `b` most likely is."""
    inside = [s for t, s in rows if a <= t < b] or [s for _, s in rows]
    return max(FINISH, key=lambda act: sum(s[ACTS.index(act)] for s in inside))

# A finish block is not doubted for its length: on 45 held-out scenes with a block
# over 45 s, the human finish marker sat at the block's start (median), not at its
# end (cum stays in view for a minute). Doubted instead: a finish mid-scene when the
# tail has one too (MID_FINISH).
FINISH_TAIL = 0.25  # no finish found the usual way: look for a short one in this last share of the scene
FINISH_LOW = 0.5  # ...at this score (finishes are short, so the .8 / 30 s rules miss more than half)
FINISH_LEAD_S = 10  # the model calls a finish once cum shows; its marker starts this much earlier, on the lead-up
SWITCH_COST = 12  # changing position costs as much as a few weak frames
DENSE = 0.6  # share of a block's grid frames that must show the act (acts other than positions)
NEAR_S = 30  # a marker of the same tag this close already marks the act
def act_label(act: str) -> str:
    return ACT_INFO.get(act, {}).get("label") or act[:1].upper() + act[1:]


# The Stash tag an act's markers and scene tag use: the first of its "tags" (or
# its label) that a tag has as its name or an alias (any case), else the first,
# made as a new tag. StashDB's names where the label isn't one.
def tag_names(act: str) -> list[str]:
    return list(ACT_INFO.get(act, {}).get("tags") or [act_label(act)])


def match_tag(tags: list[dict], names: list[str]) -> dict | None:
    for name in (n.strip().lower() for n in names):
        for tag in tags:
            if tag["name"].strip().lower() == name:
                return tag
        for tag in tags:
            if any(alias.strip().lower() == name for alias in tag.get("aliases") or []):
                return tag
    return None


def act_stretches(points: list, duration: float, enter: float, stay: float = 0.5, spacing: float = 10) -> list:
    """Where an act clearly is (the plugin page's actStretches): from a frame
    at `enter`, held while frames stay at `stay`; blocks less than a minute
    apart join; blocks under 30 s go (both less in a short scene)."""
    bridge, least = min(60, duration / 10), min(30, duration / 20)
    found: list[list[float]] = []
    held = None
    for t, score in points:
        if held is not None and score >= stay and t <= held[1] + spacing / 2:
            held[1] = t + spacing
            continue
        held = None
        if score < enter:
            continue
        if found and t - found[-1][1] <= bridge:
            held = found[-1]
            held[1] = t + spacing
        else:
            held = [t, t + spacing]
            found.append(held)
    return [(a, b) for a, b in found if b - a >= least]


def position_stretches(rows: list, spacing: float, sure: float = 0.8) -> list:
    """One position at a time (or none): the most likely path through the
    grid frames, where each frame scores each position by the model's
    chance of it and changing costs SWITCH_COST. A stretch counts once one
    of its frames is `sure`."""
    cols = [ACTS.index(p) for p in MARK_POSITIONS]
    grid = [r for r in rows if abs(r[0] / spacing - round(r[0] / spacing)) < 1e-6]
    if len(grid) * 2 < len(rows):
        grid = list(rows)
    if not grid:
        return []
    prob = [[min(1 - 1e-4, max(1e-4, a[j] / 100)) for j in cols] for _, a in grid]
    emit = []
    for p in prob:
        none = sum(math.log(1 - q) for q in p)
        emit.append([none] + [none + math.log(q) - math.log(1 - q) for q in p])
    k_all = range(len(cols) + 1)
    best = emit[0][:]
    back = [[0] * len(k_all)]
    for e in emit[1:]:
        top = max(k_all, key=lambda k: best[k])
        moved = best[top] - SWITCH_COST
        back.append([k if best[k] >= moved else top for k in k_all])
        best = [max(best[k], moved) + e[k] for k in k_all]
    state = max(k_all, key=lambda k: best[k])
    path = [0] * len(grid)
    for i in range(len(grid) - 1, -1, -1):
        path[i] = state
        state = back[i][state]
    out, i = [], 0
    while i < len(grid):
        j = i
        while j + 1 < len(grid) and path[j + 1] == path[i]:
            j += 1
        k = path[i]
        if k and max(p[k - 1] for p in prob[i : j + 1]) >= sure:
            out.append((MARK_POSITIONS[k - 1], grid[i][0], grid[j][0] + spacing))
        i = j + 1
    return out


def act_blocks(rows: list, duration: float, spacing: float, threshold: float) -> list:
    """Where each act is, for markers and the timeline alike: (act, from, to)
    blocks, and (act, from, to, True) for a finish only the fallback found."""
    least = min(30, duration / 20)
    found = [s for s in position_stretches(rows, spacing) if s[2] - s[1] >= least]
    for j, act in enumerate(SHOWN_ACTS):
        if j == 0 or act in MARK_POSITIONS or act in DROPPED:
            continue
        points = [(t, act_score(act, a) / 100) for t, a in rows]
        for a, b in act_stretches(points, duration, threshold, 0.5, spacing):
            # Bridged spikes aren't a block: most of its grid frames must show the act.
            inside = [s for t, s in points if a <= t < b and abs(t / spacing - round(t / spacing)) < 1e-6]
            if not inside or sum(s >= 0.5 for s in inside) >= DENSE * len(inside):
                found.append((act, a, b))
    # No finish, or only ones that end before the scene's last quarter (mid-scene
    # ones the user often said no to): look from the end too.
    if all(b < (1 - FINISH_TAIL) * duration for act, a, b, *_ in found if act == CUMSHOT):
        found += [(act, a, b, True) for act, a, b in finish_fallback(rows, duration, spacing)]
    return found


def propose_markers(frames: list, duration: float, spacing: float, refined: dict, threshold: float) -> list:
    """The markers for a timeline's frames ([t, percents or None]). Each
    starts at its block's first sure frame (`grid`; a position stretch can
    begin on a weak frame where the path switched), or where the model
    narrowed that down to (`refined`, by (act, grid)); `lo` is the frame
    below the line just before, for narrowing."""
    rows = sorted((float(t), a) for t, a in frames if a is not None)
    found = act_blocks(rows, duration, spacing, threshold)
    markers = []
    for act, a, b, *fallback in found:
        if act in UNMARKED or ACT_INFO.get(act, {}).get("parent"):
            continue
        b = min(b, duration)
        sure = [t for t, s in rows if a <= t < b and act_score(act, s) / 100 >= threshold]
        grid = sure[0] if sure else a
        if act in START_FLOOR and start_strength(rows, act, grid) < START_FLOOR[act]:
            continue
        before = [t for t, s in rows if t < grid and act_score(act, s) / 100 < threshold]
        lo = before[-1] if before and before[-1] >= grid - spacing - 0.01 and not fallback else None
        start = refined.get((act, round(grid, 2)), grid)
        marker = {"act": act, "from": start, "to": b, "grid": grid, "lo": lo, "doubt": False}
        if act == CUMSHOT:
            marker.update({"from": max(0.0, start - FINISH_LEAD_S), "kind": finish_kind(rows, a, b)})
        others = [(x, y) for other, x, y, *_ in found if other != act and other not in MARK_POSITIONS and not ACT_INFO[other].get("parent")]
        markers += split_subacts(rows, marker, spacing, threshold, others)
    # A finish mid-scene with another near the end: the late one is the likelier
    # (hold set: wrong finishes 10 -> 8, the user's scenes 6 -> 1), so the early
    # one waits for a tick in Add markers.
    tail = (1 - FINISH_TAIL) * duration
    if any(m["act"] == CUMSHOT and m["to"] >= tail for m in markers):
        for m in markers:
            if m["act"] == CUMSHOT and m["to"] < tail:
                m["doubt"] = True
    markers.sort(key=lambda m: (m["from"], m["to"]))
    return join_breaks(markers, position_stretches(rows, spacing), min(BREAK_S, duration / 10))


def join_breaks(markers: list, positions: list, most: float) -> list:
    """A position left for at most `most` seconds and taken up again is one
    marker: another act came between (the camera on someone else, a kiss),
    not another position. With frames close together the path through the
    positions leaves one for such a break; 10 s apart it mostly holds on."""
    out, last = [], None
    for m in markers:
        act = m["act"]
        parent = ACT_INFO.get(act, {}).get("parent")
        if act in MARK_POSITIONS or parent in MARK_POSITIONS:
            if last and last["act"] == act and m["grid"] - last["to"] <= most and not any(
                    p not in (act, parent) and a < m["grid"] and b > last["to"] for p, a, b in positions):  # fmt: skip
                last["to"] = max(last["to"], m["to"])
                continue
            m = last = dict(m)
        out.append(m)
    return out


SUBACT_MIN_FRAMES = 2  # grid frames at a subact's bar (a one-frame gap bridged) before it gets a marker of its own
SPLIT_MIN_S = 30  # a parent piece left shorter than this by a split goes
SUBACT_JOIN_S = 30  # a subact's stretches this close together are one
BREAK_S = 60  # a position taken up again within this is one marker, as act_stretches bridges the other acts


def subact_stretches(rows: list, act: str, a: float, b: float, spacing: float) -> list:
    """Inside a block of `act`, the stretches where one of its marked
    subacts holds: (subact, from, to), on grid frames only (frames the
    start search added have no subact scores)."""
    kids = [k for k in SUBACTS.get(act, ()) if ACT_INFO[k]["use"] == "marker" and ACT_INFO[k].get("split")]
    grid = [(t, s) for t, s in rows if a <= t < b and abs(t / spacing - round(t / spacing)) < 1e-6]
    if not kids or not grid:
        return []
    best = []  # per grid frame: the subact at its bar with the highest score, or None
    for t, s in grid:
        on = [(s[ACT_INDEX[k]], k) for k in kids if s[ACT_INDEX[k]] >= ACT_INFO[k].get("bar", SUBACT_BAR) * 100]
        best.append(max(on)[1] if on else None)
    out, i = [], 0
    while i < len(grid):
        kid = best[i]
        if kid is None:
            i += 1
            continue
        j, hits = i, 1
        while j + 1 < len(grid) and (best[j + 1] == kid or (j + 2 < len(grid) and best[j + 2] == kid and best[j + 1] is None)):
            j += 1
            hits += best[j] == kid
        if hits >= SUBACT_MIN_FRAMES:
            start, end = grid[i][0], min(b, grid[j][0] + spacing)
            if out and out[-1][0] == kid and start - out[-1][2] <= SUBACT_JOIN_S:
                start = out.pop()[1]  # the same subact again soon after: one stretch
            out.append((kid, start, end))
        i = j + 1
    return out


def join_covered(parts: list, others: list) -> list:
    """A subact's stretches with a break of at most BREAK_S that another act
    (`others`: from, to) covers for the most part, as one: what hid the
    subact there was that act, not a turn to its parent."""
    out: list = []
    for kid, a, b in parts:
        if out and out[-1][0] == kid:
            end = out[-1][2]
            if a - end <= BREAK_S and any(min(a, y) - max(end, x) > (a - end) / 2 for x, y in others):
                out[-1] = (kid, out[-1][1], b)
                continue
        out.append((kid, a, b))
    return out


def split_subacts(rows: list, marker: dict, spacing: float, threshold: float, others: list = ()) -> list:
    """A parent act's marker with its subacts' stretches as markers of their
    own, the parent's marker split around them (pieces under SPLIT_MIN_S go)."""
    parts = join_covered(subact_stretches(rows, marker["act"], marker["from"], marker["to"], spacing), others)
    if not parts:
        return [tag_subact(rows, marker)]
    out, at = [], marker["from"]
    for kid, a, b in parts:
        if a - at >= SPLIT_MIN_S:
            out.append({**marker, "from": at, "to": a} if at == marker["from"] else
                       {"act": marker["act"], "from": at, "to": a, "grid": at, "lo": None, "doubt": False})
        out.append({"act": kid, "from": a, "to": b, "grid": a, "lo": None, "doubt": False})
        at = b
    if marker["to"] - at >= SPLIT_MIN_S:
        later = [t for t, s in rows if at <= t < marker["to"] and act_score(marker["act"], s) / 100 >= threshold]
        start = later[0] if later else at
        out.append({"act": marker["act"], "from": start, "to": marker["to"], "grid": start, "lo": None, "doubt": False})
    return [tag_subact(rows, m) for m in out]


def tag_subact(rows: list, marker: dict) -> dict:
    """A parent act's marker with a subact that isn't split out (its "split"
    off: standing doggy, as a marker of its own 7/15 right, as a tag 3/3) as
    its kind, a second tag: when its mean score over the marker reaches its bar."""
    act, a, b = marker["act"], marker["from"], marker["to"]
    kids = [k for k in SUBACTS.get(act, ()) if ACT_INFO[k]["use"] == "marker" and not ACT_INFO[k].get("split")]
    inside = [s for t, s in rows if a <= t < b]
    if not kids or not inside:
        return marker
    mean = {k: sum(s[ACT_INDEX[k]] for s in inside) / len(inside) / 100 for k in kids}
    best = max(kids, key=mean.get)
    return {**marker, "kind": best} if mean[best] >= ACT_INFO[best].get("bar", SUBACT_BAR) else marker


def start_strength(rows: list, act: str, start: float) -> float:
    """An act's mean score on the frames at `start` and 10 and 20 s on (those
    the scan has; 0 if none)."""
    scores = [act_score(act, s) / 100 for t, s in rows if any(abs(t - start - d) < 0.01 for d in (0, 10, 20))]
    return sum(scores) / len(scores) if scores else 0.0


def finish_fallback(rows: list, duration: float, spacing: float) -> list:
    """A finish the usual rules missed: from the end of the scene back, the
    last grid frame in its final FINISH_TAIL where a finish act scores at
    least FINISH_LOW, and the run of such frames it ends. Checked by hand:
    16 of 16 such picks showed cum in scenes with no finish marker."""
    cols = [ACTS.index(a) for a in FINISH]
    grid = [(t, a) for t, a in rows if abs(t / spacing - round(t / spacing)) < 1e-6] or list(rows)
    score = [max(a[j] for j in cols) / 100 for _, a in grid]
    tail = (1 - FINISH_TAIL) * duration
    last = next((i for i in range(len(grid) - 1, -1, -1) if grid[i][0] >= tail and score[i] >= FINISH_LOW), None)
    if last is None:
        return []
    first = last
    while first > 0 and score[first - 1] >= FINISH_LOW:
        first -= 1
    return [(CUMSHOT, grid[first][0], min(duration, grid[last][0] + spacing))]


def marker_plan(scene_id: str, server: dict, settings: dict, narrow: bool = True) -> dict | None:
    """The proposed markers for a scanned scene (None if it isn't scanned
    with the current model), their starts narrowed first unless `narrow`
    is off."""
    row = load_timeline(scene_id)
    spacing = timeline_spacing(settings)
    model = timeline_id(size_of(settings), spacing)
    if not timeline_on(settings) or not row or row["model"] != model or row["state"] != 1:
        return None
    dropped = [ACTS.index(act) for act in DROPPED]
    frames = [[t, a if a is None else [0 if j in dropped else v for j, v in enumerate(a)]] for t, a in row["frames"]]

    def plan() -> list:
        refined = {(act, round(grid, 2)): start for act, grid, start in refined_starts(scene_id, model)}
        markers = propose_markers(frames, row["duration"], spacing, refined, TIMELINE["threshold"])
        spans = [[m["act"], m["lo"], m["grid"]] for m in markers
                 if m["lo"] is not None and m["grid"] - m["lo"] > 1 and (m["act"], round(m["grid"], 2)) not in refined]  # fmt: skip
        return markers, spans

    markers, spans = plan()
    if narrow and spans:
        try:
            for i in range(0, len(spans), REFINE_MAX):
                narrow_starts(scene_id, spans[i : i + REFINE_MAX], server)
            markers, _ = plan()
        except FilesMissing:
            raise
        except Exception:  # the grid's starts, then
            pass
    return {"duration": row["duration"], "markers": markers, "narrowed": len(spans) if narrow else 0}


CONTEXT_QUERY = """
query AutoSeekMarkContext($id: ID!) {
  findScene(id: $id) { id tags { id name } scene_markers { id seconds primary_tag { id } tags { id } } %s }
  findTags(filter: { per_page: -1 }) { tags { id name aliases } }
}
"""


def mark_context(scene_id: str, server: dict) -> dict:
    """The scene's tags, markers and custom fields, and every tag. A Stash
    without custom fields on scenes (before 0.28) leaves them out."""
    try:
        data = stash_query(server, CONTEXT_QUERY % "custom_fields", {"id": scene_id})
    except ValueError as error:
        if "custom_fields" not in str(error):
            raise
        data = stash_query(server, CONTEXT_QUERY % "", {"id": scene_id})
    if not data.get("findScene"):
        raise ValueError("No such scene")
    return data


def tag_for(tags: list[dict], act: str) -> dict:
    found = match_tag(tags, tag_names(act))
    return {"id": found["id"], "name": found["name"]} if found else {"id": None, "name": tag_names(act)[0]}


def scene_proposal(scene_id: str, server: dict, settings: dict, narrow: bool = True) -> dict | None:
    """The review panel's list: each marker with its Stash tag, whether the
    act is marked already (`there`), by Auto Seek (`added`: that marker's
    id), or likely build-up (`doubt`); each act's scene tag with how long
    the act's markers last (`cover`) and whether the scene has it (`has`)."""
    plan = marker_plan(scene_id, server, settings, narrow)
    if plan is None:
        return None
    context = mark_context(scene_id, server)
    scene, tags = context["findScene"], context["findTags"]["tags"]
    auto = match_tag(tags, [AUTO_TAG])
    markers = []
    for m in plan["markers"]:
        tag = tag_for(tags, m["act"])
        # A cum shot is marked already by a marker for it or for any one finish.
        same = {t["id"] for t in [tag] + ([tag_for(tags, a) for a in FINISH] if m["act"] == CUMSHOT else []) if t["id"]}
        near = [old for old in scene["scene_markers"]
                if old["primary_tag"]["id"] in same and abs(old["seconds"] - m["from"]) <= NEAR_S]  # fmt: skip
        added = next((old["id"] for old in near if auto and any(t["id"] == auto["id"] for t in old["tags"])), None)
        kind = tag_for(tags, m["kind"]) if m.get("kind") else None
        markers.append({**m, "was": m["grid"], "tag": tag, "kind_tag": kind if kind and kind["name"] != tag["name"] else None,
                        "there": bool(near) and not added, "added": added})  # fmt: skip
    have = {t["id"] for t in scene["tags"]}
    cover: dict[str, float] = {}
    for m in plan["markers"]:
        for act in [m["act"]] + ([m["kind"]] if m.get("kind") else []):
            cover[act] = cover.get(act, 0) + m["to"] - m["from"]
    scene_tags, names = [], set()
    for act in cover:
        tag = tag_for(tags, act)
        if tag["name"] in names:
            continue
        names.add(tag["name"])
        scene_tags.append({"act": act, "tag": tag, "cover": cover[act], "has": bool(tag["id"] and tag["id"] in have)})
    # Then the scene head's tags (places, clothes, POV): those that reach
    # their bar ticked, those at half their bar or more offered unticked
    # ("maybe"); only an unreviewed run's picks are ever written unasked.
    sure = scene_tags_for(scene_id, server, settings)
    scores = scene_scores_cached(scene_id) if "scene" in MODEL else {}
    bars = scene_info().get("bars") or {} if "scene" in MODEL else {}
    maybe = sorted((t for t, b in bars.items() if t not in sure and scores.get(t, 0) >= 0.5 * b["bar"]), key=lambda t: -scores[t])
    for name in sure + maybe:
        tag = tag_for(tags, name)
        if tag["name"] not in names:
            names.add(tag["name"])
            scene_tags.append({"act": name, "tag": tag, "cover": None, "scene": True, "maybe": name in maybe,
                               "score": scores.get(name), "has": bool(tag["id"] and tag["id"] in have)})  # fmt: skip
    return {"duration": plan["duration"], "narrowed": plan["narrowed"], "markers": markers, "tags": scene_tags,
            "scene_tags": [t["name"] for t in scene["tags"]], "run": marker_run(scene_id)}  # fmt: skip


MARK_RULES = "m10"  # m10: a position (or subact) taken up again after a short break by another act is one marker; m9: reverse cowgirl and face sitting are markers of their own over their stretch (standing doggy stays a second tag), their parent's marker split around it; m8: reverse cowgirl, standing doggy and face sitting markers (the subact a second tag on its parent's marker); m2: patchy blocks dropped (DENSE); m3: one cum shot marker, its kind a second tag; m4: long finishes written, mid-scene ones doubted when the tail has one; m5: no handjob markers; m6: no fingering or breast worship markers either; m7: breast worship markers again, strong starts only  # bump when the marker rules change, so Refresh replaces older markers


def made_by(settings: dict) -> str:
    """The model, scan and marker rules a scene's markers come from now."""
    return f"{timeline_id(size_of(settings), timeline_spacing(settings))}/{MARK_RULES}"


def default_picks(proposal: dict) -> tuple[list, list]:
    """What the review panel ticks at first, and what an unreviewed run adds."""
    markers = [m for m in proposal["markers"] if not (m["there"] or m["added"] or m["doubt"])]
    tags = [t for t in proposal["tags"] if not t["has"] and not t.get("maybe")]
    return markers, tags


def marker_run(scene_id: str) -> dict | None:
    if not os.path.isfile(CACHE_PATH):
        return None
    with contextlib.closing(cache()) as connection:
        row = connection.execute(
            "SELECT markers, tags, markers_at, tags_at, undone_at, made_by, rejected FROM marker_run WHERE scene_id = ?",
            (scene_id,),
        ).fetchone()
    if row is None:
        return None
    return {"markers": json.loads(row[0]), "tags": json.loads(row[1]), "markers_at": row[2], "tags_at": row[3],
            "undone_at": row[4], "made_by": row[5], "rejected": json.loads(row[6] or "[]")}  # fmt: skip


def empty_run() -> dict:
    return {"markers": [], "tags": [], "markers_at": None, "tags_at": None, "undone_at": None, "made_by": None, "rejected": []}


def save_run(scene_id: str, run: dict) -> None:
    with contextlib.closing(cache()) as connection, connection:
        # An upsert, not a replace: the run and checked columns stay.
        connection.execute(
            "INSERT INTO marker_run (scene_id, markers, tags, markers_at, tags_at, undone_at, made_by, rejected) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(scene_id) DO UPDATE SET markers = excluded.markers, tags = excluded.tags, "
            "markers_at = excluded.markers_at, tags_at = excluded.tags_at, undone_at = excluded.undone_at, made_by = excluded.made_by, "
            "rejected = excluded.rejected",
            (scene_id, json.dumps(run["markers"]), json.dumps(run["tags"]), run["markers_at"], run["tags_at"],
             run["undone_at"], run["made_by"], json.dumps(run["rejected"])),
        )  # fmt: skip


def record_run(scene_id: str, markers: list, tags: list, did_markers: bool, did_tags: bool, by: str | None = None) -> dict:
    """Add to a scene's record. Markers are [id, act, seconds, end, primary
    tag id] (older records stop at seconds)."""
    run = marker_run(scene_id) or empty_run()
    run["markers"] += markers
    run["tags"] += [t for t in tags if t not in run["tags"]]
    if did_markers:
        run["markers_at"] = run["markers_at"] or now()
    if did_tags:
        run["tags_at"] = run["tags_at"] or now()
    if (did_markers or did_tags) and by:
        run["made_by"] = by
    save_run(scene_id, run)
    return run


MARKS_QUERY = """
query AutoSeekMarkCheck($id: ID!) {
  findScene(id: $id) { scene_markers { id seconds %s title primary_tag { id } tags { id } } }
  findTags(filter: { q: "Auto Seek", per_page: -1 }) { tags { id name aliases } }
}
"""


def same_tags(ids: list, rec: list, auto: str) -> bool:
    """Whether a marker still has the tags Auto Seek gave it: those recorded
    (rec[5]), or for a record from before they were, the Auto Seek tag and,
    on a cum shot, one more (its kind)."""
    if len(rec) > 5:
        return sorted(ids) == sorted(rec[5])
    return auto in ids and len(ids) <= (2 if rec[1] == CUMSHOT else 1)


def check_marks(scene_id: str, server: dict, run: dict) -> tuple[list, list, list, str | None]:
    """Sort a scene's recorded markers by what the viewer did to them since:
    untouched, edited (moved, retimed, renamed, retagged; with the marker as
    Stash has it) or missing (deleted in Stash). Edited markers are the
    viewer's now. Also returns the Auto Seek tag's id."""
    try:
        data = stash_query(server, MARKS_QUERY % "end_seconds", {"id": scene_id})
    except ValueError as error:
        if "end_seconds" not in str(error):
            raise
        data = stash_query(server, MARKS_QUERY % "", {"id": scene_id})
    live = {m["id"]: m for m in (data.get("findScene") or {}).get("scene_markers") or []}
    auto = match_tag(data["findTags"]["tags"], [AUTO_TAG])
    untouched, edited, missing = [], [], []
    for rec in run["markers"]:
        m = live.get(rec[0])
        if m is None:
            missing.append(rec)
            continue
        same = (abs(float(m["seconds"]) - rec[2]) < 0.01 and not (m.get("title") or "")
                and auto is not None and same_tags([t["id"] for t in m.get("tags") or []], rec, auto["id"])
                and (len(rec) < 4 or rec[3] is None or m.get("end_seconds") is None or abs(float(m["end_seconds"]) - rec[3]) < 0.01)
                and (len(rec) < 5 or m["primary_tag"]["id"] == rec[4]))  # fmt: skip
        (untouched if same else edited).append(rec if same else (rec, m))
    return untouched, edited, missing, auto and auto["id"]


def release_edited(server: dict, edited: list, auto: str | None) -> None:
    """Edited markers become the viewer's own: they lose the Auto Seek tag
    (so they count as hand-placed) and leave the record."""
    for _, m in edited:
        tags = [t["id"] for t in m.get("tags") or []]
        if auto in tags:
            with contextlib.suppress(ValueError):
                stash_query(server, "mutation AutoSeekKeep($input: SceneMarkerUpdateInput!) { sceneMarkerUpdate(input: $input) { id } }",
                            {"input": {"id": m["id"], "tag_ids": [t for t in tags if t != auto]}})  # fmt: skip


def drop_markers(server: dict, recs: list) -> None:
    for rec in recs:
        with contextlib.suppress(ValueError):  # deleted in Stash already
            stash_query(server, "mutation AutoSeekUnmark($id: ID!) { sceneMarkerDestroy(id: $id) }", {"id": rec[0]})


def drop_tags(scene_id: str, server: dict, tags: list) -> None:
    """Take scene tags ([id, name]) off a scene and out of its auto_seek_tags."""
    if not tags:
        return
    stash_query(server, "mutation AutoSeekTags($input: BulkSceneUpdateInput!) { bulkSceneUpdate(input: $input) { id } }",
                {"input": {"ids": [scene_id], "tag_ids": {"mode": "REMOVE", "ids": [t[0] for t in tags]}}})  # fmt: skip
    with contextlib.suppress(ValueError):
        field = (stash_query(server, "query AutoSeekField($id: ID!) { findScene(id: $id) { custom_fields } }",
                             {"id": scene_id})["findScene"] or {}).get("custom_fields") or {}  # fmt: skip
        names = [n.strip() for n in str(field.get(AUTO_FIELD) or "").split(",") if n.strip() and n.strip() not in {t[1] for t in tags}]
        update = {"partial": {AUTO_FIELD: ", ".join(names)}} if names else {"remove": [AUTO_FIELD]}
        stash_query(server, "mutation AutoSeekField($input: SceneUpdateInput!) { sceneUpdate(input: $input) { id } }",
                    {"input": {"id": scene_id, "custom_fields": update}})  # fmt: skip


MARKER_CREATE = "mutation AutoSeekMarker($input: SceneMarkerCreateInput!) { sceneMarkerCreate(input: $input) { id } }"


def add_marks(scene_id: str, server: dict, markers: list, acts: list, did_markers: bool = True, did_tags: bool = True,
              by: str | None = None) -> dict:  # fmt: skip
    """Save markers ({act, from, to}) and scene tags (acts) on a scene, with
    any tag they need, and keep what was added (marker_run). Markers carry
    the Auto Seek tag; scene tags are named in the scene's auto_seek_tags."""
    context = mark_context(scene_id, server)
    scene, tags = context["findScene"], context["findTags"]["tags"]
    made: dict[str, str] = {}

    def tag_id(name: str) -> str:
        found = match_tag(tags, [name])
        if found:
            return found["id"]
        if name not in made:
            made[name] = stash_query(server, "mutation AutoSeekTag($name: String!) { tagCreate(input: { name: $name }) { id } }",
                                     {"name": name})["tagCreate"]["id"]  # fmt: skip
        return made[name]

    added: list = []
    if markers:
        auto = tag_id(AUTO_TAG)
        ends = True
        for m in markers:
            primary = tag_id(tag_for(tags, m["act"])["name"])
            extra = [tag_id(tag_for(tags, m["kind"])["name"])] if m.get("kind") in (*FINISH, *SUBACTS.get(m["act"], ())) else []
            entry = {"scene_id": scene_id, "title": "", "seconds": float(m["from"]), "primary_tag_id": primary,
                     "tag_ids": [auto] + [t for t in extra if t != primary]}  # fmt: skip
            try:
                out = stash_query(server, MARKER_CREATE, {"input": {**entry, "end_seconds": float(m["to"])} if ends else entry})
            except ValueError as error:
                if not ends or "end_seconds" not in str(error):
                    raise
                ends = False  # a Stash before end times on markers
                out = stash_query(server, MARKER_CREATE, {"input": entry})
            added.append([out["sceneMarkerCreate"]["id"], m["act"], float(m["from"]), float(m["to"]) if ends else None, primary, entry["tag_ids"]])
    have = {t["id"] for t in scene["tags"]}
    new_tags = []
    for act in acts:
        tid = tag_id(tag_for(tags, act)["name"])
        if tid not in have and tid not in [t[0] for t in new_tags]:
            new_tags.append([tid, tag_for(tags, act)["name"]])
    if new_tags:
        stash_query(server, "mutation AutoSeekTags($input: BulkSceneUpdateInput!) { bulkSceneUpdate(input: $input) { id } }",
                    {"input": {"ids": [scene_id], "tag_ids": {"mode": "ADD", "ids": [t[0] for t in new_tags]}}})  # fmt: skip
        if "custom_fields" in scene:
            old = [n.strip() for n in str((scene.get("custom_fields") or {}).get(AUTO_FIELD) or "").split(",") if n.strip()]
            names = list(dict.fromkeys(old + [t[1] for t in new_tags]))
            with contextlib.suppress(ValueError):  # the tags stay, unlabelled
                stash_query(server, "mutation AutoSeekField($input: SceneUpdateInput!) { sceneUpdate(input: $input) { id } }",
                            {"input": {"id": scene_id, "custom_fields": {"partial": {AUTO_FIELD: ", ".join(names)}}}})  # fmt: skip
    record_run(scene_id, added, new_tags, did_markers, did_tags, by)
    return {"markers": added, "tags": new_tags}


def undo_marks(scene_id: str, server: dict, marker_ids: list | None = None, tags_only: bool = False) -> dict:
    """Take back what Auto Seek added to a scene (or only these markers, or
    only its scene tags). Markers the viewer has edited since stay, as the
    viewer's own. The scene keeps its record, so automatic runs don't add
    them again, and a refresh skips the markers taken back."""
    run = marker_run(scene_id)
    if not run:
        return {"markers": 0, "tags": 0}
    gone, edited, auto = [], [], None
    if marker_ids is not None:  # picked one by one in the review list
        gone = [m for m in run["markers"] if m[0] in marker_ids]
    elif not tags_only:
        untouched, edited, missing, auto = check_marks(scene_id, server, run)
        gone = untouched + missing
    drop_markers(server, gone)
    release_edited(server, edited, auto)
    tags = run["tags"] if marker_ids is None else []
    drop_tags(scene_id, server, tags)
    out = {id(m) for m in gone} | {id(rec) for rec, _ in edited}
    run["markers"] = [m for m in run["markers"] if id(m) not in out]
    run["rejected"] += [[m[1], m[2]] for m in gone]
    run["tags"] = [] if marker_ids is None else run["tags"]
    run["undone_at"] = now()
    save_run(scene_id, run)
    return {"markers": len(gone), "tags": len(tags)}


def not_rejected(markers: list, rejected: list) -> list:
    """Leave out markers the viewer took back before (same act within NEAR_S)."""
    return [m for m in markers if not any(act == m["act"] and abs(at - m["from"]) <= NEAR_S for act, at in rejected)]


def clear_for_refresh(scene_id: str, server: dict, markers: bool, tags: bool, plan: list | None = None) -> dict:
    """Before re-marking a scene: delete Auto Seek's untouched markers (if
    `markers`) and scene tags (if `tags`); edited markers become the
    viewer's own, deleted ones count as taken back. Markers the new `plan`
    has unchanged (act, start, end and kind) stay as they are, so Stash
    keeps their previews; the re-marking sees them as there already."""
    run = marker_run(scene_id) or empty_run()
    if markers:
        untouched, edited, missing, auto = check_marks(scene_id, server, run)
        kept = unchanged_marks(scene_id, server, untouched, plan or [])
        drop_markers(server, [m for m in untouched if m[0] not in kept])
        release_edited(server, edited, auto)
        run["rejected"] += [[m[1], m[2]] for m in missing]
        run["markers"] = [m for m in untouched if m[0] in kept]
        run["markers_at"] = None
    if tags:
        drop_tags(scene_id, server, run["tags"])
        run["tags"], run["tags_at"] = [], None
    save_run(scene_id, run)
    return run


KEEP_S = 0.5  # a refreshed marker this close in start and end to the old one is the same marker


def unchanged_marks(scene_id: str, server: dict, recs: list, plan: list) -> set:
    """Of Auto Seek's untouched marker records, the ids of those the new plan
    has again: same act, start and end within KEEP_S, and the same kind tag."""
    if not recs or not plan:
        return set()
    tags = mark_context(scene_id, server)["findTags"]["tags"]
    auto = match_tag(tags, [AUTO_TAG])
    kept: set = set()
    for rec in recs:
        extra = sorted(t for t in (rec[5] if len(rec) > 5 else []) if not auto or t != auto["id"])
        for m in plan:
            kind = match_tag(tags, tag_names(m["kind"])) if m.get("kind") else None
            if (m["act"] == rec[1] and abs(float(m["from"]) - rec[2]) <= KEEP_S
                    and (len(rec) < 4 or rec[3] is None or abs(float(m["to"]) - rec[3]) <= KEEP_S)
                    and extra == ([kind["id"]] if kind else [])):  # fmt: skip
                kept.add(rec[0])
                break
    return kept


def only_tag_ok(settings: dict, scene_tags: list[str]) -> bool:
    """The optional "Only scenes tagged" setting: no tag set, or the scene has it."""
    wanted = str(settings.get("onlyTag") or "").strip().lower()
    return not wanted or wanted in (name.strip().lower() for name in scene_tags)


def queued_marks(scene_id: str) -> dict | None:
    with contextlib.closing(cache()) as connection:
        row = connection.execute(
            "SELECT markers, tags, state, result, refresh FROM marker_queue WHERE scene_id = ?", (scene_id,)
        ).fetchone()
    return None if row is None else {"markers": bool(row[0]), "tags": bool(row[1]), "state": row[2],
                                      "result": json.loads(row[3]) if row[3] else None, "refresh": bool(row[4])}  # fmt: skip


def finish_queued(scene_id: str, state: str, result: dict) -> None:
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "UPDATE marker_queue SET state = ?, result = ? WHERE scene_id = ?", (state, json.dumps(result), scene_id)
        )
        if result.get("markers") or result.get("tags"):  # what this scene got came from its run
            connection.execute(
                "UPDATE marker_run SET run_id = (SELECT run_id FROM marker_queue WHERE scene_id = ?) WHERE scene_id = ?",
                (scene_id, scene_id),
            )


def auto_marks(scene_id: str, server: dict, settings: dict, markers: bool = False, tags: bool = False) -> dict:
    """After a scene's scan: add its markers and scene tags when the settings
    (within "Only scenes tagged"), a Scenes page selection or a task ask for
    them, once per scene. Returns what was added."""
    asked = queued_marks(scene_id)
    if asked and asked["state"] != "queued":
        asked = None
    want_m = markers or (asked or {}).get("markers") or settings.get("autoMarkers") is True
    want_t = tags or (asked or {}).get("tags") or settings.get("autoTags") is True
    run = marker_run(scene_id) or {}
    refresh = bool(asked and asked["refresh"])
    if refresh:  # replacing older markers: what the scene had before
        want_m, want_t = asked["markers"], asked["tags"]
    else:
        want_m = bool(want_m and not run.get("markers_at"))
        want_t = bool(want_t and not run.get("tags_at"))
    result = {"markers": 0, "tags": 0}
    try:
        # A refresh clears the older markers only once the new scan is there.
        if refresh and (want_m or want_t) and (plan := marker_plan(scene_id, server, settings, narrow=want_m)) is not None:
            run = clear_for_refresh(scene_id, server, want_m, want_t, [m for m in plan["markers"] if not m["doubt"]])
        if want_m or want_t:
            proposal = scene_proposal(scene_id, server, settings, narrow=want_m)
            if proposal is None:
                result["error"] = "not scanned"
            elif asked or only_tag_ok(settings, proposal["scene_tags"]):
                picks, acts = default_picks(proposal)
                picks = not_rejected(picks, run.get("rejected") or [])
                extra = scene_tags_for(scene_id, server, settings) if want_t else []
                out = add_marks(scene_id, server, picks if want_m else [], ([t["act"] for t in acts] + extra) if want_t else [],
                                want_m, want_t, made_by(settings))  # fmt: skip
                result = {"markers": len(out["markers"]), "tags": len(out["tags"]), "duration": proposal["duration"],
                          "marks": [[m[1], m[2]] for m in out["markers"]]}  # fmt: skip
            else:
                result["skipped"] = "not tagged"
        elif asked:
            result["skipped"] = "added before"
    except FilesMissing:
        raise
    except Exception as error:
        if asked:
            finish_queued(scene_id, "failed", {**result, "error": str(error)[:300]})
        raise
    if asked:
        finish_queued(scene_id, "done", result)
    return result


def markers_view(args: dict, server: dict) -> dict:
    """Op "markers": the review panel's list for a scanned scene."""
    scene_id = str(int(args["scene_id"]))
    proposal = scene_proposal(scene_id, server, settings_now(server), narrow=args.get("narrow", True) is not False)
    return proposal or {"markers": [], "tags": [], "error": "This scene isn't scanned with the current model yet"}


def save_marks(args: dict, server: dict) -> dict:
    """Op "save_markers": the markers ({act, from, to}) and scene tags (acts)
    the viewer ticked."""
    scene_id = str(int(args["scene_id"]))
    markers = []
    for m in args.get("markers") or []:
        if m.get("act") in SHOWN_ACTS and 0 <= float(m["from"]) < float(m["to"]):
            kinds = FINISH if m["act"] == CUMSHOT else SUBACTS.get(m["act"], ())
            kind = {"kind": m["kind"]} if m.get("kind") in kinds else {}
            markers.append({"act": m["act"], "from": float(m["from"]), "to": float(m["to"]), **kind})
    known = set(scene_info().get("bars") or {}) if "scene" in MODEL else set()
    acts = [a for a in args.get("tags") or [] if a in ACTS or a == CUMSHOT or a in known]
    return add_marks(scene_id, server, markers, acts, bool(markers), bool(acts), made_by(settings_now(server)))


def undo_view(args: dict, server: dict) -> dict:
    """Op "undo_markers": a scene's (or the listed scenes') Auto Seek
    markers and scene tags, or only `marker_ids`."""
    ids = [str(int(i)) for i in args.get("ids") or [args["scene_id"]]]
    only = [str(i) for i in args["marker_ids"]] if args.get("marker_ids") else None
    done = {"markers": 0, "tags": 0}
    for scene_id in ids:
        out = undo_marks(scene_id, server, only, args.get("tags_only") is True)
        done = {k: done[k] + out[k] for k in done}
    return done


def bulk_marks(args: dict, server: dict) -> dict:
    """Op "bulk_markers": queue the selected scenes for the background
    worker, which scans any not scanned yet and then marks them."""
    ids = [str(int(i)) for i in args.get("ids") or []][:5000]
    markers, tags = bool(args.get("markers", True)), bool(args.get("tags", False))
    settings = settings_now(server)
    if not timeline_on(settings):
        raise ValueError('Markers come from the whole-scene scan, which is off ("Don\'t scan whole scenes")')
    with contextlib.closing(cache()) as connection, connection:
        connection.executemany(
            "INSERT OR REPLACE INTO marker_queue (scene_id, markers, tags, added_at, state, result) VALUES (?, ?, ?, ?, 'queued', NULL)",
            [(i, int(markers), int(tags), now()) for i in ids],
        )
        connection.executemany(
            "INSERT INTO pending (scene_id, added_at, priority) VALUES (?, ?, 1) "
            "ON CONFLICT(scene_id) DO UPDATE SET priority = max(priority, 1)",
            [(i, now()) for i in ids],
        )
    start_worker(server)
    return bulk_status({"ids": ids}, server)


FIND_IDS = "query AutoSeekFilter($f: SceneFilterType, $ff: FindFilterType) { findScenes(scene_filter: $f, filter: $ff) { count scenes { id } } }"


def run_scenes(args: dict, server: dict) -> list[str]:
    """The scenes a run is about: the listed `ids`, or every scene a Stash
    scene filter matches (`scene_filter` as the Scenes page builds it, with
    its search text `q`), in the list's order."""
    if args.get("ids") is not None:
        return list(dict.fromkeys(str(int(i)) for i in args["ids"]))
    find = {"per_page": -1}
    if args.get("q"):
        find["q"] = str(args["q"])
    for key in ("sort", "direction"):
        if args.get(key):
            find[key] = args[key]
    data = stash_query(server, FIND_IDS, {"f": args.get("scene_filter") or {}, "ff": find})
    return list(dict.fromkeys(s["id"] for s in data["findScenes"]["scenes"]))


def filter_check(args: dict, server: dict) -> dict:
    """Op "filter_check": what a run over a filter (or selection) would do:
    how many scenes, how many scanned already and how many marked before."""
    return bulk_check({"ids": run_scenes(args, server)}, server)


def start_run(args: dict, server: dict) -> dict:
    """Op "start_run": queue a filter's (or selection's) scenes as one run
    for the background worker, which scans any not scanned yet and marks them."""
    ids = run_scenes(args, server)
    markers, tags = bool(args.get("markers", True)), bool(args.get("tags", False))
    if not ids:
        raise ValueError("No scenes match")
    if not timeline_on(settings_now(server)):
        raise ValueError('Markers come from the whole-scene scan, which is off ("Don\'t scan whole scenes")')
    source = {k: args[k] for k in ("scene_filter", "q", "sort", "direction") if args.get(k)} if args.get("ids") is None else {"ids": len(ids)}
    name = str(args.get("name") or "").strip()[:120] or f"{len(ids)} scene{'' if len(ids) == 1 else 's'}"
    with contextlib.closing(cache()) as connection, connection:
        run_id = connection.execute(
            "INSERT INTO run (name, source, markers, tags, total, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (name, json.dumps(source), int(markers), int(tags), len(ids), now()),
        ).lastrowid
        connection.executemany(
            "INSERT OR REPLACE INTO marker_queue (scene_id, markers, tags, added_at, state, result, run_id) VALUES (?, ?, ?, ?, 'queued', NULL, ?)",
            [(i, int(markers), int(tags), now(), run_id) for i in ids],
        )
        connection.executemany(
            "INSERT INTO pending (scene_id, added_at, priority) VALUES (?, ?, 1) "
            "ON CONFLICT(scene_id) DO UPDATE SET priority = max(priority, 1)",
            [(i, now()) for i in ids],
        )
    start_worker(server)
    return run_status({"run_id": run_id}, server)


def run_status(args: dict, server: dict) -> dict:
    """Op "run_status": one run's progress, counted in the database (not per
    scene): queued / done / failed scenes and the markers and tags added."""
    run_id = int(args["run_id"])
    with contextlib.closing(cache()) as connection:
        row = connection.execute("SELECT id, name, markers, tags, total, created_at FROM run WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise ValueError(f"No run {run_id}")
        rows = connection.execute("SELECT state, result FROM marker_queue WHERE run_id = ?", (run_id,)).fetchall()
        marked, checked = connection.execute(
            "SELECT count(*), count(checked_at) FROM marker_run WHERE run_id = ?", (run_id,)
        ).fetchone()
    count = {"queued": 0, "done": 0, "failed": 0, "paused": 0, "cancelled": 0}
    added = {"markers": 0, "tags": 0}
    for state, result in rows:
        count[state] = count.get(state, 0) + 1
        if result:
            out = json.loads(result)
            added = {k: added[k] + int(out.get(k) or 0) for k in added}
    # Scenes a later run took over count as finished here.
    moved = max(0, row[4] - len(rows))
    return {"run_id": row[0], "name": row[1], "markers": bool(row[2]), "tags": bool(row[3]), "total": row[4], "created_at": row[5],
            "queued": count["queued"], "done": count["done"] + moved, "failed": count["failed"], "paused": count["paused"],
            "cancelled": count["cancelled"], "added": added, "finished": count["queued"] == 0 and count["paused"] == 0,
            "marked": marked, "checked": checked}  # fmt: skip


def run_action(args: dict, server: dict) -> dict:
    """Op "run_action": pause, resume, cancel or undo one run. Pause and
    cancel take its waiting scenes off the worker's list (a paused run keeps
    them for Resume); undo also takes back what the run added, as Undo does
    on a scene: markers edited since stay as the viewer's."""
    run_id, action = int(args["run_id"]), args.get("action")
    if action not in ("pause", "resume", "cancel", "undo"):
        raise ValueError(f"unknown run action: {action!r}")
    with contextlib.closing(cache()) as connection, connection:
        if action == "resume":
            ids = [r[0] for r in connection.execute("SELECT scene_id FROM marker_queue WHERE run_id = ? AND state = 'paused'", (run_id,))]
            connection.execute("UPDATE marker_queue SET state = 'queued' WHERE run_id = ? AND state = 'paused'", (run_id,))
            connection.executemany(
                "INSERT INTO pending (scene_id, added_at, priority) VALUES (?, ?, 1) "
                "ON CONFLICT(scene_id) DO UPDATE SET priority = max(priority, 1)",
                [(i, now()) for i in ids],
            )
        else:
            waiting = ("queued",) if action == "pause" else ("queued", "paused")
            marks = ",".join("?" * len(waiting))
            ids = [r[0] for r in connection.execute(
                f"SELECT scene_id FROM marker_queue WHERE run_id = ? AND state IN ({marks})", (run_id, *waiting))]  # fmt: skip
            connection.execute(
                f"UPDATE marker_queue SET state = ? WHERE run_id = ? AND state IN ({marks})",
                ("paused" if action == "pause" else "cancelled", run_id, *waiting),
            )
            for i in range(0, len(ids), 500):
                part = ids[i : i + 500]
                connection.execute(f"DELETE FROM pending WHERE scene_id IN ({','.join('?' * len(part))})", part)
        marked = [r[0] for r in connection.execute("SELECT scene_id FROM marker_run WHERE run_id = ?", (run_id,))] if action == "undo" else []
    if action == "resume":
        start_worker(server)
    undone = {"markers": 0, "tags": 0}
    for scene_id in marked:
        out = undo_marks(scene_id, server)
        undone = {k: undone[k] + out[k] for k in undone}
    return {**run_status({"run_id": run_id}, server), "undone": undone}


def run_scene_list(args: dict, server: dict) -> dict:
    """Op "run_scenes": the scenes a run added markers or tags to, in the
    order it did, each with how many markers it has and whether the viewer
    checked it on the Check page."""
    with contextlib.closing(cache()) as connection:
        rows = connection.execute(
            "SELECT r.scene_id, r.markers, r.checked_at FROM marker_run r LEFT JOIN marker_queue q ON q.scene_id = r.scene_id "
            "WHERE r.run_id = ? ORDER BY q.rowid", (int(args["run_id"]),),
        ).fetchall()  # fmt: skip
    return {"scenes": [{"scene_id": s, "markers": len(json.loads(m or "[]")), "checked": bool(c)} for s, m, c in rows]}


def act_of_tag(name: str) -> str | None:
    """The act whose marker tag this is (its name, any case), if any."""
    name = (name or "").strip().lower()
    return next((act for act in marked_acts() if name in (n.lower() for n in tag_names(act))), None)


def check_view(args: dict, server: dict) -> dict:
    """Op "check_markers": a scene's markers for the Check page, Auto Seek's
    (still as it wrote them) and the viewer's, with the acts a marker can be
    changed to."""
    scene_id = str(int(args["scene_id"]))
    context = mark_context(scene_id, server)
    names = {t["id"]: t["name"] for t in context["findTags"]["tags"]}
    run = marker_run(scene_id) or empty_run()
    try:
        live = stash_query(server, MARKS_QUERY % "end_seconds", {"id": scene_id})["findScene"]["scene_markers"]
    except ValueError as error:
        if "end_seconds" not in str(error):
            raise
        live = stash_query(server, MARKS_QUERY % "", {"id": scene_id})["findScene"]["scene_markers"]
    untouched = {rec[0] for rec in check_marks(scene_id, server, run)[0]} if run["markers"] else set()
    markers = []
    for m in sorted(live, key=lambda m: float(m["seconds"])):
        tag = names.get(m["primary_tag"]["id"], "")
        markers.append({"id": m["id"], "from": float(m["seconds"]), "to": m.get("end_seconds"), "tag": tag,
                        "act": act_of_tag(tag), "auto": m["id"] in untouched})  # fmt: skip
    return {"scene_id": scene_id, "markers": markers, "checked": bool(scene_checked(scene_id)),
            "acts": [[act, act_label(act)] for act in marked_acts()]}


def scene_checked(scene_id: str) -> str | None:
    with contextlib.closing(cache()) as connection:
        row = connection.execute("SELECT checked_at FROM marker_run WHERE scene_id = ?", (scene_id,)).fetchone()
    return row[0] if row else None


def edit_mark(args: dict, server: dict) -> dict:
    """Op "edit_marker": change one marker's act and/or start, or remove it.
    An Auto Seek marker changed here becomes the viewer's own (it loses the
    Auto Seek tag and leaves the record, as an edit in Stash would); one
    removed here is taken back as Undo does, so it isn't added again."""
    scene_id, marker_id = str(int(args["scene_id"])), str(args["marker_id"])
    run = marker_run(scene_id) or empty_run()
    rec = next((r for r in run["markers"] if r[0] == marker_id), None)
    if args.get("remove"):
        if rec is not None:
            undo_marks(scene_id, server, [marker_id])
        else:
            stash_query(server, "mutation AutoSeekUnmark($id: ID!) { sceneMarkerDestroy(id: $id) }", {"id": marker_id})
        return check_view({"scene_id": scene_id}, server)
    context = mark_context(scene_id, server)
    tags = context["findTags"]["tags"]
    live = next((m for m in context["findScene"]["scene_markers"] if m["id"] == marker_id), None)
    if live is None:
        raise ValueError("That marker is gone")
    auto = match_tag(tags, [AUTO_TAG])
    change = {"id": marker_id, "tag_ids": [t["id"] for t in live.get("tags") or [] if not auto or t["id"] != auto["id"]]}
    if args.get("act"):
        if args["act"] not in marked_acts():
            raise ValueError(f"unknown act: {args['act']!r}")
        found = match_tag(tags, tag_names(args["act"]))
        change["primary_tag_id"] = found["id"] if found else stash_query(
            server, "mutation AutoSeekTag($name: String!) { tagCreate(input: { name: $name }) { id } }", {"name": tag_names(args["act"])[0]}
        )["tagCreate"]["id"]
        change["tag_ids"] = [t for t in change["tag_ids"] if t != change["primary_tag_id"]]
    if args.get("from") is not None:
        change["seconds"] = max(0.0, float(args["from"]))
    stash_query(server, "mutation AutoSeekKeep($input: SceneMarkerUpdateInput!) { sceneMarkerUpdate(input: $input) { id } }", {"input": change})
    if rec is not None:
        run["markers"] = [r for r in run["markers"] if r[0] != marker_id]
        save_run(scene_id, run)
    return check_view({"scene_id": scene_id}, server)


def check_scene(args: dict, server: dict) -> dict:
    """Op "check_scene": the viewer went through this scene (or, checked
    false, wants to again)."""
    scene_id = str(int(args["scene_id"]))
    with contextlib.closing(cache()) as connection, connection:
        connection.execute("INSERT OR IGNORE INTO marker_run (scene_id) VALUES (?)", (scene_id,))
        connection.execute("UPDATE marker_run SET checked_at = ? WHERE scene_id = ?", (now() if args.get("checked", True) else None, scene_id))
    return {"scene_id": scene_id, "checked": args.get("checked", True) is not False}


def runs_view(args: dict, server: dict) -> dict:
    """Op "runs": the latest runs, newest first, each with its progress."""
    with contextlib.closing(cache()) as connection:
        ids = [r[0] for r in connection.execute("SELECT id FROM run ORDER BY id DESC LIMIT ?", (int(args.get("limit") or 20),))]
    return {"runs": [run_status({"run_id": i}, server) for i in ids]}


def bulk_check(args: dict, server: dict) -> dict:
    """Op "bulk_check": of the selected scenes, how many are scanned with the
    current model, and how many have had their markers already."""
    ids = [str(int(i)) for i in args.get("ids") or []]
    settings = settings_now(server)
    model = timeline_id(size_of(settings), timeline_spacing(settings))
    scanned = marked = 0
    with contextlib.closing(cache()) as connection:
        for i in range(0, len(ids), 500):
            part = ids[i : i + 500]
            marks = ",".join("?" * len(part))
            scanned += connection.execute(
                f"SELECT count(*) FROM timeline WHERE model = ? AND state = 1 AND scene_id IN ({marks})", (model, *part)
            ).fetchone()[0]
            marked += connection.execute(
                f"SELECT count(*) FROM marker_run WHERE markers_at IS NOT NULL AND scene_id IN ({marks})", part
            ).fetchone()[0]
    return {"total": len(ids), "scanned": scanned, "marked": marked, "timeline": timeline_on(settings)}


def bulk_status(args: dict, server: dict) -> dict:
    """Op "bulk_status": each selected scene's state: queued, scanning (with
    how far), done or failed (with what was added)."""
    ids = [str(int(i)) for i in args.get("ids") or []]
    out = {}
    for scene_id in ids:
        asked = queued_marks(scene_id)
        if asked is None:
            out[scene_id] = {"state": "none"}
            continue
        if asked["state"] != "queued":
            out[scene_id] = {"state": asked["state"], **(asked["result"] or {})}
            continue
        row = load_timeline(scene_id)
        state = {"state": "queued"}
        if row and row["state"] == 0 and row["duration"]:
            grid = timeline_grid(row["duration"], _spacing_of(row))
            state = {"state": "scanning", "done": len({t for t, _ in row["frames"]} & set(grid)) / max(1, len(grid))}
        elif row and row["state"] == 1:
            state = {"state": "marking"}
        out[scene_id] = state
    return {"scenes": out}


def _spacing_of(row: dict) -> float:
    """The grid spacing a timeline row was scanned at (its model id ends in x<spacing>)."""
    for part in row["model"].split("/"):
        if part.startswith("x"):
            with contextlib.suppress(ValueError):
                return float(part[1:].split("+")[0])
    return TIMELINE["spacing_s"]


def markers_task(args: dict, server: dict) -> dict:
    """Tasks → Add markers to scanned scenes: every scene scanned with the
    current model that hasn't had its markers yet (within "Only scenes
    tagged"); scene tags too when "Tag scenes after a scan" is on."""
    lower_priority()
    settings = settings_now(server)
    model = timeline_id(size_of(settings), timeline_spacing(settings))
    with contextlib.closing(cache()) as connection:
        ids = [r[0] for r in connection.execute(
            "SELECT t.scene_id FROM timeline t LEFT JOIN marker_run r ON r.scene_id = t.scene_id "
            "WHERE t.model = ? AND t.state = 1 AND r.markers_at IS NULL ORDER BY t.updated_at DESC", (model,))]  # fmt: skip
    added = scenes = failed = 0
    progress(0, f"Auto Seek: {len(ids)} scanned scenes to mark")
    for n, scene_id in enumerate(ids, 1):
        try:
            out = auto_marks(scene_id, server, settings, markers=True, tags=settings.get("autoTags") is True)
            added += out["markers"]
            scenes += bool(out["markers"] or out["tags"])
        except FilesMissing:
            raise
        except Exception:
            failed += 1
        if n % 5 == 0 or n == len(ids):
            progress(n / len(ids), f"Auto Seek: {n}/{len(ids)} scenes, {added} markers added")
    return {"markers": added, "scenes": scenes, "failed": failed}


def remove_task(args: dict, server: dict) -> dict:
    """Tasks → Remove Auto Seek markers: every marker carrying the Auto Seek
    tag, and the scene tags Auto Seek added. The viewer's own stay."""
    with contextlib.closing(cache()) as connection:
        ids = [r[0] for r in connection.execute("SELECT scene_id FROM marker_run")]
    removed = {"markers": 0, "tags": 0}
    for n, scene_id in enumerate(ids, 1):
        out = undo_marks(scene_id, server)
        removed = {k: removed[k] + out[k] for k in removed}
        if n % 10 == 0:
            progress(n / max(1, len(ids)), f"Auto Seek: {n}/{len(ids)} scenes")
    # Markers saved before Auto Seek kept a record of them.
    tags = stash_query(server, "query AutoSeekTagId($q: String!) { findTags(filter: { q: $q, per_page: -1 }) { tags { id name } } }",
                       {"q": AUTO_TAG})["findTags"]["tags"]  # fmt: skip
    auto = match_tag(tags, [AUTO_TAG])
    if auto:
        left = stash_query(server, "query AutoSeekLeft($t: [ID!]) { findSceneMarkers(scene_marker_filter: { tags: { value: $t, modifier: INCLUDES } }, filter: { per_page: -1 }) { scene_markers { id title tags { id } } } }",
                           {"t": [auto["id"]]})["findSceneMarkers"]["scene_markers"]  # fmt: skip
        mine = [m for m in left if (m.get("title") or "") or [t["id"] for t in m.get("tags") or []] != [auto["id"]]]
        release_edited(server, [(None, m) for m in mine], auto["id"])
        for marker in left:
            if marker in mine:
                continue
            with contextlib.suppress(ValueError):
                stash_query(server, "mutation AutoSeekUnmark($id: ID!) { sceneMarkerDestroy(id: $id) }", {"id": marker["id"]})
                removed["markers"] += 1
    progress(1, f"Auto Seek: removed {removed['markers']} markers and {removed['tags']} scene tags")
    return removed


def refresh_task(args: dict, server: dict) -> dict:
    """Tasks → Refresh Auto Seek markers: every scene whose markers or scene
    tags came from an older model or older marker rules is queued; the
    background worker scans it again with the current model, then replaces
    Auto Seek's untouched markers and tags. Edited markers stay as the
    viewer's own; markers taken back or deleted aren't added again; scenes
    the viewer undid entirely are left alone."""
    settings = settings_now(server)
    if not timeline_on(settings):
        raise ValueError('Markers come from the whole-scene scan, which is off ("Don\'t scan whole scenes")')
    current = made_by(settings)
    with contextlib.closing(cache()) as connection:
        rows = connection.execute(
            "SELECT r.scene_id, r.markers_at IS NOT NULL, r.tags_at IS NOT NULL, t.model = ? AND t.state = 1 "
            "FROM marker_run r LEFT JOIN timeline t ON t.scene_id = r.scene_id "
            "WHERE (r.markers_at IS NOT NULL OR r.tags_at IS NOT NULL) AND (r.made_by IS NULL OR r.made_by != ?) "
            "AND NOT (r.undone_at IS NOT NULL AND r.markers = '[]' AND r.tags = '[]')",
            (timeline_id(size_of(settings), timeline_spacing(settings)), current)).fetchall()  # fmt: skip
    with contextlib.closing(cache()) as connection, connection:
        connection.executemany(
            "INSERT OR REPLACE INTO marker_queue (scene_id, markers, tags, added_at, state, result, refresh) "
            "VALUES (?, ?, ?, ?, 'queued', NULL, 1)", [(r[0], int(r[1]), int(r[2]), now()) for r in rows])  # fmt: skip
        # Scenes whose scan is current only need re-marking (seconds): ahead
        # of selected scenes still to scan; the rest scan in the background.
        connection.executemany(
            "INSERT INTO pending (scene_id, added_at, priority) VALUES (?, ?, ?) "
            "ON CONFLICT(scene_id) DO UPDATE SET priority = max(priority, excluded.priority)",
            [(r[0], now(), 2 if r[3] else 0) for r in rows],
        )
    if rows:
        start_worker(server)
    progress(1, f"Auto Seek: {len(rows)} scenes queued to refresh their markers in the background")
    return {"queued": len(rows)}


def analyse_scene(scene_id: str, server: dict, eager: bool = False) -> dict:
    """Find the start of one scene and cache it. `eager` (someone is waiting
    for it) cuts each pass's frames in parallel."""
    started = time.monotonic()
    data = stash_query(server, SCENE_QUERY, {"id": scene_id})
    queried = time.monotonic()
    files = (data.get("findScene") or {}).get("files") or []
    if not files or not files[0].get("duration"):
        raise ValueError("This scene has no video file")
    path, duration = files[0]["path"], float(files[0]["duration"])
    config = data["configuration"]
    general = config.get("general") or {}
    live: list[list[float]] = []
    status = {"phase": "loading"}
    if eager:  # someone is watching the strip
        write_progress(scene_id, duration, live, "loading")
    settings = plugin_settings(config)
    _, stage, current_id = current_choice(settings)
    try:
        session = scorer(threads_setting(settings), settings.get("disableDownload") is not True)
    except Exception:
        # e.g. still downloading: the player should see the download instead
        with contextlib.suppress(OSError):
            os.remove(progress_path(scene_id))
        raise
    ffmpeg = find_ffmpeg(general.get("ffmpegPath") or "", server)
    frames = Frames(session, ffmpeg, path, duration)
    timings = frames.timings

    def on_phase(name: str) -> None:
        status["phase"] = name
        if eager:
            write_progress(scene_id, duration, live, name)

    pair = RULE.get("pair_s") or 0

    def partner(t: float) -> float:
        return partner_of(t, duration, pair)

    def stage_at(t: float) -> float | None:
        acts = frames.acts[round(t, 2)]
        return None if acts is None else stage_score(acts, stage)

    def paired(t: float) -> float | None:
        # Each frame with its partner a few seconds later: a frame is only as
        # sure as the less sure of the two (a blank partner doesn't count).
        score, later = stage_at(t), stage_at(partner(t)) if pair else None
        return min(score, later) if score is not None and later is not None else score

    def score_at(times: list[float]) -> list[float | None]:
        drawn: set[float] = set()

        def draw() -> None:
            # Each bar as soon as its frames are scored, not once the batch is.
            for t in times:
                keys = (round(t, 2), round(partner(t), 2)) if pair else (round(t, 2),)
                if t in drawn or not all(key in frames.acts for key in keys):
                    continue
                drawn.add(t)
                score = paired(t)
                if score is not None:
                    live.append([round(t, 2), round(score, 4)])
                    if eager:  # someone is watching the strip fill in
                        write_progress(scene_id, duration, live, status["phase"])

        frames.on_frame = draw
        try:
            frames.score([*times, *(partner(t) for t in times)] if pair else times)
        finally:
            frames.on_frame = None
        draw()
        return [paired(t) for t in times]

    try:
        start, scores = search(score_at, duration, general, eager=eager, on_phase=on_phase)
        if any(score >= RULE["threshold"] for _, score in scores):  # a start was found

            def one_at(t: float) -> float | None:
                frames.score([t])
                return stage_at(t)

            start = walk_back(start, one_at)
    finally:
        with contextlib.suppress(OSError):
            os.remove(progress_path(scene_id))
    put_point(
        {
            "scene_id": scene_id,
            "start": start,
            "duration": duration,
            "model": current_id,
            # Every frame scored, including ones cut in a batch that the
            # search ended up not needing: the player shows them all, and the
            # live view it drew while waiting must not lose bars afterwards.
            "scores": [(t, p) for t, p in live],
        }
    )
    with contextlib.closing(cache()) as connection, connection:
        connection.execute("DELETE FROM failure WHERE scene_id = ?", (scene_id,))
    # The frames the search scored start the scene's timeline off (not a
    # timeline the head scores: its grid frames must be the head's).
    size, spacing = size_of(settings), timeline_spacing(settings)
    if timeline_on(settings) and not head_on(size, spacing):
        with contextlib.suppress(sqlite3.Error, OSError):
            model = timeline_id(size_of(settings), timeline_spacing(settings))
            row = load_timeline(scene_id)
            if not (row and row["model"] == model and row["state"] == 1):
                seed = stored_acts(row, model) | frames.acts
                save_timeline(scene_id, model, duration, seed, {}, 3)
    return {
        "start": start,
        "duration": duration,
        "model": current_id,
        "frames": len(scores),
        "samples": live,
        "threshold": RULE["threshold"],
        "timings_ms": {
            key: round(value * 1000)
            for key, value in (timings | {"query": queried - started} | LOAD_TIMES).items()
        }
        | {"total": round((time.monotonic() - started) * 1000)},
    }


def progress_path(scene_id: str) -> str:
    return os.path.join(DATA_DIR, "progress", f"{int(scene_id)}.json")


def write_progress(scene_id: str, duration: float, samples: list, phase: str = "") -> None:
    """The frames scored so far and the pass running, for the player's strip
    while it waits."""
    with contextlib.suppress(OSError, ValueError):
        write_json(
            progress_path(scene_id),
            {
                "duration": duration,
                "threshold": RULE["threshold"],
                "samples": samples,
                "phase": phase,
            },
        )


def scan_progress(args: dict) -> dict:
    """What an analysis running in another process is doing: the first-use
    download (with bytes so far), or the pass running and the frames scored."""
    path = progress_path(str(args["scene_id"]))
    with contextlib.suppress(OSError):
        if time.time() - os.path.getmtime(path) < 300:
            return read_json(path, {})
    current = status()
    if not current["ready"] and current["supported"]:
        return {
            "phase": "downloading" if current["downloading"] else "waiting-download",
            "received": current["received"],
            "total": current["total"],
            "error": current["error"],
        }
    return {}


SETTINGS_QUERY = '{ configuration { plugins(include: ["auto-seek"]) } }'


def settings_now(server: dict) -> dict:
    return plugin_settings(stash_query(server, SETTINGS_QUERY, {})["configuration"])


def record_failure(scene_id: str, error: Exception, current_id: str) -> None:
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO failure (scene_id, model, error, failed_at) "
            "VALUES (?, ?, ?, ?)",
            (scene_id, current_id, str(error)[:500], now()),
        )


def analyse(args: dict, server: dict) -> dict:
    """The player's request: the cached start, or one worked out now."""
    scene_id = str(args["scene_id"])
    point = get_points({"scene_ids": [scene_id]}).get(scene_id)
    # A start from another model or stage, or saved before frame times were
    # kept, is worked out again; a start the viewer marked always stands.
    current = point and (
        point["model"] == "user"
        or (point["model"] == current_choice(settings_now(server))[2] and point.get("samples"))
    )
    if current and not args.get("force"):
        return point
    if args.get("peek"):  # only what is known: the viewer analyses on request
        return {"missing": True}
    try:
        return analyse_scene(scene_id, server, eager=True)
    except StillDownloading:
        # A reply, not an error: Stash logs every error a plugin returns, and
        # the player asks every two seconds until the first download is done.
        return {"downloading": True}


def rescan(args: dict, server: dict) -> dict:
    """Development aid (the player's Re-analyse button on a +dev install):
    forget this scene's start, timeline and narrowed starts, work the start
    out again now and put the whole-scene scan first in line; markers Auto
    Seek added are redone once it is scanned. A start the viewer marked stays."""
    scene_id = str(int(args["scene_id"]))
    with contextlib.closing(cache()) as connection, connection:
        for table in ("start_point", "timeline", "refined_start", "failure", "strip"):
            connection.execute(f"DELETE FROM {table} WHERE scene_id = ?", (scene_id,))  # noqa: S608
        # Markers Auto Seek added are redone after the new scan, as the
        # Refresh task does (edited ones stay the viewer's; an undone scene stays undone).
        run = connection.execute(
            "SELECT markers_at IS NOT NULL, tags_at IS NOT NULL FROM marker_run WHERE scene_id = ? "
            "AND (markers_at IS NOT NULL OR tags_at IS NOT NULL) "
            "AND NOT (undone_at IS NOT NULL AND markers = '[]' AND tags = '[]')", (scene_id,)).fetchone()  # fmt: skip
        if run:
            connection.execute(
                "INSERT OR REPLACE INTO marker_queue (scene_id, markers, tags, added_at, state, result, refresh) "
                "VALUES (?, ?, ?, ?, 'queued', NULL, 1)", (scene_id, int(run[0]), int(run[1]), now()))  # fmt: skip
    try:
        result = analyse_scene(scene_id, server, eager=True)
    except StillDownloading:
        return {"downloading": True}
    queue_scene(scene_id, server, priority=int(time.time()))
    return {"start": result.get("start"), "model": result.get("model"), "queued": True, "remark": bool(run)}


def done_ids(ids: list[str], current_id: str) -> set[str]:
    """Scenes with a current answer (computed by this model for this stage,
    marked by the viewer, or failed with it)."""
    if not ids or not os.path.isfile(CACHE_PATH):
        return set()
    marks = ",".join("?" * len(ids))
    with contextlib.closing(cache()) as connection:
        rows = connection.execute(
            f"SELECT scene_id FROM start_point WHERE model = ? AND scene_id IN ({marks}) "
            f"UNION SELECT scene_id FROM user_start WHERE scene_id IN ({marks}) "
            f"UNION SELECT scene_id FROM failure WHERE model = ? AND scene_id IN ({marks})",
            [current_id, *ids, *ids, current_id, *ids],
        ).fetchall()
    return {row[0] for row in rows}


def lower_priority() -> None:
    with contextlib.suppress(AttributeError, OSError):
        os.nice(10)


def progress(fraction: float, message: str | None = None) -> None:
    """Stash's plugin log protocol: task progress and info lines on stderr."""
    if message:
        sys.stderr.write(f"\x01i\x02{message}\n")
    sys.stderr.write(f"\x01p\x02{max(0.0, min(1.0, fraction)):.4f}\n")
    sys.stderr.flush()


LIBRARY_QUERY = """
query AutoSeekLibrary($page: Int!) {
  findScenes(filter: { page: $page, per_page: 200, sort: "created_at", direction: DESC }) {
    count
    scenes { id }
  }
}
"""


def library_task(args: dict, server: dict) -> dict:
    """Tasks → Find start points: every scene without a current answer,
    newest first, one at a time at low priority. Stopping it loses nothing:
    each answer is saved as it is found."""
    lower_priority()
    settings = settings_now(server)
    current_id = current_choice(settings)[2]
    ids: list[str] = []
    page = 1
    while True:
        found = stash_query(server, LIBRARY_QUERY, {"page": page})["findScenes"]
        ids += [scene["id"] for scene in found["scenes"]]
        if not found["scenes"] or len(ids) >= found["count"]:
            break
        page += 1
    done = set()
    for i in range(0, len(ids), 500):
        done |= done_ids(ids[i : i + 500], current_id)
    todo = [
        scene_id
        for scene_id in ids
        if scene_id not in done or not timeline_done(scene_id, settings)
    ]
    analysed = failed = 0
    started = time.monotonic()
    progress(0, f"Auto Seek: {len(todo)} of {len(ids)} scenes to analyse")
    for n, scene_id in enumerate(todo, 1):
        # One bad file must not stop the run; the worker or the player may
        # have got there first.
        did = work_on(scene_id, server, settings)
        analysed += did not in ("", "failed")
        failed += did == "failed"
        if n % 10 == 0 or n == len(todo):
            rate = (time.monotonic() - started) / n
            progress(n / len(todo), f"Auto Seek: {n}/{len(todo)} scenes, {rate:.1f} s each")
    return {"analysed": analysed, "failed": failed, "skipped": len(ids) - len(todo)}


# ── new scenes ────────────────────────────────────────────────────────────


def hook(args: dict, server: dict) -> dict:
    """Scene.Create.Post: queue the new scene for the background worker and
    make sure one is running. Returns at once; the scan carries on."""
    scene_id = str((args.get("hookContext") or {}).get("id") or "")
    if not scene_id:
        return {}
    settings = settings_now(server)
    current_choice(settings)  # the status below is for the chosen model
    if settings.get("disableNewScenes") is True or not status()["ready"]:
        return {"queued": False}
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT OR IGNORE INTO pending (scene_id, added_at) VALUES (?, ?)",
            (scene_id, now()),
        )
    start_worker(server)
    return {"queued": True}


def start_worker(server: dict) -> None:
    """A detached worker, unless one holds the worker lock already. The
    connection details go over stdin, so the session cookie never touches
    the disk."""
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(WORKER_LOCK_PATH, "a+b") as handle:
        if not try_lock(handle):
            return
    options: dict = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        # Not DETACHED_PROCESS: a venv's python.exe starts the real Python, which
        # without a console to inherit opens a window of its own.
        options["creationflags"] = 0x08000000 | 0x00000200  # NO_WINDOW | NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    child = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), PLUGIN_DIR, "worker"], **options
    )
    child.stdin.write(json.dumps(server).encode())
    child.stdin.close()


def timeline_done(scene_id: str, settings: dict) -> bool:
    """Off, or scanned (or failed) with the current model and spacing."""
    if not timeline_on(settings):
        return True
    row = load_timeline(scene_id)
    model = timeline_id(size_of(settings), timeline_spacing(settings))
    return bool(row and row["model"] == model and row["state"] in (1, 2))


def work_on(scene_id: str, server: dict, settings: dict, yields: bool = False) -> str:
    """The background's work on one scene: its start if it has none, then
    its timeline. Returns what was done; a failure is recorded, not raised
    (except missing model files)."""
    current_id = current_choice(settings)[2]
    did = ""
    if scene_id not in done_ids([scene_id], current_id):
        try:
            analyse_scene(scene_id, server)
            did = "start"
        except Exception as error:
            if isinstance(error, FilesMissing) or "can't run" in str(error):
                raise
            record_failure(scene_id, error, current_id)
            return "failed"
    if not timeline_done(scene_id, settings):
        try:
            scan_timeline(scene_id, server, yields)
            did += "+timeline"
        except Exception as error:
            if isinstance(error, (FilesMissing, Paused)) or "can't run" in str(error):
                raise
            return "failed"  # kept in the timeline row (state 2)
    if strips_wanted(scene_id, settings):
        try:
            scan_strips(scene_id, server, yields)
            did += "+strips"
        except (FilesMissing, Paused):
            raise
        except Exception:  # noqa: BLE001 - kept in the strip row (state 2); strips are extra
            pass
    # Markers and scene tags, when a setting or the Scenes page asks; a
    # failure here doesn't fail the scan.
    try:
        out = auto_marks(scene_id, server, settings)
        if out["markers"] or out["tags"]:
            did += "+markers"
    except FilesMissing:
        raise
    except Exception:
        pass
    return did


def worker() -> None:
    """Analyse queued scenes until none are left. One worker at a time."""
    server = json.loads(sys.stdin.read() or "{}")
    lower_priority()
    code = code_stamp()
    with open(WORKER_LOCK_PATH, "a+b") as handle:
        if not try_lock(handle):
            return
        while True:
            if code_stamp() != code:
                break  # the plugin was updated: hand over to a worker with the new code
            with contextlib.closing(cache()) as connection:
                row = connection.execute(
                    "SELECT scene_id FROM pending ORDER BY priority DESC, added_at LIMIT 1"
                ).fetchone()
            if row is None:
                return
            scene_id = row[0]
            settings = settings_now(server)
            try:
                work_on(scene_id, server, settings, yields=True)
            except FilesMissing:
                return  # the queue keeps it for the next new scene
            except Paused:
                continue  # it stays queued, behind the scene a page asked for
            with contextlib.closing(cache()) as connection, connection:
                connection.execute("DELETE FROM pending WHERE scene_id = ?", (scene_id,))
    start_worker(server)


def code_stamp() -> tuple:
    """This file's size and time, so a running worker notices an update."""
    with contextlib.suppress(OSError):
        info = os.stat(os.path.abspath(__file__))
        return (info.st_size, info.st_mtime_ns)
    return ()


def queue_scene(scene_id: str, server: dict, priority: int = 0) -> None:
    with contextlib.closing(cache()) as connection, connection:
        connection.execute(
            "INSERT INTO pending (scene_id, added_at, priority) VALUES (?, ?, ?) "
            "ON CONFLICT(scene_id) DO UPDATE SET priority = max(priority, excluded.priority)",
            (scene_id, now(), priority),
        )
    start_worker(server)


def queued(scene_id: str) -> bool:
    """Whether the background worker has the scene waiting in line."""
    if not os.path.isfile(CACHE_PATH):
        return False
    with contextlib.closing(cache()) as connection:
        return connection.execute("SELECT 1 FROM pending WHERE scene_id = ?", (scene_id,)).fetchone() is not None


TIMELINE_STALE_SECONDS = 120


def timeline_view(args: dict, server: dict) -> dict:
    """The page's timeline: the frames scanned so far with every act's score
    (in percent), where each act first shows, and whether the scan is still
    running. A scene not scanned yet is queued first in line, unless the page
    says not to (`queue: false`): then it is "idle" until asked."""
    scene_id = str(args["scene_id"])
    settings = settings_now(server)
    if not timeline_on(settings):
        return {"state": "off"}
    row = load_timeline(scene_id)
    model = timeline_id(size_of(settings), timeline_spacing(settings))
    current = bool(row and row["model"] == model)
    fresh = bool(
        row
        and (
            datetime.now(UTC) - datetime.strptime(row["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        ).total_seconds()
        < TIMELINE_STALE_SECONDS
    )  # fmt: skip
    if current and row["state"] in (1, 2):
        state = "done" if row["state"] == 1 else "failed"
    else:
        scanning = current and fresh and row["state"] == 0
        state = "scanning" if scanning else "queued"
        if not scanning and args.get("queue", True):
            # The scene asked for most recently goes first.
            queue_scene(scene_id, server, priority=int(time.time()))
        elif not scanning and not queued(scene_id):
            state = "idle"
    if current and state == "done" and args.get("queue", True) and strips_wanted(scene_id, settings) and not queued(scene_id):
        queue_scene(scene_id, server, priority=int(time.time()))
    shown = row if current else None  # another model's frames don't show
    frames = shown["frames"] if shown else []
    firsts = shown["firsts"] if shown and state == "done" else {}
    # Dropped acts don't show, also on timelines scanned before they were.
    dropped = [ACTS.index(act) for act in DROPPED]
    frames = [[t, a if a is None else [0 if j in dropped else v for j, v in enumerate(a)]] for t, a in frames]
    firsts = {act: t for act, t in firsts.items() if act not in DROPPED}
    if shown and state != "done":  # so far: each act's first frame past the threshold
        acts = {t: None if a is None else [v / 100 for v in a] for t, a in frames}
        firsts = {act: hit for act, (_, hit) in act_hits(acts, shown["duration"]).items()}
    duration = shown["duration"] if shown else None
    # A finish only the fallback finds (short, below the line): shown as a block too.
    extra = []
    if shown and state == "done":
        rows = sorted((float(t), a) for t, a in frames if a is not None)
        extra = [[act, a, b] for act, a, b, *fallback in act_blocks(rows, duration, timeline_spacing(settings), TIMELINE["threshold"]) if fallback]
    firsts = shown_firsts(firsts)
    firsts = {**firsts, **{act: a for act, a, _ in extra if act not in firsts}}
    # The four finish scores where a cum shot shows, so the lane can say which kind.
    kinds = [[t, [a[j] for j in FINISH_COLS]] for t, a in frames if a is not None and act_score(CUMSHOT, a) >= 20]
    frames = [[t, shown_scores(a)] for t, a in frames]
    grid = set(timeline_grid(duration, timeline_spacing(settings))) if duration else set()
    return {
        "state": state,
        "seen": seen_view(scene_id, state),
        "error": shown["error"] if shown and state == "failed" else None,
        "duration": duration,
        "spacing": timeline_spacing(settings),
        "threshold": TIMELINE["threshold"],
        "acts": list(SHOWN_ACTS),  # the four finishes as one cum shot
        "grid_only": list(EXTRA_ACTS),  # only the timeline head scores these: frames between grid points don't have them
        "frames": frames,
        "firsts": firsts,
        "extra": extra,  # [act, from, to]: blocks the fallback found
        "finish": {"acts": list(FINISH), "frames": kinds},  # [t, scores per FINISH]
        # Block starts narrowed with the model: [act, grid_s, start_s].
        "refined": refined_starts(scene_id, model) if shown and state == "done" else [],
        "planned": len(grid),
        "scanned": len(grid & {t for t, _ in frames}),
        # How far along the scene the scan has got (it goes left to right).
        "position": max(grid & {t for t, _ in frames}, default=0),
        # What Auto Seek added to the scene, and whether it is about to
        # (scanned, still queued, and a setting or the Scenes page asks).
        "marks": marks_brief(scene_id) if state == "done" else None,
        "marking": state == "done" and marking_soon(scene_id, settings),
    }


def marks_brief(scene_id: str) -> dict | None:
    run = marker_run(scene_id)
    if not run:
        return None
    return {"markers": run["markers"], "tags": [name for _, name in run["tags"]],
            "at": max(filter(None, (run["markers_at"], run["tags_at"])), default=None), "undone": run["undone_at"]}  # fmt: skip


def marking_soon(scene_id: str, settings: dict) -> bool:
    if not queued(scene_id):
        return False
    asked = queued_marks(scene_id)
    if asked and asked["state"] == "queued":
        return True
    run = marker_run(scene_id) or {}
    return (settings.get("autoMarkers") is True and not run.get("markers_at")) or (
        settings.get("autoTags") is True and not run.get("tags_at")
    )


def mark_point(args: dict) -> dict:
    scene_id = str(args["scene_id"])
    start = float(args["start"])
    duration = float(args["duration"])
    if not 0 <= start <= duration:
        raise ValueError("start must lie within the scene")
    with contextlib.closing(cache()) as connection, connection:
        computed = connection.execute(
            "SELECT start_s, model FROM start_point WHERE scene_id = ?", (scene_id,)
        ).fetchone() or (None, None)
        connection.execute(
            "INSERT OR REPLACE INTO user_start (scene_id, start_s, duration_s, computed_start_s, "
            "computed_model, marked_at) VALUES (?, ?, ?, ?, ?, ?)",
            (scene_id, start, duration, *computed, now()),
        )
    return {"scene_id": scene_id, "start": start}


def unmark_point(args: dict) -> dict:
    scene_id = str(args["scene_id"])
    with contextlib.closing(cache()) as connection, connection:
        connection.execute("DELETE FROM user_start WHERE scene_id = ?", (scene_id,))
    return {"scene_id": scene_id}


def follow_settings(server: dict) -> None:
    """Switch the files to the model size the settings ask for now, so the
    player's first status call after a switch starts its download."""
    if server:
        with contextlib.suppress(Exception):  # the status works without it
            current_choice(settings_now(server))


OPERATIONS = {
    "status": lambda args, server: follow_settings(server) or status(),
    "ensure": lambda args, server: follow_settings(server) or ensure(),
    "get": lambda args, server: get_points(args),
    "analyse": analyse,
    "rescan": rescan,
    "progress": lambda args, server: scan_progress(args),
    "timeline": timeline_view,
    "frame": frame_preview,
    "refine": refine_starts,
    "mark": lambda args, server: mark_point(args),
    "unmark": lambda args, server: unmark_point(args),
    "library": library_task,
    "hook": hook,
    "markers": markers_view,
    "save_markers": save_marks,
    "undo_markers": undo_view,
    "bulk_markers": bulk_marks,
    "bulk_status": bulk_status,
    "bulk_check": bulk_check,
    "filter_check": filter_check,
    "start_run": start_run,
    "run_status": run_status,
    "runs": runs_view,
    "run_action": run_action,
    "run_scenes": run_scene_list,
    "check_markers": check_view,
    "edit_marker": edit_mark,
    "check_scene": check_scene,
    "markers_task": markers_task,
    "refresh_markers_task": refresh_task,
    "remove_markers_task": remove_task,
}


def main() -> None:
    if len(sys.argv) > 2 and sys.argv[2] == "download":
        download()
        return
    if len(sys.argv) > 2 and sys.argv[2] == "worker":
        worker()
        return
    try:
        adopt_earlier_install()
    except (OSError, sqlite3.Error) as error:
        sys.stderr.write(f"\x01w\x02Auto Seek couldn't check for an earlier install: {error}\n")
    try:
        request = json.loads(sys.stdin.read() or "{}")
        args = request.get("args") or {}
        handler = OPERATIONS.get(args.get("op"))
        if handler is None:
            raise ValueError(f"unknown operation: {args.get('op')!r}")
        output = handler(args, request.get("server_connection") or {})
        if isinstance(output, dict):
            output = {**output, "act_info": {act: {"label": v["label"], "colour": v["colour"]} for act, v in ACT_INFO.items()}}
        reply = {"output": output}
    except Exception as error:
        reply = {"error": str(error)}
    sys.stdout.write(json.dumps(reply))


if __name__ == "__main__":
    main()
