#!/usr/bin/env python3
"""DeskDive live voice bridge — real-time parakeet transcription over LocalAI.

Listens on the microphone, streams 16 kHz PCM to the LocalAI realtime
endpoint (server.lan:8787, voice-stt-pipeline = silero VAD + parakeet-cpp
streaming RNNT with semantic end-of-utterance detection), and prints each
partial delta to the terminal as the user speaks (first delta lands <1 s
after speech onset). Committed turns are forwarded to a running deskdive
instance over stdin as plain command lines, so the brain acts on the
transcript.

Run this instead of deskdive directly:

    python3 ~/.config/deskdive/realtime_bridge.py

It starts `deskdive --config ~/.config/deskdive/config.toml run --text-only`
itself; the speech route must be "disabled" in the config (deskdive never
touches the mic, this bridge owns it). It captures from the SYSTEM DEFAULT
source (what the desktop has selected — on this machine the K66's processed
mic via PipeWire). The K66's physical mute button cuts the signal before the
ADC, so it silences this stream too. Set DESKDIVE_MIC to override the source.

Key comes from HENTO_AI_API_KEY (environment, never on disk).
"""

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import time

import websockets

URL = os.environ.get("DESKDIVE_STT_URL", "ws://server.lan:8787/v1/realtime")
MODEL = os.environ.get("DESKDIVE_STT_MODEL", "voice-stt-pipeline")
TRANSCRIBE_MODEL = os.environ.get(
    "DESKDIVE_STT_TRANSCRIBE_MODEL", "parakeet-cpp-tdt-0.6b-v3"
)
KEY = os.environ.get("HENTO_AI_API_KEY", "")
RATE = 16000
CHUNK_MS = 200  # PCM append granularity
CHUNK_BYTES = RATE * 2 * CHUNK_MS // 1000  # 6400 bytes per 200 ms chunk

CONFIG = os.path.expanduser("~/.config/deskdive/config.toml")
DEBUG_PROXY = os.path.expanduser("~/.config/deskdive/brain_debug_proxy.py")
DEBUG_PORT = int(os.environ.get("DESKDIVE_DEBUG_PORT", "8791"))
# Temporary config used with --debug (points the brain at the local proxy).
DEBUG_CONFIG = "/tmp/deskdive-debug-config.toml"


def log(msg: str) -> None:
    print(f"[bridge] {msg}", flush=True)


def write_debug_config() -> str:
    """Copy config.toml, rewriting the brain profile's endpoint to the proxy.

    The user's real config is never modified. Returns the temp config path.
    """
    with open(CONFIG) as f:
        text = f.read()
    # Point every https://ai.hento.org/v1 endpoint at the local proxy.
    text = text.replace("https://ai.hento.org/v1", f"http://127.0.0.1:{DEBUG_PORT}/v1")
    with open(DEBUG_CONFIG, "w") as f:
        f.write(text)
    return DEBUG_CONFIG


