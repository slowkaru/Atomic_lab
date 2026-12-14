"""Unit tests for performance instrumentation.

These tests verify that the instrumentation classes work correctly
and that they properly handle edge cases like empty samples, single
samples, and small sample counts.
"""

import time
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtCore import Qt

from atomic_lab.gui.perf_instrument import (
    HeartbeatMonitor,
    MeasurementWindow,
    OperationTimer,
    PaintTracker,
    PerformanceCollector,
    ProcessResourceSampler,
    WidgetPaintRegistry,
    validate_idle_measurement_report,
)

from atomic_lab.gui.board_widget import BoardWidget


class TestPaintTracker:
    """Test PaintTracker class."""

    def test_paint_event_start_and_end(self):
        """Test that paint_event_start and paint_event_end record data."""
        tracker = PaintTracker("test_widget")
        tracker.paint_event_start()
        time.sleep(0.001)  # 1ms
        tracker.paint_event_end()

        stats = tracker.get_statistics()
        assert stats.count == 1
        assert stats.median_duration_ms is not None
        assert stats.median_duration_ms >= 1.0  # Should be at least 1ms

    def test_paint_event_without_start(self):
        """Test that paint_event_end without start is ignored."""
        tracker = PaintTracker("test_widget")
        tracker.paint_event_end()  # Should not raise

        stats = tracker.get_statistics()
        assert stats.count == 0

    def test_multiple_paint_events(self):
        """Test that multiple paint events are tracked correctly."""
        tracker = PaintTracker("test_widget")
        for _ in range(5):
            tracker.paint_event_start()
            time.sleep(0.001)
            tracker.paint_event_end()

        stats = tracker.get_statistics()
        assert stats.count == 5
        # With 5 paints, we have 4 intervals
        assert len(tracker._intervals_ms) == 4

    def test_interval_calculation(self):
        """Test that intervals are calculated correctly."""
        tracker = PaintTracker("test_widget")
        tracker.paint_event_start()
        tracker.paint_event_end()

        # First paint should not record an interval
        assert len(tracker._intervals_ms) == 0

        # Second paint should record interval
        tracker.paint_event_start()
        time.sleep(0.01)  # 10ms
        tracker.paint_event_end()

        assert len(tracker._intervals_ms) == 1
        assert tracker._intervals_ms[0] >= 10.0  # Should be at least 10ms

    def test_bounded_deque(self):
        """Test that bounded deque doesn't exceed max samples."""
        tracker = PaintTracker("test_widget", max_samples=3)
        for _ in range(5):
            tracker.paint_event_start()
            tracker.paint_event_end()

        # Should only have 3 samples (4 intervals would overflow to 3)
        assert len(tracker._intervals_ms) <= 3
        assert len(tracker._durations_ms) <= 3

    def test_empty_statistics(self):
        """Test statistics for empty tracker."""
        tracker = PaintTracker("test_widget")
        stats = tracker.get_statistics()

        assert stats.count == 0
        assert stats.median_interval_ms is None
        assert stats.median_duration_ms is None

    def test_single_sample_percentile(self):
        """Test percentile calculation with single sample."""
        tracker = PaintTracker("test_widget")
        tracker.paint_event_start()
        tracker.paint_event_end()

        stats = tracker.get_statistics()
        # With one sample, median should equal that sample
        assert stats.median_duration_ms is not None

    def test_percentile_linear_interpolation(self):
        """Test that percentile uses linear interpolation."""
        tracker = PaintTracker("test_widget")
        # Create 10 samples with known durations
        for i in range(10):
            tracker.paint_event_start()
            time.sleep(0.001 * (i + 1))  # 1ms, 2ms, ..., 10ms
            tracker.paint_event_end()

        stats = tracker.get_statistics()
        # P50 should be between 5ms and 6ms (linear interpolation)
        assert stats.median_duration_ms is not None
        assert 4.0 < stats.median_duration_ms < 7.0

    def test_reset(self):
        """Test reset functionality."""
        tracker = PaintTracker("test_widget")
        tracker.paint_event_start()
        tracker.paint_event_end()
        tracker.paint_event_start()
        tracker.paint_event_end()

        stats = tracker.get_statistics()
        assert stats.count == 2

        tracker.reset()
        stats = tracker.get_statistics()
        assert stats.count == 0


