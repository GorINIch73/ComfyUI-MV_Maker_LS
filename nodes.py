"""Music-video generation and seam nodes for MV Maker LS.

The seam nodes implement the plan in PLAN.md: a clip can be pinned to its
predecessor by handing over latent rows (`source_latent` of the required context
node) and to its successor by a native guide, so one clip can be re-rolled between
two neighbours that are already rendered. Which takes may serve as anchors is
decided in `seams.py`, which is torch-free and unit-tested.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import shutil
import subprocess
from pathlib import Path

import folder_paths

from . import seams
from .core import (MAX_THEME_BANKS, MAX_THEME_REFS, CONTEXT_RUNS, DEFAULT_HEAD_FRAMES,
                   DEFAULT_TAIL_FRAMES, block_plan, plan_notes, resolve_director_board)


CATEGORY = "conditioning/minimax/MV Maker LS"
SEAM_CATEGORY = "conditioning/minimax/MV Maker LS/seams"
PLAN_TYPE = "H3_STUDIO_PLAN_LS"


def _safe_name(value: str, fallback: str = "project") -> str:
    return seams.safe_name(value, fallback)


def _safe_relative_folder(value: str, fallback: str) -> Path:
    return seams.safe_relative_folder(value, fallback)


def _song_duration(master_audio) -> float:
    waveform = master_audio.get("waveform")
    rate = int(master_audio.get("sample_rate", 0))
    if waveform is None or rate <= 0 or getattr(waveform, "ndim", 0) != 3:
        raise ValueError("master_audio must contain waveform [B,C,L] and a valid sample rate")
    return int(waveform.shape[-1]) / rate


def _project_dirs(project_name: str, target_root: str) -> dict[str, Path]:
    return seams.project_dirs(folder_paths.get_output_directory(), project_name, target_root)


def plan_and_statuses(board_data: str, duration: float, project_name: str, target_root: str,
                      seam_lane: str = "simple", width: int = 0, height: int = 0):
    """Board -> frame plan plus per-clip take status.

    `link: auto` only needs to know whether a neighbour has been rendered at all, so the plan
    starts as one deterministic pass. Whether that take still matches the plan geometry is
    checked afterwards, and that answer feeds straight back into the geometry: a tail moves
    every later clip along the song and shortens the cut. So each pass drops the `auto` tails
    that leave a successor `stale` or push the cut short of the song
    (`seams.auto_tails_to_drop`) and replans; only tails are ever removed, so it converges.
    What survives is checked as an error instead of silently degrading into other timings: an
    explicit `chain` / `on` join still names the clip to render, and a board that cannot reach
    the end of the song is reported once, by the settled plan. A clip the board unlinked counts
    as unrendered, and a clip whose board entry names a file counts as rendered through it.
    """
    board = json.loads(board_data or "{}")
    if not isinstance(board, dict):
        raise ValueError("director board data must be an object")
    dirs = _project_dirs(project_name, target_root)
    records = seams.read_takes(dirs["takes"])
    links = seams.board_attachments(board)
    pins = board.get("pins", {}) or {}
    ready = seams.board_ready(links, records, dirs["clips"])
    # What the finished files really contribute to the cut. A rendered or attached clip's
    # interval is its own file's length, so every later clip sits on the song where that
    # footage really puts it instead of where this pass guessed it would be.
    measured = seams.measured_contributions(dirs["clips"], records, links, ready, pins=pins)
    # And where each take says it sits: a rendered clip holds both its length and its offset,
    # so an unrendered clip in front of it is planned to fill exactly the gap between them.
    starts = seams.recorded_placements(records, ready, pins, links)
    # A take whose recorded advance is shorter than its own generated run was saved with an
    # exact cut; its latent ends past the cut, so a successor cannot copy a head anchor.
    exact_takes = seams.exact_takes(records, ready, pins=pins, links=links)

    def plan_pass(dropped: set[int], speculative: bool) -> dict:
        return block_plan(board_data, duration, allow_chain=seam_lane == "chain",
                          ready=ready, no_tail=dropped, stop_at_board_end=speculative,
                          measured=measured, starts=starts, exact_takes=exact_takes)[1]

    dropped: set[int] = set()
    while True:
        plan = plan_pass(dropped, True)
        statuses = seams.build_statuses(plan, records, width, height, pins, links, dirs["clips"])
        demoted = seams.auto_tails_to_drop(plan, statuses, duration * seams.FPS) - dropped
        if not demoted:
            break
        dropped |= demoted
    plan = plan_pass(dropped, False)
    statuses = seams.build_statuses(plan, records, width, height, pins, links, dirs["clips"])
    seams.require_valid_anchors(plan, statuses)
    return plan, statuses, records


def _clip_plan(plan: dict, statuses: dict, clip: int, assignment: dict, project_name: str,
               target_root: str, width: int, height: int) -> dict:
    step = plan[clip]
    anchor_takes = {int(neighbour): statuses[neighbour]["take"]
                    for neighbour in (clip - 1, clip + 1)
                    if statuses.get(neighbour, {}).get("take") is not None}
    return {"clip": clip, "take": int(assignment.get("take", 1)), "step": step,
            "project": str(project_name), "target_root": str(target_root),
            "width": int(width or 0), "height": int(height or 0), "fps": seams.FPS,
            "prompt": str(assignment.get("prompt", "")), "status": statuses[clip],
            "anchor_takes": anchor_takes, "anchors": seams.anchor_paths(statuses, plan, clip),
            "neighbours": {str(other): other_step for other, other_step in plan.items()
                           if other in (clip - 1, clip + 1)}}


def _av_streams(latent):
    """Split a joint MiniMax H3 AV latent into its video and audio tensors."""
    samples = latent.get("samples") if isinstance(latent, dict) else latent
    if hasattr(samples, "unbind"):
        parts = list(samples.unbind())
    elif isinstance(samples, (tuple, list)):
        parts = list(samples)
    else:
        raise ValueError(f"expected a MiniMax H3 AV latent, got {type(samples).__name__}")
    if len(parts) < 2:
        raise ValueError("expected joint H3 video+audio latent streams")
    return parts[0], parts[1]


def _saved_latent_path(plan: dict, clip: int, take: int, version: int = 0) -> Path:
    return _project_dirs(plan["project"], plan["target_root"])["latents"] / \
        f"{seams.take_stem(clip, take, version)}.pt"


def _load_saved_latent(plan: dict, clip: int, take: int, path=None):
    """Rebuild a joint AV latent from a take sidecar, shape-checked against the plan."""
    import torch

    path = Path(str(path)) if path else _saved_latent_path(plan, clip, take)
    if not path.is_file():
        raise FileNotFoundError(f"{plan['project']}: no latent sidecar for clip {clip} take {take} "
                                f"({path.name}); the Chain lane has to render it first")
    payload = torch.load(path, map_location="cpu", weights_only=False)
    video, audio = payload["video"], payload["audio"]
    if int(video.shape[3]) * 16 not in (0, int(plan["height"])) or \
            int(video.shape[4]) * 16 not in (0, int(plan["width"])):
        raise ValueError(f"clip {clip} take {take} is {int(video.shape[4]) * 16}x{int(video.shape[3]) * 16}, "
                         f"but the plan renders {plan['width']}x{plan['height']}: that anchor is unusable")

    from comfy.nested_tensor import NestedTensor

    return {"samples": NestedTensor((video, audio)), "batch_index": [0]}


def _probe_video_size(path: Path) -> tuple[int, int]:
    if shutil.which("ffprobe") is None:
        return 0, 0
    try:
        report = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "json", str(path)],
            capture_output=True, text=True, check=True)
        stream = json.loads(report.stdout)["streams"][0]
        return int(stream.get("width", 0) or 0), int(stream.get("height", 0) or 0)
    except (subprocess.SubprocessError, KeyError, IndexError, ValueError, json.JSONDecodeError):
        return 0, 0


def _decode_clip_frames(path, count: int, width: int, height: int, from_end: bool = True):
    """Decode `count` RGB frames from a rendered clip, repeating the last one if short."""
    import torch

    path = Path(str(path))
    count = int(count)
    if count <= 0:
        return None
    if not path.is_file():
        raise FileNotFoundError(f"clip video not found: {path}")
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is required to recover seam anchor frames from a clip video")
    width, height = int(width or 0), int(height or 0)
    if width <= 0 or height <= 0:
        width, height = _probe_video_size(path)
    if width <= 0 or height <= 0:
        raise ValueError(f"cannot determine the frame size of {path}")

    filters = []
    total = seams.probe_frames(path, seams.FPS) if from_end else None
    if from_end and total:
        start = max(0, int(total) - count)
        if start:
            filters.append(f"select=gte(n\\,{start})")
    filters.append(f"scale={width}:{height}:flags=bicubic")
    command = ["ffmpeg", "-v", "error"]
    if from_end and not total:
        command += ["-sseof", f"-{max(0.5, (count + 2) / seams.FPS):.3f}"]
    command += ["-i", str(path), "-vf", ",".join(filters),
                "-frames:v", str(count), "-fps_mode", "passthrough",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    run = subprocess.run(command, capture_output=True)
    if run.returncode and b"fps_mode" in (run.stderr or b""):
        retry = [item for item in command]
        index = retry.index("-fps_mode")
        retry[index:index + 2] = ["-vsync", "0"]
        run = subprocess.run(retry, capture_output=True)
    if run.returncode:
        error = run.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"cannot decode clip frames from {path}: {error[:500]}")

    frame_bytes = width * height * 3
    available = len(run.stdout) // frame_bytes
    if available < 1:
        raise ValueError(f"{path} decoded no video frames")
    frames = torch.frombuffer(bytearray(run.stdout[:available * frame_bytes]),
                              dtype=torch.uint8).view(available, height, width, 3)
    frames = frames.to(torch.float32).div_(255.0)
    if from_end:
        frames = frames[-count:]
    if int(frames.shape[0]) < count:
        pad = count - int(frames.shape[0])
        frames = torch.cat([frames, frames[-1:].repeat(pad, 1, 1, 1)], dim=0)
    return frames[:count]


_FALLBACK_VAE = None


def _resolve_video_vae(vae):
    """Explicit VAE input, or the H3 video VAE from the vae folder on older graphs."""
    global _FALLBACK_VAE
    if vae is not None:
        return vae
    if _FALLBACK_VAE is not None:
        return _FALLBACK_VAE
    try:
        import comfy.sd
        import comfy.utils
    except Exception:
        return None
    names = list(folder_paths.get_filename_list("vae"))
    candidates = [name for name in names
                  if "minimax" in name.lower() and "video" in name.lower()]
    if not candidates:
        candidates = [name for name in names
                      if "h3" in name.lower() and "video" in name.lower()]
    if not candidates:
        return None
    candidates.sort(key=lambda name: (0 if "fp16" in name.lower() else 1, name))
    try:
        path = folder_paths.get_full_path("vae", candidates[0])
        if not path:
            return None
        sd, metadata = comfy.utils.load_torch_file(path, return_metadata=True)
        loaded = comfy.sd.VAE(sd=sd, metadata=metadata)
        loaded.throw_exception_if_invalid()
        _FALLBACK_VAE = loaded
        return loaded
    except Exception:
        return None


def _encode_frames(vae, frames):
    if vae is None:
        raise ValueError("no latent sidecar and no video VAE: connect H3 VIDEO VAE to the "
                         "SEAM ANCHORS OF THIS CLIP vae input, or install its VAE file")
    video = vae.encode(frames)
    if getattr(video, "ndim", 0) == 4:
        video = video.unsqueeze(0)
    if getattr(video, "ndim", 0) != 5:
        raise ValueError(f"the video VAE returned {type(video).__name__}, expected a [B,C,T,H,W] latent")
    return video


def _joint_av_latent(video):
    import torch
    from comfy.nested_tensor import NestedTensor

    audio = torch.zeros((int(video.shape[0]), 1, 2, 1),
                        device=video.device, dtype=video.dtype)
    return {"samples": NestedTensor((video, audio)), "batch_index": [0]}


def _frames_anchor_latent(clip_plan: dict, clip: int, step: dict, mp4, vae,
                          successor: dict | None = None, from_end: bool = True):
    """Rebuild a missing latent sidecar from the rendered clip's own frames.

    Head anchors take the clip's last `context` frames (the frames at the join); tail
    anchors take the successor's first `tail` frames after its own head anchor.
    """
    mp4 = str(mp4 or "")
    if not mp4 or not Path(mp4).is_file():
        raise FileNotFoundError(
            f"{clip_plan['project']}: clip {clip} has no latent sidecar and no clip video "
            f"({mp4 or 'none'}) to recover anchor frames from")
    count = int(step["tail"] if not from_end else step["context"])
    frames = _decode_clip_frames(mp4, count, clip_plan.get("width", 0),
                                 clip_plan.get("height", 0), from_end=from_end)
    vae = _resolve_video_vae(vae)
    video = _encode_frames(vae, frames)
    if from_end:
        expected = seams.video_latent_t(count) if seams.is_legal_run(count) \
            else seams.latent_steps_for_frames(count)
        if int(video.shape[2]) != expected:
            raise ValueError(f"clip {clip}: {count} fallback frames encoded to {int(video.shape[2])} "
                             f"video latent steps, expected {expected}")
        return _joint_av_latent(video)
    expected = seams.latent_steps_for_frames(count)
    if int(video.shape[2]) != expected:
        raise ValueError(f"clip {clip}: {count} fallback tail frames encoded to {int(video.shape[2])} "
                         f"video latent steps, expected {expected}")
    lead = int(seams.video_latent_t(int((successor or {}).get("context", 0) or 0))) \
        if int((successor or {}).get("context", 0) or 0) else 0
    if lead:
        import torch
        pad = torch.zeros((int(video.shape[0]), int(video.shape[1]), lead,
                           int(video.shape[3]), int(video.shape[4])),
                          device=video.device, dtype=video.dtype)
        video = torch.cat([pad, video], dim=2)
    return _joint_av_latent(video)


class MiniMaxH3SimpleDirectorLS:
    EMPTY_BOARD = json.dumps({"version": 1, "default": {"theme": 1, "prompt": "", "seed": 0, "take": 1}, "clips": {}}, separators=(",", ":"))

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "master_audio": ("AUDIO",),
            "selected_clip": ("INT", {"default": 1, "min": 1, "max": 9999, "step": 1}),
            "project_name": ("STRING", {"default": "My Music Video"}),
            "board_data": ("STRING", {"default": cls.EMPTY_BOARD, "multiline": True, "dynamicPrompts": False}),
            "song_filename": ("STRING", {"default": ""}),
        }, "optional": {
            **{f"theme_{i}": ("H3_STUDIO_THEME_LS", {"lazy": True}) for i in range(1, MAX_THEME_BANKS + 1)},
            # Plain text, not a combo: an old board saved before the seam lane existed
            # leaves a stale value at this widget index, and a combo would then refuse
            # to queue at all. Anything but "chain" means the Simple lane.
            "seam_lane": ("STRING", {"default": "simple"}),
            "target_root": ("STRING", {"default": seams.OUTPUT_ROOT}),
            "canvas_width": ("INT", {"forceInput": True}),
            "canvas_height": ("INT", {"forceInput": True}),
        }}

    RETURN_TYPES = ("INT", "FLOAT", "INT", "STRING", "INT", "INT", "STRING", "H3_STUDIO_THEME_LS",
                    "STRING", "INT", "INT", "INT", "INT", "STRING", "INT", PLAN_TYPE, "STRING")
    RETURN_NAMES = ("selected_clip", "clip_start_seconds", "generation_frames", "clip_prompt",
                    "seed", "take_number", "project_name", "reference_bank", "timeline_summary",
                    "context_frames", "tail_frames", "advance_frames", "block_id",
                    "clip_status", "coverage_frames", "clip_plan", "target_root")
    FUNCTION = "direct"
    CATEGORY = CATEGORY

    def _plan(self, master_audio, board_data, selected_clip, project_name="My Music Video",
              target_root=seams.OUTPUT_ROOT, seam_lane="simple", canvas_width=0, canvas_height=0):
        duration = _song_duration(master_audio)
        seam_lane = str(seam_lane).strip().lower() or "simple"
        plan, statuses, _ = plan_and_statuses(board_data, duration, project_name, target_root,
                                              seam_lane, canvas_width, canvas_height)
        selected = max(1, min(int(selected_clip), len(plan)))
        # The live preview decodes the sampler's latent; tell it which frames the finished
        # take will keep so the clip shown while sampling has the final take's length.
        try:
            try:
                from .live_preview import note_trim
            except ImportError:
                from live_preview import note_trim
            step = plan[selected]
            note_trim(step["context"], step["tail"], clip=selected,
                      drop_tail=step.get("drop_tail", 0))
        except Exception:
            pass
        return duration, plan, statuses, selected, resolve_director_board(board_data, selected)

    def check_lazy_status(self, master_audio, selected_clip, project_name, board_data,
                          song_filename, **kwargs):
        _, _, _, _, assignment = self._plan(
            master_audio, board_data, selected_clip, str(project_name),
            str(kwargs.get("target_root", seams.OUTPUT_ROOT)), str(kwargs.get("seam_lane", "simple")))
        name = f"theme_{assignment['theme']}"
        return [name] if kwargs.get(name) is None else []

    def direct(self, master_audio, selected_clip, project_name, board_data, song_filename,
               seam_lane="simple", target_root=seams.OUTPUT_ROOT, canvas_width=0, canvas_height=0, **kwargs):
        duration, plan, statuses, selected, assignment = self._plan(
            master_audio, board_data, selected_clip, str(project_name), str(target_root),
            str(seam_lane), canvas_width, canvas_height)
        slot = assignment["theme"]
        bank = kwargs.get(f"theme_{slot}")
        if bank is None:
            raise ValueError(f"clip {selected} is assigned to unconnected reference bank {slot}")
        step = plan[selected]
        start, end = step["start_seconds"], min(duration, step["start_seconds"] + step["seconds"])
        coverage = sum(item["advance"] for item in plan.values())
        status = statuses[selected]
        # The two ways the run can differ from what was asked for: the file on disk says how
        # long the clip really is, and the anchors say how much of the run they had to give up.
        measured = f", take measures {step['measured']}f" if step["measured"] else ""
        trimmed = (f", anchors gave back {step['anchor_trim']}f "
                   f"(head {step['context']}, tail {step['tail']})") if step["anchor_trim"] else ""
        pinned = (f", pinned to the finished clip {selected + 1} ({step['clamped']:+d}f)"
                  if step["clamped"] else "")
        summary = (f"{song_filename or 'Song'}: {duration:.3f}s -> {len(plan)} clips, "
                   f"{coverage} frames ({coverage / seams.FPS:.3f}s) of cut. "
                   f"Selected clip {selected}, {start:.3f}-{end:.3f}s, "
                   f"{step['frames']} H3 frames ({step['seconds']:.6f}s), "
                   f"block {step['block']}, head {step['context']}, tail {step['tail']}, "
                   f"new {step['advance']}{measured}{trimmed}{pinned}, "
                   f"bank {slot} ({bank.get('name', slot)}), "
                   f"take {assignment['take']}, status {status['status']}, "
                   f"file {Path(status.get('mp4') or 'none').name}")
        notes = plan_notes(plan)
        if notes:
            summary += "\n" + "\n".join(notes)
        return (selected, start, step["frames"], assignment["prompt"], assignment["seed"],
                assignment["take"], str(project_name), bank, summary,
                step["context"], step["tail"], step["advance"], step["block"],
                status["status"], coverage,
                _clip_plan(plan, statuses, selected, assignment, project_name, target_root,
                           canvas_width, canvas_height),
                str(target_root))


class MiniMaxH3SimpleReferenceBankLS:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"theme_name": ("STRING", {"default": "Location 1"})},
                "optional": {f"ref_image_{i}": ("IMAGE",) for i in range(1, MAX_THEME_REFS + 1)}}

    RETURN_TYPES = ("H3_STUDIO_THEME_LS",)
    RETURN_NAMES = ("reference_bank",)
    FUNCTION = "build"
    CATEGORY = CATEGORY

    def build(self, theme_name, **kwargs):
        return ({"name": str(theme_name),
                 "images": [kwargs.get(f"ref_image_{i}") for i in range(1, MAX_THEME_REFS + 1)]},)


class MiniMaxH3SimpleReferenceToVideoLS:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "reference_bank": ("H3_STUDIO_THEME_LS",), "clip": ("CLIP",),
            "vae": ("VAE",), "audio_vae": ("VAE",),
            "prompt": ("STRING", {"forceInput": True}),
            "width": ("INT", {"forceInput": True}),
            "height": ("INT", {"forceInput": True}),
            "length": ("INT", {"forceInput": True}),
            "ref_image_size": (["match", "max"], {"default": "match"}),
        }}

    RETURN_TYPES = ("CONDITIONING", "LATENT")
    RETURN_NAMES = ("positive", "LATENT")
    FUNCTION = "encode"
    CATEGORY = CATEGORY

    def encode(self, reference_bank, clip, vae, audio_vae, prompt, width, height, length, ref_image_size="match"):
        from comfy_extras.nodes_minimax_h3 import MiniMaxH3ReferenceToVideo

        images = list(reference_bank.get("images") or [])[:MAX_THEME_REFS]
        # Preserve image order; the native encoder assigns Picture 1, Picture 2,
        # etc. to populated sockets in exactly this order, just as before.
        refs = {f"ref_image_{i}": img for i, img in enumerate(images) if img is not None}
        return MiniMaxH3ReferenceToVideo.execute(
            clip=clip, vae=vae, audio_vae=audio_vae, prompt=prompt,
            width=width, height=height, length=length, ref_image_size=ref_image_size,
            ref_images=refs,
        ).result


class MiniMaxH3StudioTakeFilenamePrefixLS:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "project_name": ("STRING", {"default": "My Music Video"}),
                "clip_number": ("INT", {"default": 1, "min": 1, "max": 9999}),
                "take_number": ("INT", {"default": 1, "min": 1, "max": 9999}),
                "target_root": ("STRING", {"default": seams.OUTPUT_ROOT}),
            }
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("filename_prefix", "clips_folder")
    FUNCTION = "build"
    CATEGORY = "conditioning/minimax/H3 Music Video Studio LS"

    def build(self, project_name, clip_number, take_number, target_root):
        root = _safe_relative_folder(target_root, seams.OUTPUT_ROOT)
        folder = root / _safe_name(project_name) / "clips"
        stem = seams.take_stem(clip_number, take_number)
        return ((folder / stem).as_posix(), str((Path(folder_paths.get_output_directory()) / folder).resolve()))


def _cropped_latent(latent, steps: int):
    """Hand the context node a latent that ends at the join, so the rows it copies off
    its tail are the frames before the join and its phase check stays satisfied."""
    from comfy.nested_tensor import NestedTensor

    video, audio = _av_streams(latent)
    if int(video.shape[2]) < steps:
        raise ValueError(f"the source latent has {int(video.shape[2])} video steps, "
                         f"the join sits after {steps} of them")
    return {"samples": NestedTensor((video[:, :, :steps], audio)), "batch_index": [0]}


class MiniMaxH3LsSeamLatents:
    """Load both anchors of the selected clip: the predecessor's latent for the head
    and the successor's latent for the tail guide. Unanchored sides stay empty, so one
    node covers first-of-block, middle and last-of-block clips without rewiring."""

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"clip_plan": (PLAN_TYPE,)},
                "optional": {"vae": ("VAE",)}}

    RETURN_TYPES = ("LATENT", "LATENT", "INT", "INT", "INT", "STRING")
    RETURN_NAMES = ("previous_latent", "next_latent", "context_length", "anchor_clip",
                    "anchor_next_clip", "seam_report")
    FUNCTION = "load"
    CATEGORY = SEAM_CATEGORY

    def load(self, clip_plan, vae=None):
        step, clip = clip_plan["step"], clip_plan["clip"]
        neighbours = clip_plan.get("neighbours") or {}
        takes = clip_plan.get("anchor_takes") or {}
        anchors = clip_plan.get("anchors") or {}
        report, previous, following = [], None, None
        anchor_clip = clip - 1 if step["context"] > 0 else 0
        if anchor_clip:
            take = int(takes.get(anchor_clip, 0))
            if take <= 0:
                raise ValueError(f"clip {clip} needs clip {anchor_clip}'s take as its head anchor, "
                                 "but no ready take is recorded for it")
            source = neighbours.get(str(anchor_clip)) or step
            crop = seams.source_crop(source["frames"], source["tail"])
            path = anchors.get("prev_latent") or None
            latent = None
            try:
                latent = _load_saved_latent(clip_plan, anchor_clip, take, path)
            except FileNotFoundError:
                latent = None
            if latent is not None:
                previous = _cropped_latent(latent, crop["latent_steps"])
                report.append(f"head {step['context']} from clip {anchor_clip} take {take}, "
                              f"source cut to {crop['frames']} frames")
            else:
                previous = _frames_anchor_latent(
                    clip_plan, anchor_clip, step, anchors.get("prev_mp4"), vae, from_end=True)
                report.append(f"head {step['context']} from clip {anchor_clip} frames "
                              "(latent sidecar missing)")
        anchor_next = clip + 1 if step["tail"] > 0 else 0
        if anchor_next:
            take = int(takes.get(anchor_next, 0))
            if take <= 0:
                raise ValueError(f"clip {clip} needs clip {anchor_next}'s take as its tail guide, "
                                 "but no ready take is recorded for it")
            path = anchors.get("next_latent") or None
            latent = None
            try:
                latent = _load_saved_latent(clip_plan, anchor_next, take, path)
            except FileNotFoundError:
                latent = None
            if latent is not None:
                following = latent
                report.append(f"tail {step['tail']} from clip {anchor_next} take {take}")
            else:
                following = _frames_anchor_latent(
                    clip_plan, anchor_next, step, anchors.get("next_mp4"), vae,
                    successor=neighbours.get(str(anchor_next)), from_end=False)
                report.append(f"tail {step['tail']} from clip {anchor_next} frames "
                              "(latent sidecar missing)")
        return (previous, following, step["context"] if anchor_clip else 0, anchor_clip, anchor_next,
                f"clip {clip}: " + (", ".join(report) if report else "hard cut"))


class MiniMaxH3LsClipLatentSave:
    """Persist the sampled latent of one clip plus its take record.

    The record is what lets the next job anchor on this take, and what later marks it
    `stale` when the plan geometry moves under it.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"clip_plan": (PLAN_TYPE,), "latent": ("LATENT",)}}

    RETURN_TYPES = ("LATENT", "STRING", "STRING")
    RETURN_NAMES = ("latent", "latent_path", "take_report")
    FUNCTION = "save"
    CATEGORY = SEAM_CATEGORY

    def save(self, clip_plan, latent):
        import torch

        step, clip, take = clip_plan["step"], clip_plan["clip"], clip_plan["take"]
        dirs = _project_dirs(clip_plan["project"], clip_plan["target_root"])
        dirs["latents"].mkdir(parents=True, exist_ok=True)
        video, audio = _av_streams(latent)
        version = seams.next_clip_version(dirs["clips"], clip, take)
        stem = seams.take_stem(clip, take, version)
        target = dirs["latents"] / f"{stem}.pt"
        temp = target.with_suffix(".pt.tmp")
        torch.save({"video": video.detach().cpu().clone(), "audio": audio.detach().cpu().clone()}, temp)
        temp.replace(target)
        record = seams.make_take_record(
            clip, take, step,
            int(clip_plan["width"]) or int(video.shape[4]) * 16,
            int(clip_plan["height"]) or int(video.shape[3]) * 16,
            str(target), (dirs["clips"] / stem).as_posix(), clip_plan.get("prompt", ""),
            datetime.datetime.now().isoformat(timespec="seconds"), clip_plan["fps"],
            version=version)
        seams.write_take(dirs["takes"], record)
        return (latent, str(target), f"{stem}: {step['frames']} frames at {step['start_frame']}, "
                                     f"anchors {step['context']}+{step['tail']}")


