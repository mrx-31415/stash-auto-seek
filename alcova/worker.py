#!/usr/bin/env python3
"""Auto Seek as an Alcova plugin: looks through a video and says where each act
starts, and which tags fit the whole scene.

It speaks Alcova's worker protocol 1, one JSON message a line, and uses the
models and marker rules of the Stash plugin (auto_seek.py) unchanged. It gets
a video and its length, and knows nothing else about the scene. The models are
kept in the plugin's own store.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import queue
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.realpath(__file__))
for folder in (HERE, os.path.join(HERE, os.pardir, "auto-seek")):  # packaged, or in the repository
    if os.path.isfile(os.path.join(folder, "auto_seek.py")):
        sys.path.insert(0, folder)
        break

SPACING_S = 10.0
LIVE_S = 0.4  # between two looks at what the scan has so far
SCAN_SHARE = 0.94  # of the progress bar; the rest is narrowing the starts
DOWNLOAD_WAIT_S = 1800
MOST_ROWS = 60  # that Alcova takes in a timeline


class Cancelled(Exception):
    pass


def load(store: str):
    """auto_seek.py with its files in `store`: it reads its folder from the
    command line when it is imported."""
    if "auto_seek" not in sys.modules:
        argv, sys.argv = sys.argv, [sys.argv[0], store]
        try:
            importlib.import_module("auto_seek")
        finally:
            sys.argv = argv
    return sys.modules["auto_seek"]


def cut(seek, ffmpeg: str, path: str, times: list[float], check: Callable[[], None]) -> Iterator[tuple[float, bytes | None]]:
    """The frames at `times` in order. ffmpeg runs ahead of whoever reads
    them, by a few frames only, so decoding and scoring overlap."""
    groups = [times[i : i + seek.FRAMES_PER_RUN] for i in range(0, len(times), seek.FRAMES_PER_RUN)]
    with ThreadPoolExecutor(seek.FFMPEG_SLOTS) as pool:
        waiting: list = []
        todo = iter(groups)
        try:
            while True:
                while len(waiting) <= seek.FFMPEG_SLOTS and (group := next(todo, None)) is not None:
                    waiting.append((group, pool.submit(seek.grab_frames, ffmpeg, path, group)))
                if not waiting:
                    return
                group, grabbed = waiting.pop(0)
                frames = grabbed.result()
                check()
                yield from zip(group, frames, strict=True)
        finally:
            for _, grabbed in waiting:
                grabbed.cancel()


def scan(seek, session, ffmpeg: str, path: str, length: float, check: Callable[[], None], tell: Callable[[float, list], None], embeddings: dict | None = None) -> tuple[list, int]:
    """Every grid frame's scores by the timeline head, in whole percents as
    the Stash plugin keeps them, and how many frames couldn't be read. `tell`
    hears how far it is and the frames scored so far; a frame is scored once
    the one after it, which the head looks at too, is there. What the model
    made of each frame ends up in `embeddings`."""
    grid = seek.timeline_grid(length, SPACING_S)
    embeddings = {} if embeddings is None else embeddings
    missing = 0
    names = seek.head_classes()
    dropped = {seek.ACTS.index(act) for act in seek.DROPPED}
    frames: list = []
    judged = 0  # of the grid

    def judge(upto: int) -> None:
        nonlocal judged
        times = [t for t in grid[judged:upto] if embeddings[t] is not None]
        judged = max(judged, upto)
        rows = []
        for t in times:
            centre = embeddings[t]
            sides = [embeddings.get(round(t + d, 2)) for d in (-seek.HEAD_S, seek.HEAD_S)]
            before, after = (centre if side is None else side for side in sides)
            rows.append(centre + [(a + b + c) / 3 for a, b, c in zip(before, centre, after, strict=True)])
        for t, acts in zip(times, seek.head_scorer().scores(rows) if rows else [], strict=True):
            percents = [round(100 * v) for v in seek.all_acts(list(acts), names)]
            frames.append([t, [0 if j in dropped else v for j, v in enumerate(percents)]])

    last = time.monotonic()
    for i, (t, pixels) in enumerate(cut(seek, ffmpeg, path, grid, check)):
        missing += pixels is None
        if pixels is None or seek.blank(pixels):
            embeddings[t] = None
        else:
            _, _, embeddings[t] = session.score_embedding(pixels, [t / length, t / 60, length / 3600])
        check()
        if time.monotonic() - last >= LIVE_S:
            last = time.monotonic()
            judge(i)
        tell((i + 1) / len(grid), frames)
    judge(len(grid))
    return frames, missing


def narrow(seek, session, ffmpeg: str, path: str, length: float, spans: list, check: Callable[[], None]) -> dict:
    """Where between two grid frames each act starts: {(act, grid): start}."""
    bounds = [[act, lo, hi, hi] for act, lo, hi in spans]
    for _ in range(seek.REFINE_ROUNDS):
        middles = [round((lo + hi) / 2, 2) for _, lo, hi, _ in bounds]
        scores: dict[float, list[float] | None] = {}
        for t, pixels in cut(seek, ffmpeg, path, sorted(set(middles)), check):
            if pixels is None or seek.blank(pixels):
                scores[t] = None
            else:
                scores[t] = seek.all_acts(list(session.score(pixels, [t / length, t / 60, length / 3600])[1]))
        for span, t in zip(bounds, middles, strict=True):
            if scores[t] is None:
                span[1] = t  # blank: can't tell; look later
            else:
                span[2 if seek.act_score(span[0], scores[t]) >= seek.TIMELINE["threshold"] else 1] = t
    return {(act, round(grid, 2)): start for act, _, start, grid in bounds}


def moments(seek, frames: list, length: float, refined: dict, more: bool = False) -> list[dict]:
    """The Stash plugin's markers, as moments in Alcova's words. With `more`,
    those that are of a certain kind say so with a second word."""
    rows = [(t, a) for t, a in frames]
    out = []
    for m in seek.propose_markers(frames, length, SPACING_S, refined, seek.TIMELINE["threshold"]):
        sure = seek.start_strength(rows, m["act"], m["grid"])
        if m["doubt"]:
            sure = min(sure, 0.49)  # likely the build-up: shown, but not chosen
        start, end = max(0.0, m["from"]), min(length, m["to"])
        found = {"label": seek.tag_names(m["act"])[0], "start": round(start, 2), "sure": round(min(1.0, sure), 2)}
        if end - start >= 0.1:
            found["end"] = round(end, 2)
        if more and m.get("kind") and (kind := seek.tag_names(m["kind"])[0]) != found["label"]:
            found["more"] = [kind]
        out.append(found)
    return out


def tracks(seek, frames: list, length: float, refined: dict, upto: float | None = None) -> dict:
    """The timeline: each act that shows somewhere, with its blocks, its
    score on every grid frame (-1: blank) and where it first clearly starts.
    While the scan runs, `upto` is the end of what it has looked at."""
    rows = [(t, a) for t, a in frames]
    threshold = seek.TIMELINE["threshold"]
    by_time = dict(rows)
    grid = [t for t in seek.timeline_grid(length, SPACING_S) if upto is None or t < upto]
    blocks: dict[str, list[list[float]]] = {}
    for act, a, b, *_ in sorted(seek.act_blocks(rows, length, SPACING_S, threshold), key=lambda f: f[1]):
        mine, a, b = blocks.setdefault(act, []), max(0.0, a), min(b, length)
        if mine and a <= mine[-1][1]:
            mine[-1][1] = max(mine[-1][1], b)
        elif b > a:
            mine.append([a, b])
    opening = {*seek.STAGES[seek.DEFAULT_STAGE], seek.CUMSHOT}
    out = []
    for act in seek.SHOWN_ACTS[1:]:  # the first is "nothing yet"
        if act in seek.DROPPED:
            continue
        scores = [round(seek.act_score(act, by_time[t])) if t in by_time else -1 for t in grid]
        if not blocks.get(act) and max(scores, default=0) < 50:
            continue
        row = {"label": seek.tag_names(act)[0], "blocks": blocks.get(act, []), "scores": scores, "start": act in opening, "color": seek.ACT_INFO[act]["colour"]}
        if row["blocks"]:
            a, b = row["blocks"][0]
            sure = next((t for t, s in rows if a <= t < b and seek.act_score(act, s) / 100 >= threshold), a)
            row["first"] = round(min(length, refined.get((act, round(sure, 2)), sure)), 2)
        out.append(row)
    return {"spacing": SPACING_S, "rows": out, **({} if upto is None else {"upto": round(upto, 2)})}


def seen_here(seek, embeddings: dict, length: float, taken: set[str], most: int) -> list[dict]:
    """Where clothes and the like are seen, as rows of the timeline: the
    stretches of grid frames on which a tag reaches its bar. A frame below it
    may still show the tag, so a gap says nothing. They are extra, so nothing
    here fails a job."""
    try:
        if "strip" not in seek.MODEL or not seek.strip_ready():
            return []
        bars = seek.strip_info().get("bars") or {}
        tags = seek.strip_tags()
        times = [t for t in sorted(embeddings) if embeddings[t] is not None]
        rows: dict[str, list[list[float]]] = {}
        for t, scores in zip(times, seek.strip_scores([embeddings[t] for t in times]), strict=True):
            for tag, score in zip(tags, scores, strict=True):
                if tag in taken or score < round(100 * bars[tag]["bar"]) or t >= length:
                    continue
                blocks = rows.setdefault(tag, [])
                if blocks and t - blocks[-1][1] <= SPACING_S * 0.5 + 0.01:
                    blocks[-1][1] = min(length, t + SPACING_S)
                else:
                    blocks.append([t, min(length, t + SPACING_S)])
        longest = sorted(rows, key=lambda tag: -sum(b - a for a, b in rows[tag]))[:max(0, most)]
        return [{"label": tag, "blocks": rows[tag], "detail": True} for tag in tags if tag in longest]
    except Exception as error:  # noqa: BLE001
        print(f"Where things are seen couldn't be worked out: {error}", file=sys.stderr, flush=True)
        return []


def scene_tags(seek, session, ffmpeg: str, path: str, length: float, first: float | None, check: Callable[[], None]) -> list[dict]:
    """Places, clothes and the like: the tags of the whole scene that reach
    their own bar, from 16 frames. They are extra, so nothing here fails a
    job."""
    try:
        info = seek.scene_info()
        if not info.get("tags"):
            return []
        check()
        frames = seek.Frames(session, ffmpeg, path, length, embed=True, mask=info.get("mask"))
        values = seek.scene_scorer().scores([seek.scene_features(frames, length, first)])[0]
        check()
        return [{"label": tag} for tag in seek.scene_tag_picks(dict(zip(info["tags"], values, strict=True)))]
    except Cancelled:
        raise
    except Exception as error:  # noqa: BLE001
        print(f"The scene's tags couldn't be worked out: {error}", file=sys.stderr, flush=True)
        return []


def size_of(settings: dict) -> str:
    size = str(settings.get("model") or "").lower()
    return size if size in ("fast", "accurate", "large") else "fast"


def threads(settings: dict, cores: int) -> int:
    """The model's threads. The best number was 2 on 8 cores and 4 on 16, as
    reading the frames needs the others."""
    try:
        chosen = int(settings.get("threads") or 0)
    except (TypeError, ValueError):
        chosen = 0
    return min(16, chosen) if chosen > 0 else max(1, min(4, cores // 4))


def find_ffmpeg(seek, settings: dict) -> str:
    own = os.path.join(HERE, "venv", "bin", "ffmpeg")  # from setup.sh, where the machine has none
    try:
        return str(settings.get("ffmpeg") or "") or seek.find_ffmpeg("", {})
    except ValueError:
        if os.path.isfile(own):
            return own
        raise


def files_ready(seek, settings: dict, check: Callable[[], None], tell: Callable[[float, str], None]):
    """The loaded model. The first job fetches it into the store."""
    until = time.monotonic() + DOWNLOAD_WAIT_S
    while True:
        try:
            return seek.scorer(threads(settings, os.cpu_count() or 2))
        except seek.StillDownloading:
            if time.monotonic() > until:
                raise ValueError("Fetching the model took too long") from None
            tell(0.0, "Fetching the model")
            for _ in range(10):
                check()
                time.sleep(0.1)


_card: dict = {}  # the model on the card, kept between jobs


def on_card(seek, settings: dict, processor, tell: Callable[[float, str], None]):
    """The model on the graphics card if this machine is set up for that, else
    the one given. Nothing about the card may fail a job."""

    def failed(error: Exception) -> None:
        _card.clear()
        print(f"The graphics card isn't used: {error}", file=sys.stderr, flush=True)

    if not settings.get("graphics_card", True) or importlib.util.find_spec("onnxruntime") is None:
        return processor
    try:
        import gpu

        model = gpu.MODELS[size_of(settings)]
        if model["path"] not in _card:
            _card.clear()
            verified = seek.read_json(seek.VERIFIED_PATH, {})
            if not seek.file_ready(model, verified):
                seek.fetch(model, lambda received: tell(0.0, "Fetching the model for the graphics card"))
                seek.write_json(seek.VERIFIED_PATH, {**verified, model["path"]: model["sha256"]})
            _card[model["path"]] = gpu.Session(seek.target_of(model))
        return gpu.WithFallback(_card[model["path"]], processor, failed)
    except Exception as error:  # noqa: BLE001 - the processor does it then
        failed(error)
        return processor


def look(given: dict, settings: dict, check: Callable[[], None], tell: Callable[..., None]) -> dict:
    path, length = given["video"], float(given["length"])
    if length < 2:
        return {"moments": []}
    seek = load(given["store"])
    seek.choose(size_of(settings))
    session = files_ready(seek, settings, check, tell)
    session = on_card(seek, settings, session, tell)
    ffmpeg = find_ffmpeg(seek, settings)
    seek.FFMPEG_SLOTS = max(4, min(8, (os.cpu_count() or 2) // 2))
    note = "Looking through the video" + (" with the graphics card" if _card and settings.get("graphics_card", True) else "")
    shown = 0

    def so_far(done: float, frames: list) -> None:
        nonlocal shown
        if len(frames) == shown:
            return tell(done * SCAN_SHARE, note)
        shown = len(frames)
        return tell(done * SCAN_SHARE, note, tracks(seek, frames, length, {}, min(length, frames[-1][0] + SPACING_S)))

    embeddings: dict = {}
    frames, missing = scan(seek, session, ffmpeg, path, length, check, so_far, embeddings)
    if missing > len(seek.timeline_grid(length, SPACING_S)) / 2:
        raise ValueError("Most of the video couldn't be read")
    proposed = seek.propose_markers(frames, length, SPACING_S, {}, seek.TIMELINE["threshold"])
    spans = [(m["act"], m["lo"], m["grid"]) for m in proposed if m["lo"] is not None and m["grid"] - m["lo"] > 1]
    refined = {}
    for i in range(0, len(spans), seek.REFINE_MAX):
        tell(SCAN_SHARE, "Finding where each one starts")
        refined.update(narrow(seek, session, ffmpeg, path, length, spans[i : i + seek.REFINE_MAX], check))
    seen = tracks(seek, frames, length, refined)
    tell(SCAN_SHARE, "Looking at places and clothes")
    first = min((row["first"] for row in seen["rows"] if "first" in row), default=None)
    tags = scene_tags(seek, session, ffmpeg, path, length, first, check)
    # An Alcova from before these refuses an answer that has them.
    knows = given.get("understands") or []
    if "detail" in knows:
        seen["rows"] += seen_here(seek, embeddings, length, {row["label"] for row in seen["rows"]}, MOST_ROWS - len(seen["rows"]))
    return {"moments": moments(seek, frames, length, refined, "more" in knows), "tracks": seen, "tags": tags}


def main() -> None:
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)  # whatever a library prints must not end up between the messages
    speak = threading.Lock()

    def say(message: dict) -> None:
        with speak:
            out.write(json.dumps(message, separators=(",", ":")) + "\n")
            out.flush()

    jobs: queue.Queue = queue.Queue()
    cancelled: set[str] = set()

    def listen() -> None:
        for line in sys.stdin:
            message = json.loads(line)
            if message.get("type") == "start":
                jobs.put(message)
            elif message.get("type") == "cancel":
                cancelled.add(message.get("job"))
        jobs.put(None)

    threading.Thread(target=listen, daemon=True).start()
    say({"type": "ready", "protocol": 1})
    while (message := jobs.get()) is not None:
        job, last = message["job"], [0.0, ""]

        def check(job: str = job) -> None:
            if job in cancelled:
                raise Cancelled

        def tell(done: float, note: str, seen: dict | None = None, job: str = job, last: list = last) -> None:
            if seen or note != last[1] or time.monotonic() - last[0] >= 0.5:
                last[:] = [time.monotonic(), note]
                say({"type": "progress", "job": job, "done": round(done, 3), "note": note, **({"tracks": seen} if seen else {})})

        try:
            say({"type": "result", "job": job, **look(message["input"], message.get("settings") or {}, check, tell)})
        except Cancelled:
            say({"type": "cancelled", "job": job})
        except Exception as error:  # noqa: BLE001 - said to Alcova, which shows it
            say({"type": "error", "job": job, "message": (str(error) or type(error).__name__)[:500]})


if __name__ == "__main__":
    main()
