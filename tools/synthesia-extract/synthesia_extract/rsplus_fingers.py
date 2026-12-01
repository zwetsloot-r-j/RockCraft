"""M27-E: read Rocksmith+ finger numbers (and the hand) off the video.

How Rocksmith+ draws them (observed on a real capture, see
``specs/M27-E-finger-rsplus.md``):

* every note carries a digit 1-5 drawn just above its *head* (the onset end of
  the bar; on a held note it overlaps the tail), and the digit scrolls with the
  note;
* the digit is coloured by hand: a saturated **cyan** for the right hand and a
  **pink** for the left.  Both hues stay clear of every bar colour;
* it is small — about a third of a white-key lane tall, a few pixels at capture
  resolution — so a single frame is not readable, but a note shows its digit
  for a few dozen frames on its way to the hit line.

So the reader works per note, after the notes are known:

1. **Scroll model.**  The hit-line reader knows when a note's head reaches the
   hit line, not where it is earlier.  Two extra one-pixel bands higher up the
   highway, read like the hit band, give the lag (in frames) at which the same
   heads cross them; interpolating in perspective space (``1 / (y - vy)``)
   between those points places any note's head in any frame.
2. **Collect.**  A second pass over the frames cuts, for each note and each frame
   while its head is in the read window, the patch just above the head, scaled
   to the local lane width and upsampled.  Each patch becomes a soft map of the
   cyan and of the pink digit colour; the stronger colour is that frame's hand.
3. **Average.**  The frame's map is aligned on its centroid and accumulated: the
   average of a few dozen tiny glyphs is a clean one.
4. **Classify** (:func:`read_digit`).  The averaged glyph is matched against
   digit templates drawn in code from hand-written stroke paths (the game's
   narrow sans: OpenCV's built-in fonts are too wide to match it), over a range
   of sizes, widths and stroke weights.  The best digit must also pass simple
   shape checks — its width relative to its height, and for ``1`` versus ``3``
   the width of the glyph's foot — and beat the runner-up by a margin.  The
   two halves of the note's frames, averaged separately, must agree with the
   whole.  Anything less is ``None``: a wrong finger is worse than none.

Nothing here is derived from a real frame; the thresholds were checked against a
real capture locally (see the spec), never trained on one.
"""

from __future__ import annotations

import bisect
import copy
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence

import cv2
import numpy as np

# --- the digit's look --------------------------------------------------------

# Digit colours (OpenCV hue) and how they are turned into a soft map.
RIGHT_HUE = 84  # cyan
LEFT_HUE = 158  # pink
_HUE_SIGMA = 7.0
_DIGIT_S_MIN = 60
_DIGIT_V_RAMP = (100.0, 220.0)  # value ramps 0 -> 1 across this range
_MIN_MATCH = 0.35  # weaker per-pixel colour matches are dropped

# Where the digit sits, in lane widths (``kw`` at the head's row) relative to
# the head: rows ``[head - TOP, head - BOTTOM]``, columns ``lane ± HALF_W``.
_PATCH_TOP = 1.125
_PATCH_BOTTOM = 0.15
_PATCH_HALF_W = 0.6
# The patch is resampled to this many pixels per lane width, times UP.
_PX_PER_KW = 26.7
_UP = 4
_WIN = 64  # side of the centroid-aligned accumulator (px, upsampled)

# Read a note while its head is between these heights above the hit line (in
# lane widths at the hit line): high enough that the digit is clear of the hit
# line, low enough that it is big.
_READ_ABOVE = (0.4, 3.0)
# The scroll-model bands, in lane widths above the hit line: half a lane apart,
# so a head takes only a few frames from one to the next.
_MODEL_ROWS = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0)
_MAX_STEP_LAG = 10  # frames; a step is measured within this

# A digit's centre sits within this many lane widths of the lane centre
# (measured -0.06..+0.18 on a real capture); a neighbour's is ~0.5 away.
_MAX_OFF_CENTRE = 0.3
# A digit is ~0.34 lane widths tall and narrower than that; ink spanning more
# than this (lane widths), or covering more than this share of the patch, is a
# bar or an edge line in a digit-like colour.
_MAX_GLYPH = 0.6
_MAX_INK_SHARE = 0.15
# A frame counts towards a note when its digit colour covers at least this much
# (soft) area in the upsampled patch — a few native pixels.
_MIN_INK = 4.0 * _UP * _UP

# --- acceptance thresholds ----------------------------------------------------

