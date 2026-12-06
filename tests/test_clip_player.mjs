// The Clip Player's own list logic: what exists on disk, which take record belongs to a
// clip, and how the stitched windows are reported back.
import { readFileSync } from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";

const source = readFileSync(new URL("../web/h3_clip_player_ls.js", import.meta.url), "utf8").replace(/^import .*;\r?\n/gm, "");
const context = vm.createContext({ app: { registerExtension() {} }, api: {}, console, setTimeout, clearTimeout });
vm.runInContext(source, context);
const evaluate = code => vm.runInContext(code, context);

assert.equal(evaluate("isPlayer({type:'MiniMaxH3LsClipPlayerLS'})"), true);
assert.equal(evaluate("isPlayer({type:'MiniMaxH3StudioDirector'})"), false);
assert.equal(evaluate("isPlayer({type:'MiniMaxH3SimpleDirectorLS'})"), false);

evaluate(`
    var listing = {files:[
            {name:'clip_0001_take_0001_00001-audio.mp4', clip:1, take:1, created:'2026-12-01T10:00:00', bytes:20},
            {name:'clip_0001_take_0002_00001-audio.mp4', clip:1, take:2, created:'2026-12-02T10:00:00', bytes:30},
            {name:'clip_0002_take_0001_00001-audio.mp4', clip:2, take:1, created:'2026-12-03T10:00:00', bytes:40},
            {name:'hand_rolled_take.mp4', clip:null, take:0, created:'2026-12-04T10:00:00', bytes:5}],
        takes:[
            {clip:1, take:1, created:'2026-12-01T10:00:00', frames:226, context:0, tail:34, advance:192, start_frame:0},
            {clip:1, take:2, created:'2026-12-02T10:00:00', frames:226, context:39, tail:34, advance:153, start_frame:0},
            {clip:9, take:1, created:'2026-12-05T10:00:00', frames:226, context:0, tail:0, advance:226, start_frame:0}]};
    var index = clipIndex(listing);
`);
// Only clips with a video on disk are offered; a record of a clip with no file is not.
assert.equal(evaluate("JSON.stringify([...index.keys()])"), "[1,2]");
assert.equal(evaluate("index.get(1).record.take"), 2);
assert.equal(evaluate("index.get(1).file.name"), "clip_0001_take_0002_00001-audio.mp4");
assert.equal(evaluate("index.get(1).files[0].name"), "clip_0001_take_0001_00001-audio.mp4");
assert.equal(evaluate("index.get(2).record"), null);
assert.equal(evaluate("describePart({clip:1,take:2,name:'clip_0001_take_0002.mp4',window:[39,192],advance:153,planned_frames:226,context:39,tail:34})"),
    "clip 1 take 2 — clip_0001_take_0002.mp4: frames 39..192, kept 153f of 226f (dropped 39 head, 34 tail)");
assert.equal(evaluate("describePart({clip:2,take:1,name:'clip_0002_take_0001.mp4',window:[0,226],advance:226,context:0,tail:0})"),
    "clip 2 take 1 — clip_0002_take_0001.mp4: frames 0..226, 226f, no seam geometry recorded");
assert.equal(evaluate("selectionText(new Set([3,1,2]))"), "1,2,3");
assert.equal(evaluate("JSON.stringify([...parseSelection('4, 2 ,x', new Set([1,2,3]))])"), "[2]");
assert.equal(evaluate("formatSize(2 * 1024 * 1024)"), "2.0 MB");
assert.equal(evaluate("formatClock(39 / 24)"), "00:01.625");
console.log("Clip Player: clips come only from rendered files, the newest take record wins, a file without a record is played whole, seam windows and selection round-trip.");
