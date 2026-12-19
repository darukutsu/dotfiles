#!/usr/bin/env python3
"""Deskdive transcription display proxy.

Sits between DeskDive and https://ai.hento.org, prints every transcription
result to the terminal in real time, and forwards everything unchanged.

Uses curl as the HTTP backend because hento's Cloudflare WAF rejects
Python's urllib TLS fingerprint (error 1010) while accepting curl.

Usage:
    python3 deskdive_transcript_proxy.py
Then point DeskDive at: endpoint = "http://127.0.0.1:8321/v1"
"""

import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = "http://server.lan:8787"
PORT = 8321
SKIP_HEADERS = {
    "host",
    "connection",
    "accept-encoding",
    "content-length",
    "transfer-encoding",
}


def _force_non_stream(body: bytes) -> bytes:
    """Rewrite the multipart stream field value to 'false', keeping byte length
    identical so Content-Length stays valid."""
    idx = body.find(b'name="stream"')
    if idx < 0:
        return body
    # Skip past the header/body separator: two consecutive CRLFs.
    sep = body.find(b"\r\n\r\n", idx)
    if sep < 0:
        return body
    value_start = sep + 4
    value_end = body.find(b"\r\n", value_start)
    if value_end < 0:
        value_end = len(body)
    value = body[value_start:value_end]
    if value.strip().lower() in (b"true", b"1", b"yes"):
        replacement = b"false" + b" " * max(0, len(value) - 5)
        body = body[:value_start] + replacement + body[value_end:]
    return body


def display_transcript(data: bytes) -> None:
    """Print transcription results (JSON or SSE) from an upstream response."""
    text = data.decode("utf-8", "replace")
    for line in text.splitlines():
        payload = line[5:].strip() if line.startswith("data: ") else line
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        t = obj.get("text")
        if t:
            stamp = time.strftime("%H:%M:%S")
            print(f"\r\033[K[{stamp}] 🎤 You said: {t}", flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # silence default access log
        pass

    def _proxy(self):
        if self.path == "/healthz":
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        print(
            f"\r\033[K[proxy] <- {self.command} {self.path} ({len(body)} bytes)",
            flush=True,
        )

        # Some STT backends (e.g. server.lan moonshine) do not implement
        # streaming transcription: they answer stream=true with an in-band
        # RPC error that never triggers DeskDive's non-streaming fallback.
        # Force the multipart stream field to false so upstream always gets
        # a non-streaming request.
        if self.path.endswith("/transcriptions") and b'name="stream"' in body:
            body = _force_non_stream(body)

        # Build a curl command that forwards the request verbatim.
        cmd = [
            "curl",
            "-sS",
            "--max-time",
            "120",
            "-o",
            "-",  # body to stdout
            "-w",
            "\n%{http_code}\n%{content_type}",  # status + type trailer
            "-X",
            self.command,
            UPSTREAM + self.path,
        ]
        has_auth = False
        for key, value in self.headers.items():
            if key.lower() in SKIP_HEADERS:
                continue
            if key.lower() == "authorization":
                has_auth = True
            cmd += ["-H", f"{key}: {value}"]
        if not has_auth:
            print(
                "\r\033[K[proxy] WARNING: request arrived WITHOUT Authorization header",
                flush=True,
            )
        cmd += ["-H", "Accept-Encoding: identity"]

        # Pass the request body via stdin (-d @-) to avoid argv length limits.
        cmd += ["--data-binary", "@-"]
        try:
            proc = subprocess.run(cmd, input=body, capture_output=True, timeout=130)
        except Exception as exc:
            self._fail(f"proxy error: {exc}")
            return

        out = proc.stdout
        # Split off the trailer we appended: last two lines are status and content-type.
        lines = out.rsplit(b"\n", 2)
        if len(lines) == 3 and lines[1].isdigit():
            data, status_line, ctype = (
                lines[0],
                lines[1].decode(),
                lines[2].decode() or "application/json",
            )
        else:
            data, status_line, ctype = out, "502", "application/json"
        status = int(status_line) if status_line.isdigit() else 502

        if status == 200 and (
            "/audio/transcriptions" in self.path or "/audio/translations" in self.path
        ):
            display_transcript(data)
        elif status >= 400:
            detail = data.decode("utf-8", "replace")[:300]
            print(f"\r\033[K[proxy] upstream {status}: {detail}", flush=True)

        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _fail(self, message: str) -> None:
        msg = json.dumps({"error": {"message": message}}).encode()
        self.send_response(502)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(msg)))
        self.end_headers()
        self.wfile.write(msg)
        print(f"\r\033[K[proxy] {message}", flush=True)

    do_GET = do_POST = do_PUT = _proxy


if __name__ == "__main__":
    print(f"Transcription display proxy on http://127.0.0.1:{PORT} -> {UPSTREAM}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
