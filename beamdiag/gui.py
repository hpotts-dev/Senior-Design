"""Qt GUI: the main thread only reads latest frames; acquisition never waits for repaint."""
from __future__ import annotations

from time import perf_counter_ns
from pathlib import Path
import os
import numpy as np
from .alignment import plane_matrix
from .plots import AxisPlot
import cv2
from PySide6 import QtCore, QtGui, QtWidgets

from .config import PID_SOURCE_ROLE
from .display import preview_u8, resize_preview
from .runtime import DiagnosticEngine


class ReferenceImage(QtWidgets.QLabel):
    reference_selected = QtCore.Signal(float, float)

    def __init__(self):
        super().__init__("Waiting for camera…")
        self.frame_size: tuple[int, int] | None = None
        self.setCursor(QtCore.Qt.CursorShape.CrossCursor)
        self.setToolTip("Click the image to place the amber reference. Z uses detected centroids.")

    def frame_position(self, position: QtCore.QPointF) -> tuple[float, float] | None:
        pixmap = self.pixmap()
        if not self.frame_size or pixmap is None or pixmap.isNull():
            return None
        # QLabel centers the pixmap inside its contents; ignore clicks in the surrounding padding.
        logical_size = pixmap.deviceIndependentSize().toSize()
        bounds = QtWidgets.QStyle.alignedRect(self.layoutDirection(), self.alignment(), logical_size,
                                             self.contentsRect())
        x, y = position.x()-bounds.x(), position.y()-bounds.y()
        if not (0 <= x < bounds.width() and 0 <= y < bounds.height()):
            return None
        width, height = self.frame_size
        # Invert OpenCV's pixel-center resize mapping, retaining fractional-pixel coordinates.
        fx = (x+0.5)*width/bounds.width()-0.5
        fy = (y+0.5)*height/bounds.height()-0.5
        return max(0.0, min(width-1.0, fx)), max(0.0, min(height-1.0, fy))

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            position = self.frame_position(event.position())
            if position is not None:
                self.reference_selected.emit(*position)
                event.accept()
                return
        super().mousePressEvent(event)


def card_title(text, centered=False):
    title = QtWidgets.QLabel(text)
    title.setObjectName("cardTitle")
    if centered:
        title.setAlignment(QtCore.Qt.AlignCenter)
    return title