FINGER_MIN_FRAMES = 3  # frames with a digit-coloured glyph
HAND_MIN_AGREE = 0.9  # share of those frames that agree on the colour
FINGER_MIN_SCORE = 0.6  # template correlation of the averaged glyph
FINGER_MIN_MARGIN = 0.03  # ...over the runner-up digit

# --- templates ---------------------------------------------------------------

# Each digit as polylines in a unit box (x right, y down), in the style of the
# game's narrow sans.  Hand-written: no font file, no frame.
_STROKES: dict[int, list[list[tuple[float, float]]]] = {
    1: [[(0.12, 0.22), (0.55, 0.0), (0.55, 1.0)]],
    2: [[(0.06, 0.2), (0.22, 0.03), (0.5, 0.0), (0.78, 0.04), (0.92, 0.24), (0.85, 0.45),
         (0.5, 0.7), (0.06, 1.0), (0.96, 1.0)]],
    3: [[(0.08, 0.1), (0.35, 0.0), (0.68, 0.02), (0.88, 0.2), (0.8, 0.4), (0.45, 0.48)],
        [(0.45, 0.48), (0.84, 0.57), (0.95, 0.77), (0.8, 0.96), (0.45, 1.0), (0.06, 0.9)]],
    4: [[(0.72, 1.0), (0.72, 0.0), (0.02, 0.68), (1.0, 0.68)]],
    5: [[(0.9, 0.0), (0.16, 0.0), (0.1, 0.46), (0.45, 0.38), (0.8, 0.46), (0.95, 0.68),
         (0.85, 0.92), (0.5, 1.0), (0.06, 0.92)]],
}
# Shape checks on the glyph's ink box: width / height, and the width of its
# lowest fifth / height (a "1" stands on one stroke, a "3" on a wide curve).
_ASPECT = {1: (0.0, 0.55), 2: (0.4, 0.75), 3: (0.35, 0.62), 4: (0.6, 1.0), 5: (0.48, 0.8)}
_FOOT = {1: (0.0, 0.25), 3: (0.27, 9.0)}
_INK = 0.4  # a glyph pixel is ink above this fraction of the glyph's peak
_MAX_STROKE = 0.36  # deepest ink pixel's distance to the edge / height (real: <= 0.33)


def _render(digit: int, h: int, aspect: float, th: int) -> np.ndarray:
    w = max(3, int(round(h * aspect)))
    pad = th + 3
    img = np.zeros((h + 2 * pad, w + 2 * pad), np.float32)
    for path in _STROKES[digit]:
        pts = np.array([[pad + x * w, pad + y * h] for x, y in path]) * 8
        cv2.polylines(img, [pts.astype(np.int32)], False, 1.0, th, cv2.LINE_AA, shift=3)
    return cv2.GaussianBlur(img, (0, 0), 1.5)


