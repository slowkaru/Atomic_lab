"""Opt-in developer performance overlay.

A small floating panel that reports the UI frame rate alongside CPU and GPU
load. It is hidden by default and only samples while it is active, so normal
use of the application is never affected. Every metric degrades gracefully to
``N/A`` when the host does not expose it (for example when no NVIDIA driver is
installed), and nothing here changes chess, engine or database behaviour.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

from PySide6.QtCore import QEvent, QObject, QTimer, Qt
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QVBoxLayout, QWidget


# Avoid flashing a console window when querying nvidia-smi on Windows.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class PerformanceOverlay(QFrame):
    """Floating FPS / CPU / GPU readout for developers, disabled by default."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PerformanceOverlay")
        # The panel must never intercept clicks meant for the dashboard below.
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setStyleSheet(
            """
            QFrame#PerformanceOverlay {
                background: rgba(13, 16, 26, 0.86);
                border: 1px solid #2d3449;
                border-radius: 9px;
            }
            QLabel#PerfLine {
                color: #e6eaf0;
                font-family: "Consolas", "Cascadia Mono", monospace;
                font-size: 11px;
                padding: 0;
            }
            """
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(11, 8, 11, 8)
        layout.setSpacing(2)
        title = QLabel("PERFORMANCE")
        title.setObjectName("PerfLine")
        title.setStyleSheet("color:#7f8aa3; font-size:9px; font-weight:700;")
        self.fps_label = QLabel("FPS   —")
        self.cpu_label = QLabel("CPU   —")
        self.gpu_label = QLabel("GPU   —")
        for label in (self.fps_label, self.cpu_label, self.gpu_label):
            label.setObjectName("PerfLine")
        layout.addWidget(title)
        layout.addWidget(self.fps_label)
        layout.addWidget(self.cpu_label)
        layout.addWidget(self.gpu_label)

        self._frames = 0
        self._wall_started = time.monotonic()
        self._cpu_started = self._process_cpu_seconds()
        self._gpu_ticks = 0
        self._gpu_command = self._detect_gpu_command()
        self._gpu_result = "GPU   —"
        self._gpu_pending: str | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._sample)
        self.hide()

    # -- lifecycle ---------------------------------------------------------
    def set_active(self, active: bool) -> None:
        """Turn sampling on or off live, with no restart required."""
        active = bool(active)
        if active == self._timer.isActive():
            return
        if active:
            self._frames = 0
            self._wall_started = time.monotonic()
            self._cpu_started = self._process_cpu_seconds()
            app = QApplication.instance()
            if app is not None:
                app.installEventFilter(self)
            self._timer.start()
            self.show()
            self.raise_()
            self._sample()
        else:
            self._timer.stop()
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self)
            self.hide()

    def is_active(self) -> bool:
        return self._timer.isActive()

    # -- sampling ----------------------------------------------------------
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.Paint and not self._is_own_widget(watched):
            self._frames += 1
        return super().eventFilter(watched, event)

    def _is_own_widget(self, watched: QObject) -> bool:
        while watched is not None:
            if watched is self:
                return True
            watched = watched.parent()
        return False

    @staticmethod
    def _process_cpu_seconds() -> float:
        times = os.times()
        return times.user + times.system

    def _sample(self) -> None:
        now = time.monotonic()
        elapsed = max(1e-6, now - self._wall_started)
        # Frame rate: real paint events the application produced in this window.
        self.fps_label.setText(f"FPS   {self._frames / elapsed:4.0f}")
        self._frames = 0
        self._wall_started = now

        cpu_now = self._process_cpu_seconds()
        cpu_percent = max(0.0, (cpu_now - self._cpu_started) / elapsed * 100.0)
        self._cpu_started = cpu_now
        self.cpu_label.setText(f"CPU   {cpu_percent:4.0f}%")

        # Polling the GPU spawns a helper process, so refresh it less often.
        # Run nvidia-smi off the GUI thread so it can never stall the UI.
        self._gpu_ticks += 1
        if self._gpu_ticks % 2 == 1:
            self._start_gpu_poll()

    def _start_gpu_poll(self) -> None:
        if self._gpu_pending is not None:
            return
        if not self._gpu_command:
            self._gpu_result = "GPU   N/A"
            self.gpu_label.setText(self._gpu_result)
            return
        self._gpu_pending = "pending"

        def worker() -> None:
            result = self._run_gpu_command(self._gpu_command)
            self._gpu_pending = result
            QTimer.singleShot(0, self._finish_gpu_poll)

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _run_gpu_command(command: list[str]) -> str:
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=2,
                creationflags=_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            return "GPU   N/A"
        line = (result.stdout or "").strip().splitlines()
        if not line:
            return "GPU   N/A"
        parts = [part.strip() for part in line[0].split(",")]
        if len(parts) < 3:
            return "GPU   N/A"
        return f"GPU   {parts[0]}%  {parts[1]}/{parts[2]} MB"

    def _finish_gpu_poll(self) -> None:
        if self._gpu_pending not in (None, "pending"):
            self._gpu_result = self._gpu_pending
            self.gpu_label.setText(self._gpu_result)
        self._gpu_pending = None

    def _sample_gpu(self) -> str:
        return self._gpu_result

    @staticmethod
    def _detect_gpu_command() -> list[str] | None:
        executable = shutil.which("nvidia-smi")
        if not executable:
            return None
        return [
            executable,
            "--query-gpu=utilization.gpu,memory.used,memory.total",
            "--format=csv,noheader,nounits",
        ]
