"""Auto Cover's preview videos, standard library and ffmpeg only.

Stash makes a scene's preview from short clips at even steps, so they often
land on a title card, a close-up or a blur. Here the cover model chooses the
moments instead: the clips go to the best-scoring moments between Stash's
exclusions, in order and spread out, each kept clear of a cut (a clip that
runs into a cut looks jumpy). The file is Stash's own, by name, length and
encoder settings, so Stash serves it as usual; it is made in place of
Stash's or, where Stash has made none, from scratch (Stash's own Generate
skips existing files unless told to overwrite them).
"""

import os
import shutil
import subprocess
import tempfile

PREVIEW_GAP = 0.5  # preview clips at least this share of an even step apart, in order
CUT_SCORE = 0.3  # ffmpeg's scene-change score that counts as a cut
CUT_LOOK = 2.0  # seconds either side of a clip's moment searched for cuts
CUT_MARGIN = 0.1  # seconds a clip keeps clear of a cut
REFINE_OFFSETS = (-6.67, -3.33, 3.33, 6.67)  # seconds around a promising moment of the coarse grid
REFINE_BEST = 12  # promising: the coarse choice's moments and this many best ones
CRF = 21  # Stash's preview chunks
WEBP_FPS = 12
MIN_CLIP = 0.75  # Stash's shortest clip


# ── moments ──


def best(options: list[float], scores: dict) -> float | None:
    scored = [(scores[round(t, 3)], t) for t in options if round(t, 3) in scores]
    return max(scored)[1] if scored else None


def exclusion(value: str, duration: float) -> float:
    """Stash's preview exclusion: seconds, or a share of the scene ("10%")."""
    value = (value or "0").strip()
    try:
        return duration * float(value[:-1]) / 100 if value.endswith("%") else float(value)
    except ValueError:
        return 0.0


def preview_windows(duration: float, settings: dict) -> list[tuple[float, float]]:
    """Stash's preview segments as windows (start, end): ``segments`` equal
    steps between the exclusions; Stash's clip i starts at window i's start."""
    segments = max(1, int(settings.get("previewSegments") or 12))
    start = exclusion(settings.get("previewExcludeStart"), duration)
    end = exclusion(settings.get("previewExcludeEnd"), duration)
    if duration <= start + end:  # as Stash: exclusions longer than the scene count for nothing
        start = end = 0.0
    step = (duration - start - end) / segments
    return [(start + i * step, start + (i + 1) * step) for i in range(segments)]


def preview_starts(duration: float, settings: dict, candidates: list[float], scores: dict, free: bool = False) -> list[float]:
    """Where each clip starts. Fixed: centred on the best candidate whose clip
    fits in its window, else Stash's own start. Free: centred on the
    best-scoring set of candidates anywhere between the exclusions, in order and
    at least PREVIEW_GAP of an even step apart (fixed if too few fit)."""
    clip = clip_length(settings)
    windows = preview_windows(duration, settings)
    if free:
        a, b = windows[0][0] + clip / 2, windows[-1][1] - clip / 2
        pool = [(t, scores[round(t, 3)]) for t in sorted(candidates) if a <= t <= b and round(t, 3) in scores]
        gap = PREVIEW_GAP * (windows[0][1] - windows[0][0])
        picked = spaced_best(pool, len(windows), max(gap, clip))
        if picked:
            return [t - clip / 2 for t in picked]
    starts = []
    for a, b in windows:
        inside = [t for t in candidates if a + clip / 2 <= t <= b - clip / 2]
        pick = best(inside, scores)
        starts.append(a if pick is None else pick - clip / 2)
    return starts


def spaced_best(pool: list[tuple[float, float]], count: int, gap: float) -> list[float] | None:
    """``count`` times from ``pool`` (sorted (time, score)), in order and at
    least ``gap`` apart, with the highest total score; None if they don't fit."""
    if count <= 0 or len(pool) < count:
        return None
    times = [t for t, _ in pool]
    previous = [0] * len(pool)  # how many pool entries end at least gap before entry j
    i = 0
    for j, t in enumerate(times):
        while i < j and times[i] <= t - gap:
            i += 1
        previous[j] = i
    none = float("-inf")
    layer = [s for _, s in pool]
    links = []
    for _ in range(count - 1):
        prefix, arg, run, at = [], [], none, -1
        for j, v in enumerate(layer):
            if v > run:
                run, at = v, j
            prefix.append(run)
            arg.append(at)
        nxt, link = [], []
        for j, (_, s) in enumerate(pool):
            k = previous[j] - 1
            if k >= 0 and prefix[k] > none:
                nxt.append(prefix[k] + s)
                link.append(arg[k])
            else:
                nxt.append(none)
                link.append(-1)
        links.append(link)
        layer = nxt
    j = max(range(len(pool)), key=lambda n: layer[n])
    if layer[j] == none:
        return None
    picked = [j]
    for link in reversed(links):
        j = link[j]
        picked.append(j)
    return [times[j] for j in reversed(picked)]


