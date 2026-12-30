// Independent clip player beside the Clip Director: it reads the project's clips folder
// from disk, so it needs no connections, and plays one clip or a stitched group through
// the same seam windows `tools/assemble.py` cuts.
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const PLAYER_NODE_NAME = "MiniMaxH3LsClipPlayerLS";
const PLAYER_DEFAULT_WIDTH = 820;
const PLAYER_DEFAULT_HEIGHT = 900;
const DEFAULT_TARGET_ROOT = "video/h3_music_video_studio_ls";
const RESCAN_MS = 5000;
const FPS = 24;

const players = new Set();

function isPlayer(node) {
    // Fork identity: only this package's player node gets the surface.
    return node?.comfyClass === PLAYER_NODE_NAME || node?.type === PLAYER_NODE_NAME;
}

function widget(node, name) {
    return node?.widgets?.find((item) => item.name === name) ?? null;
}

function graphLink(graph, linkId) {
    if (linkId == null) return null;
    return graph?.links?.[linkId] ?? graph?._links?.[linkId] ?? null;
}

// The player's project_name / target_root inputs are linked from the Director. ComfyUI
// leaves the player's own widget copy untouched when the source changes, so reading that
// copy keeps scanning the old project folder until the link is re-made by hand. Follow the
// links to the node that actually owns the widget instead.
function settingText(node, name, fallback = "") {
    const graph = node?.graph ?? app.graph;
    let current = node;
    const seen = new Set();
    const originOf = (item) => {
        const link = graphLink(graph, item?.link);
        const originId = link?.origin_id ?? link?.[1];
        return originId == null ? null : graph?.getNodeById?.(originId) ?? null;
    };
    for (let depth = 0; current && depth < 32 && !seen.has(current); depth++) {
        seen.add(current);
        const named = current?.inputs?.find((item) => item.name === name);
        const fromNamed = named ? originOf(named) : null;
        if (fromNamed) {
            current = fromNamed;
            continue;
        }
        const own = widget(current, name);
        if (own) {
            const text = String(own.value ?? "").trim();
            return text || fallback;
        }
        // A reroute / pass-through carries the value on its only linked input.
        const linked = (current?.inputs ?? []).filter((item) => graphLink(graph, item?.link));
        if (linked.length === 1) {
            const next = originOf(linked[0]);
            if (next) {
                current = next;
                continue;
            }
        }
        break;
    }
    const own = widget(node, name);
    const text = String(own?.value ?? "").trim();
    return text || fallback;
}

function element(tag, styles = {}, text = "") {
    const item = document.createElement(tag);
    Object.assign(item.style, styles);
    if (text) item.textContent = text;
    return item;
}

function button(text, click, title = "") {
    const item = element("button", {
        border: "1px solid #555",
        borderRadius: "5px",
        background: "#292929",
        color: "#eee",
        padding: "6px 9px",
        cursor: "pointer",
        fontSize: "12px",
    }, text);
    item.type = "button";
    if (title) item.title = title;
    item.addEventListener("click", (event) => {
        event.preventDefault();
        event.stopPropagation();
        click(event);
    });
    return item;
}

function checkbox(labelText, checked, pick) {
    const wrap = element("label", { display: "flex", gap: "5px", alignItems: "center", color: "#bbb", fontSize: "11px" });
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = checked;
    box.addEventListener("change", () => pick(box.checked));
    wrap.append(box, element("span", {}, labelText));
    return wrap;
}

function formatClock(seconds) {
    const value = Math.max(0, Number(seconds) || 0);
    const minutes = Math.floor(value / 60);
    return `${String(minutes).padStart(2, "0")}:${(value - minutes * 60).toFixed(3).padStart(6, "0")}`;
}

function formatSize(bytes) {
    const value = Number(bytes) || 0;
    if (value > 1024 * 1024 * 1024) return `${(value / 1024 ** 3).toFixed(2)} GB`;
    if (value > 1024 * 1024) return `${(value / 1024 ** 2).toFixed(1)} MB`;
    return `${Math.round(value / 1024)} KB`;
}

