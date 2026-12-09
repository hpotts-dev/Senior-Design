"""Exercise the new controls, including asynchronous full configuration application."""
import json
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, perf_counter_ns, sleep
import unittest
from unittest.mock import patch
from PySide6 import QtCore, QtTest
from beamdiag.config import AppConfig, CameraConfig, RecordingConfig, ROLES, load_config
from beamdiag.gui import DiagnosticWindow, create_application
from beamdiag.runtime import DiagnosticEngine
from beamdiag.windows_paths import save_config

ROOT = Path(__file__).resolve().parents[1]


class LiveCaptureUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_application()

    def setUp(self):
        self.tmp = TemporaryDirectory(dir=ROOT/"validation")
        folder = Path(self.tmp.name)
        self.config = folder/"config.toml"
        self.cfg = AppConfig(cameras=tuple(CameraConfig(r, width=32, height=32) for r in ROLES),
            recording=RecordingConfig(output_dir=str(folder/"captures")))
        save_config(self.cfg, self.config)
        self.engine = DiagnosticEngine(self.cfg, self.config, ROOT, True, launch_pid=False)
        self.engine.start()
        self.window = DiagnosticWindow(self.engine)
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.engine.close()
        self.tmp.cleanup()

    def wait_for(self, check):
        end = perf_counter()+8
        while not check():
            self.app.processEvents()
            if perf_counter() > end:
                raise AssertionError("UI operation timed out")
            sleep(.005)

    def test_interval_accepts_direct_typing_and_saves_while_idle(self):
        field = self.window.snapshot_interval
        field.setFocus()
        field.lineEdit().selectAll()
        QtTest.QTest.keyClicks(field.lineEdit(), "12.5")
        QtTest.QTest.mouseClick(self.window.apply_interval, QtCore.Qt.MouseButton.LeftButton)
        self.assertEqual(self.engine.cfg.recording.snapshot_interval_s, 12.5)
        self.assertEqual(load_config(self.config).recording.snapshot_interval_s, 12.5)
        self.assertFalse(self.engine.record_all)
        self.assertFalse(self.engine.capture_active)
        self.assertIsNone(self.engine.capture_dir)

    def test_capture_button_opens_idle_and_records_separate_timestamped_sessions(self):
        button = self.window.capture_button
        output = Path(self.cfg.recording.output_dir)
        self.wait_for(lambda: all(w.latest.read() for w in self.engine.workers.values()))
        self.assertEqual(button.text(), "Start Capture")
        self.assertIn("#087343", button.styleSheet())
        self.assertFalse(self.window.view_output.isEnabled())
        self.assertFalse(self.window.snapshot_action.isEnabled())
        self.assertFalse(self.window.restart_timer.isEnabled())
        self.assertFalse(output.exists())

        before = datetime.now().astimezone()
        button.click()
        self.wait_for(lambda: self.engine.capture_active and button.text() == "Stop Capture")
        after = datetime.now().astimezone()
        first = self.engine.capture_dir
        metadata = json.loads((first/"session.json").read_text(encoding="utf-8"))
        started = datetime.fromisoformat(metadata["started_local"])
        self.assertLessEqual(before, started)
        self.assertLessEqual(started, after)
        self.assertEqual(first.name, started.strftime("%Y-%m-%d_%H-%M-%S.%f"))
        self.assertIn("#b11f32", button.styleSheet())
        self.assertTrue(self.window.view_output.isEnabled())
        self.assertTrue(self.window.snapshot_action.isEnabled())
        self.wait_for(lambda: all(list(first.glob(f"images/{role}/*.tiff")) for role in ROLES))
        self.window.snapshot_action.trigger()
        self.wait_for(lambda: all(list(first.glob(f"images/{role}/*_snapshot_*.tiff")) for role in ROLES))
        self.window.record.trigger()
        self.assertTrue(self.engine.record_all)
        self.wait_for(lambda: bool(list(first.glob("images/*/*_record_*.tiff"))))
        self.window.record.trigger()
        self.assertFalse(self.engine.record_all)

        button.click()
        self.wait_for(lambda: not self.engine.capture_active and button.text() == "Start Capture")
        self.assertIn("#087343", button.styleSheet())
        self.assertTrue(self.window.view_output.isEnabled())
        self.assertFalse(self.window.snapshot_action.isEnabled())
        self.assertEqual(self.engine.snapshot(), 0)
        centroids = (first/"centroids.csv").read_bytes()
        far = self.engine.workers["far_field"]
        stopped_at = far.latest.read().frame.sequence
        self.wait_for(lambda: far.latest.read().frame.sequence > stopped_at)
        self.assertEqual((first/"centroids.csv").read_bytes(), centroids)

        button.click()
        self.wait_for(lambda: self.engine.capture_active and button.text() == "Stop Capture")
        self.assertNotEqual(self.engine.capture_dir, first)
        self.assertEqual(set(output.iterdir()), {first, self.engine.capture_dir})
        button.click()
        self.wait_for(lambda: not self.engine.capture_active and button.text() == "Start Capture")

    def test_configuration_validation_preserves_file_and_typed_draft(self):
        before = self.config.read_bytes()
        self.window.config_button.click()
        dialog = self.window.config_dialog
        self.assertIn("background_frames", dialog.editor.toPlainText())
        dialog.editor.setPlainText("this is invalid TOML")
        dialog.apply_button.click()
        self.assertIn("Cannot apply", dialog.notice.text())
        self.assertIsNone(dialog.task)
        self.assertEqual(self.config.read_bytes(), before)

    def test_automatic_capture_uses_near_field_and_rearms_after_stop(self):
        self.wait_for(lambda: all(w.latest.read() for w in self.engine.workers.values()))
        self.window.timer.stop()
        base = perf_counter_ns()+10_000_000_000
        ns = 1_000_000_000
        near = self.engine.workers["near_field"].latest.read()
        far = self.engine.workers["far_field"].latest.read()

        def submit(item, second, present=True):
            stamp = base+second*ns
            # Clipping can invalidate a centroid without making the beam disappear.
            measurement = replace(item.measurement, received_ns=stamp, flux=10000 if present else 0,
                                  centroid_valid=False, reason="saturation" if present else "low_flux")
            self.engine.submit_frame(replace(item, measurement=measurement), 10)

        def poll(second):
            with patch("beamdiag.gui.perf_counter_ns", return_value=base+second*ns):
                self.window._update_auto_capture()

        auto = self.window.auto_capture_button
        self.assertFalse(auto.isChecked())
        with patch("beamdiag.gui.perf_counter_ns", return_value=base):
            auto.click()
        for second in range(61):
            submit(far, second)
        poll(60)
        self.assertFalse(self.engine.capture_active)

        for second in range(61, 122):
            submit(near, second)
        poll(121)
        self.assertTrue(self.engine.capture_active)
        first = self.engine.capture_dir
        self.assertEqual(self.window.capture_button.text(), "Stop Capture")

        for second in range(122, 302):
            submit(near, second, present=False)
        poll(301)
        self.assertTrue(self.engine.capture_active)
        submit(near, 302, present=False)
        poll(302)
        self.assertFalse(self.engine.capture_active)
        self.assertTrue(auto.isChecked())

        for second in range(303, 364):
            submit(near, second)
        poll(363)
        self.assertTrue(self.engine.capture_active)
        self.assertNotEqual(self.engine.capture_dir, first)
        self.window.capture_button.click()
        self.assertFalse(self.engine.capture_active)
        self.assertFalse(auto.isChecked())

    def test_full_config_apply_restarts_workers_and_keeps_window_usable(self):
        self.window.capture_button.click()
        self.wait_for(lambda: self.engine.capture_active)
        old = self.engine.session
        self.window.config_button.click()
        dialog = self.window.config_dialog
        text = dialog.editor.toPlainText().replace("width = 32", "width = 40").replace("display_fps = 60.0", "display_fps = 30.0")
        dialog.editor.setPlainText(text)
        dialog.apply_button.click()
        self.wait_for(lambda: dialog.task is None)
        self.assertIn("saved and applied", dialog.notice.text())
        self.wait_for(lambda: all(w.latest.read() for w in self.engine.workers.values()))
        self.assertFalse(self.engine.capture_active)
        self.assertTrue(self.window.timer.isActive())
        self.window.refresh()
        self.window.capture_button.click()
        self.wait_for(lambda: self.engine.capture_active)
        self.assertNotEqual(self.engine.session, old)
        self.window.restart_timer.trigger()
        self.window._snapshot()
        self.assertIn(str(self.engine.capture_dir), self.window.location.text())
        self.assertEqual(self.engine.workers["near_field"].latest.read().frame.image.shape, (32, 40))
