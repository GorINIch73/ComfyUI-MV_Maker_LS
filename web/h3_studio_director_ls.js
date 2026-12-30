import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const SIMPLE_NODE_NAME = "MiniMaxH3SimpleDirectorLS";

function isSimpleDirector(node) {
    return node?.comfyClass === SIMPLE_NODE_NAME || node?.type === SIMPLE_NODE_NAME;
}
const FPS = 24;
// One H3 generation stays inside the ten seconds the workflows are built for; with seams the
// anchors are paid for out of this ceiling, which is what shortens an over-long request.
const MAX_GENERATION_FRAMES = 226;
const AUDIO_PREVIEW_QUANTUM_SECONDS = 0.1;
const AUDIO_SEEK_TOLERANCE_SECONDS = 0.075;
const AUDIO_SEEK_TIMEOUT_MS = 2500;
const DIRECTOR_DEFAULT_WIDTH = 760;
const DIRECTOR_DEFAULT_HEIGHT = 3000;
const DIRECTOR_MIN_HEIGHT = 900;
const DIRECTOR_MAX_HEIGHT = 3200;
const PROMPT_MIN_HEIGHT = 640;
const PROMPT_MAX_HEIGHT = 1400;
const MAX_THEME_BANKS = 32;
const THEME_COLORS = [
    "#d96f91", "#547cc7", "#d09245", "#6f9d62",
    "#8a69ba", "#4f9d9d", "#b46652", "#777f91",
    "#bc6ea8", "#4c8eaf", "#b18b49", "#6b9b80",
    "#8c78c8", "#549c86", "#c77767", "#677eaa",
];
const directors = new Set();
const durationCache = new Map();
const durationRequests = new Map();

function isDirector(node) {
    // Fork identity: bind only this package's Director, never the upstream
    // MV_Maker / H3 Music Video Studio nodes that may be installed beside it.
    return isSimpleDirector(node);
}

function widget(node, name) {
    return node?.widgets?.find((item) => item.name === name) ?? null;
}

function hideWidget(item) {
    if (!item || item._h3DirectorHidden) return;
    item._h3DirectorHidden = true;
    item.computeSize = () => [0, -4];
    item.hidden = true;
}

function graphLink(graph, linkId) {
    if (linkId == null) return null;
    return graph?.links?.[linkId] ?? graph?._links?.[linkId] ?? null;
}

function linkedNode(node, inputName) {
    const input = node?.inputs?.find((item) => item.name === inputName);
    const link = graphLink(node?.graph ?? app.graph, input?.link);
    const originId = link?.origin_id ?? link?.[1];
    if (originId == null) return null;
    return (node?.graph ?? app.graph)?.getNodeById?.(originId) ?? null;
}

function linkedWidgetValue(node, inputName, widgetName = "value") {
    const origin = linkedNode(node, inputName);
    return widget(origin, widgetName)?.value;
}

function songFilename(node) {
    const origin = linkedNode(node, "master_audio");
    return String(widget(origin, "audio")?.value ?? "").trim();
}

function numericSetting(node, inputName, fallback) {
    const linked = Number(linkedWidgetValue(node, inputName));
    if (Number.isFinite(linked)) return linked;
    const own = Number(widget(node, inputName)?.value);
    return Number.isFinite(own) ? own : fallback;
}

function h3FrameLength(seconds, simple = false) {
    const target = Math.max(5, Number(seconds) * FPS);
    const lowerStep = Math.max(0, Math.floor((target - 5) / 17));
    const lower = 5 + lowerStep * 17;
    const upper = lower + 17;
    const frames = target - lower <= upper - target ? lower : upper;
    return simple ? Math.min(frames, MAX_GENERATION_FRAMES) : frames;
}

function h3FrameLengthCeil(seconds) {
    // Smallest legal H3 run that still covers the request: the exact-cut preview trims the
    // extra frames back out, so the run never falls short of the typed length.
    const target = Math.max(5, Number(seconds) * FPS);
    return 5 + Math.max(0, Math.ceil((target - 5) / 17 - 1e-9)) * 17;
}

// Anchor rules are the same ones core.block_plan applies, so the board preview and
// the node agree on every number the queue will use.
const CONTEXT_RUNS = [5, 22, 39, 56, 73, 90, 107, 124, 141, 158, 175, 192, 209, 226];
const LINK_MODES = ["cut", "chain", "auto"];
const NEXT_MODES = ["off", "auto", "on"];
// Both sides default to auto: the board chains whatever neighbour already has a take,
// and a join that must stay a hard cut is set to cut / off by hand.
const DEFAULT_LINK = "auto";
const DEFAULT_NEXT = "auto";
const MIN_ANCHOR_FRAMES = 5;
const MIN_NEW_FRAMES = 17;
const TAIL_CYCLE = 17;
const DEFAULT_HEAD_FRAMES = 39;
const DEFAULT_TAIL_FRAMES = 34;
const BOARD_VERSION = 3;

function snapRun(requested, cap) {
    const want = Math.trunc(Number(requested) || 0);
    let best = 0;
    let distance = Infinity;
    for (const run of CONTEXT_RUNS) {
        if (run > cap) break;
        const gap = Math.abs(run - want);
        if (gap < distance) { best = run; distance = gap; }
    }
    return best;
}

function snapTail(requested, cap) {
    // A tail anchor is sliced out of the successor's latent, and the predecessor's
    // latent is cut at the join: both cuts stay on the latent grid only when the tail
    // is a whole number of the 5-step cycles, i.e. a multiple of 17 frames.
    const want = Math.trunc(Number(requested) || 0);
    if (want <= 0 || cap < TAIL_CYCLE) return 0;
    const lower = Math.floor(Math.min(want, cap) / TAIL_CYCLE) * TAIL_CYCLE;
    const upper = lower + TAIL_CYCLE;
    return upper <= cap && upper - want < want - lower ? upper : lower;
}

function nearestCycle(frames) {
    // A chained clip contributes whole 17-frame cycles (its head anchor is itself a
    // 5 + 17k run out of a 5 + 17k run), so its own interval rounds to the nearest one.
    const want = Math.max(TAIL_CYCLE, Math.trunc(Number(frames) || 0));
    const lower = Math.floor(want / TAIL_CYCLE) * TAIL_CYCLE;
    const upper = lower + TAIL_CYCLE;
    return want - lower <= upper - want ? lower : upper;
}

function seamMode(value, allowed, fallback) {
    const mode = String(value ?? fallback).trim().toLowerCase();
    return allowed.includes(mode) ? mode : fallback;
}

function chainLane(node) {
    return String(widget(node, "seam_lane")?.value ?? "").trim().toLowerCase() === "chain";
}

function seamReady(ui) {
    const ready = new Set();
    for (const [index, clip] of Object.entries(ui?.seam?.clips ?? {})) {
        if (clip?.clip_status?.status === "ready") ready.add(Number(index));
    }
    return ready;
}

function settledAnchors(ui) {
    // The plan the server settled on. It gives up an `auto` tail whose successor would be
    // moved off its own take, and the anchors change the generated run, so the board preview
    // must show those numbers and not the ones it would guess before the reply arrives. The
    // reply only counts while it still describes the board the panel is showing.
    if (!ui?.seamKey || ui.seamKey !== ui.settingsKey) return new Map();
    const anchors = new Map();
    for (const [index, step] of Object.entries(ui?.seam?.clips ?? {})) {
        if (!Number.isInteger(Number(step?.frames))) continue;
        anchors.set(Number(index), {
            frames: Number(step.frames),
            context: Math.trunc(Number(step.context) || 0),
            tail: Math.trunc(Number(step.tail) || 0),
            // The cut the server settled on, and the frames its file was measured to carry:
            // a rendered clip's interval is its own file's length, so everything after it
            // lands on the song where the finished footage really puts it.
            advance: Math.trunc(Number(step.advance) || 0),
            measured: Math.trunc(Number(step.measured) || 0),
            anchorTrim: Math.trunc(Number(step.anchor_trim) || 0),
            // How far the gap to the finished successor moved this clip off its own length:
            // a rendered clip holds its place, so the one in front of it fills exactly what
            // lies between them and nothing behind it has to be re-rendered.
            clamped: Math.trunc(Number(step.clamped) || 0),
            heldBy: Math.trunc(Number(step.held_by) || 0),
            // A frame-exact cut: the run covers the request and its tail is trimmed, so the
            // successor cannot copy a head anchor from it.
            exact: step.exact === true,
            dropTail: Math.trunc(Number(step.drop_tail) || 0),
        });
    }
    return anchors;
}

function seamOverridesKey(board) {
    return Object.entries(board?.clips ?? {})
        .map(([index, entry]) => [Number(index), entry?.link ?? "", entry?.next ?? "",
            Math.trunc(Number(entry?.context) || 0), Math.trunc(Number(entry?.tail) || 0)])
        .sort((left, right) => left[0] - right[0]);
}

function queueOrder(segments, indexes, ready = new Set()) {
    // An anchor can only be consumed after the take feeding it exists, so a queued
    // batch has to run in dependency order. Clips that pin each other cannot be
    // rendered in one pass and are reported instead of deadlocking the sampler.
    const pending = new Set(indexes);
    const ordered = [];
    let progress = true;
    while (pending.size && progress) {
        progress = false;
        for (const index of [...pending].sort((left, right) => left - right)) {
            const segment = segments[index - 1] ?? {};
            const feeds = [];
            if (segment.context > 0 && !ready.has(index - 1)) feeds.push(index - 1);
            if (segment.tail > 0 && !ready.has(index + 1)) feeds.push(index + 1);
            if (feeds.some((need) => pending.has(need))) continue;
            ordered.push(index);
            pending.delete(index);
            progress = true;
        }
    }
    return { ordered, cycle: [...pending].sort((left, right) => left - right) };
}

function requestedClipSeconds(board, clipIndex, defaultSeconds) {
    const value = Number(board?.clips?.[String(clipIndex)]?.seconds);
    return Number.isFinite(value) && value > 0 ? value : defaultSeconds;
}

