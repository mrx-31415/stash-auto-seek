"""Auto Cover's finishing steps, standard library only.

1. The sharpest same moment: the picked frame's neighbours within 1.5 s
   (4 a second, 720 px high at most) go through ``auto-cover-person``, which
   gives each a person mask, the sharpness of the person (Laplacian variance
   on a 640-wide grey copy, over the dilated mask) and a 64 x 36 thumbnail for
   telling whether it is the same moment. A neighbour that is the same moment
   (correlation >= .8 with the picked frame) and at least 1.15 times sharper
   replaces it; the sharpest such one wins.
2. The grade (``auto-cover-grade``) gives that frame the "cover look": the
   person mask finds the skin, the white balance moves the skin's hue toward
   that of real covers and takes the colour cast off everything else, the levels and a skin-centred tone curve brighten it
   toward a target predicted from the frame (less of a lift when the skin
   is already bright), colour follows the new lightness but eases off toward
   white so bright skin keeps its gradation, and a little local contrast and
   sharpening finish it.

3. Optionally, before the grade, ``auto-cover-enhance`` (a super-resolution
   model) cleans the frame up: shrunk to half size, upscaled 4x, shrunk back.
   At cover size that mostly removes compression blocking.

The models do all the pixel work; this module only builds the inputs that
depend on the frame's size (resize weights in OpenCV's manner and two
Gaussian kernels), so the graphs need no shape arithmetic.
"""

import math
from array import array

HEIGHT = 720  # frames are graded at this height at most
KMAX = 255  # length of the clarity kernel input (zero-padded)
PERSON_HEIGHT = 520  # the person mask runs at this height
INFO = 8  # skin luma target, skin C/L target, white balance (a, b), curve pivot and target, skin C/L, sharpening
BURST_SECONDS = 1.5  # neighbours this far either side of the picked frame
BURST_FPS = 4
SAME_MOMENT = 0.8  # thumbnail correlation with the picked frame
SHARPER = 1.15  # how much sharper a neighbour must be to replace it
GRID_WIDTH = 640  # sharpness is measured at this width
THUMB = (36, 64)  # the same-moment thumbnail (h, w)


def resize_weights(src: int, dst: int, area: bool | None) -> array:
    """cv2.resize along one axis as a dst x src weight matrix (row-major).
    ``area`` True: INTER_AREA shrinking; None: INTER_AREA enlarging (cv2's
    linear variant); False: INTER_LINEAR."""
    m = array("f", bytes(4 * src * dst))
    scale, inv = src / dst, dst / src
    if area is True:
        for dx in range(dst):
            f1 = dx * scale
            f2 = f1 + scale
            s1, s2 = math.ceil(f1), math.floor(f2)
            cell = min(scale, src - f1)
            row = dx * src
            if s1 - f1 > 1e-3:
                m[row + s1 - 1] += (s1 - f1) / cell
            for sx in range(s1, s2):
                m[row + sx] += 1 / cell
            if f2 - s2 > 1e-3 and s2 < src:
                m[row + s2] += min(min(f2 - s2, 1.0), cell) / cell
        return m
    for dx in range(dst):
        if area is None:
            sx = math.floor(dx * scale)
            fx = (dx + 1) - (sx + 1) * inv
            fx = 0.0 if fx <= 0 else fx - math.floor(fx)
        else:
            fx = (dx + 0.5) * scale - 0.5
            sx = math.floor(fx)
            fx -= sx
        if sx < 0:
            fx, sx = 0.0, 0
        if sx >= src - 1:
            fx, sx = 0.0, src - 1
        m[dx * src + sx] += 1 - fx
        if fx:
            m[dx * src + sx + 1] += fx
    return m


def area_weights(h: int, w: int, dh: int, dw: int) -> tuple[array, array]:
    shrink = dh <= h and dw <= w  # cv2 uses the area table only when both axes shrink
    mode = True if shrink else None
    return resize_weights(h, dh, mode), resize_weights(w, dw, mode)


def rows(m: array, src: int, start: int, count: int) -> array:
    return m[start * src : (start + count) * src]


def gauss_kernel(sigma: float, length: int) -> array:
    """cv2.getGaussianKernel for a float image (ksize = round(8 sigma + 1) | 1),
    centred in ``length`` taps."""
    k = int(round(sigma * 8 + 1)) | 1
    k = min(k, length if length % 2 else length - 1)
    c = (k - 1) / 2
    g = [math.exp(-((i - c) ** 2) / (2 * sigma * sigma)) for i in range(k)]
    s = sum(g)
    pad = (length - k) // 2
    return array("f", [0.0] * pad + [v / s for v in g] + [0.0] * (length - k - pad))


