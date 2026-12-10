"""One acquisition/analysis worker per camera; presentation and storage stay off the feedback path."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock, Thread
from time import perf_counter, perf_counter_ns
import json
import logging
import math
import secrets
import shutil
import numpy as np

from .alignment import AlignedReference, ApproachAngle, DarkFieldMonitor, DisplacementSeries
from .auto_capture import AutoCaptureTrigger
from .compact import CompactRecorder
from .cameras import BaslerCamera, SimulatedCamera
from .centroid import CentroidProcessor
from .config import AppConfig, CameraConfig, PID_SOURCE_ROLE, validate, bandwidth_report
from .model import DiagnosticFrame, LatestValue, ReferenceChange
from .recording import AsyncRecorder, CameraInfoEvent, CaptureLogHandler, create_session, recording_counts
from .pid_process import PIDProcess
from .capture_layout import capture_paths
from .transport import ErrorPublisher, STATES
from .timing import percentiles
from .camera_settings import ACQUISITION_FIELDS, SettingsEvent, live_values, with_live_settings
from .feedback_settings import feedback_values, pid_values, with_feedback_settings, with_pid_settings
from .background import load_background, save_background, signature, subtract_background
from .windows_paths import save_config, resolve_recording_path

log = logging.getLogger(__name__)


class CameraWorker:
    def __init__(self, cfg: CameraConfig, engine: DiagnosticEngine):
        self.cfg, self.engine = cfg, engine
        self.latest: LatestValue[DiagnosticFrame] = LatestValue()
        self.processor = CentroidProcessor(cfg, simulated=engine.simulated)
        self.background_status = "No saved background"
        self._background = None
        self._background_archive = ""
        self._background_request = Event()
        self._dark_sum = None
        self._dark_count = 0
        self._dark_future = None
        if cfg.background_file:
            try:
                self._background = load_background(cfg, engine.config_path, simulated=engine.simulated)
                self._background_archive = engine.archive_background(cfg.background_file)
                self.background_status = "Saved background active"
            except (OSError, ValueError, KeyError) as exc:
                self.background_status = f"Background inactive: {exc}"
                log.warning("%s: %s", cfg.role, self.background_status)
        self.thread = Thread(target=self.run, name=f"camera-{cfg.role}", daemon=True)
        self._lock = Lock()
        self._state = "starting"
        self._error = ""
        self._frames = self._errors = self._timeouts = self._skipped = 0
        self._arrivals = deque(maxlen=60)
        self._latencies = deque(maxlen=4096)
        self._centroid_times = deque(maxlen=4096)
        self._camera_latencies = deque(maxlen=4096)
        self._deadline_misses = 0
        self.info = {}
        self.sample_fps = cfg.fps
        self._pending_lock = Lock()
        self._settings_pending = Event()
        self._pending_settings = None
        self._applying_settings = False
        self._request_id = 0
        self._last_update = {"completed_request_id": 0, "last_update_status": "", "last_update_message": ""}
        self.controls: LatestValue[dict] = LatestValue()
        self.controls.publish({"ready": False, "request_id": 0, "status": "waiting",
                               "message": "Waiting for camera", "values": live_values(cfg), "capabilities": {},
                               "feedback_values": feedback_values(cfg)})

    def queue_settings(self, patch: dict, category="camera") -> int:
        with self._pending_lock:
            if self._pending_settings is not None or self._applying_settings:
                raise ValueError("A settings update is already in progress")
            self._request_id += 1
            request_id = self._request_id
            self._pending_settings = (request_id, dict(patch), category)
            previous = self.controls.read()
            self.controls.publish({**previous, "request_id": request_id, "status": "queued",
                                   "message": "Queued for the camera worker"})
            self._settings_pending.set()
            return request_id

    def _publish_controls(self, source, status="ready", message="Live camera settings", request_id=0):
        state = source.control_state()
        self.sample_fps = min(self.cfg.fps, state.get("resulting_fps") or self.cfg.fps, 1e6/self.cfg.exposure_us)
        payload = self.info.get("payload_bytes") or self.cfg.width*self.cfg.height*(1 if self.cfg.pixel_format == "Mono8" else 2)
        throughput = self.info.get("throughput_limit_bps") or self.cfg.throughput_limit_bps
        self.controls.publish({**state, **self._last_update, "values": {**state["values"], **{k: v for k, v in live_values(self.cfg).items() if k not in ACQUISITION_FIELDS}},
            "feedback_values": feedback_values(self.cfg),
            "ready": True, "request_id": request_id, "status": status, "message": message,
            "delivery_budget_max_fps": 0.9*throughput/payload})

    def _apply_pending_settings(self, source):
        if not self._settings_pending.is_set():
            return
        with self._pending_lock:
            pending = self._pending_settings
            self._pending_settings = None
            self._settings_pending.clear()
            self._applying_settings = True
        if pending is None:
            with self._pending_lock:
                self._applying_settings = False
            return
        request_id, patch, category = pending
        success, message = False, ""
        previous = self.cfg
        try:
            cfg = with_feedback_settings(previous, patch) if category == "feedback" else with_live_settings(previous, patch)
            hardware_changed = any(getattr(cfg, key) != getattr(previous, key) for key in ACQUISITION_FIELDS)
            if hardware_changed:
                actual = source.apply_settings({key: getattr(cfg, key) for key in ACQUISITION_FIELDS})
                cfg = replace(cfg, **{key: getattr(actual, key) for key in ACQUISITION_FIELDS})
            self.cfg = source.cfg = cfg
            if signature(cfg) != signature(previous):
                self._background = None
                self._background_archive = ""
                self._dark_sum = None
                self._dark_count = 0
                self._background_request.clear()
                self.background_status = "Camera settings changed; capture a new background"
            if replace(cfg, saved_image_roi=previous.saved_image_roi) != previous or category == "feedback":
                self.processor.update_settings(cfg, explicit_calibration=category == "feedback",
                                               update_reference="reference_px" in patch)
            actual = feedback_values(cfg) if category == "feedback" else live_values(cfg)
            clamped = [key for key in patch if actual[key] != patch[key]]
            message = "Applied"+(f"; camera adjusted {', '.join(clamped)} to supported values" if clamped else "")
            success = True
        except Exception as exc:
            message = f"Update failed: {exc}"
            try:
                state = source.control_state()
                self.cfg = source.cfg = replace(previous, **{key: state["values"][key] for key in ACQUISITION_FIELDS})
                if self.cfg != previous:
                    self.processor.update_settings(self.cfg)
            except Exception:
                pass  # The acquisition loop will reconnect if the device is no longer accessible.
            log.warning("%s: %s", self.cfg.role, message)
        finally:
            self._last_update = {"completed_request_id": request_id, "last_update_status": "applied" if success else "failed",
                                 "last_update_message": message}
            source.info["live_values"] = live_values(self.cfg)
            self.engine.record_camera_info(self.cfg.role, source.info)
            try:
                self._publish_controls(source, "applied" if success else "failed", message, request_id)
            except Exception as exc:
                self.controls.publish({**self.controls.read(), **self._last_update, "ready": False, "request_id": request_id,
                                       "status": "failed", "message": f"{message}; readback failed: {exc}"})
            if hasattr(self.engine, "_settings_finished"):
                self.engine._settings_finished(self.cfg.role, self.cfg)
            _, _, revision = self.processor.reference_state(self.cfg.width, self.cfg.height)
            self.engine.submit_capture_event(SettingsEvent(self.cfg.role, request_id, perf_counter_ns(),
                self._frames+1, success, patch,
                feedback_values(self.cfg) if category == "feedback" else live_values(self.cfg),
                message, revision, category))
            with self._pending_lock:
                self._applying_settings = False

    def stats(self, include_timing: bool = True) -> dict:
        item = self.latest.read()
        with self._lock:
            fps = (len(self._arrivals)-1)/((self._arrivals[-1]-self._arrivals[0])/1e9) if len(self._arrivals) > 1 else 0.0
            result = {"state": self._state, "last_error": self._error, "frames": self._frames, "errors": self._errors,
                    "timeouts": self._timeouts, "sdk_skipped": self._skipped, "fps": fps,
                    "age_ms": (perf_counter_ns()-item.frame.received_ns)/1e6 if item else None,
                    "host_deadline_misses": self._deadline_misses}
            if include_timing:
                latencies, centroids = tuple(self._latencies), tuple(self._centroid_times)
                camera_latencies = tuple(self._camera_latencies)
        if include_timing:
            result.update(host_processing=percentiles(latencies), centroid=percentiles(centroids),
                          camera_to_host=percentiles(camera_latencies))
        return result

    def request_background(self):
        if self._background_request.is_set() or self._dark_future is not None:
            raise ValueError("A background capture is already in progress")
        self._background_request.set()
        self.background_status = f"Keep camera covered: averaging {self.cfg.background_frames} frames"

    def _background_step(self, frame):
        if self._dark_future is not None and self._dark_future.done():
            future, self._dark_future = self._dark_future, None
            try:
                image, cfg, archive = future.result()
                if signature(cfg) != signature(self.cfg):
                    raise ValueError("Camera settings changed while saving; recapture the background")
                self._background, self._background_archive = image, archive
                self.cfg = replace(self.cfg, background_file=cfg.background_file, background=0)
                self.processor.update_settings(self.cfg)
                self.engine._settings_finished(self.cfg.role, self.cfg)
                self.background_status = "Background saved and active — uncover camera"
            except Exception as exc:
                self.background_status = f"Background failed: {exc}"
                log.warning("%s: %s", self.cfg.role, self.background_status)
        if not self._background_request.is_set():
            return
        if self._dark_sum is None:
            self._dark_sum = np.zeros(frame.image.shape, np.float32)
        np.add(self._dark_sum, frame.image, out=self._dark_sum)
        self._dark_count += 1
        if self._dark_count >= self.cfg.background_frames:
            average = np.rint(self._dark_sum/self._dark_count).astype(frame.image.dtype)
            average.flags.writeable = False
            self._dark_sum, self._dark_count = None, 0
            self._background_request.clear()
            self._dark_future = self.engine._background_pool.submit(self.engine.persist_background, self.cfg, average)
            self.background_status = "Saving averaged background; keep camera covered"

    def run(self):
        stop = self.engine.stop
        retry_delay = 0.2
        while not stop.is_set():
            source = SimulatedCamera(self.cfg) if self.engine.simulated else BaslerCamera(self.cfg)
            try:
                with self._lock:
                    self._state = "opening"
                source.open()
                self.info = source.info
                self._publish_controls(source)
                self.engine.record_camera_info(self.cfg.role, source.info)
                with self._lock:
                    self._state, self._error = "running", ""
                last_arrival = perf_counter()
                while not stop.is_set():
                    self._apply_pending_settings(source)
                    frame = source.read(stop)
                    if frame is None:
                        if stop.is_set():
                            break
                        with self._lock:
                            self._timeouts += 1
                        delivery_timeout = max(1.0, 3/self.cfg.fps, 3*self.cfg.exposure_us/1e6)
                        if perf_counter()-last_arrival > delivery_timeout:
                            raise TimeoutError(f"No frames for {delivery_timeout:g} seconds; reopening camera")
                        continue
                    last_arrival = perf_counter()
                    # Sequence remains monotonic across camera reconnects.
                    frame = replace(frame, sequence=self._frames+1)
                    self._background_step(frame)
                    # Dark Field has no centroid/moment calculation or telemetry rows.
                    corrected = subtract_background(frame.image, self._background)
                    measurement = None
                    if self.cfg.role != "dark_field":
                        analysis = replace(frame, image=corrected) if corrected is not None else frame
                        measurement = self.processor.process(analysis, native_image=frame.image)
                    # Publish feedback before UI handoff and before any recording queue operations.
                    if measurement is None:
                        self.engine.dark_field.update(frame.received_ns, float(frame.image.mean()), self.cfg)
                    else:
                        self.engine.approach.publish(measurement, self.engine.cfg.pid.max_sample_age_ms,
                                                     self.engine.publisher.send)
                    item = DiagnosticFrame(frame, measurement, background_file=self._background_archive,
                                           saved_image_roi=self.cfg.saved_image_roi, corrected_image=corrected)
                    self.latest.publish(item)
                    self.engine.submit_frame(item, self.sample_fps)
                    retry_delay = 0.2
                    with self._lock:
                        self._frames += 1
                        self._skipped += frame.skipped
                        self._arrivals.append(frame.received_ns)
                        if frame.camera_to_host_ms is not None:
                            self._camera_latencies.append(frame.camera_to_host_ms)
                        if measurement is not None:
                            self._latencies.append(measurement.host_processing_ms)
                            self._centroid_times.append(measurement.centroid_ms)
                            self._deadline_misses += measurement.host_processing_ms > self.engine.cfg.latency_target_ms
            except Exception as exc:
                if self.cfg.role == "near_field":
                    self.engine.auto_capture.camera_interrupted()
                with self._lock:
                    self._state, self._error = "retrying", str(exc)
                    self._errors += 1
                log.warning("%s: %s; retrying in %.1fs", self.cfg.role, exc, retry_delay)
                self.controls.publish({**self.controls.read(), "ready": False, "status": "waiting", "message": str(exc)})
                stop.wait(retry_delay)
                retry_delay = min(2.0, retry_delay*2)
            finally:
                try:
                    source.close()
                    if source.info:
                        self.engine.record_camera_info(self.cfg.role, source.info)
                except Exception:
                    log.exception("%s: camera close failed", self.cfg.role)
        with self._lock:
            self._state = "stopped"


class DiagnosticEngine:
    def __init__(self, cfg: AppConfig, config_path: Path, root: Path, simulated: bool,
                 launch_pid: bool = True, generate_reports: bool = True, *,
                 resolve_output_from_config=False, output_override=None):
        self.cfg, self.config_path, self.root = cfg, config_path, root
        self._resolve_output_from_config = resolve_output_from_config
        self._output_override = output_override
        self.simulated, self.launch_pid = simulated, launch_pid
        self.session = self.capture_dir = self.readable_dir = None
        self.recorder: AsyncRecorder | None = None
        self._capture_lifecycle = Lock()
        self._capture_lock = Lock()
        self._capture_started_ns = 0
        self.auto_capture = AutoCaptureTrigger()
        self._record_all = cfg.recording.start_recording
        self._recording_result = {**recording_counts(), "frame_queue": 0, "telemetry_queue": 0,
                                  "host_to_saved": percentiles(()), "drain_complete": True}
        self.approach = ApproachAngle(cfg, simulated)
        self.dark_field = DarkFieldMonitor()
        self.generate_reports = generate_reports and cfg.recording.generate_readable
        self._started = False
        self._reporter = None
        self.stop = Event()
        self.token = secrets.randbits(63)
        self.publisher = ErrorPublisher(cfg.pid.host, cfg.pid.port, self.token, cfg.pid)
        self.series = {role: DisplacementSeries() for role in ("near_field", "far_field")}
        self._aligned_reference = AlignedReference(self.series)
        self._capture_log = CaptureLogHandler(self.submit_capture_event)
        self._background_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="background-save")
        self._config_save_lock = Lock()
        self._persisted_backgrounds = {}
        self.workers = {c.role: CameraWorker(c, self) for c in cfg.cameras}
        self._pid = PIDProcess(self.publisher, config_path, root) if launch_pid else None
        self._closed = False
        self._display_ages = deque(maxlen=4096)
        self._camera_display_ages = deque(maxlen=4096)
        self._pid_latencies = deque(maxlen=4096)
        self._last_pid_sequence = -1
        self._last_pid_settings_id = 0
        self._pid_deadline_misses = 0
        self._display_deadline_misses = 0
        self._settings_lock = Lock()
        self._desired_configs = {c.role: c for c in cfg.cameras}

    @property
    def capture_active(self) -> bool:
        return self.recorder is not None

    @property
    def record_all(self) -> bool:
        recorder = self.recorder
        return recorder.recording.is_set() if recorder is not None else self._record_all

    def set_record_all(self, enabled: bool):
        with self._capture_lock:
            self._record_all = enabled
            if self.recorder is not None:
                if enabled:
                    self.recorder.recording.set()
                else:
                    self.recorder.recording.clear()

    def start_capture(self) -> Path:
        started_ns = perf_counter_ns()
        started_utc = datetime.now(timezone.utc)
        with self._capture_lifecycle:
            if self.capture_active:
                return self.capture_dir
            if not self._started or self._closed:
                raise RuntimeError("Start the diagnostics engine before capturing")
            cfg = self.current_config()
            if self._resolve_output_from_config:
                cfg = resolve_recording_path(cfg, self.config_path, self._output_override)
            compact = cfg.recording.compact_output
            session = create_session(cfg, self.root, self.simulated, compact=compact,
                                     started_ns=started_ns, started_utc=started_utc)
            capture_dir, _, readable_dir = capture_paths(session)
            recorder_type = CompactRecorder if compact else AsyncRecorder
            recorder = recorder_type(cfg, session)
            try:
                if not compact:
                    for camera in cfg.cameras:
                        if camera.background_file:
                            try:
                                self._copy_background(camera.background_file, session)
                            except OSError as exc:
                                log.warning("%s: could not archive the background: %s", camera.role, exc)
                        info = self.workers[camera.role].info
                        if info:
                            (session/f"camera_{camera.role}.json").write_text(
                                json.dumps(info, indent=2), encoding="utf-8")
                recorder.start()
                if self._pid:
                    self._pid.start_capture(session)
            except Exception:
                recorder.close()
                raise
            with self._capture_lock:
                self._capture_started_ns = started_ns
                self.session = session
                self.capture_dir = session if compact else capture_dir
                self.readable_dir = session if compact else readable_dir
                self.recorder = recorder
            logging.getLogger().addHandler(self._capture_log)
            log.info("Capture started: %s", self.capture_dir)
            return self.capture_dir

    def stop_capture(self) -> dict:
        with self._capture_lifecycle:
            with self._capture_lock:
                stopped_ns = perf_counter_ns()
                recorder = self.recorder
                if recorder is None:
                    return {**self._recording_result, "recording": self._record_all}
                self._record_all = recorder.recording.is_set()
                self.recorder = None
            logging.getLogger().removeHandler(self._capture_log)
            pid_error = None
            try:
                if self._pid:
                    self._pid.stop_capture(stopped_ns)
            except (OSError, RuntimeError) as exc:
                pid_error = exc
            finally:
                self._recording_result = recorder.close()
            if pid_error:
                self._recording_result.update(drain_complete=False, last_error=str(pid_error))
                self._recording_result["write_errors"] += 1
            if not recorder.compact:
                self._write_legacy_summary(self._summary(self._recording_result))
            log.info("Capture stopped: %s", self.capture_dir)
            if pid_error:
                raise pid_error
            return self._recording_result

    def submit_frame(self, item: DiagnosticFrame, fps: float):
        m = item.measurement
        if m is not None:
            self._aligned_reference.add(m)
            if m.role == "near_field":
                # A clipped beam can still be present even when its centroid is rejected.
                present = math.isfinite(m.flux) and m.flux > self.workers[m.role].cfg.min_flux
                self.auto_capture.observe(m.received_ns, present, fps)
            # Preview history and spectra are live independently of capture.
            self.series[m.role].add(m, fps, self.cfg.recording.fft_interval_s, lambda *_: None)
        with self._capture_lock:
            if self.recorder is not None and item.frame.received_ns >= self._capture_started_ns:
                self.recorder.submit(item, fps)

    def submit_capture_event(self, event):
        with self._capture_lock:
            if self.recorder is not None and event.host_ns >= self._capture_started_ns:
                self.recorder.submit_event(event)

    def record_camera_info(self, role, info):
        if not self.cfg.recording.compact_output:
            self.submit_capture_event(CameraInfoEvent(role, info.copy(), perf_counter_ns()))

    def _copy_background(self, configured_path, session):
        source = Path(configured_path)
        if not source.is_absolute():
            source = self.config_path.parent/source
        relative = Path("backgrounds")/source.name
        if session is not None:
            target = session/relative
            target.parent.mkdir(exist_ok=True)
            shutil.copy2(source, target)
        return relative.as_posix()

    def archive_background(self, configured_path):
        if self.cfg.recording.compact_output:
            return str(configured_path)
        with self._capture_lifecycle:
            return self._copy_background(configured_path, self.recorder.session if self.capture_active else None)

    def current_config(self):
        saved = self._persisted_backgrounds.copy()
        cameras = []
        for worker in self.workers.values():
            camera = replace(worker.cfg, reference_px=worker.processor.reference_state(worker.cfg.width, worker.cfg.height)[:2])
            pending = saved.get(camera.role)
            if pending and pending[0] == signature(camera) and camera.background_file != pending[1]:
                camera = replace(camera, background_file=pending[1], background=0)
            cameras.append(camera)
        return replace(self.cfg, recording=replace(self.cfg.recording, start_recording=self.record_all),
            cameras=tuple(cameras))

    def persist_background(self, camera, average):
        name = f"{camera.role}_{secrets.token_hex(8)}.npz"
        relative = Path("backgrounds")/name
        save_background(self.config_path.parent/relative, average, camera, simulated=self.simulated)
        cfg = replace(camera, background_file=relative.as_posix(), background=0)
        with self._config_save_lock:
            current = self.current_config()
            active = self.workers[camera.role].cfg
            if signature(active) != signature(camera):
                raise ValueError("Camera settings changed during background capture")
            current = replace(current, cameras=tuple(replace(c, background_file=cfg.background_file, background=0)
                if c.role == camera.role else c for c in current.cameras))
            save_config(current, self.config_path)
            # Another camera's save may finish before this worker consumes its
            # future. Preserve every completed reference across those saves.
            self._persisted_backgrounds[camera.role] = (signature(camera), cfg.background_file)
        try:
            archive = self.archive_background(cfg.background_file)
        except OSError as exc:
            log.warning("%s: could not archive the background: %s", camera.role, exc)
            archive = ""
        self.submit_capture_event(SettingsEvent(camera.role, 0, perf_counter_ns(), 0, True,
            {"background_file": cfg.background_file}, {"background_file": cfg.background_file},
            "Averaged dark reference saved; native raw frames remain unmodified", 0, "background"))
        return average, cfg, archive

    def set_fft_interval(self, seconds):
        with self._config_save_lock:
            current = self.current_config()
            cfg = validate(replace(current, recording=replace(current.recording, fft_interval_s=seconds)))
            save_config(cfg, self.config_path)
            self.cfg = replace(self.cfg, recording=cfg.recording)
            with self._capture_lock:
                if self.recorder is not None:
                    self.recorder.fft_interval_s = seconds
                    self.recorder.cfg = replace(self.recorder.cfg, fft_interval_s=seconds)

    def set_snapshot_interval(self, seconds):
        if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("Snapshot interval must be a finite positive number of seconds")
        with self._config_save_lock:
            current = self.current_config()
            cfg = replace(current, recording=replace(current.recording, snapshot_interval_s=float(seconds)))
            save_config(cfg, self.config_path)
            self.cfg = replace(self.cfg, recording=cfg.recording)
            with self._capture_lock:
                if self.recorder is not None:
                    self.recorder.set_snapshot_interval(seconds)

    def restart_snapshot_timer(self):
        with self._capture_lock:
            if self.recorder is not None:
                self.recorder.restart_snapshot_timer()

    def reconfigure(self, cfg):
        """Apply every setting without closing the UI, draining any active capture first."""
        validate(cfg)
        if not bandwidth_report(cfg)["within_budget"]:
            raise ValueError("Configured rates exceed the shared Ethernet payload budget")
        previous = self.current_config()
        config_path, root, simulated, launch_pid = self.config_path, self.root, self.simulated, self.launch_pid
        resolve_output, override = self._resolve_output_from_config, self._output_override
        if self.capture_active and not self.stop_capture()["drain_complete"]:
            raise RuntimeError("Previous session could not drain; close the app before changing configuration")
        if not self.close().get("workers_stopped"):
            raise RuntimeError("Camera workers did not stop; close the app before changing configuration")
        last_capture = (self.session, self.capture_dir, self.readable_dir, self._recording_result)
        try:
            save_config(cfg, config_path)
            self.__init__(cfg, config_path, root, simulated, launch_pid, resolve_output_from_config=True)
            self.session, self.capture_dir, self.readable_dir, self._recording_result = last_capture
            self.start()
        except Exception:
            self.close()
            save_config(previous, config_path)
            self.__init__(previous, config_path, root, simulated, launch_pid,
                          resolve_output_from_config=resolve_output, output_override=override)
            self.session, self.capture_dir, self.readable_dir, self._recording_result = last_capture
            self.start()
            raise

    def start(self):
        if self._pid:
            self._pid.start()
        for worker in self.workers.values():
            worker.thread.start()
        self._started = True

    def poll_control(self) -> dict:
        reply = self.publisher.poll()
        settings = self.publisher.settings_state
        if settings["status"] == "applied" and settings["request_id"] != self._last_pid_settings_id:
            pid = with_pid_settings(self.cfg.pid, settings["values"])
            if pid != self.cfg.pid:
                self.cfg = replace(self.cfg, pid=pid)
            self._last_pid_settings_id = settings["request_id"]
        reason = self.feedback_reason()
        if self.publisher.feedback_blocked:
            return {"state": "updating" if settings["status"] == "queued" else "settings failed",
                    "x": 0.0, "y": 0.0, "host_to_pid_ms": None, "reason": settings["message"]}
        if reply is None:
            return {"state": "waiting", "x": 0.0, "y": 0.0, "host_to_pid_ms": None, "reason": reason}
        age = (perf_counter_ns()-reply.finished_ns)/1e6
        state = STATES[reply.state]
        if age > self.cfg.pid.watchdog_ms:
            state = "offline"
        if reply.sequence > self._last_pid_sequence and reply.state == 1:
            elapsed = (reply.finished_ns-reply.received_ns)/1e6
            self._pid_latencies.append(elapsed)
            self._pid_deadline_misses += elapsed > self.cfg.latency_target_ms
            self._last_pid_sequence = reply.sequence
        return {"state": state, "x": reply.x if state == "active" else 0.0,
                "y": reply.y if state == "active" else 0.0,
                "host_to_pid_ms": (reply.finished_ns-reply.received_ns)/1e6,
                "pid_compute_ms": reply.compute_ms, "reply_age_ms": age,
                "reason": "Nominal PID is paused" if state == "paused" else reason}

    def feedback_reason(self):
        return self.approach.reason

    def queue_feedback_settings(self, patch: dict) -> int:
        worker = self.workers[PID_SOURCE_ROLE]
        with self._settings_lock:
            camera = with_feedback_settings(self._desired_configs[PID_SOURCE_ROLE], patch)
            if not worker.controls.read()["ready"]:
                raise ValueError("Wait for the Far Field camera to connect")
            request_id = worker.queue_settings(patch, category="feedback")
            self._desired_configs[PID_SOURCE_ROLE] = camera
            return request_id

    def queue_pid_settings(self, patch: dict, *, reset=False) -> int:
        pid = with_pid_settings(self.cfg.pid, patch)
        return self.publisher.configure_pid(pid_values(pid), reset=reset)

    def feedback_snapshot(self):
        worker = self.workers[PID_SOURCE_ROLE]
        # An immutable worker config plus its current reference is suitable for
        # profile exports and UI readback; SDK access remains on its owner worker.
        camera = worker.cfg
        x, y, _ = worker.processor.reference_state(camera.width, camera.height)
        return replace(camera, reference_px=(x, y)), self.cfg.pid

    def note_display(self, received_ns: int, camera_to_host_ms: float | None = None):
        elapsed = (perf_counter_ns()-received_ns)/1e6
        self._display_ages.append(elapsed)
        if camera_to_host_ms is not None:
            self._camera_display_ages.append(elapsed+camera_to_host_ms)
        self._display_deadline_misses += elapsed > self.cfg.latency_target_ms

    def snapshot(self) -> int:
        with self._capture_lock:
            if self.recorder is None:
                return 0
            return sum(self.recorder.capture(item) for worker in self.workers.values()
                       if (item := worker.latest.read()) is not None
                       and item.frame.received_ns >= self._capture_started_ns)

    def start_aligned_reference(self):
        self._aligned_reference.start()

    def poll_aligned_reference(self):
        remaining, averages = self._aligned_reference.poll()
        if averages is None:
            return remaining, ()

        def apply():
            return tuple(self.set_reference(role, *averages[role]) if role in averages else
                         ReferenceChange(role, False, "No valid centroids during the three-minute window")
                         for role in self.series)

        return 0, self.approach.apply_aligned_references(apply)

    def set_reference(self, role: str, x: float, y: float) -> ReferenceChange:
        """Set a manual target even when beam detection is invalid; never changes calibration."""
        worker = self.workers[role]
        item = worker.latest.read()
        if item is None:
            return ReferenceChange(role, False, "Waiting for the first frame")
        height, width = item.frame.image.shape
        if not all(math.isfinite(v) for v in (x, y)) or not (0 <= x <= width-1 and 0 <= y <= height-1):
            return ReferenceChange(role, False, f"Target must be inside 0–{width-1} X and 0–{height-1} Y")
        worker.processor.set_reference(x, y)
        return ReferenceChange(role, True, "Reference set", x, y)

    def queue_camera_settings(self, role: str, patch: dict) -> int:
        """Validate and reserve shared bandwidth on the UI thread; the worker alone calls the SDK."""
        worker = self.workers[role]
        with self._settings_lock:
            camera = with_live_settings(self._desired_configs[role], patch)
            proposed = {**self._desired_configs, role: camera}
            cfg = replace(self.cfg, cameras=tuple(proposed[c.role] for c in self.cfg.cameras))
            validate(cfg)
            if not bandwidth_report(cfg)["within_budget"]:
                raise ValueError("Requested rates exceed the shared Ethernet payload budget")
            controls = worker.controls.read()
            maximum = controls.get("delivery_budget_max_fps")
            if maximum and camera.fps > maximum and camera.fps > worker.cfg.fps:
                raise ValueError(f"This camera's paced link supports at most {maximum:.2f} fps at the current ROI (with transport headroom)")
            request_id = worker.queue_settings(patch)
            self._desired_configs[role] = camera
            return request_id

    def _settings_finished(self, role: str, cfg: CameraConfig):
        with self._settings_lock:
            self._desired_configs[role] = cfg

    def use_centroid_reference(self, role: str) -> ReferenceChange:
        item = self.workers[role].latest.read()
        if item is None:
            return ReferenceChange(role, False, "Waiting for the first frame")
        if perf_counter_ns()-item.frame.received_ns >= 1e9:
            return ReferenceChange(role, False, "Frame is stale; wait for live images")
        m = item.measurement
        if m is None:
            return ReferenceChange(role, False, "Centroid calculation is disabled for Dark Field")
        if not m.centroid_valid:
            reason = {"low_flux": "No beam detected above the intensity threshold",
                      "saturation": "Image is saturated; reduce exposure"}.get(m.reason, "No valid centroid")
            return ReferenceChange(role, False, reason)
        return self.set_reference(role, m.centroid_x, m.centroid_y)

    def center_reference(self, role: str) -> ReferenceChange:
        item = self.workers[role].latest.read()
        if item is None:
            return ReferenceChange(role, False, "Waiting for the first frame")
        height, width = item.frame.image.shape
        return self.set_reference(role, (width-1)/2, (height-1)/2)

    def set_references_detailed(self) -> tuple[ReferenceChange, ...]:
        return tuple(self.use_centroid_reference(role) for role in self.workers if role != "dark_field")

    def set_references(self) -> int:
        """Compatibility helper for scripts that only need the number of updated references."""
        return sum(change.applied for change in self.set_references_detailed())

    def stats(self, include_timing: bool = True) -> dict:
        recorder = self.recorder
        recording = recorder.stats(include_timing) if recorder else {**self._recording_result, "recording": self._record_all}
        return {"simulated": self.simulated, "cameras": {r: w.stats(include_timing) for r, w in self.workers.items()},
                "recording": recording, "control": self.poll_control(),
                "timing": {"host_to_pid": percentiles(self._pid_latencies),
                           "host_to_display_submission": percentiles(self._display_ages),
                           "camera_to_display_submission": percentiles(self._camera_display_ages),
                           "pid_deadline_misses": self._pid_deadline_misses,
                           "display_deadline_misses": self._display_deadline_misses} if include_timing else {},
                "udp_send_drops": self.publisher.send_drops,
                "udp_control_replies": self.publisher.received_count,
                "pid_process_exit_code": self._pid.poll() if self._pid else None}

    def _summary(self, recording) -> dict:
        summary = self.stats()
        summary["recording"] = recording
        summary["workers_stopped"] = all(not w.thread.is_alive() for w in self.workers.values())
        summary["final_configuration"] = self.current_config().to_dict()
        summary["capture_directory"] = str(self.capture_dir) if self.capture_dir is not None else None
        return summary

    def _write_legacy_summary(self, summary):
        recording = summary["recording"]
        path = str(self.readable_dir/"START_HERE.html")
        state = "ready" if recording["drain_complete"] else "error"
        summary["readable_report"] = {"state": "live files complete" if state == "ready" else "writer did not drain",
                                      "path": path}
        (self.session/"readable_report_status.json").write_text(json.dumps({"state": state,
            "mode": "written live", "saved_frames": recording["frames_saved"],
            "png_frames": recording["png_frames_saved"], "path": path}, indent=2), encoding="utf-8")
        (self.session/"summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    def close(self) -> dict:
        if self._closed:
            return {}
        self._closed = True
        self.stop.set()
        try:
            for worker in self.workers.values():
                if worker.thread.ident is not None:
                    worker.thread.join(timeout=max(3.0, worker.cfg.grab_timeout_ms/1000+1))
            self._background_pool.shutdown(wait=True)
            recorder = self.recorder
            try:
                recording = self.stop_capture()
            finally:
                if self._pid:
                    self._pid.close()
            summary = self._summary(recording)
            if recorder is not None and not recorder.compact:
                self._write_legacy_summary(summary)
            return summary
        finally:
            self.publisher.close()
            self._capture_log.close()

    def wait_for_readable_report(self, timeout=None):
        """Optional batch/validation wait; the interactive GUI never waits for PNG conversion."""
        return self._reporter.wait(timeout=timeout) if self._reporter is not None else None