function timelinePlan(duration, defaultSeconds, board, simple = false, ready = new Set(), chain = false,
                      anchors = new Map()) {
    const songSeconds = Math.max(0, Number(duration) || 0);
    if (!songSeconds) return [];
    const segments = [];
    let outStart = 0;
    let block = 1;
    for (let index = 1; index <= 9999; index++) {
        const entry = board?.clips?.[String(index)] ?? {};
        const requestedSeconds = requestedClipSeconds(board, index, defaultSeconds);
        let link = seamMode(entry.link, LINK_MODES, DEFAULT_LINK);
        let nextMode = seamMode(entry.next, NEXT_MODES, DEFAULT_NEXT);
        if (!chain) { link = "cut"; nextMode = "off"; }
        // Exact cut, mirroring core.block_plan: an explicit hard cut on the right and a
        // successor that does not take a head anchor from this latent. The run is sized to
        // cover the request and the Seam Trim node drops the extra tail frames.
        const nextEntry = board?.clips?.[String(index + 1)];
        const nextLink = nextEntry && typeof nextEntry === "object"
            ? seamMode(nextEntry.link, LINK_MODES, DEFAULT_LINK) : "cut";
        const exact = chain && nextMode === "off" && nextLink === "cut";
        let contextWanted = 0;
        let tailWanted = 0;
        let error = "";
        // `seconds` is the clip's own interval on the timeline; both anchors are rendered on
        // top of it and trimmed back out, so the anchors size the run, the run does not size
        // the clip. Same order as core.block_plan.
        if (link !== "cut" && index > 1) {
            const previous = segments[segments.length - 1];
            if (previous && previous.exact && previous.measured > 0) {
                // A predecessor cut past its latent end has no rows to copy; hard cut.
                if (link === "chain") {
                    error = `clip ${index - 1} ends on a frame-exact cut; set this clip to cut`;
                }
            } else if (ready.has(index - 1)) {
                contextWanted = Math.max(0, Math.trunc(Number(entry.context ?? DEFAULT_HEAD_FRAMES) || 0));
            } else if (link === "chain") {
                error = `clip ${index - 1} has no ready take`;
            }
        } else if (link === "chain") {
            error = "clip 1 cannot chain: a chained clip continues the previous clip of its block";
        }
        if (nextMode !== "off") {
            if (ready.has(index + 1)) {
                tailWanted = Math.max(0, Math.trunc(Number(entry.tail ?? DEFAULT_TAIL_FRAMES) || 0));
            } else if (nextMode === "on") {
                error = `clip ${index + 1} has no ready take to pin`;
            }
        }
        const uncapped = exact
            ? h3FrameLengthCeil(requestedSeconds + (contextWanted + tailWanted) / FPS)
            : h3FrameLength(requestedSeconds + (contextWanted + tailWanted) / FPS);
        let frames = Math.min(uncapped, MAX_GENERATION_FRAMES);
        // Anchors are wants: what the run cannot carry comes off the tail first, then the
        // head, so a clip always keeps its last H3 period.
        const wantsHead = contextWanted > 0;
        const budget = Math.max(0, frames - MIN_NEW_FRAMES);
        contextWanted = Math.min(contextWanted, budget);
        tailWanted = Math.min(tailWanted, budget - contextWanted);
        let context = contextWanted ? snapRun(contextWanted, frames - tailWanted - MIN_NEW_FRAMES) : 0;
        if (wantsHead && context < MIN_ANCHOR_FRAMES) error = "chained, but the clip is too short for a legal head anchor";
        let tail = tailWanted ? snapTail(tailWanted, frames - context - MIN_NEW_FRAMES) : 0;
        // Same rule as core.block_plan: the clip's own interval outranks an `auto` anchor, so
        // when the run delivers less than the H3 grid would have given that interval the head
        // keeps what fits and the tail gives frames back in whole cycles. A chained head keeps
        // the smallest legal run and an explicit `next: on` pin is never given up.
        const wantedFrames = Math.round(requestedSeconds * FPS);
        const ownCap = frames - (context ? MIN_ANCHOR_FRAMES : 0);
        const own = Math.min(
            context ? nearestCycle(wantedFrames) : Math.min(h3FrameLength(requestedSeconds), MAX_GENERATION_FRAMES),
            Math.max(0, ownCap),
        );
        let anchorTrim = 0;
        if (!exact && frames - context - tail < own) {
            const room = frames - own;
            if (room >= (context ? MIN_ANCHOR_FRAMES : 0)) {
                const shorterHead = contextWanted ? snapRun(contextWanted, room) : 0;
                const shorterTail = tailWanted ? snapTail(tailWanted, room - shorterHead) : 0;
                const keepsHead = contextWanted ? shorterHead >= MIN_ANCHOR_FRAMES : true;
                const keepsPin = !(nextMode === "on" && shorterTail < tail);
                if (keepsHead && keepsPin) {
                    anchorTrim = Math.max(0, context + tail - shorterHead - shorterTail);
                    context = shorterHead;
                    tail = shorterTail;
                }
            }
        }
        let advance = exact
            ? Math.min(wantedFrames, frames - context - tail)
            : frames - context - tail;
        let exactCut = exact;
        let measured = 0;
        let clamped = 0;
        let heldBy = 0;
        const settled = anchors.get(index);
        if (settled) {
            // The Director node's plan is authoritative: it knows which auto joins really
            // carry a tail, which take each seam reads, and how long the finished file of a
            // rendered clip actually is. Only valid while the board the reply was computed
            // for is still the current board.
            frames = settled.frames;
            context = settled.context;
            tail = settled.tail;
            measured = settled.measured;
            anchorTrim = settled.anchorTrim;
            clamped = settled.clamped;
            heldBy = settled.heldBy || 0;
            if (settled.advance > 0) advance = settled.advance;
            if (settled.exact !== undefined) exactCut = Boolean(settled.exact);
        }
        // Frames the take keeps past its cut: the Seam Trim node drops them from the tail.
        const dropTail = Math.max(0, frames - context - tail - advance);
        if (context === 0 && index > 1) block += 1;
        const startFrame = outStart - context;
        const start = startFrame / FPS;
        const end = Math.min(songSeconds, (startFrame + frames) / FPS);
        segments.push({
            index,
            requestedSeconds,
            frames,
            actualSeconds: frames / FPS,
            cutSeconds: advance / FPS,
            shortBy: Math.max(0, Math.round(requestedSeconds * FPS) - advance),
            cappedBy: Math.max(0, uncapped - frames),
            // Frames the anchors gave back so the clip kept its interval, the frames the
            // rendered file was measured to carry (0 = nothing measured yet), and how far the
            // gap to a finished successor moved the clip off its own length.
            anchorTrim,
            measured,
            clamped,
            heldBy,
            exact: exactCut,
            dropTail,
            link,
            next: nextMode,
            context,
            tail,
            trim: context + tail,
            advance,
            startFrame,
            outStartFrame: outStart,
            block,
            error,
            start,
            end,
            outStart: outStart / FPS,
            duration: Math.max(0, end - start),
        });
        if (startFrame + frames >= songSeconds * FPS) break;
        outStart += advance;
    }
    return segments;
}

function seamSummary(primary, segment, seam) {
    const clip = seam?.clips?.[String(primary)];
    const status = clip?.clip_status?.status ?? "no status yet";
    const take = clip?.clip_status?.take;
    const parts = [
        `take status: ${status}${take ? ` (take ${take})` : ""}`,
        `head ${segment.context}f · tail ${segment.tail}f · new ${segment.advance}f · block ${segment.block}`,
        `cut at ${formatTimePrecise(segment.outStart)} · source ${formatTimePrecise(segment.start)} to ${formatTimePrecise(segment.end)}`,
    ];
    for (const need of [primary - 1, primary + 1]) {
        if (need < 1) continue;
        const wanted = (need === primary - 1 && segment.context > 0)
            || (need === primary + 1 && segment.tail > 0);
        if (!wanted) continue;
        const otherStatus = seam?.clips?.[String(need)]?.clip_status?.status ?? "no status yet";
        if (otherStatus !== "ready") parts.push(`anchor clip ${need}: ${otherStatus}`);
    }
    // A finished successor does not move: whatever the field asks for, this clip has to fill
    // the frames between here and that take, and nothing behind it has to be re-rendered.
    if (segment.clamped) {
        parts.push(`clip ${primary + 1}'s take pins it to ${segment.advance}f `
            + `(${segment.clamped > 0 ? "+" : ""}${segment.clamped}f off the field)`);
    } else if (segment.heldBy) {
        parts.push(`clip ${segment.heldBy}'s take holds its place, so this clip is fixed at `
            + `${segment.advance}f; unlink clip ${segment.heldBy} to change this length`);
    }
    if (segment.dropTail) {
        parts.push(`frame-exact cut: trims ${segment.dropTail}f from the generated tail`);
    }
    if (segment.error) parts.push(segment.error);
    if (seam?.error) parts.push(seam.error);
    return parts.join(" — ");
}

function audioPreviewWindow(segment) {
    // Two different intervals a clip can mean, and only one of them is what the clip file
    // holds: its head anchor rows belong to the predecessor's picture and its tail rows to the
    // successor's, so the assembled cut keeps `advance` frames starting at `outStart`. The
    // default preview has to stop where the rendered clip stops; the conditioned span is what
    // the sampler hears, anchors included, and is worth hearing when judging a seam.
    const span = { start: segment.start, end: segment.end };
    const cutEnd = Math.min(segment.end, segment.outStart + segment.advance / FPS);
    return {
        span,
        cut: { start: segment.outStart, end: Math.max(segment.outStart, cutEnd) },
        default: segment.trim > 0 ? "cut" : "span",
    };
}

function seamChoice(label, allowed, current, title, pick, flex = "1") {
    const select = styleInput(document.createElement("select"));
    for (const mode of allowed) {
        const option = document.createElement("option");
        option.value = mode;
        option.textContent = mode;
        select.append(option);
    }
    select.value = current;
    select.title = title;
    select.addEventListener("change", () => pick(seamMode(select.value, allowed, current)));
    return labeledInput(label, select, flex);
}

function seamNumber(label, current, title, snap, pick, flex = "1") {
    const input = styleInput(document.createElement("input"));
    input.type = "number";
    input.step = "1";
    input.value = String(current);
    input.title = title;
    input.addEventListener("change", () => {
        const value = snap(input.value);
        input.value = String(value);
        pick(value);
    });
    return labeledInput(label, input, flex);
}

function seamControls(node, board, entry, primary, segment, ui) {
    const commit = () => {
        saveBoard(node, board);
        refreshDirector(node, true);
    };
    return [
        seamChoice("Seam before this clip", LINK_MODES, seamMode(entry.link, LINK_MODES, DEFAULT_LINK),
            "cut: a hard montage join before this clip. chain: continue the previous clip, whose take has to be ready. auto (default): chain when that take is ready.",
            (value) => { entry.link = value; commit(); }, "0 1 140px"),
        seamChoice("Pin the next clip", NEXT_MODES, seamMode(entry.next, NEXT_MODES, DEFAULT_NEXT),
            "off: the next clip starts fresh. on: the next clip continues from this one, whose take has to be ready. auto (default): pin when it is ready.",
            (value) => { entry.next = value; commit(); }, "0 1 120px"),
        seamNumber("Head frames", Math.trunc(Number(entry.context ?? DEFAULT_HEAD_FRAMES)),
            `Frames taken over from the previous clip. H3 runs: ${CONTEXT_RUNS.join(", ")}.`,
            (value) => snapRun(value, 226 - MIN_ANCHOR_FRAMES - MIN_NEW_FRAMES),
            (value) => { entry.context = value; commit(); }, "0 0 92px"),
        seamNumber("Tail frames", Math.trunc(Number(entry.tail ?? DEFAULT_TAIL_FRAMES)),
            "Frames of the next clip pinned inside this one. Multiples of 17 keep both latent cuts on the H3 grid.",
            (value) => snapTail(value, 226 - DEFAULT_HEAD_FRAMES - MIN_NEW_FRAMES),
            (value) => { entry.tail = value; commit(); }, "0 0 92px"),
        seamNumber("Anchor take", Math.trunc(Number(board.pins?.[primary] ?? 0)),
            "Which take of this clip feeds the seams. 0 lets the system match the newest valid take.",
            (value) => {
                if (value > 0) board.pins[primary] = value;
                else delete board.pins[primary];
                commit();
            }, "0 0 92px"),
        element("div", { flex: "1 0 100%", color: "#d9e7f2", fontSize: "12px" },
            seamSummary(primary, segment, ui.seam)),
    ];
}

async function fetchSeamStatus(node, key = "") {
    const ui = node?._h3DirectorUI;
    if (!ui || !chainLane(node) || !api?.fetchApi) return;
    const [project, targetRoot] = JSON.parse(projectKey(node));
    try {
        // The board holds every clip prompt and outgrows a GET query line, which the server
        // rejects before the route runs; send it as a POST body so the settled plan arrives.
        const response = await api.fetchApi("/mvls_ls/status", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                project,
                // The route plans from the files in this root; without it it falls back to the
                // default root and mirrors takes that are not the ones this board renders.
                target_root: targetRoot,
                board: String(widget(node, "board_data")?.value ?? ""),
                song_seconds: Number(ui.duration) || 0,
                seam_lane: "chain",
            }),
        });
        const data = await response.json?.();
        const reply = data && typeof data === "object" ? data : { error: "the status reply could not be read" };
        // An error carries no plan, but erasing the last settled geometry for this same board
        // would drop its ready set too: every seam would fall back to a hard cut and the
        // preview would move by seconds. Keep the geometry and surface the error beside it.
        ui.seam = reply.error && ui.seamKey === key && ui.seam?.clips
            ? { ...reply, clips: ui.seam.clips }
            : reply;
        // The plan is only mirrorable while the board it was computed for is still current.
        ui.seamKey = key && key === ui.settingsKey ? key : "";
    } catch (error) {
        ui.seam = { error: String(error?.message ?? error) };
        ui.seamKey = "";
    }
    // The reply is the plan the queue will render: a measured take length, the gap a finished
    // successor leaves and the auto tails it dropped all move this clip's cut interval and
    // every offset after it. Re-plan before drawing, or the preview keeps its own guess while
    // the render follows these numbers. The plan closure belongs to the board that asked, so
    // it still accepts this key after render wrote its link/next defaults into the board; the
    // re-plan must not ask for the same status again.
    if (ui.seamKey && ui.duration && typeof ui.applyPlan === "function") {
        ui.applyPlan(ui.duration, false);
    } else {
        renderDirector(node, true);
    }
}

