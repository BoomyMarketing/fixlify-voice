"""Paste with focus and clipboard ownership checks, outside the hook."""
import ctypes as C
import os
import time

from .win32 import Input, KeyboardInput, OUR_INPUT, api

CF_UNICODETEXT = 13
TEXT_FORMATS = {1, 7, CF_UNICODETEXT, 16}  # ANSI, OEM, Unicode and CF_LOCALE
PASTE_GRACE = .5
KEYUP = 2
UNICODE = 4


class Native:
    def __init__(self, win=api, alive=lambda: True):
        self.win = win
        self.alive = alive

    def focus(self):
        hwnd = self.win.GetForegroundWindow()
        pid = C.c_ulong()
        if (hwnd and self.win.GetWindowThreadProcessId(hwnd, C.byref(pid))
                and pid.value and pid.value != os.getpid()):
            return hwnd
        return None

    def modifiers_clear(self):
        return not any(self.win.GetAsyncKeyState(vk) & 0x8000 for vk in (16, 17, 18, 91, 92))

    def _open(self, hwnd, attempts):
        for n in range(attempts):
            if n:
                time.sleep(.008)
            if self.win.OpenClipboard(hwnd):
                return True
        return False

    def _allocate(self, source, size):
        w = self.win
        h = w.GlobalAlloc(0x42, size)  # GMEM_MOVEABLE | GMEM_ZEROINIT
        if not h:
            return None
        address = w.GlobalLock(h)
        if not address:
            w.GlobalFree(h)
            return None
        try:
            C.memmove(address, source, size)
        finally:
            w.GlobalUnlock(h)
        return h

    def _snapshot(self, saved):
        w = self.win
        # GetClipboardData can force expensive delayed rendering and create
        # synthesized formats. Decide eligibility before requesting any data.
        formats = []
        fmt = 0
        while True:
            C.set_last_error(0)
            fmt = w.EnumClipboardFormats(fmt)
            if not fmt:
                if C.get_last_error():
                    return False
                break
            if fmt not in TEXT_FORMATS or fmt in formats:
                return False
            formats.append(fmt)
        budget = 4 * 1024 * 1024
        for fmt in formats:
            src = w.GetClipboardData(fmt)
            size = w.GlobalSize(src) if src else 0
            if not 0 < size <= budget:
                return False
            address = w.GlobalLock(src)
            if not address:
                return False
            try:
                clone = self._allocate(address, size)
                if not clone:
                    return False
                saved.append((fmt, clone))
            finally:
                w.GlobalUnlock(src)
            budget -= size
        return True

    def _discard(self, saved):
        while saved:
            self.win.GlobalFree(saved.pop()[1])

    def _publish(self, saved):
        ok = True
        for fmt, block in saved:
            if not self.win.SetClipboardData(fmt, block):
                self.win.GlobalFree(block)
                ok = False
        saved.clear()
        return ok

    def save_set(self, hwnd, text):
        data = (text + "\0").encode("utf-16le")
        w = self.win
        marker = w.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
        if not hwnd or not marker or not self._open(hwnd, 4):
            return None
        saved = []
        block = exclusion = None
        try:
            if not w.GetClipboardSequenceNumber() or not self._snapshot(saved):
                return None
            block = self._allocate(data, len(data))
            exclusion = self._allocate(b"\x01\0\0\0", 4)
            if not block or not exclusion or not w.EmptyClipboard():
                return None
            if not w.SetClipboardData(marker, exclusion):
                self._publish(saved)
                return None
            exclusion = None
            if not w.SetClipboardData(CF_UNICODETEXT, block):
                w.EmptyClipboard()
                self._publish(saved)
                return None
            block = None  # Ownership transferred to Windows.
            token = (w.GetClipboardSequenceNumber(), saved)
            saved = []
            return token
        finally:
            w.CloseClipboard()
            if block:
                w.GlobalFree(block)
            if exclusion:
                w.GlobalFree(exclusion)
            self._discard(saved)

    def unchanged(self, token):
        return bool(token[0]) and self.win.GetClipboardSequenceNumber() == token[0]

    def restore(self, hwnd, token):
        saved = token[1]
        try:
            if not self._open(hwnd, 40):
                return False
            try:
                if not self.unchanged(token):
                    return True  # Never overwrite a newer copy.
                return bool(self.win.EmptyClipboard()) and self._publish(saved)
            finally:
                self.win.CloseClipboard()
        finally:
            self._discard(saved)

    def _send(self, strokes):
        array = (Input * len(strokes))()
        for item, (vk, scan, flags) in zip(array, strokes):
            item.type = 1  # INPUT_KEYBOARD
            item.ki = KeyboardInput(vk, scan, flags, 0, OUR_INPUT)
        return self.win.SendInput(len(array), array, C.sizeof(Input))

    def send_paste(self):
        ctrl, v = (self.win.MapVirtualKeyW(vk, 0) for vk in (17, 86))
        keys = [(17, ctrl, 0), (86, v, 0), (86, v, KEYUP), (17, ctrl, KEYUP)]
        count = self._send(keys)
        if 0 < count < 4:
            # Release only keys inserted but not yet released. Never replay V.
            releases = keys[2:] if count == 2 else keys[3:]
            if self._send(releases) < len(releases):
                self._send(keys[3:])
            if count >= 2:  # V down may already have queued a paste.
                time.sleep(PASTE_GRACE)
        return count == 4

    def type_text(self, text, target):
        units = memoryview(text.encode("utf-16le")).cast("H")
        start = 0
        while start < len(units):
            end = min(start + 64, len(units))
            if 0xD800 <= units[end - 1] <= 0xDBFF:
                end -= 1
            strokes = [(0, code, flags) for code in units[start:end]
                       for flags in (UNICODE, UNICODE | KEYUP)]
            if not self.alive() or not self.modifiers_clear() or self.focus() != target:
                return False
            sent = self._send(strokes)
            if sent != len(strokes):
                if sent % 2:
                    self._send([strokes[sent]])
                return False
            start = end
        return True


def paste(text, hwnd, target, backend=None, alive=lambda: True):
    """False indicates unconfirmed delivery or restore. Never replay automatically."""
    if not text.strip() or "\0" in text or not target:
        return False
    io = backend or Native(alive=alive)
    try:
        # The owner may release Space first and continue holding a modifier.
        # Neither release nor commandeer a physical modifier.
        deadline = time.monotonic() + 1.5
        while not io.modifiers_clear():
            if not alive() or time.monotonic() >= deadline or io.focus() != target:
                return False
            time.sleep(.01)
        if not alive() or io.focus() != target:
            return False
        token = io.save_set(hwnd, text)
        if token is None:
            return alive() and io.focus() == target and io.modifiers_clear() and io.type_text(text, target)
        try:
            sent = (alive() and io.unchanged(token) and io.modifiers_clear()
                    and io.focus() == target and io.send_paste())
            if sent:
                time.sleep(PASTE_GRACE)
        finally:
            restored = io.restore(hwnd, token)
        return bool(sent and restored)
    except (OSError, ValueError, UnicodeError):
        return False
