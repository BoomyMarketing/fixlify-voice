"""All input and clipboard calls go to in-memory fakes."""
import ctypes as C
import unittest
from unittest.mock import patch

import controls as c


class KeyTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.keys = c.Keys("ctrl+space", self.events.append)
        self.event = self.keys.event

    def test_ctrl_release_first_and_repeat(self):
        self.assertFalse(self.event(162, True))
        self.assertTrue(self.event(32, True))
        self.assertTrue(self.event(32, True))
        self.assertFalse(self.event(162, False))
        self.assertTrue(self.event(32, True))
        self.assertTrue(self.event(32, False))
        self.assertFalse(self.event(32, True))
        self.assertEqual(self.events, ["start", "stop"])

    def test_space_release_first(self):
        self.event(163, True)
        for _ in range(2):
            self.assertTrue(self.event(32, True))
            self.assertTrue(self.event(32, False))
        self.assertFalse(self.event(163, False))
        self.assertEqual(self.events, ["start", "stop"] * 2)

    def test_escape_only_eats_cancel_pair(self):
        self.assertFalse(self.event(27, True))
        self.assertFalse(self.event(27, False))
        self.event(17, True)
        self.event(32, True)
        self.assertFalse(self.event(65, True))
        self.assertFalse(self.event(65, False))
        self.assertTrue(self.event(27, True))
        self.assertTrue(self.event(27, True))
        self.assertTrue(self.event(27, False))
        self.assertFalse(self.event(27, True))
        self.event(32, False)
        self.assertEqual(self.events, ["start", "cancel"])

    def test_ignore_injected(self):
        self.event(162, True)
        self.assertFalse(self.event(32, True, True))
        self.event(32, True)
        self.assertFalse(self.event(27, True, True))
        self.assertFalse(self.event(32, False, True))
        self.assertEqual(self.events, ["start"])

    def test_allow_injected(self):
        with patch.dict("os.environ", {"FIXLIFY_VOICE_ACCEPT_INJECTED": "1"}):
            keys = c.Keys("ctrl+shift+f5", self.events.append)
        for vk in [162, 161, 116]:
            keys.event(vk, True, True)
        keys.event(161, False, True)
        self.assertEqual(self.events, ["start", "stop"])

    def test_plain_space_repeat_cannot_arm(self):
        self.assertFalse(self.event(32, True))
        self.event(162, True)
        self.assertFalse(self.event(32, True))
        self.assertFalse(self.event(32, False))
        self.assertEqual(self.events, [])

    def test_extra_modifier(self):
        for vk in (162, 160, 32):
            self.assertFalse(self.event(vk, True))
        self.assertEqual(self.events, [])

    def test_bad_settings(self):
        for name in ("", "space", "ctrl+", "ctrl+ctrl+x", "alt+esc",
                     "ctrl+f25", "ctrl+é", "control+space", None):
            with self.assertRaises(ValueError):
                c.parse_hotkey(name)

    def test_reset_while_held(self):
        self.event(162, True)
        self.event(32, True)
        self.keys.reset()
        self.assertFalse(self.event(27, True))
        self.assertTrue(self.event(32, True))
        self.assertTrue(self.event(32, False))
        self.assertEqual(self.events, ["start"])

    def test_swallowed_trigger_never_needs_async_state(self):
        self.event(162, True)
        self.event(32, True)
        for _ in range(10):
            self.keys.check_held(lambda vk: vk == 162)
        self.assertTrue(self.event(32, False))
        self.assertEqual(self.events, ["start", "stop"])

    def test_missed_modifier_up_cancels(self):
        self.event(162, True)
        self.event(32, True)
        self.keys.check_held(lambda vk: False)
        self.assertEqual(self.events, ["start"])
        self.keys.check_held(lambda vk: False)
        self.assertEqual(self.events, ["start", "lost"])
        self.assertTrue(self.event(32, False))
        self.event(162, True)
        self.assertTrue(self.event(32, True))
        self.assertEqual(self.events[-1], "start")