class TestPaintTrackerExceptionHandling:
    """Test that paint timing is finalized even when exceptions occur."""

    def test_paint_event_end_on_exception(self):
        """Test that paint_event_end is called even if paint implementation raises."""
        tracker = PaintTracker("test_widget")
        tracker.paint_event_start()

        # Simulate an exception during paint
        try:
            raise RuntimeError("Simulated paint error")
        except RuntimeError:
            tracker.paint_event_end()

        # Verify the tracker is not left with an active paint measurement
        assert tracker._current_paint_start_time is None

        # Verify the paint was recorded
        stats = tracker.get_statistics()
        assert stats.count == 1
        assert stats.median_duration_ms is not None

    def test_paint_event_end_on_exception_via_finally(self):
        """Test that paint_event_end is called via finally block on exception."""
        tracker = PaintTracker("test_widget")
        tracker.paint_event_start()

        # Simulate the try/finally pattern used in board_widget.py
        try:
            try:
                raise RuntimeError("Simulated paint error")
            finally:
                tracker.paint_event_end()
        except RuntimeError:
            pass

        # Verify the tracker is not left with an active paint measurement
        assert tracker._current_paint_start_time is None

        # Verify the paint was recorded
        stats = tracker.get_statistics()
        assert stats.count == 1
        assert stats.median_duration_ms is not None

    def test_subsequent_paint_after_exception(self):
        """Test that a subsequent paint can be measured correctly after an exception."""
        tracker = PaintTracker("test_widget")

        # First paint with exception
        tracker.paint_event_start()
        try:
            try:
                raise RuntimeError("Simulated paint error")
            finally:
                tracker.paint_event_end()
        except RuntimeError:
            pass

        # Second paint should work normally
        tracker.paint_event_start()
        time.sleep(0.001)
        tracker.paint_event_end()

        stats = tracker.get_statistics()
        assert stats.count == 2
        assert stats.median_duration_ms is not None


class TestBoardWidgetPaintInstrumentation:
    """Test BoardWidget paint instrumentation with exception handling."""

    @pytest.fixture
    def qapp(self):
        """Provide QApplication for Qt tests."""
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        return app

    def test_paint_event_finalizes_timing_on_exception(self, qapp):
        """Test that paint_event_end is called even when paint implementation raises."""
        board = BoardWidget()
        tracker = PaintTracker("test_board")
        board._perf_paint_tracker = tracker

        # Mock _paint_board to raise an exception
        with patch.object(board, "_paint_board", side_effect=RuntimeError("Simulated paint error")):
            # The exception should propagate, but paint_event_end should still be called
            with pytest.raises(RuntimeError):
                board.paintEvent(None)

        # Verify the tracker is not left with an active paint measurement
        assert tracker._current_paint_start_time is None

        # Verify the paint was recorded
        stats = tracker.get_statistics()
        assert stats.count == 1
        assert stats.median_duration_ms is not None

    def test_paint_event_without_tracker(self, qapp):
        """Test that paintEvent works normally without tracker."""
        board = BoardWidget()
        board._perf_paint_tracker = None

        # Should not raise
        board.paintEvent(None)

    def test_paint_event_with_tracker_normal(self, qapp):
        """Test that paintEvent works normally with tracker."""
        board = BoardWidget()
        tracker = PaintTracker("test_board")
        board._perf_paint_tracker = tracker

        # Should not raise
        board.paintEvent(None)

        # Verify the paint was recorded
        stats = tracker.get_statistics()
        assert stats.count == 1
        assert stats.median_duration_ms is not None

    def test_subsequent_paint_after_exception(self, qapp):
        """Test that a subsequent paint can be measured correctly after an exception."""
        board = BoardWidget()
        tracker = PaintTracker("test_board")
        board._perf_paint_tracker = tracker

        # First paint with exception
        with patch.object(board, "_paint_board", side_effect=RuntimeError("Simulated paint error")):
            with pytest.raises(RuntimeError):
                board.paintEvent(None)

        # Second paint should work normally
        board.paintEvent(None)

        # Should have 2 recorded paints
        stats = tracker.get_statistics()
        assert stats.count == 2


