"""Synthetic PCM and simulated WinMM only. Never open a microphone."""

import ctypes as C
import io
import struct
import threading
import unittest
import wave
from unittest.mock import patch

import capture


def pcm(ms, amplitude=0):
    return struct.pack('<h', amplitude) * (16 * ms)


class BufferTests(unittest.TestCase):
    def test_idle_ring_bounded_and_preserves_order(self):
        r = capture.Ring()
        for n in range(500):
            self.assertFalse(r.feed(pcm(20, n)))
        r.begin()
        r.feed(pcm(250, -20))
        expected = b''.join(pcm(20, n) for n in range(485, 500))
        self.assertEqual(r.finish(), expected + pcm(250, -20))

    def test_preroll_does_not_make_short_press_eligible(self):
        r = capture.Ring()
        r.feed(pcm(300, 1000))
        r.begin()
        r.feed(pcm(249, 1234))
        self.assertEqual(r.finish(), b'')

    def test_cap_120_seconds_including_preroll(self):
        r = capture.Ring()
        r.feed(pcm(300, -5))
        r.begin()
        for _ in range(5984):
            self.assertFalse(r.feed(pcm(20, 42)))
        self.assertTrue(r.feed(pcm(40, 42)))
        r.feed(pcm(20, 500))
        self.assertEqual(len(r.finish()), 120 * 32000)

    def test_cancel_drops_data_and_repeated_start_noop(self):
        r = capture.Ring()
        r.begin()
        r.feed(pcm(500, 101))
        r.cancel()
        self.assertEqual(r.finish(), b'')
        r.begin()
        r.feed(pcm(150, -13))
        r.begin()
        r.feed(pcm(150, 15))
        self.assertEqual(r.finish(), pcm(150, -13) + pcm(150, 15))
        self.assertEqual(r.finish(), b'')

    def test_levels(self):
        r = capture.Ring()
        for amplitude in (0, 1000, -32768):
            r.feed(pcm(20, amplitude))
            self.assertLessEqual(r.level, 1)
            self.assertEqual(r.level > 0, bool(amplitude))

    def test_silence_rejected(self):
        self.assertEqual(capture.prepare(b'', 200), b'')
        self.assertEqual(capture.prepare(pcm(500), 0), b'')
        self.assertEqual(capture.prepare(pcm(500, 199), 200), b'')
        self.assertTrue(capture.prepare(pcm(500, -200), 200))

    def test_wav_trims_edges_keeps_internal_pause_and_tail(self):
        speech = pcm(251, -7000) + pcm(420) + pcm(301, 5000)
        wav = capture.prepare(pcm(700) + speech + pcm(501), 200)
        with wave.open(io.BytesIO(wav), 'rb') as src:
            self.assertEqual(src.getparams()[:3], (1, 2, 16000))
            out = src.readframes(src.getnframes())
            self.assertIn(speech, out)
            self.assertLessEqual(len(out), len(speech) + len(pcm(240)))

    def test_reject_malformed_or_oversize(self):
        for data in (b'a', pcm(120001)):
            with self.assertRaises(ValueError):
                capture.prepare(data, 200)

    def test_quiet_speech_inside_long_hold(self):
        data = pcm(8000) + pcm(1500, 600) + pcm(5500)
        audio = capture.prepare(data, 200)
        self.assertTrue(audio)
        with wave.open(io.BytesIO(audio)) as src:
            self.assertEqual(src.readframes(src.getnframes()), pcm(60)+pcm(1500, 600)+pcm(60))

    def test_five_complete_frames_including_floor(self):
        self.assertFalse(capture.prepare(pcm(200) + pcm(99, 5000), 200))
        self.assertTrue(capture.prepare((pcm(40) + pcm(20, 200)) * 5, 200))


class Driver:
    """Records event-mode calls; never resolves a DLL."""

    def __init__(self):
        self.opens = []
        self.prepared = []
        self.added = []
        self.closed = []

    def CreateEventW(self, *args):
        return 2**40

    def waveInOpen(self, handle, dev, fmt, event, instance, flags):
        self.opens.append((dev, fmt._obj.nSamplesPerSec, event, flags))
        handle._obj.value = 100
        return 0

    def waveInPrepareHeader(self, handle, hdr, size):
        self.prepared.append(hdr._obj)
        return 0

    def waveInAddBuffer(self, handle, hdr, size):
        hdr._obj.dwFlags &= ~1  # WinMM clears WHDR_DONE on requeue.
        self.added.append(hdr._obj)
        return 0

    def waveInStart(self, handle):
        return 0

    def WaitForSingleObject(self, event, timeout):
        return 0

    def waveInReset(self, handle):
        self.closed.append('reset')
        return 0

    def waveInUnprepareHeader(self, handle, hdr, size):
        self.prepared.remove(hdr._obj)
        return 0

    def waveInClose(self, handle):
        self.closed.append('mic')
        return 0

    def CloseHandle(self, event):
        self.closed.append('event')
        return 1


