"""Optional performance instrumentation for Atomic Lab GUI.

This module provides optional full-run GUI instrumentation when activated via
``ATOMIC_LAB_PERF=1``. The dedicated idle window additionally requires
``ATOMIC_LAB_IDLE_MEASUREMENT=1`` and explicit readiness confirmation. Both are
disabled by default and must not interfere with normal operation.

Measurements are per-widget and include:
- Paint event counts and intervals
- Paint durations (elapsed wall-clock time)
- Heartbeat lateness (event-loop unavailability estimate)
- Operation timing for specific callbacks

All times are elapsed wall-clock time (what ``time.perf_counter()`` measures),
not CPU time. All metrics are QWidget render metrics, not compositor-presented
frame timing.
"""

from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Deque, Iterator

from PySide6.QtCore import QObject, QTimer, Qt


LOGGER = logging.getLogger(__name__)


@dataclass
class PaintStatistics:
    """Statistics for paint events of a single widget."""
    widget_name: str
    count: int
    median_interval_ms: float | None
    p95_interval_ms: float | None
    p99_interval_ms: float | None
    min_interval_ms: float | None
    max_interval_ms: float | None
    median_duration_ms: float | None
    p95_duration_ms: float | None
    p99_duration_ms: float | None
    min_duration_ms: float | None
    max_duration_ms: float | None


