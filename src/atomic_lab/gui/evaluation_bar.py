from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget


class EvaluationBar(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._score_cp: int | None = None
        self.white_share = 0.5
        self.setMinimumSize(30, 120)
        self.setMaximumWidth(54)
        self.setToolTip("Evaluation: unavailable")
        self.setAccessibleName("White-perspective evaluation bar")

    @property
    def score_cp(self) -> int | None:
        return self._score_cp

    def set_score(self, score_white_cp: int | None) -> None:
        self._score_cp = score_white_cp
        if score_white_cp is None:
            self.white_share = 0.5
            self.setToolTip("Evaluation: unavailable")
        else:
            clamped = max(-2000, min(2000, score_white_cp))
            self.white_share = 1.0 / (1.0 + 10.0 ** (-clamped / 400.0))
            advantage = "White" if score_white_cp > 0 else "Black" if score_white_cp < 0 else "Equal"
            self.setToolTip(f"Evaluation: {score_white_cp / 100:+.2f} • {advantage}")
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(38, 320)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        split_y = rect.bottom() - rect.height() * self.white_share

        painter.fillRect(
            QRectF(rect.left(), rect.top(), rect.width(), max(0.0, split_y - rect.top())),
            QColor("#262626"),
        )
        painter.fillRect(
            QRectF(rect.left(), split_y, rect.width(), max(0.0, rect.bottom() - split_y)),
            QColor("#f8f8f8"),
        )
        painter.setPen(QPen(QColor("#7a7a7a"), 1.0))
        painter.drawRect(rect)
        painter.setPen(QPen(QColor("#bdbdbd"), 1.0, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(rect.left(), rect.center().y()), QPointF(rect.right(), rect.center().y()))