function selectionText(selection) {
    return [...selection].map((value) => Math.trunc(Number(value))).filter((value) => value >= 1)
        .sort((left, right) => left - right).join(",");
}

function parseSelection(text, available) {
    const found = new Set();
    for (const part of String(text ?? "").split(",")) {
        const value = Math.trunc(Number(part.trim()));
        if (available.has(value)) found.add(value);
    }
    return found;
}

// One entry per clip that has a video on disk, newest take first, merged with the take
// record so the geometry the clip was rendered with can be shown next to the file.
function clipIndex(data) {
    const byClip = new Map();
    for (const file of data?.files ?? []) {
        const clip = Math.trunc(Number(file.clip));
        if (!Number.isFinite(clip) || clip < 1) continue;
        const entry = byClip.get(clip) ?? { clip, files: [], record: null };
        entry.files.push(file);
        byClip.set(clip, entry);
    }
    for (const record of data?.takes ?? []) {
        const clip = Math.trunc(Number(record.clip));
        const entry = byClip.get(clip);
        if (!entry || !Number.isFinite(clip)) continue;
        if (!entry.record || String(record.created) > String(entry.record.created)) entry.record = record;
    }
    for (const entry of byClip.values()) {
        entry.files.sort((left, right) => String(left.created).localeCompare(String(right.created))
            || String(left.name).localeCompare(String(right.name)));
        entry.file = entry.files.at(-1);
        entry.name = `clip ${entry.clip}`;
    }
    return byClip;
}

function describePart(part) {
    const [start, end] = Array.isArray(part.window) ? part.window : [0, part.measured ?? 0];
    const kept = (part.advance ?? end - start) ?? 0;
    const dropped = Number(part.context || 0) + Number(part.tail || 0);
    const geometry = dropped
        ? `kept ${kept}f of ${Number(part.planned_frames || 0) || (end - start) + dropped}f (dropped ${part.context} head, ${part.tail} tail)`
        : `${kept}f, no seam geometry recorded`;
    return `clip ${part.clip} take ${part.take} — ${part.name}: frames ${start}..${end}, ${geometry}`;
}

async function scanPlayer(node, force = false) {
    const ui = node?._h3PlayerUI;
    if (!ui || ui.busy) return;
    const project = settingText(node, "project_name", "");
    const targetRoot = settingText(node, "target_root", DEFAULT_TARGET_ROOT);
    const key = JSON.stringify([project, targetRoot]);
    if (!force && ui.scanKey === key && Date.now() - ui.scannedAt < RESCAN_MS) return;
    let data = null;
    let failure = "";
    try {
        const params = new URLSearchParams({ project, target_root: targetRoot });
        const response = await api.fetchApi(`/mvls_ls/clips?${params}`);
        data = await response.json?.();
        if (!data || typeof data !== "object") failure = "the clip folder reply could not be read";
    } catch (error) {
        failure = String(error?.message ?? error);
    }
    ui.scanKey = key;
    ui.scannedAt = Date.now();
    ui.data = data;
    ui.scanError = failure;
    ui.byClip = clipIndex(data);
    ui.selection = parseSelection(node?.properties?.h3_player_selection, new Set(ui.byClip.keys()));
    renderPlayer(node);
}