class MeasurementWindow:
    """Keep bounded, independent samples for one explicitly started window."""

    def __init__(
        self,
        duration_seconds: float = 60,
        *,
        max_samples: int = 100000,
        heartbeat_interval_ms: int = 10,
        clock_ns: Callable[[], int] | None = None,
        wall_clock: Callable[[], datetime] | None = None,
    ):
        if duration_seconds <= 0:
            raise ValueError("duration_seconds must be positive")
        if max_samples <= 0:
            raise ValueError("max_samples must be positive")
        if heartbeat_interval_ms <= 0:
            raise ValueError("heartbeat_interval_ms must be positive")
        self.duration_seconds = duration_seconds
        self.max_samples = max_samples
        self.heartbeat_interval_ms = heartbeat_interval_ms
        self.clock_ns = clock_ns or time.monotonic_ns
        self._wall_clock = wall_clock or datetime.now
        self._lock = threading.RLock()
        self.start_monotonic_ns: int | None = None
        self.end_monotonic_ns: int | None = None
        self.start_time: str | None = None
        self.end_time: str | None = None
        self._start_wall_time: datetime | None = None
        self._deadline_ns: int | None = None
        self._paint_counts: dict[str, int] = {}
        self._paint_durations: dict[str, Deque[float]] = {}
        self._paint_intervals: dict[str, Deque[float]] = {}
        self._last_paint_end_ns: dict[str, int] = {}
        self._operation_durations: dict[str, Deque[float]] = {}
        self._resource_cpu_percent: Deque[float] = deque(maxlen=max_samples)
        self._resource_rss_bytes: Deque[float] = deque(maxlen=max_samples)
        heartbeat_capacity = max(
            max_samples,
            math.ceil(duration_seconds * 1000 / heartbeat_interval_ms * 4) + 1,
        )
        self._heartbeat_lateness: Deque[float] = deque(maxlen=heartbeat_capacity)
        self.dropped_samples = 0

    @property
    def active(self) -> bool:
        return (
            self.collecting
            and self.clock_ns() < self._deadline_ns
        )

    @property
    def collecting(self) -> bool:
        return (
            self.start_monotonic_ns is not None
            and self.end_monotonic_ns is None
        )

    @property
    def deadline_ns(self) -> int:
        if self._deadline_ns is None:
            raise RuntimeError("measurement window has not started")
        return self._deadline_ns

    def start(self) -> int:
        with self._lock:
            if self.start_monotonic_ns is not None:
                raise RuntimeError("measurement window has already started")
            now_ns = self.clock_ns()
            self._start_wall_time = self._wall_clock()
            self.start_monotonic_ns = now_ns
            self._deadline_ns = now_ns + int(self.duration_seconds * 1_000_000_000)
            self.start_time = self._start_wall_time.isoformat()
            return self._deadline_ns

    def _finish_locked(self, end_ns: int) -> None:
        if self.end_monotonic_ns is not None:
            return
        self.end_monotonic_ns = end_ns
        elapsed = (end_ns - self.start_monotonic_ns) / 1_000_000_000
        self.end_time = (self._start_wall_time + timedelta(seconds=elapsed)).isoformat()

    def stop(self) -> int:
        with self._lock:
            if self.start_monotonic_ns is None:
                raise RuntimeError("measurement window has not started")
            if self.clock_ns() < self._deadline_ns:
                raise RuntimeError("measurement window deadline has not elapsed")
            if self.end_monotonic_ns is None:
                self._finish_locked(self._deadline_ns)
            return self.end_monotonic_ns

    def _accepting_locked(self, event_end_ns: int) -> bool:
        if self.start_monotonic_ns is None or self.end_monotonic_ns is not None:
            return False
        if self.clock_ns() >= self._deadline_ns:
            self._finish_locked(self._deadline_ns)
            return False
        return self.start_monotonic_ns <= event_end_ns < self._deadline_ns

    def _append(self, values: Deque[float], value: float) -> None:
        if len(values) == values.maxlen:
            self.dropped_samples += 1
            return
        values.append(value)

    def record_paint(self, widget_name: str, start_ns: int, end_ns: int) -> None:
        with self._lock:
            if not self._accepting_locked(end_ns):
                return
            if start_ns < self.start_monotonic_ns or end_ns < start_ns:
                return
            durations = self._paint_durations.setdefault(
                widget_name, deque(maxlen=self.max_samples)
            )
            intervals = self._paint_intervals.setdefault(
                widget_name, deque(maxlen=self.max_samples)
            )
            self._paint_counts[widget_name] = self._paint_counts.get(widget_name, 0) + 1
            self._append(durations, (end_ns - start_ns) / 1_000_000)
            previous_end = self._last_paint_end_ns.get(widget_name)
            if previous_end is not None:
                self._append(intervals, (end_ns - previous_end) / 1_000_000)
            self._last_paint_end_ns[widget_name] = end_ns

    def record_heartbeat(
        self, lateness_ms: float, previous_ns: int, timestamp_ns: int
    ) -> None:
        with self._lock:
            if (
                self._accepting_locked(timestamp_ns)
                and self.start_monotonic_ns <= previous_ns < self._deadline_ns
                and self.start_monotonic_ns <= timestamp_ns < self._deadline_ns
            ):
                self._append(self._heartbeat_lateness, lateness_ms)

    def record_resource_sample(
        self, timestamp_ns: int, cpu_percent: float | None, rss_bytes: int
    ) -> None:
        with self._lock:
            if not self._accepting_locked(timestamp_ns):
                return
            if cpu_percent is not None:
                self._append(self._resource_cpu_percent, cpu_percent)
            self._append(self._resource_rss_bytes, float(rss_bytes))

    def record_operation(self, name: str, start_ns: int, end_ns: int) -> None:
        with self._lock:
            if (
                not self._accepting_locked(end_ns)
                or start_ns < self.start_monotonic_ns
                or start_ns >= self._deadline_ns
                or end_ns < start_ns
            ):
                return
            durations = self._operation_durations.setdefault(
                name, deque(maxlen=self.max_samples)
            )
            self._append(durations, (end_ns - start_ns) / 1_000_000)

    @staticmethod
    def _percentile(values: list[float], percentile: float) -> float | None:
        if not values:
            return None
        if len(values) == 1:
            return values[0]
        ordered = sorted(values)
        rank = (len(ordered) - 1) * percentile / 100
        lower = int(rank)
        upper = min(lower + 1, len(ordered) - 1)
        return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)

    @classmethod
    def _distribution(cls, values: Deque[float], prefix: str) -> dict[str, float | None]:
        samples = list(values)
        return {
            f"median_{prefix}": cls._percentile(samples, 50),
            f"p95_{prefix}": cls._percentile(samples, 95),
            f"p99_{prefix}": cls._percentile(samples, 99),
            f"min_{prefix}": min(samples) if samples else None,
            f"max_{prefix}": max(samples) if samples else None,
        }

    def generate_report(self) -> dict:
        with self._lock:
            if self.start_monotonic_ns is None:
                raise RuntimeError("measurement window has not started")
            if self.end_monotonic_ns is None:
                raise RuntimeError("measurement window has not stopped")
            paint_statistics = {}
            for name, count in self._paint_counts.items():
                stats = {"widget_name": name, "count": count}
                stats.update(
                    self._distribution(self._paint_intervals[name], "interval_ms")
                )
                stats.update(
                    self._distribution(self._paint_durations[name], "duration_ms")
                )
                paint_statistics[name] = stats
            heartbeat = {"count": len(self._heartbeat_lateness)}
            heartbeat.update(
                self._distribution(self._heartbeat_lateness, "lateness_ms")
            )
            resources = {
                "process_cpu_percent": {
                    "count": len(self._resource_cpu_percent),
                    **self._distribution(
                        self._resource_cpu_percent, "percent_of_one_logical_core"
                    ),
                },
                "process_rss_bytes": {
                    "count": len(self._resource_rss_bytes),
                    **self._distribution(self._resource_rss_bytes, "bytes"),
                },
            }
            operation_statistics = {}
            for name, durations in self._operation_durations.items():
                operation_statistics[name] = {
                    "name": name,
                    "count": len(durations),
                    **self._distribution(durations, "duration_ms"),
                }
            elapsed = (
                self.end_monotonic_ns - self.start_monotonic_ns
            ) / 1_000_000_000
            report = {
                "report_type": "idle_measurement",
                "activation_method": "explicit_readiness_confirmation",
                "window": {
                    "duration_seconds": self.duration_seconds,
                    "start_time": self.start_time,
                    "end_time": self.end_time,
                    "start_monotonic_ns": self.start_monotonic_ns,
                    "end_monotonic_ns": self.end_monotonic_ns,
                    "actual_elapsed_seconds": elapsed,
                    "dropped_samples": self.dropped_samples,
                    "overflow": self.dropped_samples > 0,
                },
                "widget_paint_statistics": paint_statistics,
                "heartbeat_statistics": heartbeat,
                "resource_statistics": resources,
                "operation_statistics": operation_statistics,
            }
            run_id = os.environ.get("ATOMIC_LAB_MEASUREMENT_RUN_ID")
            if run_id:
                report["run_id"] = run_id
            return report


