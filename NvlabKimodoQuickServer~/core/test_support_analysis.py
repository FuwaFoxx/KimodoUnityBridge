import unittest
from types import SimpleNamespace

import numpy as np

from core.animation_analysis import build_clip_constraint_analysis, build_generation_analysis
from core.support_analysis import analyze_positions


class SupportAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.names = ("Hips", "LeftFoot", "RightFoot")
        self.fps = 60.
        t = np.linspace(0, 1, 45)
        self.joints = np.zeros((len(t), 3, 3))
        self.joints[:, 0, 1] = .9
        self.joints[:, 0, 2] = t*.6
        self.joints[:, 1, 0] = -.1
        self.joints[:, 2, 0] = .1
        self.joints[:, 2, 1] = .15*np.sin(t*np.pi)
        self.joints[:, 2, 2] = -.3+t*.9

    def test_generation_includes_support_without_a_new_option(self):
        model = SimpleNamespace(fps=self.fps, skeleton=SimpleNamespace(root_idx=0, bone_order_names=self.names))
        result = build_generation_analysis({"analysis_option": {}}, model, {"posed_joints": self.joints[None]})
        support = result["support_tracks"][0]
        self.assertEqual("estimated", support["status"])
        self.assertEqual("left", support["segments"][0]["state"])
        self.assertEqual("ankle_only", support["capabilities"]["left"])
        self.assertNotIn("debug", support)
        self.assertEqual(44, support["segments"][-1]["end_frame_exclusive"])

    def test_clip_indices_and_missing_reference_are_explicit(self):
        quats = np.zeros((45, 3, 4)); quats[..., 0] = 1
        clip = {"fps": 60., "root_positions": self.joints[:, 0], "local_rot_quats": quats,
                "joint_names": self.names, "posed_joints": self.joints}
        missing = {key: value for key, value in clip.items() if key != "posed_joints"}
        result = build_clip_constraint_analysis([clip, missing], {})
        self.assertEqual([0, 1], [x["clip_index"] for x in result["support_tracks"]])
        self.assertEqual("unavailable", result["support_tracks"][1]["status"])

    def test_foot_does_not_become_a_heel_and_toe_bone_is_not_a_contact(self):
        toe = self.joints[:, 1]+[0, 0, .2]
        points = np.concatenate((self.joints, toe[:, None]), axis=1)
        result = analyze_positions(points, (*self.names, "LeftToes"), 60.)
        self.assertEqual("ankle_only_with_toe_bone", result["capabilities"]["left"])
        self.assertEqual("ankle_only", result["capabilities"]["right"])

    def test_translation_invariance_and_symmetric_abstention(self):
        baseline = analyze_positions(self.joints, self.names, 60.)
        shifted = analyze_positions(self.joints+[12, 5, -7], self.names, 60.)
        self.assertEqual(baseline["segments"], shifted["segments"])
        symmetric = self.joints.copy(); symmetric[:, 2] = symmetric[:, 1]
        result = analyze_positions(symmetric, self.names, 60.)
        self.assertEqual({"unknown"}, {x["state"] for x in result["segments"]})

    def test_invalid_input_and_short_clip(self):
        bad = self.joints.copy(); bad[3, 1, 0] = np.nan
        with self.assertRaises(ValueError):
            analyze_positions(bad, self.names, 60.)
        self.assertEqual("unavailable", analyze_positions(self.joints[:3], self.names, 60.)["status"])


if __name__ == "__main__":
    unittest.main()
