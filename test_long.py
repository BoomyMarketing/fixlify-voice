"""Long-hold contracts. Only synthetic PCM, fake devices and loopback HTTP."""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, call, patch

import capture
from capture.test_capture import Driver
from engine import Engine
from test_engine import until
from test_voice import BASE, TONE, fake_api, local, wav
import voice


class Contracts(unittest.TestCase):
    def test_default_and_off_on_wire(self):
        with local() as server:
            for cfg in (voice.DEFAULTS, dict(voice.DEFAULTS, chunking="off")):
                with fake_api(voice, server, cfg) as api:
                    api.transcribe(wav())
                body = server.calls[-1][-1]
                self.assertIn(b'name="model"\r\n\r\ngpt-4o-transcribe\r\n', body)
                self.assertEqual(body.count(b'name="chunking_strategy"'), int(cfg is voice.DEFAULTS))
                if cfg is voice.DEFAULTS:
                    self.assertIn(b'name="chunking_strategy"\r\n\r\nauto\r\n', body)

    def test_chunking_validation(self):
        with tempfile.TemporaryDirectory(dir=BASE) as folder:
            home = Path(folder)
            settings = home / "settings.json"
            settings.write_text('{"model":"gpt-4o-mini-transcribe"}')
            self.assertEqual(voice.settings(home)["chunking"], "auto")
            for value in ("auto", "off"):
                settings.write_text(json.dumps({"chunking": value}))
                self.assertEqual(voice.settings(home)["chunking"], value)
            for bad in (None, True, 0, {}, [], "AUTO", "auto\n", "off ", "on"):
                settings.write_text(json.dumps({"chunking": bad}))
                with self.assertRaises(ValueError):
                    voice.settings(home)

    def test_read_budget(self):
        conn = MagicMock()
        r = conn.getresponse.return_value.__enter__.return_value
        r.status, r.length, r.read.return_value = 200, 0, b'{"text":"ok"}'
        with voice.Speech(voice.DEFAULTS, bytearray, lambda: conn) as api:
            for seconds, budget in [(1, 60), (45, 60), (80, 100), (120, 120)]:
                api.transcribe(wav(TONE * seconds))
                self.assertEqual(conn.sock.settimeout.call_args, call(budget))

    def test_priority_wiring(self):
        import fixlify_voice as app
        with patch("capture.raise_priority", create=True) as priority, patch("shell.singleton") as single, \
                patch("shell.Desktop") as desktop, patch("engine.Engine"), patch("controls.Native"), \
                patch.object(app, "setup_log"), patch.object(app, "settings"), patch.object(app, "Speech"):
            single.return_value.__enter__.return_value = True
            with tempfile.TemporaryDirectory(dir=BASE) as folder:
                app.run(Path(folder))
            desktop.return_value.loop.assert_called_once()
            mic = capture.Mic(Mock(), Mock())
            mic._stop.set()
            mic._run()
            self.assertEqual(priority.call_args_list, [call("process"), call("thread")])

    def test_retry_budget_not_multiplied(self):
        for failures in ([ConnectionResetError(), ConnectionResetError()],
                         [TimeoutError(), ConnectionResetError()],
                         [ConnectionResetError(), TimeoutError()]):
            conn = MagicMock()
            conn.request.side_effect = failures
            with voice.Speech(voice.DEFAULTS, bytearray, lambda: conn) as api:
                job = voice.Job(None, voice.DEFAULTS, api, Mock())
                with self.assertRaises(voice.Failure):
                    job.request(wav(), chunked=True, alive=lambda: True, rec_id=1, part=1)
                self.assertEqual(conn.request.call_count, 2)
                job.send.assert_not_called()

    def test_cancel_during_reset(self):
        conn = MagicMock()
        conn.request.side_effect = ConnectionResetError()
        with voice.Speech(voice.DEFAULTS, bytearray, lambda: conn) as api:
            job = voice.Job(None, voice.DEFAULTS, api, Mock())
            job.request(wav(), chunked=True, alive=lambda: not conn.request.called, rec_id=1, part=1)
            self.assertEqual(conn.request.call_count, 1)
            job.send.assert_not_called()

    def test_cancel_during_connect_prevents_post(self):
        conn = MagicMock()
        cancelled = threading.Event()
        conn.connect.side_effect = cancelled.set
        conn.request.side_effect = TimeoutError()
        with voice.Speech(voice.DEFAULTS, bytearray, lambda: conn) as api:
            job = voice.Job(None, voice.DEFAULTS, api, Mock())
            job.request(wav(), chunked=True, alive=lambda: not cancelled.is_set(), rec_id=1, part=1)
            conn.request.assert_not_called()
            job.send.assert_not_called()

    def test_priority_and_failure(self):
        k = Mock()
        k.GetCurrentThread.return_value = 2**40
        k.GetCurrentProcess.return_value = 2**41
        self.assertTrue(capture.raise_priority("thread", k))
        self.assertTrue(capture.raise_priority("process", k))
        k.SetThreadPriority.assert_called_once_with(2**40, 2)
        k.SetPriorityClass.assert_called_once_with(2**41, 0x8000)
        k.SetThreadPriority.return_value = 0
        k.SetPriorityClass.side_effect = OSError()
        self.assertFalse(capture.raise_priority("thread", k))
        self.assertFalse(capture.raise_priority("process", k))

    def test_queue_and_missing_header(self):
        driver = Driver()
        stream = capture._Stream(driver)
        stream.open()
        self.addCleanup(stream.close)
        self.assertGreaterEqual(sum(h.dwBufferLength for h in driver.prepared), 64000)
        driver.prepared[1].dwFlags = 3  # driver skipped head
        driver.prepared[1].dwBytesRecorded = capture.FRAME
        with self.assertRaises(capture.Overrun):
            stream.read()
        self.assertFalse(stream.index)

    def test_gap_after_dropped_buffers_not_coalesced_delivery(self):
        driver = Driver()
        stream = capture._Stream(driver)
        stream.open()
        self.addCleanup(stream.close)
        gaps = capture.Gaps(0)
        total = 0
        for now, received in [(1., 50), (2., 40), (3., 50), (4., 35)]:
            for i in range(received):
                hdr = driver.prepared[(stream.index + i) % len(driver.prepared)]
                hdr.dwFlags = 3
                hdr.dwBytesRecorded = capture.FRAME
            total += sum(map(len, stream.read()))
            gaps.observe(now, total)
            if now == 1.:
                self.assertEqual(gaps.count, 0)
        self.assertEqual((gaps.count, gaps.longest_ms), (2, 300))

    def test_quietest_boundary(self):
        for pos in (30, 36, 44):
            start = pos * len(TONE)
            data = bytearray(TONE * 45)
            data[0:len(TONE)] = bytes(len(TONE))
            data[start:start+640] = bytes(640)
            cut = capture.quiet_cut(data)
            self.assertIn(cut, (start, start+640))
            self.assertEqual(cut % capture.FRAME, 0)
        self.assertLessEqual(capture.quiet_cut(TONE * 45), 45 * len(TONE))

    def test_client_window_settings(self):
        with tempfile.TemporaryDirectory(dir=BASE) as folder:
            home = Path(folder)
            path = home / "settings.json"
            path.write_text('{"chunking":"off"}')
            self.assertEqual(voice.settings(home).get("client_chunk_seconds"), 0)
            self.assertEqual(path.read_text(), '{"chunking":"off"}')
            for n in (0, 30, 45, 80, 120):
                path.write_text(json.dumps({"client_chunk_seconds": n}))
                self.assertEqual(voice.settings(home)["client_chunk_seconds"], n)
            for bad in (None, False, True, 0.0, 30.0, "45", -1, 1, 29, 121, [], {}):
                path.write_text(json.dumps({"client_chunk_seconds": bad}))
                with self.assertRaises(ValueError, msg=repr(bad)):
                    voice.settings(home)

    def test_average_beats_single_dip(self):
        data = bytearray(TONE * 45)
        frame = capture.FRAME
        data[36*32000:36*32000+frame] = bytes(frame)
        start = 41*32000
        data[start:start+12*frame] = b"\x30\x00" * (6*frame)
        self.assertEqual(capture.quiet_cut(data), start + 6*frame)

    def test_middle_of_sustained_pause(self):
        data = TONE * 32 + bytes(2*32000) + TONE * 11
        self.assertEqual(capture.quiet_cut(data), 33*32000)

    def test_idle_reconnect_keeps_reset_budget(self):
        first, fresh, retry = MagicMock(), MagicMock(), MagicMock()
        fresh.request.side_effect = ConnectionResetError()
        for conn in (first, retry):
            r = conn.getresponse.return_value.__enter__.return_value
            r.status, r.length, r.read.return_value = 200, 0, b'{"text":"ok"}'
        factory = Mock(side_effect=[first, fresh, retry])
        with voice.Speech(voice.DEFAULTS, bytearray, factory) as api, \
                patch("voice.time.monotonic", return_value=100) as clock:
            api.warm()
            clock.return_value = 130
            self.assertEqual(api.transcribe(wav()), "ok")
            clock.return_value = 160.01
            self.assertEqual(api.transcribe(wav()), "ok")
            self.assertEqual([x.request.call_count for x in (first, fresh, retry)], [1, 1, 1])
            self.assertEqual(api.retries, 1)
            first.close.assert_called_once()

    def test_bad_json_is_not_retried(self):
        with local() as server, fake_api(voice, server) as api:
            server.reply = (200, b"not-json")
            job = voice.Job(None, voice.DEFAULTS, api, Mock())
            with self.assertRaisesRegex(voice.Failure, "Invalid response"):
                job.request(wav(), chunked=True, alive=lambda: True, rec_id=1, part=1)
            self.assertEqual(len(server.calls), 1)

    def test_chunk_http_error_one_retry(self):
        with local() as server, fake_api(voice, server) as api:
            server.reply = (503, b"")
            job = voice.Job(None, voice.DEFAULTS, api, Mock())
            with self.assertRaisesRegex(voice.Failure, "API error 503"):
                job.request(wav(), chunked=True, alive=lambda: True, rec_id=1, part=1)
            self.assertEqual(len(server.calls), 2)


