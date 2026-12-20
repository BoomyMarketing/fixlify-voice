"""Push-to-talk state machine. Only the hook thread mutates its key state."""
import ctypes as C
from ctypes import wintypes as W
import os
import threading
import time

from .win32 import HOOKPROC, OUR_INPUT, KeyboardData, api

MOD = {16: "shift", 160: "shift", 161: "shift",
       17: "ctrl", 162: "ctrl", 163: "ctrl",
       18: "alt", 164: "alt", 165: "alt", 91: "win", 92: "win"}
TRIGGERS = {"space": 32, **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
            **{f"f{n}": 111 + n for n in range(1, 25)}}
ESC = 27


def parse_hotkey(value):
    if not isinstance(value, str) or not value.isascii():
        raise ValueError("Invalid hotkey")
    *mods, key = [part.strip().lower() for part in value.split("+")]
    if (not mods or len(set(mods)) != len(mods) or not set(mods) <= {"ctrl", "shift"}
            or key not in TRIGGERS):
        raise ValueError("Invalid hotkey")
    return frozenset(mods), TRIGGERS[key]


class Keys:
    def __init__(self, hotkey, emit, recording=lambda: False):
        self.mods, self.trigger = parse_hotkey(hotkey)
        self.emit = emit
        self.recording = recording
        self.injected = os.getenv("FIXLIFY_VOICE_ACCEPT_INJECTED") == "1"
        self.down = set()
        self.missing = set()
        self.eaten = set()
        self.active = False

    def reset(self):
        # If still held, continue swallowing trigger repeats and its eventual release.
        self.active = False

    def event(self, vk, down, injected=False, already_down=False):
        if injected and not self.injected:
            return False
        if vk not in MOD and vk != self.trigger and vk != ESC:
            return False
        self.missing.discard(vk)
        if not down:
            return self._release(vk, lost=False)
        if vk == self.trigger and already_down:
            # An earlier down reached the app. Preserve its repeat/up pair,
            # even if we missed a release from an older swallowed press.
            if vk in self.eaten:
                self._release(vk, lost=True)
            self.down.add(vk)
            return False
        if vk in self.down:
            return vk in self.eaten
        self.down.add(vk)
        if vk == self.trigger and self.mods == {MOD[k] for k in self.down if k in MOD}:
            self.eaten.add(vk)
            self.active = True
            self.emit("start")
            return True
        if vk == ESC and (self.active or self.recording()):
            self.eaten.add(vk)
            self.active = False
            self.emit("cancel")
            return True
        return False

    def _release(self, vk, lost):
        was_down = vk in self.down
        self.down.discard(vk)
        swallow = vk in self.eaten
        self.eaten.discard(vk)
        if self.active and was_down and (vk == self.trigger or MOD.get(vk) in self.mods):
            self.active = False
            self.emit("lost" if lost else "stop")
        return swallow

    def check_held(self, is_down):
        # A missed release must not submit an accidental recording. Require two
        # misses to allow for a queued real key-up at the time of a timer tick.
        # A swallowed down event never reaches the asynchronous key state.
        # Keep its repeat/release suppression until an actual up arrives.
        missing = {k for k in self.down - self.eaten if not is_down(k)}
        for vk in self.missing & missing:
            self._release(vk, lost=True)
        self.missing = missing


class Hook:
    def __init__(self, hotkey, emit, recording=lambda: False):
        self.keys = Keys(hotkey, emit, recording)
        self._outage = False
        self.ready = threading.Event()
        self._quit = threading.Event()
        self._reset = threading.Event()
        self._thread = threading.Thread(target=self._run, name="keyboard", daemon=True)
        self._proc = HOOKPROC(self._callback)

    def start(self):
        self._thread.start()

    def reset(self):
        self._reset.set()

    def close(self):
        self._quit.set()
        if self._thread.ident is not None and self._thread is not threading.current_thread():
            self._thread.join(1)

    def _check_reset(self):
        if self._reset.is_set():
            self._reset.clear()
            self.keys.reset()

    def _callback(self, code, message, data):
        if code == 0 and not self._quit.is_set():  # HC_ACTION
            try:
                self._check_reset()
                key = KeyboardData.from_address(data)
                if key.extra != OUR_INPUT and message in (0x100, 0x101, 0x104, 0x105):
                    down = message in (0x100, 0x104)  # WM_KEYDOWN, WM_SYSKEYDOWN
                    held = down and key.vkCode == self.keys.trigger and bool(
                        api.GetAsyncKeyState(key.vkCode) & 0x8000)
                    if self.keys.event(key.vkCode, down, bool(key.flags & 0x10), held):
                        return 1
            except Exception:
                self.keys.reset()
                self.keys.emit("fault")
        return api.CallNextHookEx(None, code, message, data)

    def _run(self):
        while not self._quit.is_set():
            try:
                self._pump()
            except Exception:
                self.ready.clear()
                self.keys.reset()
                if not self._outage:
                    self._outage = True
                    self.keys.emit("fault")
                self._quit.wait(2)

    def _pump(self):
        module = api.GetModuleHandleW(None)
        timer = api.SetTimer(None, 0, 250, None)
        if not timer:
            raise C.WinError(C.get_last_error())
        handle = None
        try:
            msg = W.MSG()
            refresh = 0
            while not self._quit.is_set():
                self._check_reset()
                now = time.monotonic()
                # Windows can drop low-level hooks without notification. Rotate
                # periodically, installing the replacement before unhooking.
                if now >= refresh:
                    new = api.SetWindowsHookExW(13, self._proc, module, 0)
                    if not new:
                        raise C.WinError(C.get_last_error())
                    if handle:
                        api.UnhookWindowsHookEx(handle)
                    handle = new
                    self._outage = False
                    self.ready.set()
                    refresh = now + 10
                if api.GetMessageW(C.byref(msg), None, 0, 0) <= 0:
                    raise OSError("Keyboard pump stopped")
                if msg.message == 0x113:  # WM_TIMER
                    self.keys.check_held(lambda vk: api.GetAsyncKeyState(vk) & 0x8000)
        finally:
            self.ready.clear()
            if handle:
                api.UnhookWindowsHookEx(handle)
            api.KillTimer(None, timer)
