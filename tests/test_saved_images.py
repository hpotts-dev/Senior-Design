"""Fixed-scale TIFF, saved-image crop coordinates, and isolation from feedback."""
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
from beamdiag.postprocess import Capture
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
    def test_fixed_12_bit_and_uncompressed_crop_roundtrip(self):
        with TemporaryDirectory() as temp:
            for fmt, dtype, maximum in [('Mono8', np.uint8, 255), ('Mono12', np.uint16, 4095),
                                        ('Mono16', np.uint16, 65535)]:
                original = np.linspace(0, maximum, 120, dtype=dtype).reshape(10, 12)
                before = original.copy()
                target = Path(temp)/(fmt+'.tiff')
                info = write_capture_image(target, original, fmt, (2, 3, 5, 4),
                                           {'sensor_origin': [10, 20], 'time_s': 1.25})
                expected = np.rint(original[3:7, 2:7].astype(float)*4095/maximum).astype(np.uint16)
                np.testing.assert_array_equal(read_image(target), expected)
                np.testing.assert_array_equal(original, before)
                self.assertEqual(read_image(target).dtype, np.uint16)
                self.assertEqual(info['pixel_format'], 'Mono12')
                self.assertEqual(info['source_pixel_format'], fmt)
                self.assertEqual(info['source_dtype'], np.dtype(dtype).name)
                self.assertIn('4095', info['intensity'])
                self.assertEqual(compression_tag(target), 1)
                self.assertEqual(info['sensor_origin'], [12, 23])
                self.assertEqual(info['source_shape'], [10, 12])
                self.assertEqual(info['saved_roi'], [2, 3, 5, 4])
                self.assertEqual(json.loads(target.with_suffix('.tiff.json').read_text()), info)

    def test_uint8_and_uint16_endpoints_use_same_fixed_range(self):
        with TemporaryDirectory() as temp:
            target = Path(temp)/'levels.tiff'
            for fmt, values, dtype in (
                ('Mono8', [0, 128, 255], np.uint8),
                ('Mono12', [0, 2048, 4095], np.uint16),
                ('Mono16', [0, 32768, 65535], np.uint16),
            ):
                write_capture_image(target, np.array([values], dtype=dtype), fmt)
                expected_middle = 2056 if fmt == 'Mono8' else 2048
                np.testing.assert_array_equal(read_image(target), [[0, expected_middle, 4095]])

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
                cfg = AppConfig(cameras=tuple(CameraConfig(r, width=12, height=10, pixel_format='Mono16')
                                              for r in ROLES))
                cfg = replace(cfg, recording=replace(cfg.recording, output_dir=str(root), compact_output=compact))
                session = create_session(cfg, root, True, compact=compact)
                origin = json.loads((session/'session.json').read_text())['started_host_ns']
                recorder = (CompactRecorder if compact else AsyncRecorder)(cfg, session)
                image = np.arange(120, dtype=np.uint16).reshape(10, 12)*500
                expected = np.rint(image.astype(float)*4095/65535).astype(np.uint16)
                for seq, roi in enumerate(((1, 2, 3, 4), (2, 3, 5, 6)), 1):
                    frame = Frame('far_field', seq, origin+seq*1000000, 0, image, sensor_offset_x=10)
                    recorder.capture(DiagnosticFrame(frame, None, saved_image_roi=roi),
                                     "record" if seq == 2 else "snapshot")
                recorder.start()
                result = recorder.close()
                self.assertEqual(result['write_errors'], 0)
                self.assertEqual(result['frames_saved'], 2)
                if compact:
                    files = sorted((session/'images'/'far_field').glob('*.tiff'))
                    arrays = [read_image(p) for p in files]
                else:
                    with (session/'frame_index.csv').open(newline='') as f:
                        rows = list(csv.DictReader(f))
                    arrays = [load_saved_frame(session, row) for row in rows]
                    self.assertEqual([int(r['sensor_offset_x']) for r in rows], [11, 12])
                    self.assertTrue(all(int(r['source_width']) == 12 for r in rows))
                    with (recorder.readable/'images_index.csv').open(newline='', encoding='utf-8-sig') as f:
                        images = list(csv.DictReader(f))
                    self.assertEqual(len(images), 1)
                    for row, original in zip(images, arrays):
                        self.assertEqual(row['Display preview path'], row['PNG path'])
                        self.assertIn('4095', row['Display scale'])
                        np.testing.assert_array_equal(read_image(recorder.readable/row['PNG path']), original)
                self.assertEqual([img.metadata['pixel_format'] for img in Capture(session).images], ['Mono12']*2)
                np.testing.assert_array_equal(arrays[0], expected[2:6, 1:4])
                np.testing.assert_array_equal(arrays[1], expected[3:9, 2:7])
                self.assertFalse(list(session.parent.rglob('*_display.png')))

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