def grade_inputs(h: int, w: int) -> dict:
    """The grade's size-dependent inputs for an h x w frame: name -> (data, shape)."""
    k = 448 / min(h, w)
    rw, rh = max(448, round(w * k)), max(448, round(h * k))
    oy, ox = (rh - 448) // 2, (rw - 448) // 2
    ay, ax = area_weights(h, w, rh, rw)
    return {
        "crop_y": (rows(ay, h, oy, 448), (448, h)),
        "crop_x": (rows(ax, w, ox, 448), (448, w)),
        "k_clarity": (gauss_kernel(0.015 * w, KMAX), (KMAX,)),
        "k_sharpen": (gauss_kernel(h / 720, 9), (9,)),
    }


def person_inputs(h: int, w: int) -> dict:
    """The person model's size-dependent inputs for h x w frames."""
    pw = round(w * PERSON_HEIGHT / h)
    py, px = area_weights(h, w, PERSON_HEIGHT, pw)
    gh = round(GRID_WIDTH * h / w)
    sy, sx = area_weights(h, w, *THUMB)
    return {
        "person_y": (py, (PERSON_HEIGHT, h)),
        "person_x": (px, (pw, w)),
        "up_y": (resize_weights(PERSON_HEIGHT, h, False), (h, PERSON_HEIGHT)),
        "up_x": (resize_weights(pw, w, False), (w, pw)),
        "grid_y": (resize_weights(h, gh, False), (gh, h)),
        "grid_x": (resize_weights(w, GRID_WIDTH, False), (GRID_WIDTH, w)),
        "small_y": (sy, (THUMB[0], h)),
        "small_x": (sx, (THUMB[1], w)),
    }


def measure(session, frame: bytes, w: int, h: int) -> tuple[bytes, float, list[float]]:
    """One h x w RGB frame's person map (float32 bytes), person sharpness and
    same-moment thumbnail. Frames go one at a time: a whole burst at once
    needs gigabytes."""
    feed = {"frames": (frame, (1, h, w, 3), 2)}
    feed.update({name: (data, shape, 1) for name, (data, shape) in person_inputs(h, w).items()})
    out = session.run(feed, {"person": (h * w * 4, 2), "sharp": 1, "small": THUMB[0] * THUMB[1]})
    return out["person"], out["sharp"][0], out["small"]


def same_moment(a: list[float], b: list[float]) -> bool:
    return sum(x * y for x, y in zip(a, b)) >= SAME_MOMENT


def sharpest(sharp: list[float], small: list[list[float]], centre: int) -> int:
    """The burst frame to use: the sharpest neighbour that is the same moment
    as the centre frame and clearly sharper than it, else the centre frame."""
    ok = [
        i for i in range(len(sharp))
        if i != centre and same_moment(small[i], small[centre]) and sharp[i] >= SHARPER * sharp[centre]
    ]  # fmt: skip
    return max(ok, key=lambda i: sharp[i]) if ok else centre


def sharpest_frame(session, frames: list[bytes], w: int, h: int, centre: int) -> tuple[int, float, bytes]:
    """``sharpest`` over a burst, measuring one frame at a time and keeping
    only the person map of the frame that is winning so far: (index, sharpness
    gain over the centre frame, person map of that frame)."""
    person, base, thumb = measure(session, frames[centre], w, h)
    best, best_sharp = centre, base
    for i, frame in enumerate(frames):
        if i == centre:
            continue
        candidate, sharp, small = measure(session, frame, w, h)
        if same_moment(small, thumb) and sharp >= SHARPER * base and (best == centre or sharp > best_sharp):
            best, best_sharp, person = i, sharp, candidate
    return best, best_sharp / base if base > 0 else 1.0, person


def grade(session, rgb: bytes, w: int, h: int, stats: list[float], person: bytes) -> tuple[bytes, list[float]]:
    """Grade an h x w RGB frame; ``stats`` are the picked frame's 58 pixel
    statistics from the picker (they set the levels), ``person`` its person
    map (float32 bytes). Returns the graded RGB bytes and the grade's
    measurements (INFO numbers)."""
    feed = {"frame": (rgb, (h, w, 3), 2), "stats": (array("f", stats), (58,), 1), "person": (person, (h, w), 1)}
    feed.update({name: (data, shape, 1) for name, (data, shape) in grade_inputs(h, w).items()})
    out = session.run(feed, {"image": (h * w * 3, 2), "info": INFO})
    return out["image"], list(out["info"])


def enhance(session, rgb: bytes, w: int, h: int) -> bytes:
    """An h x w RGB frame through the enhance model: area-shrunk to half size,
    upscaled 4x, area-shrunk back to h x w. Returns RGB bytes of the same size."""
    h2, w2 = max(1, h // 2), max(1, w // 2)
    half_y, half_x = area_weights(h, w, h2, w2)
    down_y, down_x = area_weights(4 * h2, 4 * w2, h, w)
    feed = {
        "frame": (rgb, (h, w, 3), 2),
        "half_y": (half_y, (h2, h), 1),
        "half_x": (half_x, (w2, w), 1),
        "down_y": (down_y, (h, 4 * h2), 1),
        "down_x": (down_x, (w, 4 * w2), 1),
    }
    return session.run(feed, {"image": (h * w * 3, 2)})["image"]
