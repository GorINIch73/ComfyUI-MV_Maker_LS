"""Frame-exact cut lengths: an explicit hard cut on the right trims the tail to the frame."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import core  # noqa: E402
import seams  # noqa: E402


def plan(clips, song=307 / 24, ready=(), measured=None):
    board = {"version": 3, "default": {"theme": 1, "prompt": "", "seed": 1, "take": 1},
             "clips": clips}
    return core.block_plan(json.dumps(board), song, allow_chain=True, ready=set(ready),
                           measured=measured)[1]


class ExactCutTests(unittest.TestCase):
    def test_ceiling_run_covers_the_request(self):
        self.assertEqual(core.h3_frame_length_ceil(6.2), 158)   # 148.8 frames requested
        self.assertEqual(core.h3_frame_length_ceil(6.5), 158)   # 156 exactly
        self.assertEqual(core.h3_frame_length_ceil(0.1), 5)

    def test_explicit_hard_cut_trims_to_the_frame(self):
        steps = plan({
            "1": {"seconds": 6.2, "link": "cut", "next": "off"},
            "2": {"seconds": 6.2, "link": "cut", "next": "off"},
        })
        first = steps[1]
        self.assertTrue(first["exact"])
        self.assertEqual(first["frames"], 158)          # smallest legal run covering 149
        self.assertEqual(first["context"], 0)
        self.assertEqual(first["tail"], 0)
        self.assertEqual(first["advance"], 149)         # 6.2083 s, 1-frame precision
        self.assertEqual(first["drop_tail"], 9)
        self.assertEqual(steps[2]["out_start_frame"], 149)
        # The board is normalized to the delivered interval, so the field shows 6.208333.
        normalized, _ = core.block_plan(json.dumps({
            "version": 3,
            "default": {"theme": 1, "prompt": "", "seed": 1, "take": 1},
            "clips": {"1": {"seconds": 6.2, "link": "cut", "next": "off"},
                      "2": {"seconds": 6.2, "link": "cut", "next": "off"}},
        }), 11.5, allow_chain=True)
        self.assertEqual(json.loads(normalized)["clips"]["1"]["seconds"], 149 / 24)

    def test_grid_stays_when_the_successor_is_not_an_explicit_cut(self):
        steps = plan({
            "1": {"seconds": 6.2, "link": "cut", "next": "auto"},
            "2": {"seconds": 6.2, "link": "auto", "next": "off"},
        }, song=282 / 24)
        first = steps[1]
        self.assertFalse(first["exact"])
        self.assertEqual(first["advance"], 141)         # nearest H3 run, the old behaviour
        self.assertEqual(first["drop_tail"], 0)

    def test_exact_cut_keeps_a_legal_head_anchor(self):
        steps = plan({
            "1": {"seconds": 5, "link": "cut", "next": "off"},
            "2": {"seconds": 6.2, "link": "auto", "next": "off"},
        }, ready={1}, song=277 / 24)
        second = steps[2]
        self.assertTrue(second["exact"])
        self.assertEqual(second["context"], 39)
        self.assertEqual(second["frames"], 192)         # covers 149 + 39
        self.assertEqual(second["advance"], 149)
        self.assertEqual(second["drop_tail"], 4)

    def test_plan_notes_carry_the_reasons_out_of_the_status_line(self):
        exact = core.plan_notes(plan({
            "1": {"seconds": 6.2, "link": "cut", "next": "off"},
            "2": {"seconds": 6.2, "link": "cut", "next": "off"},
        }))
        self.assertTrue(any("frame-exact cut trims 9f" in note for note in exact))
        grid = core.plan_notes(plan({
            "1": {"seconds": 6.2, "link": "cut", "next": "auto"},
            "2": {"seconds": 6.2, "link": "auto", "next": "off"},
        }, song=282 / 24))
        self.assertTrue(any("H3 grid rounding" in note for note in grid))
        self.assertTrue(any("frame-exact trim" in note for note in grid))
        hand = {
            2: {"frames": 226, "context": 5, "tail": 0, "advance": 213, "short_by": 0,
                "capped": 0, "anchor_trim": 34, "measured": 0, "exact": False,
                "drop_tail": 0, "clamped": -8, "out_start_frame": 192},
            3: {"frames": 226, "context": 0, "tail": 0, "advance": 192, "short_by": 0,
                "capped": 0, "anchor_trim": 0, "measured": 192, "exact": False,
                "drop_tail": 0, "clamped": 0, "out_start_frame": 405},
        }
        notes = core.plan_notes(hand)
        self.assertTrue(any("keeps its 8.875s and gives 34f" in note for note in notes))
        self.assertTrue(any("fills exactly 213f (-8f off its field)" in note for note in notes))
        self.assertTrue(any("take measures 192f, not the 226f" in note for note in notes))

    def test_take_records_carry_the_exact_flag(self):
        step = {"frames": 158, "start_frame": 0, "context": 0, "tail": 0,
                "advance": 149, "exact": True}
        record = seams.make_take_record(1, 1, step, 736, 416, "1.pt", "1.mp4",
                                        "", "2026-12-01T10:00:00")
        self.assertTrue(record["exact"])
        self.assertEqual(seams.exact_takes([record], ready={1}), {1})
        plain = {**record, "exact": False}
        self.assertEqual(seams.exact_takes([plain], ready={1}), set())

    def test_seam_trim_drops_the_exact_tail_from_picture_and_sound(self):
        window = seams.trim_window(192, 39, 0, 32000, 24, drop_tail=4)
        self.assertEqual(window["frame_start"], 39)
        self.assertEqual(window["frame_end"], 188)
        self.assertEqual(window["frames"], 149)
        self.assertEqual(window["sample_end"],
                         int(round(188 / 24.0 * 32000)))


if __name__ == "__main__":
    unittest.main()
