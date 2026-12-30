"""Pure seam logic: take records, clip status, trim windows, guides, assembly manifests.

No torch and no ComfyUI imports here on purpose: every rule that decides what lands in
the final cut is checkable without a GPU, and the node layer below only moves tensors.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

FPS = 24
OUTPUT_ROOT = "video/h3_music_video_studio_ls"
CLIP_FILE_SUFFIXES = (".mp4", ".mov", ".mkv", ".webm")
# comfy.ldm.minimax.model: pixel frames per video-latent step, repeating every 5 steps.
FRAME_PER_TOKEN = (1, 4, 4, 4, 4)
_FINGERPRINT_KEYS = ("frames", "start_frame", "context", "tail", "width", "height", "fps")
_CLIP_TAKE = re.compile(r"clip_(\d+)_take_(\d+)(?:_(\d+))?")


def safe_name(value: str, fallback: str = "project") -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value).strip()).strip("._")
    return text or fallback


def safe_relative_folder(value: str, fallback: str) -> Path:
    raw = str(value).strip().replace("\\", "/")
    parts = [safe_name(item, "") for item in raw.split("/") if item not in {"", ".", ".."}]
    parts = [item for item in parts if item]
    return Path(*parts) if parts else Path(fallback)


def pixel_frames(latent_steps: int) -> int:
    """Pixel frames covered by `latent_steps` H3 video-latent steps."""
    steps = int(latent_steps)
    return sum(FRAME_PER_TOKEN[k % len(FRAME_PER_TOKEN)] for k in range(steps))


def is_legal_run(frames: int) -> bool:
    """H3 clip and guide lengths live on the 5 + 17k frame grid."""
    frames = int(frames)
    return frames >= 5 and (frames - 5) % 17 == 0


def video_latent_t(frames: int) -> int:
    """Exact latent step count for a legal pixel run (mirrors comfy core)."""
    frames = int(frames)
    if not is_legal_run(frames):
        raise ValueError(f"{frames} frames are not an exact H3 temporal run (5, 22, 39, ...)")
    return 2 if frames <= 5 else ((frames - 5) // 17) * 5 + 2


def project_dirs(output_dir, project: str, root: str = OUTPUT_ROOT) -> dict[str, Path]:
    base = Path(output_dir) / safe_relative_folder(root, OUTPUT_ROOT) / safe_name(project)
    dirs = {name: base / name for name in ("clips", "latents", "takes", "assembled")}
    dirs["project"] = base
    return dirs


def take_stem(clip: int, take: int, version: int = 0) -> str:
    stem = f"clip_{int(clip):04d}_take_{int(take):04d}"
    return f"{stem}_{int(version):05d}" if version else stem


def next_clip_version(clips_dir, clip: int, take: int) -> int:
    """Next VHS counter the clips folder will use for this clip/take prefix.

    The clip MP4 is named by VHS with a five-digit counter after the filename prefix;
    the latent sidecar follows the same version, so re-rendering the same take never
    overwrites the latent earlier versions still anchor on.
    """
    base = take_stem(clip, take)
    pattern = re.compile(rf"^{re.escape(base)}_(\d+)")
    highest = 0
    for path in Path(clips_dir).glob(f"{base}_*"):
        if not path.is_file():
            continue
        match = pattern.match(path.name)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def board_attachments(board: dict) -> dict[int, dict]:
    """Per-clip file links written by the Director board.

    `file` pins one rendered MP4 to a clip, so a take that is not the newest can be the
    one the seams and the cut use. `unlinked` says the clip has no file at all: it stays
    out of anchors and out of the assembly without deleting anything on disk.
    """
    links = {}
    for key, entry in (board.get("clips") or {}).items():
        text = str(key).strip()
        if not isinstance(entry, dict) or not text.lstrip("-").isdigit() or int(text) < 1:
            continue
        name = str(entry.get("file", "")).strip()
        unlinked = bool(entry.get("unlinked"))
        if name or unlinked:
            links[int(text)] = {"file": name, "unlinked": unlinked}
    return links


def resolve_clip_file(clips_dir, name: str) -> str:
    """Absolute path of a board-attached clip file, or "" when it is not on disk.

    A bare name is looked up inside the project's clips folder only: a board travels
    between workflows, so it must not be able to reach arbitrary paths.
    """
    raw = str(name).strip().replace("\\", "/")
    if not raw or not raw.lower().endswith(CLIP_FILE_SUFFIXES):
        return ""
    candidate = Path(raw)
    if candidate.is_absolute():
        return str(candidate) if candidate.is_file() else ""
    if clips_dir is None:
        return ""
    root = Path(clips_dir).resolve()
    found = (root / raw).resolve()
    return str(found) if found.parent == root and found.is_file() else ""


def attached_take(name: str) -> int:
    """Take number carried by a clip filename, 0 when the name does not say."""
    match = _CLIP_TAKE.search(str(name))
    return int(match.group(2)) if match else 0


def attached_version(name: str) -> int:
    """Rendered version counter carried by a clip filename, 0 for legacy names."""
    match = _CLIP_TAKE.search(str(name))
    return int(match.group(3)) if match and match.group(3) else 0


def take_files(clips_dir) -> list[dict]:
    """Every clip video in a project's clips folder, oldest name first."""
    found = []
    for path in sorted(Path(clips_dir).glob("*")):
        if not path.is_file() or path.suffix.lower() not in CLIP_FILE_SUFFIXES:
            continue
        try:
            info = path.stat()
        except OSError:
            info = None
        match = _CLIP_TAKE.search(path.name)
        found.append({"name": path.name, "path": str(path),
                      "clip": int(match.group(1)) if match else None,
                      "take": int(match.group(2)) if match else 0,
                      "version": int(match.group(3)) if match and match.group(3) else 0,
                      "stamp": info.st_mtime if info else 0.0,
                      "bytes": info.st_size if info else 0})
    return found


