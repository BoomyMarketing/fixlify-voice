"""Event-driven WinMM capture. Only the Mic thread touches driver resources."""
import ctypes as C
import io
import threading
import time
import warnings
import wave

# audioop is part of the specified Python 3.11 distribution. Its C loop avoids
# per-sample Python work both continuously and at the end of long recordings.
with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    import audioop

RATE = 16000
FRAME = RATE * 2 // 50                 # 20 ms of signed little-endian PCM16
PREROLL = 15 * FRAME
MIN_HOLD = RATE * 2 // 4
LIMIT = 120 * RATE * 2
MIN_PART = 15 * FRAME                 # 300 ms of source audio per upload
BUFFERS = 100                         # 2 s capacity, still delivered every 20 ms


def raise_priority(kind, kernel=None):
    """Best effort. HIGHEST avoids real-time priority and scheduler starvation."""
    try:
        if kernel is None:
            kernel = C.WinDLL("kernel32.dll")
        if kind == "thread":
            current, apply, value = kernel.GetCurrentThread, kernel.SetThreadPriority, 2
        else:
            current, apply, value = kernel.GetCurrentProcess, kernel.SetPriorityClass, 0x8000
        current.argtypes, current.restype = [], C.c_void_p
        apply.argtypes, apply.restype = [C.c_void_p, C.c_int], C.c_int
        return bool(apply(current(), value))
    except (AttributeError, OSError, C.ArgumentError):
        return False


class Overrun(OSError):
    """A later header completed while the expected head was still missing."""


class Gaps:
    """Compare cumulative PCM to monotonic time only after draining a batch."""
    def __init__(self, start):
        self.start = start
        self.count = self.overruns = self.longest_ms = self.accounted = 0

    def observe(self, now, received):
        deficit = round((now - self.start - received / (2 * RATE)) * 1000)
        missing = deficit - self.accounted
        if missing > 60:  # tolerate frame alignment, scheduling jitter and clock drift
            self.count += 1
            self.longest_ms = max(self.longest_ms, missing)
            self.accounted = deficit