class Wire(unittest.TestCase):
    def make_engine(self, server, cfg):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=BASE)))
        self.sent, self.ui = [], []
        with patch("controls.Hook.start"):
            e = Engine(self.home, cfg, fake_api(voice, server, cfg), lambda: 21,
                       lambda text, target: self.sent.append(text) or True,
                       lambda label, error=False: self.ui.append(label), mic=Mock())
            e.start()
        self.addCleanup(e.close)
        return e

    def test_default_100_seconds_one_auto_post(self):
        server = self.enterContext(local())
        e = self.make_engine(server, voice.DEFAULTS)
        e.emit("start")
        until(lambda: e.recording)
        pcm = TONE * 100
        e.frame(pcm)
        self.assertFalse(e.current.queued)
        e.emit("stop")
        until(lambda: "Done" in self.ui, 5)
        self.assertEqual(len(server.calls), 1)
        body = server.calls[0][-1]
        self.assertEqual(body.count(b'name="chunking_strategy"\r\n\r\nauto\r\n'), 1)
        self.assertIn(b'name="model"\r\n\r\ngpt-4o-transcribe\r\n', body)
        self.assertTrue(wav(pcm) in body)
        self.assertEqual(len(self.sent), 1)

    def check_interrupt(self, window):
        blocked, disconnected = threading.Event(), threading.Event()
        calls = []

        class Service(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                calls.append(self.client_address)
                if len(calls) == 1:
                    if not window:  # socket handed to HTTPResponse on Connection: close
                        self.send_response(200)
                        self.send_header("Content-Length", "200")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(b'{')
                    self.connection.settimeout(4)
                    blocked.set()
                    try:
                        if not self.connection.recv(1):
                            disconnected.set()
                    except (ConnectionResetError, ConnectionAbortedError):
                        disconnected.set()
                    except TimeoutError:
                        pass
                    return
                body = b'{"text":"new"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Service))
        thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.shutdown)
        e = self.make_engine(server, dict(voice.DEFAULTS, client_chunk_seconds=window))
        e.emit("start")
        until(lambda: e.recording)
        e.frame(TONE * (46 if window else 1))
        if not window:
            e.emit("stop")
        self.assertTrue(blocked.wait(2))
        started = time.monotonic()
        self.assertTrue(e.hook.keys.event(27, True))
        self.assertTrue(e.hook.keys.event(27, False))
        until(lambda: "Cancelled" in self.ui, 1)
        self.assertTrue(disconnected.wait(1))
        self.assertFalse(e.busy)
        e.emit("start")
        until(lambda: e.recording, 1)
        e.frame(TONE)
        e.emit("stop")
        until(lambda: "Done" in self.ui, 1.5)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.sent, ["new"])
        self.assertEqual(len((self.home / "history.jsonl").read_text().splitlines()), 1)

    def test_escape_interrupts_blocked_prefix(self):
        self.check_interrupt(45)

    def test_escape_interrupts_blocked_final_body(self):
        self.check_interrupt(0)


