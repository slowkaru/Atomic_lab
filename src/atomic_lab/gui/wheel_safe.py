"""Wheel-safe Qt controls.

These subclasses ignore mouse-wheel / two-finger touchpad events so that
scrolling over a settings control never changes its value. Ignoring the event
lets Qt propagate it to the enclosing scroll area, so the parent panel keeps
scrolling smoothly while the value stays untouched.

Clicks, drags, keyboard focus and dropdown interactions keep working normally.
"""

from __future__ import annotations

from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QComboBox, QDoubleSpinBox, QSlider, QSpinBox


class WheelSafeSpinBox(QSpinBox):
    """Integer spin box that never changes value from a wheel/touchpad scroll."""

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt override
        event.ignore()


class WheelSafeDoubleSpinBox(QDoubleSpinBox):
    """Double spin box that never changes value from a wheel/touchpad scroll."""

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt override
        event.ignore()


class WheelSafeComboBox(QComboBox):
    """Combo box that only changes its selection through an explicit click."""

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt override
        event.ignore()


class WheelSafeSlider(QSlider):
    """Slider unaffected by wheel/touchpad scroll; clicks and drags still work."""

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt override
        event.ignore()
