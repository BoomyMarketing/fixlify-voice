"""One control thread and one serial speech worker. No I/O on the hook."""
import queue
import threading
import time
import capture
import controls
from voice import Job, LOG, Failure, Speech


class Recording:
    """One generation. Only the worker consumes slices and builds the result."""
    def __init__(self, number, target, client_chunk_seconds):
        self.number, self.target = number, target
        self.gaps = capture.Gaps(time.monotonic())
        self.cancelled = threading.Event()
        self.queued = False
        self.window = client_chunk_seconds * capture.RATE * 2 or capture.LIMIT
        self.next_size = self.window + capture.MIN_PART
        self.final = None


class Engine:
    def __init__(self, home, cfg, api, foreground, send, show, *, mic=None, hook=None):
        self.home, self.cfg, self.api = home, cfg, api
        self.foreground, self.show = foreground, show
        self.actions = queue.Queue(64)
        self.jobs = queue.Queue(1)
        self.lock = threading.Condition()
        self.ring = capture.Ring()
        self.overflow = threading.Event()
        self.stopping = threading.Event()
        self.recording = self.busy = self.capped = False
        self.tail_deadline = None
        self.reopen_pending = False
        self.current = None
        self.serial = 0
        self.mic = mic or capture.Mic(self.frame, lambda: self.emit("mic"), self.batch)
        self.hook = hook or controls.Hook(cfg["hotkey"], self.emit, lambda: self.current is not None)
        self.job = Job(home, cfg, api, send, lambda: not self.stopping.is_set())
        self.threads = [threading.Thread(target=fn, name=fn.__name__, daemon=True)
                        for fn in (self._control, self._speech)]

    def start(self):
        for thread in self.threads:
            thread.start()
        self.mic.start()
        self.hook.start()

    def close(self):
        self.stopping.set()
        if isinstance(self.api, Speech):
            self.api.interrupt()
        with self.lock:
            self.lock.notify_all()
        self.emit("quit")
        try:
            self.jobs.put_nowait(None)
        except queue.Full:
            pass
        self.hook.close()
        self.mic.close()
        for thread in self.threads:
            if thread.is_alive():
                thread.join(1)

    def status(self):
        if not self.hook.ready.is_set():
            return "Hook unavailable"
        if not self.mic.ready.is_set():
            return "Mic unavailable"
        if not (self.home/"key.dat").is_file():
            return "Run set-key"
        return "Ready"

    def emit(self, action):
        try:
            self.actions.put_nowait(action)
        except queue.Full:
            self.overflow.set()

    def frame(self, pcm):
        with self.lock:
            if self.capped:
                return
            self.capped = self.ring.feed(pcm)
            if self.capped:
                self.emit("cap")
            elif self.recording and self.ring.size >= self.current.next_size:
                self._notify_worker(self.current)

    def batch(self, saturated=False):
        with self.lock:
            if self.recording:
                gaps = self.current.gaps
                gaps.overruns += int(saturated)
                gaps.observe(time.monotonic(), self.ring.received)

    def _notify_worker(self, rec):
        # Called under lock. At most one wakeup per complete window.
        rec.next_size = capture.LIMIT + 1
        if not rec.queued:
            self.jobs.put_nowait(rec)
            rec.queued = True
        self.lock.notify_all()

    def _discard(self, rec):
        rec.cancelled.set()
        self.lock.notify_all()
        if rec.queued:
            if isinstance(self.api, Speech):
                self.api.interrupt()
            # If not already in flight, free the one pending slot before
            # allowing another press. No other recording can be queued yet.
            try:
                self.jobs.get_nowait()
            except queue.Empty:
                pass

    @staticmethod
    def _log_stop(rec, reason, size):
        gaps = rec.gaps
        LOG.info("rec_stop reason=%s id=%d duration_s=%.3f bytes=%d gaps=%d "
                 "overruns=%d longest_gap_ms=%d", reason, rec.number, size / 32000,
                 size, gaps.count, gaps.overruns, gaps.longest_ms)

    def _abort(self, reason="cancel_fault", reset=True):
        with self.lock:
            if reason == "cancel_escape" and self.current is None:
                return False  # Already claimed for publication.
            self.tail_deadline = None
            rec, self.current = self.current, None
            self.busy = False
            if rec:
                if rec.final is None:
                    rec.gaps.observe(time.monotonic(), self.ring.received)
                size = len(rec.final) if rec.final is not None else self.ring.size
                self._discard(rec)
            self.ring.cancel()
            self.recording = self.capped = False
        if rec:
            self._log_stop(rec, reason, size)
        if reset:
            self.hook.reset()
        return True

    def _control(self):
        try:
            self._loop()
        finally:
            if self.current is not None:
                self._abort(reset=False)

    def _loop(self):
        while not self.stopping.is_set():
            remaining = None if self.tail_deadline is None else max(0, self.tail_deadline - time.monotonic())
            try:
                action = self.actions.get(timeout=remaining)
            except queue.Empty:
                action = "finish"
            if self.stopping.is_set():
                break
            try:
                if self.overflow.is_set():
                    while not self.actions.empty():
                        self.actions.get_nowait()
                    self.overflow.clear()
                    action = "fault"
                self._handle(action)
                if self.reopen_pending and not self.recording:
                    self.reopen_pending = False
                    self.mic.reopen()
                    with self.lock:
                        self.ring.cancel()  # No pre-roll from the previous device.
            except Exception:
                self._abort()
                LOG.warning("control failure")
                self.show("Control failure", True)

    def _handle(self, action):
        if action == "device":
            self.reopen_pending = True
        elif action in ("fault", "mic", "cancel", "lost"):
            if action == "mic":
                self.reopen_pending = False  # The failed stream is already restarting.
            cancelled = action in ("cancel", "lost")
            if action == "lost" and not self.recording:
                return
            reason = {"cancel": "cancel_escape", "lost": "cancel_lost_key",
                      "mic": "device_reopen", "fault": "cancel_fault"}[action]
            if not self._abort(reason, reset=not cancelled):
                return
            label = {"mic": "Mic reconnecting", "fault": "Input reset"}.get(action, "Cancelled")
            if not cancelled:
                LOG.warning(label)
            if not self.busy:
                self.show(label, not cancelled)
        elif action == "start":
            if self.busy or self.tail_deadline is not None:
                self.hook.reset()
                LOG.info("rec_rejected reason=busy")
                self.show("Busy")
                return
            if self.recording:
                return
            target = self.foreground()
            if not target or not self.mic.ready.is_set():
                self.hook.reset()
                LOG.info("rec_rejected reason=%s", "mic" if target else "focus")
                self.show("Mic or focus unavailable", True)
                return
            self.serial += 1
            with self.lock:
                self.current = Recording(self.serial, target, self.cfg["client_chunk_seconds"])
                self.ring.begin()
                self.recording = True
            LOG.info("rec_start id=%d", self.serial)
            self.show("Recording")
        elif action in ("stop", "cap", "finish") and self.recording:
            with self.lock:
                if action == "cap" and not self.capped:
                    return
                # Qualify the hold before the tail. Keep servicing Escape,
                # device failures and shutdown while the driver drains.
                if action == "stop" and not self.capped and self.ring.long_enough():
                    if self.tail_deadline is None:
                        self.tail_deadline = time.monotonic() + .18
                    return
                self.tail_deadline = None
                rec = self.current
                size, capped = self.ring.size, self.capped
                rec.gaps.observe(time.monotonic(), self.ring.received)
                pcm = self.ring.finish()
                self.busy = True
                self.recording = self.capped = False
            if capped:
                self.hook.reset()
            if not self.mic.ready.is_set():
                reason = "device_reopen"
            elif len(pcm) < capture.MIN_PART:
                reason = "too_short"
            elif capture.voiced_frames(pcm, self.cfg["silence_floor"]) < 5:
                reason = "quiet"
            else:
                reason = "cap" if capped else "release"
            self._log_stop(rec, reason, size)
            if reason in ("release", "cap"):
                # Publish the UI state before making the final bytes available.
                self.show("Transcribing")
                if self.cfg["keep_audio"]:
                    # The worker may still be blocked on a prefix or have failed.
                    self.job.retain(capture.prepare(pcm, self.cfg["silence_floor"],
                                                    min_bytes=capture.MIN_PART))
                with self.lock:
                    rec.final = pcm
                    self._notify_worker(rec)
            else:
                with self.lock:
                    self.current = None
                    self._discard(rec)
                self.busy = False
                if reason == "device_reopen":
                    self.show("Mic unavailable", True)
                else:
                    self.show("Quiet")

    def _windows(self, rec):
        """One immutable snapshot at a time. Never split or do I/O under lock."""
        offset = 0
        while not rec.cancelled.is_set() and not self.stopping.is_set():
            with self.lock:
                if rec.cancelled.is_set() or self.stopping.is_set():
                    return
                end = offset + rec.window
                # Leave enough source audio for another request before sending
                # an irrevocable prefix. Fold a shorter tail into this window.
                ready = end + capture.MIN_PART
                if rec.final is not None:
                    last = len(rec.final) < ready
                    window = rec.final[offset:] if last else rec.final[offset:end]
                elif self.recording and self.current is rec and self.ring.size >= ready:
                    window, last = self.ring.window(offset, end), False
                else:
                    rec.next_size = ready
                    self.lock.wait()
                    continue
            if last:
                yield window, True
                return
            cut = capture.quiet_cut(window)
            yield window[:cut], False
            offset += cut

    def _process(self, rec):
        def alive():
            return not self.stopping.is_set() and not rec.cancelled.is_set()

        floor = self.cfg["silence_floor"]
        pending, parts = [], []
        voiced = part = 0
        for index, (pcm, last) in enumerate(self._windows(rec)):
            # Five full voiced frames qualify the whole recording, not each
            # slice. Do not lose a short word or ending adjacent to a split.
            if voiced < 5:
                voiced += capture.voiced_frames(pcm, floor)
            pending.append((pcm, index == 0, last))
            if voiced < 5:
                continue
            for piece, first, final in pending:
                audio = capture.prepare(piece, floor, min_frames=1, trim_start=first,
                                        trim_end=final, min_bytes=capture.MIN_PART)
                if audio and alive():
                    part += 1
                    text = self.job.request(audio, chunked=not (first and final), alive=alive,
                                            rec_id=rec.number, part=part)
                    if text:
                        parts.append(text)
            pending.clear()
        # Claim publication atomically against Escape. Never hold the capture
        # lock across history, clipboard or keyboard operations.
        with self.lock:
            if not alive() or self.current is not rec:
                return "Cancelled"
            self.current = None
        return self.job.publish(" ".join(parts), rec.target, len(rec.final), rec.number)

    def _complete(self, rec):
        try:
            label, error = self._process(rec), False
        except Failure as exc:
            label, error = str(exc), True
        except Exception:
            label, error = "Processing failed", True
        # A failed prefix invalidates the whole job. Preserve Escape and
        # the recording UI until the control thread commits or cancels it.
        with self.lock:
            self.lock.wait_for(lambda: rec.final is not None or rec.cancelled.is_set()
                              or self.stopping.is_set())
            if self.stopping.is_set() or rec.cancelled.is_set():
                return
            if self.current is rec:
                self.current = None
        if error:
            LOG.warning("processing failed id=%d", rec.number)
        self.show(label, error)
        with self.lock:
            if self.current is None:
                self.busy = False

    def _speech(self):
        try:
            while not self.stopping.is_set():
                try:
                    self.api.warm()
                except Exception:
                    LOG.warning("TLS warm-up failed")
                while not self.stopping.is_set():
                    try:
                        task = self.jobs.get(timeout=45)
                    except queue.Empty:
                        break
                    if task is None or self.stopping.is_set():
                        return
                    try:
                        self._complete(task)
                    finally:
                        del task
        finally:
            self.api.close()
