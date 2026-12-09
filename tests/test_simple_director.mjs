import { readFileSync } from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";

const source = readFileSync(new URL("../web/h3_studio_director_ls.js", import.meta.url), "utf8").replace(/^import .*;\r?\n/gm, "");
const context = vm.createContext({ app: { registerExtension() {} }, api: {}, console, setTimeout, clearTimeout, URLSearchParams });
vm.runInContext(source, context);
const evaluate = code => vm.runInContext(code, context);
assert.equal(evaluate("isDirector({type:'MiniMaxH3SimpleDirectorLS'})"), true);
// The fork must leave the upstream MV_Maker / Studio Director nodes alone.
assert.equal(evaluate("isDirector({type:'MiniMaxH3StudioDirector'})"), false);
assert.equal(evaluate("isDirector({type:'MiniMaxH3SimpleDirector'})"), false);
assert.equal(evaluate("h3FrameLength(10,true)"), 226);
assert.equal(evaluate("h3FrameLength(10,false)"), 243);
evaluate(`
    var song = {widgets:[{name:'audio',value:'song.mp3'}]};
    var graph = {links:{1:{origin_id:1}},getNodeById:id=>song,setDirtyCanvas(){}};
    var node = {type:'MiniMaxH3SimpleDirectorLS',graph,inputs:[{name:'master_audio',link:1}],widgets:[
        {name:'board_data',value:JSON.stringify({version:1,default:{theme:1,prompt:'',seed:11,take:1},clips:{}})},
        {name:'song_filename',value:''},{name:'selected_clip',value:1}],
        _h3DirectorUI:{selected:new Set([1]),status:{},settingsKey:''}};
    renderDirector=()=>{};
    durationCache.set('song.mp3',30);
    refreshDirector(node,true);
`);
assert.equal(evaluate("node._h3DirectorUI.clipCount"), 5);
assert.equal(evaluate("Object.values(parseBoard(node).clips).every(c=>c.seconds===7)"), true);
assert.doesNotMatch(evaluate("node._h3DirectorUI.status.textContent"), /global|override/i);
evaluate(`
    var board=parseBoard(node);
    board.clips['2'].seconds=6;
    board.clips['3'].seconds=8;
    board.clips['3'].prompt='unchanged user text';
    saveBoard(node,board);
    refreshDirector(node,true);
`);
assert.equal(evaluate("node._h3DirectorUI.timeline[2].start"), 316/24);
assert.equal(evaluate("node._h3DirectorUI.timeline[2].frames"), 192);
assert.equal(evaluate("parseBoard(node).clips['3'].prompt"), "unchanged user text");
assert.equal(evaluate("parseBoard(node).clips['1'].seconds"), 7);
evaluate(`
    board=parseBoard(node);
    for (const clip of Object.values(board.clips)) clip.seconds=1;
    saveBoard(node,board);
    refreshDirector(node,true);
`);
assert.ok(evaluate("node._h3DirectorUI.clipCount") > 5);
assert.equal(evaluate("Object.values(parseBoard(node).clips).every(c=>Number(c.seconds)>0)"), true);
assert.equal(evaluate("parseBoard(node).clips['6'].seconds"), 7);
assert.equal(evaluate("parseBoard(node).clips['3'].prompt"), "unchanged user text");
// Chain lane: the board preview has to produce exactly the numbers core.block_plan uses.
evaluate(`
    var song2 = {widgets:[{name:'audio',value:'song2.mp3'}]};
    var graph2 = {links:{2:{origin_id:2}},getNodeById:id=>song2,setDirtyCanvas(){}};
    var chain = {type:'MiniMaxH3SimpleDirectorLS',graph:graph2,inputs:[{name:'master_audio',link:2}],widgets:[
        {name:'board_data',value:JSON.stringify({version:1,default:{theme:1,prompt:'',seed:11,take:1},clips:{
            1:{seconds:9.4,next:'on'},2:{seconds:9.4,link:'chain'}}})},
        {name:'song_filename',value:''},{name:'selected_clip',value:1},
        {name:'project_name',value:'Proj'},{name:'seam_lane',value:'chain'}],
        _h3DirectorUI:{selected:new Set([1]),status:{},settingsKey:''}};
    renderDirector=()=>{};
    durationCache.set('song2.mp3',13);
    refreshDirector(chain,true);
`);
assert.equal(evaluate("parseBoard(chain).version"), 3);
assert.equal(evaluate("chain._h3DirectorUI.clipCount"), 2);
assert.match(evaluate("chain._h3DirectorUI.timeline[1].error"), /clip 1 has no ready take/);
assert.equal(evaluate("chain._h3DirectorUI.timeline[1].context"), 0);
evaluate("chain._h3DirectorUI.seam={clips:{1:{clip_status:{status:'ready',take:1}},2:{clip_status:{status:'ready',take:1}}}};refreshDirector(chain,true);");
// The explicit `next: on` pin costs clip 1 the frames the run cannot carry on top of its own
// 9.4 s interval; clip 2 keeps its interval and copies only the smallest legal head anchor.
assert.equal(evaluate("JSON.stringify(chain._h3DirectorUI.timeline.map(s=>[s.frames,s.context,s.tail,s.advance,s.outStartFrame,s.block]))"),
    JSON.stringify([[226, 0, 34, 192, 0, 1], [226, 5, 0, 221, 192, 1]]));
