from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from atomic_lab.gui.theme import CLASSIFICATION_COLORS


@dataclass(frozen=True)
class EvalPoint:
    ply: int
    eval_white_cp: int
    classification: str = "good"
    san: str = ""
    eval_label: str | None = None


class EvaluationGraphWidget(QWidget):
    """Interactive Lichess-style evaluation timeline chart across game plies."""

    ply_selected = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._points: list[EvalPoint] = []
        self._current_ply = 0
        self.setMinimumHeight(115)
        self.setMaximumHeight(165)
        self.setMouseTracking(True)
        self.setToolTip("Evaluation graph — click to jump to any move")

    @property
    def points(self) -> list[EvalPoint]:
        return list(self._points)

    @property
    def current_ply(self) -> int:
        return self._current_ply

    def set_points(self, points: list[EvalPoint]) -> None:
        self._points = list(points)
        if self._points:
            valid = {p.ply for p in self._points}
            if self._current_ply not in valid:
                self._current_ply = self._points[0].ply
        else:
            self._current_ply = 0
        self.update()

    def set_current_ply(self, ply: int) -> None:
        self._current_ply = ply
        self.update()

    @staticmethod
    def _normalize(cp: int) -> float:
        clamped = max(-2000, min(2000, cp))
        share = 1.0 / (1.0 + 10.0 ** (-clamped / 400.0))
        return share * 2.0 - 1.0

    def _chart_rect(self) -> QRectF:
        return QRectF(self.rect()).adjusted(10.0, 10.0, -10.0, -10.0)

    def _point_xy(self, index: int, rect: QRectF) -> QPointF:
        count = len(self._points)
        if count <= 1:
            x = rect.center().x()
        else:
            x = rect.left() + (rect.width() * index) / (count - 1)
        norm = self._normalize(self._points[index].eval_white_cp)
        y = rect.center().y() - norm * (rect.height() / 2.0 - 4.0)
        return QPointF(x, y)

    def _index_for_x(self, x: float) -> int | None:
        if not self._points:
            return None
        if len(self._points) == 1:
            return 0
        rect = self._chart_rect()
        ratio = max(0.0, min(1.0, (x - rect.left()) / max(1.0, rect.width())))
        return round(ratio * (len(self._points) - 1))

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            idx = self._index_for_x(event.position().x())
            if idx is not None:
                self.ply_selected.emit(self._points[idx].ply)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        idx = self._index_for_x(event.position().x())
        if idx is not None:
            point = self._points[idx]
            label = f"Ply {point.ply}"
            if point.san:
                label += f" ({point.san})"
            score_label = point.eval_label or f"{point.eval_white_cp / 100:+.2f}"
            label += f": {score_label}"
            if point.classification:
                label += f" • {point.classification}"
            self.setToolTip(label)
            if event.buttons() & Qt.MouseButton.LeftButton:
                self.ply_selected.emit(point.ply)
        super().mouseMoveEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self._chart_rect()
        painter.fillRect(self.rect(), QColor("#11151d"))
        painter.setPen(QPen(QColor("#2c3545"), 1.0))
        painter.drawRoundedRect(rect, 4.0, 4.0)

        mid_y = rect.center().y()
        painter.setPen(QPen(QColor("#3c485c"), 1.0, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(rect.left(), mid_y), QPointF(rect.right(), mid_y))

        if not self._points:
            painter.setPen(QColor("#7d899c"))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "Analyze a game to view evaluation graph")
            return

        coords = [self._point_xy(i, rect) for i in range(len(self._points))]
        if len(coords) >= 2:
            white_poly = QPolygonF([QPointF(coords[0].x(), mid_y), *coords, QPointF(coords[-1].x(), mid_y)])
            painter.save()
            painter.setClipRect(QRectF(rect.left(), rect.top(), rect.width(), mid_y - rect.top()))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(235, 240, 248, 175))
            painter.drawPolygon(white_poly)
            painter.restore()

            painter.save()
            painter.setClipRect(QRectF(rect.left(), mid_y, rect.width(), rect.bottom() - mid_y))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(72, 84, 104, 195))
            painter.drawPolygon(white_poly)
            painter.restore()

            path = QPainterPath()
            path.moveTo(coords[0])
            for pt in coords[1:]:
                path.lineTo(pt)
            painter.setPen(QPen(QColor("#72a7e3"), 2.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)

        selected_coord: QPointF | None = None
        for point, pt in zip(self._points, coords):
            if point.classification in {"inaccuracy", "mistake", "blunder"}:
                marker_color = QColor(CLASSIFICATION_COLORS.get(point.classification, "#e8c55b"))
                painter.setPen(QPen(QColor("#11151d"), 1.0))
                painter.setBrush(marker_color)
                painter.drawEllipse(pt, 4.0, 4.0)
            if point.ply == self._current_ply:
                selected_coord = pt

        if selected_coord is not None:
            painter.setPen(QPen(QColor("#f7ec71"), 1.5))
            painter.drawLine(
                QPointF(selected_coord.x(), rect.top() + 2),
                QPointF(selected_coord.x(), rect.bottom() - 2),
            )
            painter.setBrush(QColor("#f7ec71"))
            painter.drawEllipse(selected_coord, 5.0, 5.0)
