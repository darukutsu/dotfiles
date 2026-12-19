#!/usr/bin/env python3
"""Transparent debug proxy for the DeskDive brain endpoint.

Sits between deskdive and the real OpenAI-compatible endpoint (hento.org),
forwarding everything unchanged while printing the brain's reasoning, text
replies, and tool calls to the terminal. This recovers the "verbose" view
that deskdive's --text-only mode never shows (its text output only streams
in voice/dialogue mode, which the bridge disables).

Usage (spawned automatically by realtime_bridge.py with --debug):
    python3 brain_debug_proxy.py [--port 8791] [--target https://ai.hento.org/v1]

The bridge points deskdive at http://127.0.0.1:<port>/v1 via a temporary
config copy; the user's real config.toml is never modified.
"""

import argparse
import json
import os
import sys
import urllib.request
import urllib.error

PORT_DEFAULT = 8791
TARGET_DEFAULT = "https://ai.hento.org/v1"


def log(prefix: str, msg: str) -> None:
    print(f"[brain {prefix}] {msg}", flush=True)


def handle_chat(
    completions_path: str, body: bytes, target: str, api_key: str, wfile
) -> None:
    """Forward a chat/completions request; stream SSE back while logging."""
    url = f"{target}{completions_path}"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            # Cloudflare rejects the default urllib UA; curl-like UA passes.
            "User-Agent": "curl/8.5.0",
        },
        method="POST",
    )

    try:
        parsed = json.loads(body)
    except Exception:
        parsed = {}

    model = parsed.get("model", "?")
    msgs = parsed.get("messages", [])
    last_user = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
    if last_user:
        content = last_user.get("content", "")
        if isinstance(content, list):
            # multimodal: summarize text parts, note images
            texts = [p.get("text", "") for p in content if p.get("type") == "text"]
            n_img = sum(1 for p in content if p.get("type") == "image_url")
            desc = " ".join(texts)[:200]
            if n_img:
                desc += f" [+{n_img} image(s)]"
            log("in", f"{model}: {desc}")
        else:
            log("in", f"{model}: {str(content)[:200]}")
    else:
        log("in", f"{model}: ({len(msgs)} messages, no user turn)")

    try:
        resp = urllib.request.urlopen(req, timeout=300)
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", "replace")[:500]
        log("err", f"HTTP {e.code}: {err_body}")
        # pass the error through so deskdive sees it
        try:
            wfile.write(
                json.dumps({"error": {"message": err_body, "code": e.code}}).encode()
            )
            wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        return
    except Exception as e:
        log("err", f"{type(e).__name__}: {e}")
        try:
            wfile.write(json.dumps({"error": {"message": str(e)}}).encode())
            wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        return

    # Stream SSE chunks, logging reasoning/text/tool-call deltas
    reasoning_buf = []
    text_buf = []
    tool_buf = {}  # index -> {name, args}
    saw_sse = False
    non_sse = bytearray()
    client_gone = False

    for raw_line in resp:
        # Forward unchanged to the client. If deskdive disconnects mid-stream
        # (e.g. the session was terminated), stop forwarding but keep draining
        # and logging — the reasoning/tool calls are still useful to watch.
        if not client_gone:
            try:
                wfile.write(raw_line)
                wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                client_gone = True

        line = raw_line.decode("utf-8", "replace")
        if not line.startswith("data:"):
            # Non-SSE response (single JSON blob): buffer for summary logging
            non_sse.extend(raw_line)
            continue
        saw_sse = True
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            chunk = json.loads(payload)
        except Exception:
            continue
        for choice in chunk.get("choices", []):
            delta = choice.get("delta") or {}
            if rc := delta.get("reasoning_content"):
                reasoning_buf.append(rc)
            if t := delta.get("content"):
                text_buf.append(t)
            for tc in delta.get("tool_calls", []):
                idx = tc.get("index", 0)
                entry = tool_buf.setdefault(idx, {"name": "", "args": ""})
                fn = tc.get("function", {})
                entry["name"] += fn.get("name", "")
                entry["args"] += fn.get("arguments", "")

    # Non-streaming fallback: parse the whole JSON response
    if not saw_sse and non_sse:
        try:
            full = json.loads(bytes(non_sse))
            for choice in full.get("choices", []):
                msg = choice.get("message", {})
                if rc := msg.get("reasoning_content"):
                    reasoning_buf.append(rc)
                if t := msg.get("content"):
                    text_buf.append(t)
                for tc in msg.get("tool_calls", []):
                    fn = tc.get("function", {})
                    tool_buf[len(tool_buf)] = {
                        "name": fn.get("name", ""),
                        "args": fn.get("arguments", ""),
                    }
        except Exception:
            pass

    # summarize on completion
    if reasoning_buf:
        r = "".join(reasoning_buf)
        log("think", f"{r[:600]}{'…' if len(r) > 600 else ''}")
    if text_buf:
        t = "".join(text_buf)
        log("say", f"{t[:600]}{'…' if len(t) > 600 else ''}")
    for idx in sorted(tool_buf):
        entry = tool_buf[idx]
        log("call", f"{entry['name']}({entry['args'][:300]})")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=PORT_DEFAULT)
    ap.add_argument("--target", default=TARGET_DEFAULT)
    args = ap.parse_args()

    api_key = os.environ.get("HENTO_AI_API_KEY", "")
    if not api_key:
        print("[brain proxy] HENTO_AI_API_KEY not set", file=sys.stderr)
        return 1

    # threaded server: deskdive may issue concurrent requests
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):  # silence default access log
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            # strip /v1 prefix if present; target already includes /v1
            path = self.path
            if path.startswith("/v1"):
                path = path[3:]
            if "chat/completions" in path:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                handle_chat(path, body, args.target, api_key, self.wfile)
            else:
                # forward other endpoints (models, embeddings) blindly
                log("fwd", f"{self.path} (not logged)")
                try:
                    url = f"{args.target}{path}"
                    req = urllib.request.Request(
                        url,
                        data=body,
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                            "User-Agent": "curl/8.5.0",
                        },
                        method="POST",
                    )
                    resp = urllib.request.urlopen(req, timeout=120)
                    data = resp.read()
                    self.send_response(resp.status)
                    self.send_header(
                        "Content-Type",
                        resp.headers.get("Content-Type", "application/json"),
                    )
                    self.end_headers()
                    self.wfile.write(data)
                except Exception as e:
                    self.send_response(502)
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": str(e)}).encode())

        def do_GET(self):
            # /v1/models etc — forward
            try:
                url = f"{args.target}{self.path}"
                req = urllib.request.Request(
                    url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "User-Agent": "curl/8.5.0",
                    },
                )
                resp = urllib.request.urlopen(req, timeout=30)
                data = resp.read()
                self.send_response(resp.status)
                self.send_header(
                    "Content-Type", resp.headers.get("Content-Type", "application/json")
                )
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self.send_response(502)
                self.end_headers()
                self.wfile.write(json.dumps({"error": str(e)}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(
        f"[brain proxy] listening on 127.0.0.1:{args.port} -> {args.target}", flush=True
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