function durationOverridesKey(board) {
    return Object.entries(board?.clips ?? {})
        .filter(([, entry]) => Number.isFinite(Number(entry?.seconds)) && Number(entry.seconds) > 0)
        .map(([index, entry]) => [Number(index), Number(entry.seconds)])
        .sort((left, right) => left[0] - right[0]);
}

function formatTime(seconds) {
    const value = Math.max(0, Number(seconds) || 0);
    const minutes = Math.floor(value / 60);
    const remainder = (value - minutes * 60).toFixed(1).padStart(4, "0");
    return `${minutes}:${remainder}`;
}

function formatTimePrecise(seconds) {
    const value = Math.max(0, Number(seconds) || 0);
    const minutes = Math.floor(value / 60);
    const remainder = (value - minutes * 60).toFixed(3).padStart(6, "0");
    return `${String(minutes).padStart(2, "0")}:${remainder}`;
}

function readDuration(filename) {
    if (durationCache.has(filename)) return Promise.resolve(durationCache.get(filename));
    if (durationRequests.has(filename)) return durationRequests.get(filename);
    const request = new Promise((resolve, reject) => {
        const audio = document.createElement("audio");
        const timeout = setTimeout(() => reject(new Error("audio metadata timed out")), 15000);
        const done = (fn, value) => {
            clearTimeout(timeout);
            audio.removeAttribute("src");
            fn(value);
        };
        audio.preload = "metadata";
        audio.addEventListener("loadedmetadata", () => {
            if (Number.isFinite(audio.duration) && audio.duration > 0) done(resolve, audio.duration);
            else done(reject, new Error("duration unavailable"));
        }, { once: true });
        audio.addEventListener("error", () => done(reject, new Error(`cannot read ${filename}`)), { once: true });
        audio.src = api.apiURL(`/view?${new URLSearchParams({ filename, type: "input" })}`);
    }).then((duration) => {
        durationCache.set(filename, duration);
        durationRequests.delete(filename);
        return duration;
    }).catch((error) => {
        durationRequests.delete(filename);
        throw error;
    });
    durationRequests.set(filename, request);
    return request;
}

function inputMediaURL(filename) {
    return api.apiURL(`/view?${new URLSearchParams({ filename, type: "input" })}`);
}

const DEFAULT_TARGET_ROOT = "video/h3_music_video_studio_ls";
const CLIP_FILES_POLL_MS = 6000;

function takeStem(clip, take) {
    return `clip_${String(Math.trunc(Number(clip) || 0)).padStart(4, "0")}_take_${String(Math.trunc(Number(take) || 0)).padStart(4, "0")}`;
}

function attachmentKey(board) {
    return Object.entries(board?.clips ?? {})
        .filter(([, entry]) => entry?.unlinked || String(entry?.file ?? "").trim())
        .map(([index, entry]) => [Number(index), entry?.unlinked === true, String(entry?.file ?? "").trim()])
        .sort((left, right) => left[0] - right[0]);
}

function projectKey(node) {
    return JSON.stringify([
        String(widget(node, "project_name")?.value ?? ""),
        String(widget(node, "target_root")?.value ?? DEFAULT_TARGET_ROOT),
    ]);
}

// The board knows which file it wants; only the server knows which files exist, so the
// panel asks for the project's clips folder and keeps that list fresh on its own.
async function fetchClipFiles(node) {
    const ui = node?._h3DirectorUI;
    if (!ui || !api?.fetchApi) return;
    const [project, targetRoot] = JSON.parse(projectKey(node));
    const params = new URLSearchParams({ project, target_root: targetRoot });
    let data = null;
    let failure = "";
    try {
        const response = await api.fetchApi(`/mvls_ls/clips?${params}`);
        data = await response.json?.();
    } catch (error) {
        failure = String(error?.message ?? error);
    }
    const filesSignature = (list) => (list ?? [])
        .map((file) => `${file.name}|${file.created ?? ""}`).join("\n");
    const before = filesSignature(ui.files);
    ui.filesKey = projectKey(node);
    ui.filesFetchedAt = Date.now();
    ui.files = Array.isArray(data?.files) ? data.files : [];
    ui.clipsDir = String(data?.clips_dir ?? "");
    ui.clipsSubfolder = String(data?.subfolder ?? "");
    ui.filesError = failure;
    // A pin to a file that no longer exists (deleted, or left behind in the previous
    // project folder) must not keep shadowing the takes that are on disk now: drop it and
    // let the clip follow its newest take again. A folder that does not exist yet is not
    // proof the file is gone, so its pins stay.
    let detached = 0;
    if (!failure && data && data.exists !== false && Array.isArray(data.files)) {
        const present = new Set(data.files.map((file) => String(file?.name ?? "")));
        const board = parseBoard(node);
        for (const entry of Object.values(board.clips ?? {})) {
            if (!entry || typeof entry !== "object") continue;
            const pinned = String(entry.file ?? "").trim();
            if (pinned && !present.has(pinned)) {
                delete entry.file;
                detached += 1;
            }
        }
        if (detached) saveBoard(node, board);
    }
    // A take that just finished is a new ready neighbour for the seams: re-plan from the
    // server rather than keep drawing the pre-render guess until some control is touched.
    if (detached || (chainLane(node) && filesSignature(ui.files) !== before)) refreshDirector(node, true);
    else renderDirector(node);
}

function clipFileLink(entry, files, primary) {
    const mine = (files ?? []).filter((file) => Number(file.clip) === primary);
    const stem = takeStem(primary, Math.max(1, Math.trunc(Number(entry?.take) || 1)));
    const auto = mine.filter((file) => String(file.name).startsWith(stem)).at(-1)?.name ?? "";
    const pinned = String(entry?.file ?? "").trim();
    const unlinked = entry?.unlinked === true;
    const name = unlinked ? "" : (pinned || auto);
    const record = mine.find((file) => file.name === name);
    const state = unlinked ? "unlinked: no file, so this clip is not ready for seams or assembly"
        : pinned && !record ? `attached file is missing on disk: ${pinned}`
        : pinned ? "pinned to this file"
        : auto ? "automatic: the newest take of this clip" : "nothing rendered for this take yet";
    return { mine, auto, pinned, unlinked, name, path: record?.path ?? "", state };
}

function clipFileControls(node, board, entry, primary, ui) {
    const commit = () => {
        saveBoard(node, board);
        // Re-read the plan right away: an unlink/relink changes which take pins this clip
        // and its neighbours, and the arrows must not keep refusing against the old status.
        if (songFilename(node)) refreshDirector(node, true);
        else renderDirector(node, true);
    };
    const link = clipFileLink(entry, ui.files, primary);
    const panel = element("div", {
        display: "flex", flexDirection: "column", gap: "6px", padding: "8px",
        border: "1px solid #465665", borderRadius: "5px", background: "#17212b",
    });
    const heading = element("div", { color: "#d9e7f2", fontSize: "12px", fontWeight: "700" },
        `Clip ${primary} file — ${link.state}`);
    heading.style.color = link.unlinked || (link.pinned && !link.path) ? "#ffb4ab" : "#d9e7f2";
    const name = element("div", { color: "#eee", fontSize: "12px", fontFamily: "Consolas, monospace", userSelect: "text" },
        link.name || "no attached file");
    if (link.path) name.title = link.path;
    const select = styleInput(document.createElement("select"));
    const option = (value, text) => {
        const item = document.createElement("option");
        item.value = value;
        item.textContent = text;
        select.append(item);
    };
    option("", `auto — ${link.auto || "nothing rendered"}`);
    for (const file of link.mine) option(file.name, file.name === link.auto ? `${file.name} (this take)` : file.name);
    if (link.pinned && !link.mine.some((file) => file.name === link.pinned)) option(link.pinned, `${link.pinned} (missing)`);
    option("__unlinked__", "no file (unlinked)");
    select.value = link.unlinked ? "__unlinked__" : link.pinned;
    select.title = "Pin one rendered file to this clip, or leave the newest take of its take number.";
    select.addEventListener("change", () => {
        if (select.value === "__unlinked__") {
            entry.unlinked = true;
            delete entry.file;
        } else {
            delete entry.unlinked;
            if (select.value) entry.file = select.value;
            else delete entry.file;
        }
        commit();
    });
    const unlinkButton = button(link.unlinked ? "RELINK (auto)" : "UNLINK FILE", () => {
        if (link.unlinked) {
            delete entry.unlinked;
            delete entry.file;
        } else {
            entry.unlinked = true;
            delete entry.file;
        }
        commit();
    });
    unlinkButton.title = link.unlinked
        ? "Let this clip use the newest rendered file of its take again."
        : "Take this clip out of the seams and the assembly without deleting its file.";
    const openButton = button("OPEN ↗", () => {
        const url = ui.clipsSubfolder
            ? api.apiURL(`/view?${new URLSearchParams({ filename: link.name, subfolder: ui.clipsSubfolder, type: "output" })}`)
            : api.apiURL(`/mvls_ls/media?${new URLSearchParams({ path: link.path })}`);
        window.open(url, "_blank");
    });
    openButton.disabled = !link.name;
    openButton.style.opacity = link.name ? "1" : "0.45";
    openButton.title = link.name ? `Open ${link.name} in a browser tab` : "This clip has no file to open.";
    const controls = element("div", { display: "flex", gap: "7px", flexWrap: "wrap", alignItems: "flex-end" });
    controls.append(labeledInput("Attached file (this clip)", select), unlinkButton, openButton);
    panel.append(heading, name, controls);
    if (ui.filesError) {
        panel.append(element("div", { color: "#ffb4ab", fontSize: "11px" },
            `The clip folder could not be read: ${ui.filesError}`));
    }
    return panel;
}

function stopAudioPreview(ui, reset = false) {
    if (!ui) return;
    if (ui.audioStopTimer) {
        clearTimeout(ui.audioStopTimer);
        ui.audioStopTimer = null;
    }
    const audio = ui.audioPreview;
    if (!audio) return;
    audio.pause();
    if (reset && Number.isFinite(ui.audioSegmentStart) && audio.readyState > 0) {
        audio.currentTime = ui.audioSegmentStart;
    }
}

function freshBoard() {
    return {
        version: BOARD_VERSION,
        default: { theme: 1, prompt: "", seed: 0, take: 1 },
        pins: {},
        clips: {},
    };
}

function parseBoard(node) {
    const raw = String(widget(node, "board_data")?.value ?? "").trim();
    try {
        const parsed = JSON.parse(raw || "{}");
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return freshBoard();
        // Older boards only carried timing overrides. The seam fields fall back to
        // their defaults instead of rewriting anything the user typed.
        parsed.version = BOARD_VERSION;
        parsed.default = { ...freshBoard().default, ...(parsed.default ?? {}) };
        parsed.pins = parsed.pins && typeof parsed.pins === "object" ? parsed.pins : {};
        for (const [key, take] of Object.entries(parsed.pins)) {
            const value = Math.trunc(Number(take));
            if (value > 0) parsed.pins[key] = value;
            else delete parsed.pins[key];
        }
        parsed.clips = parsed.clips && typeof parsed.clips === "object" ? parsed.clips : {};
        return parsed;
    } catch (_) {
        return freshBoard();
    }
}

