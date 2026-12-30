# MV Maker LS

A ComfyUI workflow and custom nodes for generating MiniMax H3 music-video clips
against an original master song. Fork of
[Dantesworks/MV_Maker](https://github.com/Dantesworks/MV_Maker), kept under its own
node names so both packs can be installed at the same time.

The fork's work in progress is seamless block/clip stitching — motion-context
continuation between clips of one block, frame-exact seam trimming and assembly that
stays locked to the master song. See [PLAN.md](PLAN.md) for the design, the frame math
and the staged milestones. Clip generation, lip-sync through the protected song slice
and the per-clip Director board are inherited unchanged.

Quick Guide:
- supply the song
- decide the themes (music videos often rotate around similar locations that are revisited multiple times)
- make the themes by supplying image references e.g. character, outfit, beach picture
- For each clip, decide the length (seconds) and assign the theme.
- write the prompts (I suggest LLM)

![Generation workflow](docs/workflow-overview.svg)

## Included

- [Music Video Studio LS — Simple](workflows/H3%20Music%20Video%20Studio%20LS%20-%20Simple.json)
  — the upstream flow: a hard montage cut at every clip join.
- [Music Video Studio LS — Chain](workflows/H3%20Music%20Video%20Studio%20LS%20-%20Chain.json)
  — same board and song slice, but neighbouring clips inside one block continue each
  other through native H3 anchors instead of cutting at every join.
- Clip Director with a song timeline, per-clip duration, complete prompt, reference
  bank assignment, seed, take number, audio preview, and the output file each clip is
  attached to.
- Image-only reference banks passed to H3 through one connection.
- Automatic project / clip / take filenames and separate clip queueing.
- Clip Player beside the Director: plays one clip, its exact cut window, or a stitched
  group of clips to judge what is there and how the joins came out.

The Chain workflow and `tools/assemble.py` in this fork cut and assemble the generated
clips into one picture that stays locked to the master song. Folder Assembly and
face-refinement workflows from the upstream pack are still not included; a video editor
works too.

## Seamless clips (chain lane)

Two native H3 mechanisms carry a seam, no core patches:

- **Head anchor** — the previous clip's latent rows go into
  `MiniMaxH3SongMaskedAVContext` as `source_latent` + `context_length`. That node copies
  the *tail* rows of the source latent and insists on `tail_start % 5 == 0`, so the saved
  latent is cut exactly at the join before it is handed over. If the `.pt` sidecar is
  missing (older take, deleted file, Simple-lane clip), the Chain workflow's Seam Latents
  node decodes the clip's own last frames through the connected video VAE and re-encodes
  them on the same H3 grid; a clip shorter than the context repeats its last frame. The
  same fallback supplies a missing successor sidecar from the successor's first tail
  frames, so a usable clip file is enough to keep a seam.
- **Tail anchor** — the next clip's latent rows are attached to the positive conditioning
  as `minimax_keyframes` at `resolved_frame_index = frames - tail`, the same guide the
  model uses for keyframes. The rows are sliced out of the neighbour's latent, so there is
  no VAE round trip.

The anchors are extra frames rendered on top of the clip's own interval: the head rows are
conditioned before it, the tail rows after it, and assembly cuts both back out. A clip
therefore contributes exactly its board length to the cut, and the audio stays one frame-exact
slice of the master song, so lip-sync never drifts.

| Quantity | Rule | Example |
| --- | --- | --- |
| clip's own frames in the cut (`advance`) | what the board asks for, snapped to the frame grid; the anchors give way before it does | 7 s → 170 (7.083 s) |
| generated run `frames` | nearest `5 + 17k` run to `advance + context + tail`, at most 226 | 7 s + 39 + 34 → 226 |
| head anchor `context` | an H3 run: 5, 22, 39, … | 39 |
| tail anchor `tail` | a multiple of 17, otherwise the latent cut leaves the 5-step grid | 34 |
| `anchor_trim` | frames the two anchors gave back so the clip kept its interval (`next: on` pins are never given up) | 9.4 s + both → 68 |
| `measured` | a ready clip's contribution probed from its own MP4; the clips after it sit on those frames | take measures 144 of 153 |
| `clamped` | how far the gap to a finished successor moved a clip off its own length | −68 |
| short of the request | `short_by` frames lost to the grid, `capped` of them to the 226-frame ceiling | 7 s + both anchors → `capped` 17 |
| end of the cut | set by the song, the last clip is shortened | — |

The interval the board types is the first claim on the 226-frame run: when the run cannot
carry the interval *and* both anchors, the tail gives frames back in whole latent cycles and
the head keeps as much of its length as fits, down to the smallest legal 5-frame run. A board
typed 9.4 s with default anchors therefore renders 221 frames of its own (9.208 s) with a
5-frame head, not 153 frames with 39 — the number in the field is the number that plays.

The board carries this per clip: `link` = `cut` / `chain` / `auto`, `next` =
`off` / `auto` / `on`, plus `context` and `tail` frames, and `pins` chooses which take
feeds a seam. **Both sides default to `auto`: a join continues whichever neighbour already
has a ready take, and a clip that must stay a hard cut is set to `cut` / `off` by hand.**
`auto` degrades to a hard cut while the neighbour has no usable take;
`chain` / `on` refuse to queue and the Director says which clip is missing. A board saved
while the default was still `cut` carries that choice on every clip; `SEAMS: AUTO — ALL
CLIPS` in the Director re-opens the whole board in one action. The generation-only (Simple)
lane cannot anchor at all, so it ignores `auto` and only refuses an explicit `chain` / `on`.
A take whose geometry (length, position in the song, canvas) no longer matches the plan is
reported `stale` and is never used as an anchor. Since the anchors sit on top of the clip's own
frames, demanding a tail no longer moves the later clips along the song: it grows its own run
inside the same 226-frame ceiling, and a take that is stale only for that tail still ends at the
same frame of the song, so it keeps feeding its successor's head anchor. An `auto` tail is
dropped whenever it would stale either side — re-rolling such a clip keeps the timing its
neighbours were rendered at, and the join stays anchored one way (the successor still copies the
predecessor's head rows). `next: on` keeps the two-way anchor even then: the clip that asks for
it is the one that needs the fresh take.

A rendered take is just as exact in the other direction: its record carries the song offset
(`start_frame`) and the length it delivers (`advance`), so a finished clip holds both its place
and its length and every later clip is placed on the frames the footage really carries. A clip
with no take yet, sitting between two finished neighbours, is planned to fill exactly the frames
between them: generating or re-rolling it cannot move either neighbour, and nothing after them
needs a new take. A gap that no single H3 run can fill is reported as an error naming the two
clips, because either the successor's take or the interval has to change; clips with nothing
rendered around them still follow the board's own durations. The one-line Director status
stays compact: it shows the song, clip/block count, cut length, and the actionable take
states (stale, unlinked, errors), then points at the **CLIP TIMING STATUS** output, which
names every case where a board number and the cut differ — a run too small for the request
and its anchors, anchors given back, a take that measures another length, an exact cut's
trimmed tail, a clip pinned into a neighbour's gap — and `⤓ FIT DURATIONS TO THE CUT` writes
the delivered lengths back into the board. A duration
field also rewrites itself to the exact value on commit, so the field, the timeline, the audio
preview, the queue order and the render all hold one number.

Each rendered take leaves a record next to its latent, which is what makes that check
possible:

```text
ComfyUI/output/video/h3_music_video_studio_ls/<project>/
  clips/     clip_0002_take_0001_00001-audio.mp4   trimmed to its window in the cut
  latents/   clip_0002_take_0001_00001.pt         {"video": …, "audio": …}
  takes/     clip_0002_take_0001_00001.json       geometry fingerprint + the offset and
                                                  length it rendered at, and paths
  assembly_manifest.json
  assembled/ final.mp4, block_0001.mp4
```

The five-digit suffix is the render version: re-rendering the same take writes
`_00002` for the clip, its latent and its take record, so every earlier version keeps
the latent that a successor clip anchors on when the board pins that file again.

Assembling happens outside ComfyUI, so it costs no VRAM and can be re-run after every
re-take. It recomputes the plan from the same board, verifies every anchor, measures each
MP4 with `ffprobe` to pick the right frame window, then cuts and muxes the whole master
song from `t=0`:

```sh
python3 tools/assemble.py --project "My Music Video" \
  --board board.json --song ../../input/song.mp3 \
  --output-dir <ComfyUI/output> --width 1088 --height 1920 --blocks
# add --dry-run to print the ffmpeg commands instead of running them
```

The same geometry is served to the frontend through `POST /mvls_ls/status` with a JSON body
(`project`, `board`, `song_seconds`, `target_root`, `seam_lane`, `width`, `height`), which
returns the per-clip plan plus `clip_status` = `empty` / `ready` / `stale` / `detached` /
`missing`. The board is posted rather than queried because a project's prompts push a GET
URL past the server's request-line limit.

## Clip files and preview

Every clip is attached to one rendered file. The clip detail panel shows that filename and
what it refers to, and lets you change the attachment:

| Board field | Meaning |
| --- | --- |
| *(absent)* | automatic: the newest file named for this clip's take number |
| `file: "<name>.mp4"` | pinned: this exact file is the clip, whatever the take numbers say |
| `unlinked: true` | the clip has no file at all; its video stays on disk |

Unlinking is how a take gets rejected without deleting it: the clip leaves `ready`, so a
`chain` / `on` join refuses to queue, an `auto` join degrades to a hard cut, and assembly
stops at that clip instead of cutting a rejected take into the master-song timeline. A pin
to a file that has disappeared is reported `missing`. Later clips anchored on an unlinked
clip go `stale`, because their own head anchor is gone. **CLEAR FILE ATTACHMENTS** removes
every `file` pin and `unlinked` mark at once — use it after changing the project or output
folder so old filenames stop shadowing the takes in the new one; durations, prompts, takes
and seam settings are left as they are. A pinned file that no longer exists in the current
clips folder is also dropped automatically on the next folder scan (as long as the folder
itself exists), so deleted or moved clips fall back to the newest take for their number.

`MiniMaxH3LsClipPlayerLS` ("H3 LS — Clip Player") lists the clips that have a video in
the project folder and plays the selection through the same seam windows `tools/assemble.py`
cuts. Its `project_name` and `target_root` inputs follow the Director's outputs through the
graph links, so changing the folder on the Director updates the player's scan on its own;
the player's own saved widget copy is not used while those inputs are linked.

- **as in the cut** — each part is trimmed to the frames that will really be adjacent, so
  the join itself is what you judge.
- **whole files** — the rendered take end to end, seam anchors included.

The stitched result is one MP4 under `<project>/assembled/preview_<first>-<last>_<hash>_cut.mp4`,
rebuilt only when the clips or windows change; the player streams it with byte ranges, so
scrubbing to a join is instant. Its soundtrack is the generated audio of the parts, not the
master song, because the assembled file hides what the model actually produced across a
seam. The player needs `ffmpeg` and `ffprobe`; a take without a record (the Simple lane
writes none) has no geometry to honour and is played whole.

While a clip samples, the same player shows the take forming. Every sampling step's video
latent is decoded with H3's tiny TAE (`models/vae_approx/taeh3.safetensors`, read as the
2D decoder it is) or, without one, with the latent format's RGB factors; trimmed to the
head/tail the Director planned for that clip, so the preview has the finished take's own
length; and encoded as a short silent MP4 on a worker thread. Each step replaces the last
without restarting playback, so a bad take is visible long before the VAE decode, and
**■ STOP RENDER** interrupts the sampler after its current step. When the run succeeds the
player stops the live loop and loads the finished take into the same window (playing it
when the browser allows sound, otherwise paused with PLAY). VHS save nodes normally
autoplay their own preview after each render; in a graph that has this Director or Player
their `videopreview` is kept paused, so the Clip Player stays the one playback surface
(right-click the save node → **Resume preview** to watch one). This is a Python hook
(`live_preview.py`) installed at startup, not ComfyUI's live-preview setting: it needs
PyAV (`av`) in ComfyUI's environment and one ComfyUI restart after installing.

Served by `GET /mvls_ls/clips` (folder contents and take records), `POST /mvls_ls/preview`
(`project`, `target_root`, `clips`, `trim`) and `GET /mvls_ls/media?path=` (range-aware
video inside the output folder).

## Requirements

Install these before opening the workflow:

| Component | Purpose |
| --- | --- |
| [ComfyUI](https://github.com/Comfy-Org/ComfyUI) with native MiniMax H3 support | H3 model loading, text/image conditioning, resolution selection, sampling and decoding |
| [H3 Motion Context MultiRef](https://github.com/seitanism/ComfyUI-H3-Motion-Context-MultiRef) | `MiniMaxH3SongMaskedAVContext`, which supplies the exact master-song slice |
| [VideoHelperSuite](https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite) | Saving MP4 clips with audio and pruning intermediate output |

Use a ComfyUI version that provides `MiniMaxH3ReferenceToVideo` and
`ResolutionSelector`. MV Maker uses ComfyUI's Python environment and adds no
separate Python package requirements. Install the dependencies required by the
two external node packs according to their own instructions.

Model weights are not included. The saved workflow selects:

| Model | Folder under `ComfyUI/models/` |
| --- | --- |
| `minimax_h3_hybrid_fl2va_ref2va_b30-49-int8.safetensors` | `diffusion_models/` |
| `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` | `text_encoders/` |
| `minimax_h3_video_vae_fp16.safetensors` | `vae/` |
| `minimax_h3_audio_vae_fp32.safetensors` | `vae/` |

Select your installed compatible H3 model variants in the loader nodes. Quantized
variants need the corresponding loader support in your ComfyUI installation.

## Installation

Install into your `ComfyUI/custom_nodes` directory under this repository's name, so it
sits beside the upstream pack:

```sh
cd ComfyUI/custom_nodes
git clone <fork URL> ComfyUI-MV_Maker_LS
```

Restart ComfyUI, refresh its browser tab, and open
`workflows/H3 Music Video Studio LS - Simple.json` by dragging it onto the canvas or
using ComfyUI's workflow-open command. The repository itself is the custom node
package: `__init__.py`, `nodes.py`, `core.py` and `web/` must stay together.

Fork identity — nothing above is shared with the upstream pack, so `MV_Maker` and
`ComfyUI-MV_Maker_LS` can both be enabled: node types carry the `LS` suffix, the
reference-bank type is `H3_STUDIO_THEME_LS`, the frontend extension is
`mvls.H3MusicVideoStudioDirector`, the board DOM widget is `h3-studio-director-ls`, the
UI script is `web/h3_studio_director_ls.js`, the menu category is
`conditioning/minimax/MV Maker LS`, and clips are written under
`video/h3_music_video_studio_ls/`. The fork's Director UI binds only its own node
class. Installation does not require replacing ComfyUI core files.

## Use

1. Select the model files and output resolution. Defaults retain the saved
   workflow's widescreen 2 MP selection, 24 FPS, `res_multistep`, simple scheduler
   and 20 steps.
2. Load the original master song. The Clip Director creates the song's clip board.
3. Load reference images into the location banks and name each bank. The template
   starts with two banks. Populated images become Picture 1, Picture 2, etc. in
   bank order. The template labels them face/hair, outfit/body/shoes and location
   views. Reference images guide identity and setting; they are not opening frames.
4. Select each clip and set its reference bank, requested duration, complete H3
   prompt, seed and take. **All generation prompts are entered in the Clip Director.**
   New clips start with their own editable seven-second value. There is no global
   target duration or separate theme prompt field.
5. Preview the clip's song interval, then queue the current clip, selected clips,
   or every populated clip. Each clip is an independent generation job.
6. Save your workflow after editing. Changing a clip's duration moves every later
   song interval while keeping prompts and assignments attached to clip numbers.
   Render affected later clips again if their audio intervals change.

H3 lengths snap to its legal `5 + 17k` frame grid. The Director displays the actual
duration. A clip's board duration is what its rendered file contributes to the cut: the
`context` head and `tail` frames are rendered around it and belong to the neighbours' picture
and sound, so the timeline interval, the clip file and the assembled video agree. In the Chain
lane the board's audio preview plays that cut interval by default; the whole conditioned span
the sampler hears stays selectable in the same panel. Generations stay within ten actual
seconds: one run is capped at 226 frames (about 9.417 seconds), so a long clip plus its
anchors cannot always fit — the plan then reports the lost frames (`short_by`, of which
`capped` come from that ceiling) and the Director names the clips affected. Shorten the clip or
its anchors to get the requested length back.

The duration field's ▲/▼ buttons (and ArrowUp/ArrowDown in the field) walk the lengths the
cut can really deliver, not 0.01 s of a request the fit then discards: one frame (1/24 s) per
click on an exact cut, the next H3 grid value otherwise. The browser's own number spinner is
hidden — its 1/24 step rounded field values to the grid before stepping and swallowed clicks
in one direction. A clip whose own take is rendered, or whose next clip's take keeps
its recorded place, has a fixed length: arrows and manual edits refuse and the status names
the clip to unlink first. For a frame-exact length set the clip's **Pin the next clip** to
`off` and the next clip's **Seam before this clip** to `cut`: the generated run then covers
the request and Seam Trim drops the extra tail frames, so 6.2 s stays 6.208 s instead of
snapping to 5.875/6.583 s. That join is a hard cut — a successor cannot copy a head anchor
from a take whose latent ends past its cut. This trimming needs the Chain lane (its Seam
Trim node); the Simple lane keeps the H3 grid.

Precise timing is stored in the clip table and node connections. MP3 preview seeking is
rounded to 0.1 seconds; generation timing remains frame aligned.

Rendered clips are saved under:

```text
ComfyUI/output/video/h3_music_video_studio_ls/<project>/clips/
  clip_0001_take_0001_00001-audio.mp4
  clip_0002_take_0001_00001-audio.mp4
```
