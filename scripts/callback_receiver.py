#!/usr/bin/env python3
"""Receives callbacks on port 9100, prints each one, and saves the last one.

The saved file is client/.callback.json. verify_signature.py reads it.
"""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PORT = 9100
SAVED = Path(__file__).resolve().parent.parent / "client" / ".callback.json"
SIGNED_HEADERS = ("webhook-id", "webhook-timestamp", "webhook-signature")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", 0))
        body = self.rfile.read(length).decode()
        headers = {name: self.headers.get(name, "") for name in SIGNED_HEADERS}
        SAVED.write_text(json.dumps({"headers": headers, "body": body}, indent=2))
        print(f"Callback received for request {headers['webhook-id']}", flush=True)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        """Keeps the output to one line per callback."""


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
