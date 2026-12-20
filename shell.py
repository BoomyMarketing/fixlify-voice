"""Windows tray host and non-activating GDI feedback window."""
import ctypes as C
from ctypes import wintypes as W
from contextlib import contextmanager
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
bind(u, "CreateIcon", H, H, I, I, C.c_ubyte, C.c_ubyte, H, H)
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


def mic_icon(instance):
    # Monochrome AND and XOR masks, black outline and white microphone.
    pixels = {(x, y) for y in range(32) for x in range(32)
              if ((x-15)**2 + (y-min(15, max(7, y)))**2 <= 16
                  or 64 <= (x-15)**2 + (y-min(y, 15))**2 <= 100 and y >= 12
                  or 14 <= x <= 16 and 24 <= y <= 28 or 9 <= x <= 21 and 27 <= y <= 28)}
    rim = {(x+a,y+b) for x,y in pixels for a in (-1,0,1) for b in (-1,0,1)}

    def mask(points, invert=False):
        bits = bytearray(128)
        for x,y in points:
            bits[y*4 + x//8] |= 128 >> (x % 8)
        return bytes(b ^ (255 if invert else 0) for b in bits)

    return checked(u.CreateIcon(instance, 32, 32, 1, 1, mask(rim, True), mask(pixels)))


class Desktop:
    def __init__(self, home):
        self.home = home
        self.controller = None
        self.hwnd = self.pill = self.font = self.icon = None
        self.tray = None
        self.visible = False
        self.pending = ("Ready", False)
        self.label, self.error = self.pending
        self.deadline = 0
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
        self.pill = window(0x08000000 | 0x80000 | 0x80 | 0x20 | 8)
        checked(u.SetLayeredWindowAttributes(self.pill, KEY, 255, 1))
        self.font = checked(g.CreateFontW(-17, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 4, 0, "Segoe UI"))
        self.icon = mic_icon(self.instance)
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
        for handle in (self.pill, self.hwnd):
            if handle:
                u.DestroyWindow(handle)
        u.UnregisterClassW(NAME, self.instance)

    def show(self, label, error=False):
        self.pending = label, error
        u.PostMessageW(self.hwnd, UPDATE, 0, 0)

    def _display(self):
        self.label, self.error = self.pending
        live = self.label in ("Recording", "Transcribing")
        self.deadline = 0 if live else time.monotonic() + (3 if self.error else 1.1)
        rect = W.RECT()
        checked(u.SystemParametersInfoW(48, 0, C.byref(rect), 0))  # SPI_GETWORKAREA
        checked(u.SetWindowPos(self.pill, -1, (rect.left+rect.right-WIDTH)//2,
                               rect.bottom-HEIGHT-24, WIDTH, HEIGHT, 0x10 | 0x40))
        self.visible = True
        checked(u.SetTimer(self.hwnd, 1, 50 if live else 100, None))
        self._draw()

    def _draw(self):
        if self.deadline and time.monotonic() >= self.deadline:
            if self.label == "Busy" and self.controller.busy:
                self.label, self.deadline = "Transcribing", 0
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
        dst = checked(u.GetDC(self.pill))
        dc = bitmap = old = None
        try:
            dc = checked(g.CreateCompatibleDC(dst))
            bitmap = checked(g.CreateCompatibleBitmap(dst, WIDTH, HEIGHT))
            old = checked(g.SelectObject(dc, bitmap))
            brush = g.GetStockObject(18)
            g.SelectObject(dc, brush)
            g.SelectObject(dc, g.GetStockObject(8))  # NULL_PEN
            g.SetDCBrushColor(dc, KEY)
            u.FillRect(dc, C.byref(W.RECT(0, 0, WIDTH, HEIGHT)), brush)
            g.SetDCBrushColor(dc, 0x30241E)
            g.RoundRect(dc, 0, 0, WIDTH, HEIGHT, HEIGHT, HEIGHT)
            g.SetBkMode(dc, 1)
            g.SelectObject(dc, self.font)
            g.SetTextColor(dc, 0x8787FF if self.error else 0xFFF9F6)
            label = self.label
            area = W.RECT(8, 0, WIDTH-8, HEIGHT)
            if label == "Recording":
                g.SetDCBrushColor(dc, 0x6562FF)
                g.RoundRect(dc, 20, 15, 32, 27, 12, 12)
                area = W.RECT(37, 0, 132, HEIGHT)
                level = self.controller.ring.level
                for i in range(10):
                    x = 145 + i*7
                    h = 4 + i
                    g.SetDCBrushColor(dc, 0xCCE85C if level*10 > i else 0x584A40)
                    g.RoundRect(dc, x, 21-h, x+5, 21+h, 4, 4)
            elif label == "Transcribing":
                label += "."*(1+int(time.monotonic()*4)%3)
            u.DrawTextW(dc, label, -1, C.byref(area), 0x825)  # centered single line, no prefix
            checked(g.BitBlt(dst, 0, 0, WIDTH, HEIGHT, dc, 0, 0, 0xCC0020))
        finally:
            if old:
                g.SelectObject(dc, old)
            if bitmap:
                g.DeleteObject(bitmap)
            if dc:
                g.DeleteDC(dc)
            u.ReleaseDC(self.pill, dst)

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
            if msg == 0x84 and hwnd == self.pill:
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