def default_source() -> str:
    """The system's default capture source (PulseAudio/PipeWire name)."""
    try:
        out = subprocess.run(
            ["pactl", "get-default-source"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        name = out.stdout.strip()
        return name if out.returncode == 0 and name else ""
    except Exception:
        return ""


# ---------------------------------------------------------------- mic capture
# Capture from the SYSTEM DEFAULT source (whatever the desktop has selected —
# on this machine the K66's processed mic, exposed by PipeWire as an
# IEC958 source). The physical mic mute button cuts the signal electrically
# before the ADC, so it silences this stream too — no software mute needed.
# ffmpeg does the 48k->16k downmix; arecord cannot open 16 kHz mono here.
# Yields 200 ms chunks of 16-bit LE mono PCM at 16 kHz.


async def mic_chunks(source: str):
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "pulse",
        "-i",
        source,
        "-ar",
        str(RATE),
        "-ac",
        "1",
        "-f",
        "s16le",
        "-",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    buf = bytearray()
    try:
        while True:
            data = await proc.stdout.read(CHUNK_BYTES)
            if not data:
                # ffmpeg exited early: usually the device was busy or gone.
                code = await proc.wait()
                if code not in (0, None) and not buf:
                    raise RuntimeError(f"ffmpeg exited with code {code}")
                break
            buf.extend(data)
            while len(buf) >= CHUNK_BYTES:
                chunk = bytes(buf[:CHUNK_BYTES])
                del buf[:CHUNK_BYTES]
                yield chunk
    finally:
        if proc.returncode is None:
            proc.kill()


# ------------------------------------------------------------- deskdive link


class DeskDiveLink:
    """Keeps a deskdive instance alive; feeds committed transcripts to stdin.

    deskdive exits when the brain calls the `stop` tool or the user double-Esc
    presses; without a restart the voice loop would go dead after the first
    such event. This link restarts it on demand (and transparently resends the
    utterance that arrived while it was down).
    """

    def __init__(self, config_path: str):
        self.config_path = config_path
        self.proc: asyncio.subprocess.Process | None = None
        self._restarting = False

    async def start(self) -> None:
        deskdive = shutil.which("deskdive")
        if not deskdive:
            return
        self.proc = await asyncio.create_subprocess_exec(
            deskdive,
            "--config",
            self.config_path,
            "run",
            "--text-only",
            stdin=asyncio.subprocess.PIPE,
            stdout=None,
            stderr=None,
        )
        log("deskdive started (text-only)")

    async def restart(self) -> None:
        if self._restarting:
            return
        self._restarting = True
        try:
            if self.proc and self.proc.returncode is None:
                self.proc.kill()
            log("deskdive exited — restarting")
            await self.start()
        finally:
            self._restarting = False

    async def send(self, text: str) -> None:
        if self.proc is None or self.proc.returncode is not None:
            # deskdive is down (stop tool, quit, crash): bring it back and
            # deliver the utterance that arrived while it was dead.
            await self.restart()
            if self.proc is None:
                return
        try:
            # Prefix with /resume: a no-op while the session is running
            # (owner.rs resume() only acts on Paused/Terminated/Editing), but
            # it clears a pause caused by a malformed brain response or a
            # stopped task, so voice never needs the keyboard. Each stdin line
            # is a separate command; /resume must be on its own line.
            self.proc.stdin.write(f"/resume\n{text}\n".encode())
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            log("deskdive stdin closed while sending; will restart next turn")


# ------------------------------------------------------------------ main loop


async def run_bridge(debug: bool = False) -> int:
    if not KEY:
        log("HENTO_AI_API_KEY not set — cannot authenticate")
        return 1

    # The system default capture source (what the desktop has selected).
    # On this machine that's the K66's processed mic via PipeWire; the
    # physical mute button cuts it electrically, so no software mute is needed.
    source = os.environ.get("DESKDIVE_MIC") or default_source()
    if not source:
        log("no default capture source; set DESKDIVE_MIC to a PulseAudio source")
        return 1
    if shutil.which("ffmpeg") is None:
        log("ffmpeg not found; cannot capture microphone")
        return 1

    # Optional debug proxy: shows the brain's reasoning/text/tool calls.
    proxy = None
    config_path = CONFIG
    if debug:
        if not os.path.exists(DEBUG_PROXY):
            log(f"debug proxy not found at {DEBUG_PROXY}; continuing without it")
        else:
            config_path = write_debug_config()
            proxy = await asyncio.create_subprocess_exec(
                sys.executable,
                DEBUG_PROXY,
                "--port",
                str(DEBUG_PORT),
                stdout=None,
                stderr=None,
            )
            # give the proxy a moment to bind before deskdive connects
            await asyncio.sleep(0.5)
            log(f"brain debug proxy on 127.0.0.1:{DEBUG_PORT} (config: {config_path})")

    # Start deskdive with the mic disabled: this bridge owns capture.
    link = None
    if shutil.which("deskdive"):
        link = DeskDiveLink(config_path)
        await link.start()
    else:
        log("deskdive not found; running voice-only (transcripts to terminal)")

    url = f"{URL}?model={MODEL}"
    headers = {"Authorization": f"Bearer {KEY}"}
    log(
        f"models: pipeline={MODEL} transcription={TRANSCRIBE_MODEL} "
        f"brain={os.environ.get('DESKDIVE_BRAIN', 'see config.toml')}"
    )
    log(f"connecting to {url}")
    try:
        async with websockets.connect(
            url, additional_headers=headers, max_size=None, ping_interval=None
        ) as ws:
            log("connected; waiting for session.created")
            msg = await asyncio.wait_for(ws.recv(), timeout=180)
            log(f"session: {json.loads(msg).get('type')}")
            await ws.send(
                json.dumps(
                    {
                        "type": "session.update",
                        "session": {
                            "modalities": ["text"],
                            "audio": {
                                "input": {
                                    "format": {"type": "audio/pcm", "rate": RATE},
                                    "turn_detection": {
                                        "type": "server_vad",
                                        "silence_duration_ms": int(
                                            os.environ.get("DESKDIVE_SILENCE_MS", "500")
                                        ),
                                        "create_response": False,
                                    },
                                    "transcription": {"model": TRANSCRIBE_MODEL},
                                }
                            },
                        },
                    }
                )
            )
            msg = await asyncio.wait_for(ws.recv(), timeout=30)
            log(f"session configured: {json.loads(msg).get('type')}")
            log(f"listening on {source} — speak; Ctrl-C to quit")

            async def pump_events():
                async for raw in ws:
                    ev = json.loads(raw)
                    t = ev.get("type", "?")
                    if t == "conversation.item.input_audio_transcription.delta":
                        print(
                            f"\r\033[K[{time.strftime('%H:%M:%S')}] 🎤 {ev.get('delta', '')}",
                            end="",
                            flush=True,
                        )
                    elif t == "conversation.item.input_audio_transcription.completed":
                        text = (ev.get("transcript") or "").strip()
                        print(flush=True)
                        if text:
                            log(f"you said: {text}")
                            if link:
                                await link.send(text)
                    elif t == "input_audio_buffer.speech_started":
                        print(f"\r\033[K[{time.strftime('%H:%M:%S')}] 🎤 …", flush=True)
                    elif t == "error":
                        err = ev.get("error", {})
                        if err.get("code") == "prediction_failed":
                            continue  # harmless: pipeline has no LLM
                        log(f"server error: {err.get('message')}")

            event_task = asyncio.create_task(pump_events())
            try:
                async for chunk in mic_chunks(source):
                    b64 = base64.b64encode(chunk).decode()
                    await ws.send(
                        json.dumps({"type": "input_audio_buffer.append", "audio": b64})
                    )
            finally:
                event_task.cancel()
    except KeyboardInterrupt:
        pass
    except websockets.exceptions.InvalidStatus as exc:
        log(f"handshake failed: {exc.response.status_code}")
        return 1
    except OSError as exc:
        log(f"mic/server error: {exc}")
        return 1

    if link and link.proc is not None and link.proc.returncode is None:
        link.proc.kill()
    if proxy and proxy.returncode is None:
        proxy.kill()
    if debug and os.path.exists(DEBUG_CONFIG):
        try:
            os.remove(DEBUG_CONFIG)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    debug = "--debug" in sys.argv
    try:
        sys.exit(asyncio.run(run_bridge(debug=debug)))
    except KeyboardInterrupt:
        sys.exit(0)