def cuts_near(ffmpeg: str, path: str, t: float) -> list[float]:
    """Hard cuts (shot changes) within CUT_LOOK seconds of ``t``."""
    start = max(t - CUT_LOOK, 0.0)
    command = [ffmpeg, "-nostdin", "-hide_banner", "-threads", "1", "-ss", f"{start:.3f}", "-t", f"{2 * CUT_LOOK:.3f}", "-i", path,
               "-an", "-sn", "-vf", f"scale=160:-2,select='gt(scene,{CUT_SCORE})',showinfo", "-f", "null", "-"]  # fmt: skip
    result = subprocess.run(command, capture_output=True, timeout=120, check=False)
    found = []
    for line in result.stderr.decode(errors="replace").splitlines():
        if "pts_time:" in line:
            try:
                found.append(start + float(line.split("pts_time:")[1].split()[0]))
            except ValueError:
                pass
    return found


def fit_between_cuts(t: float, clip: float, cuts: list[float]) -> float | None:
    """Where a clip centred near ``t`` starts so that it holds no cut: inside
    the shot around ``t``, as close to centred on ``t`` as it fits; None when
    that shot is shorter than the clip."""
    before = max((c for c in cuts if c <= t), default=float("-inf"))
    after = min((c for c in cuts if c > t), default=float("inf"))
    low, high = before + CUT_MARGIN, after - CUT_MARGIN - clip
    if high < low:
        return None
    return min(max(t - clip / 2, low, 0.0), high)


def preview_plan(duration: float, settings: dict, scores: dict, free: bool, cuts_at=None, rounds: int = 6) -> list[float]:
    """Clip starts as preview_starts chooses them, with every clip kept clear
    of cuts: a clip is shifted inside its shot, or, when the shot is too short,
    its moment is dropped and the choice made again. ``cuts_at(t)`` returns
    the cuts near ``t`` (None: don't look)."""
    clip = clip_length(settings)
    pool = dict(scores)
    seen: dict = {}
    starts = preview_starts(duration, settings, sorted(pool), pool, free)
    for _ in range(rounds if cuts_at else 0):
        fixed, dropped = [], False
        for start in starts:
            t = round(start + clip / 2, 3)
            if t not in pool:  # Stash's own start: keep it, shifted if it can be
                if t not in seen:
                    seen[t] = cuts_at(t)
                shifted = fit_between_cuts(t, clip, seen[t])
                fixed.append(start if shifted is None else shifted)
                continue
            if t not in seen:
                seen[t] = cuts_at(t)
            shifted = fit_between_cuts(t, clip, seen[t])
            if shifted is None:
                pool.pop(t)
                dropped = True
            fixed.append(shifted)
        if not dropped:
            return fixed
        starts = preview_starts(duration, settings, sorted(pool), pool, free)
    return starts


def clip_length(settings: dict) -> float:
    return max(float(settings.get("previewSegmentDuration") or MIN_CLIP), MIN_CLIP)


def whole_scene(duration: float, settings: dict) -> bool:
    """Stash's preview of a scene shorter than all its clips together is the
    whole scene (stash#2496)."""
    return duration < clip_length(settings) * max(1, int(settings.get("previewSegments") or 12))


def previews_apply(duration: float, settings: dict) -> bool:
    """Choosing moments only pays off with room to move: at least twice the
    clips' length, and windows longer than a clip. Otherwise Stash's own
    preview (whole scene, or its even clips) is the one to have."""
    segments = max(1, int(settings.get("previewSegments") or 12))
    clip = clip_length(settings)
    windows = preview_windows(duration, settings)
    return duration > segments * clip * 2 and windows[0][1] - windows[0][0] > clip


def stash_starts(duration: float, settings: dict) -> list[float]:
    """Where Stash's own clips start: at its windows' starts."""
    return [a for a, _ in preview_windows(duration, settings)]