class MiniMaxH3LsTailGuide:
    """Anchor the successor clip's head inside the target clip as a native guide.

    Guides are conditioning segments on their own temporal grid, so an arbitrary offset
    is legal and the target's own frames there stay generated; they are dropped from the
    cut by the seam trim, which is why this node books nothing else.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"clip_plan": (PLAN_TYPE,), "positive": ("CONDITIONING",),
                             "next_latent": ("LATENT",)},
                "optional": {"target_latent": ("LATENT",)}}

    RETURN_TYPES = ("CONDITIONING", "INT", "STRING")
    RETURN_NAMES = ("positive", "guide_frame", "guide_report")
    FUNCTION = "apply"
    CATEGORY = SEAM_CATEGORY

    def apply(self, clip_plan, positive, next_latent, target_latent=None):
        import node_helpers

        step = clip_plan["step"]
        if step["tail"] <= 0 or next_latent is None:
            return (positive, 0, "no tail guide")
        successor = (clip_plan.get("neighbours") or {}).get(str(clip_plan["clip"] + 1), {})
        guide = seams.guide_window(step["frames"], step["tail"], successor.get("context", 0))
        source, _ = _av_streams(next_latent)
        last_row = guide["source_row_start"] + guide["latent_steps"]
        if int(source.shape[2]) < last_row:
            raise ValueError(f"the successor latent holds {int(source.shape[2])} video steps, "
                             f"the guide needs rows {guide['source_row_start']}..{last_row}")
        rows = source[:, :, guide["source_row_start"]:last_row]
        if target_latent is not None:
            target, _ = _av_streams(target_latent)
            rows = rows.to(device=target.device, dtype=target.dtype)
        keyframes = list(positive[0][1].get("minimax_keyframes", []))
        keyframes.append({"resolved_frame_index": guide["resolved_frame_index"], "latent": rows})
        return (node_helpers.conditioning_set_values(positive, {"minimax_keyframes": keyframes}),
                guide["resolved_frame_index"],
                f"guide {guide['frames']} frames ({guide['latent_steps']} steps) at target "
                f"frame {guide['resolved_frame_index']}")

class MiniMaxH3LsSeamFrames:
    """Decoded-frame head anchor: the frames that end at the join with the predecessor.

    The alternative to the latent path, for takes that have no latent sidecar (a clip
    rendered by the Simple lane) or whose predecessor tail puts the join off the latent
    grid: the context node re-encodes these frames, which costs one VAE pass and has no
    phase constraint. Feed the full decoded span of the predecessor, not a trimmed one.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"clip_plan": (PLAN_TYPE,), "images": ("IMAGE",)}}

    RETURN_TYPES = ("IMAGE", "INT", "STRING")
    RETURN_NAMES = ("source_frames", "context_length", "anchor_report")
    FUNCTION = "anchor"
    CATEGORY = SEAM_CATEGORY

    def anchor(self, clip_plan, images):
        step, clip = clip_plan["step"], clip_plan["clip"]
        source = (clip_plan.get("neighbours") or {}).get(str(clip - 1))
        if step["context"] <= 0 or source is None:
            return (images, 0, "no head anchor")
        window = seams.frames_anchor_slice(source["frames"], step["context"], source["tail"])
        if int(images.shape[0]) < window["frame_end"]:
            raise ValueError(f"the decoded take of clip {clip - 1} has {int(images.shape[0])} frames, "
                             f"but its join sits at frame {window['frame_end']}")
        return (images[window["frame_start"]:window["frame_end"]], step["context"],
                f"head anchor from decoded frames {window['frame_start']}..{window['frame_end']} "
                f"of clip {clip - 1}")