class TestWidgetPaintRegistry:
    """Test WidgetPaintRegistry class."""

    def test_tracker_creation(self):
        """Test that trackers are created on demand."""
        registry = WidgetPaintRegistry()
        tracker1 = registry.get_tracker("widget1")
        tracker2 = registry.get_tracker("widget2")

        assert tracker1 is not tracker2
        assert tracker1.widget_name == "widget1"
        assert tracker2.widget_name == "widget2"

    def test_tracker_reuse(self):
        """Test that the same tracker is returned for the same name."""
        registry = WidgetPaintRegistry()
        tracker1 = registry.get_tracker("widget1")
        tracker2 = registry.get_tracker("widget1")

        assert tracker1 is tracker2

    def test_independent_tracking(self):
        """Test that different widgets are tracked independently."""
        registry = WidgetPaintRegistry()
        tracker1 = registry.get_tracker("widget1")
        tracker2 = registry.get_tracker("widget2")

        # Paint widget1
        tracker1.paint_event_start()
        tracker1.paint_event_end()

        # Paint widget2
        tracker2.paint_event_start()
        tracker2.paint_event_end()

        # Each should have independent count
        assert tracker1.get_statistics().count == 1
        assert tracker2.get_statistics().count == 1

        # Intervals should be independent (no interval between widget1 and widget2)
        assert len(tracker1._intervals_ms) == 0
        assert len(tracker2._intervals_ms) == 0

    def test_get_all_statistics(self):
        """Test getting statistics for all trackers."""
        registry = WidgetPaintRegistry()
        tracker1 = registry.get_tracker("widget1")
        tracker2 = registry.get_tracker("widget2")

        tracker1.paint_event_start()
        tracker1.paint_event_end()
        tracker2.paint_event_start()
        tracker2.paint_event_end()

        all_stats = registry.get_all_statistics()
        assert "widget1" in all_stats
        assert "widget2" in all_stats
        assert all_stats["widget1"].count == 1
        assert all_stats["widget2"].count == 1

    def test_reset(self):
        """Test reset clears all trackers."""
        registry = WidgetPaintRegistry()
        tracker1 = registry.get_tracker("widget1")
        tracker2 = registry.get_tracker("widget2")

        tracker1.paint_event_start()
        tracker1.paint_event_end()
        tracker2.paint_event_start()
        tracker2.paint_event_end()

        registry.reset()

        assert tracker1.get_statistics().count == 0
        assert tracker2.get_statistics().count == 0


