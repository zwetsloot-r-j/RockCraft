# M27-E — Rocksmith+ import: read the finger numbers off the video

> Milestone: M27 — Finger numbers · Issue: #374 · Suggested tier: opus
> Branch: `claude/m27-finger-rsplus` · Depends on: M27-D (#373)
> Labels: `needs-review` — and the first step needs a real capture, which never
> leaves the author's machine.

## Goal

Rocksmith+ piano captures draw a finger number on notes. When the Rocksmith+
extractor can read that number **clearly**, the imported note carries it;
when it cannot, the note gets none. A wrong number is worse than a missing
one, so the bar for "clearly" is high.

**Scope change after E0 (agreed with the author, 2026-12-01):** the digit's
colour says which hand plays the note, more reliably than the floor-zone tint
the extractor used before, so the hand of a note whose digit is read now comes
from that colour. Read-only notes still fall back to the floor tint.

## Context

- Extractor: `tools/synthesia-extract/synthesia_extract/rsplus.py` (M6-G), then
  audio anchoring in `rsplus_audio.py` (M6-H). M6-H listed finger numbers as a
  possible follow-up; this is it.
- Today the extractor only knows the white overlay text as an **occlusion**:
  `_lane_state` marks a lane `WEAK` when unsaturated bright pixels
  (`_TEXT_S_MAX`, `_TEXT_V_MIN`) cover it near the hit line, so a "MISS" label
  cannot split a note. Nothing tells digits from "MISS".
- `extract_frames` keeps only a 1-px band per frame (`sample_band`, three rows
  just above `hit_top`). Reading a digit needs a taller patch.
- Dependencies are `numpy` and `opencv-python-headless` only. There is no OCR
  library, and none is to be added.
- M27-D added `ExtractedNote.finger` and carries it through `_moved` and the
  Rust writer.
- Tests are synthetic only: `rsplus_synth.py` renders fabricated frames
  (`cv2.putText` is already used for key labels).

## What to do

### E0 — look first (local, not committed)

How the game draws the number is not written down anywhere in this repo. Before
coding, inspect a real capture and record, in the "Known limitations / observed
layout" section of this spec (words and measurements only — no frames):

- where the digit sits (on the note bar, on the hit line, beside the key?),
  and whether it scrolls with the note or stays put;
- when it appears and for how long, relative to the note's onset;
- its size relative to the lane width, its colour, and whether it is tinted;
- whether every note gets one or only some (e.g. only the first of a run);
- how it interacts with the "MISS" label.

If the numbers turn out not to be readable at capture resolution, stop: write
that finding into this spec, comment on the issue, and close it without code.

### E1 — capture the digit patches (`rsplus_fingers.py`)

_Revised after E0: the digit is not overlay text at the hit line but rides
above each note's head, so it is read while the note is still on its way._

- **Scroll model.** During the first pass, also keep one-pixel bands at six
  rows ½ to 3 lane widths above the hit line. Each row's lag behind the one
  below it (cross-correlated onset trains; a few frames, well under the
  spacing of repeated notes) adds up to "how many frames before the hit line
  is a head at row y"; positions in between interpolate in `1 / (y − vy)`.
- **Second pass.** Once the notes are known, stream the frames again and, for
  each note and each frame while its head is 0.4–3 lane widths above the hit
  line, resample the patch just above the head (scaled to the local lane
  width, upsampled ×4). Turn it into soft cyan and pink colour maps; a colour
  counts only when its ink is a centred, digit-sized glyph (not a bar in a
  digit-like hue, not the highway edge, not the neighbouring lane's digit).
  Align each frame's glyph on its centroid and accumulate. Memory: one small
  map per note and frame read.
- Do not change how notes or `WEAK`/`STRONG` states are detected.

### E2 — classify

- A pure function `read_digit(glyph) -> tuple[int | None, float]` returning a
  finger 1–5 (or `None`) and a score, using OpenCV only, applied to the
  note's **averaged** glyph (one frame is too small to read).
- Templates are drawn in code from **hand-written stroke paths** in the game's
  narrow style, over a range of sizes, widths and stroke weights: E0 showed
  OpenCV's built-in fonts are too wide to match. **No image files, and nothing
  derived from a real frame, is committed.**
- The best match must pass shape checks (width/height per digit; the width of
  the glyph's foot separates `1` from `3`; digits are strokes, not blobs) and
  beat the runner-up by `FINGER_MIN_MARGIN`. "MISS" and any other non-digit
  text classify as `None`.

### E3 — assign to notes

- Assign a finger only when **all** hold; otherwise `None`:
  - at least `FINGER_MIN_FRAMES` (3) frames showed a digit-coloured glyph, and
    `HAND_MIN_AGREE` (0.9) of them agree on the colour;
  - the averaged glyph reads as a digit (score ≥ `FINGER_MIN_SCORE`, margin
    ≥ `FINGER_MIN_MARGIN`, shape checks);
  - the first and second halves of the frames, averaged separately, read the
    same digit (this replaces per-frame voting).
- The hand comes from the colour when the first condition holds, else from
  the floor tint as before.
- `extract_frames` sets `ExtractedNote.finger` (and `hand`) after
  `series_to_notes`; the M6-H anchoring keeps it.
  A fragment that anchoring drops takes its finger with it; do not move a
  finger to a neighbouring note.
- CLI flag `--no-fingers` on `extract.py` (and env `ROCKCRAFT_NO_FINGERS=1`,
  following `ROCKCRAFT_LINEAR_KEYBOARD`) skips E1–E3 entirely, giving today's
  notes and hands unchanged. The default is to read them. A one-shot frame
  stream that cannot be re-read skips them too (with a log line).
- Bump `RSPLUS_EXTRACTOR_VERSION`.

### E4 — synthetic renderer (`rsplus_synth.py`)

`RsNote` gains an optional `finger` (plus its hand colour, a visibility
window, a mid-way change and a faint variant); the renderer draws the digit
the way E0 describes (above the head, scrolling, ~⅓ lane tall, cyan/pink).
It uses OpenCV's Hershey font squeezed to the game's proportions — **not**
the classifier's stroke templates — so the test is not a tautology.

## Tests (synthetic only)

- Each digit 1–5 rendered on a note is read back on that note.
- A note with no digit gets `None`; with no digits anywhere, the chart equals
  the `--no-fingers` chart.
- "MISS" over a note gives `None`, and the existing
  `test_miss_text_does_not_split_a_note` still passes.
- A digit visible for fewer than `FINGER_MIN_FRAMES` frames gives `None`.
- A digit that changes halfway (frames disagree) gives `None`.
- A blurred / low-contrast digit below the score threshold gives `None`.
- Digits on adjacent lanes at the same time are assigned to the right notes.
- Black-key (narrow) lane: read correctly or `None`, never a wrong digit.
- Note timings are identical with and without finger reading; with no digits
  the whole chart is identical; a digit's colour overrides a contrary floor
  tint.
- A bar whose hue is close to a digit colour does not decide the hand.
- The finger survives `rsplus_audio.anchor_notes`.

## Scope boundaries (do NOT)

- Do not commit any real capture, frame, crop, template taken from a frame,
  extracted chart or audio.
- No new Python dependencies (no pytesseract/easyocr/torch).
- Do not change note or timing detection, or the Synthesia path. (Hand
  detection changes only as described above.)
- Do not change the `ExtractedChart` schema beyond what M27-D added.
- No finger reading for Synthesia-style videos.
- Never guess: below the thresholds the answer is `None`.

## Known limitations / observed layout

Observed on two real captures (960×564, 30 fps; never committed), E0:

- **Where:** every note carries one digit, drawn just above its **head** (the
  onset end of the bar). On a held note it sits over the start of the tail.
  It scrolls with the note; nothing is drawn at the hit line itself.
- **When:** from the moment the note appears far up the highway until its head
  reaches the hit line, so ~30 frames are usable per note. After the hit line
  it is gone; the "MISS" text is a separate, white label and does not mix
  with it.
- **Size:** about ⅓ of the local lane width tall (≈ 9 px near the hit line),
  narrower than tall (width/height ≈ 0.4 for 1, 0.5 for 2/3, 0.6 for 5, 0.67
  for 4). Its centre sits 0.06 lane widths left to 0.18 right of the lane
  centre. A narrow sans font; OpenCV's built-in fonts do not match it.
- **Colour:** by **hand**: saturated cyan (OpenCV hue 75–92) for the right
  hand, pink (148–168) for the left. Bars are coloured by pitch class and
  stay off those hues, except that some keys' bars come within a few hues of
  the pink (e.g. B ≈ 150 in one capture), which the reader must not mistake for
  a digit.
- **Readability:** a single frame's glyph is too small to read reliably;
  the average of a note's frames is clear.

Results with the implementation (local runs, not committed):

- Capture A (1751-note chart, labelled by hand from glyph clusters for
  evaluation only): of the extractor's 853 notes, 830 matched a labelled note;
  675 got a finger, **all correct**; 155 got none. Hands from the colour: 830
  agree, 0 disagree.
- Capture B (unseen while tuning): 486 of 763 notes fingered. Spot-checks of
  20 random fingered notes against the video: the first sample had **one wrong
  finger** (19/20, the phantom note below); after that fix, two further
  samples of 20 were **20/20** each, the last one on the final code.
- Fixed on the way: a phantom note (no gem on its lane: the hit-line reader's
  known "MISS" artefact) took its neighbour's digit — now a frame only counts
  when the glyph is centred on the note's lane.
- Limits: a note with no gem of its own gets no finger (correct); the
  hit-line reader still merges repeated notes on one key, and a merged note
  carries only its first gem's finger.

## Acceptance

- [x] E0 findings written into this spec
- [ ] `pytest` green in `tools/synthesia-extract`
- [ ] `scripts/check-no-media.sh` passes
- [ ] Run locally on a real capture (not committed): spot-check 20 fingered
      notes — report how many were read, and that none was read wrong
- [ ] `cargo fmt` / `clippy` / `test` gate green (no Rust change expected)
- [ ] PR opened against `main` from the branch above, `Closes #374`; **not**
      self-merged (`needs-review`)
