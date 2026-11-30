"""Shared Qwen3-TTS worker: one copy of the GPU model for the GUI, the CLI and the MCP server.

reference.py starts it on demand. It listens on 127.0.0.1 only, synthesises one request at a time,
and exits after PRON_TTS_IDLE seconds without work so the VRAM is given back.
"""

import io
import json
import os
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import soundfile as sf

import reference

IDLE = float(os.environ.get("PRON_TTS_IDLE", "600"))
last = time.monotonic()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        global last
        # JSON only: a cross-site form post cannot set this type without a CORS preflight, which we never answer
        if self.headers.get("content-type", "").split(";")[0] != "application/json":
            return self._send(415, b'{"error": "application/json only"}', "application/json")
        try:
            text = str(json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))["text"])
            x, sr = reference._synth_local("qwen3", text)
            buf = io.BytesIO()
            sf.write(buf, x, sr, format="WAV")
            self._send(200, buf.getvalue(), "audio/wav")
        except Exception as e:
            self._send(500, json.dumps({"error": f"{type(e).__name__}: {e}"}).encode(), "application/json")
        last = time.monotonic()

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    srv = HTTPServer(("127.0.0.1", reference.TTS_PORT), Handler)  # a second copy fails here: the port is the lock
    srv.timeout = 30
    while time.monotonic() - last < IDLE:
        srv.handle_request()


if __name__ == "__main__":
    main()
