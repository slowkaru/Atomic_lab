from __future__ import annotations

import html
import logging
import math
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import chess
from PySide6.QtCore import (
    QObject,
    QPointF,
    QRectF,
    QRunnable,
    QThreadPool,
    Qt,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.gui.layout_parts import PAGE_MARGINS, PAGE_SPACING
from atomic_lab.gui.wheel_safe import WheelSafeComboBox
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import (
    AccuracyPoint,
    CategoryCount,
    MoveRepository,
    PlayerRating,
    RecentMistake,
    SettingsRepository,
    StatisticsRepository,
)


PINK = "#d94f70"
TEAL = "#39c5bb"
YELLOW = "#ffd21f"
BG = "#0d101a"
PANEL = "#151a29"
PANEL_ALT = "#1c2233"
BORDER = "#2d3449"
TEXT = "#f3f4fa"
MUTED = "#a3abc0"
LOGGER = logging.getLogger(__name__)

# Colour accents used to make a mistake's classification easy to spot at a glance.
CLASSIFICATION_COLORS = {"blunder": PINK, "mistake": "#ff825d", "inaccuracy": TEAL}


def _humanize(text: str) -> str:
    """Turn a stored category key like ``missed_atomic_tactic`` into a label."""
    return str(text).replace("_", " ").strip().capitalize()


def _panel(title: str, parent: QWidget) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame(parent)
    frame.setObjectName("DashboardPanel")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(14, 12, 14, 14)
    layout.setSpacing(10)
    title_label = QLabel(title)
    title_label.setObjectName("PanelTitle")
    layout.addWidget(title_label)
    return frame, layout


def _panel_header(
    title: str,
    parent: QWidget,
    action_text: str | None = None,
    action: Callable[[], None] | None = None,
) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame(parent)
    frame.setObjectName("DashboardPanel")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(14, 12, 14, 14)
    layout.setSpacing(10)
    header = QHBoxLayout()
    header.setSpacing(8)
    title_label = QLabel(title)
    title_label.setObjectName("PanelTitle")
    header.addWidget(title_label, 1)
    if action_text and action:
        link = QPushButton(action_text)
        link.setObjectName("PanelLink")
        link.setCursor(Qt.CursorShape.PointingHandCursor)
        link.clicked.connect(action)
        header.addWidget(link, 0, Qt.AlignmentFlag.AlignRight)
    layout.addLayout(header)
    return frame, layout


class AtomMark(QWidget):
    """Small custom Atomic Lab mark drawn with native Qt primitives."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(38, 38)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(self.rect()).adjusted(3, 3, -3, -3)
        center = area.center()
        painter.setPen(QPen(QColor(PINK), 2.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QRectF(center.x() - area.width() * 0.42, center.y() - area.height() * 0.17,
                                   area.width() * 0.84, area.height() * 0.34))
        painter.save()
        painter.translate(center)
        painter.rotate(58)
        painter.drawEllipse(QRectF(-area.width() * 0.42, -area.height() * 0.17,
                                   area.width() * 0.84, area.height() * 0.34))
        painter.restore()
        painter.save()
        painter.translate(center)
        painter.rotate(-58)
        painter.drawEllipse(QRectF(-area.width() * 0.42, -area.height() * 0.17,
                                   area.width() * 0.84, area.height() * 0.34))
        painter.restore()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(YELLOW))
        painter.drawEllipse(center, 3.3, 3.3)


class MascotIllustration(QWidget):
    """Original, locally drawn chess-and-atom mascot for the dashboard banner."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(144, 104)
        self.setMaximumWidth(220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())
        cx, cy = w * 0.5, h * 0.42

        # Atom-like orbital accents frame an original little chess mascot.
        painter.setPen(QPen(QColor(57, 197, 187, 100), 1.5))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for angle in (-48, 48, 90):
            painter.save()
            painter.translate(cx, cy + 6)
            painter.rotate(angle)
            painter.drawEllipse(QRectF(-w * 0.34, -h * 0.13, w * 0.68, h * 0.26))
            painter.restore()

        # Long teal side locks and the crown form a friendly, unmistakably
        # original mascot silhouette rather than reproducing reference artwork.
        hair = QPainterPath()
        hair.moveTo(cx - 43, cy - 18)
        hair.cubicTo(cx - 70, cy - 33, cx - 72, cy + 26, cx - 76, h - 5)
        hair.cubicTo(cx - 47, h - 16, cx - 38, cy + 42, cx - 34, cy + 19)
        hair.cubicTo(cx - 64, cy + 8, cx - 45, cy - 6, cx - 43, cy - 18)
        hair.closeSubpath()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#197f91"))
        painter.drawPath(hair)

        other_lock = QPainterPath()
        other_lock.moveTo(cx + 34, cy - 16)
        other_lock.cubicTo(cx + 64, cy - 37, cx + 70, cy + 26, cx + 78, h - 8)
        other_lock.cubicTo(cx + 46, h - 12, cx + 39, cy + 40, cx + 30, cy + 17)
        other_lock.cubicTo(cx + 59, cy + 3, cx + 35, cy - 1, cx + 34, cy - 16)
        other_lock.closeSubpath()
        painter.setBrush(QColor(57, 197, 187))
        painter.drawPath(other_lock)

        painter.setBrush(QColor("#222a42"))
        painter.drawRoundedRect(QRectF(cx - 37, cy - 35, 74, 81), 29, 29)
        painter.setBrush(QColor("#ffd9c9"))
        painter.drawEllipse(QRectF(cx - 32, cy - 29, 64, 69))

        # Crown fringe with two distinctive pink tips.
        fringe = QPainterPath()
        fringe.moveTo(cx - 35, cy - 11)
        fringe.cubicTo(cx - 37, cy - 51, cx + 5, cy - 48, cx + 22, cy - 32)
        fringe.cubicTo(cx + 39, cy - 19, cx + 22, cy - 12, cx + 16, cy - 13)
        fringe.cubicTo(cx + 5, cy - 31, cx - 8, cy - 22, cx - 18, cy - 15)
        fringe.cubicTo(cx - 25, cy - 9, cx - 30, cy - 9, cx - 35, cy - 11)
        fringe.closeSubpath()
        painter.setBrush(QColor("#20394c"))
        painter.drawPath(fringe)
        painter.setPen(QPen(QColor(PINK), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(cx - 31, cy - 39), QPointF(cx - 39, cy - 54))
        painter.drawLine(QPointF(cx + 28, cy - 39), QPointF(cx + 38, cy - 53))

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#182033"))
        painter.drawEllipse(QRectF(cx - 21, cy - 4, 13, 19))
        painter.drawEllipse(QRectF(cx + 8, cy - 4, 13, 19))
        painter.setBrush(QColor("#ffffff"))
        painter.drawEllipse(QRectF(cx - 18, cy - 1, 4, 5))
        painter.drawEllipse(QRectF(cx + 11, cy - 1, 4, 5))
        painter.setBrush(QColor(217, 79, 112, 125))
        painter.drawEllipse(QRectF(cx - 30, cy + 13, 13, 5))
        painter.drawEllipse(QRectF(cx + 17, cy + 13, 13, 5))

        painter.setPen(QPen(QColor("#a84c61"), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawArc(QRectF(cx - 5, cy + 10, 12, 10), 205 * 16, 130 * 16)

        # Collar and compact chess-piece body.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#192239"))
        body = QPainterPath()
        body.moveTo(cx - 34, cy + 40)
        body.lineTo(cx - 22, cy + 31)
        body.lineTo(cx + 20, cy + 31)
        body.lineTo(cx + 35, cy + 43)
        body.lineTo(cx + 39, h + 8)
        body.lineTo(cx - 40, h + 8)
        body.closeSubpath()
        painter.drawPath(body)
        painter.setBrush(QColor(YELLOW))
        painter.drawPolygon(QPolygonF([
            QPointF(cx - 10, cy + 35), QPointF(cx, cy + 46), QPointF(cx + 10, cy + 35),
            QPointF(cx + 4, cy + 31), QPointF(cx - 4, cy + 31),
        ]))
        painter.setPen(QPen(QColor(255, 255, 255, 150), 1))
        painter.drawLine(QPointF(cx - 61, h - 9), QPointF(cx + 61, h - 9))


class WelcomeBanner(QFrame):
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor(104, 127, 166, 42))
        painter.setFont(QFont("Segoe UI Symbol", 84))
        for x, glyph in ((self.width() * 0.69, "♟"), (self.width() * 0.81, "♜"), (self.width() * 0.92, "♞")):
            painter.drawText(QRectF(x - 42, 1, 82, self.height() - 2),
                             Qt.AlignmentFlag.AlignCenter, glyph)


class ClockCard(QFrame):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ClockCard")
        self.setMinimumWidth(224)
        self.setMaximumWidth(270)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 16)
        layout.setSpacing(8)
        top = QHBoxLayout()
        icon = QLabel("◷")
        icon.setObjectName("ClockIcon")
        top.addWidget(icon)
        top.addStretch(1)
        layout.addLayout(top)
        self.time_label = QLabel()
        self.time_label.setObjectName("ClockTime")
        self.date_label = QLabel()
        self.date_label.setObjectName("ClockDate")
        layout.addWidget(self.time_label)
        layout.addWidget(self.date_label)
        layout.addStretch(1)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def refresh(self) -> None:
        now = datetime.now().astimezone()
        self.time_label.setText(now.strftime("%H:%M:%S"))
        self.date_label.setText(f"{now.strftime('%a, %b')} {now.day}, {now.year}")


class AccuracyChart(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.points: list[tuple[str, float]] = []
        self.setMinimumHeight(132)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_points(self, points: list[tuple[str, float]], limit: int = 7) -> None:
        """Store the real accuracy points to draw.

        ``limit`` restricts the view to the most recent entries (0 or a negative
        value shows everything). Points are never synthesised: whatever the
        repository returns is drawn verbatim.
        """
        trimmed = list(points)
        if limit and limit > 0:
            trimmed = trimmed[-limit:]
        self.points = trimmed
        self.update()

    @staticmethod
    def _date_label(day: str) -> str:
        try:
            return datetime.strptime(day, "%Y-%m-%d").strftime("%b %d")
        except (TypeError, ValueError):
            return day

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(self.rect()).adjusted(40, 12, -14, -30)
        painter.setFont(QFont("Segoe UI", 10))
        for value, y in ((100, area.top()), (50, area.center().y()), (0, area.bottom())):
            painter.setPen(QColor("#394158"))
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            painter.setPen(QColor(MUTED))
            painter.drawText(QRectF(0, y - 10, 34, 20), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                             f"{value}%")
        if not self.points:
            painter.setPen(QColor(MUTED))
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter, "Complete quiz attempts to see your accuracy trend")
            return

        count = len(self.points)
        coords: list[QPointF] = []
        for index, (_day, value) in enumerate(self.points):
            x = area.left() + (area.width() * index / max(1, count - 1))
            y = area.bottom() - (max(0.0, min(100.0, value)) / 100.0) * area.height()
            coords.append(QPointF(x, y))
        if len(coords) > 1:
            path = QPainterPath(coords[0])
            for point in coords[1:]:
                path.lineTo(point)
            painter.setPen(QPen(QColor(PINK), 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawPath(path)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(PINK))
        for point in coords:
            painter.drawEllipse(point, 4.0, 4.0)
        painter.setPen(QColor(MUTED))
        painter.setFont(QFont("Segoe UI", 9))
        # Thin the date labels so they never overlap when a wider range is shown.
        step = max(1, math.ceil(count / 7))
        for index, (day, _value) in enumerate(self.points):
            if index % step != 0 and index != count - 1:
                continue
            x = coords[index].x()
            painter.drawText(QRectF(x - 32, area.bottom() + 7, 64, 18),
                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                             self._date_label(day))


class MistakeDonut(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.counts: dict[str, int] = {}
        self.setMinimumSize(150, 150)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_counts(self, counts: dict[str, int]) -> None:
        self.counts = counts
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        side = min(self.width(), self.height()) - 16
        rect = QRectF((self.width() - side) / 2, (self.height() - side) / 2, side, side)
        pen = QPen(QColor("#343a4b"), max(12, side * 0.13), Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
        painter.setPen(pen)
        painter.drawArc(rect, 0, 360 * 16)
        total = sum(self.counts.values())
        colors = {"blunder": QColor(PINK), "mistake": QColor("#ff825d"), "inaccuracy": QColor(TEAL)}
        if total:
            start = 90 * 16
            gap = 3 * 16
            for key in ("blunder", "mistake", "inaccuracy"):
                count = self.counts.get(key, 0)
                if count <= 0:
                    continue
                span = max(2 * 16, int((count / total) * 360 * 16) - gap)
                painter.setPen(QPen(colors[key], max(12, side * 0.13), Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
                painter.drawArc(rect, start, -span)
                start -= span + gap
        painter.setPen(QColor(TEXT))
        painter.setFont(QFont("Segoe UI", 19, QFont.Weight.Bold))
        painter.drawText(QRectF(0, self.height() * 0.37, self.width(), 28),
                         Qt.AlignmentFlag.AlignCenter, str(total))
        painter.setFont(QFont("Segoe UI", 9))
        painter.setPen(QColor(MUTED))
        painter.drawText(QRectF(0, self.height() * 0.56, self.width(), 32),
                         Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, "Total\nMistakes")


class PositionThumbnail(QWidget):
    _GLYPHS = {
        "K": "♔", "Q": "♕", "R": "♖", "B": "♗", "N": "♘", "P": "♙",
        "k": "♚", "q": "♛", "r": "♜", "b": "♝", "n": "♞", "p": "♟",
    }

    def __init__(self, fen: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(74, 74)
        self.set_fen(fen)

    def set_fen(self, fen: str) -> None:
        try:
            self.board = chess.Board(fen)
        except ValueError:
            self.board = chess.Board()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        cell = min(self.width(), self.height()) / 8
        font = QFont("Segoe UI Symbol", max(7, int(cell * 0.86)))
        painter.setFont(font)
        for row in range(8):
            for col in range(8):
                x, y = col * cell, row * cell
                painter.fillRect(QRectF(x, y, cell, cell),
                                 QColor("#d9c7a4") if (row + col) % 2 == 0 else QColor("#687f76"))
                piece = self.board.piece_at(chess.square(col, 7 - row))
                if piece:
                    glyph = self._GLYPHS[piece.symbol()]
                    painter.setPen(QColor("#242735") if piece.color == chess.BLACK else QColor("#f7f3e9"))
                    painter.drawText(QRectF(x, y - 1, cell, cell + 2),
                                     Qt.AlignmentFlag.AlignCenter, glyph)
        # A hairline frame keeps the miniature board from blending into the row.
        painter.setPen(QPen(QColor("#3a4257"), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1))


class RecentMistakeRow(QPushButton):
    open_requested = Signal(int, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._record: RecentMistake | None = None
        self._compact = False
        self.setObjectName("MistakeRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        self.thumbnail = PositionThumbnail(chess.STARTING_FEN, self)
        row.addWidget(self.thumbnail, 0, Qt.AlignmentFlag.AlignVCenter)

        copy = QVBoxLayout()
        copy.setSpacing(4)
        self.title = QLabel()
        self.title.setObjectName("MistakeTitle")
        self.title.setWordWrap(True)
        self.bullet = QLabel("●")
        self.bullet.setFixedWidth(13)
        self.title_row = QHBoxLayout()
        self.title_row.setSpacing(6)
        self.title_row.addWidget(self.bullet, 0, Qt.AlignmentFlag.AlignVCenter)
        self.title_row.addWidget(self.title, 1)
        self.detail = QLabel()
        self.detail.setObjectName("MistakeDetail")
        self.detail.setWordWrap(True)
        self.move = QLabel()
        self.move.setObjectName("MistakeMove")
        copy.addLayout(self.title_row)
        copy.addWidget(self.detail)
        copy.addWidget(self.move)
        row.addLayout(copy, 1)

        self.open_label = QLabel("View Game  →")
        self.open_label.setStyleSheet(
            f"background:{PINK}; color:white; border-radius:10px; padding:6px 9px; "
            "font-size:10px; font-weight:650;"
        )
        row.addWidget(self.open_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.clicked.connect(self._open_record)

    def set_record(self, record: RecentMistake, *, compact: bool) -> None:
        self._record = record
        self.thumbnail.set_fen(record.position_fen)
        self.set_compact_wide(compact)
        self.title.setText(
            f"{record.classification.title()} · "
            f"{HomeDashboardPage._move_reference(record.ply, record.san)}"
        )
        self.bullet.setStyleSheet(
            f"color:{CLASSIFICATION_COLORS.get(record.classification, MUTED)}; font-size:13px;"
        )
        detail_parts = [f"vs {record.opponent}"]
        if record.opponent_elo:
            detail_parts.append(f"({record.opponent_elo})")
        if record.played_at:
            detail_parts.append(f"· {record.played_at}")
        self.detail.setText("  ".join(detail_parts))
        self.move.setText(f"Ply {record.ply} · loss {record.eval_loss} cp")
        self.setToolTip(
            f"{record.classification.title()} · {HomeDashboardPage._move_reference(record.ply, record.san)}"
        )

    def set_compact_wide(self, compact: bool) -> None:
        if self._compact == compact:
            return
        self._compact = compact
        size = 58 if compact else 74
        self.thumbnail.setFixedSize(size, size)
        self.setMinimumHeight(66 if compact else 84)

    def _open_record(self) -> None:
        if self._record is not None:
            self.open_requested.emit(self._record.game_id, self._record.ply)


@dataclass(frozen=True)
class _HomeDashboardSnapshot:
    analyzed_games: int
    quiz_attempts: int
    quiz_correct: int
    rating: PlayerRating | None
    activity_streak: int
    classifications: dict[str, int]
    accuracy_history: tuple[AccuracyPoint, ...]
    recurring_categories: tuple[CategoryCount, ...]
    recent_mistakes: tuple[RecentMistake, ...]


def _load_home_dashboard_snapshot(
    database: Database, cancel_event: threading.Event
) -> _HomeDashboardSnapshot | None:
    with database.read_connection() as connection:
        shared_connection = database.path == Path(":memory:")
        if not shared_connection:
            connection.set_progress_handler(
                lambda: int(cancel_event.is_set()), 1000
            )
        connection.execute("BEGIN")
        try:
            statistics = StatisticsRepository(database)
            moves = MoveRepository(database)
            settings = SettingsRepository(database)
            analyzed_games = statistics.analyzed_game_count(connection=connection)
            if cancel_event.is_set():
                return None
            quiz_attempts, quiz_correct = statistics.quiz_totals(connection=connection)
            rating = statistics.player_rating(connection=connection)
            activity_streak = statistics.activity_streak(connection=connection)
            classifications = statistics.classification_counts(connection=connection)
            accuracy_history = statistics.quiz_accuracy_history(connection=connection)
            main_filter = (
                1
                if settings.main_account_names_lower(connection=connection)
                else None
            )
            recurring = moves.recurring_categories(
                min_count=2,
                is_main_player=main_filter,
                connection=connection,
            )
            recent = moves.recent_mistakes(limit=3, connection=connection)
            if cancel_event.is_set():
                return None
            return _HomeDashboardSnapshot(
                analyzed_games=analyzed_games,
                quiz_attempts=quiz_attempts,
                quiz_correct=quiz_correct,
                rating=rating,
                activity_streak=activity_streak,
                classifications=classifications,
                accuracy_history=accuracy_history,
                recurring_categories=tuple(recurring),
                recent_mistakes=tuple(recent),
            )
        finally:
            connection.rollback()
            if not shared_connection:
                connection.set_progress_handler(None, 0)


class _HomeRefreshSignals(QObject):
    finished = Signal(int, object)
    failed = Signal(int, str)


class _HomeDashboardWorker(QRunnable):
    def __init__(
        self,
        database: Database,
        generation: int,
        cancel_event: threading.Event,
    ) -> None:
        super().__init__()
        self.database = database
        self.generation = generation
        self.cancel_event = cancel_event
        self.signals = _HomeRefreshSignals()

    def run(self) -> None:
        try:
            snapshot = _load_home_dashboard_snapshot(self.database, self.cancel_event)
        except sqlite3.OperationalError as exc:
            if self.cancel_event.is_set():
                self.signals.finished.emit(self.generation, None)
            else:
                LOGGER.exception("Home dashboard refresh query failed")
                self.signals.failed.emit(self.generation, str(exc))
        except Exception as exc:
            LOGGER.exception("Home dashboard refresh failed")
            self.signals.failed.emit(self.generation, str(exc))
        else:
            self.signals.finished.emit(self.generation, snapshot)


class StatTile(QFrame):
    """A read-only statistic tile that opens its detailed view when clicked."""

    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("StatTile")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class FocusTimerPanel(QFrame):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DashboardPanel")
        self.duration_seconds = 10 * 60
        self.remaining_seconds = self.duration_seconds
        self._deadline: float | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 14)
        root.setSpacing(8)
        title = QLabel("◷  Focus Timer")
        title.setObjectName("PanelTitle")
        root.addWidget(title)

        self.display = QLabel()
        self.display.setObjectName("FocusTime")
        self.display.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.display)

        adjust = QHBoxLayout()
        adjust.setSpacing(8)
        self.minus_button = QPushButton("−  1 min")
        self.plus_button = QPushButton("+  1 min")
        for button in (self.minus_button, self.plus_button):
            button.setObjectName("TimerAdjust")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            adjust.addWidget(button)
        root.addLayout(adjust)

        controls = QHBoxLayout()
        controls.setSpacing(7)
        self.start_button = QPushButton("▶  Start Timer")
        self.start_button.setObjectName("TimerStart")
        self.stop_button = QPushButton("Stop")
        self.stop_button.setObjectName("TimerSecondary")
        self.reset_button = QPushButton("Reset")
        self.reset_button.setObjectName("TimerSecondary")
        for button in (self.start_button, self.stop_button, self.reset_button):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        controls.addWidget(self.start_button, 1)
        controls.addWidget(self.stop_button)
        controls.addWidget(self.reset_button)
        root.addLayout(controls)

        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._tick)
        self.minus_button.clicked.connect(lambda: self._adjust(-60))
        self.plus_button.clicked.connect(lambda: self._adjust(60))
        self.start_button.clicked.connect(self.start)
        self.stop_button.clicked.connect(self.stop)
        self.reset_button.clicked.connect(self.reset)
        self._refresh_display()
        self._refresh_controls()

    @staticmethod
    def _format(seconds: int) -> str:
        seconds = max(0, seconds)
        hours, remainder = divmod(seconds, 3600)
        minutes, secs = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"

    def _adjust(self, amount: int) -> None:
        if self.timer.isActive():
            return
        self.duration_seconds = max(60, min(3 * 60 * 60, self.duration_seconds + amount))
        self.remaining_seconds = self.duration_seconds
        self._refresh_display()

    def start(self) -> None:
        if self.timer.isActive():
            return
        if self.remaining_seconds <= 0:
            self.remaining_seconds = self.duration_seconds
        self._deadline = time.monotonic() + self.remaining_seconds
        self.timer.start()
        self._refresh_controls()

    def stop(self) -> None:
        if not self.timer.isActive():
            return
        self.remaining_seconds = max(0, math.ceil((self._deadline or time.monotonic()) - time.monotonic()))
        self.timer.stop()
        self._deadline = None
        self._refresh_display()
        self._refresh_controls()

    def reset(self) -> None:
        self.timer.stop()
        self._deadline = None
        self.remaining_seconds = self.duration_seconds
        self._refresh_display()
        self._refresh_controls()

    def _tick(self) -> None:
        self.remaining_seconds = max(0, math.ceil((self._deadline or time.monotonic()) - time.monotonic()))
        self._refresh_display()
        if self.remaining_seconds == 0:
            self.timer.stop()
            self._deadline = None
            self._refresh_controls()
            from PySide6.QtWidgets import QApplication, QMessageBox

            parent = self.window() if self.isVisible() else None
            QMessageBox.information(parent, "Focus session complete", "Your focus session is complete.")

    def _refresh_display(self) -> None:
        self.display.setText(self._format(self.remaining_seconds))

    def _refresh_controls(self) -> None:
        active = self.timer.isActive()
        self.start_button.setEnabled(not active)
        self.stop_button.setEnabled(active)
        self.minus_button.setEnabled(not active)
        self.plus_button.setEnabled(not active)


class HomeDashboardPage(QWidget):
    navigate_requested = Signal(str)
    mistake_open_requested = Signal(int, int)
    display_name_saved = Signal(str)
    refresh_failed = Signal(str)

    def __init__(
        self,
        database: Database,
        parent: QWidget | None = None,
        *,
        returning: bool | None = None,
    ) -> None:
        super().__init__(parent)
        self.database = database
        self.settings = SettingsRepository(database)
        self._dashboard_snapshot: _HomeDashboardSnapshot | None = None
        self._dashboard_cache_valid = False
        self._refresh_generation = 0
        self._refresh_pending = False
        self._refresh_worker: _HomeDashboardWorker | None = None
        self._refresh_cancel_event: threading.Event | None = None
        self._worker_pool = QThreadPool(self)
        self._worker_pool.setMaxThreadCount(1)
        self.setObjectName("HomeDashboardPage")
        self._layout_mode: str | None = None
        self._compact_wide = False
        # Real quiz-accuracy history, kept so the range selector can re-slice it
        # without ever inventing data points.
        self._accuracy_points: list[tuple[str, float]] = []
        # The "Welcome back" prefix is driven by application launch history, which
        # the window passes in explicitly. When constructed standalone the page
        # falls back to its own persisted seen-home marker.
        if returning is None:
            self._returning = self.settings.get("profile.has_seen_home", False) is True
        else:
            self._returning = bool(returning)
        self._build_ui()
        self.set_greeting(
            str(self.settings.get("profile.display_name", "") or ""),
            returning=self._returning,
        )
        if returning is None:
            self.settings.set("profile.has_seen_home", True)
        self.refresh_data()

    @property
    def display_name(self) -> str:
        return str(self.settings.get("profile.display_name", "") or "")

    def set_greeting(self, name: str, *, returning: bool | None = None) -> None:
        clean_name = name.strip()
        if returning is not None:
            self._returning = returning
        returning = self._returning
        prefix = "Welcome back" if returning else "Welcome"
        plain_text = f"{prefix}, {clean_name}!" if clean_name else f"{prefix}!"
        if clean_name:
            escaped_name = html.escape(clean_name)
            self.welcome_title.setText(
                f"{prefix}, <span style='color:{PINK};'>{escaped_name}</span>!"
            )
        else:
            self.welcome_title.setText(plain_text)
        self.welcome_title.setAccessibleName(plain_text)
        self.name_input.setVisible(not clean_name)
        self.save_name_button.setVisible(not clean_name)
        self.name_prompt.setVisible(not clean_name)

    def _build_ui(self) -> None:
        self.setStyleSheet(
            f"""
            QWidget#HomeDashboardPage {{ background: {BG}; color: {TEXT}; }}
            * {{ background-color: transparent; color: {TEXT}; }}
            QWidget#HomeDashboardPage QFrame#DashboardPanel,
            QWidget#HomeDashboardPage QFrame#ClockCard {{
                background: {PANEL}; border: 1px solid {BORDER}; border-radius: 13px;
            }}
            QWidget#HomeDashboardPage QFrame#StatTile,
            QWidget#HomeDashboardPage QFrame#Suggestion {{
                background: {PANEL_ALT}; border: 1px solid #252d40; border-radius: 10px;
            }}
            QWidget#HomeDashboardPage QFrame#WelcomeBanner {{
                border: 1px solid #303952; border-radius: 14px;
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 #151d30, stop:0.52 #1a2135, stop:1 #151a29);
            }}
            QLabel#PanelTitle {{ color: {TEXT}; font-size: 15px; font-weight: 700; }}
            QPushButton#PanelLink {{
                border: none; background: transparent; color: {TEAL}; padding: 1px 2px;
                font-size: 12px; font-weight: 650;
            }}
            QPushButton#PanelLink:hover {{ color: #83eee5; }}
            QLabel#ClockIcon {{ color: {PINK}; font-size: 24px; }}
            QLabel#ClockTime {{ color: {TEXT}; font-size: 25px; font-weight: 700; }}
            QLabel#ClockDate {{ color: {MUTED}; font-size: 13px; }}
            QLabel#FocusTime {{ color: {TEXT}; font-size: 27px; font-weight: 750; }}
            QPushButton#TimerAdjust, QPushButton#TimerSecondary {{
                background: {PANEL_ALT}; border: 1px solid {BORDER}; border-radius: 9px;
                color: {TEXT}; padding: 7px 10px; font-size: 12px;
            }}
            QPushButton#TimerAdjust:hover, QPushButton#TimerSecondary:hover {{ border-color: {TEAL}; }}
            QPushButton#TimerStart {{
                background: {PINK}; color: white; border: none; border-radius: 9px;
                padding: 9px 12px; font-weight: 700;
            }}
            QPushButton#TimerStart:hover {{ background: #ed6385; }}
            QPushButton#TimerStart:disabled, QPushButton#TimerSecondary:disabled {{
                color: #737b8c; background: #202536;
            }}
            QLabel#StatIcon {{ font-size: 22px; }}
            QLabel#StatValue {{ color: {TEXT}; font-size: 20px; font-weight: 700; }}
            QLabel#StatName {{ color: {MUTED}; font-size: 11.5px; }}
            QLabel#StatNote {{ color: {TEAL}; font-size: 10.5px; font-weight: 600; }}
            QLabel#SuggestionIcon {{ font-size: 26px; }}
            QLabel#SuggestionTitle {{ color: {TEXT}; font-weight: 700; font-size: 13px; }}
            QLabel#SuggestionText {{ color: {MUTED}; font-size: 11.5px; }}
            QPushButton#SuggestionAction {{
                background: #33243a; border: none; border-radius: 12px; color: #f68ab0;
                padding: 6px 11px; font-weight: 650; font-size: 11px;
            }}
            QPushButton#SuggestionAction:hover {{ background: #4a2b45; }}
            QPushButton#QuickAction {{
                border: 1px solid rgba(255,255,255,0.18); border-radius: 13px; color: white;
                text-align: left; padding: 12px;
            }}
            QPushButton#QuickAction:hover {{ border-color: rgba(255,255,255,0.55); }}
            QPushButton#QuickAction:pressed {{ border-color: white; }}
            QPushButton#QuickAction:focus {{ border: 1px solid rgba(255,255,255,0.7); }}
            QPushButton#MistakeRow {{
                border: 1px solid #242a3b; border-radius: 10px; background: #111622;
                text-align: left; padding: 4px;
            }}
            QPushButton#MistakeRow:hover {{ background: #1d2435; border-color: {PINK}; }}
            QLabel#MistakeTitle {{ color: {TEXT}; font-size: 12px; font-weight: 700; }}
            QLabel#MistakeDetail {{ color: {MUTED}; font-size: 10.5px; }}
            QLabel#MistakeMove {{ color: #ef83a1; font-size: 10.5px; font-weight: 600; }}
            QLabel#EmptyState {{ color: {MUTED}; font-size: 12px; }}
            QComboBox#ChartRange {{
                background: {PANEL_ALT}; border: 1px solid {BORDER}; border-radius: 7px;
                color: {TEXT}; padding: 3px 6px; font-size: 11px;
            }}
            QComboBox#ChartRange::drop-down {{ border: none; width: 18px; }}
            QComboBox#ChartRange QAbstractItemView {{
                background: {PANEL_ALT}; color: {TEXT}; border: 1px solid {BORDER};
                selection-background-color: {PINK};
            }}
            QLineEdit#DisplayName {{
                background: #101522; border: 1px solid #536079; border-radius: 8px;
                padding: 7px 9px; color: {TEXT}; min-height: 20px;
            }}
            QPushButton#SaveName {{
                background: {TEAL}; border: none; border-radius: 8px; color: #0b1720;
                font-weight: 700; padding: 7px 11px;
            }}
            """
        )

        page_layout = QVBoxLayout(self)
        page_layout.setContentsMargins(*PAGE_MARGINS)
        page_layout.setSpacing(PAGE_SPACING)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(12)

        self.header = QWidget()
        self.header_grid = QGridLayout(self.header)
        self.header_grid.setContentsMargins(0, 0, 0, 0)
        self.header_grid.setSpacing(14)
        self.banner = self._make_banner()
        self.clock_card = ClockCard(self)
        self.header_grid.addWidget(self.banner, 0, 0)
        self.header_grid.addWidget(self.clock_card, 0, 1)
        self.header_grid.setColumnStretch(0, 1)
        self.header_grid.setColumnStretch(1, 0)
        content_layout.addWidget(self.header)

        self.dashboard_grid_host = QWidget()
        self.dashboard_grid = QGridLayout(self.dashboard_grid_host)
        self.dashboard_grid.setContentsMargins(0, 0, 0, 0)
        self.dashboard_grid.setHorizontalSpacing(14)
        self.dashboard_grid.setVerticalSpacing(14)
        self.content_layout = content_layout
        self._make_panels()
        self._make_dashboard_columns()
        content_layout.addWidget(self.dashboard_grid_host)
        content_layout.addStretch(1)
        self.scroll.setWidget(content)
        page_layout.addWidget(self.scroll, 1)
        self._reflow(self.width())

    def _make_banner(self) -> QFrame:
        banner = WelcomeBanner(self)
        banner.setObjectName("WelcomeBanner")
        banner.setMinimumHeight(168)
        banner.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        banner.setStyleSheet(
            f"""
            QFrame#WelcomeBanner {{
                border: 1px solid #303952; border-radius: 14px;
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 #151d30, stop:0.52 #1a2135, stop:1 #151a29);
            }}
            QLabel#WelcomeTitle {{ color: {TEXT}; font-size: 24px; font-weight: 750; }}
            QLabel#WelcomeSubtitle {{ color: #d9ddeb; font-size: 14px; }}
            QLabel#BannerQuote {{ color: #e0e5f2; font-size: 12px; font-style: italic; }}
            QLabel#BannerSignature {{ color: #e7799a; font-size: 12px; font-style: italic; font-weight: 650; }}
            QLabel#NamePrompt {{ color: {MUTED}; font-size: 11px; }}
            """
        )
        row = QHBoxLayout(banner)
        row.setContentsMargins(16, 8, 16, 8)
        row.setSpacing(12)
        self.mascot = MascotIllustration(banner)
        self.mascot.setFixedWidth(190)
        row.addWidget(self.mascot, 0, Qt.AlignmentFlag.AlignBottom)

        copy = QVBoxLayout()
        copy.setContentsMargins(0, 4, 0, 4)
        copy.setSpacing(5)
        self.welcome_title = QLabel()
        self.welcome_title.setObjectName("WelcomeTitle")
        self.welcome_title.setTextFormat(Qt.TextFormat.RichText)
        self.welcome_title.setWordWrap(False)
        self.welcome_title.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.welcome_subtitle = QLabel("Keep going! Every move brings you closer to mastery.")
        self.welcome_subtitle.setObjectName("WelcomeSubtitle")
        self.welcome_subtitle.setWordWrap(True)
        copy.addWidget(self.welcome_title)
        copy.addWidget(self.welcome_subtitle)
        name_row = QHBoxLayout()
        name_row.setSpacing(6)
        self.name_prompt = QLabel("What should we call you?")
        self.name_prompt.setObjectName("NamePrompt")
        self.name_input = QLineEdit()
        self.name_input.setObjectName("DisplayName")
        self.name_input.setMaxLength(32)
        self.name_input.setPlaceholderText("Display name")
        self.save_name_button = QPushButton("Save")
        self.save_name_button.setObjectName("SaveName")
        self.save_name_button.clicked.connect(self._save_display_name)
        self.name_input.returnPressed.connect(self._save_display_name)
        name_row.addWidget(self.name_prompt)
        name_row.addWidget(self.name_input, 1)
        name_row.addWidget(self.save_name_button)
        copy.addLayout(name_row)
        row.addLayout(copy, 1)

        quote_box = QVBoxLayout()
        quote_box.setSpacing(3)
        quote = QLabel('"Study hard,\nplay better!"')
        quote.setObjectName("BannerQuote")
        quote.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        signature = QLabel("— Kero")
        signature.setObjectName("BannerSignature")
        signature.setAlignment(Qt.AlignmentFlag.AlignRight)
        quote_box.addWidget(quote)
        quote_box.addWidget(signature)
        row.addLayout(quote_box, 0)
        return banner

    def _make_panels(self) -> None:
        self.stats_panel, self.stats_layout = _panel_header(
            "▥  Your Stats", self, "View Details  →", lambda: self.navigate_requested.emit("statistics")
        )
        self._make_stats_panel()

        self.mistakes_panel, self.mistakes_layout = _panel_header(
            "▲  Your Mistakes", self, "View All  →", lambda: self.navigate_requested.emit("database")
        )
        self._make_mistakes_panel()

        self.suggestions_panel, self.suggestions_layout = _panel("Today's Suggestions", self)
        self._make_suggestions_panel()

        self.recent_panel, self.recent_layout = _panel_header(
            "◎  Recent Mistakes", self, "View All  →", lambda: self.navigate_requested.emit("database")
        )
        self._make_recent_panel()

        self.quick_panel, self.quick_layout = _panel("⚡  Quick Actions", self)
        self._make_quick_panel()
        self.timer_panel = FocusTimerPanel(self)
        self.timer_panel.setMinimumHeight(175)

    def _make_dashboard_columns(self) -> None:
        self.dashboard_columns: list[QWidget] = []
        self.dashboard_column_layouts: list[QVBoxLayout] = []
        self.dashboard_column_panels = (
            (self.stats_panel, self.recent_panel, 7, 5),
            (self.mistakes_panel, self.quick_panel, 7, 5),
            (self.suggestions_panel, self.timer_panel, 7, 5),
        )
        for top_panel, lower_panel, top_stretch, lower_stretch in self.dashboard_column_panels:
            column = QWidget(self.dashboard_grid_host)
            column_layout = QVBoxLayout(column)
            column_layout.setContentsMargins(0, 0, 0, 0)
            column_layout.setSpacing(14)
            column_layout.addWidget(top_panel, top_stretch)
            column_layout.addWidget(lower_panel, lower_stretch)
            column.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            column.hide()
            self.dashboard_columns.append(column)
            self.dashboard_column_layouts.append(column_layout)

    def _make_stats_panel(self) -> None:
        self.stat_values: dict[str, QLabel] = {}
        self.stat_notes: dict[str, QLabel] = {}
        self.stat_tiles: list[StatTile] = []
        stat_grid = QGridLayout()
        self.stat_tiles_grid = stat_grid
        stat_grid.setContentsMargins(0, 0, 0, 0)
        stat_grid.setHorizontalSpacing(8)
        stat_grid.setVerticalSpacing(8)
        items = (
            ("rating", "♜", "—", "Atomic Rating", PINK),
            ("quiz_accuracy", "◎", "—", "Quiz Accuracy", TEAL),
            ("games", "✓", "0", "Games Analyzed", TEAL),
            ("streak", "♨", "0", "Day Streak", YELLOW),
        )
        for index, (key, icon, initial, title, color) in enumerate(items):
            tile = StatTile()
            self.stat_tiles.append(tile)
            tile.clicked.connect(lambda: self.navigate_requested.emit("statistics"))
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(8, 8, 8, 7)
            tile_layout.setSpacing(2)
            icon_label = QLabel(icon)
            icon_label.setObjectName("StatIcon")
            icon_label.setStyleSheet(f"color:{color};")
            icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            value = QLabel(initial)
            value.setObjectName("StatValue")
            value.setAlignment(Qt.AlignmentFlag.AlignCenter)
            name = QLabel(title)
            name.setObjectName("StatName")
            name.setAlignment(Qt.AlignmentFlag.AlignCenter)
            note = QLabel("")
            note.setObjectName("StatNote")
            note.setAlignment(Qt.AlignmentFlag.AlignCenter)
            tile_layout.addWidget(icon_label)
            tile_layout.addWidget(value)
            tile_layout.addWidget(name)
            tile_layout.addWidget(note)
            stat_grid.addWidget(tile, 0, index)
            self.stat_values[key] = value
            self.stat_notes[key] = note
        self.stats_layout.addLayout(stat_grid)

        trend_row = QHBoxLayout()
        trend_row.setSpacing(8)
        trend_title = QLabel("Accuracy trend")
        trend_title.setObjectName("StatName")
        trend_row.addWidget(trend_title, 1)
        self.accuracy_range = WheelSafeComboBox()
        self.accuracy_range.setObjectName("ChartRange")
        for label, limit in (
            ("Last 7 days", 7),
            ("Last 14 days", 14),
            ("Last 30 days", 30),
            ("All time", 0),
        ):
            self.accuracy_range.addItem(label, limit)
        trend_row.addWidget(self.accuracy_range, 0, Qt.AlignmentFlag.AlignRight)
        self.stats_layout.addLayout(trend_row)

        self.accuracy_chart = AccuracyChart()
        self.stats_layout.addWidget(self.accuracy_chart, 1)
        self.accuracy_range.currentIndexChanged.connect(self._refresh_accuracy_chart)
        self.stats_panel.setMinimumHeight(348)

    def _make_mistakes_panel(self) -> None:
        body = QHBoxLayout()
        body.setSpacing(8)
        self.donut = MistakeDonut()
        body.addWidget(self.donut, 5)
        self.mistake_legend = QVBoxLayout()
        self.mistake_legend.setSpacing(16)
        self.legend_values: dict[str, QLabel] = {}
        for key, title, color in (
            ("blunder", "Blunders", PINK),
            ("mistake", "Mistakes", "#ff825d"),
            ("inaccuracy", "Inaccuracies", TEAL),
        ):
            item = QHBoxLayout()
            bullet = QLabel("●")
            bullet.setStyleSheet(f"color:{color}; font-size:14px;")
            text = QLabel(title)
            text.setObjectName("StatName")
            value = QLabel("0")
            value.setObjectName("PanelTitle")
            item.addWidget(bullet)
            item.addWidget(text, 1)
            item.addWidget(value)
            self.mistake_legend.addLayout(item)
            self.legend_values[key] = value
        self.mistake_legend.addStretch(1)
        body.addLayout(self.mistake_legend, 6)
        self.mistakes_layout.addLayout(body, 1)
        self.mistakes_panel.setMinimumHeight(312)

    def _make_suggestions_panel(self) -> None:
        suggestions = (
            ("♞", "Train Your Knowledge", "Practice positions from your real mistakes.",
             "Start Quiz  →", "training", PINK),
            ("▥", "Review Your Mistakes", "Open your analyzed moves and game context.",
             "View Mistakes  →", "database", "#ad78f2"),
            ("◈", "Explore Positions", "Browse Atomic positions, continuations, and matching games from your imports.",
             "Open Explorer  →", "explore", TEAL),
        )
        self.suggestion_details: dict[str, QLabel] = {}
        for icon, title, detail, action_text, target, color in suggestions:
            card = QFrame()
            card.setObjectName("Suggestion")
            tint = {"#d94f70": "#2a2030", "#ad78f2": "#25213a", TEAL: "#172b35"}[color]
            card.setStyleSheet(
                f"QFrame#Suggestion {{ background:{tint}; border:1px solid #30364b; border-radius:11px; }}"
            )
            row = QHBoxLayout(card)
            row.setContentsMargins(13, 11, 13, 11)
            row.setSpacing(11)
            icon_label = QLabel(icon)
            icon_label.setObjectName("SuggestionIcon")
            icon_label.setStyleSheet(f"color:{color};")
            icon_label.setFixedWidth(30)
            icon_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
            copy = QVBoxLayout()
            copy.setSpacing(5)
            heading = QLabel(title)
            heading.setObjectName("SuggestionTitle")
            heading.setWordWrap(True)
            description = QLabel(detail)
            description.setObjectName("SuggestionText")
            description.setWordWrap(True)
            description.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.MinimumExpanding)
            copy.addWidget(heading)
            copy.addWidget(description)
            copy.addStretch(1)
            action = QPushButton(action_text)
            action.setObjectName("SuggestionAction")
            action.setStyleSheet(
                f"QPushButton#SuggestionAction {{ background:{color}; border:none; "
                f"border-radius:12px; color:#111622; padding:6px 11px; font-weight:700; font-size:11px; }}"
                f"QPushButton#SuggestionAction:hover {{ background:{color}; color:#080c13; }}"
            )
            action.setCursor(Qt.CursorShape.PointingHandCursor)
            action.clicked.connect(lambda _checked=False, key=target: self.navigate_requested.emit(key))
            copy.addWidget(action, 0, Qt.AlignmentFlag.AlignRight)
            row.addWidget(icon_label, 0)
            row.addLayout(copy, 1)
            card.setMinimumHeight(86)
            self.suggestion_details[target] = description
            self.suggestions_layout.addWidget(card, 1)
        self.suggestions_panel.setMinimumHeight(384)

    def _make_recent_panel(self) -> None:
        self.recent_body = QVBoxLayout()
        self.recent_body.setContentsMargins(0, 0, 0, 0)
        self.recent_body.setSpacing(9)
        self._recent_empty_label = QLabel(
            "No analyzed mistakes yet. Review a game to see your recent positions here."
        )
        self._recent_empty_label.setObjectName("EmptyState")
        self._recent_empty_label.setWordWrap(True)
        self._recent_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._recent_rows: list[RecentMistakeRow] = []
        self.recent_body.addWidget(self._recent_empty_label, 1)
        self.recent_layout.addLayout(self.recent_body, 1)
        self.recent_panel.setMinimumHeight(270)

    def _make_quick_panel(self) -> None:
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(9)
        grid.setVerticalSpacing(9)
        actions = (
            ("♜", "Train", "Improve with quizzes", "training", "#bd5577", "#79334f"),
            ("⌕", "Analyze", "Dive into any game", "analysis", "#299cae", "#1d6178"),
            ("◈", "Explore", "Discover new ideas", "explore", "#dcae28", "#8c6b1d"),
            ("▶", "Game Review", "Learn from your games", "review", "#9b65dc", "#51358c"),
        )
        self.quick_action_buttons: dict[str, QPushButton] = {}
        for index, (icon, title, detail, target, first, second) in enumerate(actions):
            button = QPushButton()
            button.setObjectName("QuickAction")
            button.setMinimumHeight(86)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(
                f"QPushButton#QuickAction {{ background:qlineargradient(x1:0,y1:0,x2:1,y2:1,"
                f"stop:0 {first},stop:1 {second}); }}"
            )
            row = QHBoxLayout(button)
            row.setContentsMargins(10, 8, 8, 8)
            row.setSpacing(8)
            emblem = QLabel(icon)
            emblem.setStyleSheet("color:#ffffffd8; font-size:33px;")
            emblem.setAlignment(Qt.AlignmentFlag.AlignCenter)
            copy = QVBoxLayout()
            copy.setSpacing(3)
            name = QLabel(title)
            name.setStyleSheet("color:white; font-size:13px; font-weight:700;")
            desc = QLabel(detail)
            desc.setStyleSheet("color:#ffffffd0; font-size:10px;")
            desc.setWordWrap(True)
            copy.addWidget(name)
            copy.addWidget(desc)
            copy.addStretch(1)
            row.addWidget(emblem)
            row.addLayout(copy, 1)
            button.clicked.connect(lambda _checked=False, key=target: self.navigate_requested.emit(key))
            grid.addWidget(button, index // 2, index % 2)
            self.quick_action_buttons[target] = button
        self.quick_layout.addLayout(grid, 1)
        self.quick_panel.setMinimumHeight(248)

    def _save_display_name(self) -> None:
        name = self.name_input.text().strip()
        if not name:
            self.name_input.setFocus()
            return
        self.settings.set("profile.display_name", name)
        self.settings.set("profile.setup_completed", True)
        self.set_greeting(name)
        self.display_name_saved.emit(name)

    def refresh_data(self) -> None:
        if self._dashboard_cache_valid or self._refresh_worker is not None:
            return
        self._start_dashboard_refresh()

    def invalidate_data(self) -> None:
        self._dashboard_cache_valid = False
        self._refresh_generation += 1
        if self._refresh_worker is not None:
            self._refresh_pending = True
            if self._refresh_cancel_event is not None:
                self._refresh_cancel_event.set()
            return
        self._start_dashboard_refresh()

    def _start_dashboard_refresh(self) -> None:
        if self._refresh_worker is not None:
            return
        cancel_event = threading.Event()
        worker = _HomeDashboardWorker(
            self.database, self._refresh_generation, cancel_event
        )
        worker.signals.finished.connect(self._dashboard_refresh_finished)
        worker.signals.failed.connect(self._dashboard_refresh_failed)
        self._refresh_worker = worker
        self._refresh_cancel_event = cancel_event
        self._worker_pool.start(worker)

    @Slot(int, object)
    def _dashboard_refresh_finished(
        self, generation: int, snapshot: _HomeDashboardSnapshot | None
    ) -> None:
        self._refresh_worker = None
        self._refresh_cancel_event = None
        if generation == self._refresh_generation and snapshot is not None:
            self._dashboard_snapshot = snapshot
            self._apply_dashboard_snapshot(snapshot)
            self._dashboard_cache_valid = True
        if self._refresh_pending:
            self._refresh_pending = False
            self._start_dashboard_refresh()

    @Slot(int, str)
    def _dashboard_refresh_failed(self, generation: int, message: str) -> None:
        self._refresh_worker = None
        self._refresh_cancel_event = None
        if generation == self._refresh_generation:
            self.refresh_failed.emit(message)
        if self._refresh_pending:
            self._refresh_pending = False
            self._start_dashboard_refresh()

    def _apply_dashboard_snapshot(self, snapshot: _HomeDashboardSnapshot) -> None:
        analyzed = snapshot.analyzed_games
        self.stat_values["games"].setText(f"{analyzed:,}")
        self.stat_notes["games"].setText(
            "from your database" if analyzed else "No games analyzed yet"
        )

        accuracy = (
            snapshot.quiz_correct / snapshot.quiz_attempts * 100.0
            if snapshot.quiz_attempts
            else None
        )
        self.stat_values["quiz_accuracy"].setText(
            f"{accuracy:.0f}%" if accuracy is not None else "—"
        )
        self.stat_notes["quiz_accuracy"].setText(
            f"{snapshot.quiz_attempts} attempts"
            if snapshot.quiz_attempts
            else "No quiz attempts yet"
        )

        rating = snapshot.rating
        if rating is not None:
            self.stat_values["rating"].setText(f"{rating.rating:,}")
            self.stat_notes["rating"].setText(
                f"{rating.source} · {rating.sample} games"
            )
        else:
            self.stat_values["rating"].setText("—")
            self.stat_notes["rating"].setText("No rating data")

        streak = snapshot.activity_streak
        self.stat_values["streak"].setText(str(streak))
        self.stat_notes["streak"].setText(
            "consecutive days" if streak else "Start a review streak"
        )

        counts = snapshot.classifications
        self.donut.set_counts(counts)
        total = sum(counts.values())
        for key, value in self.legend_values.items():
            count = counts[key]
            percent = round(count * 100 / total) if total else 0
            value.setText(f"{count} ({percent}%)" if total else "0")

        self._accuracy_points = [
            (point.date, point.accuracy) for point in snapshot.accuracy_history
        ]
        self._refresh_accuracy_chart()
        self._refresh_suggestions(counts, snapshot.recurring_categories)
        self._render_recent_mistakes(snapshot.recent_mistakes)

    def _refresh_accuracy_chart(self) -> None:
        """Re-slice real quiz history for the selected date range.

        Only the points the database actually returned are drawn; the range
        selector narrows the view and never fabricates missing days.
        """
        limit = int(self.accuracy_range.currentData() or 0)
        self.accuracy_chart.set_points(self._accuracy_points, limit=limit)

    def _refresh_suggestions(
        self,
        counts: dict[str, int],
        recurring: tuple[CategoryCount, ...],
    ) -> None:
        """Populate the suggestion cards from the player's real stored data."""
        if recurring:
            top = recurring[0]
            self.suggestion_details["training"].setText(
                f"Recurring weakness: {_humanize(top.category)} ({top.count}×). "
                "Practice these positions."
            )
        else:
            self.suggestion_details["training"].setText(
                "Practice positions drawn from your real analyzed mistakes."
            )

        total = sum(counts.values())
        if total:
            self.suggestion_details["database"].setText(
                f"{counts['blunder']} blunders · {counts['mistake']} mistakes · "
                f"{counts['inaccuracy']} inaccuracies in your saved analyses."
            )
        else:
            self.suggestion_details["database"].setText(
                "No analyzed mistakes yet — review a game to build your mistake history."
            )

    @staticmethod
    def _move_reference(ply: int, san: str) -> str:
        """Render a stored ply as a readable chess move reference."""
        number = (ply + 1) // 2
        suffix = "." if ply % 2 == 1 else "..."
        san_text = san.strip()
        return f"{number}{suffix} {san_text}".strip()

    def _render_recent_mistakes(
        self, records: tuple[RecentMistake, ...]
    ) -> None:
        for index, record in enumerate(records):
            if index == len(self._recent_rows):
                row = RecentMistakeRow(self)
                row.open_requested.connect(self.mistake_open_requested.emit)
                self._recent_rows.append(row)
                self.recent_body.insertWidget(index, row)
            row = self._recent_rows[index]
            row.set_record(record, compact=self._compact_wide)
            row.show()
        for row in self._recent_rows[len(records):]:
            row.hide()
        self._recent_empty_label.setVisible(not records)

    def _reflow(self, width: int) -> None:
        mode = "wide" if width >= 1100 else "medium" if width >= 760 else "narrow"
        if mode == self._layout_mode:
            return
        self._layout_mode = mode
        while self.dashboard_grid.count():
            self.dashboard_grid.takeAt(0)
        for column in range(3):
            self.dashboard_grid.setColumnStretch(column, 0)
        for row in range(4):
            self.dashboard_grid.setRowStretch(row, 0)

        if width < 760:
            for column in self.dashboard_columns:
                column.hide()
            self.header_grid.addWidget(self.clock_card, 1, 0)
            self.header_grid.setColumnStretch(0, 1)
            self.header_grid.setColumnStretch(1, 0)
            self.dashboard_grid.addWidget(self.stats_panel, 0, 0)
            self.dashboard_grid.addWidget(self.mistakes_panel, 1, 0)
            self.dashboard_grid.addWidget(self.suggestions_panel, 2, 0)
            self.dashboard_grid.addWidget(self.recent_panel, 3, 0)
            self.dashboard_grid.addWidget(self.quick_panel, 4, 0)
            self.dashboard_grid.addWidget(self.timer_panel, 5, 0)
            self.dashboard_grid.setColumnStretch(0, 1)
            self.stats_panel.setMinimumHeight(330)
        elif width < 1100:
            for column in self.dashboard_columns:
                column.hide()
            self.header_grid.addWidget(self.clock_card, 0, 1)
            self.dashboard_grid.addWidget(self.stats_panel, 0, 0, 1, 2)
            self.dashboard_grid.addWidget(self.mistakes_panel, 1, 0)
            self.dashboard_grid.addWidget(self.suggestions_panel, 1, 1)
            self.dashboard_grid.addWidget(self.recent_panel, 2, 0)
            self.dashboard_grid.addWidget(self.quick_panel, 2, 1)
            self.dashboard_grid.addWidget(self.timer_panel, 3, 0, 1, 2)
            self.dashboard_grid.setColumnStretch(0, 1)
            self.dashboard_grid.setColumnStretch(1, 1)
            self.dashboard_grid.setRowStretch(0, 1)
            self.stats_panel.setMinimumHeight(344)
        else:
            self.header_grid.addWidget(self.clock_card, 0, 1)
            self.dashboard_grid.setColumnStretch(0, 52)
            self.dashboard_grid.setColumnStretch(1, 35)
            self.dashboard_grid.setColumnStretch(2, 32)
            for index, (column, column_layout, panels) in enumerate(
                zip(self.dashboard_columns, self.dashboard_column_layouts, self.dashboard_column_panels, strict=True)
            ):
                while column_layout.count():
                    column_layout.takeAt(0)
                top_panel, lower_panel, top_stretch, lower_stretch = panels
                column_layout.addWidget(top_panel, top_stretch)
                column_layout.addWidget(lower_panel, lower_stretch)
                column.show()
                self.dashboard_grid.addWidget(column, 0, index)
            self.stats_panel.setMinimumHeight(352)
        self.updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._reflow(event.size().width())
        self._set_compact_wide(
            event.size().width() >= 1100 and event.size().height() <= 800
        )

    def _set_compact_wide(self, compact: bool) -> None:
        if compact == self._compact_wide:
            return

        self._compact_wide = compact
        standard_stats_height = {
            "wide": 352,
            "medium": 344,
            "narrow": 330,
        }[self._layout_mode]
        self.banner.setMinimumHeight(144 if compact else 168)
        self.accuracy_chart.setMinimumHeight(96 if compact else 132)
        self.stats_panel.setMinimumHeight(
            300 if compact else standard_stats_height
        )
        self.stats_layout.setContentsMargins(
            12 if compact else 14,
            8 if compact else 12,
            12 if compact else 14,
            8 if compact else 14,
        )
        self.stats_layout.setSpacing(6 if compact else 10)
        self.stat_tiles_grid.setVerticalSpacing(6 if compact else 8)
        for tile in self.stat_tiles:
            tile.layout().setContentsMargins(
                6 if compact else 8,
                4 if compact else 8,
                6 if compact else 8,
                4 if compact else 7,
            )
        self.recent_layout.setContentsMargins(
            10 if compact else 14,
            8 if compact else 12,
            10 if compact else 14,
            8 if compact else 14,
        )
        self.recent_layout.setSpacing(6 if compact else 10)
        self.recent_body.setSpacing(6 if compact else 9)
        self.content_layout.setSpacing(8 if compact else 12)
        for column_layout in self.dashboard_column_layouts:
            column_layout.setSpacing(10 if compact else 14)
        for row in self._recent_rows:
            row.set_compact_wide(compact)
        self.updateGeometry()
