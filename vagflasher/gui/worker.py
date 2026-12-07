"""Runs one GUI job at a time on a worker thread and reports back through Qt signals."""
from __future__ import annotations

import threading
import traceback
from collections.abc import Callable

from PySide6.QtCore import QObject, Signal

from ..platforms import me7
from .jobs import JobContext


class JobRunner(QObject):
    """``start(fn, *args)`` calls ``fn(ctx, *args)`` on a thread.

    Signals are emitted from that thread; Qt queues them to the receivers in
    the GUI thread, so slots never run concurrently with the UI."""

    log = Signal(str)
    event = Signal(object)              # me7.ProgressEvent
    cancellable = Signal(bool)
    finished = Signal(object)           # the job's return value
    failed = Signal(str, bool)          # message, cancelled
    busy_changed = Signal(bool)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._thread: threading.Thread | None = None
        self._running = False
        self.ctx: JobContext | None = None

    @property
    def busy(self) -> bool:
        return self._running

    def start(self, fn: Callable, *args, **kwargs) -> bool:
        if self.busy:
            return False
        self.ctx = JobContext(log=self.log.emit, on_event=self.event.emit,
                              on_cancellable=self.cancellable.emit)
        ctx = self.ctx

        def run() -> None:
            outcome: tuple = ()
            try:
                outcome = (self.finished, fn(ctx, *args, **kwargs))
            except me7.ME7Cancelled as e:
                outcome = (self.failed, str(e), True)
            except Exception as e:      # every library error ends up in the UI, not in a crash
                self.log.emit("".join(traceback.format_exception_only(type(e), e)).strip())
                outcome = (self.failed, str(e) or type(e).__name__, False)
            finally:
                # idle first, then the result: its slot may start the next job
                self._running = False
                self.busy_changed.emit(False)
                if outcome:
                    outcome[0].emit(*outcome[1:])

        self._running = True
        self.busy_changed.emit(True)
        self.cancellable.emit(True)
        self._thread = threading.Thread(target=run, name="vagflasher-job", daemon=True)
        self._thread.start()
        return True

    def cancel(self) -> bool:
        """Ask the job to stop at its next safe point; False once it has committed."""
        return self.ctx is not None and self.busy and self.ctx.request_cancel()

    def wait(self, timeout: float | None = None) -> bool:
        if self._thread is not None:
            self._thread.join(timeout)
        return not (self._thread is not None and self._thread.is_alive())
