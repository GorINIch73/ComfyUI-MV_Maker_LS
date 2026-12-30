#!/usr/bin/env python3
"""Cut the final music video out of the rendered clip takes.

The clip board and the per-take records decide what goes where: a take is only used when
the geometry it was rendered with still matches the plan, and the soundtrack always comes
from the master song at t=0, so the assembled cut cannot drift no matter how many seams
were re-rolled. Every part is trimmed by frame number inside its own MP4, which handles
takes that still carry their anchors as well as takes the graph already cut.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK))

import core  # noqa: E402  (pack root goes on sys.path above)
import seams  # noqa: E402


def read_board(value: str) -> str:
    path = Path(value)
    text = path.read_text(encoding="utf-8") if path.is_file() else value
    try:
        json.loads(text)
    except json.JSONDecodeError as error:
        raise SystemExit(f"--board is not valid JSON: {error}")
    return text


def block_groups(parts: list[dict]):
    """Parts per block, rebased to the block's own start so a block can be cut alone."""
    blocks: dict[int, list[dict]] = {}
    for part in parts:
        blocks.setdefault(int(part["block"]), []).append(part)
    for block, group in sorted(blocks.items()):
        offset = group[0]["start_frame"]
        rebased = [dict(part, start_frame=part["start_frame"] - offset) for part in group]
        yield block, rebased, offset / seams.FPS, sum(part["frames"] for part in group) / seams.FPS


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", required=True, help="project name as set in the Clip Director")
    parser.add_argument("--board", required=True, help="the board JSON itself, or a path to a file holding it")
    parser.add_argument("--song", required=True, help="master song, used as the soundtrack of the cut")
    parser.add_argument("--song-seconds", type=float, help="song length; measured with ffprobe when omitted")
    parser.add_argument("--output-dir", default="output", help="ComfyUI output directory (default ./output)")
    parser.add_argument("--output-root", default=seams.OUTPUT_ROOT)
    parser.add_argument("--out", help="default: <project>/assembled/final.mp4")
    parser.add_argument("--width", type=int, default=0, help="canvas width, for the take fingerprint check")
    parser.add_argument("--height", type=int, default=0, help="canvas height, for the take fingerprint check")
    parser.add_argument("--crf", type=int, default=12)
    parser.add_argument("--preset", default="medium")
    parser.add_argument("--blocks", action="store_true", help="also write one MP4 per block")
    parser.add_argument("--dry-run", action="store_true", help="print the ffmpeg command and cut nothing")
    args = parser.parse_args(argv)

    board = read_board(args.board)
    song = Path(args.song)
    if not song.is_file():
        raise SystemExit(f"master song not found: {song}")
    dirs = seams.project_dirs(args.output_dir, args.project, args.output_root)
    records = seams.read_takes(dirs["takes"])
    if not records:
        raise SystemExit(f"no take records in {dirs['takes']}: render the clips first, "
                         "and keep the Chain lane's Save Clip Latent node connected")

    duration = args.song_seconds if args.song_seconds else (
        seams.probe_song_seconds(song) if shutil.which("ffprobe") else None)
    if not duration:
        raise SystemExit("song length unknown: pass --song-seconds or install ffprobe")

    board_json = json.loads(board)
    links = seams.board_attachments(board_json)
    pins = board_json.get("pins", {}) or {}
    ready = seams.board_ready(links, records, dirs["clips"])
    # Every finished file's real contribution to the cut: the parts are placed on the song at
    # the frames the footage actually carries, the same numbers the Director plans with.
    contributions = seams.measured_contributions(dirs["clips"], records, links, ready, pins=pins)
    starts = seams.recorded_placements(records, ready, pins, links)
    exact_takes = seams.exact_takes(records, ready, pins=pins, links=links)

    def plan_pass(dropped: set[int], speculative: bool) -> dict:
        return core.block_plan(board, float(duration), allow_chain=True, ready=ready,
                               no_tail=dropped, stop_at_board_end=speculative,
                               measured=contributions, starts=starts,
                               exact_takes=exact_takes)[1]

    # The same fixed point the Director plans with: an `auto` tail that leaves a successor off
    # its take, or the cut short of the song, is dropped instead of cutting the master song
    # against timings no take was rendered at.
    dropped = set()
    while True:
        plan = plan_pass(dropped, True)
        statuses = seams.build_statuses(plan, records, args.width, args.height,
                                        pins, links, dirs["clips"])
        demoted = seams.auto_tails_to_drop(plan, statuses, float(duration) * seams.FPS) - dropped
        if not demoted:
            break
        dropped |= demoted
    plan = plan_pass(dropped, False)
    statuses = seams.build_statuses(plan, records, args.width, args.height,
                                    pins, links, dirs["clips"])
    try:
        seams.require_valid_anchors(plan, statuses)
        parts = seams.assembly_plan(plan, statuses, int(round(float(duration) * seams.FPS)))
    except ValueError as error:
        raise SystemExit(str(error))

    for part in parts:
        part["mp4"] = seams.resolve_clip_mp4(dirs["clips"], part["clip"], part["take"],
                                             part["mp4"], part.get("version", 0))
        if not Path(part["mp4"]).is_file():
            raise SystemExit(f"clip {part['clip']} take {part['take']} has no MP4 in {dirs['clips']}")

    measured = {part["clip"]: seams.probe_frames(Path(part["mp4"]), seams.FPS) for part in parts}
    if args.dry_run:
        measured = {clip: frames for clip, frames in measured.items() if frames is not None}
        for part in parts:
            if int(part["clip"]) not in measured:
                part["window"] = (int(part["drop_head"]), int(part["drop_head"]) + int(part["frames"]))
    problems = seams.verify_parts(parts, measured)
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1

    total = sum(part["frames"] for part in parts)
    out_path = Path(args.out) if args.out else dirs["assembled"] / "final.mp4"
    manifest = {"fps": seams.FPS, "song": str(song), "parts": parts}
    commands = [seams.ffmpeg_command(manifest, out_path, crf=args.crf, preset=args.preset)]
    block_paths = []
    if args.blocks:
        for block, group, start, length in block_groups(parts):
            block_path = dirs["assembled"] / f"block_{block:04d}.mp4"
            block_paths.append(block_path)
            commands.append(seams.ffmpeg_command({"fps": seams.FPS, "song": str(song), "parts": group},
                                                 block_path, crf=args.crf, preset=args.preset,
                                                 song_start=start, song_limit=length))

    print(f"{len(parts)} parts, {total} frames = {total / seams.FPS:.3f}s of cut "
          f"under {float(duration):.3f}s of song")
    for part in parts:
        start, end = part["window"]
        print(f"  clip {part['clip']:>4} take {part['take']:>3} block {part['block']} "
              f"source frames {start}..{end} -> {part['frames']} frames at cut frame {part['start_frame']}")
    # Where a take carries a different number of frames than the run was generated for, say so
    # with the number the board has to hold for the next render to line up with this one.
    for part in parts:
        clip = int(part["clip"])
        step = plan[clip]
        asked = step["frames"] - step["context"] - step["tail"]
        got = measured.get(clip, 0)
        if got and got != asked:
            print(f"note: clip {clip} carries {got}f where {asked}f were planned; its interval is "
                  f"now {step['seconds']:.6f}s at cut frame {step['out_start']} "
                  f"({step['out_start'] / seams.FPS:.3f}s)")
    if args.dry_run:
        for command in commands:
            print(" ".join(command))
        return 0

    if shutil.which("ffmpeg") is None:
        raise SystemExit("ffmpeg not found: install it or use --dry-run")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for command in commands:
        subprocess.run(command, check=True)
    path = seams.write_manifest(dirs["project"] / "assembly_manifest.json", seams.safe_name(args.project),
                                parts, str(song), seams.FPS)
    print(f"wrote {out_path}" + (f" and {', '.join(str(p) for p in block_paths)}" if block_paths else ""))
    print(f"manifest: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