class MiniMaxH3LsSeamTrim:
    """Cut both anchors out of the rendered clip, picture and sound together.

    Trimming the images only would leave the audio `context` frames longer than the
    video, which pushes the whole soundtrack ahead of the picture by that much at
    every join. Both stream bounds come from absolute frame numbers, so rounding
    never accumulates down a chain.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"clip_plan": (PLAN_TYPE,), "images": ("IMAGE",)},
                "optional": {"audio": ("AUDIO",)}}

    RETURN_TYPES = ("IMAGE", "AUDIO", "INT", "STRING")
    RETURN_NAMES = ("images", "audio", "kept_frames", "trim_report")
    FUNCTION = "trim"
    CATEGORY = SEAM_CATEGORY
    def trim(self, clip_plan, images, audio=None):
        step = clip_plan["step"]
        rate = int((audio or {}).get("sample_rate", 0))
        drop_tail = max(0, int(step.get("drop_tail", 0) or 0))
        window = seams.trim_window(int(images.shape[0]), step["context"], step["tail"],
                                   rate or 1, clip_plan["fps"], drop_tail=drop_tail)
        kept = images[window["frame_start"]:window["frame_end"]]
        trimmed = None
        if audio is not None and rate:
            trimmed = {"waveform": audio["waveform"][..., window["sample_start"]:window["sample_end"]],
                       "sample_rate": rate}
        return (kept, trimmed, window["frames"],
                f"kept {window['frames']} of {images.shape[0]} frames "
                f"(dropped {step['context']} head, {step['tail']} tail"
                + (f", {drop_tail} exact-cut" if drop_tail else "") + ")")


class MiniMaxH3LsAssembly:
    """Write the assembly manifest over every planned clip that has a ready take."""

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "master_audio": ("AUDIO",),
            "board_data": ("STRING", {"default": MiniMaxH3SimpleDirectorLS.EMPTY_BOARD,
                                      "multiline": True, "dynamicPrompts": False}),
            "project_name": ("STRING", {"default": "My Music Video"}),
            "target_root": ("STRING", {"default": seams.OUTPUT_ROOT}),
            "song_path": ("STRING", {"default": ""}),
            "seam_lane": (["simple", "chain"], {"default": "chain"}),
        }, "optional": {"canvas_width": ("INT", {"forceInput": True}),
                        "canvas_height": ("INT", {"forceInput": True})}}

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("manifest_path", "assembly_report")
    FUNCTION = "build"
    CATEGORY = SEAM_CATEGORY

    def build(self, master_audio, board_data, project_name, target_root, song_path,
              seam_lane="chain", canvas_width=0, canvas_height=0):
        duration = _song_duration(master_audio)
        plan, statuses, _ = plan_and_statuses(board_data, duration, project_name, target_root,
                                              seam_lane, canvas_width, canvas_height)
        parts = seams.assembly_plan(plan, statuses, int(round(duration * seams.FPS)))
        dirs = _project_dirs(project_name, target_root)
        for part in parts:
            part["mp4"] = seams.resolve_clip_mp4(dirs["clips"], part["clip"], part["take"],
                                                 part["mp4"], part.get("version", 0))
            if not part["mp4"]:
                raise ValueError(f"clip {part['clip']} take {part['take']} has no MP4 in {dirs['clips']}")
        path = seams.write_manifest(dirs["project"] / "assembly_manifest.json",
                                    _safe_name(project_name), parts, song_path, seams.FPS)
        return (str(path), f"{len(parts)} parts, {sum(part['frames'] for part in parts)} frames -> {path}")


class MiniMaxH3LsClipPlayerLS:
    """Independent preview surface: one clip, a clip's cut window, or a stitched group.

    It reads the project folder from disk and needs no connections, so it can sit beside
    the Clip Director while the board keeps changing. The stitched form uses the same
    seam windows as `tools/assemble.py`, which is what makes the join itself judgeable;
    its soundtrack is the generated audio of the parts, not the master song, because the
    finished cut always hides what the model actually sang across a seam.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "project_name": ("STRING", {"default": "My Music Video"}),
            "target_root": ("STRING", {"default": seams.OUTPUT_ROOT})}}

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("clip_report",)
    FUNCTION = "report"
    CATEGORY = CATEGORY

    def report(self, project_name, target_root):
        dirs = _project_dirs(project_name, target_root)
        files = seams.take_files(dirs["clips"])
        records = seams.read_takes(dirs["takes"])
        clips = sorted({item["clip"] for item in files if item["clip"]})
        return (f"{dirs['clips']}: {len(files)} videos in {len(clips)} clips, "
                f"{len(records)} take records",)


