// The Clip Player's own list logic: what exists on disk, which take record belongs to a
// clip, and how the stitched windows are reported back.
import { readFileSync } from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";

const source = readFileSync(new URL("../web/h3_clip_player_ls.js", import.meta.url), "utf8").replace(/^import .*;\r?\n/gm, "");
const context = vm.createContext({ app: { registerExtension() {} }, api: {}, console, setTimeout, clearTimeout, atob, Blob, URL, URLSearchParams });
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
// Live sampling: a step's MP4 takes over the result player and the stop button is shown;
// PLAY puts the rendered take back. The clip is a blob, so only the state is asserted.
evaluate(`
    var liveUi = {
        liveVideo: {style:{}, pause(){}, removeAttribute(){}, load(){},
                    play(){ return Promise.resolve(); }, currentTime: 1.2, duration: 7.0},
        video: {style:{}, pause(){}},
        liveActive: false, liveUrl: "", liveStep: "", message: "",
    };
    showLiveFrame(liveUi, {image: "AAAA", mime: "video/mp4", step: 3, total: 20, frames: 179, fps: 24, clip: 4});
`);
assert.equal(evaluate("liveUi.liveActive"), true);
assert.equal(evaluate("liveUi.liveClip"), 4);
assert.equal(evaluate("liveUi.liveVideo.style.display"), "block");
assert.equal(evaluate("liveUi.video.style.display"), "none");
assert.equal(evaluate("liveUi.liveStep"), "3/20");
assert.match(evaluate("liveUi.message"), /live render — step 3\/20 \(179f at 24 fps\)/);
assert.match(evaluate("liveUi.liveVideo.src"), /^blob:/);
evaluate("liveClear(liveUi);");
assert.equal(evaluate("liveUi.liveActive"), false);
assert.equal(evaluate("liveUi.liveClip"), 0);
assert.equal(evaluate("liveUi.liveVideo.style.display"), "none");
assert.equal(evaluate("liveUi.video.style.display"), "block");
// VHS save nodes autoplay their preview after a render. In a graph that has our player the
// preview is paused instead, while a graph without our nodes is left alone.
evaluate(`
    var vhsPreview = {name: "videopreview", value: {paused: false},
                      videoEl: {paused: false, pause(){ this.paused = true; }}};
    var vhsNode = {type: "VHS_VideoCombine", widgets: [vhsPreview]};
    app.graph = {_nodes: [{type: "MiniMaxH3LsClipPlayerLS"}, vhsNode]};
    pauseVhsPreviews();
`);
assert.equal(evaluate("vhsPreview.value.paused"), true);
assert.equal(evaluate("vhsPreview.videoEl.paused"), true);
evaluate(`
    var otherPreview = {name: "videopreview", value: {paused: false},
                        videoEl: {paused: false, pause(){ this.paused = true; }}};
    app.graph = {_nodes: [{type: "SomeOtherNode"},
                          {type: "VHS_VideoCombine", widgets: [otherPreview]}]};
    pauseVhsPreviews();
`);
assert.equal(evaluate("otherPreview.value.paused"), false);
evaluate("delete app.graph;");
// The Director owns project_name / target_root; the player's linked inputs must follow the
// Director's current widgets, not the stale copy saved on the player, or changing the
// output folder keeps rescanning the old project until the link is re-made by hand.
evaluate(`
    var directorNode = {id:1, type:'MiniMaxH3SimpleDirectorLS', inputs:[], widgets:[
        {name:'project_name', value:'My Music Video'}, {name:'target_root', value:'video/new_project'}]};
    var playerNode = {id:2, type:'MiniMaxH3LsClipPlayerLS',
        inputs:[{name:'project_name', link:11}, {name:'target_root', link:12}],
        widgets:[{name:'project_name', value:'Stale Project'}, {name:'target_root', value:'video/old_dir'}]};
    var linkGraph = {links:{11:{origin_id:1,origin_slot:6}, 12:{origin_id:1,origin_slot:16}},
        getNodeById(id){ return id === 1 ? directorNode : id === 2 ? playerNode : null; }};
    playerNode.graph = linkGraph;
    directorNode.graph = linkGraph;
`);
assert.equal(evaluate("settingText(playerNode,'project_name','')"), "My Music Video");
assert.equal(evaluate("settingText(playerNode,'target_root','video/fallback')"), "video/new_project");
evaluate("directorNode.widgets[1].value='video/renamed';");
assert.equal(evaluate("settingText(playerNode,'target_root','video/fallback')"), "video/renamed");
evaluate(`
    var unlinked = {inputs:[{name:'target_root', link:null}],
        widgets:[{name:'target_root', value:'video/local'}]};
    api.fetchApi = async (url) => { api._playerScanUrl = url; return {json: async () => ({exists:true, clips_dir:'/p', files:[], takes:[]})}; };
    renderPlayer = () => {};
    playerNode._h3PlayerUI = {busy:false, scanKey:'', scannedAt:0, data:null, scanError:'', byClip:new Map(), selection:new Set()};
`);
assert.equal(evaluate("settingText(unlinked,'target_root','video/fallback')"), "video/local");
await evaluate("scanPlayer(playerNode, true)");
assert.match(evaluate("api._playerScanUrl"), /mvls_ls\/clips\?/);
assert.match(evaluate("api._playerScanUrl"), /target_root=video%2Frenamed/);
assert.match(evaluate("api._playerScanUrl"), /project=My\+Music\+Video/);
evaluate("delete api.fetchApi;");
console.log("Clip Player: clips come only from rendered files, the newest take record wins, a file without a record is played whole, seam windows and selection round-trip. Live render steps take over the player while sampling. VHS preview autoplay is paused in this workflow.");