assert.match(evaluate("chain._h3DirectorUI.status.textContent"), /in 1 block; the cut is 413f/);
// The one-line status stays compact; the per-clip reasons live in CLIP TIMING STATUS.
assert.match(evaluate("chain._h3DirectorUI.status.textContent"),
    /[0-9]+ clip notes in CLIP TIMING STATUS/);
assert.doesNotMatch(evaluate("chain._h3DirectorUI.status.textContent"), /in the cut of the/);
assert.equal(evaluate("JSON.stringify(Object.entries(parseBoard(chain).clips).map(([key,c])=>[key,c.link,c.next]))"),
    JSON.stringify([["1", "auto", "on"], ["2", "chain", "auto"]]));
// Auto is the default on both sides: nothing has to be set for a board to chain whatever
// neighbour already has a take, and an empty board stays a plain hard cut.
evaluate(`
    var song3 = {widgets:[{name:'audio',value:'song3.mp3'}]};
    var graph3 = {links:{3:{origin_id:3}},getNodeById:id=>song3,setDirtyCanvas(){}};
    var auto = {type:'MiniMaxH3SimpleDirectorLS',graph:graph3,inputs:[{name:'master_audio',link:3}],widgets:[
        {name:'board_data',value:JSON.stringify({version:3,default:{theme:1,prompt:'',seed:11,take:1},clips:{
            1:{seconds:9.4},2:{seconds:9.4},3:{seconds:9.4}}})},
        {name:'song_filename',value:''},{name:'selected_clip',value:2},
        {name:'project_name',value:'Proj'},{name:'seam_lane',value:'chain'}],
        _h3DirectorUI:{selected:new Set([2]),status:{},settingsKey:''}};
    renderDirector=()=>{};
    durationCache.set('song3.mp3',22);
    refreshDirector(auto,true);
`);
assert.equal(evaluate("JSON.stringify(auto._h3DirectorUI.timeline.map(s=>[s.context,s.tail,s.advance,s.block]))"),
    JSON.stringify([[0, 0, 226, 1], [0, 0, 226, 2], [0, 0, 226, 3]]));
assert.equal(evaluate("auto._h3DirectorUI.timeline.map(s=>s.error).join('')"), "");
evaluate("auto._h3DirectorUI.seam={clips:{1:{clip_status:{status:'ready',take:1}},2:{clip_status:{status:'ready',take:1}},3:{clip_status:{status:'ready',take:1}}}};refreshDirector(auto,true);");
assert.equal(evaluate("JSON.stringify(auto._h3DirectorUI.timeline.map(s=>[s.context,s.tail,s.advance,s.block]))"),
    JSON.stringify([[0, 0, 226, 1], [5, 0, 221, 1], [5, 0, 221, 1]]));