def newest_of(records: list[dict]) -> dict | None:
    """Newest of a clip's take records, by creation stamp then take and version."""
    return max(records, key=lambda rec: (str(rec.get("created", "")),
                                         int(rec.get("take", 0) or 0),
                                         int(rec.get("version", 0) or 0)),
               default=None)


def prompt_hash(prompt: str) -> str:
    return hashlib.sha1(str(prompt).encode("utf-8")).hexdigest()[:12]


def plan_fingerprint(step: dict, width: int, height: int, fps: int = FPS) -> tuple:
    """What has to match for a rendered take to be a valid seam anchor.

    Timing belongs here on purpose: a take of the right length but placed at another
    point of the song is a wrong anchor, not a usable one.
    """
    return (int(step["frames"]), int(step["start_frame"]), int(step["context"]),
            int(step["tail"]), int(width), int(height), int(fps))


def record_fingerprint(record: dict) -> tuple | None:
    try:
        return tuple(int(record[key]) for key in _FINGERPRINT_KEYS)
    except (KeyError, TypeError, ValueError):
        return None


def plan_anchor_fingerprint(step: dict, width: int, height: int, fps: int = FPS) -> tuple:
    """What a take must still match to feed its successor's head anchor.

    The tail anchor is extra material the *successor's* beginning pins: it sits past the end of
    the cut, so asking for it grows the run without moving the delivered frames. A take
    rendered without that tail therefore still ends at the same frame of the song, with the same
    head run, and stays a usable anchor for the successor even though the clip itself wants a
    fresh take with the tail in it.
    """
    return (int(step["start_frame"]), int(step["context"]),
            int(step["frames"]) - int(step["tail"]), int(width), int(height), int(fps))


def record_anchor_fingerprint(record: dict) -> tuple | None:
    try:
        return (int(record["start_frame"]), int(record["context"]),
                int(record["frames"]) - int(record["tail"]),
                int(record["width"]), int(record["height"]), int(record["fps"]))
    except (KeyError, TypeError, ValueError):
        return None


def make_take_record(clip: int, take: int, step: dict, width: int, height: int,
                     latent: str, mp4: str, prompt: str = "", created: str = "",
                     fps: int = FPS, version: int = 0) -> dict:
    # The sidecar is what a later plan re-scans: `start_frame` is where this take sits on the
    # song and `advance` how long the clip really is, so the rendered file fixes both and only
    # clips with nothing rendered around them can be moved or resized.
    record = dict(zip(_FINGERPRINT_KEYS, plan_fingerprint(step, width, height, fps)))
    advance = step.get("advance", step["frames"] - step["context"] - step["tail"])
    record.update({"clip": int(clip), "take": int(take), "version": int(version),
                   "advance": int(advance),
                   "exact": bool(step.get("exact", False)),
                   "latent": str(latent), "mp4": str(mp4),
                   "prompt_hash": prompt_hash(prompt), "created": str(created)})
    return record


def _attached_record(mine, name):
    """Record of the exact file the board attached, or a legacy same-take record.

    The VHS version counter is part of the filename: a pin to an earlier render must
    read that render's latent and geometry, never the newest version of the take.
    """
    take, version = attached_take(name), attached_version(name)
    if not take:
        return None
    if version:
        exact = next((record for record in mine
                      if int(record.get("take", -1)) == take
                      and int(record.get("version", 0) or 0) == version), None)
        if exact:
            return exact
        return next((record for record in mine
                     if int(record.get("take", -1)) == take
                     and int(record.get("version", 0) or 0) == 0), None)
    return newest_of([record for record in mine
                      if int(record.get("take", -1)) == take])


def _chosen_record(clip, mine, take, links):
    attached = str((links or {}).get(clip, {}).get("file", "")).strip()
    if attached:
        return _attached_record(mine, attached)
    chosen = newest_of([record for record in mine
                        if int(record.get("take", -1)) == int(take)]) if take else None
    return chosen or newest_of(mine)


