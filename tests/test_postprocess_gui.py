import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from pathlib import Path
import tempfile
import unittest
from beamdiag.gui import create_application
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


if __name__=='__main__':unittest.main()
