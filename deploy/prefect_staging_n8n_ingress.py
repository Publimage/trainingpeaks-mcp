"""Mutual-TLS readback ingress for the existing n8n staging container."""

import asyncio
import json
import os
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from prefect_staging_receipt import verify


class ReadbackHandler(BaseHTTPRequestHandler):
    def log_message(self, _format, *args):
        return

    def do_GET(self):
        if self.path != "/read_status":
            self.send_error(404)
            return
        try:
            body = json.dumps(asyncio.run(verify())).encode("utf-8")
        except Exception:
            self.send_error(502, "Receipt unavailable")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def start():
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(credentials / "n8n-readback.crt", credentials / "n8n-readback.key")
    context.load_verify_locations(cafile=credentials / "n8n-readback-client-ca.crt")
    context.verify_mode = ssl.CERT_REQUIRED
    server = ThreadingHTTPServer((os.environ["IRONMAN_N8N_READBACK_BIND"], 8746), ReadbackHandler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    Thread(target=server.serve_forever, daemon=True).start()
    return server