def _bank() -> dict[int, list[np.ndarray]]:
    out: dict[int, list[np.ndarray]] = {}
    for d in _STROKES:
        out[d] = [
            _render(d, h, a, th)
            for h in range(30, 46, 3)
            for a in (0.38, 0.45, 0.52, 0.6, 0.68)
            for th in (max(2, h // 9), max(3, h // 7), max(4, h // 5))
        ]
    return out


_TEMPLATES = _bank()


def _shape(g: np.ndarray) -> Optional[tuple[float, float]]:
    """``(width / height, foot width / height)`` of a glyph, or ``None`` if it is no digit."""
    ink = g > _INK
    ys, xs = np.nonzero(ink)
    if ys.size == 0:
        return None
    y0, y1 = int(ys.min()), int(ys.max())
    h = y1 - y0 + 1
    if h < 12:  # far too small to be a digit at this scale
        return None
    # Digits are strokes: no ink pixel lies far inside a solid mass.
    if cv2.distanceTransform(ink.astype(np.uint8), cv2.DIST_L2, 5).max() / h > _MAX_STROKE:
        return None
    foot = g[y0 + int(0.8 * h) : y1 + 1] > _INK
    cols = np.flatnonzero(foot.any(axis=0))
    foot_w = (cols.max() - cols.min() + 1) / h if cols.size else 0.0
    return (int(xs.max()) - int(xs.min()) + 1) / h, foot_w


def read_digit(glyph: np.ndarray) -> tuple[Optional[int], float]:
    """A finger 1-5 read off an averaged glyph, or ``None``; and the match score.

    ``glyph`` is a non-negative map of the digit's ink (any scale; the digit
    ~30-45 px tall).  ``None`` when the best-matching digit fails its shape
    checks or does not beat the runner-up by :data:`FINGER_MIN_MARGIN`, and for
    anything that is not one digit — text such as "MISS" is far too wide.
    """
    peak = float(glyph.max()) if glyph.size else 0.0
    if peak <= 0:
        return None, 0.0
    g = (glyph / peak).astype(np.float32)
    shape = _shape(g)
    if shape is None:
        return None, 0.0
    aspect, foot = shape
    scores: dict[int, float] = {}
    for d, temps in _TEMPLATES.items():
        fits = [t for t in temps if t.shape[0] <= g.shape[0] and t.shape[1] <= g.shape[1]]
        if fits:
            scores[d] = max(float(cv2.matchTemplate(g, t, cv2.TM_CCOEFF_NORMED).max()) for t in fits)
    if len(scores) < 2:
        return None, 0.0
    order = sorted(scores, key=scores.get, reverse=True)
    best, score = order[0], scores[order[0]]
    lo, hi = _ASPECT[best]
    flo, fhi = _FOOT.get(best, (0.0, 9.0))
    if not (lo <= aspect <= hi and flo <= foot <= fhi):
        return None, score
    if score < FINGER_MIN_SCORE or score - scores[order[1]] < FINGER_MIN_MARGIN:
        return None, score
    return best, score


# --- scroll model -------------------------------------------------------------


@dataclass
class ScrollModel:
    """Where a head is ``d`` frames before it reaches the hit line.

    Interpolates ``1 / (y - vy)`` — linear in time on a true perspective
    highway — piecewise between measured ``(lag, row)`` points.
    """

    vy: float
    points: list[tuple[float, float]]  # (frames before the hit line, row), ascending

    def row(self, d: float) -> float:
        us = [(lag, 1.0 / (y - self.vy)) for lag, y in self.points]
        if d <= us[0][0]:
            (l0, u0), (l1, u1) = us[0], us[1]
        elif d >= us[-1][0]:
            (l0, u0), (l1, u1) = us[-2], us[-1]
        else:
            k = bisect.bisect_right([lag for lag, _ in us], d)
            (l0, u0), (l1, u1) = us[k - 1], us[k]
        u = u0 + (u1 - u0) * (d - l0) / (l1 - l0)
        return self.vy + 1.0 / u


def model_rows(geo) -> list[int]:
    """The rows of the scroll-model bands for geometry ``geo``, nearest the hit line first."""
    return [int(round(geo.hit_top - f * geo.key_width)) for f in _MODEL_ROWS]


def _onset_train(state: np.ndarray, strong: int) -> np.ndarray:
    """Per frame, how many lanes turn ``STRONG`` (a note head arrives) there."""
    on = state >= strong
    starts = on & ~np.vstack([np.zeros((1, on.shape[1]), bool), on[:-1]])
    return starts.sum(axis=1).astype(np.float64)


def _lag(lower: np.ndarray, upper: np.ndarray, max_lag: int) -> Optional[float]:
    """Frames by which ``lower`` trails ``upper``: the cross-correlation peak, sub-frame."""
    n = min(len(lower), len(upper))
    if n <= max_lag + 2:
        return None
    lo = np.convolve(lower[:n], [0.5, 1.0, 0.5], "same")
    c = np.array([float(np.dot(lo[k:], upper[: n - k])) for k in range(max_lag + 1)])
    if c.max() <= 0:
        return None
    i = int(c.argmax())
    if 0 < i < max_lag:
        den = c[i - 1] - 2 * c[i] + c[i + 1]
        if den:
            return i + 0.5 * (c[i - 1] - c[i + 1]) / den
    return float(i)


def fit_scroll_model(geo, bands_by_row: dict[int, Sequence[np.ndarray]], hit_state: np.ndarray,
                     log=None) -> Optional[ScrollModel]:
    """Measure how many frames before the hit line a head crosses each model row.

    ``bands_by_row`` holds, per :func:`model_rows` row, every frame's band read
    there; ``hit_state`` is the hit-line reader's ``(frames, lanes)`` states.
    The rows are close together, so each one's lag behind the row above is a
    few frames — well under the spacing of repeated notes, which would make a
    longer lag ambiguous — and the lags add up.  ``None`` when a step cannot be
    measured.
    """
    from . import rsplus  # the band reader; imported here, rsplus imports this module

    vx, vy = geo.vanishing_point
    y_s = float(geo.sample_rows[1])
    # Lag 0 is where the hit-line reader sees the onset: its sample row.
    points = [(0.0, y_s)]
    prev = _onset_train(hit_state, rsplus.STRONG)
    if prev.sum() < 1:
        return None
    for y, bands in sorted(bands_by_row.items(), reverse=True):
        if y <= vy + 10 or not len(bands):
            return None
        g = copy.deepcopy(geo)
        scale = (y - vy) / (y_s - vy)
        for ln in g.lanes:
            ln.x = rsplus._project(ln.x, y_s, y, (vx, vy))
        g.key_width = geo.key_width * scale
        g.sample_rows = [y - 1, y, y + 1]
        g = rsplus.refine_lanes(g, bands)
        train = _onset_train(np.stack([rsplus.read_band(b, g)[0] for b in bands]), rsplus.STRONG)
        step = _lag(prev, train, _MAX_STEP_LAG)
        if step is None or step <= 0 or train.sum() < 1:
            if log:
                log(f"rsplus: fingers: could not measure the scroll at row {y}")
            return None
        points.append((points[-1][0] + step, float(y)))
        prev = train
    if log:
        log("rsplus: fingers: scroll model " + ", ".join(f"row {y:.0f} {lag:.1f}" for lag, y in points[1:]))
    return ScrollModel(vy=vy, points=points)


# --- collection -----------------------------------------------------------------


def _hue_dist(h: np.ndarray, c: float) -> np.ndarray:
    d = np.abs(h - c)
    return np.minimum(d, 180.0 - d)


def digit_maps(patch_bgr: np.ndarray, strict: bool = True) -> tuple[np.ndarray, np.ndarray]:
    """Soft ``(right, left)`` digit-colour maps of a BGR patch.

    ``strict`` drops weak per-pixel matches (see :data:`_MIN_MATCH`); the
    lenient map keeps a glyph's soft, anti-aliased edges for reading its shape.
    """
    hsv = cv2.cvtColor(patch_bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    gate = (s > _DIGIT_S_MIN) * np.clip((v - _DIGIT_V_RAMP[0]) / (_DIGIT_V_RAMP[1] - _DIGIT_V_RAMP[0]), 0, 1)
    right = np.exp(-((_hue_dist(h, RIGHT_HUE) / _HUE_SIGMA) ** 2)) * gate
    left = np.exp(-((_hue_dist(h, LEFT_HUE) / _HUE_SIGMA) ** 2)) * gate
    # A bar a few hues off a digit colour (Rocksmith+ paints some keys' bars
    # close to the pink) matches weakly everywhere; a digit's pixels match well.
    if strict:
        right = np.where(right < _MIN_MATCH, 0.0, right)
        left = np.where(left < _MIN_MATCH, 0.0, left)
    return right, left


def _glyph_like(m: np.ndarray) -> bool:
    """Whether a patch's digit-colour map holds one digit-sized, centred glyph."""
    total = float(m.sum())
    if total < _MIN_INK:
        return False
    ph, pw = m.shape
    unit = _PX_PER_KW * _UP  # px per lane width in the patch
    cx = float((m.sum(axis=0) * np.arange(pw)).sum()) / total
    if abs(cx - (pw - 1) / 2) > _MAX_OFF_CENTRE * unit:
        return False
    ink = m > 0.5 * float(m.max())
    if ink.mean() > _MAX_INK_SHARE:
        return False
    ys, xs = np.nonzero(ink)
    return (xs.max() - xs.min() + 1) <= _MAX_GLYPH * unit and (ys.max() - ys.min() + 1) <= _MAX_GLYPH * unit


def _aligned(m: np.ndarray, centre: np.ndarray) -> np.ndarray:
    """``m`` shifted so the centroid of ``centre`` lands in the accumulator's middle."""
    tot = float(centre.sum())
    ys, xs = np.indices(centre.shape)
    cy, cx = float((ys * centre).sum()) / tot, float((xs * centre).sum()) / tot
    shift = np.float32([[1, 0, _WIN / 2 - cx], [0, 1, _WIN / 2 - cy]])
    return cv2.warpAffine(m.astype(np.float32), shift, (_WIN, _WIN), flags=cv2.INTER_LINEAR)


@dataclass
class NoteGlyphs:
    """What one note's frames showed: per-frame hands and aligned glyph maps."""

    hands: list[str] = field(default_factory=list)  # "R" / "L" per counted frame
    maps: list[np.ndarray] = field(default_factory=list)  # aligned maps, frame order


@dataclass
class Target:
    pitch: int
    lane_x: float  # at the geometry's sample row
    onset_frame: float  # frame at which the head reaches the hit line


def collect(frames: Iterable[np.ndarray], geo, model: ScrollModel, targets: Sequence[Target]) -> list[NoteGlyphs]:
    """Second pass: each target's digit glyphs while its head is in the read window."""
    from .rsplus import _project as project
    vx, vy = geo.vanishing_point
    y_s = float(geo.sample_rows[1])
    kw_s = geo.key_width
    hit = float(geo.hit_top)
    kw_hit = kw_s * (hit - vy) / (y_s - vy)
    y_lo, y_hi = hit - _READ_ABOVE[1] * kw_hit, hit - _READ_ABOVE[0] * kw_hit
    # Frames-before-hit range matching the read window (row decreases with d).
    d_grid = np.linspace(0.0, 400.0, 4001)
    rows = np.array([model.row(d) for d in d_grid])
    inside = np.flatnonzero((rows >= y_lo) & (rows <= y_hi))
    out = [NoteGlyphs() for _ in targets]
    if inside.size == 0:
        return out
    d_min, d_max = float(d_grid[inside[0]]), float(d_grid[inside[-1]])
    order = sorted(range(len(targets)), key=lambda i: targets[i].onset_frame)
    onsets = [targets[i].onset_frame for i in order]
    ph = int(round((_PATCH_TOP - _PATCH_BOTTOM) * _PX_PER_KW)) * _UP
    pw = int(round(2 * _PATCH_HALF_W * _PX_PER_KW)) * _UP
    for f, frame in enumerate(frames):
        a = bisect.bisect_left(onsets, f + d_min)
        b = bisect.bisect_right(onsets, f + d_max)
        if a >= b:
            continue
        H, W = frame.shape[:2]
        for j in order[a:b]:
            t = targets[j]
            y = model.row(t.onset_frame - f)
            kw = kw_s * (y - vy) / (y_s - vy)
            x = project(t.lane_x, y_s, y, (vx, vy))
            x0, x1 = x - _PATCH_HALF_W * kw, x + _PATCH_HALF_W * kw
            y0, y1 = y - _PATCH_TOP * kw, y - _PATCH_BOTTOM * kw
            if x0 < 0 or y0 < 0 or x1 > W or y1 > H:
                continue
            # Sub-pixel crop + resample to the fixed, upsampled patch size.
            sx, sy = (x1 - x0) / pw, (y1 - y0) / ph
            M = np.float32([[sx, 0, x0], [0, sy, y0]])
            patch = cv2.warpAffine(frame, M, (pw, ph), flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP)
            right, left = digit_maps(patch)
            soft = dict(zip(("R", "L"), digit_maps(patch, strict=False)))
            # Each colour counts only where its ink is glyph-sized and centred:
            # a bar of a digit-like hue fills the patch, a highway edge runs
            # through it, and a neighbouring lane's digit sits off to the side.
            ok = {h: _glyph_like(m) for h, m in (("R", right), ("L", left))}
            cands = [(float(m.sum()), h, m) for h, m in (("R", right), ("L", left)) if ok[h]]
            if not cands:
                continue
            _ink, hand, m = max(cands, key=lambda c: c[0])
            out[j].hands.append(hand)
            out[j].maps.append(_aligned(soft[hand], m))
    return out


def judge(glyphs: NoteGlyphs) -> tuple[Optional[str], Optional[int]]:
    """A note's ``(hand, finger)`` from its glyphs: ``"Left"``/``"Right"``/None, 1-5/None."""
    n = len(glyphs.hands)
    if n < FINGER_MIN_FRAMES:
        return None, None
    right = glyphs.hands.count("R")
    major = "R" if right * 2 >= n else "L"
    agree = max(right, n - right) / n
    if agree < HAND_MIN_AGREE:
        return None, None
    hand = "Right" if major == "R" else "Left"
    maps = [m for h, m in zip(glyphs.hands, glyphs.maps) if h == major]
    if len(maps) < FINGER_MIN_FRAMES:
        return hand, None
    whole, _ = read_digit(np.mean(maps, axis=0))
    if whole is None:
        return hand, None
    if len(maps) >= 2 * FINGER_MIN_FRAMES:
        half = len(maps) // 2
        for part in (maps[:half], maps[half:]):
            d, _ = read_digit(np.mean(part, axis=0))
            if d != whole:
                return hand, None
    return hand, whole
