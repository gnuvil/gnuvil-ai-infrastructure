"""Admission gate and private lifecycle listener for a member GPU application.

Copy this standard-library module into the application image. Protect every
entry point that accepts GPU work with WorkGate.work().
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

LIFECYCLE_PORT = 9009


class WorkClosed(RuntimeError):
    """The application is still loading or the lease is draining."""


class WorkGate:
    def __init__(self):
        self._lock = threading.Lock()
        self._ready = False
        self._drained = False
        self._active = 0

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
        try:
            yield
        finally:
            with self._lock:
                self._active -= 1

    def state(self, *, drain=False):
        with self._lock:
            if drain:
                self._drained = True
            return {"ready": self._ready, "busy": self._active > 0, "drained": self._drained}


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
        if self.path != "/drain":
            self.reply(404, {})
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                    or not lengths[0].isascii() or not lengths[0].isdigit()
                    or len(lengths[0]) > 3 or not 1 <= int(lengths[0]) <= 128):
                raise ValueError("invalid request length")
            value = json.loads(self.rfile.read(int(lengths[0])))
            if not isinstance(value, dict) or set(value) != {"hold"} or value["hold"] is not True:
                raise ValueError("invalid drain request")
        except (OSError, ValueError):
            self.reply(400, {})
            return
        self.reply(200, self.server.gate.state(drain=True))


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
