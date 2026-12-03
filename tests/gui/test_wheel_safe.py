"""Feature 3 acceptance: wheel / touchpad scrolling must never edit settings.

These tests exercise real Qt behaviour by delivering genuine ``QWheelEvent``
objects to the controls and checking that explicit programmatic changes still
work. They do not rely on stylesheet or inheritance checks alone.
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication, QLabel, QScrollArea, QVBoxLayout, QWidget

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.gui.import_page import ImportPage
from atomic_lab.gui.settings_page import SettingsPage
from atomic_lab.gui.wheel_safe import (
    WheelSafeComboBox,
    WheelSafeDoubleSpinBox,
    WheelSafeSlider,
    WheelSafeSpinBox,
)
from atomic_lab.storage.database import Database


class _WheelCounter(QObject):
    """Records how many wheel events actually reach a widget."""

    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def eventFilter(self, obj, event):  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.Wheel:
            self.count += 1
        return False


def _wheel(widget, dy: int = 120) -> None:
    """Deliver a synthetic wheel event straight to ``widget`` (no propagation)."""
    center = widget.rect().center()
    event = QWheelEvent(
        QPointF(center),
        QPointF(widget.mapToGlobal(center)),
        QPoint(0, 0),
        QPoint(0, dy),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(widget, event)


def _deliver_wheel(widget, dy: int = 120) -> None:
    """Mimic ``QWidgetWindow::handleWheelEvent``.

    A real wheel event starts at the widget under the cursor and is walked up
    the parent chain until some widget accepts it. Synthetic ``sendEvent`` calls
    skip that step, so we reproduce it here to exercise the true propagation
    path that lets an ignoring control hand the scroll to its panel.
    """
    target = widget
    while target is not None:
        local = target.mapFrom(widget, widget.rect().center())
        event = QWheelEvent(
            QPointF(local),
            QPointF(target.mapToGlobal(local)),
            QPoint(0, 0),
            QPoint(0, dy),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(target, event)
        if event.isAccepted():
            return
        target = target.parentWidget()


def _prepare(qtbot, widget):
    qtbot.addWidget(widget)
    widget.show()
    qtbot.waitExposed(widget)
    counter = _WheelCounter()
    widget.installEventFilter(counter)
    return counter


def test_wheel_safe_spin_box_ignores_wheel_but_keeps_explicit_changes(qtbot) -> None:
    spin = WheelSafeSpinBox()
    spin.setRange(1, 99)
    spin.setValue(5)
    counter = _prepare(qtbot, spin)

    _wheel(spin, 120)
    _wheel(spin, -120)

    assert counter.count >= 1, "wheel events should still reach the widget"
    assert spin.value() == 5

    # Explicit interaction (typing / clicks) must still work.
    spin.setValue(42)
    assert spin.value() == 42


def test_wheel_safe_double_spin_box_ignores_wheel(qtbot) -> None:
    spin = WheelSafeDoubleSpinBox()
    spin.setRange(0.0, 2.0)
    spin.setSingleStep(0.1)
    spin.setValue(0.5)
    counter = _prepare(qtbot, spin)

    _wheel(spin, 120)

    assert counter.count >= 1
    assert spin.value() == pytest.approx(0.5)

    spin.setValue(1.4)
    assert spin.value() == pytest.approx(1.4)


def test_wheel_safe_combo_box_keeps_selection_until_clicked(qtbot) -> None:
    combo = WheelSafeComboBox()
    combo.addItems(["a", "b", "c"])
    combo.setCurrentIndex(1)
    counter = _prepare(qtbot, combo)

    _wheel(combo, 120)
    _wheel(combo, -120)

    assert counter.count >= 1
    assert combo.currentIndex() == 1

    # An explicit selection (what a click produces) still applies.
    combo.setCurrentIndex(2)
    assert combo.currentIndex() == 2


def test_wheel_safe_slider_ignores_wheel_but_allows_dragging(qtbot) -> None:
    slider = WheelSafeSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 100)
    slider.setValue(50)
    counter = _prepare(qtbot, slider)

    _wheel(slider, 120)
    _wheel(slider, -120)

    assert counter.count >= 1
    assert slider.value() == 50

    # Simulate a user drag: position updates must still take effect.
    slider.setSliderPosition(70)
    assert slider.value() == 70


def test_wheel_event_propagates_to_parent_scroll_area(qtbot) -> None:
    """Ignoring the wheel must let the enclosing scroll area keep scrolling."""
    scroll = QScrollArea()
    content = QWidget()
    layout = QVBoxLayout(content)
    for _ in range(40):
        layout.addWidget(QLabel("filler row"))
    spin = WheelSafeSpinBox()
    spin.setRange(1, 99)
    spin.setValue(7)
    layout.addWidget(spin)
    content.setMinimumHeight(2000)
    scroll.setWidget(content)
    scroll.setWidgetResizable(True)
    qtbot.addWidget(scroll)
    scroll.resize(240, 160)
    scroll.show()
    qtbot.waitExposed(scroll)

    bar = scroll.verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(0)

    _deliver_wheel(spin, -120)

    assert bar.value() > 0, "the wheel should scroll the parent panel"
    assert spin.value() == 7, "scrolling must not change the setting"

    _deliver_wheel(spin, 120)
    assert bar.value() == 0, "the scroll area keeps working in both directions"
    assert spin.value() == 7


def test_settings_page_uses_wheel_safe_controls(qtbot, tmp_path) -> None:
    with Database(tmp_path / "wheel-settings.db") as database:
        database.migrate()
        page = SettingsPage(database, CredentialStore(_FakeKeyring()))
        qtbot.addWidget(page)
        for attribute in (
            "provider",
            "temperature",
            "timeout",
            "app_theme",
            "board_preset",
            "piece_set",
            "depth",
            "movetime",
            "threads",
            "hash_mb",
            "multipv",
        ):
            control = getattr(page, attribute)
            assert isinstance(control, (WheelSafeComboBox, WheelSafeSpinBox, WheelSafeDoubleSpinBox)), attribute


def test_database_and_import_pages_use_wheel_safe_controls(qtbot, tmp_path) -> None:
    with Database(tmp_path / "wheel-pages.db") as database:
        database.migrate()
        import_page = ImportPage(database)
        qtbot.addWidget(import_page)
        assert isinstance(import_page.api_source, WheelSafeComboBox)
        assert isinstance(import_page.max_spin, WheelSafeSpinBox)

        from atomic_lab.gui.database_page import DatabasePage

        database_page = DatabasePage(database)
        qtbot.addWidget(database_page)
        for attribute in ("scope", "player_filter", "classification", "category"):
            assert isinstance(getattr(database_page, attribute), WheelSafeComboBox), attribute


class _FakeKeyring:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)