assert.ok(evaluate("Object.values(parseBoard(auto).clips).every(c=>c.link==='auto'&&c.next==='auto')"));
assert.equal(evaluate("snapTail(39,226-39-17)"), 34);
assert.equal(evaluate("snapRun(40,226-5-17)"), 39);
// A settled reply outranks the guess: the server measured a finished file (192f, not the 226f
// this pass would generate), gave up the `auto` tails that would move a rendered successor off
// its own take, and pinned the unrendered clip 2 into exactly the gap clip 3's take leaves.
// It only counts while the reply still describes the board on screen, hence the matching key.
evaluate("auto._h3DirectorUI.seam={fit:{'1':8,'2':8.875,'3':5.166667},clips:{"
    + "1:{frames:226,context:0,tail:0,advance:192,measured:192,anchor_trim:0,clamped:0,clip_status:{status:'ready',take:1}},"
    + "2:{frames:226,context:5,tail:0,advance:213,measured:0,anchor_trim:34,clamped:-8,clip_status:{status:'empty'}},"
    + "3:{frames:124,context:0,tail:0,advance:124,measured:124,anchor_trim:0,clamped:0,clip_status:{status:'ready',take:1}}}};"
    + "auto._h3DirectorUI.seamKey=auto._h3DirectorUI.settingsKey;"
    + "auto._h3Settled=auto._h3DirectorUI.seam;"
    + "refreshDirector(auto,true);");
assert.equal(evaluate("JSON.stringify(auto._h3DirectorUI.timeline.map(s=>[s.context,s.tail,s.advance,s.outStartFrame,s.block]))"),
    JSON.stringify([[0, 0, 192, 0, 1], [5, 0, 213, 192, 1], [0, 0, 124, 405, 2]]));
// Same split for the settled reply: the status points at CLIP TIMING STATUS, where the
// measured take and the pinned gap are named.
assert.match(evaluate("auto._h3DirectorUI.status.textContent"),
    /[0-9]+ clip notes in CLIP TIMING STATUS/);
