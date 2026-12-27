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
import math
import os
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.realpath(__file__))
for folder in (HERE, os.path.join(HERE, os.pardir)):  # packaged, or in the repository
    if os.path.isfile(os.path.join(folder, "auto_seek.py")):
        sys.path.insert(0, folder)
        break

SPACING_S = 10.0  # between two frames, unless the settings say otherwise
PASS_BELOW_S = 5.0  # closer than this, reading on is quicker than finding each frame
PIECE_S = 30.0  # of video that one ffmpeg reads
PIECE_TIMEOUT_S = 300
MOST_SCORES = 100_000  # that a timeline carries; Alcova takes a few more
LIVE_S = 0.4  # between two looks at what the scan has so far
SCAN_SHARE = 0.94  # of the progress bar; the rest is narrowing the starts
DOWNLOAD_WAIT_S = 1800
MOST_ROWS = 60  # that Alcova takes in a timeline
HOUR_S = 3600
TRY_S = 8.0  # that one speed is measured at most, with frames far apart
TRY_FAR = 60  # frames far apart
# Read closely, starting up takes a few seconds. In 8 seconds that made it look half as slow again as
# a whole scan is, and over ten minutes of video it came within 4%.
TRY_NEAR_S = 600
TRY_CLOSE_S = 20.0
SOON_S = 120  # for an hour of video: what is suggested stays below this
SLOW_S = 1200  # with a model this slow, larger ones aren't fetched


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