class CameraPanel(QtWidgets.QGroupBox):
    def __init__(self, role: str):
        super().__init__()
        self.image = ReferenceImage()
        self.image.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.image.setMinimumSize(170, 145)
        self.image.setStyleSheet("background: #080c12; color: #9eb2c8" if role == "dark_field" else
                                "background: white; color: #65748a; border: 1px solid #c3ceda")
        self.image.setScaledContents(False)
        self.image.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Expanding)
        self.metrics = QtWidgets.QLabel()
        self.metrics.setMinimumHeight(38)
        self.metrics.setWordWrap(True)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(card_title({"far_field":"FF", "near_field":"NF", "dark_field":"Dark Field"}[role], True))
        if role != "dark_field":
            self.coordinates = QtWidgets.QLabel("ΔX —    ΔY —", self.image)
            self.coordinates.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents)
            self.coordinates.setStyleSheet("background: white; border: 0; color: #17253b; padding: 3px; font-weight: bold")
            overlay = QtWidgets.QVBoxLayout(self.image)
            overlay.addWidget(self.coordinates, 0, QtCore.Qt.AlignTop | QtCore.Qt.AlignRight)
            overlay.addStretch()
        layout.addWidget(self.image, 1)
        self.options = QtWidgets.QWidget()
        details = QtWidgets.QVBoxLayout(self.options)
        self.display_range = QtWidgets.QLabel()
        self.display_range.setToolTip("Native sensor brightness on a fixed grayscale range.")
        details.addWidget(self.display_range)
        layout.addWidget(self.metrics)
        if role != "dark_field":
            self.trace = AxisPlot("Time (s)", "Displacement (px)", signed=True)
            layout.addWidget(self.trace, 1)
        editor = QtWidgets.QHBoxLayout()
        self.reference_x = QtWidgets.QDoubleSpinBox()
        self.reference_y = QtWidgets.QDoubleSpinBox()
        for field in (self.reference_x, self.reference_y):
            field.setDecimals(3)
            field.setRange(0, 0)
            field.setKeyboardTracking(False)
            field.setMinimumWidth(85)
            field.setToolTip("Delivered-frame pixel coordinates; origin is the top-left pixel")
        editor.addWidget(QtWidgets.QLabel("X"))
        editor.addWidget(self.reference_x)
        editor.addWidget(QtWidgets.QLabel("Y"))
        editor.addWidget(self.reference_y)
        self.apply_reference = QtWidgets.QPushButton("Set")
        editor.addWidget(self.apply_reference)
        details.addLayout(editor)
        actions = QtWidgets.QHBoxLayout()
        self.use_centroid = QtWidgets.QPushButton("Use detected centroid")
        self.center = QtWidgets.QPushButton("Center reference")
        self.camera_settings = QtWidgets.QPushButton("Settings…")
        self.camera_settings.setToolTip("Exposure, gain, frame rate, centroid thresholds and clipping limits")
        actions.addWidget(self.use_centroid)
        actions.addWidget(self.center)
        layout.addWidget(self.camera_settings)
        details.addLayout(actions)
        self.background_button = QtWidgets.QPushButton("Subtract background…")
        self.background_button.setToolTip("Cover this camera first, then press to average and save a per-pixel dark reference. Uncover after the saved message.")
        details.addWidget(self.background_button)
        self.background_notice = QtWidgets.QLabel("Cover camera before capturing a background.")
        self.background_notice.setWordWrap(True)
        details.addWidget(self.background_notice)
        if role == "dark_field":
            for widget in (self.reference_x, self.reference_y, self.apply_reference, self.use_centroid, self.center):
                widget.setEnabled(False)
            for index in range(editor.count()):
                editor.itemAt(index).widget().hide()
            self.use_centroid.hide()
            self.center.hide()
            self.image.setCursor(QtCore.Qt.CursorShape.ArrowCursor)
        self.reference_notice = QtWidgets.QLabel("Click the image, or enter X/Y and press Set.")
        if role == "dark_field":
            self.reference_notice.setText("Dark Field is displayed and captured without centroid processing.")
        self.reference_notice.setWordWrap(True)
        self.reference_notice.setMinimumHeight(34)
        details.addWidget(self.reference_notice)
        details.addStretch()
        self.options.setParent(self)
        self.options.hide()
        self.last_sequence = -1
        self.display_dirty = False
        self.editor_revision: int | None = None

    def sync_reference(self, x: float, y: float, revision: int, width: int, height: int):
        if self.editor_revision != revision or self.reference_x.maximum() != width-1 or self.reference_y.maximum() != height-1:
            for field, value, limit in ((self.reference_x, x, width-1), (self.reference_y, y, height-1)):
                field.setMaximum(limit)
                field.setValue(value)
            self.editor_revision = revision