class HookTests(unittest.TestCase):
    def test_callback_routes_system_injected_repeat_and_escape(self):
        from controls.win32 import KeyboardData
        with patch("controls.keyboard.api") as win:
            events = []
            hook = c.Hook("ctrl+space", events.append)
            hook.keys.injected = False
            win.CallNextHookEx.return_value = 42
            win.GetAsyncKeyState.return_value = 0

            def key(vk, msg=0x100, flags=0):
                data = KeyboardData(vk, 0, flags, 0, 0)
                return hook._proc(0, msg, C.addressof(data))

            self.assertEqual(key(162), 42)
            self.assertEqual(key(164, 0x104), 42)
            self.assertEqual(key(32, 0x104), 42)
            self.assertEqual(key(32, 0x105), 42)
            self.assertEqual(key(164, 0x105), 42)
            self.assertEqual(key(32, flags=0x10), 42)
            self.assertEqual(key(32), 1)
            self.assertEqual(key(65), 42)
            self.assertEqual(key(27, flags=0x10), 42)
            self.assertEqual(key(27), 1)
            self.assertEqual(key(27, 0x101), 1)
            self.assertEqual(key(32, 0x101), 1)
            self.assertEqual(key(27), 42)
            self.assertEqual(key(27, 0x101), 42)
            self.assertEqual(events, ["start", "cancel"])
            # First Space down reached the app during a gap in hook coverage.
            win.GetAsyncKeyState.return_value = -32768
            self.assertEqual(key(32), 42)
            self.assertEqual(key(32), 42)
            self.assertEqual(key(32, 0x101), 42)
            self.assertEqual(events, ["start", "cancel"])
            win.GetAsyncKeyState.return_value = 0
            self.assertEqual(key(32), 1)
            self.assertEqual(key(32, 0x101), 1)
            self.assertEqual(events[-2:], ["start", "stop"])

    def test_alt_shortcuts_rejected(self):
        for shortcut in ("alt+x", "Ctrl+ALT+Space", "shift+alt+f4"):
            with self.assertRaises(ValueError):
                c.parse_hotkey(shortcut)

    def test_missing_trigger_up_then_app_owned_down_cancels_stale_hold(self):
        from controls.win32 import KeyboardData
        with patch("controls.keyboard.api") as win:
            events = []
            hook = c.Hook("ctrl+space", events.append)
            win.GetAsyncKeyState.return_value = win.CallNextHookEx.return_value = 0
            ctrl, space = KeyboardData(162), KeyboardData(32)
            hook._proc(0, 0x100, C.addressof(ctrl))
            self.assertEqual(hook._proc(0, 0x100, C.addressof(space)), 1)
            # A lost up and a fresh down that reached the target in the gap.
            win.GetAsyncKeyState.return_value = 0x8000
            self.assertEqual(hook._proc(0, 0x100, C.addressof(space)), 0)
            self.assertEqual(hook._proc(0, 0x101, C.addressof(space)), 0)
            self.assertEqual(events, ["start", "lost"])

    def test_failed_install_warns_once_per_outage(self):
        with patch("controls.keyboard.api") as win, patch("controls.keyboard.time.monotonic",
                                                          side_effect=[1, 2, 3, 14]):
            events = []
            hook = c.Hook("ctrl+space", events.append)
            win.SetTimer.return_value = 1
            win.SetWindowsHookExW.side_effect = [0, 0, 123, 0]
            win.GetMessageW.return_value = 1
            def retry(delay):
                if win.SetWindowsHookExW.call_count >= 4:
                    hook._quit.set()
            with patch.object(hook._quit, "wait", side_effect=retry):
                hook._run()
            self.assertEqual(events, ["fault", "fault"])

    def test_pump_renews_hook_and_releases_both_handles(self):
        with patch("controls.keyboard.api") as win, \
                patch("controls.keyboard.time.monotonic", side_effect=[100, 111]):
            hook = c.Hook("ctrl+space", self.fail)
            win.SetTimer.return_value = 100
            win.SetWindowsHookExW.side_effect = [101, 102]
            def pump(*args):
                if win.GetMessageW.call_count == 2:
                    hook.close()
                return 1
            win.GetMessageW.side_effect = pump
            hook._pump()
            self.assertEqual([x.args[0] for x in win.UnhookWindowsHookEx.call_args_list], [101, 102])
            win.KillTimer.assert_called_once_with(None, 100)
            self.assertFalse(hook.ready.is_set())

    def test_callback_never_reenters_for_own_paste(self):
        from controls.win32 import KeyboardData, OUR_INPUT
        with patch("controls.keyboard.api") as win, \
                patch.dict("os.environ", {"FIXLIFY_VOICE_ACCEPT_INJECTED": "1"}):
            win.CallNextHookEx.return_value = 0
            events = []
            hook = c.Hook("ctrl+v", events.append)
            for vk in (162, 86):
                data = KeyboardData(vk, 0, 0x10, 0, OUR_INPUT)
                self.assertEqual(hook._proc(0, 0x100, C.addressof(data)), 0)
            self.assertEqual(events, [])