function randomSeed() {
    return Math.floor(Math.random() * 900000000000000) + 100000000000000;
}

function randomSeedNotIn(used) {
    let value = randomSeed();
    while (used.has(value)) value = randomSeed();
    used.add(value);
    return value;
}

function newTakeAndSeeds(node, scope) {
    const ui = node._h3DirectorUI;
    const count = Math.max(0, Math.trunc(Number(ui?.clipCount) || 0));
    if (!ui || !count) return;

    const targets = scope === "all"
        ? Array.from({ length: count }, (_, index) => index + 1)
        : [...ui.selected].filter((index) => index >= 1 && index <= count).sort((a, b) => a - b);
    if (!targets.length) return;
    if (scope === "all" && !window.confirm(
        `Assign unique new seeds and increment the take number for all ${count} clips?`,
    )) return;

    const targetSet = new Set(targets);
    const board = parseBoard(node);
    const used = new Set();
    for (let index = 1; index <= count; index++) {
        const entry = ensureClip(board, index);
        if (!targetSet.has(index)) used.add(entry.seed);
    }

    const graph = node.graph ?? app.graph;
    graph?.beforeChange?.();
    try {
        for (const index of targets) {
            const entry = ensureClip(board, index);
            entry.seed = randomSeedNotIn(used);
            entry.take = Math.max(1, Math.trunc(Number(entry.take) || 1)) + 1;
        }
        saveBoard(node, board);
    } finally {
        graph?.afterChange?.();
    }
    renderDirector(node, true);
}

function ensureClip(board, index) {
    const key = String(index);
    if (!board.clips[key] || typeof board.clips[key] !== "object") {
        board.clips[key] = {
            theme: Number(board.default.theme) || 1,
            prompt: String(board.default.prompt ?? ""),
            seed: Number(board.default.seed) || randomSeed(),
            take: Number(board.default.take) || 1,
        };
    }
    const entry = board.clips[key];
    entry.theme = Math.max(1, Math.min(MAX_THEME_BANKS, Math.trunc(Number(entry.theme) || 1)));
    entry.prompt = String(entry.prompt ?? "");
    entry.seed = Math.max(0, Math.trunc(Number(entry.seed) || 0));
    entry.take = Math.max(1, Math.trunc(Number(entry.take) || 1));
    if ("seconds" in entry) {
        const seconds = Number(entry.seconds);
        if (Number.isFinite(seconds) && seconds > 0) entry.seconds = seconds;
        else delete entry.seconds;
    }
    entry.link = seamMode(entry.link, LINK_MODES, DEFAULT_LINK);
    entry.next = seamMode(entry.next, NEXT_MODES, DEFAULT_NEXT);
    entry.file = String(entry.file ?? "").trim();
    if (!entry.file) delete entry.file;
    if (entry.unlinked !== true) delete entry.unlinked;
    for (const field of ["context", "tail"]) {
        const frames = Math.trunc(Number(entry[field]));
        if (frames > 0) entry[field] = frames;
        else delete entry[field];
    }
    return entry;
}

function saveBoard(node, board) {
    const item = widget(node, "board_data");
    if (!item) return;
    const value = JSON.stringify(board);
    if (item.value !== value) {
        item.value = value;
        item.callback?.(value);
        node.graph?.setDirtyCanvas?.(true, true);
    }
}

function themeInfo(node, slot) {
    const origin = linkedNode(node, `theme_${slot}`);
    const name = String(widget(origin, "theme_name")?.value ?? `Theme ${slot}`).trim() || `Theme ${slot}`;
    return { name, connected: Boolean(origin), color: THEME_COLORS[slot - 1] };
}

function element(tag, styles = {}, text = "") {
    const item = document.createElement(tag);
    Object.assign(item.style, styles);
    if (text) item.textContent = text;
    return item;
}

function button(text, click) {
    const item = element("button", {
        border: "1px solid #555",
        borderRadius: "5px",
        background: "#292929",
        color: "#eee",
        padding: "5px 8px",
        cursor: "pointer",
        fontSize: "12px",
    }, text);
    item.type = "button";
    item.addEventListener("click", (event) => {
        event.preventDefault();
        event.stopPropagation();
        click(event);
    });
    return item;
}

function labeledInput(labelText, input, flex = "1") {
    const wrap = element("label", { display: "flex", flexDirection: "column", gap: "3px", flex });
    wrap.style.minWidth = "0";
    wrap.append(element("span", { color: "#bbb", fontSize: "11px" }, labelText), input);
    return wrap;
}

function styleInput(input) {
    Object.assign(input.style, {
        boxSizing: "border-box",
        width: "100%",
        minWidth: "0",
        border: "1px solid #555",
        borderRadius: "4px",
        background: "#181818",
        color: "#eee",
        padding: "5px",
        fontSize: "12px",
    });
    return input;
}

function clampPromptHeight(value) {
    return Math.max(PROMPT_MIN_HEIGHT, Math.min(PROMPT_MAX_HEIGHT, Number(value) || 0));
}

function rememberedPromptHeight(node) {
    return clampPromptHeight(node?.properties?.h3_prompt_editor_height);
}

function rememberPromptHeight(node, prompt) {
    if (!node || !prompt) return;
    node.properties ??= {};
    const height = clampPromptHeight(prompt.getBoundingClientRect().height);
    node.properties.h3_prompt_editor_height = height;
    node._h3DirectorUI.promptHeight = height;
}

function fitPromptEditor(node, prompt) {
    requestAnimationFrame(() => {
        if (!prompt?.isConnected || node?._h3DirectorUI?.promptInput !== prompt) return;
        const ui = node._h3DirectorUI;
        const remembered = Math.max(ui.promptHeight || 0, rememberedPromptHeight(node));
        prompt.style.height = "auto";
        const height = clampPromptHeight(Math.max(remembered, prompt.scrollHeight + 2));
        prompt.style.height = `${height}px`;
        ui.promptHeight = height;
    });
}

function setQueueAllStatus(ui, text, color = "#b9d9f4") {
    if (!ui?.queueAllStatus) return;
    ui.queueAllStatus.textContent = text;
    ui.queueAllStatus.style.color = color;
    ui.queueAllStatus.style.display = text ? "block" : "none";
}

function selectedClipIndexes(ui) {
    const count = Math.max(0, Math.trunc(Number(ui.clipCount) || 0));
    return [...(ui?.selected ?? [])]
        .map((index) => Math.trunc(Number(index)))
        .filter((index) => index >= 1 && index <= count)
        .sort((left, right) => left - right);
}

function updateQueueAllButton(ui) {
    const allButton = ui?.queueAllButton;
    const selectedButton = ui?.queueSelectedButton;
    if (!allButton || !selectedButton) return;
    const count = Math.max(0, Math.trunc(Number(ui.clipCount) || 0));
    const selectedCount = selectedClipIndexes(ui).length;
    if (ui.queueAllRunning) {
        const targetCount = Math.max(0, Math.trunc(Number(ui.queueTargetCount) || 0));
        const activeButton = ui.queueMode === "selected" ? selectedButton : allButton;
        const inactiveButton = ui.queueMode === "selected" ? allButton : selectedButton;
        activeButton.textContent = `STOP QUEUING (${ui.queueAllProgress || 0}/${targetCount})`;
        activeButton.style.background = "#7b3030";
        activeButton.title = "Stop submitting additional clip jobs. Jobs already placed in the ComfyUI queue remain queued.";
        activeButton.disabled = false;
        activeButton.style.opacity = "1";
        inactiveButton.disabled = true;
        inactiveButton.style.opacity = "0.45";
        return;
    }

    selectedButton.textContent = selectedCount ? `QUEUE SELECTED ${selectedCount} CLIPS` : "QUEUE SELECTED CLIPS";
    selectedButton.style.background = "#315f42";
    selectedButton.title = selectedCount
        ? `Queue ${selectedCount} independent generation jobs, one for each selected clip.`
        : "Select one or more clips to queue them.";
    selectedButton.disabled = selectedCount < 1;
    selectedButton.style.opacity = selectedCount < 1 ? "0.45" : "1";

    allButton.textContent = count ? `QUEUE ALL ${count} CLIPS` : "QUEUE ALL CLIPS";
    allButton.style.background = "#315f42";
    allButton.title = count
        ? `Queue ${count} independent generation jobs, one for each clip with its assigned theme, prompt, seed, take, audio slice, and filename.`
        : "Load a master song before queueing all clips.";
    allButton.disabled = count < 1;
    allButton.style.opacity = count < 1 ? "0.45" : "1";
}

async function queueClips(node, requestedIndexes, mode) {
    const ui = node?._h3DirectorUI;
    if (!ui) return;
    if (node._localPromptBatchEditor?.busy) {
        setQueueAllStatus(ui, "Finish or cancel the prompt edits before queueing clips.", "#ffd166");
        return;
    }
    if (ui.queueAllRunning) {
        ui.queueAllCancelled = true;
        setQueueAllStatus(ui, "Stopping after the current clip is submitted…", "#ffd166");
        updateQueueAllButton(ui);
        return;
    }

    const clipCount = Math.max(0, Math.trunc(Number(ui.clipCount) || 0));
    const indexes = [...new Set(requestedIndexes)]
        .map((index) => Math.trunc(Number(index)))
        .filter((index) => index >= 1 && index <= clipCount)
        .sort((left, right) => left - right);
    const count = indexes.length;
    if (!count) {
        setQueueAllStatus(ui, mode === "selected"
            ? "Select one or more clips before queueing."
            : "Load a master song before queueing all clips.", "#ff8f8f");
        return;
    }
    const board = parseBoard(node);
    const chain = chainLane(node);
    const segments = ui.timeline ?? [];
    if (chain) {
        const problems = indexes
            .filter((index) => segments[index - 1]?.error)
            .map((index) => `clip ${index}: ${segments[index - 1].error}`);
        if (problems.length) {
            setQueueAllStatus(ui, `Queue cancelled: ${problems.join("; ")}.`, "#ff8f8f");
            return;
        }
        const order = queueOrder(segments, indexes, seamReady(ui));
        if (order.cycle.length) {
            setQueueAllStatus(ui, `Queue cancelled: clips ${order.cycle.join(", ")} pin each other; render one side first.`, "#ff8f8f");
            return;
        }
        indexes.length = 0;
        indexes.push(...order.ordered);
    }
    const missingPrompts = [];
    for (const index of indexes) {
        if (!ensureClip(board, index).prompt.trim()) missingPrompts.push(index);
    }
    if (missingPrompts.length) {
        setQueueAllStatus(
            ui,
            `Queue cancelled: add prompts for clips ${missingPrompts.join(", ")}.`,
            "#ff8f8f",
        );
        return;
    }

    const selectionLabel = mode === "selected" ? `${count} selected clips` : `all ${count} clips`;
    const confirmed = window.confirm(
        `Queue ${selectionLabel} as separate H3 generation jobs?\n\n`
        + "Each queued job uses that clip's assigned theme, prompt, seed, take number, exact song interval, and automatic filename.",
    );
    if (!confirmed) return;

    const selectedWidget = widget(node, "selected_clip");
    if (!selectedWidget) {
        setQueueAllStatus(ui, "Queue cancelled: the selected_clip control is unavailable.", "#ff8f8f");
        return;
    }

    const originalPrimary = Math.max(1, Math.trunc(Number(selectedWidget.value) || 1));
    const originalSelection = new Set(ui.selected);
    const originalAnchor = ui.anchor;
    let queued = 0;
    let failure = null;
    ui.queueAllRunning = true;
    ui.queueAllCancelled = false;
    ui.queueAllProgress = 0;
    ui.queueMode = mode;
    ui.queueTargetCount = count;
    updateQueueAllButton(ui);

    try {
        for (const index of indexes) {
            if (ui.queueAllCancelled) break;
            setPrimaryClip(node, index, true);
            ui.queueAllProgress = queued;
            setQueueAllStatus(ui, `Submitting clip ${index} (${queued + 1} of ${count})…`);
            updateQueueAllButton(ui);
            await Promise.resolve();
            try {
                const accepted = await app.queuePrompt(0, 1);
                if (accepted === false) throw new Error("ComfyUI rejected the job.");
            } catch (error) {
                throw new Error(`Clip ${index}: ${error?.message ?? error}`);
            }
            queued += 1;
            ui.queueAllProgress = queued;
            setQueueAllStatus(ui, `Queued ${queued} of ${count} clips.`);
            updateQueueAllButton(ui);
        }
    } catch (error) {
        failure = error;
        console.error("H3 Studio Director batch queue failed:", error);
    } finally {
        const cancelled = ui.queueAllCancelled;
        setPrimaryClip(node, originalPrimary, true);
        ui.selected = originalSelection;
        ui.anchor = originalAnchor;
        ui.queueAllRunning = false;
        ui.queueAllCancelled = false;
        ui.queueAllProgress = queued;
        ui.queueMode = null;
        ui.queueTargetCount = 0;
        if (failure) {
            setQueueAllStatus(ui, `Stopped after ${queued} of ${count}: ${failure.message}`, "#ff8f8f");
        } else if (cancelled) {
            setQueueAllStatus(
                ui,
                `Stopped after ${queued} of ${count}. Already queued jobs remain in the ComfyUI queue.`,
                "#ffd166",
            );
        } else {
            setQueueAllStatus(ui, `All ${queued} ${mode === "selected" ? "selected " : ""}clip jobs are queued.`, "#9ed8ac");
        }
        updateQueueAllButton(ui);
        renderDirector(node, true);
    }
}

