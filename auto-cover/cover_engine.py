"""Auto Cover's picker, standard library only.

A frame every 10 seconds, scaled to 448 px on its short side and centre-cropped
to 448 x 448 by ffmpeg, goes through one ONNX model (``auto-cover-v3``) that
returns five cover scores (one per scorer seed), 58 pixel statistics, the
frame's value range, a face score (how clear, large and frontal the best face
is; 0 without one) and a preference score (a small re-ranker trained on
people's good/bad judgements of candidate covers). Each seed's scores are
standardised within the scene and averaged; the best frames at least ``GAP``
seconds apart are the candidates. The pick is the best of the first
``RERANK`` candidates by preference score plus ``PREF_Z`` times the
standardised cover score; the other suggestions follow the cover score
re-ranked with the face score, spread over the scene (at least a tenth of it
apart) so they don't all show the same moment.
"""

import statistics
import subprocess
from concurrent.futures import ThreadPoolExecutor

STEP = 10.0  # seconds between sampled frames
SIZE = 448
FRAME_BYTES = SIZE * SIZE * 3
GAP = 20.0  # candidates are at least this far apart
SPREAD_PARTS = 10  # the suggestions after the first are at least 1/SPREAD_PARTS of the scene apart...
SPREAD_MIN = 60.0  # ...and at least this many seconds
MIN_RANGE = 12  # frames flatter than this (black, fades) are skipped
SEEDS = 5
STATS = 58
RERANK = 4  # the pick is re-ranked among this many candidates...
PREF_Z = 0.111  # ...by preference + PREF_Z x the cover score standardised over the scene
FACE_GATE_LOW = 0.1  # a pick whose face score is below this (face cut off, or none)...
FACE_GATE_HIGH = 0.4  # ...gives way to the preferred one of the FACE_GATE_POOL best
FACE_GATE_POOL = 6  # candidates whose face score is at least FACE_GATE_HIGH, if any


def grid_times(duration: float) -> list[float]:
    """Every STEP seconds from 0, stopping a second before the end."""
    times, t = set(), 0.0
    while t < duration - 1:
        times.add(round(min(t, duration - 1), 2))
        t += STEP
    return sorted(times)


PREVIEW_HEIGHT = 240  # the live view's picture of each frame (whole frame, JPEG)


