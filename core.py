"""Generation timing and clip-board helpers; no assembly dependency."""
from __future__ import annotations
import json
import math

MAX_THEME_BANKS = 32
MAX_THEME_REFS = 9

def h3_frame_length(seconds: float, fps: float = 24.0) -> int:
    """Snap a requested duration to the nearest exact H3 17k+5 frame run."""
    target = max(5.0, float(seconds) * float(fps))
    lower_step = max(0, math.floor((target - 5.0) / 17.0))
    lower = 5 + lower_step * 17
    upper = lower + 17
    # Prefer the shorter run for an exact midpoint so a requested duration is
    # never expanded arbitrarily when both legal H3 runs are equally close.
    return lower if target - lower <= upper - target else upper


def resolve_director_board(board_text: str, selected_clip: int) -> dict:
    """Resolve one clip from the visual director's persisted board state."""
    try:
        board = json.loads(board_text or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"director board data is invalid: {exc}") from exc
    if not isinstance(board, dict):
        raise ValueError("director board data must be an object")

    defaults = board.get("default", {}) or {}
    clips = board.get("clips", {}) or {}
    if not isinstance(defaults, dict):
        raise ValueError("director board default must be an object")
    if not isinstance(clips, dict):
        raise ValueError("director board clips must be an object")

    selected = max(1, int(selected_clip))
    entry = dict(defaults)
    clip_entry = clips.get(str(selected), {}) or {}
    if not isinstance(clip_entry, dict):
        raise ValueError(f"director board clip {selected} must be an object")
    entry.update(clip_entry)

    theme = int(entry.get("theme", 1))
    if not 1 <= theme <= MAX_THEME_BANKS:
        raise ValueError(f"director board clip {selected} has invalid theme {theme}")
    return {
        "theme": theme,
        "prompt": str(entry.get("prompt", "")),
        "seed": max(0, int(entry.get("seed", 0))),
        "take": max(1, int(entry.get("take", 1))),
    }


def simple_clip_frames(seconds: float) -> int:
    seconds = float(seconds)
    if not math.isfinite(seconds) or not 0.25 <= seconds <= 10:
        raise ValueError("each clip duration must be between 0.25 and 10 seconds")
    # The nearest run to 10 seconds is 243 frames (>10s). Use the last legal
    # run within the user's independent-generation memory limit instead.
    return min(h3_frame_length(seconds), 226)


# H3 accepts a preserved visual run only on its own frame grid, 5 + 17k frames.
# A run on that grid keeps a copied latent tail phase-aligned with the target
# latent, which is what makes an internal seam invisible. 39 and 90 additionally
# land on the 40 Hz audio-latent tick grid, so they are the AV-aligned choices;
# 39 is the cheap default.
CONTEXT_RUNS = (5, 22, 39, 56, 73, 90, 107, 124, 141, 158, 175, 192, 209, 226)
MIN_ANCHOR_FRAMES = 5
MIN_NEW_FRAMES = 17      # every clip must still generate at least one H3 period
DEFAULT_HEAD_FRAMES = 39
# A tail anchor is sliced out of the successor's latent, and the predecessor's latent
# has to be cut at the join before the head anchor copies from it. Both cuts land on
# latent step boundaries only when the tail is a whole number of the 5-step cycles,
# i.e. a multiple of 17 frames: then `frames - tail` stays on the 5 + 17k grid.
TAIL_CYCLE = 17
DEFAULT_TAIL_FRAMES = 34
# link: cut = hard montage seam before this clip; chain = continue from the
# previous clip; auto = continue only when the previous clip has a ready take.
# next: off = never pin the following clip; auto = pin it when ready;
# on = require it, so a re-rolled clip is clamped to its rendered successor.
# Both default to `auto`: the board chains whatever is already rendered on either side,
# and a clip that must stay a hard cut is set to `cut` / `off` by hand.
LINK_MODES = ("cut", "chain", "auto")
NEXT_MODES = ("off", "auto", "on")
DEFAULT_LINK = "auto"
DEFAULT_NEXT = "auto"
BOARD_VERSION = 3


def snap_run(requested, cap: int) -> int:
    """Largest legal H3 anchor run that fits `cap` frames."""
    requested = int(requested)
    if requested <= 0:
        return 0
    legal = [run for run in CONTEXT_RUNS if run <= min(requested, int(cap))]
    return legal[-1] if legal else 0


def snap_context(requested, frames: int) -> int:
    """Snap one anchor for a clip of `frames` frames, leaving new material to generate."""
    return snap_run(requested, int(frames) - MIN_ANCHOR_FRAMES - MIN_NEW_FRAMES)