def quiet_cut(window):
    """Center a 240 ms low-energy interval in the last third (up to 15 s)."""
    frames = len(window) // FRAME
    if frames < 30 * 50:
        raise ValueError("Short split window")
    samples = memoryview(window)
    first = frames - min(frames // 3, 15 * 50)
    levels = [audioop.rms(samples[i*FRAME:(i+1)*FRAME], 2)
              for i in range(first - 6, frames)]
    # All means have the same denominator. Break ties at quieter central
    # frames, then center the cut within a sustained minimum.
    scores = [(sum(levels[i:i+12]), levels[i+5] + levels[i+6])
              for i in range(len(levels) - 11)]
    middle = (frames - first) // 2
    best = min(scores)
    if max(scores) == best:
        return (first + middle) * FRAME
    index = min((i for i, score in enumerate(scores) if score == best),
                key=lambda i: abs(i - middle))
    left = right = index
    while left and scores[left-1] == best:
        left -= 1
    while right+1 < len(scores) and scores[right+1] == best:
        right += 1
    return (first + (left + right) // 2) * FRAME


class Ring:
    """The owner serializes feed/begin/finish/cancel, including device faults."""

    def __init__(self):
        self.cancel()

    def cancel(self):
        self.level = 0.0
        self._data = None
        self._recent = bytearray()

    def feed(self, pcm):
        self.level = min(1., audioop.rms(pcm, 2) / 8000)
        if self._data is None:
            self._recent.extend(pcm[-PREROLL:])
            del self._recent[:-PREROLL]
            return False
        self._data.extend(pcm[:LIMIT - len(self._data)])
        return len(self._data) == LIMIT

    def begin(self):
        if self._data is None:
            self._data = self._recent
            self._prefix = len(self._data)
            self._recent = bytearray()

    @property
    def size(self):
        return len(self._data) if self._data is not None else 0

    @property
    def received(self):
        return self.size - self._prefix

    def window(self, offset, end):
        # Copy under the caller's lock. Never retain a view of the live bytearray.
        return bytes(memoryview(self._data)[offset:end])

    def long_enough(self):
        return self._data is not None and len(self._data) - self._prefix >= MIN_HOLD

    def finish(self):
        eligible = self.long_enough()
        data, self._data = self._data, None
        if not eligible:
            return b''
        return bytes(data)


def voiced_frames(pcm, floor):
    """Count only up to the eligibility threshold, across arbitrary pauses."""
    samples = memoryview(pcm)
    count = 0
    for pos in range(0, len(samples) - FRAME + 1, FRAME):
        if audioop.rms(samples[pos:pos + FRAME], 2) >= floor:
            count += 1
            if count == 5:
                break
    return count


def prepare(pcm, floor, *, min_frames=5, trim_start=True, trim_end=True, min_bytes=0):
    """Keep 60 ms of context at outer edges and all samples at internal cuts."""
    n = len(pcm)
    if n & 1 or n > LIMIT:
        raise ValueError("Invalid PCM size")
    threshold = max(1, floor)
    start, end, voiced = n, 0, 0
    samples = memoryview(pcm)
    for pos in range(0, n, FRAME):
        frame = samples[pos:pos + FRAME]
        if audioop.rms(frame, 2) >= threshold:
            if len(frame) == FRAME:
                voiced += 1
            start = min(start, pos)
            end = pos + len(frame)
    if voiced < min_frames or n < min_bytes:
        return b''
    start = max(0, start - 3 * FRAME) if trim_start else 0
    end = min(n, end + 3 * FRAME) if trim_end else n
    # Keep extra original context when trimming would leave a tiny upload.
    end = max(end, min(n, start + min_bytes))
    start = min(start, end - min_bytes)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        w.writeframes(samples[start:end])
    return out.getvalue()


_DWORD, _WORD, _PTR, _HANDLE = C.c_uint32, C.c_uint16, C.c_size_t, C.c_void_p


class _Format(C.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", _WORD), ("nChannels", _WORD),
        ("nSamplesPerSec", _DWORD), ("nAvgBytesPerSec", _DWORD),
        ("nBlockAlign", _WORD), ("wBitsPerSample", _WORD), ("cbSize", _WORD),
    ]


class _Header(C.Structure):
    _fields_ = [
        ("lpData", C.c_void_p), ("dwBufferLength", _DWORD),
        ("dwBytesRecorded", _DWORD), ("dwUser", _PTR), ("dwFlags", _DWORD),
        ("dwLoops", _DWORD), ("lpNext", C.c_void_p), ("reserved", _PTR),
    ]


class _API:
    def __init__(self):
        mm = C.WinDLL("winmm.dll")
        kernel = C.WinDLL("kernel32.dll", use_last_error=True)

        def bind(lib, name, result, *args):
            fn = getattr(lib, name)
            fn.argtypes, fn.restype = args, result
            setattr(self, name, fn)

        bind(kernel, "CreateEventW", _HANDLE, C.c_void_p, C.c_int, C.c_int, C.c_wchar_p)
        bind(kernel, "CloseHandle", C.c_int, _HANDLE)
        bind(kernel, "WaitForSingleObject", _DWORD, _HANDLE, _DWORD)
        bind(mm, "waveInOpen", _DWORD, C.POINTER(_HANDLE), _DWORD,
             C.POINTER(_Format), _PTR, _PTR, _DWORD)
        for name in ("waveInPrepareHeader", "waveInUnprepareHeader", "waveInAddBuffer"):
            bind(mm, name, _DWORD, _HANDLE, C.POINTER(_Header), _DWORD)
        for name in ("waveInStart", "waveInReset", "waveInClose"):
            bind(mm, name, _DWORD, _HANDLE)


def _check(code):
    if code:
        raise OSError(code, "WinMM operation failed")


# Never free driver-owned memory or recycle an event handle after a failed
# waveInClose. In that exceptional case the capture thread stops until restart.
_quarantine = []


class _Stream:
    def __init__(self, api=None):
        self.api = api or _API()
        self.event = self.handle = None
        self.buffers = []
        self.index = 0

    def open(self):
        self.event = self.api.CreateEventW(None, False, False, None)
        if not self.event:
            raise C.WinError(C.get_last_error())
        fmt = _Format(1, 1, RATE, RATE * 2, 2, 16, 0)
        # WAVE_MAPPER with CALLBACK_EVENT only, the normal recording default.
        handle = _HANDLE()
        _check(self.api.waveInOpen(C.byref(handle), 0xffffffff, C.byref(fmt),
                                   self.event, 0, 0x50000))
        self.handle = handle
        for _ in range(BUFFERS):
            data = C.create_string_buffer(FRAME)
            hdr = _Header(C.addressof(data), FRAME)
            _check(self.api.waveInPrepareHeader(self.handle, C.byref(hdr), C.sizeof(hdr)))
            self.buffers.append((data, hdr))
            self._queue(hdr)
        _check(self.api.waveInStart(self.handle))
        self.last = time.monotonic()

    def _queue(self, hdr):
        hdr.dwBytesRecorded = 0
        _check(self.api.waveInAddBuffer(self.handle, C.byref(hdr), C.sizeof(hdr)))

    def read(self):
        # Auto-reset events coalesce. Drain all consecutive WHDR_DONE buffers
        # in queue order, returning periodically even with a stalled driver.
        if self.api.WaitForSingleObject(self.event, 750) != 0:
            raise OSError("Microphone wait failed")
        result = []
        for drained in range(len(self.buffers)):
            data, hdr = self.buffers[self.index]
            if not hdr.dwFlags & 1:
                # The driver may complete the head during the scan. Recheck
                # before calling it a hole. Never skip or requeue a live header.
                later = any(self.buffers[(self.index+i) % len(self.buffers)][1].dwFlags & 1
                            for i in range(1, len(self.buffers) - drained))
                if not later:
                    break
                if not hdr.dwFlags & 1:
                    raise Overrun("Out-of-order microphone buffers")
            count = hdr.dwBytesRecorded
            if not count:
                raise Overrun("Empty microphone buffer")
            if count > FRAME or count & 1:
                raise OSError("Invalid microphone frame")
            result.append(data[:count])
            self._queue(hdr)
            self.index = (self.index + 1) % len(self.buffers)
        if result:
            self.last = time.monotonic()
        elif time.monotonic() - self.last > 1:
            raise OSError("Microphone stalled")
        return result

    def close(self):
        if self.handle:
            # Even after removal try every cleanup step. Only successful close
            # establishes that the driver can no longer signal or use buffers.
            self.api.waveInReset(self.handle)
            for _, hdr in self.buffers:
                self.api.waveInUnprepareHeader(self.handle, C.byref(hdr), C.sizeof(hdr))
            code = self.api.waveInClose(self.handle)
            if code:
                _quarantine.append(self)
                _check(code)
            self.handle = None
            self.buffers.clear()
        if self.event:
            self.api.CloseHandle(self.event)
            self.event = None


class Mic:
    def __init__(self, on_frame, on_fault, on_batch=None):
        self.on_batch = on_batch
        self.on_frame = on_frame
        self.on_fault = on_fault
        self.ready = threading.Event()
        self._delivery = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="Wave input", daemon=True)

    def start(self):
        self._thread.start()

    def reopen(self):
        # Serialize just frame delivery, never the driver's blocking read.
        with self._delivery:
            self.ready.clear()
            self._wake.set()

    def close(self):
        self._stop.set()
        self.reopen()
        if self._thread.is_alive():
            self._thread.join(timeout=2)

    def _notify(self):
        try:
            self.on_fault()
        except Exception:
            pass  # A failed notification must not prevent device recovery.

    def _run(self):
        raise_priority("thread")
        delay = 1
        outage = False
        while not self._stop.is_set():
            self._wake.clear()
            stream = None
            try:
                stream = _Stream()
                stream.open()
                while not self._wake.is_set() and not self._stop.is_set():
                    batch = stream.read()
                    for data in batch:
                        with self._delivery:
                            if self._wake.is_set():
                                break
                            self.on_frame(data)
                            if not self._wake.is_set():
                                self.ready.set()
                                delay = 1
                                outage = False
                    if batch and self.on_batch and not self._wake.is_set():
                        self.on_batch(len(batch) == BUFFERS)
            except Exception as exc:
                if isinstance(exc, Overrun) and self.on_batch:
                    self.on_batch(True)
                self.ready.clear()
                if not outage and not self._stop.is_set():
                    outage = True
                    self._notify()
            finally:
                self.ready.clear()
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        if not outage and not self._stop.is_set():
                            self._notify()
                        return
            if self._stop.is_set():
                return
            if not self._wake.wait(delay):
                delay = min(delay * 2, 15)
