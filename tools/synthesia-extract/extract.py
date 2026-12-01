#!/usr/bin/env python3
"""Visual note extractor — CLI (RockCraft M6-C, M6-G).

Turns a local piano-chart video into the M6-A ``ExtractedChart`` JSON.  Two
layouts are understood: a Synthesia-style falling roll (M6-C) and the
Rocksmith+ perspective piano highway (M6-G, ``synthesia_extract.rsplus``).
``--layout auto`` (the default) recognises a Rocksmith+ video by its cyan hit
line and converging highway edges; anything else takes the Synthesia path.
No downloading, no network — a local file path in, JSON out.

Usage:
    python extract.py --in <video|frames_dir> --out <chart.json> [--debug]
                      [--fps F] [--anchor-c4-x X] [--scroll PX_PER_S]
                      [--layout auto|synthesia|rsplus] [--octave-shift N] [--no-fingers]
                      [--audio-fusion --audio <track.wav>]

When ``--in`` is a directory of numbered frames, ``--fps`` is required.
``--debug`` writes annotated frames under ``./debug-out/`` (gitignored).

``--audio-fusion`` runs the optional M6-F pass: when ``--audio`` points at a
clean-piano WAV, it fills in velocity and tightens onsets; on a full mix it
safely no-ops, leaving the visual notes untouched (see ``synthesia_extract.audio``).
On a Rocksmith+ video the audio is the game playing the chart, so the pass
instead anchors every note to its attack in the audio (M6-H,
``synthesia_extract.rsplus_audio``).
"""

from __future__ import annotations

import argparse
import os
import sys

from synthesia_extract.audio import fuse_chart
from synthesia_extract.io import is_frame_dir, load_frames, read_wav
from synthesia_extract import rsplus
from synthesia_extract.rsplus_audio import fuse_rsplus_chart
from synthesia_extract.pipeline import extract_chart, extract_chart_streaming

DEBUG_DIR = "debug-out"  # gitignored; see .gitignore


