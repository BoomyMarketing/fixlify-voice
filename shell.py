"""Windows tray host and non-activating GDI feedback window."""
import ctypes as C
from ctypes import wintypes as W
from contextlib import contextmanager
import math
from pathlib import Path
import struct
import os
import subprocess
import time

from voice import NAME, LOG

D, I, H, S = W.DWORD, C.c_int, C.c_void_p, C.c_wchar_p
WP, LP = C.c_size_t, C.c_ssize_t
Message = W.MSG
Proc = C.WINFUNCTYPE(LP, H, D, WP, LP)


class WindowClass(C.Structure):
    _fields_ = [("style", D), ("proc", Proc), ("classExtra", I), ("windowExtra", I),
                ("instance", H), ("icon", H), ("cursor", H), ("brush", H),
                ("menu", S), ("name", S)]


class Notify(C.Structure):
    _fields_ = [("size", D), ("window", H), ("id", D), ("flags", D),
                ("callback", D), ("icon", H), ("tip", C.c_wchar*128),
                ("state", D), ("mask", D), ("info", C.c_wchar*256),
                ("version", D), ("title", C.c_wchar*64), ("infoflags", D),
                ("guid", C.c_byte*16), ("balloon", H)]


def bind(dll, name, result, *args):
    f = getattr(dll, name)
    f.argtypes, f.restype = args, result
    return f


k, u, g, sh = [C.WinDLL(name, use_last_error=True)
                for name in ("kernel32", "user32", "gdi32", "shell32")]
bind(k, "CreateMutexW", H, H, I, S)
bind(k, "CloseHandle", I, H)
bind(k, "GetModuleHandleW", H, S)
bind(u, "SetProcessDPIAware", I)
bind(u, "RegisterClassW", W.ATOM, C.POINTER(WindowClass))
bind(u, "UnregisterClassW", I, S, H)
bind(u, "RegisterWindowMessageW", D, S)
bind(u, "CreateWindowExW", H, D, S, S, D, I, I, I, I, H, H, H, H)
bind(u, "DefWindowProcW", LP, H, D, WP, LP)
bind(u, "DestroyWindow", I, H)
bind(u, "GetMessageW", I, C.POINTER(Message), H, D, D)
bind(u, "TranslateMessage", I, C.POINTER(Message))
bind(u, "DispatchMessageW", LP, C.POINTER(Message))
bind(u, "PostMessageW", I, H, D, WP, LP)
bind(u, "PostQuitMessage", None, I)
bind(u, "GetForegroundWindow", H)
bind(u, "SetForegroundWindow", I, H)
bind(u, "SetTimer", WP, H, WP, D, H)
bind(u, "KillTimer", I, H, WP)
bind(u, "SetLayeredWindowAttributes", I, H, D, W.BYTE, D)
bind(u, "ShowWindow", I, H, I)
bind(u, "SetWindowPos", I, H, H, I, I, I, I, D)
bind(u, "SystemParametersInfoW", I, D, D, H, D)
bind(u, "CreatePopupMenu", H)
bind(u, "DestroyMenu", I, H)
bind(u, "AppendMenuW", I, H, D, WP, S)
bind(u, "TrackPopupMenu", I, H, D, I, I, I, H, H)
bind(u, "GetCursorPos", I, C.POINTER(W.POINT))
bind(u, "CreateIconFromResourceEx", H, H, D, I, D, I, I, D)
bind(u, "UpdateLayeredWindow", I, H, H, H, H, H, H, D, H, D)
bind(g, "CreateDIBSection", H, H, H, D, C.POINTER(H), H, D)
bind(u, "DestroyIcon", I, H)
bind(u, "GetDC", H, H)
bind(u, "ReleaseDC", I, H, H)
bind(u, "FillRect", I, H, C.POINTER(W.RECT), H)
bind(u, "DrawTextW", I, H, S, I, C.POINTER(W.RECT), D)
bind(g, "CreateCompatibleDC", H, H)
bind(g, "CreateCompatibleBitmap", H, H, I, I)
bind(g, "SelectObject", H, H, H)
bind(g, "GetStockObject", H, I)
bind(g, "DeleteDC", I, H)
bind(g, "DeleteObject", I, H)
bind(g, "SetBkMode", I, H, I)
bind(g, "SetTextColor", D, H, D)
bind(g, "SetDCBrushColor", D, H, D)
bind(g, "RoundRect", I, H, I, I, I, I, I, I)
bind(g, "CreateFontW", H, I, I, I, I, I, D, D, D, D, D, D, D, D, S)
bind(g, "BitBlt", I, H, I, I, I, I, H, I, I, D)
notify = bind(sh, "Shell_NotifyIconW", I, D, C.POINTER(Notify))

