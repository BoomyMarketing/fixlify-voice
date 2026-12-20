"""Offline contract tests and a loopback-only speech service."""
import http.client
import io
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch
import wave

BASE = Path(__file__).resolve().parent
TONE = b"\x00\x08\x00\xf8" * 8000


def wav(pcm=TONE, rate=16000):
    f = io.BytesIO()
    with wave.open(f, "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", ""))
        w.writeframes(pcm)
    return f.getvalue()


@contextmanager
def local():
    calls = []

    class Service(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (ConnectionAbortedError, ConnectionResetError):
                # Windows closes idle keepalive sockets with RST on teardown.
                self.close_connection = True

        def log_message(self, *args):
            pass

        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            calls.append((self.client_address, self.path, self.headers, data))
            status, body = self.server.reply
            if status == -1:
                self.server.reply = (200, b'{"text":"retry"}')
                self.close_connection = True
                return
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Service) as server:
        server.reply = (200, '{"text":"  Привіт hola!  "}'.encode())
        server.calls = calls
        t = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        t.start()
        try:
            yield server
        finally:
            server.shutdown()
            t.join()


def fake_api(v, server, cfg=None):
    return v.Speech(cfg or v.DEFAULTS, lambda: bytearray(b"local-fake"),
                    lambda: http.client.HTTPConnection(*server.server_address, timeout=2))


