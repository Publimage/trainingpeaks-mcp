"""Mutual-TLS readback ingress for the existing n8n staging container."""

import asyncio
import json
import os
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from socketserver import TCPServer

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


class ReadbackServer(ThreadingHTTPServer):
    def __init__(self, address, context):
        self.context = context
        super().__init__(address, ReadbackHandler)

    def server_bind(self):
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def get_request(self):
        connection, address = super().get_request()
        try:
            connection.settimeout(4)
            return self.context.wrap_socket(connection, server_side=True), address
        except OSError:
            connection.close()
            raise


def start():
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(credentials / "n8n-readback.crt", credentials / "n8n-readback.key")
    context.load_verify_locations(cafile=credentials / "n8n-readback-client-ca.crt")
    context.verify_mode = ssl.CERT_REQUIRED
    server = ReadbackServer((os.environ["IRONMAN_N8N_READBACK_BIND"], 8747), context)
    Thread(target=server.serve_forever, daemon=True).start()
    return server