def _limit_memory() -> None:
    """Cap this process's address space below what the system can spare.

    A runaway allocation then raises ``MemoryError`` (a clean traceback and a
    non-zero exit the import pipeline reports as ``SidecarFailed``) instead of
    invoking the kernel OOM killer — which on WSL can take the whole VM down
    with it.  Best-effort: silently does nothing where unsupported.
    """
    try:
        import resource

        available_kb = None
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    available_kb = int(line.split()[1])
                    break
        if available_kb is None:
            return
        # Leave headroom for the rest of the system; never go below 2 GiB
        # (the loader's own decimation budget; see io.load_frames).
        cap = max(2 * 1024**3, available_kb * 1024 - 1200 * 2**20)
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    except (ImportError, OSError, ValueError):
        return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--in", dest="inp", required=True, help="video file or frames directory")
    parser.add_argument("--out", dest="out", default="-", help="output JSON path ('-' = stdout)")
    parser.add_argument("--fps", type=float, default=None, help="fps (required for a frames dir)")
    parser.add_argument("--title", default=None, help="optional source title")
    parser.add_argument(
        "--anchor-c4-x", type=int, default=None,
        help="x pixel of middle C (overrides the heuristic octave anchor)",
    )
    parser.add_argument(
        "--scroll", type=float, default=None,
        help="scroll speed px/s (overrides estimation)",
    )
    parser.add_argument("--debug", action="store_true", help=f"write annotated frames to ./{DEBUG_DIR}/")
    parser.add_argument(
        "--no-stream", dest="no_stream", action="store_true",
        help="force the in-memory (decimating) loader instead of the default "
        "full-fps streaming extractor (video inputs only)",
    )
    parser.add_argument(
        "--stream-frames", dest="stream_frames", type=int, default=9000,
        help="max frames the streaming extractor processes (time budget); higher "
        "recovers more fast notes but is slower (default 9000)",
    )
    parser.add_argument(
        "--audio-fusion", dest="audio_fusion", action="store_true",
        help="run the optional M6-F audio pass (velocity + onset refinement)",
    )
    parser.add_argument(
        "--audio", dest="audio", default=None,
        help="clean-piano WAV track for --audio-fusion (16-bit PCM)",
    )
    parser.add_argument(
        "--linear-keyboard", dest="linear_keyboard",
        action="store_true",
        default=os.environ.get("ROCKCRAFT_LINEAR_KEYBOARD", "") not in ("", "0"),
        help="bypass keyboard detection and use a deterministic even 88-key "
        "full-width ruler (for stylized/animated charts whose backdrop defeats "
        "the white/black-key calibration); also via ROCKCRAFT_LINEAR_KEYBOARD=1",
    )
    parser.add_argument(
        "--layout", choices=("auto", "synthesia", "rsplus"), default="auto",
        help="chart layout: a Synthesia falling roll, a Rocksmith+ piano "
        "highway, or auto-detect (default)",
    )
    parser.add_argument(
        "--no-fingers", dest="fingers", action="store_false",
        default=rsplus.fingers_enabled_by_env(),
        help="Rocksmith+ only: do not read the finger numbers drawn on the notes "
        "(nor the hand from their colour); also via ROCKCRAFT_NO_FINGERS=1",
    )
    parser.add_argument(
        "--octave-shift", dest="octave_shift", type=int, default=0,
        help="Rocksmith+ only: shift every pitch by N octaves, for a video whose "
        "middle-C label is out of view and the octave guess is wrong",
    )
    args = parser.parse_args(argv)

    _limit_memory()

    try:
        layout = args.layout
        if layout == "auto":
            if is_frame_dir(args.inp):
                probe, _ = load_frames(args.inp, fps_override=args.fps)
                layout = "rsplus" if rsplus.is_rsplus(probe[:: max(1, len(probe) // 8)]) else "synthesia"
            else:
                layout = "rsplus" if rsplus.detect_video(args.inp, args.fps) else "synthesia"
            print(f"layout: {layout} (auto-detected)", file=sys.stderr)
    except (FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    # Default to the streaming extractor for video files (full fps, bounded RAM);
    # a frames directory or --no-stream uses the in-memory decimating path.
    use_stream = not is_frame_dir(args.inp) and not args.no_stream

    try:
        if layout == "rsplus":
            if is_frame_dir(args.inp):
                frames, fps = load_frames(args.inp, fps_override=args.fps)
                calib = frames[:: max(1, len(frames) // 40)]
                chart = rsplus.extract_frames(
                    frames, fps, calib, title=args.title, octave_shift=args.octave_shift,
                    fingers=args.fingers,
                )
            else:
                chart = rsplus.extract_video(
                    args.inp,
                    fps_override=args.fps,
                    title=args.title,
                    octave_shift=args.octave_shift,
                    fingers=args.fingers,
                )
        elif use_stream:
            chart = extract_chart_streaming(
                args.inp,
                fps_override=args.fps,
                title=args.title,
                anchor_c4_x=args.anchor_c4_x,
                scroll_override=args.scroll,
                debug_dir=DEBUG_DIR if args.debug else None,
                max_dense_frames=args.stream_frames,
                force_linear_kb=args.linear_keyboard,
            )
        else:
            frames, fps = load_frames(args.inp, fps_override=args.fps)
            chart = extract_chart(
                frames,
                fps,
                title=args.title,
                anchor_c4_x=args.anchor_c4_x,
                scroll_override=args.scroll,
                debug_dir=DEBUG_DIR if args.debug else None,
                force_linear_kb=args.linear_keyboard,
            )
    except (FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except MemoryError:
        print(
            "error: out of memory during extraction — close other applications "
            "or lower the source resolution",
            file=sys.stderr,
        )
        return 3

    if args.audio_fusion:
        if not args.audio:
            print(
                "error: --audio-fusion requires --audio <track.wav>",
                file=sys.stderr,
            )
            return 2
        try:
            samples, sample_rate = read_wav(args.audio)
        except (FileNotFoundError, ValueError, OSError) as e:
            print(f"error: could not read audio: {e}", file=sys.stderr)
            return 2
        fuse = fuse_rsplus_chart if layout == "rsplus" else fuse_chart
        chart = fuse(chart, samples, sample_rate)
        print(f"audio-fusion: {chart.source.audio_fusion}", file=sys.stderr)

    json_str = chart.to_json(indent=2)
    if args.out == "-":
        print(json_str)
    else:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(json_str)
        print(
            f"wrote {len(chart.notes)} notes -> {args.out}"
            f" (scroll={chart.source.scroll_px_per_s} px/s, fps={chart.source.fps})",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
