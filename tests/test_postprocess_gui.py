import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from pathlib import Path
import tempfile
import unittest
import numpy as np
from beamdiag.gui import create_application
from beamdiag.image_io import write_capture_image
from beamdiag.postprocess_gui import PostprocessWindow


class PostprocessGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=create_application()

    def test_render_and_open_empty_then_compact(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            window=PostprocessWindow(root)
            window.show();self.app.processEvents()
            self.assertFalse(window.grab().isNull())
            (root/'centroids.csv').write_text('time_s,camera,centroid_x_px,centroid_y_px,delta_x_px,delta_y_px,status\n0,near_field,4,5,1,2,ok\n1,near_field,7,8,4,5,ok\n')
            window.load(root);self.app.processEvents()
            self.assertEqual(len(window.plots['near_field'].points),2)
            self.assertFalse(window.grab().isNull())
            window.close()

    def test_saved_mono12_frame_uses_fixed_sensor_range(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root/'images'/'near_field'
            folder.mkdir(parents=True)
            image = np.full((20, 20), 128, dtype=np.uint16)
            write_capture_image(folder/'0.000000s_1.tiff', image, 'Mono12')
            window = PostprocessWindow(root)
            try:
                window.show()
                self.app.processEvents()
                panel = window.panels['near_field']
                self.assertIn('4095', panel.range.text())
                self.assertEqual(panel.label.pixmap().toImage().pixelColor(3, 3).red(), 8)
                np.testing.assert_array_equal(panel.current, image)
            finally:
                window.close()


if __name__=='__main__':unittest.main()
