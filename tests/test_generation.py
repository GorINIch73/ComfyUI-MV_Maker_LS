"""Generation-only checks; no ComfyUI installation or model weights required."""
import importlib
import json
import math
import subprocess
import tempfile
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "mv_maker_test_package"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
sys.modules.setdefault("folder_paths", types.ModuleType("folder_paths"))
sys.modules["folder_paths"].get_output_directory = lambda: str(ROOT / "tests" / "_no_such_output")
nodes = importlib.import_module(f"{PACKAGE}.nodes")
core = importlib.import_module(f"{PACKAGE}.core")
seams = importlib.import_module(f"{PACKAGE}.seams")


class GenerationTests(unittest.TestCase):
    def test_frame_rule_and_ten_second_limit(self):
        self.assertEqual(core.simple_clip_frames(6), 141)
        self.assertEqual(core.simple_clip_frames(8), 192)
        self.assertEqual(core.simple_clip_frames(10), 226)
        for bad in (0, -1, 11, math.nan, math.inf):
            with self.assertRaises(ValueError):
                core.simple_clip_frames(bad)

    def test_individual_durations_required(self):
        with self.assertRaisesRegex(ValueError, "clip 2"):
            core.explicit_board_timing(json.dumps({"clips": {"1": {"seconds": 6}}}), 12)

    def test_selected_clip_and_lazy_bank_routing(self):
        audio = {"waveform": types.SimpleNamespace(shape=(1, 2, 333000), ndim=3), "sample_rate": 24000}
        board = json.dumps({"default": {"theme": 1}, "clips": {
            "1": {"seconds": 6, "theme": 1, "prompt": "first", "seed": 11, "take": 2},
            "2": {"seconds": 8, "theme": 2, "prompt": "second", "seed": 22, "take": 3}}})
        bank = nodes.MiniMaxH3SimpleReferenceBankLS().build("Location 2", ref_image_1="face", ref_image_2="outfit")[0]
        director = nodes.MiniMaxH3SimpleDirectorLS()
        self.assertEqual(director.check_lazy_status(audio, 2, "project", board, "song.mp3"), ["theme_2"])
        result = director.direct(audio, 2, "project", board, "song.mp3", theme_2=bank)
        self.assertEqual(result[:7], (2, 141 / 24, 192, "second", 22, 3, "project"))
        self.assertIs(result[7], bank)
        with self.assertRaisesRegex(ValueError, "unconnected"):
            director.direct(audio, 2, "project", board, "song.mp3")
        clamped = director.direct(audio, 9999, "project", board, "song.mp3", theme_2=bank)
        self.assertEqual(clamped[:7], result[:7])

    def test_reference_order_and_native_encoder_delegation(self):
        native = types.ModuleType("comfy_extras.nodes_minimax_h3")
        captured = []
        def execute(**kwargs):
            captured.append(kwargs)
            return types.SimpleNamespace(result=("conditioning", "latent"))
        native.MiniMaxH3ReferenceToVideo = types.SimpleNamespace(execute=execute)
        with patch.dict(sys.modules, {"comfy_extras": types.ModuleType("comfy_extras"),
                                     "comfy_extras.nodes_minimax_h3": native}):
            result = nodes.MiniMaxH3SimpleReferenceToVideoLS().encode(
                {"images": ["face", "outfit", "location", None]}, "clip", "vae", "audio", "unchanged", 1088, 1920, 192)
        self.assertEqual(result, ("conditioning", "latent"))
        self.assertEqual(len(captured), 1)
        self.assertEqual(list(captured[0]["ref_images"].values()), ["face", "outfit", "location"])
        self.assertEqual(captured[0]["prompt"], "unchanged")

    def test_generation_only_registration_and_schemas(self):
        self.assertEqual(set(nodes.NODE_CLASS_MAPPINGS), {
            "MiniMaxH3SimpleDirectorLS", "MiniMaxH3SimpleReferenceBankLS",
            "MiniMaxH3SimpleReferenceToVideoLS", "MiniMaxH3StudioTakeFilenamePrefixLS",
            "MiniMaxH3LsSeamLatents", "MiniMaxH3LsClipLatentSave", "MiniMaxH3LsTailGuide",
            "MiniMaxH3LsSeamFrames", "MiniMaxH3LsSeamTrim", "MiniMaxH3LsAssembly",
            "MiniMaxH3LsClipPlayerLS"})
        for node in (nodes.MiniMaxH3LsSeamLatents, nodes.MiniMaxH3LsClipLatentSave,
                     nodes.MiniMaxH3LsTailGuide, nodes.MiniMaxH3LsSeamFrames,
                     nodes.MiniMaxH3LsSeamTrim):
            self.assertIn(nodes.PLAN_TYPE, str(node.INPUT_TYPES()))
        schema = nodes.MiniMaxH3SimpleDirectorLS.INPUT_TYPES()["required"]
        self.assertNotIn("clip_seconds", schema)
        self.assertNotIn("context_frames", schema)
        self.assertNotIn("prompt_fragment", nodes.MiniMaxH3SimpleReferenceBankLS.INPUT_TYPES()["required"])
        self.assertFalse((ROOT / "folder_assembly.py").exists())
        self.assertFalse((ROOT / "web/h3_studio_folder_assembler.js").exists())

    def test_fork_identity_does_not_collide_with_upstream(self):
        # Both packs may sit in custom_nodes at once: LiteGraph node types, the
        # reference-bank data type, the frontend extension and the output root
        # must all be fork-only names.
        upstream = {"MiniMaxH3SimpleDirector", "MiniMaxH3SimpleReferenceBank",
                    "MiniMaxH3SimpleReferenceToVideo", "MiniMaxH3StudioTakeFilenamePrefix"}
        registered = set(nodes.NODE_CLASS_MAPPINGS)
        registered |= set(nodes.NODE_DISPLAY_NAME_MAPPINGS)
        self.assertFalse(registered & upstream)
        for name in registered:
            self.assertTrue("LS" in name or "Ls" in name, name)
        optional = nodes.MiniMaxH3SimpleDirectorLS.INPUT_TYPES()["optional"]
        theme_sockets = {key: kind for key, kind in optional.items() if key.startswith("theme_")}
        self.assertEqual(len(theme_sockets), core.MAX_THEME_BANKS)
        self.assertTrue(all(kind[0] == "H3_STUDIO_THEME_LS" for kind in theme_sockets.values()))
        self.assertEqual(nodes.MiniMaxH3SimpleReferenceBankLS.RETURN_TYPES, ("H3_STUDIO_THEME_LS",))
        self.assertEqual(nodes.MiniMaxH3StudioTakeFilenamePrefixLS.INPUT_TYPES()["required"]["target_root"][1]["default"],
                         "video/h3_music_video_studio_ls")
        web_text = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "web").glob("*.js"))
        self.assertIn('name: "mvls.', web_text)
        for name in upstream | {"MiniMaxH3StudioDirector"}:
            self.assertNotIn(f'"{name}"', web_text)
        for path in (ROOT / "workflows").glob("*.json"):
            text = path.read_text(encoding="utf-8")
            for name in upstream:
                self.assertNotIn(f'"{name}"', text)
            self.assertNotIn('"H3_STUDIO_THEME"', text)

    def test_template_graph_and_blank_media_state(self):
        for path in list((ROOT / "workflows").glob("*.json")):
            w = json.loads(path.read_text(encoding="utf-8"))
            ns = {n["id"]: n for n in w["nodes"]}
            for lid, src, out, dst, inp, typ in w["links"]:
                self.assertIn(lid, ns[src]["outputs"][out]["links"])
                self.assertEqual(ns[dst]["inputs"][inp]["link"], lid)
            for n in ns.values():
                if n["type"] == "MiniMaxH3StudioTakeFilenamePrefixLS":
                    # The clip MP4 lands wherever this socket points, so it must carry
                    # the Director's target_root, not the node's default widget.
                    self.assertNotIn(None, [i["link"] for i in n["inputs"] if i["name"] == "target_root"])
                self.assertNotIn("FolderAssembler", n["type"])
                self.assertNotIn("FaceRefine", n["type"])
                self.assertNotIn("widgets_values_named", n)
                if n["type"] in ("LoadAudio", "LoadImage"):
                    self.assertEqual(n["widgets_values"][0], "")
                if n["type"] == "MiniMaxH3SimpleDirectorLS":
                    self.assertEqual(n["widgets_values"][0], 1)
                    self.assertEqual(json.loads(n["widgets_values"][2])["clips"], {})
                    self.assertEqual(n["widgets_values"][3], "")
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("Folder Assembly", text)
            self.assertNotIn("Melt MV - Master Song", text)

    def test_project_clip_take_filename(self):
        with patch.object(nodes.folder_paths, "get_output_directory", return_value=str(ROOT), create=True):
            prefix, folder = nodes.MiniMaxH3StudioTakeFilenamePrefixLS().build("My Project", 2, 3, "video/h3_music_video_studio_ls")
        self.assertEqual(prefix, "video/h3_music_video_studio_ls/My_Project/clips/clip_0002_take_0003")
        self.assertTrue(folder.endswith(str(Path("My_Project/clips"))))

    def test_snap_context_stays_on_h3_grid(self):
        self.assertEqual(core.snap_context(0, 226), 0)
        self.assertEqual(core.snap_context(39, 226), 39)
        self.assertEqual(core.snap_context(50, 226), 39)
        self.assertEqual(core.snap_context(1000, 226), 192)
        self.assertEqual(core.snap_context(39, 5), 0)
        self.assertEqual(core.snap_run(1000, 225), 209)
        self.assertEqual(core.snap_run(39, 20), 5)
        self.assertEqual(core.snap_run(10, 4), 0)

    def test_block_plan_chained_block_overlaps_and_reports_trim(self):
        links = [("cut", 0), ("chain", 39), ("chain", 39), ("cut", 0), ("chain", 39)]
        clips = {str(i): {"seconds": 6.0, "link": link, "context": context}
                 for i, (link, context) in enumerate(links, start=1)}
        _, plan = core.block_plan(json.dumps({"clips": clips}), 28.0, allow_chain=True, ready=range(1, 6))
        steps = list(plan.values())
        # `next` is unset, so auto pins every clip whose successor is already rendered.
        self.assertEqual([step["next"] for step in steps], ["auto"] * 5)
        self.assertEqual([step["context"] for step in steps], [0, 39, 39, 0, 39])
        self.assertEqual([step["tail"] for step in steps], [34, 34, 34, 34, 0])
        self.assertEqual([step["trim"] for step in steps], [34, 73, 73, 34, 39])
        # Both anchors fit on top of the 6 s interval, so the run grows to carry them and the
        # clip still plays for its own interval: 141 frames unchained, 136 chained (the grid
        # only delivers whole 17-frame cycles once a `5 + 17k` head is copied out).
        self.assertEqual([step["advance"] for step in steps], [141, 136, 136, 141, 136])
        self.assertEqual([step["frames"] for step in steps], [175, 209, 209, 175, 175])
        self.assertEqual([step["anchor_trim"] for step in steps], [0, 0, 0, 0, 0])
        self.assertEqual([step["start_frame"] for step in steps], [0, 102, 238, 413, 515])
        self.assertEqual([step["block"] for step in steps], [1, 1, 1, 2, 2])
        self.assertEqual(sum(step["advance"] for step in steps), 690)

    def test_board_v1_plans_like_upstream_and_normalizes_to_v2(self):
        v1 = json.dumps({"version": 1, "default": {"theme": 1},
                         "clips": {"1": {"seconds": 6}, "2": {"seconds": 8}}})
        normalized, frames = core.explicit_board_timing(v1, 333 / 24)
        self.assertEqual(frames, {1: 141, 2: 192})
        board = json.loads(normalized)
        self.assertEqual(board["version"], core.BOARD_VERSION)
        self.assertEqual([board["clips"][key]["link"] for key in ("1", "2")], ["cut", "cut"])
        self.assertEqual([board["clips"][key]["block"] for key in ("1", "2")], [1, 2])
        self.assertAlmostEqual(board["clips"]["2"]["seconds"], 192 / 24.0)

    def test_chain_is_rejected_until_the_chain_lane_is_wired(self):
        chained = json.dumps({"clips": {"1": {"seconds": 9.4},
                                        "2": {"seconds": 9.4, "link": "chain"}}})
        with self.assertRaisesRegex(ValueError, "Chain workflow lane"):
            core.block_plan(chained, 30)
        with self.assertRaisesRegex(ValueError, "clip 1 cannot chain"):
            core.block_plan(json.dumps({"clips": {"1": {"seconds": 9.4, "link": "chain"}}}), 30, allow_chain=True)
        # The anchor is a want, not a licence to starve the clip: a 0.25 s chained clip takes
        # the largest legal head run that still leaves one H3 period. Only a clip that cannot
        # hold the smallest legal run at all is refused.
        _, squeezed = core.block_plan(json.dumps({"clips": {"1": {"seconds": 9.4},
                                                           "2": {"seconds": 0.25, "link": "chain"}}}),
                                      243 / 24, allow_chain=True, ready={1})
        self.assertEqual((squeezed[2]["context"], squeezed[2]["advance"]), (22, 17))
        with self.assertRaisesRegex(ValueError, "no room"):
            core.block_plan(json.dumps({"clips": {"1": {"seconds": 9.4},
                                                 "2": {"seconds": 0.25, "link": "chain",
                                                       "context": 5}}}),
                            243 / 24, allow_chain=True, ready={1})
        _, normalized_blocks = core.block_plan(json.dumps({"clips": {"1": {"seconds": 9.4},
                                                                    "2": {"seconds": 9.4, "block": 5}}}), 18.0)
        self.assertEqual(normalized_blocks[2]["block"], 2)
        audio = {"waveform": types.SimpleNamespace(shape=(1, 2, 288000), ndim=3), "sample_rate": 24000}
        with self.assertRaisesRegex(ValueError, "Chain workflow lane"):
            nodes.MiniMaxH3SimpleDirectorLS()._plan(audio, chained, 1)

    def test_last_unrendered_clip_is_trimmed_to_fit_before_the_song_ends(self):
        board = json.dumps({"clips": {
            "1": {"seconds": 5.0},
            "2": {"seconds": 3.75, "link": "auto"},
            "3": {"seconds": 3.0}}})
        _, plan = core.block_plan(board, 8.5, allow_chain=True, ready={1})
        self.assertEqual(sorted(plan), [1, 2])
        step = plan[2]
        self.assertEqual((step["context"], step["tail"]), (39, 0))
        self.assertEqual(step["frames"], 107)
        self.assertEqual(step["advance"], 68)
        self.assertLessEqual(step["start_frame"] + step["frames"], 8.5 * 24)

    def test_seams_default_to_auto_on_both_sides(self):
        board = json.dumps({"clips": {str(index): {"seconds": 6.0} for index in range(1, 4)}})
        _, plan = core.block_plan(board, 413 / 24, allow_chain=True, ready={1, 2, 3})
        self.assertEqual([step["link"] for step in plan.values()], ["auto"] * 3)
        self.assertEqual([step["next"] for step in plan.values()], ["auto"] * 3)
        self.assertEqual([step["context"] for step in plan.values()], [0, 39, 39])
        self.assertEqual([step["tail"] for step in plan.values()], [34, 34, 0])
        self.assertEqual([step["advance"] for step in plan.values()], [141, 136, 136])
        self.assertEqual([step["block"] for step in plan.values()], [1, 1, 1])
        # Nothing rendered yet: auto degrades every join, which is the upstream timing.
        _, fresh = core.block_plan(board, 423 / 24, allow_chain=True, ready=set())
        self.assertEqual([step["context"] for step in fresh.values()], [0, 0, 0])
        self.assertEqual([step["advance"] for step in fresh.values()], [141, 141, 141])
        self.assertEqual([step["block"] for step in fresh.values()], [1, 2, 3])
        # The generation-only lane ignores auto, but still refuses an explicit anchor.
        _, simple = core.block_plan(board, 423 / 24)
        self.assertEqual([step["advance"] for step in simple.values()], [141, 141, 141])
        with self.assertRaisesRegex(ValueError, "Chain workflow lane"):
            core.block_plan(json.dumps({"clips": {"1": {"seconds": 9.4},
                                                 "2": {"seconds": 9.4, "next": "on"}}}), 22.0)

    def test_auto_anchors_use_only_what_is_already_rendered(self):
        board = json.dumps({"clips": {"1": {"seconds": 9.4},
                                      "2": {"seconds": 9.4, "link": "auto", "next": "auto"},
                                      "3": {"seconds": 9.4}}})
        _, plan = core.block_plan(board, 25.0, allow_chain=True, ready={1, 3})
        steps = list(plan.values())
        # A 9.4 s interval fills the 226-frame run on its own, so the auto anchors give way:
        # the tail disappears and the head keeps the smallest legal run, leaving the clip its
        # interval (221 frames is the grid's nearest to 226 for a chained clip).
        self.assertEqual([step["context"] for step in steps], [0, 5, 0])
        self.assertEqual([step["tail"] for step in steps], [0, 0, 0])
        self.assertEqual([step["anchor_trim"] for step in steps], [0, 68, 0])
        self.assertEqual([step["advance"] for step in steps], [226, 221, 226])
        self.assertEqual([step["start_frame"] for step in steps], [0, 221, 447])
        self.assertEqual([step["out_start_frame"] for step in steps], [0, 226, 447])
        self.assertEqual([step["block"] for step in steps], [1, 1, 2])
        self.assertEqual(sum(step["advance"] for step in steps), 673)

    def test_finished_successor_holds_an_unrendered_clip_length_even_at_the_gap(self):
        # The gap of the recorded successor (289 + 39 - 175 = 153 f) pins clip 2 both when
        # the request happens to equal it (clamped == 0) and when it asks for another length.
        board = json.dumps({"clips": {"1": {"seconds": 7.291667},
                                      "2": {"seconds": 6.375, "link": "auto", "next": "auto"},
                                      "3": {"seconds": 7.083333, "link": "auto", "next": "auto"}}})
        starts = {3: {"start_frame": 289, "context": 39, "advance": 170}}
        _, plan = core.block_plan(board, 20.0, allow_chain=True, ready={1, 3}, starts=starts)
        self.assertEqual((plan[2]["advance"], plan[2]["clamped"], plan[2]["held_by"]), (153, 0, 3))
        other = json.loads(board)
        other["clips"]["2"]["seconds"] = 7.083333
        _, clamped = core.block_plan(json.dumps(other), 20.0, allow_chain=True,
                                     ready={1, 3}, starts=starts)
        self.assertEqual((clamped[2]["advance"], clamped[2]["clamped"], clamped[2]["held_by"]),
                         (153, -17, 3))

    def test_repaired_clip_is_clamped_between_both_neighbours(self):
        board = json.dumps({"clips": {"1": {"seconds": 9.4},
                                      "2": {"seconds": 9.4, "link": "chain", "next": "on"},
                                      "3": {"seconds": 9.4}}})
        _, plan = core.block_plan(board, 25.0, allow_chain=True, ready={1, 3})
        self.assertEqual((plan[2]["context"], plan[2]["tail"], plan[2]["advance"]), (39, 34, 153))
        self.assertEqual(plan[2]["start_frame"], 187)
        self.assertEqual(plan[3]["out_start_frame"], 379)
        self.assertEqual(sum(step["advance"] for step in plan.values()), 605)

    def test_missing_ready_neighbour_is_reported_per_clip(self):
        with self.assertRaisesRegex(ValueError, "pins clip 2, which has no ready take"):
            core.block_plan(json.dumps({"clips": {"1": {"seconds": 9.4, "next": "on"},
                                                 "2": {"seconds": 9.4}}}), 18.0, allow_chain=True)
        with self.assertRaisesRegex(ValueError, "chains clip 1, which has no ready take"):
            core.block_plan(json.dumps({"clips": {"1": {"seconds": 9.4},
                                                 "2": {"seconds": 9.4, "link": "chain"}}}), 18.0, allow_chain=True)
        _, plan = core.block_plan(json.dumps({"clips": {"1": {"seconds": 9.4, "next": "auto"},
                                                       "2": {"seconds": 9.4}}}), 17.0, allow_chain=True, ready={1})
        self.assertEqual(plan[1]["tail"], 0)
        # 9.4 s already fills one run, so the wanted 39-frame head shrinks to the smallest
        # legal one instead of eating 39 frames off the clip's own interval.
        self.assertEqual(plan[2]["context"], 5)
        with self.assertRaisesRegex(ValueError, "next must be one of"):
            core.block_plan(json.dumps({"clips": {"1": {"seconds": 9.4, "next": "yes"}}}), 18.0, allow_chain=True)

    def test_long_request_keeps_the_maximum_delivery(self):
        # Typing past one run's ceiling must not shake the anchors loose: a chained clip keeps
        # its smallest legal head and plays the longest interval one 226-frame run allows (221f),
        # instead of `nearest_cycle` overshooting the cap and dropping back to a fuller head.
        board = json.dumps({"clips": {"1": {"seconds": 7.0},
                                      "2": {"seconds": 10.0, "link": "chain"}}})
        _, plan = core.block_plan(board, 396 / 24, allow_chain=True, ready={1})
        self.assertEqual((plan[2]["context"], plan[2]["tail"], plan[2]["advance"]), (5, 0, 221))
        self.assertEqual(plan[2]["anchor_trim"], 34)
        _, near_ceiling = core.block_plan(json.dumps({"clips": {"1": {"seconds": 7.0},
                                                              "2": {"seconds": 9.9, "link": "chain"}}}),
                                          396 / 24, allow_chain=True, ready={1})
        self.assertEqual(near_ceiling[2]["advance"], 221)
        # An explicit `next: on` keeps its pinned tail and the existing rule that a join the
        # board demanded is not traded away for the clip's interval.
        pinned = json.dumps({"clips": {"1": {"seconds": 7.0},
                                       "2": {"seconds": 10.0, "link": "chain", "next": "on"},
                                       "3": {"seconds": 7.0}}})
        _, pin_plan = core.block_plan(pinned, 20.0, allow_chain=True, ready={1, 3})
        self.assertEqual((pin_plan[2]["context"], pin_plan[2]["tail"], pin_plan[2]["advance"]),
                         (39, 34, 153))

    def test_two_sided_anchor_wants_give_way_to_the_clips_interval(self):
        # Both anchors ask for far more than one generation can carry. They are wants: the tail
        # goes first, the head keeps the smallest legal run, and the clip keeps its interval
        # instead of being starved down to one H3 period of new material.
        board = json.dumps({"clips": {"1": {"seconds": 9.4},
                                      "2": {"seconds": 9.4, "link": "chain", "next": "on",
                                            "context": 1000, "tail": 1000},
                                      "3": {"seconds": 9.4}}})
        _, plan = core.block_plan(board, 413 / 24, allow_chain=True, ready={1, 2, 3})
        self.assertEqual((plan[2]["context"], plan[2]["tail"]), (5, 0))
        self.assertEqual(plan[2]["advance"], 221)
        self.assertEqual(plan[2]["anchor_trim"], 204)

    def test_trim_window_drops_both_anchors_from_picture_and_sound(self):
        window = seams.trim_window(226, 39, 34, 32000)
        self.assertEqual((window["frame_start"], window["frame_end"], window["frames"]), (39, 192, 153))
        self.assertEqual((window["sample_start"], window["sample_end"]), (52000, 256000))
        with self.assertRaisesRegex(ValueError, "cannot keep a window"):
            seams.trim_window(226, 192, 34, 32000)

    def test_anchors_stay_on_the_latent_phase_grid(self):
        self.assertEqual(seams.pixel_frames(seams.video_latent_t(39)), 39)
        crop = seams.source_crop(226, 34)
        self.assertEqual(crop, {"frames": 192, "latent_steps": 57})
        self.assertEqual((crop["latent_steps"] - seams.video_latent_t(39)) % 5, 0)
        with self.assertRaisesRegex(ValueError, "multiple of 17"):
            seams.source_crop(226, 39)
        guide = seams.guide_window(226, 34, 39)
        self.assertEqual(guide, {"resolved_frame_index": 192, "frames": 34,
                                 "latent_steps": 10, "source_row_start": 12})
        self.assertEqual(seams.pixel_frames(guide["latent_steps"]), 34)

    def test_snap_tail_rounds_to_whole_latent_cycles(self):
        self.assertEqual(core.snap_tail(39, 170), 34)
        self.assertEqual(core.snap_tail(43, 170), 51)
        self.assertEqual(core.snap_tail(1000, 170), 170)
        self.assertEqual(core.snap_tail(0, 170), 0)
        self.assertEqual(core.snap_tail(34, 16), 0)

    def test_take_records_drive_clip_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirs = seams.project_dirs(tmp, "Proj")
            step = {"frames": 226, "start_frame": 0, "context": 0, "tail": 34}
            first = seams.make_take_record(1, 2, step, 1088, 1920, "a.pt", "a", "prompt", "2026-12-01T10:00:00")
            seams.write_take(dirs["takes"], first)
            seams.write_take(dirs["takes"], dict(first, take=3, created="2026-12-01T11:00:00"))
            records = seams.read_takes(dirs["takes"])
            self.assertEqual(len(records), 2)
            status = seams.clip_status(1, step, records, 1088, 1920)
            self.assertEqual((status["status"], status["take"]), ("ready", 3))
            pinned = seams.clip_status(1, step, records, 1088, 1920, pinned_take=2)
            self.assertEqual((pinned["status"], pinned["take"]), ("ready", 2))
            moved = seams.clip_status(1, dict(step, start_frame=34), records, 1088, 1920)
            self.assertEqual((moved["status"], moved["stale_takes"]), ("stale", [2, 3]))
            self.assertEqual(seams.clip_status(2, step, records, 1088, 1920)["status"], "empty")
            (dirs["takes"] / "clip_0004_take_0001.json").write_text("{broken", encoding="utf-8")
            self.assertEqual(len(seams.read_takes(dirs["takes"])), 2)

    def test_clip_versions_keep_every_latent_and_take_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirs = seams.project_dirs(tmp, "Proj")
            dirs["clips"].mkdir(parents=True)
            step = {"frames": 226, "start_frame": 0, "context": 0, "tail": 0}
            self.assertEqual(seams.next_clip_version(dirs["clips"], 1, 1), 1)
            for version, created in ((1, "2026-12-01T10:00:00"), (2, "2026-12-01T11:00:00")):
                stem = seams.take_stem(1, 1, version)
                (dirs["clips"] / f"{stem}-audio.mp4").write_bytes(b"v")
                seams.write_take(dirs["takes"], seams.make_take_record(
                    1, 1, step, 1088, 1920, f"latent_{version}.pt",
                    (dirs["clips"] / stem).as_posix(), "", created, version=version))
            self.assertEqual(seams.next_clip_version(dirs["clips"], 1, 1), 3)
            self.assertEqual(sorted(path.name for path in dirs["takes"].glob("*.json")),
                             ["clip_0001_take_0001_00001.json", "clip_0001_take_0001_00002.json"])
            records = seams.read_takes(dirs["takes"])
            latest = seams.clip_status(1, step, records, 1088, 1920)
            self.assertEqual((latest["take"], latest["version"], latest["latent"]),
                             (1, 2, "latent_2.pt"))
            older = seams.clip_status(
                1, step, records, 1088, 1920,
                link={"file": "clip_0001_take_0001_00001-audio.mp4"}, clips_dir=dirs["clips"])
            self.assertEqual((older["take"], older["version"], older["latent"]),
                             (1, 1, "latent_1.pt"))
            self.assertEqual(seams.resolve_clip_mp4(dirs["clips"], 1, 1, version=1),
                             str(dirs["clips"] / "clip_0001_take_0001_00001-audio.mp4"))
            self.assertEqual(seams.resolve_clip_mp4(dirs["clips"], 1, 1, version=2),
                             str(dirs["clips"] / "clip_0001_take_0001_00002-audio.mp4"))
            # Reverting to the older file feeds the next clip that version's latent.
            plan = {1: step, 2: {"frames": 226, "start_frame": 192, "context": 39, "tail": 0}}
            statuses = seams.build_statuses(
                plan, records, 1088, 1920,
                links={1: {"file": "clip_0001_take_0001_00001-audio.mp4"}}, clips_dir=dirs["clips"])
            anchors = seams.anchor_paths(statuses, plan, 2)
            self.assertEqual(anchors["prev_latent"], "latent_1.pt")
            self.assertEqual(anchors["prev_mp4"],
                             str(dirs["clips"] / "clip_0001_take_0001_00001-audio.mp4"))

    def test_latent_save_follows_the_next_clip_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirs = seams.project_dirs(tmp, "Proj", "video/x")
            dirs["clips"].mkdir(parents=True)
            (dirs["clips"] / "clip_0002_take_0003_00001-audio.mp4").write_bytes(b"v")

            class Tensor:
                shape = (1, 128, 12, 68, 120)

                def detach(self):
                    return self

                def cpu(self):
                    return self

                def clone(self):
                    return self

            torch = types.ModuleType("torch")
            torch.save = lambda payload, path: Path(path).write_bytes(b"latent")
            step = {"frames": 226, "start_frame": 0, "context": 0, "tail": 0, "advance": 226}
            plan = {"project": "Proj", "target_root": "video/x", "step": step,
                    "clip": 2, "take": 3, "width": 1088, "height": 1920, "fps": 24,
                    "prompt": ""}
            latent = {"samples": (Tensor(), Tensor())}
            with patch.dict(sys.modules, {"torch": torch}), \
                    patch.object(nodes.folder_paths, "get_output_directory",
                                 return_value=tmp, create=True):
                result = nodes.MiniMaxH3LsClipLatentSave().save(plan, latent)
            self.assertEqual(Path(result[1]).name, "clip_0002_take_0003_00002.pt")
            record = seams.read_takes(dirs["takes"])[0]
            self.assertEqual((record["version"], Path(record["latent"]).name,
                              Path(record["mp4"]).name),
                             (2, "clip_0002_take_0003_00002.pt",
                              "clip_0002_take_0003_00002"))
            self.assertTrue((dirs["takes"] / "clip_0002_take_0003_00002.json").is_file())

    def test_seam_latents_load_the_anchored_version_file(self):
        plan = {"clip": 2, "project": "Proj", "target_root": seams.OUTPUT_ROOT,
                "step": {"context": 39, "tail": 0, "frames": 226, "start_frame": 192},
                "neighbours": {"1": {"frames": 226, "tail": 34}},
                "anchor_takes": {1: 1},
                "anchors": {"prev_latent": "/proj/latents/clip_0001_take_0001_00001.pt",
                            "next_latent": ""}}
        calls = []

        def load_latent(clip_plan, clip, take, path=None):
            calls.append((clip, take, path))
            return "old-take-latent"

        with patch.object(nodes, "_load_saved_latent", load_latent), \
                patch.object(nodes, "_cropped_latent", lambda latent, steps: latent):
            result = nodes.MiniMaxH3LsSeamLatents().load(plan)
        self.assertEqual(result[0], "old-take-latent")
        self.assertEqual(calls, [(1, 1, "/proj/latents/clip_0001_take_0001_00001.pt")])

    def test_seam_latents_fall_back_to_clip_frames_when_latent_missing(self):
        plan = {"clip": 2, "project": "Proj", "target_root": seams.OUTPUT_ROOT,
                "step": {"context": 39, "tail": 0, "frames": 226, "start_frame": 192},
                "neighbours": {"1": {"frames": 226, "tail": 34}},
                "anchor_takes": {1: 1},
                "anchors": {"prev_latent": "/proj/latents/gone.pt",
                            "prev_mp4": "/proj/clips/clip_0001_take_0001_00001-audio.mp4",
                            "next_latent": "", "next_mp4": ""}}
        calls = []

        def frames_latent(clip_plan, clip, step, mp4, vae, successor=None, from_end=True):
            calls.append((clip, mp4, vae, from_end))
            return "frames-latent"

        with patch.object(nodes, "_load_saved_latent", side_effect=FileNotFoundError("missing")), \
                patch.object(nodes, "_frames_anchor_latent", frames_latent):
            result = nodes.MiniMaxH3LsSeamLatents().load(plan, vae="video-vae")
        self.assertEqual(result[0], "frames-latent")
        self.assertEqual(calls, [(1, "/proj/clips/clip_0001_take_0001_00001-audio.mp4",
                                  "video-vae", True)])

    def test_missing_latent_fallback_encodes_clip_frames_on_the_phase_grid(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.mp4"
            clip.write_bytes(b"v")
            plan = {"project": "Proj", "target_root": seams.OUTPUT_ROOT,
                    "width": 64, "height": 48}
            step = {"context": 39, "tail": 0, "frames": 226, "start_frame": 0}
            calls = []

            class Video:
                shape = (1, 128, 12, 4, 32)

            def decode(path, count, width, height, from_end=True):
                calls.append((Path(path).name, count, width, height, from_end))
                return "frames"

            with patch.object(nodes, "_decode_clip_frames", decode), \
                    patch.object(nodes, "_resolve_video_vae", lambda vae: vae or "auto-vae"), \
                    patch.object(nodes, "_encode_frames",
                                 lambda vae, frames: Video() if vae in ("vae", "auto-vae") else None), \
                    patch.object(nodes, "_joint_av_latent", lambda video: "latent"):
                result = nodes._frames_anchor_latent(plan, 1, step, clip, None, from_end=True)
        self.assertEqual(result, "latent")
        self.assertEqual(calls, [("clip.mp4", 39, 64, 48, True)])

    def test_chain_lane_refuses_a_stale_anchor(self):
        board = json.dumps({"clips": {"1": {"seconds": 9.4, "next": "on"},
                                      "2": {"seconds": 9.4, "link": "chain"}}})
        # 8.0 s plus the 34-frame tail plans the same 226-frame run as 9.4 s, so it is not a
        # new take; 6.0 s shortens the run, and the recorded take no longer matches.
        stale_board = json.dumps({"clips": {"1": {"seconds": 6.0, "next": "on"},
                                            "2": {"seconds": 9.4, "link": "chain"}}})
        with tempfile.TemporaryDirectory() as tmp:
            dirs = seams.project_dirs(tmp, "Proj")
            plan = core.block_plan(board, 13.0, allow_chain=True, ready={1, 2})[1]
            for clip, step in plan.items():
                seams.write_take(dirs["takes"], seams.make_take_record(
                    clip, 1, step, 1088, 1920, f"{clip}.pt", f"{clip}", "", ""))
            with patch.object(nodes.folder_paths, "get_output_directory", return_value=tmp, create=True):
                planned, statuses, _ = nodes.plan_and_statuses(
                    board, 13.0, "Proj", seams.OUTPUT_ROOT, "chain", 1088, 1920)
                self.assertEqual([statuses[clip]["status"] for clip in (1, 2)], ["ready", "ready"])
                self.assertEqual((planned[1]["tail"], planned[2]["context"]), (34, 5))
                with self.assertRaisesRegex(ValueError, "clip 1 anchors clip 2, but that take is stale"):
                    nodes.plan_and_statuses(stale_board, 13.0, "Proj", seams.OUTPUT_ROOT, "chain", 1088, 1920)

    def test_assembly_manifest_cuts_every_part_at_the_join(self):
        board = json.dumps({"clips": {"1": {"seconds": 9.4, "next": "on"},
                                      "2": {"seconds": 9.4, "link": "chain", "next": "on"},
                                      "3": {"seconds": 9.4, "link": "chain"}}})
        plan = core.block_plan(board, 22.0, allow_chain=True, ready={1, 2, 3})[1]
        statuses = {clip: {"status": "ready", "take": 1, "mp4": f"clip_{clip:04d}.mp4"} for clip in plan}
        parts = seams.assembly_plan(plan, statuses)
        self.assertEqual([part["start_frame"] for part in parts], [0, 192, 345])
        self.assertEqual([part["frames"] for part in parts], [192, 153, 221])
        self.assertEqual(seams.verify_parts(parts, {1: 226, 2: 226, 3: 226}), [])
        self.assertEqual([part["window"] for part in parts], [(0, 192), (39, 192), (5, 226)])
        command = seams.ffmpeg_command({"fps": 24, "song": "song.mp3", "parts": parts}, "final.mp4")
        joined = ";".join(command)
        self.assertIn("trim=start_frame=39:end_frame=192", joined)
        self.assertIn("concat=n=3:v=1:a=0[v]", joined)
        self.assertEqual(command[command.index("-map") + 1], "[v]")
        self.assertEqual(command[command.index("-map") + 3], "3:a")
        trimmed = seams.assembly_plan(plan, statuses)
        self.assertEqual(seams.verify_parts(trimmed, {1: 192, 2: 153, 3: 221}), [])
        self.assertEqual([part["window"] for part in trimmed], [(0, 192), (0, 153), (0, 221)])
        short = seams.assembly_plan(plan, statuses)
        self.assertEqual(seams.verify_parts(short, {1: 150, 2: 153, 3: 221}),
                         ["clip 1 has 150 frames, the cut needs at least 192"])
        capped = seams.assembly_plan(plan, statuses, 500)
        self.assertEqual([(part["frames"], part["advance"]) for part in capped],
                         [(192, 192), (153, 153), (155, 221)])

    def test_assemble_cli_dry_run_reports_the_cut(self):
        board = json.dumps({"clips": {"1": {"seconds": 9.4, "next": "on"},
                                      "2": {"seconds": 9.4, "link": "chain"}}})
        with tempfile.TemporaryDirectory() as tmp:
            dirs = seams.project_dirs(tmp, "Proj")
            dirs["clips"].mkdir(parents=True, exist_ok=True)
            plan = core.block_plan(board, 13.0, allow_chain=True, ready={1, 2})[1]
            for clip, step in plan.items():
                stem = seams.take_stem(clip, 1)
                seams.write_take(dirs["takes"], seams.make_take_record(
                    clip, 1, step, 1088, 1920, f"{clip}.pt", (dirs["clips"] / stem).as_posix(), "", ""))
                (dirs["clips"] / f"{stem}_00001-audio.mp4").write_bytes(b"x")
            song = Path(tmp) / "song.mp3"
            song.write_bytes(b"x")
            report = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "assemble.py"), "--project", "Proj",
                 "--board", board, "--song", str(song), "--song-seconds", "13",
                 "--output-dir", tmp, "--dry-run", "--blocks"],
                capture_output=True, text=True)
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn("2 parts, 312 frames = 13.000s of cut under 13.000s of song", report.stdout)
        self.assertIn("trim=start_frame=5:end_frame=125", report.stdout)
        self.assertIn("block_0001.mp4", report.stdout)

    def test_director_reports_seam_geometry_and_status(self):
        audio = {"waveform": types.SimpleNamespace(shape=(1, 2, 312000), ndim=3), "sample_rate": 24000}
        board = json.dumps({"clips": {"1": {"seconds": 9.4, "next": "on", "theme": 1},
                                      "2": {"seconds": 9.4, "link": "chain", "theme": 1,
                                            "prompt": "second"}}})
        with tempfile.TemporaryDirectory() as tmp:
            dirs = seams.project_dirs(tmp, "Proj", "video/x")
            plan = core.block_plan(board, 13.0, allow_chain=True, ready={1, 2})[1]
            for clip, step in plan.items():
                seams.write_take(dirs["takes"], seams.make_take_record(
                    clip, 4, step, 1088, 1920, f"{clip}.pt", f"{clip}", "", ""))
            with patch.object(nodes.folder_paths, "get_output_directory", return_value=tmp, create=True):
                result = nodes.MiniMaxH3SimpleDirectorLS().direct(
                    audio, 2, "Proj", board, "song.mp3", theme_1={"name": "bank"},
                    seam_lane="chain", target_root="video/x", canvas_width=1088, canvas_height=1920)
        # The explicit `next: on` pin costs clip 1 its last frames (192 of the 226 it asked
        # for); clip 2 keeps its own interval and copies only the 5-frame head that fits.
        self.assertEqual(result[0:3], (2, 187 / 24, 226))
        self.assertEqual(result[9:13], (5, 0, 221, 1))
        self.assertEqual(result[13:15], ("ready", 413))
        self.assertEqual(result[15]["anchor_takes"], {1: 4})
        self.assertEqual(result[15]["neighbours"]["1"]["out_start_frame"], 0)
        # The clip prefix node reads this port; without it its clips land in the default root.
        self.assertEqual(result[16], "video/x")

    def test_retaking_a_clip_keeps_its_rendered_successor_on_its_own_take(self):
        # clip 1 was rendered before clip 2 existed, so it carries no tail; clip 2 was then
        # rendered at the frame that tail-less plan gave it (136). Re-queueing clip 1 must not
        # invent the default 34-frame tail, drag clip 2 back to 102 and call that take stale.
        audio_duration = 328 / 24
        board = json.dumps({"clips": {"1": {"seconds": 7.292, "theme": 1},
                                      "2": {"seconds": 6.583, "theme": 1, "prompt": "second"}}})
        with tempfile.TemporaryDirectory() as tmp:
            dirs = seams.project_dirs(tmp, "Proj")
            rendered = core.block_plan(board, audio_duration, allow_chain=True, ready={1})[1]
            self.assertEqual((rendered[1]["tail"], rendered[2]["start_frame"]), (0, 136))
            for clip, step in rendered.items():
                seams.write_take(dirs["takes"], seams.make_take_record(
                    clip, 1, step, 864, 480, f"{clip}.pt", f"{clip}", "", ""))
            with patch.object(nodes.folder_paths, "get_output_directory", return_value=tmp, create=True):
                plan, statuses, _ = nodes.plan_and_statuses(board, audio_duration, "Proj",
                                                            seams.OUTPUT_ROOT, "chain", 864, 480)
                # An explicit `next: on` grows clip 1's own run: the tail sits past the end of
                # the cut, so clip 2 keeps the frame it was rendered at and only clip 1 wants a
                # fresh take. That stale take still carries the rows clip 2 copies, so the seam
                # is valid and the queue is not refused.
                strict = json.dumps({"clips": {"1": {"seconds": 7.292, "next": "on", "theme": 1},
                                               "2": {"seconds": 6.583, "theme": 1},
                                               "3": {"seconds": 3.0, "theme": 1}}})
                strict_plan, strict_statuses, _ = nodes.plan_and_statuses(
                    strict, audio_duration, "Proj", seams.OUTPUT_ROOT, "chain", 864, 480)
        self.assertEqual((plan[1]["tail"], plan[2]["context"], plan[2]["start_frame"]), (0, 39, 136))
        self.assertEqual([statuses[clip]["status"] for clip in (1, 2)], ["ready", "ready"])
        # Each clip delivers its own requested length; the song, not the sum, ends the cut
        # (`seams.assembly_plan` shortens the last part).
        self.assertEqual([step["advance"] for step in plan.values()], [175, 153])
        self.assertEqual((strict_plan[1]["tail"], strict_plan[2]["start_frame"]), (34, 136))
        self.assertEqual([strict_statuses[clip]["status"] for clip in (1, 2)], ["stale", "ready"])
        self.assertTrue(strict_statuses[1]["anchor_ok"])

    def test_measured_take_length_moves_later_clips_onto_the_real_frames(self):
        board = json.dumps({"clips": {"1": {"seconds": 8.0, "next": "on"},
                                      "2": {"seconds": 8.0, "link": "chain", "next": "on"},
                                      "3": {"seconds": 7.0, "link": "chain", "next": "on"},
                                      "4": {"seconds": 6.0, "link": "chain", "next": "on"},
                                      "5": {"seconds": 5.0, "link": "chain"}}})
        # Clip 3's file carries 144 frames where the plan asked for 153: the cut places every
        # later clip on the frames the footage really holds, while clip 3 keeps the latent
        # geometry its take was rendered with, so re-rolling it still matches its neighbours.
        measured = {1: 192, 2: 153, 3: 144, 4: 144, 5: 120}
        fitted, plan = core.block_plan(board, 31.0, allow_chain=True, ready=range(1, 6),
                                       measured=measured)
        steps = [plan[clip] for clip in sorted(plan)]
        self.assertEqual([step["advance"] for step in steps], [192, 153, 144, 144, 120])
        self.assertEqual([step["out_start_frame"] for step in steps], [0, 192, 345, 489, 633])
        self.assertEqual([step["start_frame"] for step in steps], [0, 153, 306, 450, 594])
        self.assertEqual([step["frames"] for step in steps], [226, 226, 226, 209, 158])
        self.assertEqual([step["measured"] for step in steps], [192, 153, 144, 144, 120])
        self.assertEqual(plan[3]["short_by"], 168 - 144)
        # The board is written back with the number the cut delivers, so typing it again keeps
        # this render's timing instead of drifting further along the song.
        self.assertAlmostEqual(json.loads(fitted)["clips"]["3"]["seconds"], 144 / 24)

    def test_a_clip_between_finished_neighbours_fills_exactly_their_gap(self):
        recorded = json.dumps({"clips": {str(clip): {"seconds": 5.0} for clip in range(1, 5)}})
        _, full = core.block_plan(recorded, 18.0, ready=range(1, 5))
        self.assertEqual([full[clip]["advance"] for clip in (1, 2, 3, 4)], [124] * 4)
        # Clip 3 was never rendered and the board now asks for 8 s of it. The take records say
        # clip 4 starts at frame 372, so clip 3 takes the 124 frames left in front of it and
        # clip 4 stays where it is: nothing that is already rendered has to be re-rendered.
        board = json.dumps({"clips": {"1": {"seconds": 5.0}, "2": {"seconds": 5.0},
                                      "3": {"seconds": 8.0}, "4": {"seconds": 5.0}}})
        starts = {4: {"start_frame": full[4]["start_frame"], "context": full[4]["context"]}}
        fitted, plan = core.block_plan(board, 18.0, ready={1, 2, 4}, starts=starts)
        self.assertEqual((plan[3]["advance"], plan[3]["clamped"]), (124, -68))
        self.assertEqual(plan[3]["short_by"], 192 - 124)
        self.assertEqual(plan[4]["out_start_frame"], 372)
        self.assertAlmostEqual(json.loads(fitted)["clips"]["3"]["seconds"], 124 / 24)
        # A gap no single H3 run can fill is named, not quietly rounded into the nearest one.
        with self.assertRaisesRegex(ValueError, "clip 3 must fill exactly 100 frames"):
            core.block_plan(board, 18.0, ready={1, 2, 4},
                            starts={4: {"start_frame": 348, "context": 0}})
        with self.assertRaisesRegex(ValueError, "more than one"):
            core.block_plan(board, 18.0, ready={1, 2, 4},
                            starts={4: {"start_frame": 548, "context": 0}})

    def test_recorded_placements_follow_the_pinned_or_attached_take(self):
        def record(clip, take, frames, start, created):
            return seams.make_take_record(clip, take, {"frames": frames, "start_frame": start,
                                                       "context": 0, "tail": 0,
                                                       "advance": frames}, 1088, 1920,
                                          f"{clip}.pt", f"{clip}", "", created)
        first, newer = record(1, 1, 124, 0, "2026-12-01T10:00:00"), record(1, 2, 158, 124, "2026-12-01T11:00:00")
        self.assertEqual((first["advance"], first["start_frame"]), (124, 0))
        self.assertEqual(seams.recorded_placements([first, newer], ready={1}),
                         {1: {"start_frame": 124, "context": 0, "advance": 158}})
        # A board pins clip numbers as JSON keys and may name the take or the file to use.
        self.assertEqual(seams.recorded_placements([first, newer], ready={1}, pins={"1": 1}),
                         {1: {"start_frame": 0, "context": 0, "advance": 124}})
        self.assertEqual(seams.recorded_placements([first, newer], ready={1},
                                                   links={1: {"file": "clip_0001_take_0001.mp4"}}),
                         {1: {"start_frame": 0, "context": 0, "advance": 124}})
        self.assertEqual(seams.recorded_placements([first, newer], ready=set()), {})
        self.assertEqual(seams.recorded_placements([], ready={1}), {})

    def test_board_pins_reach_clip_status_whatever_key_form_the_board_uses(self):
        step = {"frames": 124, "start_frame": 0, "context": 0, "tail": 0, "advance": 124}
        takes = [seams.make_take_record(1, take, step, 1088, 1920, "1.pt", "1", "", created)
                 for take, created in ((1, "2026-12-01T10:00:00"), (2, "2026-12-01T11:00:00"))]
        self.assertEqual(seams.build_statuses({1: step}, takes, 1088, 1920)[1]["take"], 2)
        pinned = seams.build_statuses({1: step}, takes, 1088, 1920, pins={"1": 1})[1]
        self.assertEqual((pinned["status"], pinned["take"]), ("ready", 1))

    def test_board_file_link_pins_a_take_detaches_a_clip_or_reports_a_missing_file(self):
        step2 = {"frames": 141, "start_frame": 141, "context": 0, "tail": 0}
        step3 = {"frames": 141, "start_frame": 282, "context": 0, "tail": 0}
        board = {"clips": {
            "2": {"seconds": 6, "file": "clip_0002_take_0001_00001-audio.mp4"},
            "3": {"seconds": 6, "unlinked": True},
            "4": {"seconds": 6, "file": "clip_0004_take_0007.mp4"}}}
        records = [seams.make_take_record(2, 9, step2, 1088, 1920, "l2.pt", "gone", "", "2026-01-01"),
                   seams.make_take_record(3, 1, step3, 1088, 1920, "l3.pt", "gone", "", "2026-01-02")]
        with tempfile.TemporaryDirectory() as tmp:
            clips = seams.project_dirs(tmp, "Proj")["clips"]
            clips.mkdir(parents=True)
            (clips / "clip_0002_take_0001_00001-audio.mp4").write_bytes(b"video")
            links = seams.board_attachments(board)
            self.assertEqual(links, {2: {"file": "clip_0002_take_0001_00001-audio.mp4", "unlinked": False},
                                     3: {"file": "", "unlinked": True},
                                     4: {"file": "clip_0004_take_0007.mp4", "unlinked": False}})
            self.assertEqual(seams.board_ready(links, records, clips), {2})
            self.assertEqual(seams.resolve_clip_file(clips, "../escape.mp4"), "")
            self.assertEqual(seams.resolve_clip_file(clips, "clip_0002_take_0001_00001-audio.mp4"),
                             str((clips / "clip_0002_take_0001_00001-audio.mp4").resolve()))
            statuses = seams.build_statuses({2: step2, 3: step3, 4: step2}, records, 1088, 1920, {}, links, clips)
        self.assertEqual(statuses[2]["status"], "ready")
        self.assertEqual(statuses[2]["take"], 1)
        self.assertTrue(statuses[2]["mp4"].endswith("clip_0002_take_0001_00001-audio.mp4"))
        self.assertEqual(statuses[3]["status"], "detached")
        self.assertEqual(statuses[3]["mp4"], "")
        self.assertEqual(statuses[4]["status"], "missing")
        self.assertEqual(statuses[4]["file"], "clip_0004_take_0007.mp4")

    def test_detached_clip_leaves_the_chain_and_the_assembly(self):
        audio = {"waveform": types.SimpleNamespace(shape=(1, 2, 312000), ndim=3), "sample_rate": 24000}
        board = {"clips": {"1": {"seconds": 9.4, "next": "on", "theme": 1},
                           "2": {"seconds": 9.4, "link": "chain", "theme": 1, "prompt": "second"}}}
        with tempfile.TemporaryDirectory() as tmp:
            dirs = seams.project_dirs(tmp, "Proj")
            full = core.block_plan(json.dumps(board), 13.0, allow_chain=True, ready={1, 2})[1]
            for clip, step in full.items():
                seams.write_take(dirs["takes"], seams.make_take_record(
                    clip, 1, step, 1088, 1920, f"{clip}.pt", f"{clip}", "", ""))
            board["clips"]["1"]["unlinked"] = True
            with patch.object(nodes.folder_paths, "get_output_directory", return_value=tmp, create=True):
                with self.assertRaisesRegex(ValueError, "clip 2 chains clip 1, which has no ready take"):
                    nodes.plan_and_statuses(json.dumps(board), 13.0, "Proj", seams.OUTPUT_ROOT,
                                            "chain", 1088, 1920)
                # Even with the join degraded to a hard cut, clip 2 was rendered with a
                # 5-frame head at another song position, so its take is stale too. Clip 1 is
                # only a placeholder now: the plan still keeps it out of the way of clip 2's
                # rendered place (192 frames, not the 226 its own field asks for).
                board["clips"]["2"]["link"] = "auto"
                board["clips"]["1"]["next"] = "off"
                plan, statuses, _ = nodes.plan_and_statuses(json.dumps(board), 13.0, "Proj",
                                                            seams.OUTPUT_ROOT, "chain", 1088, 1920)
                summary = nodes.MiniMaxH3SimpleDirectorLS().direct(
                    audio, 1, "Proj", json.dumps(board), "song.mp3", theme_1={"name": "bank"},
                    seam_lane="chain", canvas_width=1088, canvas_height=1920)[13:15]
        self.assertEqual(statuses[1]["status"], "detached")
        self.assertEqual(statuses[2]["status"], "stale")
        self.assertEqual((plan[2]["context"], plan[2]["block"]), (0, 2))
        self.assertEqual((plan[1]["advance"], plan[1]["clamped"]), (192, -34))
        self.assertEqual(summary, ("detached", 418))

    def test_preview_parts_cut_the_record_seam_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirs = seams.project_dirs(tmp, "Proj")
            dirs["clips"].mkdir(parents=True)
            (dirs["clips"] / "clip_0001_take_0002_00001-audio.mp4").write_bytes(b"a")
            (dirs["clips"] / "clip_0002_take_0001_00001-audio.mp4").write_bytes(b"b")
            seams.write_take(dirs["takes"], seams.make_take_record(
                1, 2, {"frames": 226, "start_frame": 0, "context": 39, "tail": 34},
                1088, 1920, "l.pt", "clip_0001_take_0002", "", "2026-01-02"))
            records = seams.read_takes(dirs["takes"])
            with patch.object(seams, "probe_frames", lambda path, fps=24: 226), \
                    patch.object(seams, "probe_has_audio", lambda path: True):
                trimmed, problems = seams.preview_parts(dirs["clips"], records, [1, 2], True)
                whole, _ = seams.preview_parts(dirs["clips"], records, [1, 2], False)
                missing, problems = seams.preview_parts(dirs["clips"], records, [7], True)
        self.assertEqual(problems, ["clip 7 has no video in " + str(dirs["clips"])])
        self.assertEqual(missing, [])
        self.assertEqual([part["window"] for part in trimmed], [(39, 192), (0, 226)])
        self.assertEqual([part["take"] for part in trimmed], [2, 1])
        self.assertEqual([part["window"] for part in whole], [(0, 226), (0, 226)])
        self.assertEqual(seams.preview_name([1, 2], trimmed, True),
                         seams.preview_name([2, 1], trimmed, True))
        self.assertTrue(seams.preview_name([1, 2], trimmed, False).startswith("preview_0001-0002"))

    def test_concat_command_cuts_every_window_and_keeps_the_sound(self):
        parts = [{"mp4": "/tmp/a.mp4", "window": (39, 192), "audio": True},
                 {"mp4": "/tmp/b.mp4", "window": (0, 100), "audio": False}]
        command = seams.concat_command(parts, "/tmp/preview.mp4")
        graph = command[command.index("-filter_complex") + 1]
        self.assertIn("[0:v]trim=start_frame=39:end_frame=192,setpts=PTS-STARTPTS,fps=24[v0]", graph)
        self.assertIn("[0:a]atrim=start=1.625000:end=8.000000", graph)
        self.assertIn("anullsrc=r=44100:cl=stereo,atrim=duration=4.166667[a1]", graph)
        self.assertIn("[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]", graph)
        self.assertEqual(command[-1], "/tmp/preview.mp4")
        self.assertIn("-movflags", command)

    def test_media_route_serves_only_videos_inside_the_output_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "clip.mp4").write_bytes(b"v")
            (root / "notes.txt").write_text("x", encoding="utf-8")
            with patch.object(nodes.folder_paths, "get_output_directory", return_value=tmp, create=True):
                self.assertEqual(nodes.media_file("clip.mp4"), root / "clip.mp4")
                self.assertEqual(nodes.media_file(str(root / "clip.mp4")), root / "clip.mp4")
                self.assertIsNone(nodes.media_file("notes.txt"))
                self.assertIsNone(nodes.media_file("../outside.mp4"))
                self.assertIsNone(nodes.media_file("gone.mp4"))

    def test_clip_player_reports_what_is_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirs = seams.project_dirs(tmp, "Proj")
            dirs["clips"].mkdir(parents=True)
            for name in ("clip_0001_take_0001_00001-audio.mp4", "clip_0001_take_0002_00001-audio.mp4",
                         "clip_0002_take_0001_00001-audio.mp4", "notes.txt"):
                (dirs["clips"] / name).write_bytes(b"v")
            with patch.object(nodes.folder_paths, "get_output_directory", return_value=tmp, create=True):
                report = nodes.MiniMaxH3LsClipPlayerLS().report("Proj", seams.OUTPUT_ROOT)[0]
                listing = nodes.clip_folder_listing("Proj", seams.OUTPUT_ROOT)
        self.assertIn("3 videos in 2 clips", report)
        self.assertEqual([item["name"] for item in listing["files"]],
                         ["clip_0001_take_0001_00001-audio.mp4", "clip_0001_take_0002_00001-audio.mp4",
                          "clip_0002_take_0001_00001-audio.mp4"])
        self.assertEqual(listing["subfolder"], "video/h3_music_video_studio_ls/Proj/clips")



if __name__ == "__main__":
    unittest.main()