function renderPlayer(node) {
    const ui = node?._h3PlayerUI;
    if (!ui) return;
    const clips = [...(ui.byClip ?? new Map())].sort((left, right) => left[0] - right[0]);
    const selected = [...ui.selection].filter((clip) => ui.byClip?.has(clip)).sort((left, right) => left - right);

    ui.status.style.background = ui.scanError ? "#2b1a1a" : "#17212b";
    ui.status.style.color = ui.scanError ? "#ffb4ab" : "#b9d9f4";
    ui.status.textContent = ui.scanError
        ? `The clip folder could not be read: ${ui.scanError}`
        : ui.data?.exists
            ? `${ui.data.clips_dir} — ${clips.length} clips, ${(ui.data.files ?? []).length} videos, ${(ui.data.takes ?? []).length} take records`
            : `No clips folder yet: ${ui.data?.clips_dir ?? ""}`;

    ui.clipGrid.replaceChildren();
    for (const [clip, entry] of clips) {
        const record = entry.record;
        const tip = `${(entry.files ?? []).map((file) => `${file.name} (${formatSize(file.bytes ?? 0)})`).join("\n")}`
            + (record ? `\ntake ${record.take}: ${record.frames}f, head ${record.context}, tail ${record.tail}, `
                + `${record.advance}f in the cut, song ${formatClock(record.start_frame / FPS)}`
                : "\nno take record: the whole file is played");
        const item = button(`${clip}${record ? "" : "?"}`, (event) => {
            if (event.shiftKey && ui.primary) {
                const from = Math.min(ui.primary, clip);
                const to = Math.max(ui.primary, clip);
                ui.selection = new Set(clips.filter(([number]) => number >= from && number <= to).map(([number]) => number));
            } else if (ui.multiMode || event.ctrlKey || event.metaKey) {
                if (ui.selection.has(clip)) ui.selection.delete(clip);
                else ui.selection.add(clip);
            } else {
                ui.selection = new Set([clip]);
            }
            ui.primary = clip;
            node.properties ??= {};
            node.properties.h3_player_selection = selectionText(ui.selection);
            renderPlayer(node);
        }, tip);
        item.style.background = ui.selection.has(clip) ? "#315f42" : record ? "#2f4a63" : "#3b3b3b";
        item.style.border = clip === ui.primary ? "2px solid #fff" : "1px solid #555";
        item.style.padding = "7px 4px";
        ui.clipGrid.append(item);
    }
    if (!clips.length) {
        ui.clipGrid.append(element("div", { color: "#999", gridColumn: "1 / -1", padding: "10px" },
            "Nothing rendered in this project yet."));
    }

    ui.multiButton.textContent = `Multi-select: ${ui.multiMode ? "ON" : "OFF"}`;
    ui.multiButton.style.background = ui.multiMode ? "#80651a" : "#292929";
    ui.playButton.textContent = selected.length > 1
        ? `▶ PLAY ${selected.length} CLIPS ${ui.trim ? "(AS IN THE CUT)" : "(WHOLE FILES)"}`
        : `▶ PLAY CLIP ${selected[0] ?? ""} ${ui.trim ? "(AS IN THE CUT)" : "(WHOLE FILE)"}`;
    ui.playButton.disabled = !selected.length || ui.busy;
    ui.playButton.style.opacity = ui.playButton.disabled ? "0.45" : "1";
    ui.playButton.title = ui.trim
        ? "Stitch the exact frame windows the finished cut keeps, so a join is judged on the frames that will really be adjacent."
        : "Play the rendered files end to end, seam anchors included.";
    ui.stopButton.style.display = ui.liveActive ? "" : "none";

    const lines = [];
    if (selected.length) {
        lines.push(`Sequence: ${selected.join(", ")}`);
        for (const clip of selected) {
            const entry = ui.byClip.get(clip);
            const record = entry.record;
            lines.push(`clip ${clip}: ${entry.file?.name ?? ""}${record
                ? ` · take ${record.take} · ${record.frames}f (head ${record.context}, tail ${record.tail}) · ${record.advance}f in the cut · song ${formatClock(record.start_frame / FPS)}`
                : " · no take record · whole file"} · ${formatSize(entry.file?.bytes ?? 0)}`);
        }
    }
    if (ui.parts.length) {
        lines.push("Stitched:");
        lines.push(...ui.parts.map(describePart));
    }
    ui.info.textContent = lines.length ? lines.join("\n") : "";
    ui.info.style.display = lines.length ? "block" : "none";

    ui.messageBox.textContent = ui.message;
    ui.messageBox.style.color = /^(Preview failed|Select|Nothing)/.test(ui.message) ? "#ffb4ab" : "#b9d9f4";
    ui.messageBox.style.display = ui.message ? "block" : "none";
}

function liveClear(ui, restoreMain = true) {
    if (!ui?.liveVideo) return;
    ui.liveVideo.pause();
    ui.liveVideo.style.display = "none";
    ui.liveVideo.removeAttribute("src");
    ui.liveVideo.load();
    if (ui.liveUrl) URL.revokeObjectURL(ui.liveUrl);
    ui.liveUrl = "";
    ui.liveActive = false;
    ui.liveStep = "";
    ui.liveClip = 0;
    if (restoreMain && ui.video) ui.video.style.display = "block";
}

