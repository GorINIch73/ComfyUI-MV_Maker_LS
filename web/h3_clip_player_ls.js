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
    const project = String(widget(node, "project_name")?.value ?? "");
    const targetRoot = String(widget(node, "target_root")?.value ?? DEFAULT_TARGET_ROOT);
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

async function playSelected(node) {
    const ui = node?._h3PlayerUI;
    if (!ui || ui.busy) return;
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
                project: String(widget(node, "project_name")?.value ?? ""),
                target_root: String(widget(node, "target_root")?.value ?? DEFAULT_TARGET_ROOT),
                clips,
                trim: ui.trim,
            }),
        });
        const data = await response.json?.();
        if (!response.ok || data?.error) throw new Error(data?.error ?? `the server answered ${response.status}`);
        ui.parts = Array.isArray(data.parts) ? data.parts : [];
        ui.video.src = api.apiURL(`/mvls_ls/media?${new URLSearchParams({ path: data.path })}`);
        ui.video.currentTime = 0;
        await ui.video.play();
        ui.message = `Playing ${data.name} — ${ui.parts.length} part${ui.parts.length === 1 ? "" : "s"}, `
            + `${data.frames} frames (${(Number(data.frames) / FPS).toFixed(3)}s).`;
    } catch (error) {
        ui.message = `Preview failed: ${error?.message ?? error}`;
    } finally {
        ui.busy = false;
        renderPlayer(node);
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
        root, status, video, messageBox: message, clipGrid, controls, info,
        data: null, byClip: new Map(), parts: [], message: "",
        scanKey: "", scannedAt: 0, scanError: "",
        selection: new Set(), primary: 0, multiMode: false, trim: true, busy: false,
    };
    node._h3PlayerUI = ui;

    ui.multiButton = button("Multi-select: OFF", () => {
        ui.multiMode = !ui.multiMode;
        renderPlayer(node);
    });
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
        checkbox("loop", false, (value) => { video.loop = value; }),
        rescanButton,
        ui.playButton,
    );

    root.append(status, video, message, controls, clipGrid, info);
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
    },
    async setup() {
        setInterval(() => {
            if (app.canvas?.isDragging) return;
            for (const node of players) void scanPlayer(node);
        }, 1000);
    },
});