def _media_content_type(path: Path) -> str:
    return {".mp4": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
            ".webm": "video/webm"}.get(path.suffix.lower(), "application/octet-stream")


def media_file(raw: str) -> Path | None:
    """A clip or preview video inside the ComfyUI output folder, or None."""
    root = Path(folder_paths.get_output_directory()).resolve()
    candidate = Path(str(raw).strip())
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        found = candidate.resolve()
    except OSError:
        return None
    if root not in found.parents or found.suffix.lower() not in seams.CLIP_FILE_SUFFIXES:
        return None
    return found if found.is_file() else None


async def _media_response(request, path: Path):
    """Serve a video with byte ranges, so the player can scrub to a seam."""
    from aiohttp import web

    size = path.stat().st_size
    headers = {"Accept-Ranges": "bytes", "Content-Type": _media_content_type(path)}
    spec = str(request.headers.get("Range", "")).strip()
    if not spec.startswith("bytes="):
        return web.FileResponse(str(path), headers=headers)
    start_text, _, end_text = spec[6:].split(",", 1)[0].strip().partition("-")
    start = int(start_text) if start_text.isdigit() else 0
    end = int(end_text) if end_text.isdigit() else size - 1
    end = min(end, size - 1)
    if start >= size or start > end:
        return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
    if not start_text:  # `bytes=-N` is the last N bytes.
        start = max(0, size - end)
        end = size - 1
    response = web.StreamResponse(status=206, headers={
        **headers, "Content-Length": str(end - start + 1), "Content-Range": f"bytes {start}-{end}/{size}"})
    await response.prepare(request)
    with path.open("rb") as handle:
        handle.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            chunk = handle.read(min(1 << 20, remaining))
            if not chunk:
                break
            await response.write(chunk)
            remaining -= len(chunk)
    await response.write_eof()
    return response


