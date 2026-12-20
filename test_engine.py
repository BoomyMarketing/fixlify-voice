import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch, call
from test_voice import BASE, TONE, fake_api, local
import voice


def until(predicate, seconds=3):
    end = time.monotonic()+seconds
    while not predicate():
        if time.monotonic() > end:
            raise AssertionError("event timeout")
        time.sleep(.002)


class Runtime(unittest.TestCase):
    def setUp(self):
        from engine import Engine
        self.temp = self.enterContext(tempfile.TemporaryDirectory(dir=BASE))
        self.server = self.enterContext(local())
        api = fake_api(voice, self.server)
        self.sent, self.ui = [], []
        self.e = Engine(Path(self.temp), voice.DEFAULTS, api, lambda: 21,
                        lambda text, target: self.sent.append((text, target)) or True,
                        lambda msg, error=False: self.ui.append(msg),
                        mic=Mock(), hook=Mock())
        self.e.mic.ready.is_set.return_value = True
        self.e.start()
        self.addCleanup(self.e.close)

    def start_clip(self):
        self.e.emit("start")
        until(lambda: "Recording" in self.ui)
        self.e.frame(TONE)

    def test_submit_once(self):
        self.start_clip()
        self.e.emit("stop")
        self.e.emit("stop")
        until(lambda: "Done" in self.ui)
        self.assertEqual(self.sent, [("Привіт hola!", 21)])
        self.assertEqual(len(self.server.calls), 1)

    def test_release_keeps_tail_but_does_not_extend_short_hold(self):
        self.e.emit("start")
        until(lambda: "Recording" in self.ui)
        self.e.frame(TONE[:7680])  # 240 ms
        self.e.emit("stop")
        time.sleep(.04)
        self.e.frame(TONE[:3200])
        until(lambda: "Quiet" in self.ui)
        self.assertFalse(self.server.calls)
        self.ui.clear()
        self.start_clip()
        released = time.monotonic()
        self.e.emit("stop")
        time.sleep(.08)
        tail = b"\x00\x12"*640
        self.e.frame(tail)
        until(lambda: "Done" in self.ui)
        self.assertGreaterEqual(time.monotonic() - released, .15)
        self.assertIn(tail, self.server.calls[0][-1])

    def test_escape_from_hook_during_tail_discards(self):
        from engine import Engine
        from controls.win32 import KeyboardData
        import ctypes as C
        with patch("controls.keyboard.api") as win, patch("controls.Hook.start"):
            win.GetAsyncKeyState.return_value = win.CallNextHookEx.return_value = 0
            e = Engine(Path(self.temp), voice.DEFAULTS, Mock(), lambda: 21, Mock(),
                       lambda msg, *args: self.ui.append(msg), mic=Mock())
            def key(vk, msg=0x100):
                data = KeyboardData(vk)
                return e.hook._proc(0, msg, C.addressof(data))
            e.start()
            try:
                self.assertEqual(key(162), 0)
                self.assertEqual(key(32), 1)
                until(lambda: "Recording" in self.ui)
                e.frame(TONE)
                self.assertEqual(key(32, 0x101), 1)
                time.sleep(.04)
                self.assertEqual(key(27), 1)
                self.assertEqual(key(27, 0x101), 1)
                until(lambda: "Cancelled" in self.ui)
                time.sleep(.2)
                e.api.transcribe.assert_not_called()
            finally:
                e.close()

    def test_busy_is_visible_without_second_upload(self):
        self.e.busy = True
        self.e._handle("start")
        self.assertIn("Busy", self.ui)
        self.assertFalse(self.e.recording)
        self.assertFalse(self.server.calls)

    def test_device_burst_debounced_during_recording(self):
        import shell
        desktop = shell.Desktop.__new__(shell.Desktop)
        desktop.hwnd, desktop.created, desktop.controller = 8, 999, self.e
        self.start_clip()
        with patch.object(shell, "u") as win:
            for kind in (7, 0x8000, 0x8004):
                desktop._proc(8, 0x219, kind, 0)
            self.e.mic.reopen.assert_not_called()
            self.assertEqual(win.SetTimer.call_args_list, [call(8, 3, 1000, None)] * 3)
            desktop._proc(8, shell.TIMER, 3, 0)
            win.KillTimer.assert_called_once_with(8, 3)
        self.e.emit("stop")
        time.sleep(.04)
        self.e.mic.reopen.assert_not_called()
        until(lambda: "Done" in self.ui)
        self.e.mic.reopen.assert_called_once()
        self.assertEqual(len(self.sent), 1)

    def test_read_failure_overrides_pending_reopen(self):
        self.start_clip()
        self.e.emit("device")
        self.e.emit("stop")
        self.e.emit("mic")
        until(lambda: "Mic reconnecting" in self.ui)
        self.assertFalse(self.e.recording)
        self.e.mic.reopen.assert_not_called()
        self.assertFalse(self.server.calls)

    def test_outage_indicator_waits_for_recovery(self):
        import shell
        desktop = shell.Desktop.__new__(shell.Desktop)
        desktop.hwnd, desktop.pill, desktop.controller = 8, 9, self.e
        desktop.visible, desktop.deadline = True, 1
        with patch.object(shell, "u") as win:
            for label, device in [("Mic reconnecting", self.e.mic), ("Input reset", self.e.hook)]:
                desktop.label = label
                device.ready.is_set.return_value = False
                desktop._draw()
                win.ShowWindow.assert_not_called()
                device.ready.is_set.return_value = True
                desktop._draw()
                win.ShowWindow.assert_called_once_with(9, 0)
                win.reset_mock()

    def test_persistent_mic_loss_during_upload_survives_done(self):
        import shell
        desktop = shell.Desktop.__new__(shell.Desktop)
        desktop.hwnd, desktop.pill, desktop.controller = 8, 9, self.e
        desktop.label, desktop.deadline, desktop.visible = "Done", 1, True
        desktop.font, desktop.error = 5, False
        self.e.mic.ready.is_set.return_value = False
        with patch.object(shell, "u") as win, patch.object(shell, "g"):
            desktop._draw()
            self.assertEqual(desktop.label, "Mic reconnecting")
            self.assertTrue(desktop.error)
            win.ShowWindow.assert_not_called()
            desktop._draw()
            self.assertEqual(win.DrawTextW.call_count, 1)

    def test_cancel(self):
        self.start_clip()
        self.e.emit("cancel")
        self.e.emit("stop")
        until(lambda: "Cancelled" in self.ui)
        self.assertFalse(self.server.calls)
        self.assertFalse(self.e.recording)
        # Escape already disarmed Keys on the hook thread. A queued reset here
        # could cancel a NEW press, leaving it without a matching stop.
        self.e.hook.reset.assert_not_called()

    def test_quit_while_uploading(self):
        uploaded, release = threading.Event(), threading.Event()
        def delayed(audio):
            uploaded.set()
            release.wait(3)
            return "late"
        self.e.api.transcribe = delayed
        self.start_clip()
        self.e.emit("stop")
        self.assertTrue(uploaded.wait(2))
        self.e.stopping.set()
        release.set()
        self.e.close()
        self.assertFalse(self.sent)

    def test_no_paste_if_mic_disappeared_before_release(self):
        self.start_clip()
        self.e.mic.ready.is_set.return_value = False
        self.e.emit("stop")
        until(lambda: "Mic unavailable" in self.ui)
        self.assertFalse(self.server.calls)

    def test_fault(self):
        self.start_clip()
        self.e.emit("fault")
        self.e.emit("stop")
        until(lambda: not self.e.recording)
        self.assertFalse(self.server.calls)

    def test_cap(self):
        self.start_clip()
        for _ in range(119):
            self.e.frame(TONE)
        until(lambda: "Done" in self.ui, 6)
        self.e.emit("stop")
        self.e.hook.reset.assert_called()
        self.assertEqual(len(self.sent), 1)

    def test_failure_then_success(self):
        self.server.reply = (401, b"secret")
        self.start_clip()
        self.e.emit("stop")
        until(lambda: "API error 401" in self.ui)
        self.assertFalse(self.sent)
        self.ui.clear()
        self.server.reply = (200, b'{"text":"ok"}')
        self.start_clip()
        self.e.emit("stop")
        until(lambda: "Done" in self.ui)
        self.assertEqual(self.sent, [("ok",21)])