function queueSelectedClips(node) {
    return queueClips(node, selectedClipIndexes(node?._h3DirectorUI), "selected");
}

function queueAllClips(node) {
    const count = Math.max(0, Math.trunc(Number(node?._h3DirectorUI?.clipCount) || 0));
    return queueClips(node, Array.from({ length: count }, (_, index) => index + 1), "all");
}

function fitDurations(node, indexes = null, fromServer = true) {
    // Rewrite each clip's `seconds` to the exact length its own interval contributes to the
    // cut, so what is typed, what the timeline shows, what the preview plays and what renders
    // are the same number. A finished take is measured from its own file, so its interval and
    // every later offset come off the footage instead of off a guess; the result is a fixed
    // point, re-planning the same board leaves it alone.
    const ui = node?._h3DirectorUI;
    const count = Math.max(0, Math.trunc(Number(ui?.clipCount) || 0));
    if (!count) return { fitted: 0, changed: 0 };
    const settledFit = fromServer && ui.seamKey === ui.settingsKey ? (ui.seam?.fit ?? null) : null;
    const board = parseBoard(node);
    // A manual fit describes a board the settled reply was not computed for, so it must use
    // the board's own arithmetic; otherwise the old advance snaps the new seconds back.
    const segments = settledFit ? null : timelinePlan(
        ui.duration, numericSetting(node, "clip_seconds", 7), board, isSimpleDirector(node),
        seamReady(ui), chainLane(node), fromServer ? settledAnchors(ui) : new Map());
    const delivered = (index) => {
        const settledSeconds = Number(settledFit?.[String(index)]);
        if (Number.isFinite(settledSeconds) && settledSeconds > 0) return settledSeconds;
        const segment = segments?.[index - 1];
        return segment ? Math.round((segment.advance / FPS) * 1e6) / 1e6 : 0;
    };
    const targets = indexes ?? Array.from({ length: count }, (_, i) => i + 1);
    let changed = 0;
    for (const index of targets) {
        const seconds = delivered(index);
        if (!seconds) continue;
        const entry = ensureClip(board, index);
        if (Number(entry.seconds) !== seconds) {
            entry.seconds = seconds;
            changed += 1;
        }
    }
    if (changed) saveBoard(node, board);
    return { fitted: targets.length, changed };
}

// Why the duration field cannot change this clip: either its own take is rendered (the
// file's length outranks the board) or the next clip's finished take holds the gap, so the
// planner clamps this clip to it no matter what length is requested. Stepping or typing
// against such a pin only produces a number the server immediately overrides.
function durationLockReason(ui, index) {
    const segment = ui?.timeline?.[index - 1];
    if (!segment) return "";
    if (Number(segment.measured) > 0) {
        return `Clip ${index} has a rendered take (${Number(segment.measured)}f). UNLINK it to change its duration.`;
    }
    if (Number(segment.heldBy) > 0) {
        return `Clip ${index} is pinned to the gap before rendered clip ${segment.heldBy}`
            + ` (${Number(segment.advance)}f, ${(Number(segment.advance) / FPS).toFixed(3)}s).`
            + ` UNLINK clip ${segment.heldBy} to change this length.`;
    }
    return "";
}

function showDurationNotice(node, text) {
    const ui = node?._h3DirectorUI;
    if (ui?.status) ui.status.textContent = text;
}

function durationText(seconds) {
    return String(Math.round(Number(seconds) * 1e6) / 1e6);
}

function ensureDurationStyle() {
    if (typeof document === "undefined" || !document.head
        || document.getElementById("h3-ls-duration-style")) return;
    const style = document.createElement("style");
    style.id = "h3-ls-duration-style";
    style.textContent = ".h3-ls-duration::-webkit-inner-spin-button,"
        + " .h3-ls-duration::-webkit-outer-spin-button { -webkit-appearance: none; margin: 0; }"
        + " .h3-ls-duration { -moz-appearance: textfield; appearance: textfield; }";
    document.head.appendChild(style);
}

// Explicit step buttons replace the browser's native number spinner: the spinner's own
// 1/24 step first snapped a rounded field value (7.791667) to its grid and swallowed the
// click in one direction. These buttons (and ArrowUp/ArrowDown in the field) always call
// stepClipDuration, so every click lands on the next delivered length.
function durationStepButtons(node, index) {
    const make = (label, direction, title) => {
        const item = button(label, () => stepClipDuration(node, index, direction), title);
        item.style.flex = "0 0 auto";
        item.style.padding = "5px 7px";
        item.style.fontWeight = "700";
        item.style.lineHeight = "1";
        return item;
    };
    return [
        make("▼", -1, "Next shorter duration the cut delivers (ArrowDown in the field works too)."),
        make("▲", 1, "Next longer duration the cut delivers (ArrowUp in the field works too)."),
    ];
}

// One click of the duration field's spinner should land on the next length the cut can
// actually deliver, not add 0.01 s that the fit then throws away. Exact cuts step by one
// frame; grid clips step to the next/previous delivered advance.
function stepClipDuration(node, index, direction) {
    const ui = node?._h3DirectorUI;
    if (!ui?.duration || !direction) return false;
    const clipSeconds = numericSetting(node, "clip_seconds", 7);
    const maxSeconds = isSimpleDirector(node) ? 10 : 60;
    const probeAt = (seconds) => {
        const probe = parseBoard(node);
        ensureClip(probe, index).seconds = Math.max(0.25, Math.min(maxSeconds, seconds));
        const plan = timelinePlan(ui.duration, clipSeconds, probe, isSimpleDirector(node),
            seamReady(ui), chainLane(node), new Map());
        return plan[index - 1] ?? null;
    };
    const savedBoard = parseBoard(node);
    const savedSeconds = Number(ensureClip(savedBoard, index).seconds) || clipSeconds;
    const current = ui.timeline?.[index - 1] ?? probeAt(savedSeconds);
    if (!current) return false;
    const lock = durationLockReason(ui, index);
    if (lock) {
        showDurationNotice(node, lock);
        return false;
    }
    const delivered = Math.max(0, Math.trunc(current.advance));
    const startSeconds = delivered / FPS;
    let target = null;
    if (current.exact && delivered > 0) {
        const frames = delivered + direction;
        if (frames > 0 && frames <= MAX_GENERATION_FRAMES) {
            const probe = probeAt(frames / FPS);
            if (probe && probe.advance === frames
                && Math.sign(probe.advance - delivered) === direction) {
                target = frames / FPS;
            }
        }
    }
    if (target === null) {
        // Walk the request by frames until the delivered interval moves; the step is
        // whatever the H3 grid/anchor sizing makes it (often 17 frames).
        for (let step = 1; step <= MAX_GENERATION_FRAMES; step++) {
            const seconds = startSeconds + direction * step / FPS;
            if (seconds < 0.25 || seconds > maxSeconds) break;
            const probe = probeAt(seconds);
            if (!probe) continue;
            if (direction > 0 ? probe.advance > delivered : probe.advance < delivered) {
                target = probe.advance / FPS;
                const back = probeAt(target);
                if (!back || (direction > 0 ? back.advance <= delivered : back.advance >= delivered)) {
                    target = seconds;
                }
                break;
            }
        }
    }
    if (target === null) {
        showDurationNotice(node, direction > 0
            ? `Clip ${index} is already at the longest cut one H3 run delivers (${delivered}f,`
                + ` ${(delivered / FPS).toFixed(3)}s)`
                + (Number(current.context) > 0
                    ? `; set Seam before this clip to cut to free its ${current.context}f head anchor.`
                    : `; the ${MAX_GENERATION_FRAMES}-frame cap leaves no longer run — split the clip.`)
            : `Clip ${index} is already at the shortest H3 run (${delivered}f).`);
        return false;
    }
    const board = parseBoard(node);
    ensureClip(board, index).seconds =
        Math.max(0.25, Math.min(maxSeconds, Math.round(target * 1e6) / 1e6));
    saveBoard(node, board);
    fitDurations(node, [index], false);
    refreshDirector(node, true);
    setTimeout(() => {
        const input = node._h3DirectorUI?.secondsInput;
        input?.focus?.();
        input?.select?.();
    }, 0);
    return true;
}

// A board saved before auto was the default carries an explicit cut / off on every clip;
// this re-opens all of them in one action instead of one click per clip.
function setAllSeamsAuto(node) {
    const count = Math.max(0, Math.trunc(Number(node?._h3DirectorUI?.clipCount) || 0));
    if (!count) return;
    if (!window.confirm(
        `Let all ${count} clips chain and pin automatically?\n\n`
        + "Each join stays a hard cut until its neighbour has a ready take. A clip that must "
        + "never join keeps its own cut / off — set that on the clip.",
    )) return;
    const board = parseBoard(node);
    const graph = node.graph ?? app.graph;
    graph?.beforeChange?.();
    try {
        for (let index = 1; index <= count; index++) {
            const entry = ensureClip(board, index);
            entry.link = "auto";
            entry.next = "auto";
        }
        saveBoard(node, board);
    } finally {
        graph?.afterChange?.();
    }
    renderDirector(node, true);
}

// Changing the project directory keeps old pinned file names in the board, and a pin to a
// file that only existed in the previous folder keeps hiding the takes rendered in the new
// one. Clearing every attachment returns all clips to the automatic newest-take lookup.
function clearFileAttachments(node) {
    const board = parseBoard(node);
    let changed = 0;
    for (const entry of Object.values(board.clips ?? {})) {
        if (!entry || typeof entry !== "object") continue;
        if ("file" in entry || "unlinked" in entry) {
            delete entry.file;
            delete entry.unlinked;
            changed += 1;
        }
    }
    if (!changed) return 0;
    const graph = node.graph ?? app.graph;
    graph?.beforeChange?.();
    try {
        saveBoard(node, board);
    } finally {
        graph?.afterChange?.();
    }
    refreshDirector(node, true);
    return changed;
}