class TestHeartbeatMonitor:
    """Test HeartbeatMonitor class."""

    @pytest.fixture
    def qapp(self):
        """Provide QApplication for Qt tests."""
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
        if app is None:
            app = QApplication([])
        return app

    def test_initialization(self, qapp):
        """Test that HeartbeatMonitor initializes correctly."""
        monitor = HeartbeatMonitor()
        assert monitor.expected_interval_ms == 10
        assert monitor.lateness_threshold_ms == 50
        assert len(monitor._lateness_ms) == 0

    def test_start_and_stop(self, qapp):
        """Test start and stop functionality."""
        monitor = HeartbeatMonitor()
        monitor.start()
        assert monitor.timer.isActive()
        monitor.stop()
        assert not monitor.timer.isActive()

    def test_lateness_calculation(self, qapp):
        """Test that lateness is calculated as max(0, elapsed - expected)."""
        monitor = HeartbeatMonitor(expected_interval_ms=10)
        monitor.start()

        # Simulate a heartbeat with elapsed time < expected (should be 0 lateness)
        monitor._last_fire_time = time.perf_counter() - 0.005  # 5ms ago
        monitor._on_heartbeat()
        assert len(monitor._lateness_ms) == 1
        assert monitor._lateness_ms[0] == 0.0  # No lateness

        monitor.stop()

    def test_lateness_positive(self, qapp):
        """Test that positive lateness is recorded."""
        monitor = HeartbeatMonitor(expected_interval_ms=10)
        monitor.start()

        # Simulate a heartbeat with elapsed time > expected
        monitor._last_fire_time = time.perf_counter() - 0.060  # 60ms ago
        monitor._on_heartbeat()
        assert len(monitor._lateness_ms) == 1
        # Lateness should be approximately 50ms (60 - 10)
        assert monitor._lateness_ms[0] >= 49.0
        assert monitor._lateness_ms[0] <= 51.0

        monitor.stop()

    def test_every_sample_recorded(self, qapp):
        """Test that every heartbeat sample is recorded, including zero lateness."""
        monitor = HeartbeatMonitor(expected_interval_ms=10)
        monitor.start()

        # First heartbeat with zero lateness
        monitor._last_fire_time = time.perf_counter() - 0.005
        monitor._on_heartbeat()

        # Second heartbeat with positive lateness
        monitor._last_fire_time = time.perf_counter() - 0.060
        monitor._on_heartbeat()

        # Should have 2 samples
        assert len(monitor._lateness_ms) == 2
        assert monitor._lateness_ms[0] == 0.0
        assert monitor._lateness_ms[1] >= 49.0

        monitor.stop()

    def test_bounded_deque(self, qapp):
        """Test that bounded deque doesn't exceed max samples."""
        monitor = HeartbeatMonitor(expected_interval_ms=10, max_samples=5)
        monitor.start()

        # Add 10 samples
        for _ in range(10):
            monitor._last_fire_time = time.perf_counter() - 0.060
            monitor._on_heartbeat()

        assert len(monitor._lateness_ms) <= 5

        monitor.stop()

    def test_empty_statistics(self, qapp):
        """Test statistics for empty monitor."""
        monitor = HeartbeatMonitor()
        stats = monitor.get_statistics()

        assert stats.count == 0
        assert stats.median_lateness_ms is None

    def test_percentile_calculation(self, qapp):
        """Test percentile calculation."""
        monitor = HeartbeatMonitor(expected_interval_ms=10)
        monitor.start()

        # Add samples with known lateness (elapsed times 11ms to 20ms)
        # Lateness = max(0, elapsed - expected) = max(0, elapsed - 10ms)
        # So lateness values will be 1ms, 2ms, ..., 10ms
        for i in range(10):
            monitor._last_fire_time = time.perf_counter() - (0.011 + i * 0.001)  # 11ms, 12ms, ..., 20ms
            monitor._on_heartbeat()

        stats = monitor.get_statistics()
        assert stats.count == 10
        assert stats.median_lateness_ms is not None
        # Median should be around 5.5ms (middle of 1-10ms range)
        assert 4.0 < stats.median_lateness_ms < 7.0

        monitor.stop()

    def test_reset(self, qapp):
        """Test reset functionality."""
        monitor = HeartbeatMonitor(expected_interval_ms=10)
        monitor.start()

        monitor._last_fire_time = time.perf_counter() - 0.060
        monitor._on_heartbeat()

        stats = monitor.get_statistics()
        assert stats.count == 1

        monitor.reset()
        stats = monitor.get_statistics()
        assert stats.count == 0

        monitor.stop()


class TestOperationTimer:
    """Test OperationTimer class."""

    def test_measure_context_manager(self):
        """Test that measure context manager times operations."""
        timer = OperationTimer()
        with timer.measure("test_operation"):
            time.sleep(0.001)  # 1ms

        stats = timer.get_statistics("test_operation")
        assert stats.count == 1
        assert stats.median_duration_ms is not None
        assert stats.median_duration_ms >= 1.0  # Should be at least 1ms

    def test_measure_with_exception(self):
        """Test that measure records timing even with exception."""
        timer = OperationTimer()
        with pytest.raises(ValueError):
            with timer.measure("test_operation"):
                time.sleep(0.001)
                raise ValueError("Test exception")

        stats = timer.get_statistics("test_operation")
        assert stats.count == 1
        assert stats.median_duration_ms is not None

    def test_multiple_operations(self):
        """Test that multiple operations are tracked separately."""
        timer = OperationTimer()
        with timer.measure("operation1"):
            time.sleep(0.001)
        with timer.measure("operation2"):
            time.sleep(0.002)

        stats1 = timer.get_statistics("operation1")
        stats2 = timer.get_statistics("operation2")

        assert stats1.count == 1
        assert stats2.count == 1
        assert stats1.median_duration_ms < stats2.median_duration_ms

    def test_empty_statistics(self):
        """Test statistics for non-existent operation."""
        timer = OperationTimer()
        stats = timer.get_statistics("nonexistent")

        assert stats.count == 0
        assert stats.median_duration_ms is None

    def test_get_all_statistics(self):
        """Test getting statistics for all operations."""
        timer = OperationTimer()
        with timer.measure("op1"):
            time.sleep(0.001)
        with timer.measure("op2"):
            time.sleep(0.002)

        all_stats = timer.get_all_statistics()
        assert "op1" in all_stats
        assert "op2" in all_stats
        assert all_stats["op1"].count == 1
        assert all_stats["op2"].count == 1

    def test_bounded_deque(self):
        """Test that bounded deque doesn't exceed max samples."""
        timer = OperationTimer(max_records_per_name=3)
        for _ in range(5):
            with timer.measure("test_operation"):
                pass

        stats = timer.get_statistics("test_operation")
        assert stats.count <= 3

    def test_reset(self):
        """Test reset functionality."""
        timer = OperationTimer()
        with timer.measure("test_operation"):
            pass

        stats = timer.get_statistics("test_operation")
        assert stats.count == 1

        timer.reset()
        stats = timer.get_statistics("test_operation")
        assert stats.count == 0


