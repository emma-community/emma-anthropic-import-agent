"""Fake Anthropic Admin API over HTTPS for the image test.

Answers GET with the body in /app/responses.json for the path. A request without the expected x-api-key gets 401;
FAKE_STATUS makes every answer that status.
"""

import json
import os
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

RESPONSES = json.load(open("/app/responses.json"))  # noqa: SIM115
EXPECTED_KEY = os.environ["EXPECTED_KEY"]
FORCED_STATUS = int(os.environ.get("FAKE_STATUS", "0"))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        print(f"GET {path}", flush=True)
        status, body = 200, RESPONSES.get(path)
        if FORCED_STATUS:
            status, body = FORCED_STATUS, {"type": "error", "error": {"type": "forced", "message": "forced"}}
        elif self.headers.get("x-api-key") != EXPECTED_KEY:
            status, body = (
                401,
                {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}},
            )
        elif body is None:
            status, body = 404, {"type": "error", "error": {"type": "not_found_error", "message": "not found"}}
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.minimum_version = ssl.TLSVersion.TLSv1_2
context.load_cert_chain("/certs/server.crt", "/certs/server.key")
server = ThreadingHTTPServer(("0.0.0.0", 443), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
print("listening", flush=True)
server.serve_forever()
