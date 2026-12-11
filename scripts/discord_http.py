"""Bounded HTTP receiver for Discord-signed interactions."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import threading

from discord_interactions import InvalidInteraction

LOG = logging.getLogger('gnuvil.discord')


class InteractionServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, verifier, client):
        self.verifier, self.client = verifier, client
        self.requests_limit = threading.BoundedSemaphore(16)
        self.work_limit = threading.BoundedSemaphore(8)
        super().__init__(address, Handler)

    def handle_error(self, request, address):
        LOG.warning('Interaction request failed')

    def process_request(self, request, address):
        if not self.requests_limit.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.requests_limit.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.requests_limit.release()

    def finish_interaction(self, interaction):
        try:
            message = self.verifier.process(interaction)
            self.client.edit_interaction(self.verifier.application_id, interaction['token'], embeds=message['embeds'])
        except Exception as exc:
            LOG.warning('Interaction response failed: %s', type(exc).__name__)
        finally:
            self.work_limit.release()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(2)

    def log_message(self, format, *args):
        pass  # Do not log interaction tokens or headers.

    def reply(self, status, data=None):
        encoded = json.dumps(data, ensure_ascii=False).encode() if data is not None else b''
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(encoded)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(encoded)

    def do_POST(self):
        if self.path != '/discord/interactions':
            self.reply(404)
            return
        try:
            lengths = self.headers.get_all('Content-Length', [])
            sigs = self.headers.get_all('X-Signature-Ed25519', [])
            stamps = self.headers.get_all('X-Signature-Timestamp', [])
            if (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit()
                    or int(lengths[0]) > 65536 or len(sigs) != 1 or len(stamps) != 1
                    or self.headers.get('Transfer-Encoding') is not None):
                raise InvalidInteraction()
            body = self.rfile.read(int(lengths[0]))
            if len(body) != int(lengths[0]):
                raise InvalidInteraction()
            interaction = self.server.verifier.verify(body, sigs[0], stamps[0])
        except (InvalidInteraction, OSError, ValueError):
            self.reply(401)
            return
        if interaction['type'] == 'ping':
            self.reply(200, {'type': 1})
            return
        if not self.server.work_limit.acquire(blocking=False):
            self.reply(503)
            return
        try:
            self.reply(200, {'type': 5, 'data': {'flags': 64}})
        except OSError:
            self.server.work_limit.release()
            return
        thread = threading.Thread(target=self.server.finish_interaction, args=(interaction,), daemon=True)
        try:
            thread.start()
        except Exception:
            self.server.work_limit.release()
            LOG.error('Could not start interaction worker')
