"""Data and speech pipeline for Fixlify Voice to text."""
import ctypes as C
from datetime import datetime, timezone
import http.client
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import socket
import ssl
import tempfile
import threading
import time
import wave

NAME = "Fixlify Voice to text"
MODELS = ("gpt-4o-transcribe", "gpt-4o-mini-transcribe")
DEFAULTS = dict(hotkey="ctrl+space", model=MODELS[0], chunking="auto", client_chunk_seconds=0, language=None,
                silence_floor=200, trailing_space=False, keep_audio=False)
LOG = logging.getLogger("voice")
LOG.propagate = False
LOG.addHandler(logging.NullHandler())


class Failure(Exception):
    """Only fixed, non-sensitive UI messages."""


class TransportFailure(Failure):
    """Network or HTTP error eligible for the chunk retry budget."""


def setup_log(home):
    h = RotatingFileHandler(home/"log.txt", maxBytes=1024*1024,
                            backupCount=1, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logging.raiseExceptions = False
    LOG.setLevel(logging.INFO)
    LOG.addHandler(h)
    return h


def atomic(path, data):
    t = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(t.name)
    try:
        with t:
            t.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def settings(home):
    from controls import parse_hotkey

    path = home/"settings.json"
    if not path.exists():
        atomic(path, json.dumps(DEFAULTS, indent=2).encode())
    data = json.loads(path.read_text("utf-8-sig"))
    if not isinstance(data, dict) or data.keys() - DEFAULTS.keys():
        raise ValueError("settings")
    cfg = DEFAULTS | data
    lang = cfg["language"]
    seconds = cfg["client_chunk_seconds"]
    if (cfg["model"] not in MODELS or cfg["chunking"] not in ("auto", "off") or
            type(seconds) is not int or (seconds != 0 and not 30 <= seconds <= 120) or
            (lang is not None and (not isinstance(lang, str) or not re.fullmatch("[a-z]{2}", lang))) or
            type(cfg["silence_floor"]) is not int or not 1 <= cfg["silence_floor"] <= 32767 or
            type(cfg["keep_audio"]) is not bool or type(cfg["trailing_space"]) is not bool):
        raise ValueError("settings")
    parse_hotkey(cfg["hotkey"])
    return cfg


def remember(home, text, duration):
    path = home/"history.jsonl"
    row = dict(text=text, timestamp=datetime.now(timezone.utc).isoformat(), duration=duration)
    rows = path.read_bytes().split(b"\n") if path.exists() else []
    history = [line for line in rows if line][-19:]
    history.append(json.dumps(row, ensure_ascii=False).encode())
    atomic(path, b"\n".join(history)+b"\n")


class Blob(C.Structure):
    _fields_ = [("length", C.c_uint32), ("data", C.c_void_p)]


def wipe(buf):
    if buf:
        C.memset(C.addressof(C.c_char.from_buffer(buf)), 0, len(buf))


def crypt(data, protect):
    """User-scope DPAPI. No machine scope, no UI."""
    if not data:
        raise ValueError("empty")
    lib = C.WinDLL("crypt32", use_last_error=True)
    free = C.WinDLL("kernel32").LocalFree
    free.argtypes, free.restype = [C.c_void_p], C.c_void_p
    fn = lib.CryptProtectData if protect else lib.CryptUnprotectData
    ptr = C.POINTER(Blob)
    fn.argtypes = [ptr, C.c_wchar_p if protect else C.POINTER(C.c_wchar_p),
                   ptr, C.c_void_p, C.c_void_p, C.c_uint32, ptr]
    fn.restype = C.c_int
    view = (C.c_char * len(data)).from_buffer(data)
    source = Blob(len(data), C.addressof(view))
    dest = Blob()
    if not fn(C.byref(source), None, None, None, None, 1, C.byref(dest)):
        raise Failure("DPAPI unavailable")
    try:
        result = bytearray(dest.length)
        if result:
            C.memmove(C.addressof(C.c_char.from_buffer(result)), dest.data, dest.length)
        return result
    finally:
        C.memset(dest.data, 0, dest.length)
        free(dest.data)


def save_key(home, secret):
    try:
        if not 1 <= len(secret) <= 1024 or any(x < 33 or x > 126 for x in secret):
            raise ValueError("invalid input")
        atomic(home/"key.dat", crypt(secret, True))
    finally:
        wipe(secret)


def load_key(home):
    try:
        return crypt(bytearray((home/"key.dat").read_bytes()), False)
    except (OSError, Failure, ValueError):
        raise Failure("Run set-key") from None


def read_wav(file):
    with wave.open(file, "rb") as w:
        n = w.getnframes()
        if (w.getframerate(), w.getsampwidth(), w.getnchannels()) != (16000, 2, 1) or not 0 < n <= 120*16000:
            raise ValueError("WAV format")
        pcm = w.readframes(n)
        if len(pcm) != n*2:
            raise ValueError("truncated")
        return pcm


def connection():
    # Build explicitly so SSLKEYLOGFILE cannot enable session key logging.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    context.set_alpn_protocols(["http/1.1"])
    return http.client.HTTPSConnection("api.openai.com", context=context, timeout=15)


def multipart(cfg, audio):
    boundary = os.urandom(18).hex()
    start = b"--" + boundary.encode()
    fields = {"model": cfg["model"], "response_format": "json"}
    if cfg["chunking"] == "auto":
        fields["chunking_strategy"] = "auto"
    if cfg["language"]:
        fields["language"] = cfg["language"]
    chunks = []
    for name, value in fields.items():
        chunks.extend((start, f'Content-Disposition: form-data; name="{name}"'.encode(),
                       b"", value.encode()))
    chunks.extend((start, b'Content-Disposition: form-data; name="file"; filename="speech.wav"',
                   b"Content-Type: audio/wav", b"", b""))
    # http.client can stream a repeatable iterable with a known Content-Length.
    body = (b"\r\n".join(chunks), audio, b"\r\n"+start+b"--\r\n")
    return "multipart/form-data; boundary="+boundary, body


class Speech:
    """The worker owns HTTP state. The control thread can interrupt its socket."""
    def __init__(self, cfg, key, connect=connection):
        self.cfg, self.key, self.connect = cfg, key, connect
        self.conn = None
        self._last_used = 0
        self._lock = threading.Lock()
        self._active = None
        self.retries = 0
        self.allow_reset = True
        self.alive = lambda: True

    def interrupt(self):
        # HTTPResponse may already own the socket (Connection: close).
        # Shutdown wakes a blocked file read. Leave buffered cleanup to its owner.
        with self._lock:
            sock = self._active
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass  # The worker may have closed it concurrently.

    def close(self):
        old, self.conn = self.conn, None
        if old is not None:
            old.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def warm(self):
        self.close()
        self.conn = self.connect()
        try:
            self.conn.connect()
            self._last_used = time.monotonic()
        except Exception:
            self.close()
            raise

    def transcribe(self, audio):
        # prepare() produces canonical mono PCM16 WAV with a 44-byte header.
        seconds = (len(audio) - 44) / 32000
        self.retries = 0
        return self.post(*multipart(self.cfg, audio), seconds=seconds)

    def post(self, content_type, body, *, seconds):
        size = sum(map(len, body))
        secret = self.key()
        auth = bytearray(b"Bearer ")
        try:
            auth.extend(secret)
            for attempt in range(2):
                try:
                    if not self.alive():
                        return ""
                    if (self.conn is None or self.conn.sock is None or
                            time.monotonic() - self._last_used > 30):
                        self.warm()
                    # Check cancellation and publish the socket atomically
                    # with respect to interrupt(), including after a slow TLS setup.
                    with self._lock:
                        if not self.alive():
                            return ""
                        self._active = self.conn.sock
                    self.conn.sock.settimeout(15 + size / 100000)
                    self.conn.request("POST", "/v1/audio/transcriptions", body,
                                      {"Content-Type": content_type, "Authorization": bytes(auth),
                                       "Content-Length": str(size)})
                    self.conn.sock.settimeout(60 + (seconds / 2 if seconds > 45 else 0))
                    with self.conn.getresponse() as r:
                        if r.status != 200:
                            raise TransportFailure("API error %d" % r.status)
                        payload = r.read(262145)
                        if len(payload) > 262144:
                            raise Failure("Response too large")
                        if r.length:
                            raise TransportFailure("Incomplete response")
                    self._last_used = time.monotonic()
                    data = json.loads(payload)
                    text = data.get("text") if isinstance(data, dict) else None
                    if not isinstance(text, str) or "\0" in text:
                        raise Failure("Invalid response")
                    text.encode("utf-8")
                    return text.strip()
                except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                    self.close()
                    if attempt or not self.allow_reset or not self.alive():
                        raise TransportFailure("Connection reset") from None
                    self.retries = 1
                except Failure:
                    self.close()
                    raise
                except (OSError, http.client.HTTPException):
                    self.close()
                    raise TransportFailure("Network error") from None
                except (ValueError, RecursionError):
                    self.close()
                    raise Failure("Invalid response") from None
                finally:
                    with self._lock:
                        self._active = None
                    if not self.alive():
                        self.close()
        finally:
            wipe(secret)
            wipe(auth)


class Job:
    def __init__(self, home, cfg, api, send, alive=lambda: True):
        self.home, self.cfg, self.api = home, cfg, api
        self.send, self.alive = send, alive

    def request(self, audio, *, chunked, alive, rec_id, part):
        """One retry budget across transport resets and chunk-level errors."""
        started = time.monotonic()
        retries = chars = 0
        speech = self.api if isinstance(self.api, Speech) else None
        try:
            while alive():
                if speech:
                    # Do not let a reset on attempt two cause a third POST.
                    speech.allow_reset, speech.alive = retries == 0, alive
                try:
                    text = self.api.transcribe(audio).strip()
                    chars = len(text)
                    return text
                except (TransportFailure, OSError, http.client.HTTPException):
                    if not alive():
                        return ""
                    if not chunked or retries or (speech and speech.retries):
                        raise
                    retries = 1
            return ""
        finally:
            if speech:
                retries = max(retries, speech.retries)
                speech.allow_reset, speech.alive = True, lambda: True
            LOG.info("upload id=%d part=%d upload_ms=%d response_chars=%d retries=%d",
                     rec_id, part, round((time.monotonic()-started)*1000), chars, retries)
            if not chars:
                LOG.info("result id=%d paste=skipped", rec_id)

    def publish(self, text, target, size, rec_id):
        if not text or not self.alive():
            return "Quiet"
        try:
            remember(self.home, text, round(size/32000, 3))
        except OSError:
            LOG.warning("history write failed")
        result = "failed"
        try:
            if not self.alive() or not self.send(text + (" " if self.cfg["trailing_space"] else ""), target):
                raise Failure("Paste failed")
            result = "ok"
            return "Done"
        finally:
            LOG.info("result id=%d response_chars=%d paste=%s", rec_id, len(text), result)

    def retain(self, audio):
        if self.cfg["keep_audio"]:
            atomic(self.home/(os.urandom(12).hex()+".wav"), audio)

    def run(self, pcm, target, rec_id=0):
        from capture import MIN_PART, prepare
        if not pcm or len(pcm) < MIN_PART:
            return "Quiet"
        audio = prepare(pcm, self.cfg["silence_floor"], min_bytes=MIN_PART)
        if not audio or not self.alive():
            return "Quiet"
        self.retain(audio)
        text = self.request(audio, chunked=False, alive=self.alive, rec_id=rec_id, part=1)
        return self.publish(text, target, len(pcm), rec_id)
