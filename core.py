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


def h3_frame_length_ceil(seconds: float, fps: float = 24.0) -> int:
    """Smallest legal H3 17k+5 run that still covers `seconds`."""
    target = max(5.0, float(seconds) * float(fps))
    step = max(0, math.ceil((target - 5.0) / 17.0 - 1e-9))
    return 5 + step * 17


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
    return min(h3_frame_length(seconds), MAX_GENERATION_FRAMES)


# H3 accepts a preserved visual run only on its own frame grid, 5 + 17k frames.
# A run on that grid keeps a copied latent tail phase-aligned with the target
# latent, which is what makes an internal seam invisible. 39 and 90 additionally
# land on the 40 Hz audio-latent tick grid, so they are the AV-aligned choices;
# 39 is the cheap default.
CONTEXT_RUNS = (5, 22, 39, 56, 73, 90, 107, 124, 141, 158, 175, 192, 209, 226)
MIN_ANCHOR_FRAMES = 5
MIN_NEW_FRAMES = 17      # every clip must still generate at least one H3 period
DEFAULT_HEAD_FRAMES = 39
# One H3 generation stays inside the ten actual seconds the workflows are built for: the
# longest legal run used is 226 frames (9.417 s). With a seam the anchors sit on top of the
# clip's own frames, so this cap is what shortens a request that cannot carry them both.
MAX_GENERATION_FRAMES = 226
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