class DiagnosticWindow(QtWidgets.QMainWindow):
    def __init__(self, engine: DiagnosticEngine):
        super().__init__()
        self.engine = engine
        self.settings_dialogs = {}
        self.feedback_dialog = None
        self.config_dialog = None
        self._config_applying = False
        self.setWindowTitle("Three-camera beam diagnostics"+(" — SIMULATION" if engine.simulated else " — BASLER"))
        self.resize(1450, 960)
        central = QtWidgets.QWidget()
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(central)
        self.setCentralWidget(scroll)
        layout = QtWidgets.QVBoxLayout(central)
        header = QtWidgets.QHBoxLayout()
        heading = QtWidgets.QLabel("Beam Alignment")
        heading.setStyleSheet("font-size: 29px; font-weight: bold; color: #101b31")
        reticle = QtGui.QPixmap(38, 38)
        reticle.fill(QtCore.Qt.transparent)
        painter = QtGui.QPainter(reticle)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        painter.setPen(QtGui.QPen(QtGui.QColor("#0965e6"), 2))
        painter.drawEllipse(7, 7, 24, 24)
        painter.drawEllipse(16, 16, 6, 6)
        for x1, y1, x2, y2 in ((0,19,11,19), (27,19,38,19), (19,0,19,11), (19,27,19,38)):
            painter.drawLine(x1, y1, x2, y2)
        painter.end()
        icon = QtWidgets.QLabel()
        icon.setPixmap(reticle)
        header.addWidget(icon)
        header.addWidget(heading)
        header.addStretch()
        self.aligned_reference = QtWidgets.QPushButton("Set Aligned Reference")
        self.aligned_reference.setToolTip(
            "Average the next three minutes of valid Near Field and Far Field centroids separately.")
        self.aligned_reference.clicked.connect(self._start_aligned_reference)
        header.addWidget(self.aligned_reference)
        header.addWidget(QtWidgets.QLabel("●  Demo" if engine.simulated else "●  Live Basler"))
        layout.addLayout(header)
        grid = QtWidgets.QGridLayout()
        layout.addLayout(grid, 1)
        self.panels = {r: CameraPanel(r) for r in engine.workers}
        grid.addWidget(self.panels["near_field"], 0, 0, 3, 1)
        grid.addWidget(self.panels["far_field"], 0, 1, 3, 1)
        self.panels["dark_field"].setParent(self)
        self.panels["dark_field"].hide()
        self.episodes = 0
        self.alarm = None
        for role, panel in self.panels.items():
            panel.image.reference_selected.connect(lambda x, y, r=role: self._manual_reference(r, x, y))
            panel.apply_reference.clicked.connect(lambda checked=False, r=role: self._numeric_reference(r))
            panel.use_centroid.clicked.connect(lambda checked=False, r=role: self._show_reference_changes(
                (self.engine.use_centroid_reference(r),)))
            panel.center.clicked.connect(lambda checked=False, r=role: self._show_reference_changes(
                (self.engine.center_reference(r),)))
            panel.camera_settings.clicked.connect(lambda checked=False, r=role: self._camera_settings(r))
            panel.background_button.clicked.connect(lambda checked=False, r=role: self._background(r))
        pid = QtWidgets.QGroupBox()
        pid_layout = QtWidgets.QVBoxLayout(pid)
        pid_heading = QtWidgets.QHBoxLayout()
        pid_heading.addWidget(card_title("PID"), 1)
        pid_layout.addLayout(pid_heading)
        pid_row = QtWidgets.QHBoxLayout()
        pid_layout.addLayout(pid_row, 1)
        equation = QtWidgets.QLabel("Equation<br><br><i>PID(s) = K<sub>p</sub> + K<sub>i</sub>/s + K<sub>d</sub> · s</i>")
        equation.setStyleSheet("font-size: 18px; padding: 6px")
        pid_row.addWidget(equation)
        self.status = QtWidgets.QLabel("Current output · waiting")
        self.status.setWordWrap(True)
        pid_row.addWidget(self.status, 1)
        feedback = QtWidgets.QPushButton("Settings")
        feedback.clicked.connect(self._feedback_settings)
        pid_heading.addWidget(feedback)
        self.status.setStyleSheet("font-size: 17px; padding: 6px; border-left: 1px solid #c6d1de")
        grid.addWidget(pid, 0, 2, 1, 2)
        self.fft = {}
        for col, role, title in ((2, "near_field", "NF FFT"), (3, "far_field", "FF FFT")):
            box = QtWidgets.QGroupBox()
            self.fft[role] = AxisPlot("Frequency (Hz)", "Magnitude (px)")
            chart_layout = QtWidgets.QVBoxLayout(box)
            chart_layout.addWidget(card_title(title))
            chart_layout.addWidget(self.fft[role], 1)
            grid.addWidget(box, 1, col)
        self.df_status = QtWidgets.QLabel("DF Status     Waiting")
        self.df_status.setObjectName("dfStatus")
        grid.addWidget(self.df_status, 3, 0)
        show_df = QtWidgets.QPushButton("Show DF")
        show_df.clicked.connect(lambda: self._camera_settings("dark_field"))
        grid.addWidget(show_df, 3, 1)
        output = QtWidgets.QGroupBox()
        output_layout = QtWidgets.QVBoxLayout(output)
        output_layout.addWidget(card_title("Output Settings"))
        self.capture_button = QtWidgets.QPushButton()
        self.capture_button.setObjectName("captureButton")
        self.capture_button.clicked.connect(self._toggle_capture)
        output_layout.addWidget(self.capture_button)
        self.auto_capture_button = QtWidgets.QPushButton("Automatic Capture")
        self.auto_capture_button.setObjectName("autoCaptureButton")
        self.auto_capture_button.setCheckable(True)
        self.auto_capture_button.setToolTip("Start after 1 minute with a Near Field beam. Stop after 3 minutes without it.")
        self.auto_capture_button.clicked.connect(self._arm_auto_capture)
        output_layout.addWidget(self.auto_capture_button)
        self.auto_capture_status = QtWidgets.QLabel()
        self.auto_capture_status.setWordWrap(True)
        self.auto_capture_status.hide()
        output_layout.addWidget(self.auto_capture_status)
        timed = QtWidgets.QHBoxLayout()
        timed.addWidget(QtWidgets.QLabel("Capture one image every"))
        self.snapshot_interval = QtWidgets.QDoubleSpinBox()
        self.snapshot_interval.setRange(.1, 86400)
        self.snapshot_interval.setDecimals(2)
        self.snapshot_interval.setSuffix(" s")
        self.snapshot_interval.setKeyboardTracking(False)
        self.snapshot_interval.setValue(engine.cfg.recording.snapshot_interval_s)
        timed.addWidget(self.snapshot_interval)
        self.apply_interval = QtWidgets.QPushButton("Apply")
        self.apply_interval.clicked.connect(self._apply_snapshot_interval)
        timed.addWidget(self.apply_interval)
        output_layout.addLayout(timed)
        self.view_output = QtWidgets.QPushButton("View Output Data")
        self.view_output.setObjectName("viewData")
        self.view_output.clicked.connect(self._view_output)
        output_layout.addWidget(self.view_output)
        grid.addWidget(output, 2, 2, 2, 2)
        for col in range(4):
            grid.setColumnStretch(col, 1)
        grid.setRowStretch(0, 2)
        grid.setRowStretch(1, 4)
        grid.setRowStretch(2, 1)
        self.capture_menu = self.menuBar().addMenu("Capture")
        self.record = self.capture_menu.addAction("Record all frames (R)")
        self.record.setCheckable(True)
        self.record.setToolTip("Save additional images at the configured recording stride during capture.")
        self.record.toggled.connect(engine.set_record_all)
        self.snapshot_action = self.capture_menu.addAction("Snapshot (S)", self._snapshot)
        self.capture_menu.addAction("Use detected centroids (Z)", self._references)
        self.restart_timer = self.capture_menu.addAction("Restart snapshot timer", engine.restart_snapshot_timer)
        self.config_button = QtWidgets.QPushButton("Configuration")
        self.config_button.clicked.connect(self._configuration)
        self.capture_menu.addAction("Configuration…", self.config_button.click)
        self.location = QtWidgets.QLabel()
        self.statusBar().addWidget(self.location)
        self.shortcuts = {}
        for key, callback in [("R", self.record.toggle), ("S", self._snapshot), ("Z", self._references), ("Q", self.close)]:
            shortcut = QtGui.QShortcut(QtGui.QKeySequence(key), self)
            shortcut.setContext(QtCore.Qt.ShortcutContext.WindowShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(callback)
            self.shortcuts[key] = shortcut
        self._sync_capture_controls()
        self._tick_count = 0
        self.timer = QtCore.QTimer(self)
        self.timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(max(1, round(1000/engine.cfg.display_fps)))

    def _sync_capture_controls(self):
        active = self.engine.capture_active
        _, auto_status = self.engine.auto_capture.evaluate(perf_counter_ns(), active)
        self.auto_capture_button.setChecked(bool(auto_status))
        self.auto_capture_status.setText(auto_status)
        self.auto_capture_status.setVisible(bool(auto_status))
        label = "Stop Capture" if active else "Start Capture"
        if self.capture_button.text() != label:
            self.capture_button.setText(label)
            background, hover = ("#b11f32", "#c62b3e") if active else ("#087343", "#0b8250")
            self.capture_button.setStyleSheet(
                f"QPushButton {{ color: white; background: {background}; font-weight: bold; padding: 12px; }}"
                f"QPushButton:hover {{ background: {hover}; }}"
            )
        self.snapshot_action.setEnabled(active)
        self.restart_timer.setEnabled(active)
        self.shortcuts["S"].setEnabled(active)
        self.record.blockSignals(True)
        self.record.setChecked(self.engine.record_all)
        self.record.blockSignals(False)
        folder = self.engine.capture_dir
        self.location.setText(str(folder) if folder is not None else "Capture idle")
        self.location.setToolTip(str(folder) if folder is not None else "")
        self.view_output.setEnabled(self.engine.readable_dir is not None)

    @staticmethod
    def _capture_issues(recording):
        if recording["write_errors"] or recording["frames_dropped"] or recording["telemetry_dropped"]:
            return (f"{recording['frames_dropped']} image drops, {recording['telemetry_dropped']} sample drops, "
                    f"{recording['write_errors']} write errors. {recording['last_error']}").rstrip()
        return ""

    def _toggle_capture(self):
        self.engine.auto_capture.arm(None)
        self._change_capture(not self.engine.capture_active)

    def _arm_auto_capture(self, enabled):
        self.engine.auto_capture.arm(perf_counter_ns() if enabled else None)
        self._sync_capture_controls()

    def _update_auto_capture(self):
        if self.engine.stop.is_set():
            return
        action, status = self.engine.auto_capture.evaluate(perf_counter_ns(), self.engine.capture_active)
        if status != self.auto_capture_status.text():
            self.auto_capture_status.setText(status)
        if action is not None:
            self._change_capture(action, automatic=True)

    def _change_capture(self, start, *, automatic=False):
        if not start:
            self.capture_button.setText("Stopping Capture…")
            self.capture_button.setEnabled(False)
            self.capture_button.repaint()
            QtWidgets.QApplication.setOverrideCursor(QtGui.QCursor(QtCore.Qt.CursorShape.WaitCursor))
        try:
            if not start:
                result = self.engine.stop_capture()
                issues = self._capture_issues(result)
                message = "Automatic capture stopped." if automatic else "Capture stopped."
                if not result["drain_complete"]:
                    message = "Capture stopped before all queued data was written."
                self.statusBar().showMessage(f"{message} {issues}".rstrip(), 8000 if issues or not result["drain_complete"] else 4000)
            else:
                self.engine.start_capture()
                self.statusBar().showMessage("Automatic capture started." if automatic else "Capture started.", 4000)
        except (OSError, RuntimeError, ValueError) as exc:
            if automatic:
                self.engine.auto_capture.arm(None)
            action = "start" if start else "stop"
            self.statusBar().showMessage(f"Cannot {action} capture: {exc}", 8000)
        finally:
            if not start:
                QtWidgets.QApplication.restoreOverrideCursor()
                self.capture_button.setEnabled(True)
            self._sync_capture_controls()

    def _view_output(self):
        folder = self.engine.readable_dir
        if folder is not None and not QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(folder))):
            self.statusBar().showMessage("Cannot open the capture folder.", 6000)

    def _snapshot(self):
        self.statusBar().showMessage(f"Queued {self.engine.snapshot()} snapshots", 3000)

    def _apply_snapshot_interval(self):
        self.snapshot_interval.interpretText()
        try:
            self.engine.set_snapshot_interval(self.snapshot_interval.value())
            message = ("Interval saved. Timed images resume on the next frame." if self.engine.capture_active
                       else "Interval saved for the next capture.")
            self.statusBar().showMessage(message, 6000)
        except (ValueError, OSError) as exc:
            self.statusBar().showMessage(f"Cannot save interval: {exc}", 8000)

    def _background(self, role):
        try:
            self.engine.workers[role].request_background()
            self.panels[role].background_notice.setText(self.engine.workers[role].background_status)
        except ValueError as exc:
            self.panels[role].background_notice.setText(str(exc))

    def _configuration(self):
        if self.config_dialog is None:
            from .config_gui import ConfigDialog
            self.config_dialog = ConfigDialog(self.engine, self)
            self.config_dialog.applying.connect(self._configuration_applying)
            self.config_dialog.applied.connect(self._configuration_applied)
        self.config_dialog.show()
        self.config_dialog.raise_()
        self.config_dialog.activateWindow()

    def _configuration_applying(self, active):
        self._config_applying = active
        self.centralWidget().setEnabled(not active)
        self.capture_menu.setEnabled(not active)
        for key in ("R", "S", "Z"):
            self.shortcuts[key].setEnabled(not active)
        if active:
            self.timer.stop()
            for role, dialog in self.settings_dialogs.items():
                panel = self.panels[role]
                panel.options.setParent(panel)
                panel.options.hide()
                if role == "dark_field":
                    panel.image.setParent(panel)
                dialog.close()
                dialog.deleteLater()
            self.settings_dialogs.clear()
            if self.feedback_dialog is not None:
                self.feedback_dialog.close()
                self.feedback_dialog.deleteLater()
                self.feedback_dialog = None
        else:
            self._sync_capture_controls()
            self.timer.start(max(1, round(1000/self.engine.cfg.display_fps)))

    def _configuration_applied(self):
        for panel in self.panels.values():
            panel.last_sequence = -1
            panel.editor_revision = None
        self.snapshot_interval.setValue(self.engine.cfg.recording.snapshot_interval_s)
        self.episodes = 0

    def _start_aligned_reference(self):
        self.engine.start_aligned_reference()
        self._update_aligned_reference()

    def _update_aligned_reference(self):
        remaining, changes = self.engine.poll_aligned_reference()
        if remaining:
            minutes, seconds = divmod(remaining, 60)
            self.aligned_reference.setText(f"Averaging Reference ({minutes}:{seconds:02d})")
            self.aligned_reference.setEnabled(False)
        elif not self.aligned_reference.isEnabled():
            self.aligned_reference.setText("Set Aligned Reference")
            self.aligned_reference.setEnabled(True)
        if changes:
            self._show_reference_changes(changes, refresh=False)

    def _references(self):
        self._show_reference_changes(self.engine.set_references_detailed())

    def _camera_settings(self, role):
        if role not in self.settings_dialogs:
            from .settings_gui import CameraSettingsDialog
            self.settings_dialogs[role] = CameraSettingsDialog(self.engine, role, self)
            panel = self.panels[role]
            dialog = self.settings_dialogs[role]
            if role == "dark_field":
                dialog.layout().insertWidget(0, panel.image)
                dialog.resize(570, 790)
            dialog.tabs.addTab(panel.options, "Image controls")
            if role == "dark_field":
                panel.image.show()
        dialog = self.settings_dialogs[role]
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _feedback_settings(self):
        if self.feedback_dialog is None:
            from .feedback_gui import FeedbackSettingsDialog
            self.feedback_dialog = FeedbackSettingsDialog(self.engine, self)
        self.feedback_dialog.show()
        self.feedback_dialog.raise_()
        self.feedback_dialog.activateWindow()

    def _manual_reference(self, role: str, x: float, y: float):
        if role == "dark_field":
            return
        self._show_reference_changes((self.engine.set_reference(role, x, y),))

    def _numeric_reference(self, role: str):
        panel = self.panels[role]
        self._manual_reference(role, panel.reference_x.value(), panel.reference_y.value())

    def _show_reference_changes(self, changes, *, refresh=True):
        for change in changes:
            panel = self.panels[change.role]
            if change.applied:
                panel.reference_notice.setText(f"Reference set to ({change.x:.3f}, {change.y:.3f}) px.")
                panel.reference_notice.setStyleSheet("color: #087446")
                panel.display_dirty = True
            else:
                panel.reference_notice.setText(f"Reference unchanged: {change.reason}.")
                panel.reference_notice.setStyleSheet("color: #995100")
        count = sum(change.applied for change in changes)
        self.statusBar().showMessage(f"Set {count} of {len(changes)} references. See each camera's message.", 6000)
        # Redraw a changed target even if the camera has not delivered another frame.
        if refresh:
            self.refresh()

    def refresh(self):
        if self._config_applying:
            return
        self._update_auto_capture()
        self._update_aligned_reference()
        for role, worker in self.engine.workers.items():
            panel = self.panels[role]
            item = worker.latest.read()
            new_frame = item is not None and item.frame.sequence != panel.last_sequence
            if item is None or (not new_frame and not panel.display_dirty):
                continue
            frame, m = item.frame, item.measurement
            image = item.corrected_image if item.corrected_image is not None else frame.image
            scale = min(1.0, min(self.engine.cfg.display_width, max(1, panel.image.width()))/image.shape[1],
                        max(1, panel.image.height())/image.shape[0])
            if scale < 1:
                image = resize_preview(image, max(1, round(image.shape[1]*scale)), max(1, round(image.shape[0]*scale)))
            image, white = preview_u8(image, worker.cfg.pixel_format)
            panel.display_range.setText(f"Native range 0–{white} DN")
            # Display overlay lives in a small display-only copy; raw recorded pixels are untouched.
            display = cv2.cvtColor(image, cv2.COLOR_GRAY2RGB)
            height, width = frame.image.shape
            rx, ry, revision = worker.processor.reference_state(width, height)
            panel.sync_reference(rx, ry, revision, width, height)
            sx, sy = display.shape[1]/width, display.shape[0]/height
            if role != "dark_field":
                cx, cy = round((rx+.5)*sx-.5), round((ry+.5)*sy-.5)
                for x in range(0, display.shape[1], 10):
                    cv2.line(display, (x, cy), (x+5, cy), (110, 125, 145), 1)
                for y in range(0, display.shape[0], 10):
                    cv2.line(display, (cx, y), (cx, y+5), (110, 125, 145), 1)
            if worker.cfg.analysis_roi:
                x, y, w, h = worker.cfg.analysis_roi
                cv2.rectangle(display, (round(x*sx), round(y*sy)),
                              (round((x+w-1)*sx), round((y+h-1)*sy)), (100, 160, 255), 1)
            if m is not None and m.centroid_valid:
                cv2.drawMarker(display, (round((m.centroid_x+0.5)*sx-0.5), round((m.centroid_y+0.5)*sy-0.5)),
                               (0, 230, 180), cv2.MARKER_CROSS, 16, 1)
            if role != "dark_field":
                cv2.drawMarker(display, (round((rx+0.5)*sx-0.5), round((ry+0.5)*sy-0.5)),
                               (255, 180, 40), cv2.MARKER_TILTED_CROSS, 12, 1)
            qimage = QtGui.QImage(display.data, display.shape[1], display.shape[0], display.strides[0],
                                 QtGui.QImage.Format.Format_RGB888)
            panel.image.setPixmap(QtGui.QPixmap.fromImage(qimage.copy()))
            panel.image.frame_size = (width, height)
            panel.last_sequence = frame.sequence
            panel.display_dirty = False
            if new_frame:
                self.engine.note_display(frame.received_ns, frame.camera_to_host_ms)
        self._tick_count += 1
        # Stats and text refresh at ~5 Hz, independent of image refresh rate.
        if self._tick_count % max(1, round(self.engine.cfg.display_fps/5)):
            self.engine.poll_control()
            return
        stats = self.engine.stats(include_timing=False)
        for role, worker in self.engine.workers.items():
            s, panel = stats["cameras"][role], self.panels[role]
            panel.background_notice.setText(worker.background_status)
            panel.background_button.setEnabled(s["state"] == "running")
            item = worker.latest.read()
            if not item:
                panel.metrics.setText(f"{s['state']}\n{s['last_error']}")
                continue
            if role == "dark_field":
                continue
            m = item.measurement
            history, spectrum = self.engine.series[role].snapshot()
            unit = "px"
            matrix = plane_matrix(worker.cfg, self.engine.simulated)
            points = np.asarray(history, dtype=float).reshape(-1, 3)
            delta = np.array([m.error_x_px, m.error_y_px])
            if matrix:
                transform = np.asarray(matrix).T/25.4
                points[:, 1:] = points[:, 1:] @ transform
                delta = delta @ transform
                unit = "in"
            if len(points):
                points[:, 0] -= points[0, 0]
            radii = np.linalg.norm(points[:, 1:], axis=1)
            radii = radii[np.isfinite(radii)]
            panel.trace.vertical = f"Displacement ({unit})"
            panel.trace.set_points(points)
            self.fft[role].set_points(zip(spectrum[0], *spectrum[1].T) if spectrum is not None else ())
            if m.centroid_valid:
                panel.coordinates.setText(f"ΔX  {delta[0]:+.5g} {unit}\nΔY  {delta[1]:+.5g} {unit}")
                label = ""
                if len(radii):
                    label += (f"RMS {np.sqrt(np.mean(radii**2)):.4g}    PV {np.ptp(radii):.4g}"
                              f"    Δ {np.linalg.norm(delta):.4g} {unit}")
            else:
                panel.coordinates.setText("ΔX —    ΔY —")
                label = f"Centroid unavailable · {m.reason}"
            panel.metrics.setText(label)
        stamp, state, episodes = self.engine.dark_field.snapshot
        if stamp is None or perf_counter_ns()-stamp > max(1e9, 2.5e9/self.engine.workers["dark_field"].cfg.fps):
            state = "Waiting"
        color = {"Waiting": "#65748a", "OK": "#087d43", "BAD": "#b8172b"}[state]
        self.df_status.setText(f"DF Status     <b style='color:{color}'>{state}</b>")
        if episodes > self.episodes:
            self.episodes = episodes
            if self.alarm is None:
                self.alarm = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Warning, "Dark Field",
                    "Aberrations detected in the DF.", QtWidgets.QMessageBox.Ok, self)
                self.alarm.setModal(False)
            self.alarm.show()
        r, p = stats["recording"], stats["control"]
        self.status.setText(f"Current output · {p['state']}\nX  {p['x']:+.5f}    Y  {p['y']:+.5f}\nNormalized")
        self.status.setToolTip(p["reason"])
        active = self.engine.capture_active
        if active and (issues := self._capture_issues(r)):
            self.statusBar().showMessage(f"Capture: {issues}")
        if self.snapshot_action.isEnabled() != active or self.record.isChecked() != self.engine.record_all:
            self._sync_capture_controls()

    def closeEvent(self, event):
        if self._config_applying:
            self.statusBar().showMessage("Finishing the configuration update before closing…", 4000)
            event.ignore()
            return
        self.timer.stop()
        for dialog in self.settings_dialogs.values():
            dialog.close()
        if self.feedback_dialog is not None:
            self.feedback_dialog.close()
        if self.config_dialog is not None:
            self.config_dialog.close()
        # Engine shutdown is owned by the CLI finally block after Qt exits.
        event.accept()