def grab(ffmpeg: str, path: str, t: float, timeout: float = 60, preview: str | None = None) -> bytes | None:
    """One frame at ``t`` as 448 x 448 RGB bytes, or None. With ``preview``,
    the same decode also writes the whole frame, PREVIEW_HEIGHT high, to that
    JPEG file."""
    crop = f"scale='if(lt(iw,ih),{SIZE},-2)':'if(lt(iw,ih),-2,{SIZE})',crop={SIZE}:{SIZE}"
    raw = ["-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    if preview:
        graph = f"[0:v]split[a][b];[a]{crop}[crop];[b]scale=-2:'min({PREVIEW_HEIGHT},ih)':flags=area[small]"
        outputs = ["-filter_complex", graph, "-map", "[crop]", *raw,
                   "-map", "[small]", "-frames:v", "1", "-q:v", "4", "-y", preview]  # fmt: skip
    else:
        outputs = ["-vf", crop, *raw]
    command = [ffmpeg, "-nostdin", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", path, *outputs]
    try:
        r = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return None
    return r.stdout if len(r.stdout) == FRAME_BYTES else None


def position(t: float, duration: float) -> list[float]:
    x = t / duration
    return [x, x * x, 1.0 if t < 30 else 0.0]


def score_frame(session, pixels: bytes, t: float, duration: float) -> dict:
    out = session.run(
        {"pixels": (pixels, (1, SIZE, SIZE, 3), 2), "pos": (position(t, duration), (1, 3), 1)},
        {"scores": SEEDS, "stats": STATS, "range": 1, "face": 1, "pref": 1},
    )
    return {
        "t": t, "scores": list(out["scores"]), "stats": list(out["stats"]),
        "range": out["range"][0], "face": out["face"][0], "pref": out["pref"][0],
    }  # fmt: skip


def ensemble(frames: list[dict]) -> list[float]:
    """Each seed standardised over the scene's usable frames, then averaged."""
    if not frames:
        return []
    total = [0.0] * len(frames)
    for k in range(SEEDS):
        col = [f["scores"][k] for f in frames]
        mean = statistics.fmean(col)
        sd = statistics.pstdev(col) if len(col) > 1 else 0.0
        for i, v in enumerate(col):
            total[i] += (v - mean) / (sd + 1e-6)
    return [v / SEEDS for v in total]


def candidates(frames: list[dict], values: list[float], count: int = 10) -> list[int]:
    """Indices of the best frames, at least GAP seconds apart."""
    picked: list[int] = []
    for i in sorted(range(len(frames)), key=lambda i: -values[i]):
        if all(abs(frames[i]["t"] - frames[j]["t"]) >= GAP for j in picked):
            picked.append(i)
            if len(picked) == count:
                break
    return picked


def preferred(frames: list[dict], first: list[dict]) -> dict:
    """The one of ``first`` (the best candidates by cover score) with the
    highest preference score plus PREF_Z x its cover score standardised over
    all of ``frames``."""
    values = [f["value"] for f in frames]
    mean = statistics.fmean(values)
    sd = statistics.pstdev(values) if len(values) > 1 else 0.0
    return max(first, key=lambda f: f["pref"] + PREF_Z * (f["value"] - mean) / (sd + 1e-6))


def face_gated(frames: list[dict], order: list[dict]) -> dict:
    """The preferred of the first RERANK candidates (``order``: by cover
    score); when its face is cut off or missing (face < FACE_GATE_LOW), the
    preferred of the first FACE_GATE_POOL with a clear face instead, if any."""
    best = preferred(frames, order[:RERANK])
    if best["face"] >= FACE_GATE_LOW:
        return best
    faces = [f for f in order[:FACE_GATE_POOL] if f["face"] >= FACE_GATE_HIGH and "pref" in f]
    return preferred(frames, faces) if faces else best


def ranked(frames: list[dict], count: int = 5) -> list[dict]:
    """The best ``count`` frames. The first: the best of the first RERANK
    candidates by preference (see ``preferred``; one with a clear face if
    that has none, see ``face_gated``), or, for frames without a
    preference score, the best of the ten candidates by cover score re-ranked
    with the face score added. The rest: the next by that face re-ranking
    (then further candidates by cover score) that lie at least a spread apart
    from those already chosen, a tenth of the scene and at least SPREAD_MIN
    seconds; only when that leaves slots empty, GAP apart."""
    values = [f["value"] for f in frames]
    order = [frames[i] for i in candidates(frames, values, count=len(frames))]
    pool = sorted(order[:10], key=lambda f: -(f["value"] + f["face"])) + order[10:]
    if not pool:
        return []
    if all("pref" in f for f in order[:RERANK]):
        best = face_gated(frames, order)
        pool = [best] + [f for f in pool if f is not best]
    times = [f["t"] for f in frames]
    spread = max(SPREAD_MIN, (max(times) - min(times)) / SPREAD_PARTS)
    picks = pool[:1]
    for gap in (spread, GAP):
        for f in pool:
            if len(picks) == count:
                return picks
            if f not in picks and all(abs(f["t"] - p["t"]) >= gap for p in picks):
                picks.append(f)
    return picks


def analyse(session, grab_at, duration: float, on_frame=None, grabbers: int = 3, times: list[float] | None = None,
            known: dict | None = None) -> list[dict]:
    """Score the scene's grid (or ``times``); returns usable frames with their ensemble score.
    ``grab_at(t)`` returns the 448 x 448 frame at ``t`` (see ``grab``) or
    None. Frames are grabbed ``grabbers`` at a time and scored in order as
    they arrive; ``on_frame(done, total, frames)`` sees the usable frames so
    far after each one. ``known`` ({round(t, 2): frame} from earlier runs,
    without stats) saves scoring those again; frames scored now are added to
    it."""
    known = {} if known is None else known
    frames = []
    times = grid_times(duration) if times is None else times
    todo = [t for t in times if round(t, 2) not in known]
    for t in times:
        f = known.get(round(t, 2))
        if f is not None and f["range"] >= MIN_RANGE:
            frames.append(f)
    with ThreadPoolExecutor(max(1, grabbers)) as pool:
        for n, (t, pixels) in enumerate(zip(todo, pool.map(grab_at, todo))):
            if pixels is not None:
                f = score_frame(session, pixels, t, duration)
                known[round(t, 2)] = f
                if f["range"] >= MIN_RANGE:
                    frames.append(f)
            if on_frame:
                on_frame(len(times) - len(todo) + n + 1, len(times), frames)
    frames.sort(key=lambda f: f["t"])
    for f, v in zip(frames, ensemble(frames)):
        f["value"] = v
    return frames