def validate_idle_measurement_report(report: dict) -> None:
    """Reject idle reports that are incomplete, overflowed, or not exactly 60s."""
    if report.get("report_type") != "idle_measurement":
        raise ValueError("unexpected idle measurement report type")
    if report.get("activation_method") != "explicit_readiness_confirmation":
        raise ValueError("idle report lacks explicit readiness confirmation")
    window = report.get("window")
    if not isinstance(window, dict):
        raise ValueError("idle report has no measurement window")
    required = (
        "duration_seconds",
        "actual_elapsed_seconds",
        "start_monotonic_ns",
        "end_monotonic_ns",
        "start_time",
        "end_time",
        "dropped_samples",
        "overflow",
    )
    if any(field not in window for field in required):
        raise ValueError("idle report measurement window is incomplete")
    start_ns = window["start_monotonic_ns"]
    end_ns = window["end_monotonic_ns"]
    if type(start_ns) is not int or type(end_ns) is not int:
        raise ValueError("idle report monotonic timestamps are invalid")
    if (
        window["duration_seconds"] != 60
        or end_ns - start_ns != 60_000_000_000
        or window["actual_elapsed_seconds"] != 60
        or not window["start_time"]
        or not window["end_time"]
    ):
        raise ValueError("idle report does not cover the exact 60-second window")
    if window["overflow"] is not False or window["dropped_samples"] != 0:
        raise ValueError("idle report contains dropped or overflowed samples")

    resource_sampling = report.get("resource_sampling")
    if not isinstance(resource_sampling, dict) or resource_sampling.get("error") is not None:
        raise ValueError("idle report resource sampling is incomplete")
    for path, minimum in (
        (("heartbeat_statistics", "count"), 5000),
        (("resource_statistics", "process_cpu_percent", "count"), 200),
        (("resource_statistics", "process_rss_bytes", "count"), 200),
    ):
        value: object = report
        for field in path:
            if not isinstance(value, dict) or field not in value:
                raise ValueError(f"idle report is missing {'/'.join(path)}")
            value = value[field]
        if type(value) is not int or value < minimum:
            raise ValueError(
                f"idle report has incomplete samples for {'/'.join(path)}"
            )

    if not isinstance(report.get("widget_paint_statistics"), dict):
        raise ValueError("idle report has invalid widget paint statistics")
    if not isinstance(report.get("operation_statistics"), dict):
        raise ValueError("idle report has invalid operation statistics")