TRAY, UPDATE, TIMER = 0x8001, 0x8002, 0x113
WIDTH, HEIGHT = 238, 42
KEY = 0xFF00FF
SIZE, FRAMES = 78, 72
FRAME_BYTES = SIZE * SIZE * 4
WAVE = ((100, 222, 255), (130, 231, 255), (169, 236, 255), (219, 246, 255),
        (255, 255, 255), (233, 218, 255), (221, 175, 255), (238, 157, 255), (255, 149, 215))


def checked(value):
    if not value:
        raise C.WinError(C.get_last_error())
    return value


@contextmanager
def singleton():
    C.set_last_error(0)
    handle = checked(k.CreateMutexW(None, False, "Local\\" + NAME))
    try:
        yield C.get_last_error() != 183
    finally:
        k.CloseHandle(handle)


def artwork():
    data = Path(__file__).with_name("orb.dat").read_bytes()
    split = 2 * FRAMES * FRAME_BYTES
    if not data[split:].startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid orb artwork")
    return memoryview(data)[:split], data[split:]


def mic_icon(png):
    return checked(u.CreateIconFromResourceEx(png, len(png), True, 0x30000, 32, 32, 0))


def orb_frame(frames, now, wave, level):
    # Packed premultiplied BGRA. Only the opaque center receives the RMS trace.
    index = int(now * 25) % FRAMES
    if level is None:
        index += FRAMES
    pixels = bytearray(frames[index*FRAME_BYTES:(index+1)*FRAME_BYTES])
    if level is None:
        return pixels
    sample = math.sqrt(min(1., max(0., level)))
    last = wave[-1]
    wave.pop(0)
    wave.append(last + (sample-last) * (.8 if sample > last else .48))
    for i, (red, green, blue) in enumerate(WAVE):
        half = 1 + round(wave[i] * 11)
        line = bytes((blue, green, red, 255)) * 2
        for y in range(39-half, 39+half):
            offset = 4 * (y*SIZE + 22 + i*4)
            pixels[offset:offset+8] = line
    return pixels