class TestPerformanceCollector:
    """Test PerformanceCollector class."""

    def test_initialization(self):
        """Test that PerformanceCollector initializes correctly."""
        collector = PerformanceCollector()
        assert collector._active is False
        assert hasattr(collector, "paint_registry")
        assert hasattr(collector, "heartbeat_monitor")
        assert hasattr(collector, "operation_timer")

    def test_activate_and_deactivate(self):
        """Test activation and deactivation."""
        collector = PerformanceCollector()
        assert collector._active is False

        collector.activate()
        assert collector._active is True

        collector.deactivate()
        assert collector._active is False

    def test_double_activation(self):
        """Test that double activation is safe."""
        collector = PerformanceCollector()
        collector.activate()
        collector.activate()  # Should not raise
        assert collector._active is True

    def test_double_deactivation(self):
        """Test that double deactivation is safe."""
        collector = PerformanceCollector()
        collector.deactivate()  # Should not raise
        assert collector._active is False

    def test_reset(self):
        """Test reset clears all metrics."""
        collector = PerformanceCollector()
        collector.paint_registry.get_tracker("widget1").paint_event_start()
        collector.paint_registry.get_tracker("widget1").paint_event_end()
        collector.operation_timer.measure("test")

        collector.reset()

        stats = collector.paint_registry.get_tracker("widget1").get_statistics()
        assert stats.count == 0

    @patch.dict("os.environ", {"ATOMIC_LAB_PERF": "1"})
    def test_collect_system_info(self):
        """Test system info collection."""
        collector = PerformanceCollector()
        info = collector.collect_system_info()

        assert "platform" in info
        assert "python_version" in info
        assert "cpu_count" in info

    @patch.dict("os.environ", {"ATOMIC_LAB_PERF": "1"})
    def test_generate_report(self):
        """Test report generation."""
        collector = PerformanceCollector()
        collector.paint_registry.get_tracker("widget1").paint_event_start()
        collector.paint_registry.get_tracker("widget1").paint_event_end()
        with collector.operation_timer.measure("test_op"):
            pass

        report = collector.generate_report()

        assert report.timestamp is not None
        assert report.activation_method == "1"
        assert "widget1" in report.widget_paint_statistics
        assert "test_op" in report.operation_statistics
        assert len(report.notes) > 0

    @patch.dict("os.environ", {"ATOMIC_LAB_PERF": "1"})
    def test_save_report_best_effort(self, tmp_path):
        """Test that save_report is best-effort and doesn't raise."""
        collector = PerformanceCollector()
        report_path = tmp_path / "test_report.json"

        # Should not raise even if there are no samples
        assert collector.save_report(report_path) is True
        assert report_path.exists()

    @patch.dict("os.environ", {"ATOMIC_LAB_PERF": "1"})
    def test_save_report_with_invalid_path(self, tmp_path):
        """Test that save_report handles invalid paths gracefully."""
        collector = PerformanceCollector()
        # Try to save to a non-existent directory
        invalid_path = tmp_path / "nonexistent" / "subdir" / "report.json"

        # Should not raise
        assert collector.save_report(invalid_path) is False

    def test_full_report_overwrites_and_idle_report_is_exclusive(self, tmp_path):
        collector = PerformanceCollector()
        full_report = tmp_path / "full.json"
        idle_report = tmp_path / "idle.json"
        full_report.write_text("preserve full", encoding="utf-8")
        idle_report.write_text("preserve idle", encoding="utf-8")
        collector.measurement_window.start()
        collector.measurement_window.clock_ns = time.monotonic_ns
        deadline = collector.measurement_window.deadline_ns
        collector.measurement_window.clock_ns = lambda: deadline
        collector.measurement_window.stop()

        assert collector.save_report(full_report) is True
        assert collector.save_measurement_report(idle_report) is False

        assert "timestamp" in full_report.read_text(encoding="utf-8")
        assert idle_report.read_text(encoding="utf-8") == "preserve idle"

    @patch.dict("os.environ", {"ATOMIC_LAB_PERF": "1"})
    def test_print_report(self):
        """Test print_report doesn't raise."""
        collector = PerformanceCollector()
        # Should not raise
        collector.print_report()