def _read_process_rss_bytes() -> int:
    """Read resident memory with standard-library, platform-native interfaces."""
    if sys.platform == "win32":
        from ctypes import wintypes

        class ProcessMemoryCountersEx(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        handle = kernel32.GetCurrentProcess()
        counters = ProcessMemoryCountersEx()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(
            handle, ctypes.byref(counters), counters.cb
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(counters.WorkingSetSize)
    if sys.platform.startswith("linux"):
        with open("/proc/self/statm", encoding="ascii") as statm:
            resident_pages = int(statm.read().split()[1])
        return resident_pages * os.sysconf("SC_PAGE_SIZE")

    import resource

    max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(max_rss if sys.platform == "darwin" else max_rss * 1024)


def _read_process_cpu_seconds() -> float:
    process_times = os.times()
    return process_times.user + process_times.system


class ProcessResourceSampler:
    """Sample process CPU and resident memory without third-party dependencies."""

    def __init__(
        self,
        *,
        clock_ns: Callable[[], int] | None = None,
        cpu_reader: Callable[[], float] | None = None,
        rss_reader: Callable[[], int] | None = None,
    ):
        self.clock_ns = clock_ns or time.monotonic_ns
        self.cpu_reader = cpu_reader or _read_process_cpu_seconds
        self.rss_reader = rss_reader or _read_process_rss_bytes
        self._previous_cpu_seconds: float | None = None
        self._previous_monotonic_ns: int | None = None
        self.memory_metric = (
            "working_set_bytes"
            if sys.platform == "win32"
            else "resident_set_bytes"
            if sys.platform.startswith("linux")
            else "peak_resident_set_bytes"
        )

    def sample(self) -> tuple[int, float | None, int]:
        timestamp_ns = self.clock_ns()
        cpu_seconds = self.cpu_reader()
        rss_bytes = self.rss_reader()
        cpu_percent = None
        if (
            self._previous_cpu_seconds is not None
            and self._previous_monotonic_ns is not None
        ):
            elapsed_seconds = (
                timestamp_ns - self._previous_monotonic_ns
            ) / 1_000_000_000
            if elapsed_seconds > 0:
                cpu_percent = max(
                    0.0,
                    (cpu_seconds - self._previous_cpu_seconds)
                    / elapsed_seconds
                    * 100,
                )
        self._previous_cpu_seconds = cpu_seconds
        self._previous_monotonic_ns = timestamp_ns
        return timestamp_ns, cpu_percent, rss_bytes


class PaintTracker:
    """Track paint events, intervals, and durations for a single widget.

    Each widget instance should have its own PaintTracker to ensure
    intervals are calculated only between consecutive paints of that
    specific widget. This prevents invalid intervals between unrelated
    widgets.
    """

    def __init__(
        self,
        widget_name: str,
        max_samples: int = 10000,
        measurement_window: MeasurementWindow | None = None,
    ):
        self.widget_name = widget_name
        self.max_samples = max_samples
        self.measurement_window = measurement_window
        self._count = 0
        self._last_paint_end_time: float | None = None
        self._current_paint_start_time: float | None = None
        self._current_paint_window_start_ns: int | None = None

        # Bounded deques for efficient sample management
        self._intervals_ms: Deque[float] = deque(maxlen=max_samples)
        self._durations_ms: Deque[float] = deque(maxlen=max_samples)

    def paint_event_start(self) -> None:
        """Call at the start of the widget's paintEvent()."""
        self._current_paint_start_time = time.perf_counter()
        if (
            self.measurement_window is not None
            and self.measurement_window.collecting
        ):
            self._current_paint_window_start_ns = self.measurement_window.clock_ns()
        else:
            self._current_paint_window_start_ns = None

    def paint_event_end(self) -> None:
        """Call at the end of the widget's paintEvent()."""
        if self._current_paint_start_time is None:
            return

        now = time.perf_counter()
        window_end_ns = (
            self.measurement_window.clock_ns()
            if (
                self.measurement_window is not None
                and self._current_paint_window_start_ns is not None
            )
            else None
        )
        duration_ms = (now - self._current_paint_start_time) * 1000
        self._durations_ms.append(duration_ms)

        # Calculate interval from previous paint of this widget
        if self._last_paint_end_time is not None:
            interval_ms = (now - self._last_paint_end_time) * 1000
            self._intervals_ms.append(interval_ms)

        self._last_paint_end_time = now
        if (
            self.measurement_window is not None
            and self._current_paint_window_start_ns is not None
            and window_end_ns is not None
        ):
            self.measurement_window.record_paint(
                self.widget_name, self._current_paint_window_start_ns, window_end_ns
            )
        self._current_paint_start_time = None
        self._current_paint_window_start_ns = None
        self._count += 1

    def _percentile(self, values: Deque[float], percentile: float) -> float | None:
        """Calculate percentile using linear interpolation.

        Percentile convention: Uses linear interpolation between the
        two closest ranks (Type 7 from NumPy, equivalent to Excel's
        PERCENTILE). This works consistently for all sample counts.
        """
        if not values:
            return None

        count = len(values)
        if count == 1:
            return values[0]

        sorted_values = sorted(values)
        target_rank = (count - 1) * percentile / 100
        lower_index = int(target_rank)
        upper_index = min(lower_index + 1, count - 1)

        if lower_index == upper_index:
            return sorted_values[lower_index]

        fraction = target_rank - lower_index
        lower_value = sorted_values[lower_index]
        upper_value = sorted_values[upper_index]

        return lower_value + fraction * (upper_value - lower_value)

    def get_statistics(self) -> PaintStatistics:
        """Return statistics for this widget's paint events."""
        return PaintStatistics(
            widget_name=self.widget_name,
            count=self._count,
            median_interval_ms=self._percentile(self._intervals_ms, 50),
            p95_interval_ms=self._percentile(self._intervals_ms, 95),
            p99_interval_ms=self._percentile(self._intervals_ms, 99),
            min_interval_ms=min(self._intervals_ms) if self._intervals_ms else None,
            max_interval_ms=max(self._intervals_ms) if self._intervals_ms else None,
            median_duration_ms=self._percentile(self._durations_ms, 50),
            p95_duration_ms=self._percentile(self._durations_ms, 95),
            p99_duration_ms=self._percentile(self._durations_ms, 99),
            min_duration_ms=min(self._durations_ms) if self._durations_ms else None,
            max_duration_ms=max(self._durations_ms) if self._durations_ms else None,
        )

    def reset(self) -> None:
        """Clear all collected data for this widget."""
        self._count = 0
        self._last_paint_end_time = None
        self._current_paint_start_time = None
        self._current_paint_window_start_ns = None
        self._intervals_ms.clear()
        self._durations_ms.clear()


class WidgetPaintRegistry:
    """Registry managing PaintTracker instances for multiple widgets.

    Ensures each widget has independent tracking to avoid invalid
    intervals between unrelated widgets.
    """

    def __init__(
        self,
        max_samples_per_widget: int = 10000,
        measurement_window: MeasurementWindow | None = None,
    ):
        self.max_samples_per_widget = max_samples_per_widget
        self.measurement_window = measurement_window
        self._trackers: dict[str, PaintTracker] = {}

    def get_tracker(self, widget_name: str) -> PaintTracker:
        """Get or create a PaintTracker for the named widget."""
        if widget_name not in self._trackers:
            self._trackers[widget_name] = PaintTracker(
                widget_name, self.max_samples_per_widget, self.measurement_window
            )
        return self._trackers[widget_name]

    def get_all_statistics(self) -> dict[str, PaintStatistics]:
        """Return statistics for all tracked widgets."""
        return {
            name: tracker.get_statistics()
            for name, tracker in self._trackers.items()
        }

    def reset(self) -> None:
        """Reset all trackers."""
        for tracker in self._trackers.values():
            tracker.reset()


@dataclass
class HeartbeatStatistics:
    """Statistics for GUI-thread heartbeat lateness."""
    count: int
    median_lateness_ms: float | None
    p95_lateness_ms: float | None
    p99_lateness_ms: float | None
    max_lateness_ms: float | None


class HeartbeatMonitor(QObject):
    """Monitor GUI-thread responsiveness via timer heartbeat lateness.

    A short-interval timer fires repeatedly. Lateness is calculated as:
        lateness = max(0, elapsed_interval - expected_interval)

    Every heartbeat sample is recorded, including zero lateness values.
    This ensures median/P95/P99 represent the complete callback distribution,
    not just threshold exceedances.

    Limitations:
    - Timer resolution is approximately 1-4ms on Windows
    - Timer scheduling variability by the operating system
    - Operating system scheduling may cause false positives
    - Cannot detect lateness shorter than the expected interval
    - Does not identify which operation caused the delay
    - This is not exact event-loop blocking duration
    """

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        expected_interval_ms: int = 10,
        lateness_threshold_ms: int = 50,
        max_samples: int = 1000,
        measurement_window: MeasurementWindow | None = None,
    ):
        super().__init__(parent)
        self.expected_interval_ms = expected_interval_ms
        self.lateness_threshold_ms = lateness_threshold_ms
        self.max_samples = max_samples
        self.measurement_window = measurement_window

        self._last_fire_time: float | None = None
        self._last_window_fire_ns: int | None = None
        self._lateness_ms: Deque[float] = deque(maxlen=max_samples)

        self.timer = QTimer(self)
        self.timer.setInterval(expected_interval_ms)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self._on_heartbeat)

    def start(self) -> None:
        """Start the heartbeat monitor."""
        self._last_fire_time = time.perf_counter()
        self._last_window_fire_ns = (
            self.measurement_window.clock_ns()
            if self.measurement_window is not None
            else time.monotonic_ns()
        )
        self.timer.start()

    def stop(self) -> None:
        """Stop the heartbeat monitor."""
        self.timer.stop()

    def _on_heartbeat(self) -> None:
        """Called on each timer fire to record lateness."""
        now = time.perf_counter()
        window_now_ns = (
            self.measurement_window.clock_ns()
            if self.measurement_window is not None
            else time.monotonic_ns()
        )

        if self._last_fire_time is not None:
            elapsed_ms = (now - self._last_fire_time) * 1000
            # Calculate actual lateness beyond expected interval
            lateness_ms = max(0.0, elapsed_ms - self.expected_interval_ms)
            # Record every sample, including zero lateness
            self._lateness_ms.append(lateness_ms)
            if (
                self.measurement_window is not None
                and self._last_window_fire_ns is not None
            ):
                self.measurement_window.record_heartbeat(
                    lateness_ms, self._last_window_fire_ns, window_now_ns
                )

        self._last_fire_time = now
        self._last_window_fire_ns = window_now_ns

    def _percentile(self, values: Deque[float], percentile: float) -> float | None:
        """Calculate percentile using linear interpolation."""
        if not values:
            return None

        count = len(values)
        if count == 1:
            return values[0]

        sorted_values = sorted(values)
        target_rank = (count - 1) * percentile / 100
        lower_index = int(target_rank)
        upper_index = min(lower_index + 1, count - 1)

        if lower_index == upper_index:
            return sorted_values[lower_index]

        fraction = target_rank - lower_index
        lower_value = sorted_values[lower_index]
        upper_value = sorted_values[upper_index]

        return lower_value + fraction * (upper_value - lower_value)

    def get_statistics(self) -> HeartbeatStatistics:
        """Return heartbeat lateness statistics."""
        return HeartbeatStatistics(
            count=len(self._lateness_ms),
            median_lateness_ms=self._percentile(self._lateness_ms, 50),
            p95_lateness_ms=self._percentile(self._lateness_ms, 95),
            p99_lateness_ms=self._percentile(self._lateness_ms, 99),
            max_lateness_ms=max(self._lateness_ms) if self._lateness_ms else None,
        )

    def reset(self) -> None:
        """Clear all collected data."""
        self._last_fire_time = None
        self._last_window_fire_ns = None
        self._lateness_ms.clear()


