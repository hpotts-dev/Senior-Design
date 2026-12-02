"""Control the app-managed PID process and its optional capture log."""
from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Thread
from time import perf_counter, perf_counter_ns


class PIDProcess:
    def __init__(self, publisher, config_path: Path, root: Path):
        self.publisher = publisher
        self.config_path = config_path
        self.root = root
        self.process = None
        self._replies = Queue()
        self._request_id = 0
        self._errors = deque(maxlen=10)
        self._stdout_thread = self._stderr_thread = None

    def start(self):
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-X", "utf8", str(self.root/"pid_controller.py"),
                 "--config", str(self.config_path), "--managed", "--token", str(self.publisher.token),
                 "--parent-pid", str(os.getpid())],
                cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._stdout_thread = Thread(target=self._read_replies, name="pid-stdout", daemon=True)
            self._stdout_thread.start()
            self._stderr_thread = Thread(target=self._read_errors, name="pid-stderr", daemon=True)
            self._stderr_thread.start()
            self._request("ready", timeout=10)
        except Exception:
            self.close()
            raise

    def _read_replies(self):
        with self.process.stdout as stream:
            for line in stream:
                try:
                    self._replies.put(json.loads(line))
                except ValueError:
                    continue
        self._replies.put(None)

    def _read_errors(self):
        with self.process.stderr as stream:
            for line in stream:
                self._errors.append(line.strip())

    def _send_request(self, action, **values):
        self._request_id += 1
        request_id = self._request_id
        request = {"action": action, "request_id": request_id, **values}
        try:
            self.process.stdin.write(json.dumps(request)+"\n")
            self.process.stdin.flush()
        except OSError as exc:
            raise self._process_error() from exc
        return request_id

    def _request(self, action, *, timeout=7, **values):
        request_id = self._send_request(action, **values)
        deadline = perf_counter()+timeout
        while (remaining := deadline-perf_counter()) > 0:
            try:
                ack = self._replies.get(timeout=remaining)
            except Empty:
                break
            if ack is None:
                raise self._process_error()
            if ack["request_id"] != request_id:
                continue
            if not ack["success"]:
                raise RuntimeError(f"PID capture {action} failed: {ack['message']}")
            return
        raise TimeoutError(f"PID did not acknowledge {action} within {timeout} seconds")

    def _process_error(self):
        self._stderr_thread.join(timeout=.2)
        details = self._errors[-1] if self._errors else f"Exit code {self.poll()}."
        return RuntimeError(f"PID process exited. {details}")

    def start_capture(self, session: Path):
        try:
            self._request("start", session=str(session.resolve()))
        except TimeoutError:
            # The writer might have opened before its acknowledgment stalled.
            # Commands are processed in order, so a stop also covers a late start.
            try:
                self._send_request("stop", cutoff_ns=perf_counter_ns())
            except RuntimeError:
                pass
            raise

    def stop_capture(self, stopped_host_ns=None):
        cutoff_ns = perf_counter_ns() if stopped_host_ns is None else stopped_host_ns
        self._request("stop", cutoff_ns=cutoff_ns)

    def poll(self):
        return self.process.poll() if self.process else None

    def close(self):
        if self.process is None:
            return
        try:
            self.process.stdin.close()  # EOF requests clean shutdown and drains the active log.
        except OSError:
            pass
        try:
            self.process.wait(timeout=7)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        if self._stdout_thread:
            self._stdout_thread.join(timeout=.2)
        if self._stderr_thread:
            self._stderr_thread.join(timeout=.2)