def nearest_cycle(frames) -> int:
    """Nearest whole number of 17-frame cycles, the shorter one on an exact midpoint.

    A chained clip contributes a `5 + 17k` run minus a `5 + 17j` head anchor and a whole
    number of tail cycles, i.e. always a multiple of 17: this is the length its own interval
    rounds to, so an anchor never moves the cut further from what the board asked for than
    the H3 grid itself does.
    """
    want = max(TAIL_CYCLE, int(frames))
    lower = (want // TAIL_CYCLE) * TAIL_CYCLE
    upper = lower + TAIL_CYCLE
    return lower if want - lower <= upper - want else upper


def anchors_for_cut(clip: int, head_want: int, tail_want: int, advance: int) -> tuple[int, int, int]:
    """`(frames, head, tail)` for a clip that must contribute exactly `advance` frames.

    The run has to stay on the H3 grid and inside one generation: a head anchor is itself
    `5 + 17k` frames, so only a cut of whole 17-frame cycles can carry one, while a cut of
    `5 + 17k` frames is necessarily an unchained clip. What the 226-frame ceiling leaves over
    goes to the anchors as far as they want it.
    """
    advance = int(advance)
    if advance < MIN_NEW_FRAMES:
        raise ValueError(f"clip {clip} has {advance} frames between its neighbours, which leaves no "
                         "H3 period to generate: shorten a neighbour's take or unlink it")
    if advance > MAX_GENERATION_FRAMES:
        raise ValueError(f"clip {clip} has {advance} frames between its neighbours, more than one "
                         f"{MAX_GENERATION_FRAMES}-frame H3 run: split that interval into two clips")
    head_want, tail_want = max(0, int(head_want or 0)), max(0, int(tail_want or 0))
    if advance % TAIL_CYCLE:
        if (advance - 5) % TAIL_CYCLE:
            raise ValueError(f"clip {clip} must fill exactly {advance} frames between the take before it "
                             f"and clip {clip + 1}'s take, which no single H3 run delivers: re-render "
                             f"clip {clip + 1} where the plan puts it, or unlink it")
        head_want = 0        # a `5 + 17k` interval has no room for a `5 + 17j` head anchor
    room = MAX_GENERATION_FRAMES - advance
    head = snap_run(head_want, room)
    tail = snap_tail(tail_want, room - head)
    return advance + head + tail, head, tail


def _mode(value, allowed: tuple, clip: int, field: str) -> str:
    mode = str(value).strip().lower()
    if mode not in allowed:
        raise ValueError(f"clip {clip} {field} must be one of {' or '.join(allowed)}")
    return mode


def block_plan(board_data: str, song_duration: float, allow_chain: bool = False,
               ready=(), head_default: int = DEFAULT_HEAD_FRAMES,
               tail_default: int = DEFAULT_TAIL_FRAMES,
               no_tail=(), stop_at_board_end: bool = False,
               measured: dict[int, int] | None = None,
               starts: dict[int, dict] | None = None,
               exact_takes=None) -> tuple[str, dict[int, dict]]:
    """Frame plan for the clip board: durations, song offsets, blocks and seams.

    The board's per-clip `seconds` is the clip's own interval on the timeline: the frames it
    contributes to the cut (`advance`). With a seam the two anchors are rendered on top of
    that, so `frames = cut + context + tail` snapped to the legal H3 grid; the anchor frames
    are conditioned and trimmed back out, which is why they never shorten the clip the user
    sees. The interval is the first claim on the run: when the 226-frame cap
    (`MAX_GENERATION_FRAMES`) cannot carry the interval and both anchors, the head keeps as
    much of its length as fits and the tail gives frames back in whole latent cycles
    (`anchor_trim`), so the clip still plays for as long as the H3 grid allows it to. A
    chained head never drops below the smallest legal run and an explicit `next: on` pin is
    never given up for the interval; a request whose own interval already fills the ceiling
    keeps a shorter cut, reported in `short_by` / `capped`.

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
    back into the geometry itself: a tail moves every later clip back along the song, so the
    caller re-plans with that clip's number in `no_tail` to drop an `auto` tail whose successor
    no longer fits it (`seams.auto_tails_to_drop`). `stop_at_board_end` ends the plan at the
    last board entry instead of demanding another clip, which is what lets those callers plan
    speculatively; their settled pass leaves it off and still reports a board too short for
    the song. `auto` never demands an anchor, so the generation-only lane
    keeps the upstream timing — contiguous intervals, no overlap — and only an explicit
    `chain` / `on` asks for the Chain lane.

    `measured` maps a ready clip to the frames its rendered file really contributes to the
    cut (`seams.measured_contributions`, measured with ffprobe). Reality outranks this
    pass's arithmetic for a clip that is already rendered: the measured length becomes its
    `advance`, so every later clip is placed on the song where the finished footage actually
    puts it, and the board's own `seconds` normalizes to the length that is on disk. The
    clip's latent geometry (`frames`, `context`, `tail`) stays the grid value the anchors
    need, so a measured difference moves the timeline without invalidating the seam.

    `starts` maps a clip with a take record to the geometry that take was rendered with
    (`start_frame`, `context`). A rendered successor keeps that place: an unrendered clip in
    front of it is clamped to exactly the frames between them (`clamped` in its step), so a
    clip can be generated or re-rolled between finished neighbours without shifting either of
    them, and only clips with nothing rendered around them follow the board's own durations.
    A gap that no legal H3 run can fill is named instead of being rounded away.
    """
    board = json.loads(board_data or "{}")
    if not isinstance(board, dict):
        raise ValueError("director board data must be an object")
    clips = board.get("clips", {}) or {}
    defaults = board.get("default", {}) or {}
    ready = {int(item) for item in ready}
    no_tail = {int(item) for item in no_tail}
    exact_takes = {int(item) for item in (exact_takes or ())}
    plan = {}
    out_start = 0
    block = 1
    song_frames = float(song_duration) * 24.0
    for index in range(1, 10000):
        entry = clips.get(str(index), {})
        if "seconds" not in entry:
            # A caller that still has to settle its auto tails asks for this: an auto tail
            # shortens the cut, so a speculative pass can run off the end of a board that
            # covers the song once that tail is dropped. Only the settled pass reports it.
            if stop_at_board_end:
                break
            raise ValueError(f"set the duration for clip {index} in the Clip Director before queueing")
        merged = {**defaults, **entry}
        requested_seconds = float(entry["seconds"])
        if not math.isfinite(requested_seconds) or not 0.25 <= requested_seconds <= 10:
            raise ValueError("each clip duration must be between 0.25 and 10 seconds")
        link = _mode(merged.get("link", DEFAULT_LINK), LINK_MODES, index, "link")
        next_mode = _mode(merged.get("next", DEFAULT_NEXT), NEXT_MODES, index, "next")
        if not allow_chain:
            if link == "chain" or next_mode == "on":
                raise ValueError(
                    f"clip {index} asks for a seam anchor; the Chain workflow lane is required to feed it")
            link, next_mode = "cut", "off"

        # Frame-exact cut: only with an explicit hard cut on the right. The generated run is
        # the smallest legal one that covers the request, and its tail is trimmed at save
        # time; a successor feeding a head anchor from that latent cannot exist then, so the
        # next clip's link has to be `cut` too. The Simple lane has no Seam Trim node, so it
        # keeps the H3 grid.
        successor_entry = clips.get(str(index + 1))
        successor_link = "cut"
        if allow_chain and isinstance(successor_entry, dict):
            successor_link = _mode(({**defaults, **successor_entry}).get("link", DEFAULT_LINK),
                                   LINK_MODES, index + 1, "link")
        exact = allow_chain and next_mode == "off" and successor_link == "cut"
        wanted_frames = int(round(requested_seconds * 24.0))

        # The board's `seconds` is the clip's own interval on the timeline: exactly the frames
        # it contributes to the cut. Both anchors are conditioned material rendered on top of
        # that and trimmed back out, so the generated run is `cut + head + tail` and the
        # timeline length is what the clip plays for.
        head_want = 0
        if link in ("chain", "auto") and index > 1:
            previous_step = plan.get(index - 1)
            previous_exact = (index - 1) in exact_takes or bool(
                previous_step and previous_step.get("exact") and previous_step.get("measured", 0) > 0)
            if previous_exact:
                # That take was trimmed past its latent end, so there are no rows a head
                # anchor could copy without repeating or skipping frames: a hard cut.
                if link == "chain":
                    raise ValueError(
                        f"clip {index} continues clip {index - 1}, but that take ends on a "
                        "frame-exact cut; set this clip to cut, or give the predecessor a "
                        "grid-aligned length")
            elif index - 1 in ready:
                head_want = max(0, int(merged.get("context", head_default) or 0))
            elif link == "chain":
                raise ValueError(f"clip {index} chains clip {index - 1}, which has no ready take")
        elif link == "chain" and index == 1:
            raise ValueError("clip 1 cannot chain: a chained clip continues the previous clip of its block")
        tail_want = 0
        # `no_tail` only ever overrides an `auto` join: an explicit `next: on` still has to
        # report the successor it demands, ready or not.
        if next_mode != "off" and not (next_mode == "auto" and index in no_tail):
            if index + 1 in ready:
                tail_want = max(0, int(merged.get("tail", tail_default) or 0))
            elif next_mode == "on":
                raise ValueError(f"clip {index} pins clip {index + 1}, which has no ready take")
        head_wanted, tail_wanted = head_want, tail_want

        uncapped = (h3_frame_length_ceil(requested_seconds + (head_want + tail_want) / 24.0)
                    if exact else
                    h3_frame_length(requested_seconds + (head_want + tail_want) / 24.0))
        frames = min(MAX_GENERATION_FRAMES, uncapped)
        # The anchors are wants: whatever the run cannot carry comes off the tail first and
        # then the head, so a clip never loses its last H3 period to an over-long anchor.
        wants_head = head_want > 0
        budget = max(0, frames - MIN_NEW_FRAMES)
        head_want = min(head_want, budget)
        tail_want = min(tail_want, budget - head_want)
        head = snap_run(head_want, frames - tail_want - MIN_NEW_FRAMES) if head_want else 0
        if wants_head and head < MIN_ANCHOR_FRAMES:
            raise ValueError(
                f"clip {index} is chained but {frames} frames leave no room for a legal context run")
        tail = snap_tail(tail_want, frames - head - MIN_NEW_FRAMES) if tail_want else 0

        # The clip's own interval outranks an `auto` anchor: whenever the sizing above delivers
        # less than the H3 grid would have delivered for that interval, the anchors hand frames
        # back, the head keeping as much of its wanted length as fits and the tail giving way in
        # whole latent cycles. A join the board demanded is not traded away: a chained head
        # keeps at least the smallest legal run, and an explicit `next: on` keeps its pin.
        # An exact cut has already sized the run to cover the request, so it keeps the anchors.
        anchor_trim = 0
        if not exact:
            own = (nearest_cycle(wanted_frames) if head
                   else min(h3_frame_length(requested_seconds), MAX_GENERATION_FRAMES))
            # A request past one run's ceiling still has to plan the longest clip the grid
            # allows: without the cap an oversized `nearest_cycle` makes `room` negative and
            # skips the trim, dropping the clip back to its fuller head instead of its max.
            own_cap = frames - (MIN_ANCHOR_FRAMES if head else 0)
            own = min(own, max(0, own_cap))
            if frames - head - tail < own:
                room = frames - own
                if room >= (MIN_ANCHOR_FRAMES if head else 0):
                    shorter_head = snap_run(head_want, room) if head_want else 0
                    shorter_tail = snap_tail(tail_want, room - shorter_head) if tail_want else 0
                    keeps_head = shorter_head >= MIN_ANCHOR_FRAMES if head_want else True
                    keeps_pin = not (next_mode == "on" and shorter_tail < tail)
                    if keeps_head and keeps_pin:
                        anchor_trim = max(0, head + tail - shorter_head - shorter_tail)
                        head, tail = shorter_head, shorter_tail

        measured_frames = int((measured or {}).get(index, 0) or 0) if index in ready else 0
        # A finished successor holds its recorded place on the song. An unrendered clip
        # therefore fills exactly the frames between its own position on the cut and that
        # successor's head anchor, however long the board asked for: generating or re-rolling
        # a clip between rendered neighbours cannot move either of them, and only clips with
        # nothing rendered on either side are free to be resized.
        clamped = 0
        held_by = 0
        follower = (starts or {}).get(index + 1)
        if follower and measured_frames == 0 and index not in ready:
            held_by = int(index + 1)
            gap = int(follower.get("start_frame", 0)) + int(follower.get("context", 0)) - out_start
            planned = frames - head - tail
            if gap > 0 and gap != planned:
                frames, head, tail = anchors_for_cut(index, head_wanted, tail_wanted, gap)
                clamped = gap - planned
                anchor_trim = max(0, head_wanted + tail_wanted - head - tail)

        # The context node cannot encode audio past the end of the master song, so an
        # unrendered clip that would spill past the song end is sized to the largest legal
        # H3 run that fits between its start on the timeline and the end of the song.
        clip_start = out_start - head
        song_trimmed = False
        song_trim = 0
        if (measured_frames == 0 and index not in ready and not held_by
                and clip_start + frames > song_frames + 1e-6):
            available = int(math.floor(song_frames - clip_start + 1e-6))
            fit = 5 + ((available - 5) // TAIL_CYCLE) * TAIL_CYCLE if available >= 5 else 0
            fit = min(fit, MAX_GENERATION_FRAMES)
            needed = head + tail + (MIN_NEW_FRAMES if head or tail else 0)
            if fit < needed:
                raise ValueError(
                    f"clip {index} starts at {clip_start / 24.0:.3f}s into the song, leaving "
                    f"{max(0, available)} frames before the song ends: not enough for a legal "
                    "H3 run with its anchors")
            song_trim = frames - fit
            frames = fit
            song_trimmed = True

        if head == 0 and index > 1:
            block += 1
        if measured_frames > 0:
            advance = measured_frames
        elif exact and not clamped:
            advance = min(wanted_frames, frames - head)
        else:
            advance = frames - head - tail
        advance = max(0, advance)
        # Frames the take keeps beyond its cut: the Seam Trim node drops them from the tail.
        drop_tail = max(0, frames - head - tail - advance)
        start_frame = out_start - head
        plan[index] = {
            "frames": frames,
            "context": head,
            "tail": tail,
            "trim": head + tail,
            "advance": advance,
            "exact": exact or (index in exact_takes),
            "drop_tail": drop_tail,
            "start_frame": start_frame,
            "start_seconds": start_frame / 24.0,
            "out_start_frame": out_start,
            "out_start_seconds": out_start / 24.0,
            "seconds": frames / 24.0,
            "link": link,
            "next": next_mode,
            "block": block,
            # Frames the requested interval could not be delivered: grid rounding plus, when
            # `capped` is non-zero, the 226-frame ceiling on one H3 generation.
            "short_by": max(0, int(round(requested_seconds * 24.0)) - advance),
            "capped": max(0, uncapped - frames - song_trim),
            # Frames the two anchors gave back so the clip could keep its interval, the frames
            # the rendered file was measured to contribute (0 = nothing measured yet), and how
            # much the gap between finished neighbours moved the clip off its own length.
            "anchor_trim": anchor_trim,
            "song_trim": song_trim,
            "measured": measured_frames,
            "clamped": clamped,
            # Successor whose recorded place pins this unrendered clip to the gap, even when
            # the requested length already equals it (clamped == 0 then).
            "held_by": held_by,
        }
        entry.update({"seconds": advance / 24.0, "link": link, "next": next_mode,
                      "context": head, "tail": tail, "block": block})
        if song_trimmed or start_frame + frames >= song_frames:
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


def plan_notes(plan: dict[int, dict]) -> list[str]:
    """Per-clip reasons the board's numbers are not exactly what was asked for.

    These are the notes the Director keeps out of its one-line status; the CLIP TIMING
    STATUS output carries them in full.
    """
    notes = []
    exact_hint = False
    for clip in sorted(plan):
        step = plan[clip]
        if int(step.get("song_trim", 0) or 0):
            notes.append(f"clip {clip}: shortened {int(step['song_trim'])}f to fit before "
                         "the song ends")
        short = int(step.get("short_by", 0) or 0)
        if short > 0:
            asked = (int(step["advance"]) + short) / 24.0
            if step.get("song_trim"):
                reason = "the song ends before the clip's run"
            elif step.get("capped"):
                reason = "one 226f run cannot carry both"
            else:
                reason = "H3 grid rounding"
            notes.append(f"clip {clip}: {step['advance'] / 24.0:.3f}s in the cut of the "
                         f"{asked:.3f}s asked ({reason})")
            exact_hint = exact_hint or not step.get("exact")
        trim = int(step.get("anchor_trim", 0) or 0)
        if trim > 0:
            notes.append(f"clip {clip}: keeps its {step['advance'] / 24.0:.3f}s and gives "
                         f"{trim}f of anchors back (head {step['context']}, tail {step['tail']})")
        measured = int(step.get("measured", 0) or 0)
        generated = int(step["frames"]) - int(step["context"]) - int(step["tail"])
        if measured > 0 and not step.get("exact") and measured != generated:
            notes.append(f"clip {clip}: its take measures {measured}f, not the {generated}f "
                         "the board would generate, so the clips after it sit on the real frames")
        drop = int(step.get("drop_tail", 0) or 0)
        if step.get("exact") and drop > 0:
            notes.append(f"clip {clip}: frame-exact cut trims {drop}f from the generated tail")
        clamped = int(step.get("clamped", 0) or 0)
        if clamped:
            notes.append(f"clip {clip}: the rendered clip {clip + 1} holds "
                         f"{step['out_start_frame'] / 24.0:.3f}s, so this one fills exactly "
                         f"{step['advance']}f ({clamped:+d}f off its field)")
    if exact_hint:
        notes.append("for a frame-exact trim set the clip's Pin the next clip to off and "
                     "the next clip's Seam before to cut")
    return notes