@dataclass
class OperationRecord:
    """Single operation timing record."""
    name: str
    duration_ms: float
    timestamp: float


@dataclass
class OperationStatistics:
    """Statistics for a named operation."""
    name: str
    count: int
    median_duration_ms: float | None
    p95_duration_ms: float | None
    p99_duration_ms: float | None
    min_duration_ms: float | None
    max_duration_ms: float | None


class OperationTimer:
    """Time specific operations via context manager.

    Measures elapsed wall-clock time for wrapped operations. This measures
    the callback processing time only, not asynchronous work (engine or
    database queries running on worker threads).

    Use this context manager to time complete callbacks, including early
    return paths. This gives the actual total callback cost.
    """

    def __init__(
        self,
        max_records_per_name: int = 1000,
        measurement_window: MeasurementWindow | None = None,
    ):
        self.max_records_per_name = max_records_per_name
        self.measurement_window = measurement_window
        self._records: dict[str, Deque[OperationRecord]] = {}

    @contextmanager
    def measure(self, name: str) -> Iterator[None]:
        """Context manager to time an operation."""
        start = time.perf_counter()
        window_start_ns = (
            self.measurement_window.clock_ns()
            if (
                self.measurement_window is not None
                and self.measurement_window.collecting
            )
            else None
        )
        try:
            yield
        finally:
            ended = time.perf_counter()
            duration_ms = (ended - start) * 1000
            window_end_ns = (
                self.measurement_window.clock_ns()
                if (
                    self.measurement_window is not None
                    and window_start_ns is not None
                )
                else None
            )

            if name not in self._records:
                self._records[name] = deque(maxlen=self.max_records_per_name)

            self._records[name].append(
                OperationRecord(name, duration_ms, time.time())
            )
            if (
                self.measurement_window is not None
                and window_start_ns is not None
                and window_end_ns is not None
            ):
                self.measurement_window.record_operation(
                    name, window_start_ns, window_end_ns
                )

    def _percentile(self, values: Deque[OperationRecord], percentile: float) -> float | None:
        """Calculate percentile using linear interpolation."""
        if not values:
            return None

        count = len(values)
        if count == 1:
            return values[0].duration_ms

        sorted_durations = sorted(r.duration_ms for r in values)
        target_rank = (count - 1) * percentile / 100
        lower_index = int(target_rank)
        upper_index = min(lower_index + 1, count - 1)

        if lower_index == upper_index:
            return sorted_durations[lower_index]

        fraction = target_rank - lower_index
        lower_value = sorted_durations[lower_index]
        upper_value = sorted_durations[upper_index]

        return lower_value + fraction * (upper_value - lower_value)

    def get_statistics(self, name: str) -> OperationStatistics:
        """Return statistics for a specific operation."""
        if name not in self._records or not self._records[name]:
            return OperationStatistics(
                name=name,
                count=0,
                median_duration_ms=None,
                p95_duration_ms=None,
                p99_duration_ms=None,
                min_duration_ms=None,
                max_duration_ms=None,
            )

        records = self._records[name]
        durations = [r.duration_ms for r in records]

        return OperationStatistics(
            name=name,
            count=len(durations),
            median_duration_ms=self._percentile(records, 50),
            p95_duration_ms=self._percentile(records, 95),
            p99_duration_ms=self._percentile(records, 99),
            min_duration_ms=min(durations),
            max_duration_ms=max(durations),
        )

    def get_all_statistics(self) -> dict[str, OperationStatistics]:
        """Return statistics for all tracked operations."""
        return {name: self.get_statistics(name) for name in self._records}

    def reset(self) -> None:
        """Clear all collected data."""
        self._records.clear()