class ManualClock:
    def __init__(self, value: int = 0):
        self.value = value

    def __call__(self) -> int:
        return self.value


def make_window(
    clock: ManualClock,
    *,
    duration_seconds: float = 60,
    max_samples: int = 100000,
) -> MeasurementWindow:
    return MeasurementWindow(
        duration_seconds=duration_seconds,
        max_samples=max_samples,
        clock_ns=clock,
        wall_clock=lambda: datetime(2026, 1, 1),
    )


def test_window_accepts_only_samples_inside_boundaries():
    clock = ManualClock(100)
    window = make_window(clock, duration_seconds=0.0000001)
    window.start()

    window.record_operation("before", 90, 99)
    window.record_operation("inside", 110, 150)
    window.record_operation("crossing", 150, 201)
    clock.value = 200
    window.record_operation("deadline", 190, 200)

    report = window.generate_report()
    assert set(report["operation_statistics"]) == {"inside"}
    assert report["operation_statistics"]["inside"]["count"] == 1
    assert report["window"]["actual_elapsed_seconds"] == pytest.approx(0.0000001)


def test_paint_intervals_use_only_paints_wholly_inside_window():
    clock = ManualClock(100)
    window = make_window(clock, duration_seconds=0.0000001)
    tracker = PaintTracker("board", measurement_window=window)

    tracker.paint_event_start()
    clock.value = 95
    tracker.paint_event_end()
    window.start()

    clock.value = 105
    tracker.paint_event_start()
    clock.value = 110
    tracker.paint_event_end()
    clock.value = 120
    tracker.paint_event_start()
    clock.value = 145
    tracker.paint_event_end()
    clock.value = 190
    tracker.paint_event_start()
    clock.value = 200
    tracker.paint_event_end()

    stats = window.generate_report()["widget_paint_statistics"]["board"]
    assert stats["count"] == 2
    assert stats["median_interval_ms"] == pytest.approx(0.000035)


def test_heartbeat_retains_samples_for_full_window_and_reports_overflow():
    clock = ManualClock()
    window = make_window(clock, max_samples=2)
    window.start()
    for tick in range(1, 6001):
        clock.value = tick * 10_000_000
        window.record_heartbeat(0.5, clock.value - 10_000_000, clock.value)

    clock.value = 60_000_000_000
    window.stop()
    report = window.generate_report()
    assert report["heartbeat_statistics"]["count"] == 5999
    assert report["window"]["dropped_samples"] == 0
    assert report["window"]["overflow"] is False

    heartbeat_clock = ManualClock()
    heartbeat_window = MeasurementWindow(
        duration_seconds=0.001,
        max_samples=2,
        heartbeat_interval_ms=1,
        clock_ns=heartbeat_clock,
        wall_clock=lambda: datetime(2026, 1, 1),
    )
    heartbeat_window.start()
    for tick in range(1, 7):
        heartbeat_clock.value = tick
        heartbeat_window.record_heartbeat(0.5, tick - 1, tick)
    heartbeat_clock.value = 1_000_000
    heartbeat_window.stop()
    heartbeat_overflow = heartbeat_window.generate_report()
    assert heartbeat_overflow["heartbeat_statistics"]["count"] == 5
    assert heartbeat_overflow["window"]["dropped_samples"] == 1
    assert heartbeat_overflow["window"]["overflow"] is True

    overflow_clock = ManualClock()
    overflow_window = make_window(
        overflow_clock, duration_seconds=1, max_samples=2
    )
    overflow_tracker = PaintTracker(
        "board", measurement_window=overflow_window
    )
    overflow_window.start()
    for tick in range(4):
        overflow_clock.value = tick * 10
        overflow_tracker.paint_event_start()
        overflow_clock.value += 1
        overflow_tracker.paint_event_end()
    overflow_clock.value = 1_000_000_000
    overflow_window.stop()
    overflow_report = overflow_window.generate_report()
    assert overflow_report["window"]["dropped_samples"] > 0
    assert overflow_report["window"]["overflow"] is True