def create_application():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    # Qt's offscreen plugin may have an empty font database on Windows.
    if not QtGui.QFontDatabase.families():
        font = Path(os.environ.get("WINDIR") or os.environ.get("SystemRoot") or ".")/"Fonts"/"segoeui.ttf"
        if font.is_file():
            QtGui.QFontDatabase.addApplicationFont(str(font))
    app.setFont(QtGui.QFont("Segoe UI", 10))
    app.setStyle("Fusion")
    app.setStyleSheet("""
        QWidget { color: #122038; font-family: 'Segoe UI'; font-size: 13px; }
        QMainWindow, QScrollArea, QDialog { background: #f7f9fc; }
        QGroupBox { background: white; border: 1px solid #aab9ca; border-top: 3px solid #2677de;
                    border-radius: 5px; margin-top: 12px; padding: 24px 6px 6px; font-weight: bold; }
        QLabel#cardTitle { background: #e6ebf2; font-size: 22px; font-weight: bold; padding: 5px 9px; }
        QGroupBox:!flat { padding: 4px; margin-top: 0; }
        QGroupBox::title { subcontrol-origin: padding; subcontrol-position: top left;
                        background: #e8edf4; padding: 3px 13px; font-size: 19px; }
        QPushButton { background: #eaf0f6; border: 1px solid #a6b4c4; padding: 7px 12px; border-radius: 4px; }
        QPushButton:hover { background: #dae8fa; }
        QPushButton#autoCaptureButton:checked { background: #d4e6ff; border: 1px solid #2677de; }
        QPushButton#viewData { color: white; background: #075bee; font-weight: bold; padding: 12px; }
        QLabel#dfStatus { background: white; border: 1px solid #acbbcd; padding: 7px; font-size: 18px; }
    """)
    return app


def run_gui(engine: DiagnosticEngine, duration_s: float = 0.0) -> int:
    app = create_application()
    window = DiagnosticWindow(engine)
    window.show()
    stop_timer = QtCore.QTimer()
    stop_timer.timeout.connect(lambda: window.close() if engine.stop.is_set() else None)
    stop_timer.start(100)
    if duration_s > 0:
        QtCore.QTimer.singleShot(round(duration_s*1000), window.close)
    return app.exec()
