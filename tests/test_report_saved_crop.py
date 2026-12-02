"""Archived dark references must follow saved-image crop coordinates."""
import unittest
import numpy as np
from beamdiag.report import background_for_saved_frame


class SavedCropBackgroundTests(unittest.TestCase):
    def test_nonuniform_reference_uses_exact_crop_and_preserves_source(self):
        dark = np.arange(48, dtype=np.uint16).reshape(6, 8)
        original = dark.copy()
        image = np.zeros((2, 3), dtype=np.uint16)
        actual = background_for_saved_frame(dark, image, {"saved_roi_x": "4", "saved_roi_y": "3"})
        np.testing.assert_array_equal(actual, dark[3:5, 4:7])
        np.testing.assert_array_equal(dark, original)

    def test_origin_crop_and_old_full_frames(self):
        dark = np.ones((6, 8), dtype=np.uint16)
        np.testing.assert_array_equal(background_for_saved_frame(dark, dark, {}), dark)
        result = background_for_saved_frame(dark, dark[:2, :3], {"saved_roi_x": "0", "saved_roi_y": "0"})
        self.assertEqual(result.shape, (2, 3))

    def test_ambiguous_or_outside_crop_rejected(self):
        dark = np.ones((6, 8), dtype=np.uint16)
        with self.assertRaises(ValueError):
            background_for_saved_frame(dark, dark[:2, :3], {})
        with self.assertRaises(ValueError):
            background_for_saved_frame(dark, dark[:2, :3], {"saved_roi_x": "7", "saved_roi_y": "0"})