function buildDirectorUI(node) {
    if (node._h3DirectorUI) return;
    node._h3DirectorUI = {};
    hideWidget(widget(node, "board_data"));
    hideWidget(widget(node, "song_filename"));

    const root = element("div", {
        width: "100%",
        height: "100%",
        boxSizing: "border-box",
        display: "flex",
        flexDirection: "column",
        gap: "8px",
        padding: "8px",
        overflow: "auto",
        background: "#202124",
        color: "#eee",
        fontFamily: "Arial, sans-serif",
    });
    root.addEventListener("pointerdown", (event) => event.stopPropagation());

    const status = element("div", {
        padding: "7px",
        borderRadius: "5px",
        background: "#17212b",
        color: "#b9d9f4",
        fontSize: "12px",
        fontWeight: "600",
    }, "Select a song in the connected Load Audio node.");
    const instructions = element("div", { color: "#aaa", fontSize: "11px", lineHeight: "1.35" },
        "Click a clip to set its target seconds, edit it, and preview its matching master-song interval. Preview seeks are rounded to 0.1s for reliable MP3 playback; exact workflow timing stays frame-aligned. H3 uses the nearest legal frame length, and changing one clip shifts every later interval. Turn on Multi-select, Ctrl/Cmd-click, or Shift-click to select several clips for theme assignment, new seeds, or Queue Selected. Queue All submits every populated clip.");
    const themeBar = element("div", { display: "grid", gridTemplateColumns: "repeat(4, minmax(0, 1fr))", gap: "5px" });
    const controls = element("div", { display: "flex", gap: "6px", alignItems: "center", flexWrap: "wrap" });
    const queueAllStatus = element("div", {
        display: "none",
        padding: "6px 7px",
        borderRadius: "5px",
        background: "#17212b",
        color: "#b9d9f4",
        fontSize: "11px",
        fontWeight: "600",
    });
    const clipGrid = element("div", {
        display: "grid",
        gridTemplateColumns: "repeat(9, minmax(0, 1fr))",
        gap: "5px",
        minHeight: "40px",
        flexShrink: "0",
    });
    const editor = element("div", {
        display: "flex",
        flexDirection: "column",
        gap: "7px",
        paddingTop: "7px",
        borderTop: "1px solid #444",
    });

    const multiButton = button("Multi-select: OFF", () => {
        node._h3DirectorUI.multiMode = !node._h3DirectorUI.multiMode;
        renderDirector(node, true);
    });
    const queueSelectedButton = button("QUEUE SELECTED CLIPS", () => queueSelectedClips(node));
    queueSelectedButton.style.fontWeight = "700";
    queueSelectedButton.style.marginLeft = "auto";
    const queueAllButton = button("QUEUE ALL CLIPS", () => queueAllClips(node));
    queueAllButton.style.fontWeight = "700";
    const newSelectedSeedsButton = button("NEW TAKE + SEEDS — SELECTED", () => newTakeAndSeeds(node, "selected"));
    newSelectedSeedsButton.title = "Give every selected clip a unique random seed and increment its take number.";
    const newAllSeedsButton = button("NEW TAKE + SEEDS — ALL", () => newTakeAndSeeds(node, "all"));
    newAllSeedsButton.title = "Give every clip a unique random seed and increment every take number.";
    const seamAutoButton = button("SEAMS: AUTO — ALL CLIPS", () => setAllSeamsAuto(node));
    seamAutoButton.title = "Set every clip to link: auto and next: auto, so a join continues its neighbour as soon as that neighbour has a ready take. Set cut / off on a clip that must stay a hard cut.";
    seamAutoButton.style.display = "none";
    const fitDurationsButton = button("⤓ FIT DURATIONS TO THE CUT", () => {
        const result = fitDurations(node);
        refreshDirector(node, true);
        node._h3DirectorUI.status.textContent =
            (result.changed
                ? `${result.changed} of ${result.fitted} duration${result.changed === 1 ? "" : "s"} rewritten to the exact`
                  + ` length the cut delivers`
                : `all ${result.fitted} durations already say the exact length the cut delivers`)
            + "; a finished take is measured from its own file, so its interval and the offsets"
            + " after it come off the rendered footage.";
    });
    fitDurationsButton.title = "Rewrite every clip's seconds to the exact length it contributes to the cut: the H3 grid,"
        + " the anchors the run can carry, and the measured length of a take that is already rendered or attached. Run it"
        + " after setting durations by ear, before the first render — then re-rendering a clip between finished neighbours"
        + " cannot move the clips after it.";
    const clearFilesButton = button("CLEAR FILE ATTACHMENTS", () => clearFileAttachments(node));
    clearFilesButton.title = "Remove every pinned file and unlinked mark from the board, so each clip"
        + " follows the newest rendered take in the current project folder again.";
    controls.append(
        multiButton,
        button("Select all clips", () => {
            const count = node._h3DirectorUI.clipCount || 0;
            node._h3DirectorUI.selected = new Set(Array.from({ length: count }, (_, i) => i + 1));
            renderDirector(node);
        }),
        button("Clear selection", () => {
            const selected = Math.max(1, Math.trunc(Number(widget(node, "selected_clip")?.value) || 1));
            node._h3DirectorUI.selected = new Set([selected]);
            renderDirector(node);
        }),
        newSelectedSeedsButton,
        newAllSeedsButton,
        seamAutoButton,
        fitDurationsButton,
        clearFilesButton,
        queueSelectedButton,
        queueAllButton,
    );

    root.append(status, instructions, themeBar, controls, queueAllStatus, clipGrid, editor);
    node.addDOMWidget("clip_board", "h3-studio-director-ls", root, {
        serialize: false,
        hideOnZoom: false,
        getMinHeight: () => DIRECTOR_MIN_HEIGHT,
        getMaxHeight: () => DIRECTOR_MAX_HEIGHT,
    });
    node._h3DirectorUI = {
        root, status, themeBar, clipGrid, editor, multiButton, seamAutoButton,
        queueSelectedButton, queueAllButton, queueAllStatus,
        selected: new Set([Math.max(1, Math.trunc(Number(widget(node, "selected_clip")?.value) || 1))]),
        multiMode: false,
        anchor: 1,
        clipCount: 0,
        duration: 0,
        timeline: [],
        settingsKey: "",
        renderKey: "",
        files: [],
        filesKey: "",
        filesFetchedAt: 0,
        filesError: "",
        clipsDir: "",
        clipsSubfolder: "",
        audioPreview: null,
        audioStopTimer: null,
        audioSegmentStart: 0,
        audioSegmentEnd: 0,
        promptHeight: rememberedPromptHeight(node),
        queueAllRunning: false,
        queueAllCancelled: false,
        queueAllProgress: 0,
        queueMode: null,
        queueTargetCount: 0,
    };
    const selectedWidget = widget(node, "selected_clip");
    if (selectedWidget && !selectedWidget._h3DirectorCallback) {
        selectedWidget._h3DirectorCallback = true;
        const original = selectedWidget.callback;
        selectedWidget.callback = function(value, ...args) {
            const result = original?.call(this, value, ...args);
            if (node._h3DirectorSuppressSelectedCallback) return result;
            const selected = Math.max(1, Math.trunc(Number(value) || 1));
            node._h3DirectorUI.selected = new Set([selected]);
            node._h3DirectorUI.anchor = selected;
            renderDirector(node, true);
            return result;
        };
    }
    // Grow older saved nodes once, but never shrink a node the user has made larger.
    // Subsequent clip changes only rebuild the contents and leave this size alone.
    node.setSize?.([
        Math.max(DIRECTOR_DEFAULT_WIDTH, node.size?.[0] ?? 0),
        Math.max(isSimpleDirector(node) ? 1700 : DIRECTOR_DEFAULT_HEIGHT, node.size?.[1] ?? 0),
    ]);
    refreshDirector(node, true);
}

function setPrimaryClip(node, index, preserveSelection = false) {
    const selectedWidget = widget(node, "selected_clip");
    if (selectedWidget && Number(selectedWidget.value) !== index) {
        node._h3DirectorSuppressSelectedCallback = preserveSelection;
        try {
            selectedWidget.value = index;
            selectedWidget.callback?.(index);
        } finally {
            node._h3DirectorSuppressSelectedCallback = false;
        }
    }
    if (!preserveSelection) node._h3DirectorUI.selected = new Set([index]);
    node._h3DirectorUI.anchor = index;
}