// The server sends each sampling step as a short MP4 on the take's own timeline
// (`mvls.h3.live`). Play the newest one in place of the result player, keeping the play
// position: the clip's length is the same at every step, only the picture improves.
function showLiveFrame(ui, data) {
    if (!ui?.liveVideo || typeof data?.image !== "string" || !data.image) return;
    let bytes;
    try {
        const bin = atob(data.image);
        bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    } catch (_) {
        return;
    }
    const url = URL.createObjectURL(new Blob([bytes], { type: data.mime || "video/mp4" }));
    const place = ui.liveActive ? (ui.liveVideo.currentTime || 0) : 0;
    if (ui.liveUrl) URL.revokeObjectURL(ui.liveUrl);
    ui.liveUrl = url;
    ui.liveVideo.onloadedmetadata = () => {
        try {
            const limit = Math.max(0, (ui.liveVideo.duration || 0) - 0.05);
            ui.liveVideo.currentTime = Math.min(place, limit);
        } catch (_) { /* the browser refuses a seek on a still-loading clip */ }
        void ui.liveVideo.play().catch(() => {});
    };
    ui.liveVideo.src = url;
    ui.liveVideo.loop = true;
    ui.video.pause();
    ui.video.style.display = "none";
    ui.liveVideo.style.display = "block";
    ui.liveActive = true;
    ui.liveClip = Number(data.clip) || ui.liveClip || 0;
    ui.liveStep = `${data.step}/${data.total}`;
    ui.message = `live render — step ${data.step}/${data.total}`
        + (data.frames ? ` (${data.frames}f at ${data.fps || FPS} fps)` : "");
}

async function playSelected(node) {
    const ui = node?._h3PlayerUI;
    if (!ui || ui.busy) return;
    if (ui.liveActive) liveClear(ui);
    const clips = [...ui.selection].filter((clip) => ui.byClip?.has(clip)).sort((left, right) => left - right);
    if (!clips.length) {
        ui.message = "Select a clip that has a rendered file.";
        renderPlayer(node);
        return;
    }
    ui.busy = true;
    ui.parts = [];
    ui.message = clips.length > 1
        ? `Stitching ${clips.length} clips ${ui.trim ? "with their seam windows" : "whole"} — ffmpeg is running…`
        : `Cutting clip ${clips[0]} ${ui.trim ? "to its seam window" : "whole"}…`;
    renderPlayer(node);
    try {
        const response = await api.fetchApi("/mvls_ls/preview", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                project: settingText(node, "project_name", ""),
                target_root: settingText(node, "target_root", DEFAULT_TARGET_ROOT),
                clips,
                trim: ui.trim,
            }),
        });
        const data = await response.json?.();
        if (!response.ok || data?.error) throw new Error(data?.error ?? `the server answered ${response.status}`);
        ui.parts = Array.isArray(data.parts) ? data.parts : [];
        ui.video.src = api.apiURL(`/mvls_ls/media?${new URLSearchParams({ path: data.path })}`);
        ui.video.currentTime = 0;
        let playing = true;
        try {
            await ui.video.play();
        } catch (_) {
            // A render that finishes long after the click is not a user gesture, so the
            // browser may refuse the sound. The take is loaded and visible; PLAY starts it.
            playing = false;
        }
        ui.message = `${playing ? "Playing" : "Ready — press PLAY:"} ${data.name}`
            + ` — ${ui.parts.length} part${ui.parts.length === 1 ? "" : "s"}, `
            + `${data.frames} frames (${(Number(data.frames) / FPS).toFixed(3)}s).`;
    } catch (error) {
        ui.message = `Preview failed: ${error?.message ?? error}`;
    } finally {
        ui.busy = false;
        renderPlayer(node);
    }
}