def clip_folder_listing(project: str, target_root: str) -> dict:
    """Everything on disk for one project: clip videos, take records, folder location."""
    dirs = _project_dirs(project, target_root)
    output_root = Path(folder_paths.get_output_directory()).resolve()
    clips_dir = dirs["clips"].resolve()
    subfolder = ""
    if output_root in clips_dir.parents:
        subfolder = clips_dir.relative_to(output_root).as_posix()
    takes = []
    for record in seams.read_takes(dirs["takes"]):
        if not str(record.get("clip", "")).lstrip("-").isdigit():
            continue
        frames, context, tail = (int(record.get(key, 0) or 0)
                                 for key in ("frames", "context", "tail"))
        takes.append({"clip": int(record["clip"]), "take": int(record.get("take", 0) or 0),
                      "version": int(record.get("version", 0) or 0),
                      "created": str(record.get("created", "")), "frames": frames,
                      "context": context, "tail": tail, "advance": frames - context - tail,
                      "start_frame": int(record.get("start_frame", 0) or 0),
                      "width": int(record.get("width", 0) or 0),
                      "height": int(record.get("height", 0) or 0),
                      "mp4": str(record.get("mp4", "")), "latent": bool(record.get("latent"))})
    files = []
    for item in seams.take_files(clips_dir):
        stamp = datetime.datetime.fromtimestamp(item["stamp"]).isoformat(timespec="seconds")
        files.append({**item, "created": stamp})
    return {"project": str(project), "clips_dir": str(clips_dir), "subfolder": subfolder,
            "exists": clips_dir.is_dir(), "files": files, "takes": takes}