function renderDirector(node, force = false) {
    const ui = node._h3DirectorUI;
    if (!ui?.root) return;
    const count = ui.clipCount;
    updateQueueAllButton(ui);
    const board = parseBoard(node);
    for (let index = 1; index <= count; index++) ensureClip(board, index);
    saveBoard(node, board);
    const primary = Math.max(1, Math.min(count || 1, Math.trunc(Number(widget(node, "selected_clip")?.value) || 1)));
    const themeNames = Array.from({ length: MAX_THEME_BANKS }, (_, i) => themeInfo(node, i + 1));
    const key = JSON.stringify({
        count, board, primary,
        selected: [...ui.selected].sort((a, b) => a - b),
        themes: themeNames.map((theme) => [theme.name, theme.connected]),
        files: (ui.files ?? []).map((file) => [file.name, file.clip, file.created ?? ""]),
    });
    // Typing changes board_data on every keystroke. The periodic Director
    // refresh must not rebuild the textarea while it owns keyboard focus.
    // Accept the new render key because the textarea already displays the
    // current value, then defer structural rebuilding until another control
    // actually requires it.
    if (!force && ui.promptInput && document.activeElement === ui.promptInput) {
        ui.renderKey = key;
        return;
    }
    if (!force && ui.renderKey === key) return;
    ui.renderKey = key;
    ui.multiButton.textContent = `Multi-select: ${ui.multiMode ? "ON" : "OFF"}`;
    ui.multiButton.style.background = ui.multiMode ? "#80651a" : "#292929";
    // The Simple lane cannot anchor at all, so the offer only belongs to the Chain lane.
    ui.seamAutoButton.style.display = chainLane(node) ? "" : "none";

    ui.themeBar.replaceChildren();
    themeNames.forEach((theme, index) => {
        if (isSimpleDirector(node) && !theme.connected) return;
        const slot = index + 1;
        const item = button(`${slot}. ${theme.name}`, () => {
            const targets = ui.selected.size ? [...ui.selected] : [primary];
            for (const clip of targets) ensureClip(board, clip).theme = slot;
            saveBoard(node, board);
            renderDirector(node, true);
        });
        item.style.background = theme.connected ? theme.color : "#3b3b3b";
        item.style.opacity = theme.connected ? "1" : "0.7";
        item.title = theme.connected ? `Assign ${theme.name}` : `Theme slot ${slot} is not connected yet`;
        ui.themeBar.append(item);
    });

    ui.clipGrid.replaceChildren();
    if (!count) {
        ui.clipGrid.append(element("div", { color: "#999", gridColumn: "1 / -1", padding: "12px" }, "Waiting for song duration…"));
    }
    for (let index = 1; index <= count; index++) {
        const entry = ensureClip(board, index);
        const segment = ui.timeline[index - 1];
        const selected = ui.selected.has(index);
        const isPrimary = index === primary;
        const item = button(String(index), (event) => {
            if (event.shiftKey) {
                const start = Math.min(ui.anchor || index, index);
                const end = Math.max(ui.anchor || index, index);
                ui.selected = new Set(Array.from({ length: end - start + 1 }, (_, i) => start + i));
                setPrimaryClip(node, index, true);
            } else if (ui.multiMode || event.ctrlKey || event.metaKey) {
                if (ui.selected.has(index) && ui.selected.size > 1) ui.selected.delete(index);
                else ui.selected.add(index);
                setPrimaryClip(node, index, true);
            } else {
                ui.selected = new Set([index]);
                setPrimaryClip(node, index, true);
            }
            renderDirector(node, true);
        });
        item.style.background = THEME_COLORS[entry.theme - 1];
        item.style.border = isPrimary ? "3px solid #fff" : selected ? "2px solid #ffd166" : "1px solid #555";
        item.style.padding = "7px 3px";
        const clipStatus = chainLane(node)
            ? (ui.seam?.clips?.[String(index)]?.clip_status?.status ?? "")
            : "";
        const link = clipFileLink(entry, ui.files, index);
        if (clipStatus === "ready") item.style.outline = "2px solid #2f7d4f";
        else if (clipStatus === "stale") item.style.outline = "2px solid #ff8f8f";
        if (link.unlinked) item.style.outline = "2px solid #ff8f8f";
        item.textContent = `${index}${link.unlinked ? " ⛔"
            : clipStatus === "ready" ? " ✓" : clipStatus === "stale" ? " !" : ""}`;
        const identity = segment
            ? `Clip ${index}: ${themeNames[entry.theme - 1].name}; ${segment.requestedSeconds.toFixed(3)}s requested → ${segment.actualSeconds.toFixed(6)}s (${segment.frames} frames, ${segment.advance} = ${(segment.advance / FPS).toFixed(3)}s in the cut); take ${entry.take}${segment.error ? `; ${segment.error}` : ""}${clipStatus ? `; take status: ${clipStatus}` : ""}`
            : `Clip ${index}: ${themeNames[entry.theme - 1].name}; take ${entry.take}`;
        item.title = `${identity}; file: ${link.name || "none"}${link.unlinked ? " (unlinked)" : ""}`;
        ui.clipGrid.append(item);
    }

    stopAudioPreview(ui);
    ui.audioPreview = null;
    ui.editor.replaceChildren();
    if (!count) return;
    const entry = ensureClip(board, primary);
    const heading = element("div", { fontWeight: "700", color: "#fff" },
        `Clip ${primary} details${ui.selected.size > 1 ? ` — ${ui.selected.size} clips selected for bulk actions` : ""}`);
    const clipSeconds = numericSetting(node, "clip_seconds", 7);
    const segment = ui.timeline[primary - 1] ?? timelinePlan(
        ui.duration,
        clipSeconds,
        board,
        isSimpleDirector(node),
        seamReady(ui),
        chainLane(node),
        settledAnchors(ui),
    )[primary - 1];
    const windows = audioPreviewWindow(segment);
    let previewWindow = windows.default;
    let previewStart = 0;
    let previewEnd = 0;
    const audioPanel = element("div", {
        display: "flex",
        flexDirection: "column",
        gap: "6px",
        padding: "8px",
        border: "1px solid #465665",
        borderRadius: "5px",
        background: "#17212b",
    });
    const audioHeading = element("div", { color: "#d9e7f2", fontSize: "12px", fontWeight: "700" }, "");
    const audioStatus = element("div", { color: "#aebdcc", fontSize: "11px" }, "");
    const showPreviewWindow = () => {
        const chosen = windows[previewWindow];
        previewStart = Math.max(
            0,
            Math.round(chosen.start / AUDIO_PREVIEW_QUANTUM_SECONDS) * AUDIO_PREVIEW_QUANTUM_SECONDS,
        );
        previewEnd = previewStart + (chosen.end - chosen.start);
        ui.audioSegmentStart = previewStart;
        ui.audioSegmentEnd = previewEnd;
        const previewOffset = previewStart - chosen.start;
        const previewSeekNote = Math.abs(previewOffset) >= 0.0005
            ? ` Preview playback begins at ${formatTimePrecise(previewStart)}, rounded ${previewOffset > 0 ? "forward" : "back"} ${Math.abs(previewOffset).toFixed(3)}s for reliable MP3 seeking.`
            : "";
        audioHeading.textContent = `Clip ${primary} audio — ${previewWindow === "cut" ? "its own cut" : "conditioned span"}`
            + ` ${formatTimePrecise(previewStart)} to ${formatTimePrecise(previewEnd)} (${(previewEnd - previewStart).toFixed(3)}s)`;
        audioStatus.textContent = `${segment.requestedSeconds.toFixed(3)}s requested → nearest H3 duration`
            + ` ${segment.actualSeconds.toFixed(6)}s (${segment.frames} frames). Its own picture is ${segment.advance}f`
            + ` (${(segment.advance / FPS).toFixed(3)}s): ${segment.context}f head and ${segment.tail}f tail belong to the`
            + ` neighbours' picture and sound.${previewSeekNote}`;
    };
    showPreviewWindow();
    let windowSelect = null;
    if (segment.trim > 0) {
        windowSelect = styleInput(document.createElement("select"));
        for (const [mode, label] of [["cut", "its own cut (the clip file)"],
                                     ["span", "conditioned span (anchors included)"]]) {
            const option = document.createElement("option");
            option.value = mode;
            option.textContent = label;
            windowSelect.append(option);
        }
        windowSelect.value = previewWindow;
        windowSelect.title = "This clip only contributes its own frames to the cut: its head anchor is the previous clip's"
            + " picture continued, its tail anchor is the next clip's beginning. The cut interval is the audio the rendered"
            + " clip file and the assembled video contain; the span is what the sampler is conditioned on.";
        windowSelect.addEventListener("change", () => {
            stopAudioPreview(ui);
            previewWindow = windows[windowSelect.value] ? windowSelect.value : "cut";
            showPreviewWindow();
        });
    }
    const audioControls = element("div", { display: "flex", gap: "7px", flexWrap: "wrap" });
    const audio = document.createElement("audio");
    audio.controls = true;
    audio.preload = "metadata";
    audio.src = inputMediaURL(songFilename(node));
    Object.assign(audio.style, { width: "100%", height: "36px" });
    ui.audioPreview = audio;
    let preparingPlayback = false;
    const waitForMetadata = () => {
        if (audio.readyState > 0) return Promise.resolve();
        return new Promise((resolve, reject) => {
            const timeout = setTimeout(() => {
                cleanup();
                reject(new Error("the master song did not finish loading"));
            }, AUDIO_SEEK_TIMEOUT_MS);
            const cleanup = () => {
                clearTimeout(timeout);
                audio.removeEventListener("loadedmetadata", onReady);
                audio.removeEventListener("error", onError);
            };
            const onReady = () => {
                cleanup();
                resolve();
            };
            const onError = () => {
                cleanup();
                reject(new Error("the master song could not be loaded"));
            };
            audio.addEventListener("loadedmetadata", onReady, { once: true });
            audio.addEventListener("error", onError, { once: true });
            audio.load();
        });
    };
    const seekOnce = () => new Promise((resolve, reject) => {
        if (!audio.seeking && Math.abs(audio.currentTime - previewStart) <= AUDIO_SEEK_TOLERANCE_SECONDS) {
            resolve();
            return;
        }
        const timeout = setTimeout(() => {
            cleanup();
            reject(new Error("the browser did not complete the audio seek"));
        }, AUDIO_SEEK_TIMEOUT_MS);
        const cleanup = () => {
            clearTimeout(timeout);
            audio.removeEventListener("seeked", onSeeked);
            audio.removeEventListener("error", onError);
        };
        const onSeeked = () => {
            cleanup();
            resolve();
        };
        const onError = () => {
            cleanup();
            reject(new Error("the master song could not be sought"));
        };
        audio.addEventListener("seeked", onSeeked, { once: true });
        audio.addEventListener("error", onError, { once: true });
        try {
            audio.currentTime = previewStart;
        } catch (error) {
            cleanup();
            reject(error);
        }
    });
    const seekToStart = async (allowReload = true) => {
        await waitForMetadata();
        try {
            await seekOnce();
        } catch (error) {
            if (!allowReload) throw error;
            // A compressed MP3 seek can occasionally stall in Chromium. Reload
            // the element to discard that decoder state, then make one clean retry.
            audio.pause();
            audio.load();
            await waitForMetadata();
            await seekOnce();
        }
    };
    const isOutsideSegment = (endTolerance = 0) => {
        return audio.currentTime < previewStart - AUDIO_SEEK_TOLERANCE_SECONDS
            || audio.currentTime >= previewEnd - endTolerance;
    };
    const scheduleBoundaryStop = () => {
        if (ui.audioStopTimer) clearTimeout(ui.audioStopTimer);
        const remaining = Math.max(0, previewEnd - audio.currentTime);
        ui.audioStopTimer = setTimeout(() => {
            audio.pause();
            void seekToStart();
            audioStatus.textContent = `Clip ${primary} interval finished — ready to replay.`;
            ui.audioStopTimer = null;
        }, remaining * 1000 + 25);
    };
    let playButton;
    const startPreviewPlayback = async () => {
        if (preparingPlayback) return;
        preparingPlayback = true;
        playButton.disabled = true;
        audioStatus.style.color = "#aebdcc";
        audioStatus.textContent = `Preparing clip ${primary} audio at ${formatTimePrecise(previewStart)}…`;
        try {
            audio.pause();
            await seekToStart();
            await audio.play();
        } catch (error) {
            audioStatus.textContent = `Could not play the song: ${error.message}`;
            audioStatus.style.color = "#ffb4ab";
        } finally {
            preparingPlayback = false;
            playButton.disabled = false;
        }
    };
    playButton = button(`▶ PLAY CLIP ${primary} AUDIO`, startPreviewPlayback);
    const replayButton = button("↶ RESTART INTERVAL", async () => {
        stopAudioPreview(ui);
        try {
            await seekToStart();
            audioStatus.style.color = "#aebdcc";
            audioStatus.textContent = `Ready at ${formatTimePrecise(previewStart)}.`;
        } catch (error) {
            audioStatus.style.color = "#ffb4ab";
            audioStatus.textContent = `Could not restart the interval: ${error.message}`;
        }
    });
    audio.addEventListener("loadedmetadata", () => {
        audioStatus.textContent = `Song loaded — clip ${primary} will start at ${formatTimePrecise(previewStart)} and stop at ${formatTimePrecise(previewEnd)}.`;
    });
    audio.addEventListener("play", () => {
        if (!preparingPlayback && isOutsideSegment(0.03)) {
            audio.pause();
            void startPreviewPlayback();
            return;
        }
        audioStatus.style.color = "#8ee3a1";
        audioStatus.textContent = `Playing clip ${primary}: ${formatTimePrecise(previewStart)}–${formatTimePrecise(previewEnd)}.`;
        scheduleBoundaryStop();
    });
    audio.addEventListener("pause", () => {
        if (ui.audioStopTimer) {
            clearTimeout(ui.audioStopTimer);
            ui.audioStopTimer = null;
        }
    });
    audio.addEventListener("seeked", () => {
        if (!audio.paused) scheduleBoundaryStop();
    });
    audio.addEventListener("timeupdate", () => {
        if (audio.currentTime >= previewEnd - 0.015) {
            audio.pause();
            void seekToStart();
            audioStatus.textContent = `Clip ${primary} interval finished — ready to replay.`;
        }
    });
    audio.addEventListener("error", () => {
        audioStatus.style.color = "#ffb4ab";
        audioStatus.textContent = "The selected master song could not be loaded for preview.";
    });
    audioControls.append(playButton, replayButton, ...(windowSelect ? [windowSelect] : []));
    audioPanel.append(audioHeading, audioStatus, audioControls, audio);
    const row = element("div", { display: "flex", gap: "8px" });
    row.style.flexWrap = "wrap";
    const themeSelect = styleInput(document.createElement("select"));
    themeNames.forEach((theme, index) => {
        if (isSimpleDirector(node) && !theme.connected && index + 1 !== entry.theme) return;
        const option = document.createElement("option");
        option.value = String(index + 1);
        option.textContent = `${index + 1}. ${theme.name}${theme.connected ? "" : " (not connected)"}`;
        themeSelect.append(option);
    });
    themeSelect.value = String(entry.theme);
    themeSelect.addEventListener("change", () => {
        const slot = Number(themeSelect.value);
        const targets = ui.selected.size ? [...ui.selected] : [primary];
        for (const clip of targets) ensureClip(board, clip).theme = slot;
        saveBoard(node, board);
        renderDirector(node, true);
    });
    const seedInput = styleInput(document.createElement("input"));
    seedInput.type = "number";
    seedInput.min = "0";
    seedInput.step = "1";
    seedInput.value = String(entry.seed);
    seedInput.addEventListener("change", () => {
        entry.seed = Math.max(0, Math.trunc(Number(seedInput.value) || 0));
        saveBoard(node, board);
        renderDirector(node, true);
    });
    const takeInput = styleInput(document.createElement("input"));
    takeInput.type = "number";
    takeInput.min = "1";
    takeInput.step = "1";
    takeInput.value = String(entry.take);
    takeInput.addEventListener("change", () => {
        entry.take = Math.max(1, Math.trunc(Number(takeInput.value) || 1));
        saveBoard(node, board);
        renderDirector(node, true);
    });
    ensureDurationStyle();
    const secondsWrap = element("div", { display: "flex", gap: "5px", alignItems: "center", width: "100%" });
    const secondsInput = styleInput(document.createElement("input"));
    secondsInput.type = "number";
    secondsInput.step = "any";
    secondsInput.min = "0.25";
    secondsInput.max = isSimpleDirector(node) ? "10" : "60";
    secondsInput.className = "h3-ls-duration";
    secondsInput.style.flex = "1 1 70px";
    secondsInput.style.minWidth = "0";
    secondsInput.value = durationText(requestedClipSeconds(board, primary, clipSeconds));
    node._h3DirectorUI.secondsInput = secondsInput;
    secondsInput.title = "Duration for this clip. The field rewrites itself to the exact length the cut delivers: the"
        + " nearest legal H3 run, the anchors the run can carry, and the measured length once a take exists."
        + " ▲▼ buttons and Up/down arrows walk the delivered lengths. For a frame-exact length, set this clip's"
        + " Pin the next clip to off and the next clip's Seam before to cut: the run then covers the request and"
        + " its tail is trimmed (1/24 s steps).";
    secondsInput.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
        event.preventDefault();
        stepClipDuration(node, primary, event.key === "ArrowUp" ? 1 : -1);
    });
    secondsInput.addEventListener("change", () => {
        const lock = durationLockReason(node._h3DirectorUI, primary);
        if (lock) {
            secondsInput.value = durationText(requestedClipSeconds(parseBoard(node), primary, clipSeconds));
            showDurationNotice(node, lock);
            return;
        }
        const raw = Number(secondsInput.value);
        entry.seconds = Math.max(0.25, Math.min(isSimpleDirector(node) ? 10 : 60, raw || clipSeconds));
        saveBoard(node, board);
        // Straight back into the same field: what the board holds is then the number that
        // renders, so typing by ear lands on the exact frame instead of drifting down the
        // timeline. The settled server reply belongs to the previous board, so this pass uses
        // the board's own arithmetic; FIT DURATIONS TO THE CUT adds the measured take lengths.
        fitDurations(node, [primary], false);
        refreshDirector(node, true);
    });
    const useGlobalButton = button("Use global", () => {
        delete entry.seconds;
        saveBoard(node, board);
        refreshDirector(node, true);
    });
    useGlobalButton.title = `Remove this override and follow the global ${clipSeconds.toFixed(2)}s target.`;
    const [stepDownButton, stepUpButton] = durationStepButtons(node, primary);
    secondsWrap.append(stepDownButton, secondsInput, stepUpButton);
    if (!isSimpleDirector(node)) secondsWrap.append(useGlobalButton);
    row.append(
        labeledInput("Theme (applies to selected clips)", themeSelect, "1 1 180px"),
        labeledInput("Target seconds (this clip)", secondsWrap, "2 1 230px"),
        labeledInput("Seed", seedInput, "2 1 220px"),
        labeledInput("Take", takeInput, "0 0 78px"),
    );
    if (chainLane(node)) row.append(...seamControls(node, board, entry, primary, segment, ui));
    const prompt = styleInput(document.createElement("textarea"));
    prompt.placeholder = "Paste or write the complete H3 prompt for this clip here.";
    prompt.value = entry.prompt;
    prompt.style.resize = "vertical";
    prompt.style.fontFamily = "Consolas, monospace";
    prompt.style.lineHeight = "1.4";
    prompt.style.minHeight = `${PROMPT_MIN_HEIGHT}px`;
    prompt.style.maxHeight = `${PROMPT_MAX_HEIGHT}px`;
    prompt.style.overflowY = "auto";
    prompt.addEventListener("input", () => {
        entry.prompt = prompt.value;
        saveBoard(node, board);
        fitPromptEditor(node, prompt);
    });
    // A manually resized prompt keeps that height when another clip is selected.
    prompt.addEventListener("pointerup", () => rememberPromptHeight(node, prompt));
    ui.promptInput = prompt;
    const promptWrap = labeledInput("Complete prompt for this clip", prompt);
    promptWrap.style.flex = "1 0 auto";
    ui.editor.append(heading, audioPanel, row, clipFileControls(node, board, entry, primary, ui), promptWrap);
    fitPromptEditor(node, prompt);
}