class Desktop:
    def __init__(self, home):
        self.home = home
        self.controller = None
        self.hwnd = self.pill = self.font = self.icon = None
        self.orb = self.frames = None
        self.tray = None
        self.visible = False
        self.pending = ("Ready", False)
        self.label, self.error = self.pending
        self.deadline = 0
        self.wave = [0.] * len(WAVE)
        self.instance = checked(k.GetModuleHandleW(None))
        self.callback = Proc(self._proc)
        self.created = checked(u.RegisterWindowMessageW("TaskbarCreated"))

    def open(self):
        u.SetProcessDPIAware()
        wc = WindowClass(0, self.callback, 0, 0, self.instance, None, None, None, None, NAME)
        checked(u.RegisterClassW(C.byref(wc)))

        def window(ex):
            return checked(u.CreateWindowExW(ex, NAME, NAME, 0x80000000,
                                             0, 0, WIDTH, HEIGHT, None, None, self.instance, None))
        self.hwnd = window(0x80)  # hidden tray and clipboard owner
        overlay = 0x08000000 | 0x80000 | 0x80 | 0x20 | 8
        self.pill = window(overlay)
        # Per-pixel alpha needs its own layered surface without a color key.
        self.orb = window(overlay)
        checked(u.SetLayeredWindowAttributes(self.pill, KEY, 255, 1))
        self.font = checked(g.CreateFontW(-16, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 4, 0, "Segoe UI"))
        self.frames, png = artwork()
        self.icon = mic_icon(png)
        self.tray = Notify(C.sizeof(Notify), self.hwnd, 1, 7, TRAY, self.icon, NAME)
        self._add_tray()

    def _add_tray(self):
        if notify(0, C.byref(self.tray)):
            u.KillTimer(self.hwnd, 2)
        else:
            checked(u.SetTimer(self.hwnd, 2, 3000, None))

    def close(self):
        if self.tray:
            notify(2, C.byref(self.tray))
        if self.icon:
            u.DestroyIcon(self.icon)
        if self.font:
            g.DeleteObject(self.font)
        for handle in (self.orb, self.pill, self.hwnd):
            if handle:
                u.DestroyWindow(handle)
        u.UnregisterClassW(NAME, self.instance)

    def show(self, label, error=False):
        self.pending = label, error
        u.PostMessageW(self.hwnd, UPDATE, 0, 0)

    def _display(self):
        self._present(*self.pending)

    def _present(self, label, error):
        self.label, self.error = label, error
        self.wave = [0.] * len(WAVE)
        live = self.label in ("Recording", "Transcribing")
        self.deadline = 0 if live else time.monotonic() + (3 if self.error else 1.1)
        self.visible = True
        checked(u.SetTimer(self.hwnd, 1, 40 if live else 100, None))
        self._position(live)
        self._draw()

    def _position(self, live):
        target, hidden = (self.orb, self.pill) if live else (self.pill, self.orb)
        width, height = (SIZE, SIZE) if live else (WIDTH, HEIGHT)
        u.ShowWindow(hidden, 0)
        rect = W.RECT()
        checked(u.SystemParametersInfoW(48, 0, C.byref(rect), 0))  # SPI_GETWORKAREA
        checked(u.SetWindowPos(target, -1, (rect.left+rect.right-width)//2,
                               rect.bottom-height-24, width, height, 0x10 | 0x40))

    def _draw_orb(self):
        level = self.controller.ring.level if self.label == "Recording" else None
        pixels = orb_frame(self.frames, time.monotonic(), self.wave, level)
        dc = checked(g.CreateCompatibleDC(None))
        bitmap = old = None
        try:
            bits = H()
            header = struct.pack("<IiiHHIIiiII", 40, SIZE, -SIZE, 1, 32, 0, 0, 0, 0, 0, 0)
            bitmap = checked(g.CreateDIBSection(dc, header, 0, C.byref(bits), None, 0))
            old = checked(g.SelectObject(dc, bitmap))
            C.memmove(bits, (C.c_byte * FRAME_BYTES).from_buffer(pixels), FRAME_BYTES)
            size, origin = W.SIZE(SIZE, SIZE), W.POINT()
            blend = (W.BYTE * 4)(0, 0, 255, 1)  # AC_SRC_OVER, AC_SRC_ALPHA
            checked(u.UpdateLayeredWindow(self.orb, None, None, C.byref(size), dc,
                                          C.byref(origin), 0, C.byref(blend), 2))
        finally:
            if old:
                g.SelectObject(dc, old)
            if bitmap:
                g.DeleteObject(bitmap)
            g.DeleteDC(dc)

    def _draw(self):
        if self.deadline and time.monotonic() >= self.deadline:
            if self.label == "Busy" and self.controller.busy:
                self._present("Transcribing", False)
                return
            # A transient result can temporarily cover an ongoing outage.
            if not self.controller.hook.ready.is_set():
                outage = "Input reset"
            elif not self.controller.mic.ready.is_set():
                outage = "Mic reconnecting"
            else:
                self.visible = False
                u.KillTimer(self.hwnd, 1)
                u.ShowWindow(self.pill, 0)
                return
            if self.label == outage:
                return
            self.label, self.error = outage, True
        if self.label in ('Recording', 'Transcribing'):
            self._draw_orb()
            return
        dst = checked(u.GetDC(self.pill))
        dc = bitmap = old = None
        try:
            dc = checked(g.CreateCompatibleDC(dst))
            bitmap = checked(g.CreateCompatibleBitmap(dst, WIDTH, HEIGHT))
            old = checked(g.SelectObject(dc, bitmap))
            self._paint(dc, time.monotonic())
            checked(g.BitBlt(dst, 0, 0, WIDTH, HEIGHT, dc, 0, 0, 0xCC0020))
        finally:
            if old:
                g.SelectObject(dc, old)
            if bitmap:
                g.DeleteObject(bitmap)
            if dc:
                g.DeleteDC(dc)
            u.ReleaseDC(self.pill, dst)

    def _paint(self, dc, now):
        brush = g.GetStockObject(18)
        g.SelectObject(dc, brush)
        g.SelectObject(dc, g.GetStockObject(8))  # NULL_PEN
        g.SetDCBrushColor(dc, KEY)
        u.FillRect(dc, C.byref(W.RECT(0, 0, WIDTH, HEIGHT)), brush)

        def shape(color, x, y, w, h, diameter=30):
            g.SetDCBrushColor(dc, color)
            if min(w, h) <= 4 or diameter == 1:
                u.FillRect(dc, C.byref(W.RECT(x, y, x+w, y+h)), brush)
            else:
                radius = min(diameter, w, h)
                g.RoundRect(dc, x, y, x+w+1, y+h+1, radius, radius)

        cyan, violet, coral = 0xF5DF48, 0xFF87B7, 0x938BFF
        shape(0x6960AC if self.error else 0xA36849, 0, 0, WIDTH, HEIGHT, HEIGHT)
        shape(0x2B192D if self.error else 0x321B10, 1, 1, WIDTH-2, HEIGHT-2, HEIGHT-2)
        left, right = 42, WIDTH-12
        if self.error:
            left, right = 37, WIDTH-7
            shape(coral, 8, 8, 26, 26)
            shape(0x28142A, 19, 13, 4, 10)
            shape(0x28142A, 19, 26, 4, 4)
        elif self.label in ("Ready", "Done"):
            shape(0x623620, 7, 7, 28, 28)
            for i in range(5):
                shape(cyan, 13+i, 20+i, 3, 3)
            for i in range(10):
                shape(cyan, 17+i, 24-i, 3, 3)
            right = WIDTH-32
        else:
            shape(0x603727, 8, 8, 26, 26)
            for i, height in enumerate((8, 16, 11)):
                shape((cyan, 0xFFFFFF, violet)[i], 14+i*5, 21-height//2, 3, height)
        g.SetBkMode(dc, 1)
        g.SelectObject(dc, self.font)
        g.SetTextColor(dc, 0xD5D2FF if self.error else 0xFFF9F6)
        area = W.RECT(left, 0, right, HEIGHT)
        u.DrawTextW(dc, self.label, -1, C.byref(area), 0x8825)  # centered, ellipsis

    def _menu(self):
        menu = checked(u.CreatePopupMenu())
        try:
            for index, title in enumerate(("Status", "Open log", "Open settings file", "Quit"), 1):
                checked(u.AppendMenuW(menu, 0, index, title))
            p = W.POINT()
            checked(u.GetCursorPos(C.byref(p)))
            u.SetForegroundWindow(self.hwnd)  # only on explicit tray interaction
            choice = u.TrackPopupMenu(menu, 0x182, p.x, p.y, 0, self.hwnd, None)
            u.PostMessageW(self.hwnd, 0, 0, 0)
        finally:
            u.DestroyMenu(menu)
        if choice == 1:
            if self.controller.busy or self.controller.recording:
                return
            status = self.controller.status()
            self.show(status, status != "Ready")
        elif choice in (2, 3):
            path = self.home/("log.txt" if choice == 2 else "settings.json")
            subprocess.Popen([os.path.join(os.environ["SystemRoot"], "System32", "notepad.exe"), str(path)])
        elif choice == 4:
            u.PostQuitMessage(0)

    def _proc(self, hwnd, msg, w, l):
        try:
            if hwnd == self.hwnd:
                if msg == UPDATE:
                    self._display()
                elif msg == self.created or (msg == TIMER and w == 2):
                    self._add_tray()
                elif msg == TIMER and w == 1 and self.visible:
                    self._draw()
                elif msg == TRAY and l in (0x205, 0x202):
                    self._menu()
                elif msg == 0x219 and w in (7, 0x8000, 0x8004) and self.controller:
                    # Reset the same timer for each arrival/removal in a burst.
                    checked(u.SetTimer(self.hwnd, 3, 1000, None))
                elif msg == TIMER and w == 3 and self.controller:
                    u.KillTimer(self.hwnd, 3)
                    self.controller.emit("device")
                elif msg == 0x10:
                    u.PostQuitMessage(0)
                else:
                    return u.DefWindowProcW(hwnd, msg, w, l)
                return 0
            if msg == 0x84 and hwnd in (self.pill, self.orb):
                return -1  # HTTRANSPARENT
            return u.DefWindowProcW(hwnd, msg, w, l)
        except Exception:
            LOG.warning("window operation failed")
            return 0

    def loop(self):
        msg = Message()
        while True:
            result = u.GetMessageW(C.byref(msg), None, 0, 0)
            if result == -1:
                raise C.WinError(C.get_last_error())
            if not result:
                return
            u.TranslateMessage(C.byref(msg))
            u.DispatchMessageW(C.byref(msg))