class Cases(unittest.TestCase):
    def setUp(self):
        import voice
        self.v = voice
        d = tempfile.TemporaryDirectory(dir=BASE)
        self.addCleanup(d.cleanup)
        self.home = Path(d.name)
        env = patch.dict(os.environ, APPDATA=d.name)
        env.start()
        self.addCleanup(env.stop)

    def test_settings(self):
        c = self.v.settings(self.home)
        self.assertEqual(c["hotkey"], "ctrl+space")
        self.assertFalse(c["keep_audio"])
        self.assertFalse(c["trailing_space"])
        self.assertFalse(c["language"])
        self.assertEqual(json.loads((self.home/"settings.json").read_text()), c)

    def test_reject_unsafe_settings(self):
        for bad in ({"language":"ru\r\n"}, {"model":"x"}, {"keep_audio":1},
                    {"endpoint":"example"}, {"silence_floor":-1}, {"hotkey":" "},
                    {"trailing_space":"true"}, []):
            (self.home/"settings.json").write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                self.v.settings(self.home)

    def test_invalid_alt_settings_rejected_on_load(self):
        (self.home/"settings.json").write_text('{"hotkey":"alt+x"}')
        with self.assertRaises(ValueError):
            self.v.settings(self.home)

    def test_history(self):
        for i in range(25):
            self.v.remember(self.home, f"{i}\nі", 1.23)
        items = [json.loads(x) for x in (self.home/"history.jsonl").read_text("utf8").splitlines()]
        self.assertEqual(len(items), 20)
        self.assertEqual(items[0]["text"], "5\nі")
        self.assertEqual(items[-1]["duration"], 1.23)
        self.assertIn("timestamp", items[0])
        self.assertFalse(list(self.home.glob("*.wav")))

    def test_key_seam(self):
        with patch.object(self.v, "crypt", side_effect=lambda b, protect: bytearray(b[::-1])):
            self.v.save_key(self.home, bytearray(b"fake-secret"))
            self.assertNotIn(b"fake-secret", (self.home/"key.dat").read_bytes())
            self.assertEqual(self.v.load_key(self.home), b"fake-secret")
            for bad in (b"", b"bad\r\nkey", b" "):
                with self.assertRaises(ValueError):
                    self.v.save_key(self.home, bytearray(bad))

    def test_format(self):
        self.assertEqual(self.v.read_wav(io.BytesIO(wav())), TONE)
        for data in (wav(rate=8000), wav(TONE*121), wav()[:-64]):
            with self.assertRaises(ValueError):
                self.v.read_wav(io.BytesIO(data))

    def test_api(self):
        cfg = dict(self.v.DEFAULTS, model="gpt-4o-mini-transcribe")
        with local() as s, fake_api(self.v, s, cfg) as api:
            api.warm()
            self.assertEqual(s.calls, [])
            for _ in range(2):
                self.assertEqual(api.transcribe(wav()), "Привіт hola!")
            self.assertEqual(s.calls[0][0], s.calls[1][0])
            _, path, headers, body = s.calls[0]
            self.assertEqual(path, "/v1/audio/transcriptions")
            self.assertEqual(headers["Authorization"], "Bearer local-fake")
            boundary = headers["Content-Type"].split("boundary=")[1].encode()
            self.assertIn(b"--"+boundary+b"--\r\n", body)
            self.assertIn(wav(), body)
            self.assertIn(b'gpt-4o-mini-transcribe', body)
            self.assertIn(b'name="response_format"\r\n\r\njson', body)
            self.assertNotIn(b'name="language"', body)

    def test_language(self):
        c = dict(self.v.DEFAULTS, model="gpt-4o-transcribe", language="uk")
        with local() as s, fake_api(self.v, s, c) as api:
            api.transcribe(wav())
            body = s.calls[0][-1]
            self.assertIn(b'gpt-4o-transcribe', body)
            self.assertIn(b'name="language"\r\n\r\nuk', body)

    def test_no_second_wav_copy_in_body(self):
        sound = wav()
        _, body = self.v.multipart(self.v.DEFAULTS, sound)
        self.assertTrue(any(chunk is sound for chunk in body))

    def test_partial_response_never_pastes(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        r = conn.getresponse.return_value.__enter__.return_value
        r.status = 200
        r.length = 5
        r.read.return_value = b'{"text":"incomplete"}'
        with self.v.Speech(self.v.DEFAULTS, lambda: bytearray(b"local-fake"), lambda: conn) as api:
            with self.assertRaises(self.v.Failure):
                api.transcribe(wav())

    def test_wifi_reset_twice(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        conn.request.side_effect = ConnectionResetError
        with self.v.Speech(self.v.DEFAULTS, lambda: bytearray(b"local-fake"), lambda: conn) as api:
            with self.assertRaises(self.v.Failure):
                api.transcribe(wav())
        self.assertEqual(conn.request.call_count, 2)

    def test_reset_once(self):
        with local() as s, fake_api(self.v, s) as api:
            s.reply = (-1, b'')
            self.assertEqual(api.transcribe(wav()), "retry")
            self.assertEqual(len(s.calls), 2)

    def test_upload_and_read_budgets_on_reset_one_paste(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        response = MagicMock()
        r = response.__enter__.return_value
        r.status, r.length, r.read.return_value = 200, 0, b'{"text":"once"}'
        conn.getresponse.side_effect = [ConnectionResetError(), response]
        trace = []
        conn.sock.settimeout.side_effect = lambda value: trace.append(value)
        conn.request.side_effect = lambda *args: trace.append("post")
        sent = []
        with self.v.Speech(self.v.DEFAULTS, lambda: bytearray(b"local-fake"), lambda: conn) as api:
            job = self.v.Job(self.home, self.v.DEFAULTS, api, lambda text, target: sent.append(text) or True)
            self.assertEqual(job.run(TONE * 120, 21), "Done")
        self.assertEqual(sent, ["once"])
        self.assertEqual(conn.request.call_count, 2)
        size = sum(map(len, conn.request.call_args.args[2]))
        self.assertEqual(trace, [15 + size / 100000, "post", 120] * 2)

    def test_sparse_speech_and_short_spike_call_gate(self):
        with local() as s, fake_api(self.v, s) as api:
            job = self.v.Job(self.home, self.v.DEFAULTS, api, lambda *args: True)
            self.assertEqual(job.run(TONE[:2560] + bytes(32000), 11), "Quiet")
            self.assertEqual(s.calls, [])
            self.assertEqual(job.run(bytes(320000) + TONE, 11), "Done")
            self.assertEqual(len(s.calls), 1)

    def test_worker_rejects_subminimum_clip_even_if_loud(self):
        with local() as s, fake_api(self.v, s) as api:
            job = self.v.Job(self.home, self.v.DEFAULTS, api, lambda *args: True)
            self.assertEqual(job.run(TONE[:7998], 11), "Quiet")
            self.assertFalse(s.calls)

    def test_no_retry_or_leaks(self):
        with local() as s, fake_api(self.v, s) as api:
            for i, status in enumerate([307, 401, 429, 500, 200], 1):
                s.reply = (status, b'private response')
                with self.assertRaises(self.v.Failure) as err:
                    api.transcribe(wav())
                self.assertNotIn("private", str(err.exception))
                self.assertEqual(len(s.calls), i)

    def test_pipeline(self):
        import capture
        v = self.v
        sends = []
        c = dict(v.DEFAULTS, trailing_space=True)
        with local() as s, fake_api(v, s) as api:
            job = v.Job(self.home, c, api, lambda text, target: sends.append((text,target)) or True)
            self.assertEqual(job.run(bytes(32000), 11), "Quiet")
            self.assertEqual(job.run(b"", 11), "Quiet")
            self.assertEqual(s.calls, [])
            s.reply = (200, b'{"text":"  "}')
            self.assertEqual(job.run(TONE, 11), "Quiet")
            self.assertFalse(sends)
            s.reply = (200, b'{"text":" a "}')
            self.assertEqual(job.run(TONE, 11), "Done")
            self.assertEqual(sends, [("a ",11)])
            self.assertFalse(list(self.home.glob("*.wav")))
            c["keep_audio"] = True
            job.run(TONE, 11)
            self.assertEqual(len(list(self.home.glob("*.wav"))), 1)

    def test_log(self):
        handler = self.v.setup_log(self.home)
        try:
            self.assertEqual(handler.maxBytes, 1024*1024)
            self.assertEqual(handler.backupCount, 1)
        finally:
            logging.getLogger("voice").removeHandler(handler)
            handler.close()

    def test_native_abi(self):
        import shell
        import ctypes as c
        self.assertEqual(c.sizeof(shell.Notify), 976)
        self.assertEqual(c.sizeof(shell.WindowClass), 72)
        self.assertEqual(c.sizeof(shell.Message), 48)

    def test_install_command_quoting(self):
        import fixlify_voice as app
        line = app.startup_command(Path("C:/Program Files/pythonw.exe"), Path("C:/My App/fixlify_voice.py"))
        self.assertEqual(line, '"C:\\Program Files\\pythonw.exe" "C:\\My App\\fixlify_voice.py"')

    def test_file_cli_loopback(self):
        import fixlify_voice as app
        path = self.home/"fixture.wav"
        path.write_bytes(wav())
        out = io.StringIO()
        with local() as s, patch.object(app, "Speech", return_value=fake_api(self.v, s)), \
                patch.object(app, "load_key", side_effect=AssertionError), patch("sys.stdout", out):
            self.assertEqual(app.main(["transcribe-file", str(path)]), 0)
            self.assertEqual(len(s.calls), 1)
            self.assertEqual(out.getvalue(), "Привіт hola!\n")
            path.write_bytes(wav(bytes(32000)))
            with self.assertRaises(self.v.Failure):
                app.main(["transcribe-file", str(path)])
            self.assertEqual(len(s.calls), 1)
            self.assertFalse((self.home/"FixlifyVoice"/"history.jsonl").exists())

    def test_selftest_offline(self):
        import fixlify_voice as app
        out = io.StringIO()
        with patch("sys.stdout", out), patch("capture.Mic") as mic, \
             patch.object(app, "connection") as tls, patch.object(app, "crypt", side_effect=lambda b,p: b), \
             patch.object(app, "load_key", side_effect=AssertionError):
            self.assertEqual(app.main(["selftest"]), 0)
            mic.return_value.close.assert_called_once()
            tls.return_value.connect.assert_called_once()
            tls.return_value.request.assert_not_called()
        self.assertEqual(out.getvalue().count("PASS"), 3)

    def test_set_key_stdin(self):
        import fixlify_voice as app
        out = io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", out), \
             patch("sys.stdin", io.TextIOWrapper(io.BytesIO(b"local-fake\r\n"))), \
             patch("voice.crypt", return_value=b"ciphertext"):
            self.assertEqual(app.main(["set-key"]), 0)
        self.assertNotIn("local-fake", out.getvalue())
        self.assertEqual((self.home/"FixlifyVoice"/"key.dat").read_bytes(), b"ciphertext")