function refreshDirector(node, force = false, fetchStatus = true) {
    const ui = node._h3DirectorUI;
    if (!ui) return;
    const filename = songFilename(node);
    const filenameWidget = widget(node, "song_filename");
    if (filenameWidget && filenameWidget.value !== filename) filenameWidget.value = filename;
    const clipSeconds = numericSetting(node, "clip_seconds", 7);
    const board = parseBoard(node);
    if (ui.filesKey !== projectKey(node) || Date.now() - (ui.filesFetchedAt || 0) > CLIP_FILES_POLL_MS) {
        void fetchClipFiles(node);
    }
    const settingsKey = JSON.stringify({
        filename,
        clipSeconds,
        lane: chainLane(node) ? "chain" : "simple",
        durationOverrides: durationOverridesKey(board),
        seams: seamOverridesKey(board),
        attachments: attachmentKey(board),
        pins: Object.entries(board.pins ?? {}).sort(),
    });
    if (!force && ui.settingsKey === settingsKey) {
        renderDirector(node);
        return;
    }
    ui.settingsKey = settingsKey;
    if (!filename) {
        ui.clipCount = 0;
        ui.duration = 0;
        ui.timeline = [];
        ui.status.textContent = "Select or upload a song in the connected Load Audio node.";
        renderDirector(node, true);
        return;
    }
    // Kept on the UI so an async status reply can re-plan with the settled geometry without
    // recomputing a settings key that render just changed by writing link/next defaults back.
    const applyDuration = ui.applyPlan = (duration, allowFetch = fetchStatus) => {
        if (ui.settingsKey !== settingsKey) return;
        ui.duration = duration;
        ui.timeline = timelinePlan(duration, clipSeconds, board, isSimpleDirector(node),
                                   seamReady(ui), chainLane(node), settledAnchors(ui));
        if (isSimpleDirector(node)) {
            // New clips start at seven requested seconds, then persist their own
            // duration. There is no shared timing control or inherited duration.
            for (const segment of ui.timeline) {
                const entry = ensureClip(board, segment.index);
                if (!(Number(entry.seconds) > 0)) entry.seconds = segment.requestedSeconds;
            }
            saveBoard(node, board);
        }
        ui.clipCount = ui.timeline.length;
        const selectedWidget = widget(node, "selected_clip");
        const selected = Math.max(1, Math.min(ui.clipCount, Math.trunc(Number(selectedWidget?.value) || 1)));
        if (selectedWidget && Number(selectedWidget.value) !== selected) selectedWidget.value = selected;
        ui.selected = new Set([...ui.selected].filter((value) => value >= 1 && value <= ui.clipCount));
        if (!ui.selected.size) ui.selected.add(selected);
        const overrideCount = durationOverridesKey(board).length;
        const globalFrames = h3FrameLength(clipSeconds);
        if (chainLane(node)) {
            const coverage = ui.timeline.reduce((sum, segment) => sum + segment.advance, 0);
            const blocks = new Set(ui.timeline.map((segment) => segment.block)).size;
            const broken = ui.timeline
                .filter((segment) => segment.error)
                .map((segment) => `clip ${segment.index}: ${segment.error}`);
            const stale = Object.entries(ui.seam?.clips ?? {})
                .filter(([, clip]) => clip?.clip_status?.status === "stale")
                .map(([clip]) => Number(clip))
                .sort((left, right) => left - right);
            const detached = Object.entries(ui.seam?.clips ?? {})
                .filter(([, clip]) => clip?.clip_status?.status === "detached")
                .map(([clip]) => Number(clip))
                .sort((left, right) => left - right);
            // Per-clip reasons a board number is not exactly what renders (grid rounding,
            // anchors giving frames back, measured takes, exact cuts, pinned gaps) live in
            // CLIP TIMING STATUS; the one-line status only points at them.
            const noted = ui.timeline.filter((segment) => segment.shortBy > 0
                || segment.anchorTrim > 0
                || (segment.measured > 0 && !segment.exact
                    && segment.measured !== segment.frames - segment.context - segment.tail)
                || (segment.exact && segment.dropTail > 0)
                || segment.clamped);
            ui.status.textContent = `${filename} — ${formatTime(duration)} — ${ui.clipCount} clips in ${blocks} block${blocks === 1 ? "" : "s"}; the cut is ${coverage}f (${(coverage / FPS).toFixed(3)}s)`
                + (stale.length ? `; take to re-render: ${stale.join(", ")}` : "")
                + (detached.length ? `; unlinked (no file): ${detached.join(", ")}` : "")
                + (broken.length ? `; ${broken.join("; ")}` : "")
                + (noted.length ? `; ${noted.length} clip note${noted.length === 1 ? "" : "s"}`
                    + " in CLIP TIMING STATUS" : "");
            if (allowFetch) void fetchSeamStatus(node, settingsKey);
        } else if (isSimpleDirector(node)) {
            ui.status.textContent = `${filename} — ${formatTime(duration)} — ${ui.clipCount} clips; edit each clip's duration below (H3 frame aligned, up to 10 actual seconds).`;
        } else {
            ui.status.textContent = `${filename} — ${formatTime(duration)} — ${ui.clipCount} clips; global ${clipSeconds.toFixed(2)}s → ${(globalFrames / FPS).toFixed(6)}s H3 (${globalFrames}f)${overrideCount ? `; ${overrideCount} per-clip override${overrideCount === 1 ? "" : "s"}` : ""}`;
        }
        renderDirector(node, true);
    };
    if (durationCache.has(filename)) {
        applyDuration(durationCache.get(filename));
        return;
    }
    ui.status.textContent = `${filename} — reading duration…`;
    renderDirector(node, true);
    readDuration(filename).then(applyDuration).catch((error) => {
        if (ui.settingsKey !== settingsKey) return;
        ui.status.textContent = `${filename} — duration unavailable (${error.message})`;
        console.warn("H3 Studio Director:", error);
    });
}

function bindDirector(node) {
    if (!isDirector(node)) return;
    directors.add(node);
    buildDirectorUI(node);
    const originalRemoved = node.onRemoved;
    node.onRemoved = function(...args) {
        stopAudioPreview(this._h3DirectorUI);
        directors.delete(this);
        return originalRemoved?.apply(this, args);
    };
    for (const item of node.widgets ?? []) {
        if (item._h3DirectorBeforeQueued) continue;
        item._h3DirectorBeforeQueued = true;
        const original = item.beforeQueued;
        item.beforeQueued = function(...args) {
            refreshDirector(node, true);
            return original?.apply(this, args);
        };
    }
}

app.registerExtension({
    name: "mvls.H3MusicVideoStudioDirector",
    async nodeCreated(node) {
        if (isDirector(node)) queueMicrotask(() => bindDirector(node));
    },
    async afterConfigureGraph() {
        for (const node of app.graph?._nodes ?? []) {
            if (isDirector(node)) bindDirector(node);
        }
    },
    async setup() {
        setInterval(() => {
            if (app.canvas?.isDragging) return;
            for (const node of directors) refreshDirector(node);
        }, 500);
    },
});