async function finishLive(node) {
    const ui = node?._h3PlayerUI;
    if (!ui) return;
    const hadLive = ui.liveActive;
    if (hadLive) ui.liveVideo.pause();   // stop the loop at once; nothing more to sample
    if (!hadLive && !ui.liveClip) return;
    const clip = Number(ui.liveClip) || 0;
    ui.message = "render finished — loading the take…";
    renderPlayer(node);
    await scanPlayer(node, true);
    let entry = clip ? ui.byClip?.get(clip) : null;
    if (!entry?.file) {
        // The file listing can lag the save by a moment; ask once more before giving up.
        await new Promise((resolve) => setTimeout(resolve, 800));
        await scanPlayer(node, true);
        entry = clip ? ui.byClip?.get(clip) : null;
    }
    if (!entry?.file) {
        let newest = null;
        for (const item of ui.byClip?.values?.() ?? []) {
            if (!item.file) continue;
            const created = String(item.file.created ?? "");
            if (!newest || created > newest.created) newest = { created, clip: item.clip };
        }
        entry = newest ? ui.byClip.get(newest.clip) : null;
    }
    if (!entry?.file) {
        ui.message = "render finished — the take is not in this player's folder";
        renderPlayer(node);
        return;
    }
    ui.selection = new Set([entry.clip]);
    ui.primary = entry.clip;
    node.properties ??= {};
    node.properties.h3_player_selection = selectionText(ui.selection);
    ui.message = `render finished — loading clip ${entry.clip}…`;
    renderPlayer(node);
    // Same window as the live preview: the finished take replaces it, no ffmpeg step.
    if (!loadTake(node, entry.clip)) {
        ui.message = "render finished — the take has no playable path";
        renderPlayer(node);
    }
}

function loadTake(node, clip) {
    const ui = node?._h3PlayerUI;
    const entry = ui?.byClip?.get(Number(clip));
    if (!entry?.file?.path) return false;
    liveClear(ui);
    ui.parts = [];
    ui.video.src = api.apiURL(`/mvls_ls/media?${new URLSearchParams({ path: entry.file.path })}`);
    ui.video.currentTime = 0;
    const name = entry.file.name;
    ui.message = `render finished — ${name}`;
    renderPlayer(node);
    ui.video.play().then(() => {
        ui.message = `Playing ${name} — the finished take is in this window`;
        renderPlayer(node);
    }).catch(() => {
        // Auto-play with sound is often refused without a click; the take is loaded.
        ui.message = `Ready — press PLAY: ${name}`;
        renderPlayer(node);
    });
    return true;
}

const VHS_PREVIEW_NODE = "VHS_VideoCombine";

// The VHS save nodes autoplay their preview after every render and have no visible stop.
// In this workflow that steals attention from the Clip Player, so keep those previews
// paused; the native right-click "Resume preview" still plays one on demand.
function pauseVhsPreviews() {
    const nodes = app.graph?._nodes ?? [];
    const ownsGraph = nodes.some((item) => item?.type === PLAYER_NODE_NAME
        || item?.type === "MiniMaxH3SimpleDirectorLS");
    if (!ownsGraph) return;
    for (const node of nodes) {
        if (node?.type !== VHS_PREVIEW_NODE) continue;
        const preview = node.widgets?.find((item) => item.name === "videopreview");
        if (!preview) continue;
        if (!preview.value || typeof preview.value !== "object") preview.value = {};
        if (preview.value.paused === true) continue;
        preview.value.paused = true;
        try {
            preview.videoEl?.pause();
        } catch (_) { /* the VHS widget may not have built its element yet */ }
    }
}

