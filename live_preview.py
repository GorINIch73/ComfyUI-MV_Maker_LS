"""Per-step H3 live preview: the sampler's current estimate as a short silent MP4.

ComfyUI's own live preview decodes one still per step. That is not enough to judge a
take, so this hook instead decodes the whole video latent on H3's frame grid and encodes
it as a small clip: every latent step becomes a picture held for exactly the frames that
step covers (1, 4, 4, 4, 4 repeating), so the clip has the take's own length at 24 fps and
shows the shot forming from the first cloud of noise. The player receives it as
`mvls.h3.live` while the sampler still runs, and the run can be interrupted at any step.

Installed by patching `latent_preview.prepare_callback` for MiniMax H3 latent formats only.
Decoding uses the latent format's RGB factors and needs no approximator model (the
`taeh3` files in the wild are sometimes decoder-only, which core's VIDEO_TAES path loads
as a full VAE and crashes). Encoding runs on a worker thread with the newest step winning,
so sampling never waits for it.
"""
from __future__ import annotations

import base64
import io
import logging
import threading

_LOG = logging.getLogger("mvls.h3.live")

EVENT = "mvls.h3.live"
PATCH_FLAG = "_mvls_h3_live_preview"
FPS = 24
CRF = 28
DEFAULT_MAX_SIDE = 512
# Pixel frames covered by one video-latent step, repeating every five steps.
FRAME_PER_TOKEN = (1, 4, 4, 4, 4)
FRAMES_PER_GROUP = sum(FRAME_PER_TOKEN)