assert.match(evaluate("seamSummary(2, auto._h3DirectorUI.timeline[1], auto._h3DirectorUI.seam)"),
    /clip 3's take pins it to 213f \(-8f off the field\)/);
// The status reply arrives on its own, after the board was already drawn: it has to re-plan
// the timeline (and therefore the audio window) without waiting for another board edit.
evaluate("auto._h3DirectorUI.seam=auto._h3Settled;auto._h3DirectorUI.seamKey='';"
    + "var raw=parseBoard(auto);for(const c of Object.values(raw.clips)){delete c.link;delete c.next;}"
    + "saveBoard(auto,raw);refreshDirector(auto,true);");
assert.equal(evaluate("auto._h3DirectorUI.timeline[1].advance"), 221);
// renderDirector writes the link/next defaults back before the reply lands, so the board a
// fresh refresh would parse no longer matches the key the status was requested with.
evaluate("var norm=parseBoard(auto);"
    + "for(let i=1;i<=auto._h3DirectorUI.clipCount;i++)ensureClip(norm,i);saveBoard(auto,norm);");
evaluate("api.fetchApi=async(url)=>{api._statusUrl=url;return({json:async()=>auto._h3Settled});};");
await evaluate("fetchSeamStatus(auto, auto._h3DirectorUI.settingsKey)");
// The plan must come from the same folder as the clip files, or the preview mirrors another
// project's takes (the default root) while the render reads this board's.
assert.match(evaluate("api._statusUrl"), /target_root=video%2Fh3_music_video_studio_ls/);
assert.equal(evaluate("JSON.stringify(auto._h3DirectorUI.timeline.map(s=>[s.advance,s.outStartFrame]))"),
    JSON.stringify([[192, 0], [213, 192], [124, 405]]));
// The audio panel reads this window, so what is heard has to end where the assembled cut ends.
assert.equal(evaluate("JSON.stringify(Object.entries(audioPreviewWindow(auto._h3DirectorUI.timeline[1]).cut).map(([k,v])=>[k,Math.round(v*24)]))"),
    JSON.stringify([["start", 192], ["end", 405]]));
evaluate("delete api.fetchApi;");
// An error reply (a stale take, a plan that cannot settle) must not erase that geometry:
// losing the ready set would turn every seam into a hard cut and move the preview again.
evaluate("api.fetchApi=async()=>({json:async()=>({error:'clip 3 is stale'})});");
await evaluate("fetchSeamStatus(auto, auto._h3DirectorUI.settingsKey)");
assert.equal(evaluate("JSON.stringify(auto._h3DirectorUI.timeline.map(s=>[s.advance,s.outStartFrame]))"),
    JSON.stringify([[192, 0], [213, 192], [124, 405]]));
assert.match(evaluate("auto._h3DirectorUI.seam.error"), /stale/);
evaluate("delete api.fetchApi;");
// A reply for a different board is stale: the panel goes back to its own optimistic geometry,
// which only anchors on the clips its status reply reported as ready (clip 2 is empty).
evaluate("auto._h3DirectorUI.seamKey='other-board';refreshDirector(auto,true);");
assert.equal(evaluate("JSON.stringify(auto._h3DirectorUI.timeline.map(s=>[s.context,s.tail,s.advance,s.block]))"),
    JSON.stringify([[0, 0, 226, 1], [5, 0, 221, 1], [0, 0, 226, 2]]));
// FIT DURATIONS TO THE CUT writes the settled numbers back into the board, so the field, the
// timeline, the preview and the render all hold the same length; the settled reply belongs to
// this board, so the rewrite is the server's, not the panel's guess at it.
evaluate("auto._h3DirectorUI.seamKey=auto._h3DirectorUI.settingsKey;fitDurations(auto);");
assert.equal(evaluate("JSON.stringify(Object.entries(parseBoard(auto).clips).map(([key,c])=>[key,c.seconds]))"),
    JSON.stringify([["1", 8], ["2", 8.875], ["3", 5.166667]]));
evaluate("auto._h3DirectorUI.seamKey='other-board';refreshDirector(auto,true);");
assert.equal(evaluate("JSON.stringify(auto._h3DirectorUI.timeline.map(s=>[s.context,s.tail,s.advance,s.block]))"),
    JSON.stringify([[0, 0, 192, 1], [5, 0, 221, 1], [0, 0, 124, 2]]));
// The audio preview follows the cut, not the conditioned span: a chain-anchored clip is
// rendered `frames` long but only its `advance` frames from `outStart` reach the cut, so the
// board has to play the interval the clip file and the assembled video contain.
evaluate(`
    var anchored = timelinePlan(22, 9.4, {version:3,clips:{1:{seconds:9.4},2:{seconds:9.4},3:{seconds:3}}},
        false, new Set([1,2]), true)[2];
`);
assert.equal(evaluate("JSON.stringify([anchored.frames,anchored.context,anchored.advance,anchored.outStartFrame])"),
    JSON.stringify([107, 39, 68, 447]));
assert.equal(evaluate("JSON.stringify(Object.entries(audioPreviewWindow(anchored).cut).map(([k,v])=>[k,+(v*24).toFixed(4)]))"),
    JSON.stringify([["start", 447], ["end", 515]]));
assert.equal(evaluate("audioPreviewWindow(anchored).default"), "cut");
// The timeline is the promise: a 7 s chain clip keeps 170 frames of its own in the cut
// (7.083 s) and pays its 39-frame head anchor on top of that, same as core.block_plan.
evaluate("var ownCut = timelinePlan(22, 7, {version:3,clips:{1:{seconds:7},2:{seconds:7}}}, false, new Set([1]), true)[1];");
assert.equal(evaluate("JSON.stringify([ownCut.frames,ownCut.context,ownCut.advance,Math.round(ownCut.cutSeconds*1000)/1000,ownCut.shortBy])"),
    JSON.stringify([209, 39, 170, 7.083, 0]));
assert.equal(evaluate("JSON.stringify(Object.entries(audioPreviewWindow(anchored).span).map(([k,v])=>[k,+(v*24).toFixed(4)]))"),
    JSON.stringify([["start", 408], ["end", 515]]));
// An unanchored clip has nothing to subtract: its cut and its span are the same interval.
evaluate("var plain = timelinePlan(22, 9.4, {version:3,clips:{1:{seconds:9.4}}}, false, new Set(), true)[0];");
assert.equal(evaluate("audioPreviewWindow(plain).default"), "span");
assert.equal(evaluate("Math.abs(audioPreviewWindow(plain).cut.end-audioPreviewWindow(plain).span.end)<1e-9"), true);
// Typing a longer duration must be planned from the board, not from the reply computed for
// the old seconds: the old settled advance would snap the field straight back. An 8 s clip
// with a 39-frame head still has to fit one 226-frame run: 226 - 39 = 187 f = 7.791667 s.
evaluate(`
    var song5 = {widgets:[{name:'audio',value:'song5.mp3'}]};
    var graph5 = {links:{5:{origin_id:5}},getNodeById:id=>song5,setDirtyCanvas(){}};
    var widen = {type:'MiniMaxH3SimpleDirectorLS',graph:graph5,inputs:[{name:'master_audio',link:5}],widgets:[
        {name:'board_data',value:JSON.stringify({version:3,default:{theme:1,prompt:'',seed:11,take:1},clips:{
            1:{seconds:7,link:'auto',next:'auto'},2:{seconds:7,link:'auto',next:'auto'},
            3:{seconds:7,link:'auto',next:'auto'},4:{seconds:7,link:'auto',next:'auto'}}})},
        {name:'song_filename',value:''},{name:'selected_clip',value:4},
        {name:'project_name',value:'Proj'},{name:'seam_lane',value:'chain'}],
        _h3DirectorUI:{selected:new Set([4]),status:{},settingsKey:''}};
    renderDirector=()=>{};
    durationCache.set('song5.mp3',30);
    refreshDirector(widen,true);
    widen._h3DirectorUI.seam={clips:{
        1:{frames:175,context:0,tail:0,advance:175,measured:175,clip_status:{status:'ready',take:1}},
        2:{frames:192,context:39,tail:0,advance:153,measured:153,clip_status:{status:'ready',take:1}},
        3:{frames:209,context:39,tail:0,advance:170,measured:170,clip_status:{status:'ready',take:1}},
        4:{frames:209,context:39,tail:0,advance:170,measured:170,clip_status:{status:'ready',take:1}}}};
    widen._h3DirectorUI.seamKey=widen._h3DirectorUI.settingsKey;
    refreshDirector(widen,true);
    var wider=parseBoard(widen); wider.clips['4'].seconds=8; saveBoard(widen,wider);
    fitDurations(widen,[4],false);
`);
assert.equal(evaluate("parseBoard(widen).clips['4'].seconds"), 7.791667);
// Queue order: a tail pin renders the successor first; anchors that feed each other
// in one batch are reported instead of deadlocking.
assert.equal(evaluate("JSON.stringify(queueOrder([{index:1,context:0,tail:34},{index:2,context:0,tail:0}],[1,2],new Set()).ordered)"), "[2,1]");
assert.equal(evaluate("JSON.stringify(queueOrder([{index:1,context:0,tail:34},{index:2,context:39,tail:0}],[1,2],new Set()).cycle)"), "[1,2]");
assert.equal(evaluate("JSON.stringify(queueOrder([{index:1,context:0,tail:34},{index:2,context:39,tail:0}],[1,2],new Set([1,2])).ordered)"), "[1,2]");
// Clip file links: the newest file of the clip's own take number is automatic, a pinned
// file wins over it, and an unlinked clip has no file at all.
evaluate(`
    var files = [
        {name:'clip_0002_take_0001_00001-audio.mp4', clip:2, take:1, path:'/o/clip_0002_take_0001_00001-audio.mp4'},
        {name:'clip_0002_take_0002_00001-audio.mp4', clip:2, take:2, path:'/o/clip_0002_take_0002_00001-audio.mp4'},
        {name:'clip_0003_take_0001_00001-audio.mp4', clip:3, take:1, path:'/o/clip_0003_take_0001_00001-audio.mp4'}];
`);
assert.equal(evaluate("takeStem(2,11)"), "clip_0002_take_0011");
assert.equal(evaluate("clipFileLink({take:2}, files, 2).name"), "clip_0002_take_0002_00001-audio.mp4");
assert.equal(evaluate("clipFileLink({take:5}, files, 2).name"), "");
assert.match(evaluate("clipFileLink({take:5}, files, 2).state"), /nothing rendered for this take/);
assert.equal(evaluate("clipFileLink({take:5, file:'clip_0002_take_0001_00001-audio.mp4'}, files, 2).name"),
    "clip_0002_take_0001_00001-audio.mp4");
assert.equal(evaluate("clipFileLink({take:2, unlinked:true}, files, 2).name"), "");
assert.match(evaluate("clipFileLink({take:2, unlinked:true}, files, 2).state"), /unlinked/);
assert.match(evaluate("clipFileLink({take:2, file:'gone.mp4'}, files, 2).state"), /missing on disk/);
assert.equal(evaluate("clipFileLink({take:1}, files, 3).name"), "clip_0003_take_0001_00001-audio.mp4");
assert.match(evaluate("clipFileLink({take:2}, files, 3).state"), /nothing rendered for this take/);
evaluate(`
    var linked = {version:3, default:{theme:1,prompt:'',seed:11,take:1}, pins:{}, clips:{2:{seconds:1},3:{seconds:1},4:{seconds:1}}};
    ensureClip(linked,2).unlinked = true;
    ensureClip(linked,3).file = '  clip_0003_take_0001_00001-audio.mp4  ';
    ensureClip(linked,3);
    ensureClip(linked,4);
`);
assert.equal(evaluate("JSON.stringify(attachmentKey(linked))"),
    JSON.stringify([[2, true, ""], [3, false, "clip_0003_take_0001_00001-audio.mp4"]]));
assert.equal(evaluate("linked.clips[3].file"), "clip_0003_take_0001_00001-audio.mp4");
assert.equal(evaluate("'file' in linked.clips[2] || 'unlinked' in linked.clips[4]"), false);
// The panel itself: the select pins a file to the clip, UNLINK takes the clip out of the
// seams and the assembly, RELINK returns it to the automatic newest take.
evaluate(`
    var shim=tag=>({tag,style:{},children:[],disabled:false,value:'',title:'',
        get textContent(){return this._text||''},set textContent(value){this._text=value},
        append(...items){this.children.push(...items)},
        addEventListener(name,handler){(this._events??={})[name]=handler},
        fire(name){this._events?.[name]?.({preventDefault(){},stopPropagation(){}})},
        get options(){return this.children.filter(item=>item.tag==='option')}});
    document={createElement:tag=>shim(tag)};
    renderDirector=()=>{};
    var fileNode={type:'MiniMaxH3SimpleDirectorLS',graph:{setDirtyCanvas(){}},inputs:[],widgets:[
        {name:'board_data',value:JSON.stringify({version:3,default:{theme:1,prompt:'',seed:7,take:2},clips:{2:{seconds:9.4,take:2}}})},
        {name:'project_name',value:'Proj'},{name:'target_root',value:'video/x'},{name:'selected_clip',value:2},
        {name:'seam_lane',value:'chain'}],
        _h3DirectorUI:{selected:new Set([2]),status:{},settingsKey:'',files:[
            {name:'clip_0002_take_0001_00001-audio.mp4',clip:2,take:1,path:'/p/clip_0002_take_0001_00001-audio.mp4'},
            {name:'clip_0002_take_0002_00001-audio.mp4',clip:2,take:2,path:'/p/clip_0002_take_0002_00001-audio.mp4'}],
            clipsSubfolder:'',clipsDir:'/p',filesError:''}};
`);
evaluate(`
    var panel=null;
    var rebuild=()=>{var board=parseBoard(fileNode);panel=clipFileControls(fileNode,board,ensureClip(board,2),2,fileNode._h3DirectorUI);};
    rebuild();
`);
assert.match(evaluate("panel.children[0].textContent"), /automatic: the newest take/);
assert.equal(evaluate("panel.children[1].textContent"), "clip_0002_take_0002_00001-audio.mp4");
assert.equal(evaluate("panel.children[1].title"), "/p/clip_0002_take_0002_00001-audio.mp4");
assert.equal(evaluate("panel.children[2].children[0].children[1].options.length"), 4);
assert.match(evaluate("panel.children[2].children[1].textContent"), /UNLINK FILE/);
assert.equal(evaluate("panel.children[2].children[2].disabled"), false);
evaluate(`
    var select=panel.children[2].children[0].children[1];
    select.value='clip_0002_take_0001_00001-audio.mp4';
    select.fire('change');
`);
assert.equal(evaluate("parseBoard(fileNode).clips['2'].file"), "clip_0002_take_0001_00001-audio.mp4");
assert.equal(evaluate("clipFileLink(parseBoard(fileNode).clips['2'], fileNode._h3DirectorUI.files, 2).name"),
    "clip_0002_take_0001_00001-audio.mp4");
assert.match(evaluate("clipFileLink(parseBoard(fileNode).clips['2'], fileNode._h3DirectorUI.files, 2).state"), /pinned/);
evaluate("rebuild();");
assert.match(evaluate("panel.children[2].children[1].textContent"), /UNLINK FILE/);
evaluate("panel.children[2].children[1].fire('click');");
assert.equal(evaluate("JSON.stringify(attachmentKey(parseBoard(fileNode)))"), JSON.stringify([[2, true, ""]]));
evaluate("rebuild();");
assert.match(evaluate("panel.children[0].textContent"), /unlinked: no file/);
assert.equal(evaluate("panel.children[1].textContent"), "no attached file");
assert.equal(evaluate("panel.children[2].children[2].disabled"), true);
assert.match(evaluate("panel.children[2].children[1].textContent"), /RELINK \(auto\)/);
evaluate("panel.children[2].children[1].fire('click');");
assert.equal(evaluate("JSON.stringify(attachmentKey(parseBoard(fileNode)))"), "[]");
assert.equal(evaluate("clipFileLink(parseBoard(fileNode).clips['2'], fileNode._h3DirectorUI.files, 2).name"),
    "clip_0002_take_0002_00001-audio.mp4");
// The duration spinner walks delivered lengths: one frame on an exact cut, the next H3
// grid value otherwise, so clicking up/down does not get snapped back.
evaluate(`
    var song6 = {widgets:[{name:'audio',value:'song6.mp3'}]};
    var graph6 = {links:{6:{origin_id:6}},getNodeById:id=>song6,setDirtyCanvas(){}};
    var stepNode = {type:'MiniMaxH3SimpleDirectorLS',graph:graph6,inputs:[{name:'master_audio',link:6}],widgets:[
        {name:'board_data',value:JSON.stringify({version:3,default:{theme:1,prompt:'',seed:1,take:1},clips:{
            1:{seconds:6.2,link:'cut',next:'off'},2:{seconds:6.2,link:'cut',next:'off'}}})},
        {name:'song_filename',value:''},{name:'selected_clip',value:1},
        {name:'project_name',value:'Proj'},{name:'seam_lane',value:'chain'}],
        _h3DirectorUI:{selected:new Set([1]),status:{},settingsKey:''}};
    renderDirector=()=>{};
    durationCache.set('song6.mp3',11.5);
    refreshDirector(stepNode,true);
`);
assert.equal(evaluate("stepNode._h3DirectorUI.timeline[0].advance"), 149);
assert.equal(evaluate("stepClipDuration(stepNode,1,1)"), true);
assert.equal(evaluate("parseBoard(stepNode).clips['1'].seconds"), 150 / 24);
assert.equal(evaluate("stepNode._h3DirectorUI.timeline[0].advance"), 150);
assert.equal(evaluate("stepClipDuration(stepNode,1,-1)"), true);
assert.equal(evaluate("parseBoard(stepNode).clips['1'].seconds"), 6.208333);
evaluate(`
    var song7 = {widgets:[{name:'audio',value:'song7.mp3'}]};
    var graph7 = {links:{7:{origin_id:7}},getNodeById:id=>song7,setDirtyCanvas(){}};
    var gridNode = {type:'MiniMaxH3SimpleDirectorLS',graph:graph7,inputs:[{name:'master_audio',link:7}],widgets:[
        {name:'board_data',value:JSON.stringify({version:3,default:{theme:1,prompt:'',seed:1,take:1},clips:{
            1:{seconds:6.2,link:'cut',next:'auto'},2:{seconds:6.2,link:'auto',next:'off'}}})},
        {name:'song_filename',value:''},{name:'selected_clip',value:1},
        {name:'project_name',value:'Proj'},{name:'seam_lane',value:'chain'}],
        _h3DirectorUI:{selected:new Set([1]),status:{},settingsKey:''}};
    durationCache.set('song7.mp3',11.5);
    refreshDirector(gridNode,true);
`);
assert.equal(evaluate("gridNode._h3DirectorUI.timeline[0].advance"), 141);
assert.equal(evaluate("stepClipDuration(gridNode,1,1)"), true);
assert.equal(evaluate("parseBoard(gridNode).clips['1'].seconds"), 6.583333);
console.log("Simple Director: explicit durations persist, edits shift later intervals, new clips get individual values, prompts survive, 10-second memory limit is respected. Chain lane: the clip's own interval is the claim on the run and the anchors give frames back, a settled reply carries the measured take length and pins an unrendered clip into the gap its finished successor leaves, FIT writes those lengths back, degrade with no take, 17-cycle tail snap, queue order and mutual-pin cycle, and the duration spinner walks delivered lengths (one frame on an exact cut, the next H3 value otherwise). Clip files: automatic newest-take name, pinned file, unlinked clip, and the panel select plus UNLINK/RELINK write the board fields.");