function buildPlayerUI(node) {
    if (node._h3PlayerUI) return;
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
    }, "Reading the clip folder…");
    // The video element is built once and never replaced, so re-rendering the lists
    // below while something is playing does not restart or mute the preview.
    const video = document.createElement("video");
    video.controls = true;
    video.preload = "auto";
    Object.assign(video.style, { width: "100%", background: "#000", borderRadius: "5px", minHeight: "220px" });
    // The same window shows the live take while it samples: the server sends each step as
    // a short MP4, so the picture improving is visible before the final decode exists.
    const liveVideo = document.createElement("video");
    liveVideo.controls = true;
    liveVideo.muted = true;
    liveVideo.loop = true;
    liveVideo.playsInline = true;
    liveVideo.preload = "auto";
    Object.assign(liveVideo.style, {
        width: "100%", background: "#000", borderRadius: "5px", minHeight: "220px", display: "none",
    });
    const message = element("div", {
        display: "none",
        padding: "6px 7px",
        borderRadius: "5px",
        background: "#17212b",
        color: "#b9d9f4",
        fontSize: "11px",
        fontWeight: "600",
        whiteSpace: "pre-line",
    });
    const clipGrid = element("div", {
        display: "grid",
        gridTemplateColumns: "repeat(12, minmax(0, 1fr))",
        gap: "5px",
    });
    const controls = element("div", { display: "flex", gap: "6px", alignItems: "center", flexWrap: "wrap" });
    const info = element("div", {
        display: "none",
        color: "#aebdcc",
        fontSize: "11px",
        fontFamily: "Consolas, monospace",
        whiteSpace: "pre-line",
        padding: "7px",
        border: "1px solid #465665",
        borderRadius: "5px",
        background: "#17212b",
    });

    const ui = {
        root, status, video, liveVideo, messageBox: message, clipGrid, controls, info,
        data: null, byClip: new Map(), parts: [], message: "",
        scanKey: "", scannedAt: 0, scanError: "",
        selection: new Set(), primary: 0, multiMode: false, trim: true, busy: false,
        liveUrl: "", liveActive: false, liveStep: "", liveClip: 0,
        livePromptId: "", finishedPromptId: "", liveClosedAt: 0,
    };
    node._h3PlayerUI = ui;

    ui.multiButton = button("Multi-select: OFF", () => {
        ui.multiMode = !ui.multiMode;
        renderPlayer(node);
    });
    ui.stopButton = button("■ STOP RENDER", () => {
        ui.message = "stopping after the current step…";
        renderPlayer(node);
        Promise.resolve(api.interrupt?.()).catch((error) => {
            ui.message = `could not stop: ${error?.message ?? error}`;
            renderPlayer(node);
        });
    });
    ui.stopButton.title = "Interrupt the running sampler after its current step. Clips already queued behind it"
        + " still run; queue one clip when you want to abandon the whole batch.";
    ui.stopButton.style.background = "#5a2020";
    ui.stopButton.style.display = "none";
    ui.playButton = button("▶ PLAY", () => playSelected(node));
    ui.playButton.style.fontWeight = "700";
    ui.playButton.style.background = "#315f42";
    ui.playButton.style.marginLeft = "auto";
    const rescanButton = button("⟳ RESCAN", () => scanPlayer(node, true));
    rescanButton.title = "Re-read the project's clips folder.";
    controls.append(
        ui.multiButton,
        button("Select all clips", () => {
            ui.selection = new Set(ui.byClip.keys());
            node.properties ??= {};
            node.properties.h3_player_selection = selectionText(ui.selection);
            renderPlayer(node);
        }),
        button("Clear selection", () => {
            ui.selection = new Set();
            node.properties ??= {};
            node.properties.h3_player_selection = "";
            renderPlayer(node);
        }),
        checkbox("trim to the cut", ui.trim, (value) => {
            ui.trim = value;
            renderPlayer(node);
        }),
        checkbox("loop", false, (value) => { video.loop = value; liveVideo.loop = value; }),
        rescanButton,
        ui.stopButton,
        ui.playButton,
    );

    root.append(status, video, liveVideo, message, controls, clipGrid, info);
    node.addDOMWidget("clip_player", "h3-clip-player-ls", root, {
        serialize: false,
        hideOnZoom: false,
        getMinHeight: () => 520,
        getMaxHeight: () => 3200,
    });
    node.setSize?.([
        Math.max(PLAYER_DEFAULT_WIDTH, node.size?.[0] ?? 0),
        Math.max(PLAYER_DEFAULT_HEIGHT, node.size?.[1] ?? 0),
    ]);
    scanPlayer(node, true);
}

