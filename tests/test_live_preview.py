"""Frame-grid math for the live render preview (no torch needed)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import live_preview as lp  # noqa: E402


class LivePreviewTests(unittest.TestCase):
    def test_pixel_frames_and_holds_agree_on_the_h3_grid(self):
        self.assertEqual(lp.pixel_frames(0), 0)
        self.assertEqual(lp.pixel_frames(5), 17)
        self.assertEqual(lp.pixel_frames(53), 179)
        self.assertEqual(sum(lp.hold_counts(53)), lp.pixel_frames(53))
        self.assertEqual(lp.hold_counts(7), [1, 4, 4, 4, 4, 1, 4])

    def test_only_grid_aligned_heads_and_tails_are_removed(self):
        self.assertEqual(lp.steps_for_frames(39), 12)
        self.assertEqual(lp.steps_for_frames(34), 10)
        self.assertEqual(lp.steps_for_frames(5), 2)
        self.assertIsNone(lp.steps_for_frames(140))

    def test_trim_note_carries_the_clip_number(self):
        lp._run_id = lambda: "prompt"
        lp.note_trim(39, 34, 4, drop_tail=9)
        self.assertEqual(lp.trim_for("prompt"),
                         {"head": 39, "tail": 34, "clip": 4, "drop_tail": 9})
        self.assertEqual(lp.trim_for("other"),
                         {"head": 0, "tail": 0, "clip": 0, "drop_tail": 0})

    def test_exact_tail_trim_can_cut_inside_a_step(self):
        holds = lp.hold_counts(12)                 # sums to 39 pixel frames
        self.assertEqual(sum(holds), 39)
        trimmed = lp.drop_tail_frames(holds, 9)
        self.assertEqual(sum(trimmed), 30)
        self.assertEqual(len(trimmed), 9)
        self.assertEqual(lp.drop_tail_frames([1, 4], 2), [1, 2])
        self.assertEqual(lp.drop_tail_frames([1, 4], 0), [1, 4])

    def test_trimmed_preview_keeps_the_take_advance(self):
        holds = lp.hold_counts(53)
        full = lp.pixel_frames(53)
        for head, tail in ((0, 0), (39, 0), (39, 34), (5, 34)):
            head_steps = lp.steps_for_frames(head) if head else 0
            tail_steps = lp.steps_for_frames(tail) if tail else 0
            kept = sum(holds[head_steps:53 - tail_steps])
            self.assertEqual(kept, full - head - tail)


if __name__ == "__main__":
    unittest.main()
