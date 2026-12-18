from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot


class WorkerSignals(QObject):
    result = Signal(object)
    error = Signal(str)


class Worker(QRunnable):
    def __init__(self, function: Callable[[], object]) -> None:
        super().__init__()
        self.function = function
        self.signals = WorkerSignals()

    @Slot()
    def run(self) -> None:
        try:
            result = self.function()
        except Exception as exc:
            self.signals.error.emit(str(exc))
        else:
            self.signals.result.emit(result)


class CallbackRelay(QObject):
    """Deliver worker signals to plain callbacks on the widget's own thread.

    Connecting a signal straight to a lambda gives Qt no receiving ``QObject``,
    so the call is delivered *directly on the worker thread* and, worse, the
    connection dies with the auto-deleted ``Worker`` before a queued event can
    run. Bound slots on this relay keep Qt's normal queued cross-thread delivery
    and, because the relay is parented to the owning widget, Qt tears the
    connection down automatically when that widget is destroyed -- so a worker
    can never update a deleted widget.
    """

    def __init__(
        self,
        on_result: Callable[[object], None],
        on_error: Callable[[str], None],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_result = on_result
        self._on_error = on_error

    @Slot(object)
    def deliver_result(self, value: object) -> None:
        self._on_result(value)

    @Slot(str)
    def deliver_error(self, message: str) -> None:
        self._on_error(message)


def run_async(
    function: Callable[[], object],
    on_result: Callable[[object], None],
    on_error: Callable[[str], None],
    *,
    context: QObject | None = None,
) -> Worker:
    """Run ``function`` on the global thread pool and deliver its result.

    ``context`` is the widget that owns the callbacks; when supplied, the
    callbacks are skipped if that widget is destroyed before the work finishes.
    """
    worker = Worker(function)
    if context is None:
        worker.signals.result.connect(on_result)
        worker.signals.error.connect(on_error)
    else:
        relay = CallbackRelay(on_result, on_error, context)
        worker.signals.result.connect(relay.deliver_result)
        worker.signals.error.connect(relay.deliver_error)
    QThreadPool.globalInstance().start(worker)
    return worker