class FakeBackend:
    def __init__(self):
        self.focused = 7
        self.actions = []
        self.token = 123

    def focus(self):
        return self.focused

    def modifiers_clear(self):
        return True

    def save_set(self, hwnd, text):
        self.actions.append(("set", hwnd, text))
        return self.token

    def unchanged(self, token):
        return self.token == token

    def restore(self, hwnd, token):
        self.actions.append(("restore", hwnd, token))
        return True

    def send_paste(self):
        self.actions.append("paste")
        return True

    def type_text(self, text, target):
        self.actions.append(("type", text, target))
        return True


class PasteTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeBackend()
        self.actions = self.fake.actions

    def test_delay_before_restore(self):
        with patch("time.sleep", lambda s: self.actions.append(s)):
            self.assertTrue(c.paste("мій ", 8, 7, self.fake))
        self.assertEqual(self.actions, [("set", 8, "мій "), "paste", .5, ("restore", 8, 123)])

    def test_empty_or_wrong_target(self):
        for txt, target in [(" ", 7), ("hi", 4), ("hi", None), ("a\x00b", 7)]:
            self.assertFalse(c.paste(txt, 8, target, self.fake))
        self.assertEqual(self.actions, [])

    def test_locked_fallback(self):
        self.fake.token = None
        self.assertTrue(c.paste("🙂", 8, 7, self.fake))
        self.assertEqual(self.actions[-1], ("type", "🙂", 7))

    def test_focus_changes_or_clipboard_changes(self):
        for change in (lambda token: False, lambda token: setattr(self.fake, "focused", 3) or True):
            self.fake.unchanged = change
            self.assertFalse(c.paste("hi", 8, 7, self.fake))
            self.assertEqual(self.actions[-1], ("restore", 8, 123))
            self.assertNotIn("paste", self.actions)

    def test_failed_send_never_replays(self):
        self.fake.send_paste = lambda: False
        self.assertFalse(c.paste("hi", 8, 7, self.fake))
        self.assertEqual(self.actions, [("set", 8, "hi"), ("restore", 8, 123)])

    def test_quit_during_clipboard_access(self):
        self.assertFalse(c.paste("hi", 8, 7, self.fake, alive=lambda: not self.actions))
        self.assertEqual(self.actions, [("set", 8, "hi"), ("restore", 8, 123)])


