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


def run_async(
    function: Callable[[], object],
    on_result: Callable[[object], None],
    on_error: Callable[[str], None],
) -> Worker:
    worker = Worker(function)
    worker.signals.result.connect(on_result)
    worker.signals.error.connect(on_error)
    QThreadPool.globalInstance().start(worker)
    return worker