class Holds(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=BASE)))
        self.events = io.StringIO()
        handler = logging.StreamHandler(self.events)
        self.addCleanup(voice.LOG.setLevel, voice.LOG.level)
        self.addCleanup(voice.LOG.removeHandler, handler)
        voice.LOG.setLevel(logging.INFO)
        voice.LOG.addHandler(handler)
        self.ui, self.sent = [], []
        self.api = Mock()
        self.api.transcribe.return_value = "result"
        self.cfg = dict(voice.DEFAULTS)
        self.e = Engine(self.home, self.cfg, self.api, lambda: 21,
                        lambda text, target: self.sent.append((text, target)) or True,
                        lambda label, error=False: self.ui.append((label, error)),
                        mic=Mock(), hook=Mock())
        self.e.start()
        self.addCleanup(self.e.close)

    def start(self, pcm):
        self.e.emit("start")
        until(lambda: self.e.recording)
        self.e.frame(pcm)

    def log(self):
        return self.events.getvalue()

    def test_stream_before_release_and_exact_join(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.side_effect = ["  first ", " second  ", " last "]
        data = TONE * 36 + bytes(640) + TONE * 36 + bytes(640) + TONE * 22
        self.start(data[:46*32000])
        until(lambda: self.api.transcribe.call_count >= 1)
        self.assertTrue(self.e.recording)
        self.assertFalse(self.sent)
        self.e.frame(data[46*32000:])
        until(lambda: self.api.transcribe.call_count >= 2)
        self.assertFalse((self.home / "history.jsonl").exists())
        self.e.emit("stop")
        until(lambda: ("Done", False) in self.ui)
        self.assertEqual(self.sent, [("first second last", 21)])
        chunks = [voice.read_wav(io.BytesIO(c.args[0])) for c in self.api.transcribe.call_args_list]
        self.assertTrue(b"".join(chunks) == data)
        self.assertEqual(len((self.home / "history.jsonl").read_bytes().splitlines()), 1)
        for token in ("rec_start", "rec_stop reason=release", "duration_s=", "bytes=",
                      "gaps=0", "overruns=0", "longest_gap_ms=0", "upload_ms=",
                      "response_chars=", "retries=0", "paste=ok"):
            self.assertIn(token, self.log())
        self.assertNotIn("first", self.log())

    def test_cancel_inflight_then_new_hold(self):
        self.cfg["client_chunk_seconds"] = 45
        released = threading.Event()
        self.addCleanup(released.set)
        def blocked(audio):
            released.wait(3)
            return "stale"
        self.api.transcribe.side_effect = blocked
        self.cfg["keep_audio"] = True
        self.start(TONE * 50)
        until(lambda: self.api.transcribe.called)
        self.e.emit("cancel")
        until(lambda: ("Cancelled", False) in self.ui)
        self.assertFalse(list(self.home.glob("*.wav")))
        self.api.transcribe.side_effect = None
        self.start(TONE)
        self.e.emit("stop")
        released.set()
        until(lambda: ("Done", False) in self.ui)
        self.assertEqual(self.sent, [("result", 21)])
        self.assertNotIn("stale", (self.home / "history.jsonl").read_text())
        self.assertIn("reason=cancel_escape", self.log())

    def test_failure_after_prefix_never_pastes(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.side_effect = ["private", http.client.HTTPException("chunk failed"), OSError("sensitive")]
        self.start(TONE * 50)
        self.e.emit("stop")
        until(lambda: not self.e.recording and not self.e.busy)
        self.assertEqual(self.api.transcribe.call_count, 3)
        self.assertTrue(self.ui[-1][1])
        self.assertFalse(self.sent)
        self.assertFalse((self.home / "history.jsonl").exists())
        self.assertIn("retries=1", self.log())
        self.assertNotIn("private", self.log())
        self.assertNotIn("sensitive", self.log())

    def test_empty_chunk_retries_once(self):
        self.cfg["client_chunk_seconds"] = 45
        # Empty HTTP exchange, as distinct from a valid empty transcript.
        self.api.transcribe.side_effect = [http.client.RemoteDisconnected(), "one", "two"]
        self.start(TONE * 50)
        self.e.emit("stop")
        until(lambda: not self.e.recording and not self.e.busy)
        self.assertEqual(self.api.transcribe.call_count, 3)
        self.assertEqual(self.sent, [("one two", 21)])
        self.assertIn("retries=1", self.log())

    def test_final_silence_no_extra_request(self):
        self.cfg["client_chunk_seconds"] = 45
        self.start(TONE * 31 + bytes(20 * 32000))
        self.e.emit("stop")
        until(lambda: ("Done", False) in self.ui)
        self.assertEqual(self.api.transcribe.call_count, 1)
        self.assertEqual(self.sent, [("result", 21)])

    def test_stop_reasons(self):
        for action, reason in [("cancel", "cancel_escape"), ("lost", "cancel_lost_key"),
                               ("fault", "cancel_fault"), ("mic", "device_reopen"),
                               ("stop", "too_short"), ("stop", "quiet")]:
            self.start(bytes(640 if reason == "too_short" else 32000))
            self.e.emit(action)
            until(lambda: not self.e.recording)
            until(lambda: "rec_stop reason=" + reason in self.log())
        self.assertEqual(self.log().count("rec_stop"), 6)
        self.assertFalse(self.api.transcribe.called)

    def test_shutdown_reason(self):
        self.start(TONE)
        self.e.close()
        self.assertIn("rec_stop reason=cancel_fault", self.log())

    def test_cap_while_worker_behind(self):
        self.cfg["client_chunk_seconds"] = 45
        self.start(TONE * 121)
        until(lambda: ("Done", False) in self.ui)
        self.assertIn("rec_stop reason=cap", self.log())
        self.assertIn("bytes=3840000", self.log())
        self.assertEqual(len(self.sent), 1)
        self.assertGreaterEqual(self.api.transcribe.call_count, 3)
        self.assertTrue(all(len(c.args[0]) <= 45*32000+44 for c in self.api.transcribe.call_args_list))

    def test_failure_while_held_then_escape_frees_worker(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.side_effect = [OSError(), OSError(), "new"]
        self.start(TONE * 46)
        until(lambda: self.api.transcribe.call_count == 2)
        self.e.emit("cancel")
        until(lambda: ("Cancelled", False) in self.ui)
        self.start(TONE)
        self.e.emit("stop")
        until(lambda: ("Done", False) in self.ui)
        self.assertEqual(self.sent, [("new", 21)])

    def test_failed_prefix_no_more_uploads_on_release(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.side_effect = [OSError(), OSError(), "unexpected"]
        self.start(TONE * 46)
        until(lambda: self.api.transcribe.call_count == 2)
        self.e.frame(TONE * 45)
        self.e.emit("stop")
        until(lambda: not self.e.recording and not self.e.busy)
        self.assertTrue(self.ui[-1][1])
        self.assertEqual(self.api.transcribe.call_count, 2)
        self.assertFalse(self.sent)

    def test_hold_with_sparse_speech_across_cut(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.side_effect = ["a", "b"]
        self.start(TONE[:640*3] + bytes(46*32000))
        self.e.frame(TONE[:640*2])
        self.e.emit("stop")
        until(lambda: not self.e.recording and not self.e.busy)
        self.assertEqual(self.sent, [("a b", 21)])

    def test_logged_gap_excludes_preroll(self):
        self.e.frame(TONE)
        self.start(TONE)
        with self.e.lock:
            self.e.current.gaps.start -= 1.25
        self.e.batch(True)
        self.e.emit("mic")
        until(lambda: "reason=device_reopen" in self.log())
        self.assertIn("bytes=41600 gaps=1 overruns=1", self.log())
        self.assertRegex(self.log(), r"longest_gap_ms=[23][0-9]{2}")

    def test_paste_failure_never_replays(self):
        self.cfg["client_chunk_seconds"] = 45
        self.e.job.send = Mock(return_value=False)
        self.start(TONE * 50)
        self.e.emit("stop")
        until(lambda: ("Paste failed", True) in self.ui)
        self.e.job.send.assert_called_once_with("result result", 21)
        self.assertEqual(self.api.transcribe.call_count, 2)
        self.assertIn("paste=failed", self.log())

    def test_exact_window_is_single_request(self):
        self.cfg["client_chunk_seconds"] = 45
        self.start(TONE * 45)
        self.e.emit("stop")
        until(lambda: ("Done", False) in self.ui)
        self.assertEqual(self.api.transcribe.call_count, 1)

    def test_saturated_driver_cancels_missing_header(self):
        with patch.object(capture, "raise_priority"), patch.object(capture, "_Stream") as stream:
            self.start(TONE)
            mic = capture.Mic(self.e.frame, lambda: self.e.emit("mic"), self.e.batch)
            stream.return_value.read.side_effect = capture.Overrun()
            stream.return_value.close.side_effect = mic._stop.set
            mic._run()
            until(lambda: "reason=device_reopen" in self.log())
        self.assertIn("overruns=1", self.log())
        self.assertFalse(self.sent)

    def test_declined_presses_are_visible_in_log(self):
        self.e.busy = True
        self.e._handle("start")
        self.e.busy = False
        self.e.mic.ready.is_set.return_value = False
        self.e._handle("start")
        self.e.mic.ready.is_set.return_value = True
        self.e.foreground = lambda: None
        self.e._handle("start")
        for reason in ("busy", "mic", "focus"):
            self.assertIn("rec_rejected reason=" + reason, self.log())
        self.assertNotIn("rec_start", self.log())

    def test_failed_chunk_has_result_without_content(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.side_effect = OSError("private")
        self.start(TONE * 50)
        self.e.emit("stop")
        until(lambda: not self.e.recording and not self.e.busy)
        self.assertIn("paste=skipped", self.log())
        self.assertNotIn("private", self.log())
        self.assertFalse(self.sent)

    def finish(self):
        self.e.emit("stop")
        until(lambda: not self.e.recording and not self.e.busy)

    def uploaded_pcm(self):
        return [voice.read_wav(io.BytesIO(c.args[0])) for c in self.api.transcribe.call_args_list]

    def test_explicit_30_streams(self):
        self.cfg["client_chunk_seconds"] = 30
        self.start(TONE * 31)
        until(lambda: self.api.transcribe.called, 1)
        self.assertTrue(self.e.recording)
        self.assertFalse(self.sent)
        self.finish()
        self.assertEqual(self.sent, [("result result", 21)])
        self.assertTrue(b"".join(self.uploaded_pcm()) == TONE * 31)

    def test_click_last_empty_keeps_prefix(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.side_effect = ["first", ""]
        self.start(TONE * 34 + bytes(12 * 32000) + TONE[:capture.FRAME])
        self.finish()
        self.assertEqual(self.sent, [("first", 21)])
        self.assertEqual(len(self.uploaded_pcm()), 2)
        self.assertTrue(all(len(p) >= 9600 for p in self.uploaded_pcm()))
        self.assertNotIn("retries=1", self.log())

    def test_cough_only_middle_empty_skipped(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.side_effect = [" first ", "  ", " last "]
        self.start(TONE * 32 + bytes(18*32000) + TONE[:6400] + bytes(34*32000) + TONE * 10)
        self.finish()
        self.assertEqual(self.sent, [("first last", 21)])
        self.assertEqual(self.api.transcribe.call_count, 3)
        self.assertNotIn("retries=1", self.log())

    def test_all_empty_no_retry_or_paste(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.return_value = ""
        self.start(TONE * 50)
        self.finish()
        self.assertEqual(self.api.transcribe.call_count, 2)
        self.assertEqual(self.ui[-1], ("Quiet", False))
        self.assertFalse(self.sent)
        self.assertFalse((self.home / "history.jsonl").exists())

    def test_40ms_tail_merges_before_upload(self):
        self.cfg["client_chunk_seconds"] = 45
        pcm = TONE * 45 + TONE[:1280]
        self.start(pcm)
        self.finish()
        self.assertEqual(len(self.uploaded_pcm()), 1)
        self.assertTrue(self.uploaded_pcm()[0] == pcm)
        self.assertEqual(self.sent, [("result", 21)])

    def test_keep_only_outer_trim(self):
        self.cfg["client_chunk_seconds"] = 45
        speech = TONE * 35 + bytes(4 * 32000) + TONE * 10
        self.start(bytes(32000) + speech + bytes(32000))
        self.finish()
        a, b = self.uploaded_pcm()
        self.assertTrue(a.endswith(bytes(32000)) and b.startswith(bytes(32000)))
        self.assertTrue(a + b == bytes(1920) + speech + bytes(1920))

    def test_quiet_middle_never_uploaded(self):
        self.cfg["client_chunk_seconds"] = 45
        self.start(TONE * 30 + bytes(55 * 32000) + TONE * 10)
        self.finish()
        self.assertEqual(len(self.uploaded_pcm()), 2)
        self.assertTrue(all(capture.voiced_frames(p, 200) for p in self.uploaded_pcm()))

    def test_silent_prefix_keeps_internal_edge_and_chunk_retry(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.side_effect = [OSError(), "last"]
        pcm = bytes(46*32000) + TONE
        self.start(pcm)
        self.finish()
        self.assertEqual(self.sent, [("last", 21)])
        a, retry = self.uploaded_pcm()
        self.assertTrue(a == retry == pcm[capture.quiet_cut(pcm[:45*32000]):])

    def test_empty_first_part_does_not_retry(self):
        self.cfg["client_chunk_seconds"] = 45
        self.api.transcribe.side_effect = ["", "one", "two"]
        self.start(TONE * 50)
        self.finish()
        self.assertEqual(self.api.transcribe.call_count, 2)
        self.assertEqual(self.sent, [("one", 21)])
        self.assertNotIn("retries=1", self.log())

    def test_retained_before_long_upload_failure(self):
        self.cfg["keep_audio"] = True
        seen = []
        def fail(audio):
            seen.append([p.read_bytes() == audio for p in self.home.glob("*.wav")])
            raise OSError()
        self.api.transcribe.side_effect = fail
        self.start(TONE * 100)
        self.finish()
        self.assertEqual(seen, [[True]])
        self.assertEqual(len(list(self.home.glob("*.wav"))), 1)
        self.assertFalse(self.sent)

    def test_retained_even_if_prefix_still_blocked(self):
        self.cfg.update(keep_audio=True, client_chunk_seconds=45)
        release = threading.Event()
        self.addCleanup(release.set)
        def block(audio):
            release.wait(3)
            raise OSError()
        self.api.transcribe.side_effect = block
        self.start(TONE * 50)
        until(lambda: self.api.transcribe.called)
        self.assertFalse(list(self.home.glob("*.wav")))
        self.e.emit("stop")
        until(lambda: bool(list(self.home.glob("*.wav"))), 1)
        self.assertTrue(voice.read_wav(str(next(self.home.glob("*.wav")))) == TONE * 50)
        release.set()
        until(lambda: not self.e.busy)
        self.assertFalse(self.sent)
        self.assertEqual(len(list(self.home.glob("*.wav"))), 1)

    def test_exception_after_busy_recovers(self):
        self.start(TONE)
        with patch("capture.voiced_frames", side_effect=RuntimeError()):
            self.e.emit("stop")
            until(lambda: ("Control failure", True) in self.ui)
        self.assertFalse(self.e.busy)
        self.assertFalse(self.e.recording)
        self.assertFalse(self.api.transcribe.called)
        self.start(TONE)
        self.finish()
        self.assertEqual(self.sent, [("result", 21)])
