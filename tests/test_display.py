"""The screen uses the sensor range for every frame."""
import unittest

import numpy as np

from beamdiag.display import preview_u8


class PreviewTests(unittest.TestCase):
    def test_bright_surroundings_do_not_change_how_the_same_dn_is_displayed(self):
        dim = np.full((100, 100), 128, np.uint16)
        dim[0, 0] = 0
        bright = np.full_like(dim, 4095)
        bright[50, 50] = dim[50, 50]
        dim.flags.writeable = False
        fixed_dim, white = preview_u8(dim, "Mono12")
        fixed_bright, _ = preview_u8(bright, "Mono12")
        self.assertEqual(white, 4095)
        self.assertEqual(int(fixed_dim[0, 0]), 0)
        self.assertEqual(int(fixed_dim[50, 50]), 8)
        self.assertEqual(int(fixed_bright[50, 50]), 8)
        self.assertEqual(int(dim[50, 50]), 128)

    def test_full_sensor_range_for_each_supported_format(self):
        for dtype, fmt, maximum in ((np.uint8, "Mono8", 255), (np.uint16, "Mono12", 4095),
                                    (np.uint16, "Mono16", 65535)):
            with self.subTest(fmt=fmt):
                image = np.array([[0, maximum//2, maximum]], dtype)
                fixed, white = preview_u8(image, fmt)
                self.assertEqual(white, maximum)
                self.assertEqual(fixed.dtype, np.uint8)
                self.assertEqual(int(fixed[0, 0]), 0)
                self.assertAlmostEqual(int(fixed[0, 1]), 127, delta=1)
                self.assertEqual(int(fixed[0, 2]), 255)

    def test_signal_level_changes_display_brightness(self):
        low = np.tile(np.arange(100, dtype=np.uint16), (100, 1))
        high = low*5
        fixed_low, _ = preview_u8(low, 'Mono12')
        fixed_high, _ = preview_u8(high, 'Mono12')
        self.assertGreater(float(fixed_high.mean()), 4*float(fixed_low.mean()))


if __name__ == "__main__":
    unittest.main()
