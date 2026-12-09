"""Offline report exports preserve native cropped frames."""
import csv
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
import unittest

import numpy as np

from beamdiag.config import AppConfig, CameraConfig, ROLES
from beamdiag.image_io import read_image
from beamdiag.model import DiagnosticFrame, Frame
from beamdiag.recording import AsyncRecorder, create_session
from beamdiag.report import generate_report


class SavedCropReportTests(unittest.TestCase):
    def test_offline_report_exports_native_crop_with_archived_background(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = AppConfig(cameras=tuple(CameraConfig(role, width=8, height=6) for role in ROLES))
            cfg = replace(cfg, recording=replace(cfg.recording, output_dir=temp, compact_output=False))
            raw = create_session(cfg, root, True)
            recorder = AsyncRecorder(cfg, raw)
            pixels = np.arange(48, dtype=np.uint16).reshape(6, 8)+500
            reference = "dark.npz"
            np.savez(raw/reference, image=np.full_like(pixels, 400))
            frame = Frame("far_field", 1, perf_counter_ns(), 0, pixels)
            recorder.capture(DiagnosticFrame(frame, None, background_file=reference, saved_image_roi=(4, 3, 3, 2)))
            recorder.start()
            self.assertTrue(recorder.close()["drain_complete"])

            generate_report(raw, image_interval=0)
            with (recorder.readable/"images_index.csv").open(encoding="utf-8-sig", newline="") as stream:
                row, = csv.DictReader(stream)
            self.assertEqual(row["PNG path"], row["Display preview path"])
            png = read_image(recorder.readable/row["PNG path"])
            self.assertEqual(png.dtype, np.uint16)
            np.testing.assert_array_equal(png, pixels[3:5, 4:7])