def recorded_placements(records, ready=None, pins=None, links=None) -> dict[int, dict]:
    """Where and how long each take was rendered: `start_frame`, `context`, `advance`.

    Only clips that are in play count (ready, not unlinked), and the take the board pins — by
    number, or by the file it attached — wins over the newest one, exactly as `clip_status`
    picks. Board JSON keys are strings, so both spellings of a clip number are accepted.
    """
    wanted = {int(key): int(value) for key, value in (pins or {}).items()
              if str(key).lstrip("-").isdigit() and str(value).lstrip("-").isdigit()}
    clips = {int(record["clip"]) for record in records
             if str(record.get("clip", "")).lstrip("-").isdigit()}
    if ready is not None:
        clips &= {int(item) for item in ready}
    placements = {}
    for clip in sorted(clips):
        mine = [record for record in records if int(record.get("clip", -1)) == clip]
        chosen = _chosen_record(clip, mine, wanted.get(clip), links)
        if not chosen:
            continue
        frames, context, tail = (int(chosen.get(key, 0) or 0)
                                 for key in ("frames", "context", "tail"))
        advance = int(chosen.get("advance", 0) or 0) or frames - context - tail
        if advance <= 0:
            continue
        placements[clip] = {"start_frame": int(chosen.get("start_frame", 0) or 0),
                            "context": context, "advance": advance}
    return placements


def exact_takes(records, ready=None, pins=None, links=None) -> set[int]:
    """Clips whose chosen take was saved with a frame-exact cut.

    The recorded file ends before its generated latent does, so a successor cannot copy a
    head anchor from it: those joins are hard cuts.
    """
    wanted = {int(key): int(value) for key, value in (pins or {}).items()
              if str(key).lstrip("-").isdigit() and str(value).lstrip("-").isdigit()}
    clips = {int(record["clip"]) for record in records
             if str(record.get("clip", "")).lstrip("-").isdigit()}
    if ready is not None:
        clips &= {int(item) for item in ready}
    found = set()
    for clip in sorted(clips):
        mine = [record for record in records if int(record.get("clip", -1)) == clip]
        chosen = _chosen_record(clip, mine, wanted.get(clip), links)
        if chosen and chosen.get("exact"):
            found.add(clip)
    return found


def fingerprints_match(planned: tuple, recorded: tuple | None) -> bool:
    """A zero width or height means the planner did not know the canvas, so it is a wildcard."""
    return _matches(planned, recorded, (4, 5))


def anchors_match(planned: tuple, recorded: tuple | None) -> bool:
    """`fingerprints_match` for the shorter anchor fingerprint."""
    return _matches(planned, recorded, (3, 4))


def _matches(planned: tuple, recorded: tuple | None, canvas: tuple) -> bool:
    if recorded is None or len(planned) != len(recorded):
        return False
    for index, (want, have) in enumerate(zip(planned, recorded)):
        if index in canvas and (want == 0 or have == 0):
            continue
        if want != have:
            return False
    return True
def write_take(takes_dir, record: dict) -> Path:
    """Write the record as its own file, atomically, so a crash cannot leave half JSON."""
    takes_dir = Path(takes_dir)
    takes_dir.mkdir(parents=True, exist_ok=True)
    stem = take_stem(record["clip"], record["take"], int(record.get("version", 0) or 0))
    path = takes_dir / f"{stem}.json"
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    temp.replace(path)
    return path