def test_heartbeat_requires_both_ticks_inside_the_window():
    clock = ManualClock(100)
    window = make_window(clock, duration_seconds=0.0000001)
    window.start()

    window.record_heartbeat(1.0, 90, 110)
    assert len(window._heartbeat_lateness) == 0

    window.record_heartbeat(2.0, 99, 110)
    assert len(window._heartbeat_lateness) == 0

    window.record_heartbeat(3.0, 100, 110)
    window.record_heartbeat(4.0, 110, 199)
    clock.value = 200
    window.record_heartbeat(5.0, 199, 200)

    report = window.generate_report()
    assert report["heartbeat_statistics"]["count"] == 2
    assert list(window._heartbeat_lateness) == [3.0, 4.0]
    assert report["window"]["end_monotonic_ns"] == 200


def test_heartbeat_monitor_uses_one_monotonic_clock_for_window_samples():
    clock = ManualClock(90)
    window = make_window(clock, duration_seconds=0.0000001)
    monitor = HeartbeatMonitor(measurement_window=window)
    window.start()
    monitor._last_fire_time = time.perf_counter()
    monitor._last_window_fire_ns = 89
    clock.value = 110
    monitor._on_heartbeat()
    assert len(window._heartbeat_lateness) == 0

    monitor._last_fire_time = time.perf_counter()
    clock.value = 120
    monitor._on_heartbeat()
    assert len(window._heartbeat_lateness) == 1


def test_operation_crossing_window_edges_is_excluded():
    clock = ManualClock(1_000)
    window = make_window(clock, duration_seconds=0.0000001)
    window.start()
    window.record_operation("started_before", 999, 1_010)
    window.record_operation("completed_inside", 1_010, 1_050)
    window.record_operation("completed_after", 1_050, 1_101)
    clock.value = 1_101
    window.record_operation("after", 1_101, 1_102)
    report = window.generate_report()
    assert list(report["operation_statistics"]) == ["completed_inside"]


def test_measurement_window_duration_uses_monotonic_boundaries():
    clock = ManualClock(5)
    window = make_window(clock)
    deadline = window.start()
    clock.value = deadline
    assert window.stop() == deadline
    report = window.generate_report()
    assert report["window"]["start_monotonic_ns"] == 5
    assert report["window"]["end_monotonic_ns"] == deadline
    assert report["window"]["actual_elapsed_seconds"] == 60


def _valid_measurement_report() -> dict:
    return {
        "report_type": "idle_measurement",
        "activation_method": "explicit_readiness_confirmation",
        "window": {
            "duration_seconds": 60,
            "actual_elapsed_seconds": 60.0,
            "start_monotonic_ns": 10,
            "end_monotonic_ns": 60_000_000_010,
            "start_time": "start",
            "end_time": "end",
            "dropped_samples": 0,
            "overflow": False,
        },
        "heartbeat_statistics": {"count": 5000},
        "resource_statistics": {
            "process_cpu_percent": {"count": 200},
            "process_rss_bytes": {"count": 200},
        },
        "resource_sampling": {"error": None},
        "widget_paint_statistics": {},
        "operation_statistics": {},
    }


def test_idle_measurement_report_requires_complete_exact_window():
    validate_idle_measurement_report(_valid_measurement_report())


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda report: report["window"].update(end_monotonic_ns=59_999_999_999),
            "exact 60-second",
        ),
        (
            lambda report: report["window"].update(dropped_samples=1, overflow=True),
            "dropped or overflowed",
        ),
        (
            lambda report: report["resource_statistics"]["process_rss_bytes"].update(
                count=199
            ),
            "incomplete samples",
        ),
        (
            lambda report: report["resource_sampling"].update(error="sample failed"),
            "resource sampling is incomplete",
        ),
        (
            lambda report: report.pop("heartbeat_statistics"),
            "missing heartbeat_statistics/count",
        ),
    ],
)
def test_idle_measurement_report_rejects_integrity_failures(mutate, message):
    report = _valid_measurement_report()
    mutate(report)
    with pytest.raises(ValueError, match=message):
        validate_idle_measurement_report(report)


