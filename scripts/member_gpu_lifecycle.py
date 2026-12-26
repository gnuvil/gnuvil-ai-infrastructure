"""Admission gate and private lifecycle listener for a member GPU application.

Copy this standard-library module into the application image. Protect every
entry point that accepts GPU work with WorkGate.work().
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

LIFECYCLE_PORT = 9009


class WorkClosed(RuntimeError):
    """The application is still loading or the lease is draining."""


class WorkGate:
    def __init__(self):
        self._lock = threading.Lock()
        self._ready = False
        self._drained = False
        self._active = 0
        self._work_count = 0
        self._last_work_end = None

    def mark_ready(self):
        """Call when the application can serve requests and accept GPU work."""
        with self._lock:
            self._ready = True

    @contextmanager
    def work(self):
        """Reserve admission before queueing work; hold until it really ends."""
        with self._lock:
            if not self._ready or self._drained:
                raise WorkClosed("GPU work is unavailable")
            self._active += 1
            self._work_count += 1
            self._last_work_end = None
        try:
            yield
        finally:
            with self._lock:
                self._active -= 1
                if self._active == 0:
                    self._last_work_end = time.monotonic()

    def state(self, *, drain=False, hold=True, resume=False):
        with self._lock:
            busy = self._active > 0
            if resume:
                self._drained = False
            elif drain and (hold or (self._ready and not busy)):
                self._drained = True
            work_idle = None
            if self._work_count > 0:
                work_idle = 0 if busy else (int(time.monotonic() - self._last_work_end)
                                            if self._last_work_end is not None else 0)
            return {"ready": self._ready, "busy": busy, "drained": self._drained,
                    "activity": {"active_users": [], "work_count": self._work_count,
                                 "work_idle_seconds": work_idle}}


class LifecycleServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, address, gate):
        self.gate = gate
        self.clients = threading.BoundedSemaphore(8)
        super().__init__(address, Handler)

    def process_request(self, request, address):
        if not self.clients.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.clients.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.clients.release()

    def handle_error(self, request, address):
        pass


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(1)

    def log_message(self, *args):
        pass

    def reply(self, status, value):
        body = json.dumps(value).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/state":
            self.reply(200, self.server.gate.state())
        else:
            self.reply(404, {})

    def do_POST(self):
        if self.path not in {"/drain", "/resume"}:
            self.reply(404, {})
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1
                    or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit()
                                     or len(lengths[0]) > 3 or int(lengths[0]) > 128))):
                raise ValueError("invalid request length")
            length = int(lengths[0]) if lengths else 0
            raw = self.rfile.read(length) if length else b"{}"
            value = json.loads(raw) if raw else {}
            if not isinstance(value, dict):
                raise ValueError("invalid control request")
            if self.path == "/resume":
                if value:
                    raise ValueError("invalid resume request")
                self.reply(200, self.server.gate.state(resume=True))
                return
            if set(value) - {"hold"} or ("hold" in value and type(value["hold"]) is not bool):
                raise ValueError("invalid drain request")
        except (OSError, ValueError):
            self.reply(400, {})
            return
        self.reply(200, self.server.gate.state(drain=True, hold=value.get("hold", False)))


@contextmanager
def lifecycle_listener(gate, *, address="0.0.0.0", port=LIFECYCLE_PORT):
    """Serve the controller protocol on the container's private network."""
    with LifecycleServer((address, port), gate) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True, name="member-gpu-lifecycle")
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()