def snap_tail(requested, cap: int) -> int:
    """Nearest tail of whole latent cycles (multiples of 17 frames) that fits `cap`."""
    want, cap = int(requested or 0), int(cap)
    if want <= 0 or cap < TAIL_CYCLE:
        return 0
    lower = (min(want, cap) // TAIL_CYCLE) * TAIL_CYCLE
    upper = lower + TAIL_CYCLE
    return upper if upper <= cap and upper - want < want - lower else lower


def _mode(value, allowed: tuple, clip: int, field: str) -> str:
    mode = str(value).strip().lower()
    if mode not in allowed:
        raise ValueError(f"clip {clip} {field} must be one of {' or '.join(allowed)}")
    return mode


def block_plan(board_data: str, song_duration: float, allow_chain: bool = False,
               ready=(), head_default: int = DEFAULT_HEAD_FRAMES,
               tail_default: int = DEFAULT_TAIL_FRAMES) -> tuple[str, dict[int, dict]]:
    """Frame plan for the clip board: durations, song offsets, blocks and seams.

    Each clip carries two anchors: `context` head frames copied from the previous
    clip's tail and `tail` frames pinned from the next clip's head. Anchors are
    conditioned but never denoised, and are cut back out at assembly, so a clip
    contributes `frames - context - tail` new frames to the cut while its
    master-song slice still covers the whole `frames` span. Pinning both sides is
    what lets one clip be re-rolled between neighbours that are already rendered.

    `ready` is the set of clip numbers that have a rendered take at all; only a
    caller that can see the output folder knows that. A `chain` or `on` request
    without a ready neighbour is an error, while `auto` degrades that clip to a
    hard cut, so a board with holes still plans and renders. Whether a ready take still matches
    this geometry is a separate check the caller runs after planning, since its answer feeds
    back into the geometry itself. `auto` never demands an anchor, so the generation-only lane
    keeps the upstream timing — contiguous intervals, no overlap — and only an explicit
    `chain` / `on` asks for the Chain lane.
    """
    board = json.loads(board_data or "{}")
    if not isinstance(board, dict):
        raise ValueError("director board data must be an object")
    clips = board.get("clips", {}) or {}
    defaults = board.get("default", {}) or {}
    ready = {int(item) for item in ready}
    plan = {}
    out_start = 0
    block = 1
    for index in range(1, 10000):
        entry = clips.get(str(index), {})
        if "seconds" not in entry:
            raise ValueError(f"set the duration for clip {index} in the Clip Director before queueing")
        merged = {**defaults, **entry}
        frames = simple_clip_frames(entry["seconds"])
        link = _mode(merged.get("link", DEFAULT_LINK), LINK_MODES, index, "link")
        next_mode = _mode(merged.get("next", DEFAULT_NEXT), NEXT_MODES, index, "next")
        if not allow_chain:
            if link == "chain" or next_mode == "on":
                raise ValueError(
                    f"clip {index} asks for a seam anchor; the Chain workflow lane is required to feed it")
            link, next_mode = "cut", "off"

        head = 0
        if link in ("chain", "auto") and index > 1:
            if index - 1 in ready:
                head = snap_run(merged.get("context", head_default),
                                frames - MIN_ANCHOR_FRAMES - MIN_NEW_FRAMES)
                if head < MIN_ANCHOR_FRAMES:
                    raise ValueError(
                        f"clip {index} is chained but {frames} frames leave no room for a legal context run")
            elif link == "chain":
                raise ValueError(f"clip {index} chains clip {index - 1}, which has no ready take")
        elif link == "chain" and index == 1:
            raise ValueError("clip 1 cannot chain: a chained clip continues the previous clip of its block")

        tail = 0
        if next_mode != "off":
            if index + 1 in ready:
                tail = snap_tail(merged.get("tail", tail_default),
                                 frames - head - MIN_NEW_FRAMES)
            elif next_mode == "on":
                raise ValueError(f"clip {index} pins clip {index + 1}, which has no ready take")

        if head == 0 and index > 1:
            block += 1
        advance = frames - head - tail
        start_frame = out_start - head
        plan[index] = {
            "frames": frames,
            "context": head,
            "tail": tail,
            "trim": head + tail,
            "advance": advance,
            "start_frame": start_frame,
            "start_seconds": start_frame / 24.0,
            "out_start_frame": out_start,
            "out_start_seconds": out_start / 24.0,
            "seconds": frames / 24.0,
            "link": link,
            "next": next_mode,
            "block": block,
        }
        entry.update({"seconds": frames / 24.0, "link": link, "next": next_mode,
                      "context": head, "tail": tail, "block": block})
        if start_frame + frames >= song_duration * 24:
            break
        out_start += advance
    else:
        raise ValueError("the clip plan needs more than 9999 clips")
    board["version"] = BOARD_VERSION
    board.setdefault("clips", clips)
    return json.dumps(board), plan


def explicit_board_timing(board_data: str, song_duration: float) -> tuple[str, dict[int, int]]:
    normalized, plan = block_plan(board_data, song_duration)
    return normalized, {index: step["frames"] for index, step in plan.items()}