def read_takes(takes_dir) -> list[dict]:
    records = []
    for path in sorted(Path(takes_dir).glob("clip_*_take_*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _resolved_mp4(clips_dir, clip: int, record: dict | None) -> str:
    if not record:
        return ""
    path = str(record.get("mp4", ""))
    if clips_dir is None:
        return path
    found = resolve_clip_mp4(clips_dir, int(clip), int(record.get("take", 0) or 0), path,
                             int(record.get("version", 0) or 0))
    return found or path


def clip_status(clip: int, step: dict, records: list[dict], width: int, height: int,
                pinned_take=None, link: dict | None = None, clips_dir=None) -> dict:
    """`empty` / `stale` / `ready` / `detached` / `missing` for one clip against the current plan.

    A prompt edit does not invalidate an anchor: the seam only cares about frames and
    their song position, so it is reported as a note instead. A board `unlinked` clip is
    `detached` even when its take is on disk, and a board-attached file is `ready` on the
    board's word alone: the user pointed at that exact MP4, and assembly measures it.
    """
    mine = [rec for rec in records if int(rec.get("clip", -1)) == int(clip)]
    link = link or {}
    if link.get("unlinked"):
        return {"status": "detached", "clip": int(clip), "take": None, "version": 0,
                "mp4": "", "file": "", "latent": "", "takes": [], "stale_takes": [], "created": ""}
    attached = str(link.get("file", "")).strip()
    if attached:
        path = resolve_clip_file(clips_dir, attached)
        take = attached_take(attached)
        record = _attached_record(mine, attached)
        if not path:
            return {"status": "missing", "clip": int(clip), "take": take or None,
                    "version": attached_version(attached), "mp4": "", "file": attached,
                    "latent": "", "takes": [], "stale_takes": [], "created": ""}
        return {"status": "ready", "clip": int(clip), "take": take, "mp4": path, "file": attached,
                "version": int((record or {}).get("version", 0) or 0) or attached_version(attached),
                "attached": True, "latent": (record or {}).get("latent", ""),
                "takes": [take] if take else [], "stale_takes": [],
                "created": (record or {}).get("created", "")}

    planned = plan_fingerprint(step, width, height)
    candidates = [rec for rec in mine if fingerprints_match(planned, record_fingerprint(rec))]
    stale = [rec for rec in mine if rec not in candidates]
    # A demanded tail grows its own clip's run but delivers the same frames, so a take that is
    # stale only for that tail still feeds its successor's head anchor.
    wanted_anchor = plan_anchor_fingerprint(step, width, height)
    anchor_records = [rec for rec in stale
                      if anchors_match(wanted_anchor, record_anchor_fingerprint(rec))]
    anchor_ok = bool(anchor_records)
    takes = sorted({int(r.get("take", 0)) for r in candidates})
    stale_takes = sorted({int(r.get("take", 0)) for r in stale})

    if pinned_take is not None:
        chosen = newest_of([rec for rec in candidates
                            if int(rec.get("take", -1)) == int(pinned_take)])
        if chosen is None:
            anchor_rec = newest_of([rec for rec in anchor_records
                                    if int(rec.get("take", -1)) == int(pinned_take)])
            anchor_rec = anchor_rec or newest_of(anchor_records)
            return {"status": "stale", "clip": int(clip), "take": int(pinned_take),
                    "pinned": int(pinned_take), "anchor_ok": anchor_ok,
                    "latent": (anchor_rec or {}).get("latent", ""),
                    "mp4": _resolved_mp4(clips_dir, clip, anchor_rec),
                    "version": int((anchor_rec or {}).get("version", 0) or 0),
                    "takes": takes, "stale_takes": stale_takes}
    else:
        chosen = newest_of(candidates)
        if chosen is None:
            anchor_rec = newest_of(anchor_records)
            return {"status": "empty" if not stale else "stale", "clip": int(clip),
                    "take": int(anchor_rec.get("take", 0)) if anchor_rec else None,
                    "anchor_ok": anchor_ok,
                    "latent": (anchor_rec or {}).get("latent", ""),
                    "mp4": _resolved_mp4(clips_dir, clip, anchor_rec),
                    "version": int((anchor_rec or {}).get("version", 0) or 0),
                    "takes": [], "stale_takes": stale_takes}

    return {"status": "ready", "clip": int(clip), "take": int(chosen.get("take", 0)),
            "version": int(chosen.get("version", 0) or 0),
            "latent": chosen.get("latent", ""),
            "mp4": _resolved_mp4(clips_dir, clip, chosen),
            "takes": takes, "stale_takes": stale_takes,
            "created": chosen.get("created", "")}


def build_statuses(plan: dict, records: list[dict], width: int, height: int,
                   pins: dict | None = None, links: dict | None = None, clips_dir=None) -> dict:
    # A board spells clip numbers as JSON keys, the plan and the links as numbers.
    pins = {int(key): value for key, value in (pins or {}).items()
            if str(key).lstrip("-").isdigit()}
    links = links or {}
    return {clip: clip_status(clip, step, records, width, height, pins.get(clip),
                              links.get(clip), clips_dir)
            for clip, step in plan.items()}


def board_ready(attachments: dict[int, dict], records: list[dict], clips_dir=None) -> set[int]:
    """Clips the planner may treat as rendered, given the take records and the board links.

    An unlinked clip is removed even when its take is on disk: that is what makes the
    plan around it fall back to a hard cut instead of anchoring on a rejected file.
    """
    rendered = {int(record["clip"]) for record in records
                if str(record.get("clip", "")).lstrip("-").isdigit()}
    for clip, link in attachments.items():
        if link["unlinked"]:
            rendered.discard(clip)
        elif link["file"] and resolve_clip_file(clips_dir, link["file"]):
            rendered.add(clip)
    return {clip for clip in rendered if not attachments.get(clip, {}).get("unlinked")}


def ready_clips(statuses: dict) -> dict[int, dict]:
    return {clip: status for clip, status in statuses.items() if status["status"] == "ready"}


def ready_numbers(statuses: dict) -> set[int]:
    return set(ready_clips(statuses))


def anchor_paths(statuses: dict, plan: dict, clip: int) -> dict:
    """Latent and clip files feeding the two anchors of `clip`, empty when unanchored."""
    step = plan[clip]
    previous = statuses.get(clip - 1, {}) if step["context"] > 0 else {}
    following = statuses.get(clip + 1, {}) if step["tail"] > 0 else {}
    return {"prev_latent": previous.get("latent", "") if step["context"] > 0 else "",
            "next_latent": following.get("latent", "") if step["tail"] > 0 else "",
            "prev_mp4": previous.get("mp4", "") if step["context"] > 0 else "",
            "next_mp4": following.get("mp4", "") if step["tail"] > 0 else "",
            "anchor_prev": int(clip - 1) if step["context"] > 0 else 0,
            "anchor_next": int(clip + 1) if step["tail"] > 0 else 0}


def trim_window(total_frames: int, head: int, tail: int, sample_rate: int, fps: int = FPS,
                drop_tail: int = 0) -> dict:
    """Frame-exact window kept from a rendered clip, plus the matching audio samples.

    Both stream bounds come from absolute frame numbers, so rounding never accumulates
    down a chain, and picture cannot drift from sound by the dropped head length.
    `drop_tail` trims extra frames a frame-exact cut does not keep; it is not a seam
    anchor and is never handed to a successor.
    """
    total_frames, head, tail = int(total_frames), int(head), int(tail)
    drop_tail = max(0, int(drop_tail))
    if head < 0 or tail < 0 or head + tail + drop_tail > total_frames - 1:
        raise ValueError(f"cannot keep a window of {total_frames} frames while dropping "
                         f"{head}+{tail}+{drop_tail}")
    end = total_frames - tail - drop_tail
    return {"frame_start": head, "frame_end": end, "frames": end - head,
            "sample_start": int(round(head / float(fps) * int(sample_rate))),
            "sample_end": int(round(end / float(fps) * int(sample_rate)))}

def resolve_clip_mp4(clips_dir, clip: int, take: int, recorded: str = "",
                     version: int = 0) -> str:
    """Locate the rendered MP4 of a take/version, falling back to the recorded prefix."""
    if recorded and Path(recorded).is_file():
        return recorded
    version = int(version or 0)
    if version:
        matches = sorted(Path(clips_dir).glob(f"{take_stem(clip, take)}_{version:05d}*.mp4"))
        return str(matches[-1]) if matches else ""
    matches = sorted(Path(clips_dir).glob(f"{take_stem(clip, take)}*.mp4"))
    return str(matches[-1]) if matches else (recorded or "")


def latent_steps_for_frames(frames: int) -> int:
    """Latent steps that fill exactly `frames` pixel frames on the H3 cycle grid."""
    frames = int(frames)
    for steps in range(1, 5000):
        covered = pixel_frames(steps)
        if covered == frames:
            return steps
        if covered > frames:
            break
    raise ValueError(f"{frames} frames do not fill a whole number of H3 latent steps")


def source_crop(clip_frames: int, tail: int) -> dict:
    """Latent rows of a rendered clip that end exactly at the join with its successor.

    The context node copies the *last* rows of whatever latent it is handed, so a clip
    that also carries a tail anchor cannot be handed over whole: its last rows sit past
    the join. Cutting at the join stays on the phase grid only when the tail is a whole
    number of 5-step cycles.
    """
    clip_frames, tail = int(clip_frames), int(tail)
    delivered = clip_frames - tail
    if delivered <= 0:
        raise ValueError(f"a {tail}-frame tail leaves nothing of the {clip_frames}-frame clip to anchor on")
    if not is_legal_run(delivered):
        raise ValueError(f"{delivered} frames up to the join are off the H3 grid: use a tail that is a "
                         "multiple of 17 frames (17, 34, 51, ...), or anchor from decoded frames")
    return {"frames": delivered, "latent_steps": video_latent_t(delivered)}


def guide_window(target_frames: int, tail: int, source_context: int = 0) -> dict:
    """Rows of the successor's latent that pin the target clip's tail, and where.

    A native guide is a conditioning segment with its own temporal grid, so the target
    frames there stay generated and are dropped from the cut afterwards. The successor's
    first delivered frame sits behind its own head anchor, so the slice starts that many
    latent steps into the successor.
    """
    target_frames, tail = int(target_frames), int(tail)
    source_context = int(source_context or 0)
    if not is_legal_run(target_frames):
        raise ValueError(f"a {target_frames}-frame clip is not an exact H3 run")
    if tail <= 0 or tail >= target_frames:
        raise ValueError(f"a {tail}-frame tail guide leaves nothing to generate in {target_frames} frames")
    if source_context and not is_legal_run(source_context):
        raise ValueError(f"a {source_context}-frame head anchor is not an exact H3 run")
    return {"resolved_frame_index": target_frames - tail, "frames": tail,
            "latent_steps": latent_steps_for_frames(tail),
            "source_row_start": video_latent_t(source_context) if source_context else 0}


def frames_anchor_slice(total_frames: int, context: int, tail: int) -> dict:
    """Decoded-frame window for the anchor path that re-encodes instead of copying rows."""
    total_frames, context, tail = int(total_frames), int(context), int(tail)
    end, start = total_frames - tail, total_frames - tail - context
    if context <= 0 or start < 0:
        raise ValueError(f"cannot take {context} frames ending at {end} of {total_frames} frames")
    return {"frame_start": start, "frame_end": end, "frames": context}


def require_valid_anchors(plan: dict, statuses: dict) -> None:
    """A planned anchor may only point at a take that is still geometrically valid.

    A neighbour that has a take but not one matching this geometry is not silently
    downgraded to a hard cut: that would move every later clip along the song and make
    the reported timings a guess. A predecessor stale only for a tail the plan has just
    started to ask for is the exception: the frames its successor copies sit inside the
    part of the take that has not moved.
    """
    for clip, step in plan.items():
        previous = statuses.get(clip - 1, {"status": "empty"})
        if step["context"] > 0 and previous["status"] != "ready" and not previous.get("anchor_ok"):
            raise ValueError(
                f"clip {clip} anchors clip {clip - 1}, but that take is "
                f"{previous['status']}; re-render it or set this clip to cut")
        if step["tail"] > 0 and statuses.get(clip + 1, {"status": "empty"})["status"] != "ready":
            raise ValueError(
                f"clip {clip} anchors clip {clip + 1}, but that take is "
                f"{statuses.get(clip + 1, {'status': 'empty'})['status']}; render the successor first or set next: off")


def auto_tails_to_drop(plan: dict, statuses: dict, song_frames: float | None = None) -> set[int]:
    """`auto` joins whose tail anchor the plan has to give up.

    A tail shortens its own clip's advance, so every later clip shifts back along the song by
    exactly those frames, and the successor's take then sits somewhere the plan no longer puts
    it: `stale`. The tail is also paid for out of the same 226-frame generation, so it can move
    its *own* clip's run and stale that take too. Re-rendering either side cannot fix it,
    because the tail only exists since the successor is rendered — the pair would chase each
    other through endless retakes.
    So an `auto` join drops the tail and keeps the timing the takes were rendered at; the seam
    stays anchored one way (the successor's head still copies the predecessor's rows). Only an
    explicit `next: on` asks for the two-way anchor, and then `require_valid_anchors` raises.

    A tail also takes its frames out of the cut, so with `song_frames` given, every remaining
    auto tail goes as soon as the planned cut stops short of the song: dropping tails is the
    only way that board reaches the end, and a board that still falls short is reported by the
    settled plan, not by a speculative one.
    """
    joins = {clip for clip, step in plan.items() if step["next"] == "auto" and step["tail"] > 0}
    if not joins:
        return set()
    if song_frames and plan:
        last = plan[max(plan)]
        if last["start_frame"] + last["frames"] < float(song_frames):
            return joins
    return {clip for clip in joins
            if statuses.get(clip, {"status": "empty"})["status"] != "ready"
            or statuses.get(clip + 1, {"status": "empty"})["status"] != "ready"}


def part_window(part: dict, source_frames: int) -> tuple[int, int]:
    """Frame window inside a part's own MP4 that belongs in the cut.

    A part rendered by the Chain lane arrives already cut to its `advance` frames; one
    saved untrimmed still carries both anchors and has to be cut here instead.
    """
    planned, advance = int(part.get("advance", part["frames"])), int(part["frames"])
    source_frames = int(source_frames)
    if source_frames < advance:
        raise ValueError(f"clip {part['clip']} has {source_frames} frames, the cut needs at least {advance}")
    if abs(source_frames - planned) <= 1:
        return 0, advance
    start = int(part.get("drop_head", 0))
    if start + advance > source_frames:
        raise ValueError(f"clip {part['clip']} has {source_frames} frames: dropping {start} head frames "
                         f"leaves fewer than {advance} for the cut")
    return start, start + advance


def verify_parts(parts: list[dict], frames_by_clip: dict) -> list[str]:
    """Attach each part's source window, and report every part that cannot be placed."""
    problems = []
    for part in parts:
        have = frames_by_clip.get(int(part["clip"]))
        if have is None:
            if "window" not in part:
                problems.append(f"clip {part['clip']}: cannot measure {part['mp4']}")
            continue
        try:
            part["window"] = part_window(part, have)
        except ValueError as error:
            problems.append(str(error))
    return problems


def assembly_plan(plan: dict, statuses: dict, song_frames: int | None = None) -> list[dict]:
    """Ordered parts of the final cut: one entry per clip, no holes and no duplicates.

    The song, not the clip grid, sets the end: the last part is shortened when its clip
    runs past the end of the song, so the picture and the soundtrack finish together.
    """
    parts, cursor = [], 0
    for clip, step in sorted(plan.items()):
        status = statuses.get(clip, {"status": "empty"})
        if status["status"] != "ready":
            raise ValueError(f"cannot assemble: clip {clip} is {status['status']}")
        parts.append({"clip": clip, "take": status["take"],
                      "version": int(status.get("version", 0) or 0), "mp4": status["mp4"],
                      "start_frame": cursor, "frames": int(step["advance"]),
                      "advance": int(step["advance"]),
                      "drop_head": int(step["context"]), "drop_tail": int(step["tail"]),
                      "block": int(step["block"])})
        cursor += int(step["advance"])
    if song_frames is not None and parts:
        last = parts[-1]
        if last["start_frame"] + last["frames"] > int(song_frames):
            keep = int(song_frames) - last["start_frame"]
            if keep < 1:
                raise ValueError(f"the song ends before clip {last['clip']} starts at cut frame "
                                 f"{last['start_frame']}: shorten the board or lengthen the song")
            last["frames"] = keep
    return parts


def write_manifest(path, project: str, parts: list[dict], song: str = "",
                   fps: int = FPS) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest = {"project": project, "fps": fps, "song": song, "parts": parts,
                "frames": sum(part["frames"] for part in parts)}
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    temp.replace(path)
    return path


def ffmpeg_command(manifest: dict, out_path, song: str | None = None, crf: int = 12,
                   preset: str = "medium", song_start: float = 0.0,
                   song_limit: float | None = None) -> list[str]:
    """Concatenate parts frame-exactly and put the master song under the whole cut.

    Video is trimmed per part, so a clip MP4 that still carries its anchors is usable
    as is; the soundtrack always comes from the song at t=0, which is what keeps the
    assembled video locked to the music no matter how many seams were re-cut.
    """
    parts = manifest["parts"]
    if not parts:
        raise ValueError("the assembly manifest has no parts")
    fps = int(manifest.get("fps", FPS))
    song_path = song or manifest.get("song") or ""
    if not song_path:
        raise ValueError("no master song given: the final cut needs the song as its soundtrack")

    command = ["ffmpeg", "-y", "-loglevel", "error"]
    for part in parts:
        command += ["-i", str(part["mp4"])]
    song_index = len(parts)
    seek = ["-ss", str(song_start)] if song_start else []
    limit = ["-t", str(song_limit)] if song_limit else []
    command += seek + ["-i", str(song_path)] + limit

    labels = []
    for index, part in enumerate(parts):
        start, end = part.get("window") or (int(part.get("drop_head", 0)),
                                            int(part.get("drop_head", 0)) + int(part["frames"]))
        labels.append(f"[{index}:v]trim=start_frame={start}:end_frame={end},"
                      f"setpts=PTS-STARTPTS,fps={fps}[v{index}]")
    concat = "".join(f"[v{index}]" for index in range(len(parts)))
    labels.append(f"{concat}concat=n={len(parts)}:v=1:a=0[v]")

    command += ["-filter_complex", ";".join(labels), "-map", "[v]", "-map", f"{song_index}:a",
                "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
                "-r", str(fps), "-c:a", "aac", "-b:a", "320k", "-movflags", "+faststart",
                "-shortest", str(out_path)]
    return command


def duration_tolerance(seconds: float, fps: int = FPS, frames: int = 1) -> float:
    """How far a measured MP4 duration may sit from its nominal frame count."""
    return float(frames) / float(fps)


def probe_frames(path, fps: int = FPS) -> int | None:
    """Video frame count of a clip file, or None when it cannot be measured."""
    if shutil.which("ffprobe") is None:
        return None
    try:
        report = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=nb_frames,duration", "-of", "json", str(path)],
            capture_output=True, text=True, check=True)
        stream = json.loads(report.stdout)["streams"][0]
    except (subprocess.SubprocessError, KeyError, IndexError, ValueError, json.JSONDecodeError):
        return None
    if stream.get("nb_frames"):
        return int(stream["nb_frames"])
    seconds = float(stream.get("duration") or 0.0)
    return round(seconds * fps) if seconds else None


_probe_cache: dict[tuple, int | None] = {}


def probe_frames_once(path, fps: int = FPS) -> int | None:
    """`probe_frames` remembered per (path, mtime, size).

    The board panel re-plans every half second and a plan wants every rendered take's real
    length; ffprobe on an untouched file is the same answer every time.
    """
    try:
        info = Path(path).stat()
    except OSError:
        return None
    key = (str(path), int(info.st_mtime_ns), int(info.st_size))
    if key not in _probe_cache:
        if len(_probe_cache) >= 512:
            _probe_cache.clear()
        _probe_cache[key] = probe_frames(path, fps)
    return _probe_cache[key]


def take_contribution(clips_dir, clip: int, record: dict | None = None,
                      link: dict | None = None, fps: int = FPS) -> int:
    """Frames a rendered take really contributes to the cut, measured from its own MP4.

    The Chain lane trims both anchors out before saving, so the file's length is exactly the
    contribution. A file that still carries them (saved before the trim, or attached by hand
    from another renderer) gives its head rows to the predecessor and its tail rows to the
    successor. 0 means nothing could be measured, which leaves the plan's own arithmetic in
    charge instead of guessing a length.
    """
    attached = str((link or {}).get("file", "")).strip()
    if attached:
        path = resolve_clip_file(clips_dir, attached)
    elif record:
        path = resolve_clip_mp4(clips_dir, int(record.get("clip", clip)),
                                int(record.get("take", 0) or 0), str(record.get("mp4", "")),
                                int(record.get("version", 0) or 0))
    else:
        path = ""
    probed = probe_frames_once(path, fps) if path else None
    if not probed:
        return 0
    record = record or {}
    frames, head, tail = (int(record.get(key, 0) or 0)
                          for key in ("frames", "context", "tail"))
    keep = probed - head - tail if frames and abs(probed - frames) <= 1 else probed
    return keep if keep > 0 else 0


def measured_contributions(clips_dir, records: list[dict], links: dict[int, dict],
                           ready, fps: int = FPS, pins: dict | None = None) -> dict[int, int]:
    """Measured cut contribution of every clip that already has a finished file."""
    wanted = {int(key): int(value) for key, value in (pins or {}).items()
              if str(key).lstrip("-").isdigit() and str(value).lstrip("-").isdigit()}
    contributions = {}
    for clip in sorted(int(item) for item in ready):
        link = links.get(clip) or {}
        if link.get("unlinked"):
            continue
        mine = [rec for rec in records if int(rec.get("clip", -1)) == clip]
        record = _chosen_record(clip, mine, wanted.get(clip), links)
        frames = take_contribution(clips_dir, clip, record, link, fps)
        if frames:
            contributions[clip] = frames
    return contributions


def probe_has_audio(path) -> bool:
    """Whether a clip file carries an audio stream, so a preview keeps its sound."""
    if shutil.which("ffprobe") is None:
        return False
    report = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=index",
         "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return bool(report.stdout.strip())


def preview_parts(clips_dir, records: list[dict], clips: list[int], trim: bool = True,
                  fps: int = FPS) -> tuple[list[dict], list[str]]:
    """Parts of a stitched preview of `clips`, newest take of each clip, in that order.

    `trim` keeps exactly what the finished cut keeps, so the join is judged on the frames
    that will actually be adjacent. A take without a record (the Simple lane writes no
    record) has no geometry to honour, so its whole file is used, and a preview always
    needs `ffprobe` to know where a file ends.
    """
    parts, problems = [], []
    files = take_files(clips_dir)
    for clip in clips:
        clip = int(clip)
        record = newest_of([rec for rec in records if int(rec.get("clip", -1)) == clip])
        named = [item for item in files if item["clip"] == clip]
        if record:
            path = resolve_clip_mp4(clips_dir, clip, int(record.get("take", 0) or 0),
                                    str(record.get("mp4", "")),
                                    int(record.get("version", 0) or 0))
        else:
            path = named[-1]["path"] if named else ""
        if not path or not Path(path).is_file():
            problems.append(f"clip {clip} has no video in {clips_dir}")
            continue
        measured = probe_frames(path, fps)
        step = {key: int(record[key]) for key in ("frames", "context", "tail")
                if record and str(record.get(key, "")).lstrip("-").isdigit()}
        advance = step.get("frames", 0) - step.get("context", 0) - step.get("tail", 0)
        part = {"clip": clip, "take": int(record["take"]) if record else named[-1]["take"],
                "mp4": path, "name": Path(path).name, "created": (record or {}).get("created", ""),
                "context": step.get("context", 0), "tail": step.get("tail", 0),
                "planned_frames": step.get("frames", 0),
                "audio": probe_has_audio(path), "measured": measured}
        if not trim or advance <= 0:
            # No seam geometry to honour: the whole rendered file is the preview.
            if measured is None:
                problems.append(f"clip {clip}: cannot measure {Path(path).name}, install ffprobe")
                continue
            part.update({"frames": measured, "advance": measured, "drop_head": 0,
                         "window": (0, measured)})
        else:
            part.update({"frames": advance, "advance": advance, "drop_head": step["context"]})
        parts.append(part)
    problems += verify_parts(parts, {part["clip"]: part["measured"] for part in parts
                                     if part["measured"] is not None and "window" not in part})
    return parts, problems


def preview_name(clips: list[int], parts: list[dict], trim: bool) -> str:
    """Stable preview filename: the same clips and windows reuse one stitched file."""
    signature = json.dumps([[part["clip"], part["take"], part["mp4"], list(part["window"])]
                            for part in parts], sort_keys=True)
    digest = hashlib.sha1(signature.encode("utf-8")).hexdigest()[:10]
    first, last = min(clips), max(clips)
    return f"preview_{first:04d}-{last:04d}_{digest}{'_cut' if trim else '_whole'}.mp4"


def concat_command(parts: list[dict], out_path, fps: int = FPS, crf: int = 18,
                   preset: str = "veryfast", sample_rate: int = 44100) -> list[str]:
    """Join the part windows into one playable file, keeping each clip's own audio.

    Unlike the final cut the soundtrack is not the master song: a preview has to show
    what the model actually generated across a join, which is exactly what the assembled
    file hides by laying the song under everything.
    """
    if not parts:
        raise ValueError("there is nothing to stitch")
    command = ["ffmpeg", "-y", "-loglevel", "error"]
    for part in parts:
        command += ["-i", str(part["mp4"])]
    labels = []
    for index, part in enumerate(parts):
        start, end = part["window"]
        labels.append(f"[{index}:v]trim=start_frame={start}:end_frame={end},"
                      f"setpts=PTS-STARTPTS,fps={fps}[v{index}]")
        if part.get("audio"):
            labels.append(f"[{index}:a]atrim=start={start / float(fps):.6f}:end={end / float(fps):.6f},"
                          f"asetpts=PTS-STARTPTS,aresample={sample_rate},"
                          f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{index}]")
        else:
            labels.append(f"anullsrc=r={sample_rate}:cl=stereo,"
                          f"atrim=duration={(end - start) / float(fps):.6f}[a{index}]")
    stream = "".join(f"[v{index}][a{index}]" for index in range(len(parts)))
    labels.append(f"{stream}concat=n={len(parts)}:v=1:a=1[v][a]")
    command += ["-filter_complex", ";".join(labels), "-map", "[v]", "-map", "[a]",
                "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
                "-r", str(fps), "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                str(out_path)]
    return command