def register_routes() -> None:
    """Geometry/status for the board badges, plus the clip folder and preview for the player."""
    try:
        from server import PromptServer
    except Exception:
        return

    routes = PromptServer.instance.routes
    preview_lock = asyncio.Lock()

    @routes.post("/mvls_ls/status")
    async def mvls_status(request):
        from aiohttp import web

        # The board carries every clip prompt and easily outgrows aiohttp's request-line
        # limit, so it travels in a POST body instead of the query string.
        try:
            payload = await request.json()
        except (json.JSONDecodeError, TypeError) as error:
            return web.json_response({"error": f"the status request could not be read: {error}"},
                                     status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "the status request must be a JSON object"}, status=400)
        try:
            duration = float(payload.get("song_seconds", "0") or 0)
            plan, statuses, _ = plan_and_statuses(
                str(payload.get("board", "")), duration,
                str(payload.get("project", "My Music Video")),
                str(payload.get("target_root", seams.OUTPUT_ROOT)),
                str(payload.get("seam_lane", "chain")),
                int(float(payload.get("width", "0") or 0)),
                int(float(payload.get("height", "0") or 0)))
        except (ValueError, TypeError, json.JSONDecodeError) as error:
            return web.json_response({"error": str(error)}, status=400)
        return web.json_response({
            "song_seconds": duration,
            "context_runs": list(CONTEXT_RUNS),
            "default_anchors": [DEFAULT_HEAD_FRAMES, DEFAULT_TAIL_FRAMES],
            "coverage_frames": sum(step["advance"] for step in plan.values()),
            # The exact seconds each clip's own interval delivers, measured from its take when
            # one exists: the board writes them back so what is typed is what is rendered.
            "fit": {str(clip): round(step["advance"] / seams.FPS, 6)
                    for clip, step in plan.items()},
            "clips": {str(clip): {**step, "clip_status": statuses[clip]}
                      for clip, step in plan.items()},
        })

    @routes.get("/mvls_ls/clips")
    async def mvls_clips(request):
        from aiohttp import web

        query = request.query
        return web.json_response(clip_folder_listing(
            query.get("project", "My Music Video"), query.get("target_root", seams.OUTPUT_ROOT)))

    @routes.get("/mvls_ls/media")
    async def mvls_media(request):
        from aiohttp import web

        path = media_file(request.query.get("path", ""))
        if path is None:
            return web.Response(status=404, text="not a video inside the output folder")
        return await _media_response(request, path)

    @routes.post("/mvls_ls/preview")
    async def mvls_preview(request):
        from aiohttp import web

        try:
            payload = await request.json()
        except (json.JSONDecodeError, TypeError) as error:
            return web.json_response({"error": f"the preview request could not be read: {error}"},
                                     status=400)
        clips = [int(item) for item in (payload.get("clips") or [])
                 if str(item).strip().lstrip("-").isdigit()]
        trim = bool(payload.get("trim", True))
        if not clips:
            return web.json_response({"error": "no clips were selected"}, status=400)
        dirs = _project_dirs(str(payload.get("project", "My Music Video")),
                             str(payload.get("target_root", seams.OUTPUT_ROOT)))
        records = seams.read_takes(dirs["takes"])
        parts, problems = await asyncio.to_thread(
            seams.preview_parts, dirs["clips"], records, clips, trim)
        if problems:
            return web.json_response({"error": "; ".join(problems), "parts": parts}, status=400)
        target = dirs["assembled"] / seams.preview_name(clips, parts, trim)
        if not target.is_file():
            if shutil.which("ffmpeg") is None:
                return web.json_response({"error": "ffmpeg is not installed: the preview cannot be stitched"},
                                         status=500)
            async with preview_lock:
                if not target.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    temp = target.with_name(f".{target.stem}.tmp.mp4")
                    run = await asyncio.to_thread(
                        subprocess.run, seams.concat_command(parts, temp),
                        capture_output=True, text=True)
                    if run.returncode:
                        temp.unlink(missing_ok=True)
                        return web.json_response(
                            {"error": (run.stderr or run.stdout or "ffmpeg failed").strip()[:2000]},
                            status=500)
                    temp.replace(target)
        return web.json_response({"name": target.name, "path": str(target), "parts": parts,
                                  "frames": sum(int(part["advance"]) for part in parts)})