class FakeApi:
    def RegisterClipboardFormatW(self, name):
        assert name == "ExcludeClipboardContentFromMonitorProcessing"
        return 0xc234

    def __init__(self):
        self.blocks = {}
        self.clip = {}
        self.seq = 1
        self.open = False
        self.inputs = []

    def GlobalAlloc(self, flags, size):
        block = C.create_string_buffer(size)
        handle = C.addressof(block)
        self.blocks[handle] = block
        return handle

    def GlobalFree(self, block):
        del self.blocks[block]

    def GlobalSize(self, block):
        return C.sizeof(self.blocks[block])

    def GlobalLock(self, block):
        return C.addressof(self.blocks[block])

    def GlobalUnlock(self, block):
        pass

    def OpenClipboard(self, hwnd):
        assert not self.open and hwnd
        self.open = True
        return True

    def CloseClipboard(self):
        self.open = False
        return True

    def EnumClipboardFormats(self, last):
        return ([0] + list(self.clip) + [0])[([0] + list(self.clip)).index(last) + 1]

    def GetClipboardData(self, fmt):
        return self.clip.get(fmt)

    def SetClipboardData(self, fmt, block):
        self.clip[fmt] = block
        self.seq += 1
        return block

    def EmptyClipboard(self):
        for block in self.clip.values():
            self.GlobalFree(block)
        self.clip.clear()
        self.seq += 1
        return True

    def GetClipboardSequenceNumber(self):
        return self.seq

    def GetForegroundWindow(self):
        return 7

    def GetWindowThreadProcessId(self, hwnd, pid):
        pid._obj.value = 123456789
        return 2

    def MapVirtualKeyW(self, vk, kind):
        assert kind == 0
        return {17: 29, 86: 47}[vk]

    def GetAsyncKeyState(self, key):
        return 0

    def SendInput(self, count, array, size):
        assert size == 40
        self.inputs.extend((i.ki.wVk, i.ki.wScan, i.ki.dwFlags) for i in array)
        return count


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.platform = c.Native(self.api)

    def seed(self, fmt, value):
        h = self.api.GlobalAlloc(2, len(value))
        C.memmove(h, value, len(value))
        self.api.SetClipboardData(fmt, h)

    def test_multi_format_roundtrip(self):
        old = {13: "a\0".encode("utf-16le"), 1: b"a\0"}
        for k, v in old.items():
            self.seed(k, v)
        token = self.platform.save_set(8, "語")
        self.assertEqual(C.string_at(self.api.clip[13], 4), "語\0".encode("utf-16le"))
        self.assertTrue(self.platform.restore(8, token))
        self.assertEqual({k: self.api.blocks[h].raw for k, h in self.api.clip.items()}, old)
        self.assertFalse(self.api.open)
        self.assertEqual(len(self.api.blocks), 2)

    def test_external_clipboard_change_is_preserved(self):
        self.seed(13, b"a\0\0\0")
        token = self.platform.save_set(8, "b")
        self.api.EmptyClipboard()
        self.seed(13, b"c\0\0\0")
        self.platform.restore(8, token)
        self.assertEqual(len(self.api.blocks), 1)
        self.assertEqual(self.api.blocks[self.api.clip[13]].raw, b"c\0\0\0")

    def test_history_exclusion_marker(self):
        token = self.platform.save_set(8, "temporary")
        self.assertIn(0xc234, self.api.clip)
        self.platform.restore(8, token)
        self.assertEqual(self.api.clip, {})
        self.assertEqual(self.api.blocks, {})

    def test_no_clipboard_overwrite_if_privacy_format_unavailable(self):
        self.seed(13, b"a\0\0\0")
        old = dict(self.api.clip)
        self.api.RegisterClipboardFormatW = lambda name: 0
        self.assertIsNone(self.platform.save_set(8, "temporary"))
        self.assertEqual(old, self.api.clip)

    def test_bitmap_never_emptied(self):
        self.seed(2, b"x")
        old = dict(self.api.clip)
        self.assertIsNone(self.platform.save_set(8, "abc"))
        self.assertEqual(self.api.clip, old)
        self.assertEqual(len(self.api.blocks), 1)

    def test_delayed_rich_formats_force_typing_before_any_read(self):
        for fmt in (0xc300, 15, 8, 2):
            self.api.clip = {13: None, fmt: None}
            before = self.api.clip.copy()
            with patch.object(self.api, "GetClipboardData", return_value=None) as read:
                self.assertTrue(c.paste("x", 8, 7, self.platform))
                read.assert_not_called()
            self.assertEqual(self.api.clip, before)
            self.assertEqual(self.api.inputs[-2:], [(0, 120, 4), (0, 120, 6)])

    def test_synthesized_text_slow_reader_and_new_copy(self):
        self.seed(13, "old\0".encode("utf-16le"))
        def render(fmt):
            if fmt == 13:
                self.seed(1, b"old\0")
            return self.api.clip[fmt]

        seen = []
        def wait(seconds):
            if seconds >= .4:
                seen.append(self.api.blocks[self.api.clip[13]].raw)
                self.api.EmptyClipboard()
                self.seed(13, "user\0".encode("utf-16le"))

        with patch.object(self.api, "GetClipboardData", side_effect=render), patch("time.sleep", wait):
            self.assertTrue(c.paste("speech", 8, 7, self.platform))
        self.assertEqual(seen, ["speech\0".encode("utf-16le")])
        self.assertEqual(self.api.blocks[self.api.clip[13]].raw, "user\0".encode("utf-16le"))
        self.assertEqual(len(self.api.blocks), 1)

    def test_reject_own_process_or_unknown_window(self):
        import os
        def owner(hwnd, pid):
            pid._obj.value = os.getpid()
            return 1
        self.api.GetWindowThreadProcessId = owner
        self.assertFalse(self.platform.focus())
        self.api.GetWindowThreadProcessId = lambda hwnd, pid: 0
        self.assertFalse(self.platform.focus())

    def test_utf16_pairs(self):
        self.assertTrue(self.platform.type_text("🙂", 7))
        self.assertEqual(self.api.inputs, [(0, 0xd83d, 4), (0, 0xd83d, 6),
                                           (0, 0xde42, 4), (0, 0xde42, 6)])

    def test_paste_vector_and_partial_recovery(self):
        self.assertTrue(self.platform.send_paste())
        self.assertEqual(self.api.inputs, [(17, 29, 0), (86, 47, 0), (86, 47, 2), (17, 29, 2)])
        def partial(n, a, sz):
            return 2 if n == 4 else FakeApi.SendInput(self.api, n, a, sz)
        self.api.inputs.clear()
        self.api.SendInput = partial
        with patch("time.sleep") as grace:
            self.assertFalse(self.platform.send_paste())
            grace.assert_called_once_with(.5)
        self.assertEqual(self.api.inputs, [(86, 47, 2), (17, 29, 2)])