def test_measurement_window_cannot_stop_before_its_deadline():
    clock = ManualClock(5)
    window = make_window(clock)
    deadline = window.start()
    with pytest.raises(RuntimeError, match="deadline has not elapsed"):
        window.stop()
    clock.value = deadline
    assert window.stop() == deadline


def test_deadline_callback_reschedules_early_and_finishes_at_or_after_deadline(tmp_path):
    clock = ManualClock(1_000)
    collector = PerformanceCollector()
    collector.measurement_window.clock_ns = clock
    deadline = collector.start_measurement_window()

    clock.value = deadline - 1
    assert collector.finish_measurement_window_if_due() == 1
    assert collector.measurement_window.end_monotonic_ns is None
    early_report = tmp_path / "early.json"
    assert collector.save_measurement_report(early_report) is False
    assert not early_report.exists()

    clock.value = deadline
    assert collector.finish_measurement_window_if_due() == 0
    assert collector.measurement_window.end_monotonic_ns == deadline
    assert collector.save_measurement_report(tmp_path / "exact.json") is True

    late_clock = ManualClock(1_000)
    late_collector = PerformanceCollector()
    late_collector.measurement_window.clock_ns = late_clock
    late_deadline = late_collector.start_measurement_window()
    late_clock.value = late_deadline + 250_000_000
    assert late_collector.finish_measurement_window_if_due() == 0
    assert late_collector.measurement_window.end_monotonic_ns == late_deadline


def test_resource_sampler_and_report_capture_cpu_and_rss_deterministically():
    clock = ManualClock()
    cpu_values = iter((0.0, 0.05, 0.2))
    rss_values = iter((1000, 1100, 1200))
    sampler = ProcessResourceSampler(
        clock_ns=clock,
        cpu_reader=lambda: next(cpu_values),
        rss_reader=lambda: next(rss_values),
    )
    window = make_window(clock, duration_seconds=0.1)
    window.start()
    for tick in (0, 20_000_000, 40_000_000):
        clock.value = tick
        timestamp, cpu_percent, rss_bytes = sampler.sample()
        window.record_resource_sample(timestamp, cpu_percent, rss_bytes)
    clock.value = 100_000_000
    window.stop()
    report = window.generate_report()
    assert report["resource_statistics"]["process_cpu_percent"]["count"] == 2
    assert report["resource_statistics"]["process_cpu_percent"]["median_percent_of_one_logical_core"] == pytest.approx(500)
    assert report["resource_statistics"]["process_rss_bytes"]["count"] == 3
    assert report["resource_statistics"]["process_rss_bytes"]["median_bytes"] == 1100


def test_full_run_report_shape_and_statistics_remain_independent():
    clock = ManualClock(100)
    collector = PerformanceCollector()
    collector.measurement_window.clock_ns = clock
    collector.measurement_window.duration_seconds = 0.0000002
    tracker = collector.paint_registry.get_tracker("board")
    tracker.paint_event_start()
    tracker.paint_event_end()
    collector.start_measurement_window()
    clock.value = 200
    tracker.paint_event_start()
    tracker.paint_event_end()
    clock.value = 300
    collector.stop_measurement_window()

    full_report = collector.generate_report()
    idle_report = collector.generate_measurement_report()
    assert set(vars(full_report)) == {
        "timestamp",
        "activation_method",
        "system_info",
        "widget_paint_statistics",
        "heartbeat_statistics",
        "operation_statistics",
        "notes",
    }
    assert full_report.widget_paint_statistics["board"]["count"] == 2
    assert idle_report["widget_paint_statistics"]["board"]["count"] == 1


def test_measurement_is_not_started_when_instrumentation_is_disabled():
    collector = PerformanceCollector()
    assert not collector._active
    assert collector.measurement_window.start_monotonic_ns is None
    assert not collector.resource_timer.isActive()
    assert collector.measurement_timer.timerType() == Qt.TimerType.PreciseTimer