register_routes()


NODE_CLASS_MAPPINGS = {cls.__name__: cls for cls in (
    MiniMaxH3SimpleDirectorLS, MiniMaxH3SimpleReferenceBankLS,
    MiniMaxH3SimpleReferenceToVideoLS, MiniMaxH3StudioTakeFilenamePrefixLS,
    MiniMaxH3LsSeamLatents, MiniMaxH3LsClipLatentSave, MiniMaxH3LsTailGuide,
    MiniMaxH3LsSeamTrim, MiniMaxH3LsSeamFrames, MiniMaxH3LsAssembly, MiniMaxH3LsClipPlayerLS)}
NODE_DISPLAY_NAME_MAPPINGS = {
    "MiniMaxH3SimpleDirectorLS": "H3 Simple — Clip Director",
    "MiniMaxH3SimpleReferenceBankLS": "H3 Simple — Reference Bank (images only)",
    "MiniMaxH3SimpleReferenceToVideoLS": "H3 Simple — Encode Selected References & Prompt",
    "MiniMaxH3StudioTakeFilenamePrefixLS": "H3 Studio — Clip / Take Filename",
    "MiniMaxH3LsSeamLatents": "H3 LS — Seam Latents (both anchors)",
    "MiniMaxH3LsClipLatentSave": "H3 LS — Save Clip Latent & Take Record",
    "MiniMaxH3LsTailGuide": "H3 LS — Tail Guide (pin the next clip)",
    "MiniMaxH3LsSeamFrames": "H3 LS — Seam Frames (decoded head anchor)",
    "MiniMaxH3LsSeamTrim": "H3 LS — Seam Trim (video + audio)",
    "MiniMaxH3LsAssembly": "H3 LS — Assembly Manifest",
    "MiniMaxH3LsClipPlayerLS": "H3 LS — Clip Player (clip / group preview)",
}