def preview_span(duration: float, settings: dict) -> tuple[float, float]:
    """Where a clip's middle may be: between the exclusions, half a clip in."""
    windows = preview_windows(duration, settings)
    half = clip_length(settings) / 2
    return windows[0][0] + half, windows[-1][1] - half


def coarse_times(grid: list[float], duration: float, settings: dict) -> list[float]:
    """The moments of the cover's grid (see cover_engine.grid_times) a clip may
    centre on: scored first, and shared with the cover."""
    a, b = preview_span(duration, settings)
    return [t for t in grid if a <= t <= b]


def refine_times(duration: float, settings: dict, scores: dict, free: bool) -> list[float]:
    """More moments to score around the promising ones of the coarse grid (the
    clips chosen from it and the REFINE_BEST best), REFINE_OFFSETS apart."""
    a, b = preview_span(duration, settings)
    clip = clip_length(settings)
    chosen = [round(s + clip / 2, 2) for s in preview_starts(duration, settings, sorted(scores), scores, free)]
    best = sorted(scores, key=lambda t: -scores[t])[:REFINE_BEST]
    known = {round(t, 2) for t in scores}
    around = {round(c + o, 2) for c in (*chosen, *best) for o in REFINE_OFFSETS}
    return sorted(t for t in around if a <= t <= b and t not in known)


# ── files ──


def stash_files(generated: str, name: str) -> dict:
    """Stash's preview files for a scene (by its hash ``name``)."""
    return {
        "preview": os.path.join(generated, "screenshots", f"{name}.mp4"),
        "webp": os.path.join(generated, "screenshots", f"{name}.webp"),
    }


def ffmpeg_run(ffmpeg: str, *args: str, timeout: float = 600) -> None:
    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args]
    result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    if result.returncode != 0:
        raise ValueError(f"ffmpeg failed: {result.stderr.decode(errors='replace')[-300:]}")


def build_preview(ffmpeg: str, path: str, starts: list[float], settings: dict, work: str, clip: float | None = None,
                  on_clip=None) -> str:
    """Stash's preview: the clips at ``starts`` (``clip`` long, Stash's clip
    length by default), with its encoder settings, joined without
    re-encoding. ``on_clip(done, total)`` hears of each clip."""
    clip = clip or clip_length(settings)
    preset = (settings.get("previewPreset") or "slow").lower()
    audio = ["-c:a", "aac", "-b:a", "128k"] if settings.get("previewAudio", True) else ["-an"]
    chunks = []
    for i, t in enumerate(starts):
        chunk = os.path.join(work, f"c{i:03d}.mp4")
        ffmpeg_run(ffmpeg, "-ss", f"{max(t, 0):.3f}", "-i", path, "-t", f"{clip:.3f}", "-max_muxing_queue_size", "1024",
                   "-vf", "scale=640:-2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.2",
                   "-preset", preset, "-crf", str(CRF), "-threads", "2", "-strict", "-2", *audio, chunk)  # fmt: skip
        chunks.append(chunk)
        if on_clip:
            on_clip(i + 1, len(starts))
    listing = os.path.join(work, "chunks.txt")
    with open(listing, "w") as out:
        out.write("".join(f"file '{c}'\n" for c in chunks))
    preview = os.path.join(work, "preview.mp4")
    ffmpeg_run(ffmpeg, "-f", "concat", "-safe", "0", "-i", listing, "-c", "copy", preview)
    return preview


def build_webp(ffmpeg: str, preview: str, work: str) -> str:
    out = os.path.join(work, "preview.webp")
    ffmpeg_run(ffmpeg, "-i", preview, "-vf", f"scale=640:-2,fps={WEBP_FPS}", "-c:v", "libwebp", "-lossless", "1",
               "-q:v", "70", "-compression_level", "6", "-preset", "default", "-loop", "0", "-threads", "2", "-an", out)  # fmt: skip
    return out


def replace(source: str, target: str) -> None:
    """Put ``source`` in place of ``target`` in one step, keeping its mode
    (or, for a new file, readable by all)."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    temporary = f"{target}.auto-cover-tmp"
    shutil.copyfile(source, temporary)
    with_mode = os.stat(target).st_mode & 0o777 if os.path.exists(target) else 0o644
    os.chmod(temporary, with_mode)
    os.replace(temporary, target)


def scratch() -> str:
    return tempfile.mkdtemp(prefix="auto-cover-media-")