def pixel_frames(steps: int) -> int:
    """Pixel frames a video latent of `steps` steps covers on H3's grid."""
    steps = max(0, int(steps))
    return (steps // len(FRAME_PER_TOKEN)) * FRAMES_PER_GROUP + \
        sum(FRAME_PER_TOKEN[: steps % len(FRAME_PER_TOKEN)])


def hold_counts(steps: int) -> list[int]:
    """How many frames each latent step's picture is shown for."""
    return [FRAME_PER_TOKEN[k % len(FRAME_PER_TOKEN)] for k in range(max(0, int(steps)))]


def steps_for_frames(frames: int) -> int | None:
    """Latent steps covering exactly `frames` pixel frames, or None off the grid."""
    target = int(frames)
    covered = 0
    for steps in range(0, 100000):
        if covered == target:
            return steps
        if covered > target:
            return None
        covered += FRAME_PER_TOKEN[steps % len(FRAME_PER_TOKEN)]
    return None


def drop_tail_frames(holds: list[int], frames: int) -> list[int]:
    """Trim `frames` pixel frames from the end of a hold list (an exact cut)."""
    trimmed = list(holds)
    remaining = max(0, int(frames))
    while remaining > 0 and trimmed:
        take = min(trimmed[-1], remaining)
        trimmed[-1] -= take
        remaining -= take
        if trimmed[-1] <= 0:
            trimmed.pop()
    return trimmed


# The Director notes the head/tail of the clip it planned for a prompt, so the live clip can
# show exactly the interval the finished take will keep instead of the whole sampled run.
_TRIMS: dict[str, dict] = {}
_TRIM_GUARD = threading.Lock()


def note_trim(head: int, tail: int, clip: int = 0, drop_tail: int = 0) -> None:
    prompt_id = _run_id()
    if not prompt_id:
        return
    with _TRIM_GUARD:
        _TRIMS[prompt_id] = {"head": max(0, int(head)), "tail": max(0, int(tail)),
                             "clip": max(0, int(clip)),
                             "drop_tail": max(0, int(drop_tail))}
        while len(_TRIMS) > 32:
            _TRIMS.pop(next(iter(_TRIMS)))


def trim_for(prompt_id: str) -> dict:
    with _TRIM_GUARD:
        return dict(_TRIMS.get(str(prompt_id or ""),
                               {"head": 0, "tail": 0, "clip": 0, "drop_tail": 0}))


def _strip_prefix(state) -> dict:
    first = next(iter(state))
    if first.split(".")[0].isdigit():
        return state
    prefix = first.split(".")[0] + "."
    return {key[len(prefix):]: value for key, value in state.items() if key.startswith(prefix)}


def _tiny_decoder(state: dict):
    """Build a TAESD-style 2D decoder from its layer layout and load the weights.

    Layer i is a Block when it has `i.conv.0.weight`, a Conv when it has `i.weight`;
    the gaps are the parameter-free pieces: the input Clamp first, a ReLU right after
    the first conv, an Upsample elsewhere. That is the layout of the H3 quick TAE,
    whatever its width.
    """
    from torch import nn
    from comfy.taesd.taesd import Block, Clamp

    state = _strip_prefix(state)
    last = max(int(key.split(".")[0]) for key in state)
    layers = []
    first_conv = None
    for index in range(last + 1):
        if f"{index}.conv.0.weight" in state:
            out_ch, in_ch = state[f"{index}.conv.0.weight"].shape[:2]
            layers.append(Block(int(in_ch), int(out_ch)))
        elif f"{index}.weight" in state:
            out_ch, in_ch = state[f"{index}.weight"].shape[:2]
            layers.append(nn.Conv2d(int(in_ch), int(out_ch), 3, padding=1,
                                    bias=f"{index}.bias" in state))
            if first_conv is None:
                first_conv = index
        elif index == 0:
            layers.append(Clamp())
        elif first_conv is not None and index == first_conv + 1:
            layers.append(nn.ReLU())
        else:
            layers.append(nn.Upsample(scale_factor=2))
    model = nn.Sequential(*layers)
    model.load_state_dict(state)
    latent_channels = int(state[f"{first_conv}.weight"].shape[1])
    return model, latent_channels


def _fit_pictures(rgb, max_side: int, allow_upscale: bool):
    """uint8 pictures from float `[T, H, W, 3]`, long side bounded by max_side."""
    import torch

    height, width = int(rgb.shape[1]), int(rgb.shape[2])
    scale = float(max_side) / max(1, max(height, width))
    if not allow_upscale:
        scale = min(scale, 1.0)
    new_h = max(2, int(round(height * scale / 2)) * 2)
    new_w = max(2, int(round(width * scale / 2)) * 2)
    if (new_h, new_w) != (height, width):
        rgb = torch.nn.functional.interpolate(
            rgb.movedim(-1, 1), size=(new_h, new_w), mode="bilinear",
            antialias=True, align_corners=False).movedim(1, -1)
    return rgb.clamp(0.0, 1.0).mul(255).round().clamp(0, 255).to(torch.uint8)


class _Decoder:
    """Video latent -> uint8 pictures, by the H3 tiny TAE when it loads, else RGB factors.

    The `taeh3` files in the wild are 2D quick-TAEs, not VAEs, so core's VIDEO_TAES path
    cannot load them; this reads the state dict directly. The RGB fallback keeps previews
    working with no file at all.
    """

    def __init__(self, latent_format, device="cpu"):
        import torch

        self.model = None
        self.channels = 0
        self.device = device
        self.dtype = torch.float16 if str(device).startswith("cuda") else torch.float32
        self.factors = getattr(latent_format, "latent_rgb_factors", None)
        self.bias = getattr(latent_format, "latent_rgb_factors_bias", None)
        path = _approx_path(latent_format)
        if path:
            try:
                import comfy.utils
                state = comfy.utils.load_torch_file(path, safe_load=True)
                # A temporal TAEHV ("decoder.22.bias") needs core's own H3 decode; skip it
                # here and keep the cheap RGB preview instead of risking another crash.
                if "decoder.22.bias" not in state:
                    model, channels = _tiny_decoder(state)
                    self.model = model.eval().to(device=device, dtype=self.dtype)
                    self.channels = channels
            except Exception:
                _LOG.warning("H3 live preview: %s cannot decode; using latent colours", path,
                             exc_info=True)
                self.model = None

    def pictures(self, video, max_side: int):
        import torch

        if self.model is not None:
            if int(video.shape[0]) != self.channels:
                raise ValueError(f"the tiny TAE wants {self.channels} latent channels, got {video.shape[0]}")
            frames = []
            x = video.to(device=self.device, dtype=self.dtype).movedim(1, 0)  # [T, C, H, W]
            with torch.no_grad():
                # One frame at a time: the sampler is already using most of the card, and
                # the cost is the same while the peak allocation stays small.
                for start in range(0, int(x.shape[0]), 1):
                    frames.append(self.model(x[start:start + 1]).float().cpu())
            rgb = torch.cat(frames, 0).movedim(1, -1)    # [T, h, w, 3]
            return _fit_pictures(rgb, max_side, allow_upscale=False)
        if self.factors is None:
            raise ValueError("this latent has neither a tiny decoder nor RGB factors")
        factors_t = torch.tensor(self.factors, dtype=torch.float32)
        bias_t = None if self.bias is None else torch.tensor(self.bias, dtype=torch.float32)
        x = video.detach().float().cpu().movedim(0, -1)   # [T, H, W, C]
        rgb = torch.nn.functional.linear(x, factors_t.transpose(0, 1), bias_t)
        rgb = ((rgb + 1.0) / 2.0).clamp(0.0, 1.0)
        # Latent-resolution colours are tiny; show them at a readable size.
        return _fit_pictures(rgb, max_side, allow_upscale=True)


def _approx_path(latent_format) -> str:
    name = getattr(latent_format, "taesd_decoder_name", None)
    if not name:
        return ""
    try:
        import folder_paths
        for filename in folder_paths.get_filename_list("vae_approx"):
            if filename.startswith(name):
                return folder_paths.get_full_path("vae_approx", filename) or ""
    except Exception:
        return ""
    return ""


def encode_mp4(pictures: torch.Tensor, holds: list[int]) -> bytes:
    """Hold each picture for its frame count and encode H.264 at 24 fps."""
    import av

    buffer = io.BytesIO()
    height, width = int(pictures.shape[1]), int(pictures.shape[2])
    with av.open(buffer, mode="w", format="mp4") as box:
        stream = box.add_stream("libx264", rate=FPS)
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p"
        stream.options = {"crf": str(CRF), "preset": "veryfast"}
        array = pictures.numpy()
        last = len(array) - 1
        for index, count in enumerate(holds):
            frame = av.VideoFrame.from_ndarray(array[min(index, last)], format="rgb24")
            for _ in range(max(1, int(count))):
                for packet in stream.encode(frame):
                    box.mux(packet)
        for packet in stream.encode():
            box.mux(packet)
    return buffer.getvalue()


class _Worker:
    """Encode and send the newest step; a step arriving while one encodes replaces it."""

    def __init__(self):
        self._condition = threading.Condition()
        self._job = None
        self._stopped = False
        threading.Thread(target=self._run, daemon=True, name="mvls_h3_live").start()

    def submit(self, job) -> None:
        with self._condition:
            self._job = job
            self._condition.notify()

    def _run(self) -> None:
        while True:
            with self._condition:
                while self._job is None and not self._stopped:
                    self._condition.wait()
                job, self._job = self._job, None
                if job is None:
                    return
            try:
                job()
            except Exception:
                _LOG.debug("a live preview step could not be sent", exc_info=True)


_worker: _Worker | None = None
_av_ok: bool | None = None


def _av_available() -> bool:
    global _av_ok
    if _av_ok is None:
        try:
            import av  # noqa: F401
            _av_ok = True
        except Exception:
            _av_ok = False
            _LOG.warning("H3 live preview needs PyAV (`pip install av`); previews are off")
    return _av_ok


def _encode_worker() -> _Worker:
    global _worker
    if _worker is None:
        _worker = _Worker()
    return _worker


def _send(payload: dict) -> None:
    from server import PromptServer
    server = PromptServer.instance
    server.send_sync(EVENT, payload, getattr(server, "client_id", None))


def _video_of(x0):
    """The video stream of the sampler's x0: [C, T, H, W] on the GPU, or None."""
    try:
        if getattr(x0, "is_nested", False):
            x0 = x0.tensors[0]
        else:
            return None
        return x0[0] if x0.ndim == 5 else None
    except Exception:
        return None


def _is_h3(latent_format) -> bool:
    if latent_format is None:
        return False
    return type(latent_format).__name__.lower().startswith("minimaxh3") and \
        getattr(latent_format, "latent_rgb_factors", None) is not None


def _run_id() -> str:
    try:
        from comfy_execution.utils import get_executing_context
        context = get_executing_context()
    except Exception:
        return ""
    return str(getattr(context, "prompt_id", "") or "") if context else ""


def _make_callback(model, steps, x0_output_dict, max_side: int):
    import comfy.utils

    latent_format = getattr(getattr(model, "model", None), "latent_format", None)
    total = max(1, int(steps))
    progress = comfy.utils.ProgressBar(total)
    if not _av_available():
        def passive(step, x0, x, total_steps):
            if x0_output_dict is not None:
                x0_output_dict["x0"] = x0
            progress.update_absolute(step + 1, total_steps)
        return passive
    decoder = _Decoder(latent_format, getattr(model, "load_device", "cpu"))
    worker = _encode_worker()
    prompt_id = _run_id()

    def callback(step, x0, x, total_steps):
        if x0_output_dict is not None:
            x0_output_dict["x0"] = x0
        progress.update_absolute(step + 1, total_steps)
        video = _video_of(x0)
        if video is None:
            return
        steps_count = int(video.shape[1])
        trim = trim_for(prompt_id)
        head, tail = trim["head"], trim["tail"]
        step_holds = hold_counts(steps_count)
        head_steps = steps_for_frames(head) if head else 0
        tail_steps = steps_for_frames(tail) if tail else 0
        start = head_steps if head_steps is not None else 0
        stop = steps_count - tail_steps if tail_steps is not None else steps_count
        if start < 0 or stop <= start:
            start, stop = 0, steps_count
        try:
            pictures = decoder.pictures(video[:, start:stop], max_side)
        except Exception:
            # One OOM or a latent the approximator cannot read must not cost the preview:
            # drop the model and keep showing the latent's own colours for later steps.
            _LOG.warning("H3 live preview: step %d not decoded; using latent colours",
                         int(step) + 1, exc_info=True)
            decoder.model = None
            try:
                pictures = decoder.pictures(video[:, start:stop], max_side)
            except Exception:
                return
        # The step's frame count depends on its absolute position, so keep the original
        # phases when the head is trimmed; the sum is the take's own advance. An exact cut
        # drops a few extra frames off the very end, mid-step if need be.
        holds = step_holds[start:stop]
        drop = max(0, int(trim.get("drop_tail", 0) or 0))
        if drop:
            holds = drop_tail_frames(holds, drop)
            if len(holds) < int(pictures.shape[0]):
                pictures = pictures[:len(holds)]
        if not holds:
            return
        frames_shown = sum(holds)
        preview = {"step": int(step) + 1, "total": int(total_steps),
                   "frames": frames_shown, "fps": FPS, "prompt_id": prompt_id,
                   "head": head, "tail": tail, "clip": trim["clip"],
                   "w": int(pictures.shape[2]), "h": int(pictures.shape[1])}

        def job():
            data = encode_mp4(pictures, holds)
            _send({**preview, "image": base64.b64encode(data).decode("ascii"),
                   "mime": "video/mp4"})

        worker.submit(job)

    return callback


def install() -> None:
    """Patch core's preview callback for MiniMax H3 latents only."""
    try:
        import latent_preview
    except Exception:
        return
    if getattr(latent_preview, PATCH_FLAG, False):
        return
    original = latent_preview.prepare_callback

    def prepare_callback(model, steps, x0_output_dict=None):
        latent_format = getattr(getattr(model, "model", None), "latent_format", None)
        if _is_h3(latent_format):
            return _make_callback(model, steps, x0_output_dict, DEFAULT_MAX_SIDE)
        return original(model, steps, x0_output_dict)

    latent_preview.prepare_callback = prepare_callback
    setattr(latent_preview, PATCH_FLAG, True)
    _LOG.info("H3 live preview installed (per-step MP4 over %s)", EVENT)
