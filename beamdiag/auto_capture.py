"""Track continuous near-field beam observations independently of the GUI refresh rate."""
from threading import Lock


class AutoCaptureTrigger:
    def __init__(self):
        self._lock = Lock()
        self._armed_ns = None
        self._last_ns = None
        self._since_ns = None
        self._present = False
        self._max_gap_ns = 0

    def arm(self, armed_ns):
        """Pass None to disarm. Start each new observation window at the next frame."""
        with self._lock:
            self._armed_ns = armed_ns
            self._last_ns = None
            self._since_ns = None

    def camera_interrupted(self):
        with self._lock:
            self._last_ns = None

    def observe(self, timestamp_ns, present, fps):
        with self._lock:
            if self._armed_ns is None or timestamp_ns < self._armed_ns:
                return
            max_gap_ns = max(1e9, 3e9/fps)
            if (self._last_ns is None or timestamp_ns-self._last_ns > self._max_gap_ns
                    or present != self._present):
                self._since_ns = timestamp_ns
            self._last_ns = timestamp_ns
            self._present = present
            self._max_gap_ns = max_gap_ns

    def evaluate(self, now_ns, capturing):
        """Return (desired capture state or None, status text). Only fresh frames count."""
        with self._lock:
            if self._armed_ns is None:
                return None, ""
            if self._last_ns is None or now_ns-self._last_ns > self._max_gap_ns:
                return None, "Waiting for Near Field frames"
            if self._present == capturing:
                return None, "Near Field beam present" if capturing else "Waiting for Near Field beam"
            elapsed = (self._last_ns-self._since_ns)/1e9
            duration = 180 if capturing else 60
            if elapsed >= duration:
                return not capturing, "Near Field beam absent" if capturing else "Near Field beam present"
            state = "absent" if capturing else "present"
            return None, f"Near Field beam {state} · {int(elapsed)}/{duration} s"
