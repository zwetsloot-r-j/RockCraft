"""Tests for reading Rocksmith+ finger numbers off the video (M27-E).

All fixtures are synthetic (``synthesia_extract.rsplus_synth``): digits are drawn
with OpenCV's Hershey font squeezed to the game's proportions, which is not the
source of the reader's stroke templates, so a pass is not a tautology.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import cv2
import numpy as np
import pytest

HERE = os.path.dirname(__file__)
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from synthesia_extract import rsplus, rsplus_fingers  # noqa: E402
from synthesia_extract.rsplus_audio import Attack, anchor_notes  # noqa: E402
from synthesia_extract.rsplus_synth import HOLLOW, RsConfig, RsNote, RsSynth, Zone  # noqa: E402
from synthesia_extract.schema import Hand  # noqa: E402

FPS = 30.0
FRAME_US = int(1e6 / FPS)
# White keys from C3; a note needs ~25 frames on screen before its onset for
# its digit to scroll through the read window.
WHITE = (48, 50, 52, 53, 55, 57, 59, 60, 62, 64, 65, 67, 69, 71, 72)


def _f(n: int) -> int:
    return int(round(n * 1e6 / FPS))


def _extract(syn: RsSynth, **kw):
    return rsplus.extract_frames(
        syn.frames(), syn.cfg.fps, syn.sample(12), log=lambda _m: None, frames_again=syn.frames, **kw
    )


def _by_note(chart, want):
    """``{(pitch, start_us): note}`` for each wanted note, matched on pitch and onset."""
    out = {}
    for w in want:
        cands = [n for n in chart.notes if n.pitch == w.pitch and abs(n.start_us - w.start_us) <= FRAME_US]
        assert len(cands) == 1, (w, chart.notes)
        out[(w.pitch, w.start_us)] = cands[0]
    return out


# --------------------------------------------------------------------------- #
# The classifier
# --------------------------------------------------------------------------- #
def _font_glyph(digit: int, h: int = 36, aspect: float = 0.55, thick: int = 9, font=cv2.FONT_HERSHEY_DUPLEX):
    big = np.zeros((90, 90), np.uint8)
    cv2.putText(big, str(digit), (14, 74), font, 2.4, 255, thick, cv2.LINE_AA)
    ys, xs = np.nonzero(big > 60)
    g = big[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1].astype(np.float32) / 255
    g = cv2.resize(g, (max(3, int(h * aspect)), h), interpolation=cv2.INTER_AREA)
    canvas = np.zeros((64, 64), np.float32)
    y0, x0 = (64 - g.shape[0]) // 2, (64 - g.shape[1]) // 2
    canvas[y0 : y0 + g.shape[0], x0 : x0 + g.shape[1]] = g
    return cv2.GaussianBlur(canvas, (0, 0), 1.0)


@pytest.mark.parametrize("digit,aspect", [(1, 0.4), (2, 0.52), (3, 0.5), (4, 0.67), (5, 0.6)])
def test_read_digit_reads_a_foreign_font(digit, aspect):
    got, score = rsplus_fingers.read_digit(_font_glyph(digit, aspect=aspect))
    assert got == digit, score


def test_read_digit_rejects_text_and_blobs():
    wide = np.zeros((64, 64), np.float32)
    cv2.putText(wide, "MISS", (2, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.6, 1.0, 2, cv2.LINE_AA)
    assert rsplus_fingers.read_digit(wide)[0] is None
    blob = np.zeros((64, 64), np.float32)
    cv2.circle(blob, (32, 32), 14, 1.0, -1)
    assert rsplus_fingers.read_digit(blob)[0] is None
    assert rsplus_fingers.read_digit(np.zeros((64, 64), np.float32))[0] is None


def test_scroll_model_interpolates_in_perspective():
    vy = -200.0
    # A true perspective highway: 1/(y - vy) grows linearly with the lag.
    rows = {d: vy + 1 / (1 / 580 + d * 2e-5) for d in (0.0, 5.0, 12.0)}
    model = rsplus_fingers.ScrollModel(vy=vy, points=sorted((d, y) for d, y in rows.items()))
    for d in (2.5, 8.0, 15.0):
        assert abs(model.row(d) - (vy + 1 / (1 / 580 + d * 2e-5))) < 1e-6


# --------------------------------------------------------------------------- #
# Reading fingers off a clip
# --------------------------------------------------------------------------- #
def test_each_digit_is_read_on_its_note():
    want = []
    for k, d in enumerate((1, 2, 3, 4, 5)):
        want.append(RsNote(WHITE[7 + k], _f(30 + 10 * k), _f(8), hue=25, finger=d))
        want.append(RsNote(WHITE[k], _f(30 + 10 * k), _f(8), hue=60, finger=6 - d, finger_hand="Left"))
    syn = RsSynth(want, cfg=RsConfig(duration_s=3.2))
    got = _by_note(_extract(syn), want)
    for w in want:
        n = got[(w.pitch, w.start_us)]
        assert n.finger == w.finger, (w, n)
        assert n.hand == (Hand.RIGHT if w.finger_hand == "Right" else Hand.LEFT), (w, n)


def test_no_digit_means_no_finger_and_the_chart_is_unchanged():
    notes = [RsNote(60, _f(30), _f(8), hue=25), RsNote(64, _f(40), _f(12), hue=130)]
    zones = [Zone(48, 79, 0, _f(80), "Right")]
    syn = RsSynth(notes, zones=zones, cfg=RsConfig(duration_s=2.5))
    with_fingers = _extract(syn)
    without = _extract(syn, fingers=False)
    assert all(n.finger is None for n in with_fingers.notes)
    assert with_fingers.to_json() == without.to_json()


def test_only_the_fingered_note_gets_a_finger():
    want = [RsNote(60, _f(30), _f(8), hue=25, finger=3), RsNote(67, _f(30), _f(8), hue=60)]
    got = _by_note(_extract(RsSynth(want, cfg=RsConfig(duration_s=2.0))), want)
    assert got[(60, _f(30))].finger == 3
    assert got[(67, _f(30))].finger is None


def test_miss_text_is_not_a_digit():
    want = [RsNote(64, _f(30), _f(30), hue=130, miss_from_us=_f(40), miss_to_us=_f(46))]
    chart = _extract(RsSynth(want, cfg=RsConfig(duration_s=2.6)))
    assert [(n.pitch, n.finger) for n in chart.notes] == [(64, None)]


def test_digit_seen_too_briefly_gives_none():
    # The digit is on screen for two frames only (FINGER_MIN_FRAMES is 3).
    want = [RsNote(60, _f(30), _f(8), hue=25, finger=4, finger_from_us=_f(15), finger_to_us=_f(17) - 1000)]
    got = _by_note(_extract(RsSynth(want, cfg=RsConfig(duration_s=2.0))), want)
    assert got[(60, _f(30))].finger is None


def test_digit_that_changes_halfway_gives_none():
    want = [RsNote(60, _f(30), _f(8), hue=25, finger=2, finger_after=5, finger_switch_us=_f(17))]
    got = _by_note(_extract(RsSynth(want, cfg=RsConfig(duration_s=2.0))), want)
    assert got[(60, _f(30))].finger is None


def test_faint_digit_gives_none():
    want = [RsNote(60, _f(30), _f(8), hue=25, finger=4, finger_faint=True)]
    got = _by_note(_extract(RsSynth(want, cfg=RsConfig(duration_s=2.0))), want)
    assert got[(60, _f(30))].finger is None


def test_digits_on_adjacent_lanes_go_to_their_own_notes():
    want = [
        RsNote(62, _f(30), _f(8), hue=25, finger=2),
        RsNote(64, _f(30), _f(8), hue=60, finger=4),
        RsNote(65, _f(30), _f(8), hue=130, finger=5),
    ]
    got = _by_note(_extract(RsSynth(want, cfg=RsConfig(duration_s=2.0))), want)
    assert [got[(w.pitch, w.start_us)].finger for w in want] == [2, 4, 5]


@pytest.mark.parametrize("digit", [1, 2, 3, 4, 5])
def test_black_key_lane_is_read_right_or_not_at_all(digit):
    want = [RsNote(66, _f(30), _f(8), hue=15, style=HOLLOW, finger=digit)]
    got = _by_note(_extract(RsSynth(want, cfg=RsConfig(duration_s=2.0))), want)
    assert got[(66, _f(30))].finger in (digit, None)


def test_a_bar_in_a_digit_like_colour_does_not_decide_the_hand():
    # The bar's hue is a few steps from the left hand's pink; the digit is cyan.
    want = [RsNote(67, _f(30), _f(8), hue=150, finger=5)]
    got = _by_note(_extract(RsSynth(want, cfg=RsConfig(duration_s=2.0))), want)
    n = got[(67, _f(30))]
    assert n.hand in (Hand.RIGHT, Hand.UNKNOWN)
    assert n.finger in (5, None)


# --------------------------------------------------------------------------- #
# Hands, timings and what comes after
# --------------------------------------------------------------------------- #
def test_digit_colour_overrides_the_floor_zone_and_timings_do_not_move():
    # The floor says right hand, the digit is pink: the digit wins.
    want = [RsNote(60, _f(30), _f(8), hue=25, finger=1, finger_hand="Left"), RsNote(69, _f(40), _f(9), hue=60)]
    zones = [Zone(48, 79, 0, _f(80), "Right")]
    syn = RsSynth(want, zones=zones, cfg=RsConfig(duration_s=2.4))
    with_fingers = _extract(syn)
    without = _extract(syn, fingers=False)
    assert [(n.pitch, n.start_us, n.dur_us) for n in with_fingers.notes] == [
        (n.pitch, n.start_us, n.dur_us) for n in without.notes
    ]
    hands = {n.pitch: n.hand for n in with_fingers.notes}
    assert hands == {60: Hand.LEFT, 69: Hand.RIGHT}
    assert {n.pitch: n.hand for n in without.notes} == {60: Hand.RIGHT, 69: Hand.RIGHT}


def test_one_shot_stream_without_rereading_skips_fingers():
    want = [RsNote(60, _f(30), _f(8), hue=25, finger=3)]
    syn = RsSynth(want, cfg=RsConfig(duration_s=2.0))
    msgs = []
    chart = rsplus.extract_frames(syn.frames(), FPS, syn.sample(12), log=msgs.append)
    assert [n.finger for n in chart.notes] == [None]
    assert any("skipping finger numbers" in m for m in msgs)


def test_finger_survives_anchoring():
    want = [RsNote(60, _f(30), _f(8), hue=25, finger=3)]
    chart = _extract(RsSynth(want, cfg=RsConfig(duration_s=2.0)))
    (note,) = chart.notes
    moved, stats = anchor_notes(chart.notes, [Attack(note.start_us + 20_000, 60, 1.0)])
    assert stats["anchored"] == 1
    assert [(n.pitch, n.finger) for n in moved] == [(60, 3)]


def test_cli_no_fingers_flag_and_env(tmp_path):
    want = [RsNote(60, _f(30), _f(8), hue=25, finger=2)]
    syn = RsSynth(want, cfg=RsConfig(duration_s=2.0))
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    for i, fr in enumerate(syn.frames()):
        cv2.imwrite(str(frames_dir / f"frame_{i:05d}.png"), fr)

    def run(*extra, env=None):
        out = tmp_path / "chart.json"
        res = subprocess.run(
            [sys.executable, os.path.join(ROOT, "extract.py"), "--in", str(frames_dir),
             "--fps", str(FPS), "--layout", "rsplus", "--out", str(out), *extra],
            capture_output=True, text=True, cwd=ROOT, env={**os.environ, **(env or {})},
        )
        assert res.returncode == 0, res.stderr
        return [n.get("finger") for n in json.loads(out.read_text())["notes"]]

    assert run() == [2]
    assert run("--no-fingers") == [None]
    assert run(env={"ROCKCRAFT_NO_FINGERS": "1"}) == [None]