function bindPlayer(node) {
    if (!isPlayer(node)) return;
    players.add(node);
    buildPlayerUI(node);
    const originalRemoved = node.onRemoved;
    node.onRemoved = function (...args) {
        players.delete(this);
        this._h3PlayerUI?.video?.pause();
        liveClear(this._h3PlayerUI, false);
        return originalRemoved?.apply(this, args);
    };
    for (const item of node.widgets ?? []) {
        if (item._h3PlayerCallback) continue;
        item._h3PlayerCallback = true;
        const original = item.callback;
        item.callback = function (value, ...args) {
            const result = original?.call(this, value, ...args);
            void scanPlayer(node, true);
            return result;
        };
    }
}

app.registerExtension({
    name: "mvls.H3MusicVideoStudioClipPlayer",
    async nodeCreated(node) {
        if (isPlayer(node)) queueMicrotask(() => bindPlayer(node));
    },
    async afterConfigureGraph() {
        for (const node of app.graph?._nodes ?? []) {
            if (isPlayer(node)) bindPlayer(node);
        }
        // VHS builds its preview widget in its own onNodeCreated; let it finish first.
        setTimeout(pauseVhsPreviews, 0);
        setTimeout(pauseVhsPreviews, 600);
    },
    async setup() {
        api.addEventListener?.("execution_start", () => setTimeout(pauseVhsPreviews, 100));
        api.addEventListener?.("mvls.h3.live", (event) => {
            const data = event?.detail;
            if (!data?.image) return;
            const promptId = String(data.prompt_id || "");
            for (const node of players) {
                const ui = node?._h3PlayerUI;
                if (!ui?.liveVideo) continue;
                // A worker can finish encoding a step after the run ended: never let that late
                // frame overwrite the take `finishLive` just loaded for the same prompt.
                if (promptId && ui.finishedPromptId === promptId) continue;
                if (promptId && ui.livePromptId && ui.livePromptId !== promptId
                    && Number(data.step) !== 1) continue;
                if (!promptId && Number(data.step) !== 1 && ui.liveClosedAt
                    && Date.now() - ui.liveClosedAt < 3000) continue;
                // A new sampling pass opens at step 1: start the clip over, not mid-noise.
                if (Number(data.step) === 1) {
                    if (promptId !== ui.livePromptId) liveClear(ui, false);
                    ui.finishedPromptId = "";
                    ui.liveClosedAt = 0;
                }
                if (promptId) ui.livePromptId = promptId;
                showLiveFrame(ui, data);
                renderPlayer(node);
            }
        });
        api.addEventListener?.("execution_success", (event) => {
            setTimeout(pauseVhsPreviews, 300);
            const promptId = String(event?.detail?.prompt_id || "");
            for (const node of players) {
                const ui = node?._h3PlayerUI;
                if (!ui || (!ui.liveActive && !ui.liveClip)) continue;
                ui.finishedPromptId = promptId || ui.livePromptId;
                ui.liveClosedAt = Date.now();
                // Stop the live loop at once; the finished take replaces it in this window.
                void finishLive(node);
            }
        });
        api.addEventListener?.("execution_error", (event) => {
            setTimeout(pauseVhsPreviews, 300);
            const promptId = String(event?.detail?.prompt_id || "");
            for (const node of players) {
                const ui = node?._h3PlayerUI;
                if (!ui?.liveActive) continue;
                ui.finishedPromptId = promptId || ui.livePromptId;
                ui.liveClosedAt = Date.now();
                ui.liveVideo.pause();
                ui.message = "render failed";
                renderPlayer(node);
            }
        });
        api.addEventListener?.("execution_interrupted", (event) => {
            setTimeout(pauseVhsPreviews, 300);
            const promptId = String(event?.detail?.prompt_id || "");
            for (const node of players) {
                const ui = node?._h3PlayerUI;
                if (!ui?.liveActive) continue;
                ui.finishedPromptId = promptId || ui.livePromptId;
                ui.liveClosedAt = Date.now();
                ui.liveVideo.pause();
                ui.message = "render interrupted — nothing was saved";
                renderPlayer(node);
            }
        });
        setInterval(() => {
            if (app.canvas?.isDragging) return;
            for (const node of players) void scanPlayer(node);
        }, 1000);
    },
});