class NativeTests(unittest.TestCase):
    def setUp(self):
        # Even synchronous Mic._run must never change the test runner priority.
        self.enterContext(patch.object(capture, "raise_priority", create=True))


    def test_layout_and_declarations(self):
        self.assertEqual(C.sizeof(capture._Format), 18)
        self.assertEqual(C.sizeof(capture._Header), 48 if C.sizeof(C.c_void_p) == 8 else 32)
        api = capture._API()
        self.assertEqual(api.waveInOpen.argtypes[3], C.c_size_t)
        self.assertEqual(api.CreateEventW.restype, C.c_void_p)

    def test_normal_mapper_and_recycle_coalesced_events(self):
        api = Driver()
        s = capture._Stream(api)
        s.open()
        self.assertEqual(api.opens, [(0xffffffff, 16000, 2**40, 0x50000)])
        expected = [pcm(20, 321), pcm(20, -123)]
        for hdr, data in zip(api.added, expected):
            self.assertEqual(hdr.dwBufferLength, 640)
            C.memmove(hdr.lpData, data, len(data))
            hdr.dwBytesRecorded = len(data)
            hdr.dwFlags = 3
        self.assertEqual(s.read(), expected)
        self.assertEqual(api.added[-2:], api.added[:2])
        s.close()
        self.assertFalse(api.prepared)
        self.assertEqual(api.closed, ['reset', 'mic', 'event'])

    def test_partial_open_cleanup(self):
        api = Driver()
        api.waveInAddBuffer = lambda *args: 1
        s = capture._Stream(api)
        with self.assertRaises(OSError):
            s.open()
        s.close()
        self.assertFalse(api.prepared)
        self.assertEqual(api.closed, ['reset', 'mic', 'event'])

    def test_never_copy_reported_oversize_or_empty_frame(self):
        for count in (0, 99999, 13):
            api = Driver()
            s = capture._Stream(api)
            s.open()
            api.prepared[0].dwFlags = 3
            api.prepared[0].dwBytesRecorded = count
            with self.assertRaises(OSError):
                s.read()
            s.close()

    def test_device_change_and_failure_reopen(self):
        received, fault, recovered = (threading.Event() for i in range(3))
        opened, closed = [], []
        release = threading.Event()

        class Fake:
            def open(self):
                opened.append(self)

            def read(self):
                if len(opened) == 2:
                    raise OSError()
                if len(opened) >= 3:
                    recovered.set()
                release.wait(.01)
                return [pcm(20, 600)]

            def close(self):
                closed.append(self)

        with patch.object(capture, '_Stream', Fake):
            mic = capture.Mic(lambda data: received.set(), fault.set)
            try:
                mic.start()
                self.assertTrue(received.wait(2))
                self.assertTrue(mic.ready.is_set())
                mic.reopen()
                self.assertTrue(fault.wait(2))
                self.assertTrue(recovered.wait(3))
            finally:
                mic.close()
            self.assertFalse(mic.ready.is_set())
            self.assertEqual(opened, closed)
            self.assertEqual(len(opened), 3)

    def test_no_mic_reports_once_until_frames_resume(self):
        faults = []
        mic = capture.Mic(lambda data: None, lambda: faults.append("mic"))
        with patch.object(capture, "_Stream") as stream:
            stream.return_value.read.side_effect = [OSError(), OSError(), [pcm(20)], OSError()]
            def retry(delay):
                if stream.call_count >= 3:
                    mic._stop.set()
                return False
            with patch.object(mic._wake, "wait", side_effect=retry):
                mic._run()
        self.assertEqual(faults, ["mic", "mic"])

    def test_reopen_during_last_frame_cannot_restore_stale_ready(self):
        faults = []
        mic = capture.Mic(lambda data: mic.reopen(), lambda: faults.append("mic"))
        with patch.object(capture, "_Stream") as stream, patch.object(mic.ready, "set") as ready:
            stream.return_value.read.return_value = [pcm(20)]
            stream.return_value.close.side_effect = mic._stop.set
            mic._run()
        ready.assert_not_called()
        self.assertFalse(faults)
