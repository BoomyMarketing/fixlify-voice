"""Typed Win32 boundary shared by keyboard and clipboard code."""
import ctypes as C
from ctypes import wintypes as W

PTR = C.c_size_t
LPTR = C.c_ssize_t
HANDLE = W.HANDLE
HOOKPROC = C.WINFUNCTYPE(LPTR, C.c_int, PTR, LPTR)
OUR_INPUT = 0x46565854


class KeyboardData(C.Structure):
    _fields_ = [("vkCode", W.DWORD), ("scanCode", W.DWORD),
                ("flags", W.DWORD), ("time", W.DWORD), ("extra", PTR)]


class KeyboardInput(C.Structure):
    _fields_ = [("wVk", W.WORD), ("wScan", W.WORD), ("dwFlags", W.DWORD),
                ("time", W.DWORD), ("dwExtraInfo", PTR)]


class MouseInput(C.Structure):
    _fields_ = [("dx", W.LONG), ("dy", W.LONG), ("mouseData", W.DWORD),
                ("dwFlags", W.DWORD), ("time", W.DWORD), ("dwExtraInfo", PTR)]


class InputData(C.Union):
    _fields_ = [("ki", KeyboardInput), ("mi", MouseInput)]


class Input(C.Structure):
    _anonymous_ = ("data",)
    _fields_ = [("type", W.DWORD), ("data", InputData)]


class Win32:
    def __init__(self):
        user = C.WinDLL("user32", use_last_error=True)
        kernel = C.WinDLL("kernel32", use_last_error=True)

        def bind(lib, name, result, *args):
            func = getattr(lib, name)
            func.argtypes, func.restype = args, result
            setattr(self, name, func)

        bind(kernel, "GetModuleHandleW", HANDLE, W.LPCWSTR)
        bind(user, "SetWindowsHookExW", HANDLE, C.c_int, HOOKPROC, HANDLE, W.DWORD)
        bind(user, "UnhookWindowsHookEx", W.BOOL, HANDLE)
        bind(user, "CallNextHookEx", LPTR, HANDLE, C.c_int, PTR, LPTR)
        bind(user, "GetMessageW", W.BOOL, C.POINTER(W.MSG), HANDLE, W.UINT, W.UINT)
        bind(user, "SetTimer", PTR, HANDLE, PTR, W.UINT, C.c_void_p)
        bind(user, "KillTimer", W.BOOL, HANDLE, PTR)
        bind(user, "GetAsyncKeyState", C.c_short, C.c_int)
        bind(user, "MapVirtualKeyW", W.UINT, W.UINT, W.UINT)
        bind(user, "SendInput", W.UINT, W.UINT, C.POINTER(Input), C.c_int)
        bind(user, "GetForegroundWindow", HANDLE)
        bind(user, "GetWindowThreadProcessId", W.DWORD, HANDLE, C.POINTER(W.DWORD))
        bind(user, "OpenClipboard", W.BOOL, HANDLE)
        bind(user, "RegisterClipboardFormatW", W.UINT, W.LPCWSTR)
        bind(user, "CloseClipboard", W.BOOL)
        bind(user, "GetClipboardSequenceNumber", W.DWORD)
        bind(user, "EnumClipboardFormats", W.UINT, W.UINT)
        bind(user, "GetClipboardData", HANDLE, W.UINT)
        bind(user, "EmptyClipboard", W.BOOL)
        bind(user, "SetClipboardData", HANDLE, W.UINT, HANDLE)
        bind(kernel, "GlobalAlloc", HANDLE, W.UINT, PTR)
        bind(kernel, "GlobalSize", PTR, HANDLE)
        bind(kernel, "GlobalFree", HANDLE, HANDLE)
        bind(kernel, "GlobalLock", C.c_void_p, HANDLE)
        bind(kernel, "GlobalUnlock", W.BOOL, HANDLE)


api = Win32()