class Pieces:
    """Frames that lie close together, in order. Finding each one decodes the
    video from the key frame before it, so the same stretch again and again.
    Here ffmpeg reads on through pieces of the video and hands over the very
    same frames. Several read at once on the processor, and one on the
    graphics card if there is one: whoever is free takes the next piece."""

    def __init__(self, seek, ffmpeg: str, path: str, times: list[float], spacing: float, readers: int, card: bool):
        self._seek, self._ffmpeg, self._path, self._spacing = seek, ffmpeg, path, spacing
        size = max(1, round(PIECE_S / spacing))
        self._pieces = [times[i : i + size] for i in range(0, len(times), size)]
        self._turn = threading.Condition()
        self._next = self._wanted = 0
        self._ahead = 2 * (readers + card)  # pieces kept for the model at most
        self._done: dict[int, list[bytes | None] | Exception] = {}
        self._running: set[subprocess.Popen] = set()
        self._stopped = False
        self._threads = [threading.Thread(target=self._work, args=(on_card,), daemon=True) for on_card in [False] * readers + [True] * card]

    def _read(self, times: list[float], card: bool) -> list[bytes] | None:
        """The frames at `times`, or None if they aren't all there."""
        size, bytes_each = self._seek.ort_api.FRAME_SIZE, self._seek.ort_api.FRAME_BYTES
        at = f"floor((t+0.0005)/{self._spacing:g})"  # which frame of the piece this one could be
        before = at.replace("t+", "prev_selected_t+")
        filters = [f"select='lt({at},{len(times)})*(isnan(prev_selected_t)+gt({at},{before}))'"]
        if card:  # only the chosen ones leave the card, and are scaled as the others are
            filters.append("hwdownload,format=nv12|p010le")
        filters.append(f"scale={size}:{size}:force_original_aspect_ratio=increase,crop={size}:{size},setpts=N/(25*TB)")
        command = [
            self._ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            *(["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"] if card else ["-threads", "2"]),
            "-ss", f"{times[0]:.3f}", "-t", f"{len(times) * self._spacing:.3f}", "-i", self._path,
            "-map", "0:v:0", "-an", "-sn", "-vf", ",".join(filters), "-r", "25", "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
        ]  # fmt: skip
        with self._turn:
            if self._stopped:
                return None
            child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self._running.add(child)
        try:
            data, _ = child.communicate(timeout=PIECE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            child.kill()
            data, _ = child.communicate()
        finally:
            with self._turn:
                self._running.discard(child)
        if len(data) != len(times) * bytes_each:
            return None
        return [data[i : i + bytes_each] for i in range(0, len(data), bytes_each)]

    def _work(self, card: bool) -> None:
        while True:
            with self._turn:
                self._turn.wait_for(lambda: self._stopped or self._next < min(len(self._pieces), self._wanted + self._ahead) or self._next >= len(self._pieces))
                if self._stopped or self._next >= len(self._pieces):
                    return
                mine, self._next = self._next, self._next + 1
            times = self._pieces[mine]
            try:
                frames: list | None = self._read(times, card)
                if frames is None and card:  # it can't read this video, so this one helps the processor
                    card = False
                    frames = self._read(times, card)
                if frames is None and not self._stopped:  # the end of the video, or a gap in it: each on its own
                    step = self._seek.FRAMES_PER_RUN
                    frames = [f for i in range(0, len(times), step) for f in self._seek.grab_frames(self._ffmpeg, self._path, times[i : i + step])]
            except Exception as error:  # noqa: BLE001 - raised where the frames are used
                frames = error
            with self._turn:
                self._done[mine] = frames
                self._turn.notify_all()

    def read(self, check: Callable[[], None]) -> Iterator[tuple[float, bytes | None]]:
        try:
            for thread in self._threads:
                thread.start()
            for i, times in enumerate(self._pieces):
                with self._turn:
                    self._wanted = i
                    self._turn.notify_all()
                    while not self._turn.wait_for(lambda i=i: i in self._done, timeout=0.2):
                        check()
                    frames = self._done.pop(i)
                if isinstance(frames, Exception):
                    raise frames
                check()
                yield from zip(times, frames, strict=True)
        finally:
            with self._turn:
                self._stopped = True
                for child in self._running:
                    child.kill()
                self._turn.notify_all()


def read(seek, ffmpeg: str, path: str, times: list[float], spacing: float, check: Callable[[], None]) -> Iterator[tuple[float, bytes | None]]:
    """The frames at `times`, `spacing` apart, the quicker way."""
    if spacing >= PASS_BELOW_S:
        return cut(seek, ffmpeg, path, times, check)
    cores = os.cpu_count() or 2
    # The model needs the processor too if it has no card.
    readers = max(1, cores * 3 // 8 if _card else cores // 4)
    return Pieces(seek, ffmpeg, path, times, spacing, readers, bool(_card)).read(check)


def scan(seek, session, ffmpeg: str, path: str, length: float, check: Callable[[], None], tell: Callable[[float, list], None], embeddings: dict | None = None, spacing: float = SPACING_S) -> tuple[list, int]:
    """Every grid frame's scores by the timeline head, in whole percents as
    the Stash plugin keeps them, and how many frames couldn't be read. `tell`
    hears how far it is and the frames scored so far; a frame is scored once
    the one HEAD_S after it, which the head looks at too, is there. What the model
    made of each frame ends up in `embeddings`."""
    grid = seek.timeline_grid(length, spacing)
    ahead = max(1, round(seek.HEAD_S / spacing))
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

    last, pause = time.monotonic(), LIVE_S
    for i, (t, pixels) in enumerate(read(seek, ffmpeg, path, grid, spacing, check)):
        missing += pixels is None
        if pixels is None or seek.blank(pixels):
            embeddings[t] = None
        else:
            _, _, embeddings[t] = session.score_embedding(pixels, [t / length, t / 60, length / 3600])
        check()
        now = time.monotonic()
        if due := now - last >= pause:
            judge(max(0, i + 1 - ahead))
        tell((i + 1) / len(grid), frames)
        if due:  # many frames take longer to show, which mustn't hold up the scan
            last = time.monotonic()
            pause = LIVE_S * max(1, 10 * (last - now) / 0.4)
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


def moments(seek, frames: list, length: float, refined: dict, more: bool = False, spacing: float = SPACING_S) -> list[dict]:
    """The Stash plugin's markers, as moments in Alcova's words. With `more`,
    those that are of a certain kind say so with a second word."""
    rows = [(t, a) for t, a in frames]
    out = []
    for m in seek.propose_markers(frames, length, spacing, refined, seek.TIMELINE["threshold"]):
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


def tracks(seek, frames: list, length: float, refined: dict, upto: float | None = None, spacing: float = SPACING_S) -> dict:
    """The timeline: each act that shows somewhere, with its blocks, its
    score on every grid frame (-1: blank) and where it first clearly starts.
    While the scan runs, `upto` is the end of what it has looked at."""
    rows = [(t, a) for t, a in frames]
    threshold = seek.TIMELINE["threshold"]
    by_time = dict(rows)
    grid = [t for t in seek.timeline_grid(length, spacing) if upto is None or t < upto]
    blocks: dict[str, list[list[float]]] = {}
    for act, a, b, *_ in sorted(seek.act_blocks(rows, length, spacing, threshold), key=lambda f: f[1]):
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
    # A long video looked at closely has more scores than Alcova takes: then the highest of a few stands for them.
    each = max(1, math.ceil(sum(len(row["scores"]) for row in out) / MOST_SCORES))
    if each > 1:
        for row in out:
            row["scores"] = [max(row["scores"][i : i + each]) for i in range(0, len(row["scores"]), each)]
    return {"spacing": spacing * each, "rows": out, **({} if upto is None else {"upto": round(upto, 2)})}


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
        # As far apart as its bars were set for.
        times = [t for t in sorted(embeddings) if embeddings[t] is not None and t % SPACING_S == 0]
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


def spacing_of(settings: dict) -> float:
    """Seconds between two frames, from a choice such as "2 seconds"."""
    try:
        chosen = float(str(settings.get("look_every") or "").split()[0])
    except (IndexError, ValueError):
        return SPACING_S
    return chosen if chosen in (1, 2, 5, 10) else SPACING_S  # HEAD_S has to be a multiple


def threads(settings: dict, cores: int) -> int:
    """The model's threads. The best number was 2 on 8 cores and 4 on 16, as
    reading the frames needs the others."""
    try:
        chosen = int(settings.get("threads") or 0)
    except (TypeError, ValueError):
        chosen = 0
    return min(16, chosen) if chosen > 0 else max(1, min(4, cores // 4))


def find_ffmpeg(seek, settings: dict) -> str:
    own = os.path.join(HERE, "venv", *(("Scripts", "ffmpeg.exe") if os.name == "nt" else ("bin", "ffmpeg")))  # from its setup, where the machine has none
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


def tidy(seek) -> None:
    """After a try: the models that aren't used take over a gigabyte."""
    if not os.path.exists(seek.KEEP_PATH):
        return
    os.remove(seek.KEEP_PATH)
    verified = seek.read_json(seek.VERIFIED_PATH, {})
    used = {path: verified.pop(path) for path in _card if path in verified}
    seek.remove_unused(verified)
    seek.write_json(seek.VERIFIED_PATH, {**verified, **used})


def look(given: dict, settings: dict, check: Callable[[], None], tell: Callable[..., None]) -> dict:
    path, length = given["video"], float(given["length"])
    if length < 2:
        return {"moments": []}
    seek = load(given["store"])
    seek.choose(size_of(settings))
    session = files_ready(seek, settings, check, tell)
    session = on_card(seek, settings, session, tell)
    tidy(seek)
    ffmpeg = find_ffmpeg(seek, settings)
    seek.FFMPEG_SLOTS = max(4, min(8, (os.cpu_count() or 2) // 2))
    note = "Looking through the video" + (" with the graphics card" if _card and settings.get("graphics_card", True) else "")
    spacing = spacing_of(settings)
    shown = 0

    def so_far(done: float, frames: list) -> None:
        nonlocal shown
        if len(frames) == shown:
            return tell(done * SCAN_SHARE, note)
        shown = len(frames)
        return tell(done * SCAN_SHARE, note, tracks(seek, frames, length, {}, min(length, frames[-1][0] + spacing), spacing))

    embeddings: dict = {}
    frames, missing = scan(seek, session, ffmpeg, path, length, check, so_far, embeddings, spacing)
    if missing > len(seek.timeline_grid(length, spacing)) / 2:
        raise ValueError("Most of the video couldn't be read")
    proposed = seek.propose_markers(frames, length, spacing, {}, seek.TIMELINE["threshold"])
    spans = [(m["act"], m["lo"], m["grid"]) for m in proposed if m["lo"] is not None and m["grid"] - m["lo"] > 1]
    refined = {}
    for i in range(0, len(spans), seek.REFINE_MAX):
        tell(SCAN_SHARE, "Finding where each one starts")
        refined.update(narrow(seek, session, ffmpeg, path, length, spans[i : i + seek.REFINE_MAX], check))
    seen = tracks(seek, frames, length, refined, spacing=spacing)
    tell(SCAN_SHARE, "Looking at places and clothes")
    first = min((row["first"] for row in seen["rows"] if "first" in row), default=None)
    tags = scene_tags(seek, session, ffmpeg, path, length, first, check)
    # An Alcova from before these refuses an answer that has them.
    knows = given.get("understands") or []
    if "detail" in knows:
        seen["rows"] += seen_here(seek, embeddings, length, {row["label"] for row in seen["rows"]}, MOST_ROWS - len(seen["rows"]))
    return {"moments": moments(seek, frames, length, refined, "more" in knows, spacing), "tracks": seen, "tags": tags}


def pace(seek, session, ffmpeg: str, path: str, length: float, spacing: float, check: Callable[[], None], clock: Callable[[], float] = time.monotonic) -> float:
    """Seconds that a second of video takes, reading and scoring its frames
    as a scan does. It begins a fifth into the video, after any intro."""
    begin = min(length / 5, 600)
    near = min(TRY_NEAR_S, length - 1 - begin)
    # Far apart each frame is found on its own: where they are doesn't matter, so a short video will do.
    step, count = (spacing, int(near / spacing)) if spacing < PASS_BELOW_S else (min(spacing, near / TRY_FAR), TRY_FAR)
    times = [round(begin + i * step, 2) for i in range(max(2, count))]
    most = TRY_CLOSE_S if spacing < PASS_BELOW_S else TRY_S
    started, done = clock(), 0
    for t, pixels in read(seek, ffmpeg, path, times, spacing, check):
        if pixels is not None:
            done += 1
            session.score_embedding(pixels, [t / length, t / 60, length / HOUR_S])
        check()
        if done >= 2 and clock() - started >= most:
            break
    if done < 2:
        raise ValueError("The video couldn't be read")
    return (clock() - started) / (done * spacing)


def suggested(options: list[dict]) -> int:
    """The largest model that is done soon, looking as closely as it then
    can. Where nothing is, the quickest."""
    soon = [i for i, option in enumerate(options) if option["seconds"] <= SOON_S]
    if not soon:
        return min(range(len(options)), key=lambda i: options[i]["seconds"])
    sizes = [option["settings"]["model"] for option in options]
    largest = sizes[soon[-1]]  # they come from small to large
    return min((i for i in soon if sizes[i] == largest), key=lambda i: spacing_of(options[i]["settings"]))


def trial(given: dict, settings: dict, check: Callable[[], None], tell: Callable[..., None]) -> dict:
    """How long an hour of video takes on this computer with each choice, and
    which one to take. Nothing is looked for in the video."""
    path, length = given["video"], float(given["length"])
    if length < 60:
        raise ValueError("It needs a video of at least a minute")
    seek = load(given["store"])
    ffmpeg = find_ffmpeg(seek, settings)
    seek.FFMPEG_SLOTS = max(4, min(8, (os.cpu_count() or 2) // 2))
    options, card = [], False
    # All sizes stay until the next scan: whichever is chosen then is here already.
    os.makedirs(seek.DATA_DIR, exist_ok=True)
    with open(seek.KEEP_PATH, "w", encoding="utf-8"):
        pass
    sizes = ("Fast", "Accurate", "Large")
    for n, size in enumerate(sizes):
        chosen = {**settings, "model": size}
        so_far = n / len(sizes)
        seek.choose(size_of(chosen))

        def fetching(_: float, note: str, at: float = so_far, size: str = size) -> None:
            tell(at, f"Fetching the {size.lower()} model")

        session = on_card(seek, chosen, files_ready(seek, chosen, check, fetching), fetching)
        card = bool(_card) and bool(settings.get("graphics_card", True))
        doing = [so_far, f"Trying the {size.lower()} model"]

        def going(doing: list = doing) -> None:
            check()
            tell(*doing)  # it says that it still works, as a slow computer takes long for a few frames

        tell(*doing)
        # The first one takes longer, as everything is set up for it then.
        session.score_embedding(bytes(range(256)) * (3 * 224 * 224 // 256), [0.0, 0.0, length / HOUR_S])
        far = pace(seek, session, ffmpeg, path, length, 10, going)
        costs = {10: far, 5: far * 2}  # each frame is found on its own with both
        for i, spacing in enumerate((2, 1), 1):
            doing[:] = [so_far + i / 3 / len(sizes), f"Trying the {size.lower()} model, looking closely"]
            costs[spacing] = pace(seek, session, ffmpeg, path, length, spacing, going)
        options += [{"settings": {"model": size, "look_every": f"{s} second{'s' if s > 1 else ''}"}, "seconds": round(cost * HOUR_S, 1)} for s, cost in costs.items()]
        if far * HOUR_S > SLOW_S:
            break
    return {"with": "the graphics card" if card else "the processor", "options": options, "suggested": suggested(options)}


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
            work = trial if message["input"].get("kind") == "trial" else look
            say({"type": "result", "job": job, **work(message["input"], message.get("settings") or {}, check, tell)})
        except Cancelled:
            say({"type": "cancelled", "job": job})
        except Exception as error:  # noqa: BLE001 - said to Alcova, which shows it
            say({"type": "error", "job": job, "message": (str(error) or type(error).__name__)[:500]})


if __name__ == "__main__":
    main()
