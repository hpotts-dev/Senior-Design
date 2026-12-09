"""Native TIFF, saved-image crop coordinates, and isolation from feedback."""
from dataclasses import replace
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
import numpy as np

from beamdiag.config import AppConfig, CameraConfig, ROLES, validate
from beamdiag.camera_settings import with_live_settings
from beamdiag.image_io import read_image, write_capture_image
from beamdiag.runtime import DiagnosticEngine
from beamdiag.compact import CompactRecorder
from beamdiag.recording import AsyncRecorder, create_session
from beamdiag.model import Frame, DiagnosticFrame
from beamdiag.frame_io import load_saved_frame
import csv


def compression_tag(path):
    data = path.read_bytes()
    endian = '<' if data[:2] == b'II' else '>'
    start = struct.unpack_from(endian+'I', data, 4)[0]
    count = struct.unpack_from(endian+'H', data, start)[0]
    for i in range(count):
        entry = start+2+12*i
        tag, kind, size = struct.unpack_from(endian+'HHI', data, entry)
        if tag == 259:
            return struct.unpack_from(endian+'H', data, entry+8)[0]
    raise AssertionError('TIFF compression tag missing')


class SavedImageTests(unittest.TestCase):
    def test_native_depth_and_uncompressed_crop_roundtrip(self):
        with TemporaryDirectory() as temp:
            for fmt, dtype, maximum in [('Mono8', np.uint8, 255), ('Mono12', np.uint16, 4095),
                                        ('Mono16', np.uint16, 65535)]:
                original = np.linspace(0, maximum, 120, dtype=dtype).reshape(10, 12)
                before = original.copy()
                target = Path(temp)/(fmt+'.tiff')
                info = write_capture_image(target, original, fmt, (2, 3, 5, 4),
                                           {'sensor_origin': [10, 20], 'time_s': 1.25})
                np.testing.assert_array_equal(read_image(target), original[3:7, 2:7])
                np.testing.assert_array_equal(original, before)
                self.assertEqual(read_image(target).dtype, dtype)
                self.assertEqual(compression_tag(target), 1)
                self.assertEqual(info['sensor_origin'], [12, 23])
                self.assertEqual(info['source_shape'], [10, 12])
                self.assertEqual(info['saved_roi'], [2, 3, 5, 4])
                self.assertEqual(json.loads(target.with_suffix('.tiff.json').read_text()), info)

    def test_invalid_roi_rejected_in_config_and_live_controls(self):
        camera = CameraConfig('far_field', width=12, height=10)
        for roi in [(1, 2, 12, 4), (-1, 0, 4, 4), (0, 0, 0, 2), (0, 0, 2.5, 4), (1, 2)]:
            with self.subTest(roi=roi):
                with self.assertRaises(ValueError):
                    with_live_settings(camera, {'saved_image_roi': roi})
                cfg = AppConfig()
                with self.assertRaises(ValueError):
                    validate(replace(cfg, cameras=(replace(camera, saved_image_roi=roi), *cfg.cameras[1:])))

    def test_queued_frames_keep_their_own_crop_in_compact_and_legacy_captures(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for compact in (True, False):
                cfg = AppConfig(cameras=tuple(CameraConfig(r, width=12, height=10) for r in ROLES))
                cfg = replace(cfg, recording=replace(cfg.recording, output_dir=str(root), compact_output=compact))
                session = create_session(cfg, root, True, compact=compact)
                origin = json.loads((session/'session.json').read_text())['started_host_ns']
                recorder = (CompactRecorder if compact else AsyncRecorder)(cfg, session)
                image = np.arange(120, dtype=np.uint16).reshape(10, 12)
                corrected = np.zeros_like(image)
                corrected[4, 3] = 30
                for seq, roi in enumerate(((1, 2, 3, 4), (2, 3, 5, 6)), 1):
                    frame = Frame('far_field', seq, origin+seq*1000000, 0, image, sensor_offset_x=10)
                    recorder.capture(DiagnosticFrame(frame, None, corrected_image=corrected, saved_image_roi=roi))
                recorder.start()
                result = recorder.close()
                self.assertEqual(result['write_errors'], 0)
                self.assertEqual(result['frames_saved'], 2)
                if compact:
                    files = sorted((session/'images'/'far_field').glob('*.tiff'))
                    arrays = [read_image(p) for p in files]
                    previews = [p.with_name(p.stem+'_display.png') for p in files]
                else:
                    with (session/'frame_index.csv').open(newline='') as f:
                        rows = list(csv.DictReader(f))
                    arrays = [load_saved_frame(session, row) for row in rows]
                    self.assertEqual([int(r['sensor_offset_x']) for r in rows], [11, 12])
                    self.assertTrue(all(int(r['source_width']) == 12 for r in rows))
                    with (recorder.readable/'images_index.csv').open(newline='', encoding='utf-8-sig') as f:
                        previews = [recorder.readable/r['Display preview path'] for r in csv.DictReader(f)]
                np.testing.assert_array_equal(arrays[0], image[2:6, 1:4])
                np.testing.assert_array_equal(arrays[1], image[3:9, 2:7])
                self.assertEqual(len(previews), 2)
                for preview, crop in zip(previews, (corrected[2:6, 1:4], corrected[3:9, 2:7])):
                    self.assertTrue(preview.name.endswith('_display.png'))
                    display = read_image(preview)
                    self.assertEqual(display.dtype, np.uint8)
                    np.testing.assert_array_equal(display, np.where(crop, 255, 0))

    def test_live_crop_keeps_full_frames_and_centroid_reference_epoch(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = AppConfig(cameras=tuple(CameraConfig(r, width=64, height=64, fps=20) for r in ROLES))
            engine = DiagnosticEngine(cfg, root/'config.toml', root, True, False)
            try:
                engine.start()
                worker = engine.workers['far_field']
                deadline = monotonic()+5
                while worker.latest.read() is None and monotonic() < deadline:
                    sleep(.01)
                self.assertIsNotNone(worker.latest.read())
                epoch = worker.processor.reference_state(64, 64)
                engine.queue_camera_settings('far_field', {'saved_image_roi': (4, 6, 12, 10)})
                while monotonic() < deadline:
                    item = worker.latest.read()
                    if item.saved_image_roi:
                        break
                    sleep(.01)
                self.assertEqual(item.saved_image_roi, (4, 6, 12, 10))
                self.assertEqual(item.frame.image.shape, (64, 64))
                self.assertEqual(worker.processor.reference_state(64, 64), epoch)
                self.assertEqual(worker.cfg.analysis_roi, ())
            finally:
                engine.close()


if __name__ == '__main__':
    unittest.main()