@dataclass
class PerformanceReport:
    """Complete performance measurement report."""
    timestamp: str
    activation_method: str
    system_info: dict
    widget_paint_statistics: dict  # keyed by widget name
    heartbeat_statistics: dict
    operation_statistics: dict
    notes: list[str]


class PerformanceCollector:
    """Central collector for all instrumentation and report generation.

    Report writing is best-effort: failures during report generation or
    saving are logged but never affect application shutdown or behavior.
    """

    def __init__(self):
        self.measurement_window = MeasurementWindow()
        self.paint_registry = WidgetPaintRegistry(
            measurement_window=self.measurement_window
        )
        self.heartbeat_monitor = HeartbeatMonitor(
            measurement_window=self.measurement_window
        )
        self.operation_timer = OperationTimer(
            measurement_window=self.measurement_window
        )
        self.resource_sampler = ProcessResourceSampler(
            clock_ns=self.measurement_window.clock_ns
        )
        self.resource_timer = QTimer()
        self.resource_timer.setInterval(250)
        self.resource_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.resource_timer.timeout.connect(self.sample_resource_usage)
        self.measurement_timer = QTimer()
        self.measurement_timer.setSingleShot(True)
        self.measurement_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._resource_sampling_error: str | None = None
        self._active = False

    def activate(self) -> None:
        """Activate all instrumentation."""
        if self._active:
            return
        self._active = True
        self.heartbeat_monitor.start()

    def deactivate(self) -> None:
        """Deactivate all instrumentation."""
        if not self._active:
            return
        self._active = False
        self.heartbeat_monitor.stop()

    def start_measurement_window(self) -> int:
        """Start the independent 60-second idle measurement window."""
        deadline_ns = self.measurement_window.start()
        self._resource_sampling_error = None
        self.resource_sampler = ProcessResourceSampler(
            clock_ns=self.measurement_window.clock_ns
        )
        self.sample_resource_usage()
        self.resource_timer.start()
        return deadline_ns

    def stop_measurement_window(self) -> int:
        """Stop the independent measurement window."""
        end_ns = self.measurement_window.stop()
        self.resource_timer.stop()
        return end_ns

    def finish_measurement_window_if_due(self) -> int:
        """Return nanoseconds remaining, or stop and return zero at deadline."""
        remaining_ns = self.measurement_window.deadline_ns - self.measurement_window.clock_ns()
        if remaining_ns > 0:
            return remaining_ns
        self.stop_measurement_window()
        return 0

    def sample_resource_usage(self) -> None:
        if not self.measurement_window.collecting:
            return
        try:
            timestamp_ns, cpu_percent, rss_bytes = self.resource_sampler.sample()
        except (OSError, ValueError) as exc:
            self._resource_sampling_error = str(exc)
            self.resource_timer.stop()
            LOGGER.warning("Process resource sampling stopped: %s", exc)
            return
        self.measurement_window.record_resource_sample(
            timestamp_ns, cpu_percent, rss_bytes
        )

    def generate_measurement_report(self) -> dict:
        report = self.measurement_window.generate_report()
        report["resource_sampling"] = {
            "interval_ms": self.resource_timer.interval(),
            "cpu_utilization_basis": "percent_of_one_logical_core",
            "memory_metric": self.resource_sampler.memory_metric,
            "overhead": (
                "Process CPU and resident-memory counters are sampled at 4 Hz; "
                "resource readings add measurement overhead."
            ),
            "limitations": (
                "CPU utilization may exceed 100% for multithreaded work. On "
                "non-Windows, non-Linux platforms memory uses peak RSS."
            ),
            "error": self._resource_sampling_error,
        }
        return report

    def reset(self) -> None:
        """Reset all collected metrics."""
        self.paint_registry.reset()
        self.heartbeat_monitor.reset()
        self.operation_timer.reset()

    def collect_system_info(self) -> dict:
        """Collect system and display information."""
        try:
            from PySide6.QtGui import QGuiApplication
            from PySide6.QtCore import QScreen

            app = QGuiApplication.instance()
            screen = app.primaryScreen() if app else None

            return {
                "platform": sys.platform,
                "python_version": sys.version,
                "cpu_count": os.cpu_count(),
                "screen_refresh_rate": screen.refreshRate() if screen else None,
                "screen_geometry": str(screen.geometry()) if screen else None,
                "screen_dpr": screen.devicePixelRatio() if screen else None,
            }
        except Exception:
            # Best-effort system info collection; return minimal info on failure
            return {
                "platform": sys.platform,
                "python_version": sys.version,
                "cpu_count": os.cpu_count(),
            }

    def generate_report(self) -> PerformanceReport:
        """Generate a complete performance report."""
        widget_stats = self.paint_registry.get_all_statistics()
        heartbeat_stats = self.heartbeat_monitor.get_statistics()
        operation_stats = self.operation_timer.get_all_statistics()

        # Convert dataclasses to dicts for JSON serialization
        return PerformanceReport(
            timestamp=datetime.now().isoformat(),
            activation_method=os.environ.get("ATOMIC_LAB_PERF", "none"),
            system_info=self.collect_system_info(),
            widget_paint_statistics={
                name: asdict(stats) for name, stats in widget_stats.items()
            },
            heartbeat_statistics=asdict(heartbeat_stats),
            operation_statistics={
                name: asdict(stats) for name, stats in operation_stats.items()
            },
            notes=[
                "Paint metrics measure per-widget render intervals, not compositor-presented frames.",
                "Paint durations are elapsed wall-clock time, not pure CPU time.",
                "Heartbeat lateness estimates event-loop unavailability; limited by timer resolution and OS scheduling.",
                "Frame timing does not establish actual display FPS or compositor behavior.",
                "Each widget has independent tracking; intervals are not combined across widgets.",
                "Overhead estimates are unverified and should not be treated as measured performance.",
            ],
        )

    def save_report(self, path: Path) -> bool:
        """Overwrite the full-run report as JSON and return whether it was saved.

        This is best-effort: any failure during report generation or
        writing is logged but does not raise an exception or affect
        application shutdown.
        """
        try:
            report = self.generate_report()
            with open(path, "w", encoding="utf-8") as f:
                json.dump(asdict(report), f, indent=2, default=str)
            return True
        except Exception as e:
            # Log the failure but do not raise - report writing is best-effort
            LOGGER.warning("Failed to save performance report: %s", e)
            return False

    def save_measurement_report(self, path: Path) -> bool:
        """Save the completed idle window without replacing an existing report."""
        try:
            report = self.generate_measurement_report()
            if os.environ.get("ATOMIC_LAB_MEASUREMENT_RUN_ID"):
                validate_idle_measurement_report(report)
            with open(path, "x", encoding="utf-8") as f:
                json.dump(report, f, indent=2, default=str)
            return True
        except Exception as e:
            LOGGER.warning("Failed to save idle measurement report: %s", e)
            return False

    def print_report(self) -> None:
        """Print report to stdout.

        This is best-effort: failures are logged but do not raise.
        """
        try:
            report = self.generate_report()
            print(json.dumps(asdict(report), indent=2, default=str))
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(f"Failed to print performance report: {e}")
