from __future__ import annotations

import time
from dataclasses import dataclass

import chess
import chess.variant
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QInputDialog, QSizePolicy, QWidget


from atomic_lab.gui import pieces
from atomic_lab.gui.themes import BoardTheme


PIECE_GLYPHS = {
    "k": "♚",
    "q": "♛",
    "r": "♜",
    "b": "♝",
    "n": "♞",
    "p": "♟",
}


@dataclass(frozen=True)
class ArrowSpec:
    uci: str
    color: str | None = None
    alpha: int = 215
    width: float = 5.5
    sources: tuple[str, ...] = ()
    label: str = ""
    rank: int | None = None
    frequency: int | None = None


class BoardWidget(QWidget):
    move_played = Signal(str)
    navigation_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.board = chess.variant.AtomicBoard()
        self.orientation = chess.WHITE
        self.selected_square: chess.Square | None = None
        self.hint_square: chess.Square | None = None
        self.best_move: str | None = None
        self.secondary_move: str | None = None
        self.secondary_move_color: str = "#ed9b4b"
        # A distinct BLUE arrow used in Training to reveal the engine's best move
        # after the learner plays a good alternative. It is deliberately separate
        # from the red threat arrows and the hint's best-move arrow so the three
        # never share a colour.
        self.best_move_arrow: str | None = None
        self.best_move_arrow_color: str = "#2f6fed"
        self.popular_arrows: list[ArrowSpec] = []
        self.engine_arrows: list[ArrowSpec] = []
        self.explorer_recommendation_arrows: list[ArrowSpec] = []
        self._explorer_recommendations_active = False
        self.variation_arrows: list[ArrowSpec] = []
        self.threat_arrows: list[ArrowSpec] = []
        self.explorer_navigation_enabled = False
        self.explosion_squares: tuple[chess.Square, ...] = ()
        self.last_move: tuple[chess.Square, chess.Square] | None = None
        self.interactive = True
        self._review_evaluation_cp: int | None = None
        self._review_classification: str | None = None
        self._review_eval_loss: int | None = None
        self.board_theme = BoardTheme()
        self.show_coordinates = True
        self.show_legal_moves = True
        self.piece_set = "cburnett"
        self._piece_pixmaps: dict[tuple[str, int, float], QPixmap | None] = {}
        self._drag_start: QPointF | None = None
        self._dragging = False
        self._drag_piece: chess.Piece | None = None
        self._drag_position: QPointF | None = None
        self._hover_square: chess.Square | None = None
        self._explosion_started = 0.0
        self._explosion_timer = QTimer(self)
        self._explosion_timer.setInterval(30)
        self._explosion_timer.timeout.connect(self._update_explosion)
        # Optional performance instrumentation (set by MainWindow if enabled)
        self._perf_paint_tracker = None
        # Kept just below the enforced 960x620 minimum window: the tallest board
        # page (Game Review, which carries an extra banner + summary row) needs the
        # board floor to be <=340 so its minimum height fits the window content
        # area without clipping. The board still renders at its full available
        # size (driven by the layout), so this only lifts the artificial floor.
        self.setMinimumSize(340, 340)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # Keep the board 1:1 and let the layout give it the largest available square.
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return width

    def sizeHint(self) -> QSize:
        return QSize(560, 560)

    def minimumSizeHint(self) -> QSize:
        return QSize(340, 340)

    @property
    def dragging(self) -> bool:
        return self._dragging

    @property
    def drag_piece(self) -> chess.Piece | None:
        return self._drag_piece

    @property
    def drag_position(self) -> QPointF | None:
        return self._drag_position

    def _reset_drag(self, *, clear_selection: bool = False) -> None:
        self._drag_start = None
        self._dragging = False
        self._drag_piece = None
        self._drag_position = None
        self._hover_square = None
        if clear_selection:
            self.selected_square = None
        self.update()

    def set_board(self, board: chess.variant.AtomicBoard) -> None:
        self.board = board.copy()
        self.selected_square = None
        self.hint_square = None
        self._reset_drag(clear_selection=True)
        self.update()

    def set_orientation(self, orientation: chess.Color) -> None:
        self.orientation = orientation
        self.update()

    def set_interactive(self, interactive: bool) -> None:
        self.interactive = interactive
        if not interactive:
            self.selected_square = None
            self._reset_drag(clear_selection=True)
        self.update()

    def set_appearance(
        self,
        board_theme: BoardTheme,
        *,
        show_coordinates: bool = True,
        show_legal_moves: bool = True,
        piece_set: str = "unicode",
    ) -> None:
        self.board_theme = board_theme
        self.show_coordinates = show_coordinates
        self.show_legal_moves = show_legal_moves
        if self.piece_set != piece_set:
            self._piece_pixmaps.clear()
        self.piece_set = piece_set
        self.update()

    def _piece_pixmap(self, piece: chess.Piece, size: int):
        if self.piece_set != "cburnett":
            return None
        dpr = round(max(1.0, float(self.devicePixelRatioF())), 2)
        key = (piece.symbol(), size, dpr)
        if key not in self._piece_pixmaps:
            self._piece_pixmaps[key] = pieces.load_piece_pixmap(piece, size, dpr)
        return self._piece_pixmaps[key]

    def square_color(self, square: chess.Square) -> QColor:
        light = (chess.square_file(square) + chess.square_rank(square)) % 2 == 1
        return QColor(self.board_theme.light_square if light else self.board_theme.dark_square)

    def set_best_move(self, uci: str | None) -> None:
        self.best_move = uci
        self.update()

    def set_variation_arrows(self, arrows: list[ArrowSpec] | None) -> None:
        self.variation_arrows = list(arrows) if arrows else []
        self.update()

    def set_popular_arrows(self, arrows: list[ArrowSpec] | None) -> None:
        self.popular_arrows = list(arrows) if arrows else []
        self.update()

    def set_engine_arrows(self, arrows: list[ArrowSpec] | None) -> None:
        self.engine_arrows = list(arrows) if arrows else []
        self.update()

    def set_explorer_recommendation_arrows(
        self, arrows: list[ArrowSpec] | None
    ) -> None:
        self.explorer_recommendation_arrows = list(arrows) if arrows else []
        self._explorer_recommendations_active = True
        if self.explorer_recommendation_arrows:
            self.setToolTip(
                "\n".join(
                    f"{arrow.uci}: {arrow.label or ', '.join(arrow.sources)}"
                    for arrow in self.explorer_recommendation_arrows
                )
            )
        else:
            self.setToolTip("")
        self.update()

    def set_threat_arrows(self, arrows: list[ArrowSpec] | None) -> None:
        self.threat_arrows = list(arrows) if arrows else []
        self.update()

    def set_secondary_arrow(self, uci: str | None, color: str = "#ed9b4b") -> None:
        self.secondary_move = uci
        self.secondary_move_color = color
        self.update()

    def set_best_move_arrow(self, uci: str | None, color: str = "#2f6fed") -> None:
        """Blue arrow marking the engine's best move (Training good-alternative feedback).

        Kept separate from :meth:`set_best_move` (the hint arrow) and the red
        threat arrows so the engine's recommendation is visually distinct.
        """
        self.best_move_arrow = uci
        self.best_move_arrow_color = color
        self.update()

    def set_hint_square(self, square: chess.Square | None) -> None:
        self.hint_square = square
        self.update()

    def set_last_move(self, move: tuple[chess.Square, chess.Square] | None) -> None:
        self.last_move = move
        self.update()

    def set_review_info(
        self,
        *,
        evaluation_cp: int | None = None,
        classification: str | None = None,
        eval_loss: int | None = None,
        best_move: str | None = None,
    ) -> None:
        """Store review information to display after a move in interactive review mode."""
        self._review_evaluation_cp = evaluation_cp
        self._review_classification = classification
        self._review_eval_loss = eval_loss
        if best_move is not None:
            self.best_move = best_move
        self.update()

    def show_explosion(self, squares: tuple[chess.Square, ...]) -> None:
        self.explosion_squares = squares
        self._explosion_started = time.monotonic()
        self._explosion_timer.start()
        self.update()

    def _update_explosion(self) -> None:
        if time.monotonic() - self._explosion_started >= 0.7:
            self.explosion_squares = ()
            self._explosion_timer.stop()
        self.update()

    def _geometry(self) -> tuple[float, float, float]:
        margin = 24.0
        side = max(1.0, min(self.width(), self.height()) - margin * 2)
        x = (self.width() - side) / 2
        y = (self.height() - side) / 2
        return x, y, side / 8.0

    def square_rect(self, square: chess.Square) -> QRectF:
        x, y, size = self._geometry()
        file = chess.square_file(square)
        rank = chess.square_rank(square)
        if self.orientation == chess.BLACK:
            file = 7 - file
        else:
            rank = 7 - rank
        return QRectF(x + file * size, y + rank * size, size, size)

    def square_center(self, square: chess.Square) -> QPointF:
        rect = self.square_rect(square)
        return rect.center()

    def arrow_endpoints(self, move: chess.Move) -> tuple[QPointF, QPointF]:
        """Return the exact rendered centers of an arrow's source and target squares."""
        return (
            self.square_center(move.from_square),
            self.square_center(move.to_square),
        )

    def _square_at(self, position: QPointF) -> chess.Square | None:
        x, y, size = self._geometry()
        if not (x <= position.x() < x + size * 8 and y <= position.y() < y + size * 8):
            return None
        file = int((position.x() - x) / size)
        rank = int((position.y() - y) / size)
        if self.orientation == chess.BLACK:
            file = 7 - file
        else:
            rank = 7 - rank
        return chess.square(file, rank)

    def _legal_targets(self) -> set[chess.Square]:
        if self.selected_square is None:
            return set()
        return {move.to_square for move in self.board.legal_moves if move.from_square == self.selected_square}

    def _try_move(self, source: chess.Square, target: chess.Square) -> bool:
        move = chess.Move(source, target)
        if move not in self.board.legal_moves:
            promotion_moves = [
                candidate
                for candidate in self.board.legal_moves
                if candidate.from_square == source
                and candidate.to_square == target
                and candidate.promotion is not None
            ]
            if not promotion_moves:
                return False
            promotion = self._choose_promotion()
            if promotion is None:
                return False
            move = chess.Move(source, target, promotion=promotion)
            if move not in self.board.legal_moves:
                return False
        self.selected_square = None
        self.move_played.emit(move.uci())
        self.update()
        return True

    def _choose_promotion(self) -> int | None:
        choices = ["Queen", "Rook", "Bishop", "Knight"]
        choice, accepted = QInputDialog.getItem(
            self,
            "Pawn promotion",
            "Choose a promotion piece:",
            choices,
            0,
            False,
        )
        if not accepted:
            return None
        return {
            "Queen": chess.QUEEN,
            "Rook": chess.ROOK,
            "Bishop": chess.BISHOP,
            "Knight": chess.KNIGHT,
        }[choice]

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._reset_drag(clear_selection=True)
            return
        if event.button() != Qt.MouseButton.LeftButton or not self.interactive:
            return
        square = self._square_at(QPointF(event.position()))
        if square is None:
            return
        if self.selected_square is not None and square in self._legal_targets():
            self._try_move(self.selected_square, square)
            return
        piece = self.board.piece_at(square)
        if piece is not None and piece.color == self.board.turn:
            self.selected_square = square
            self._drag_start = QPointF(event.position())
            self._drag_piece = piece
            self._dragging = False
            self._drag_position = None
            self._hover_square = square
        else:
            if self.selected_square is not None and square not in self._legal_targets():
                return
            self.selected_square = None
            self._reset_drag()
        self.update()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_start is None or not (event.buttons() & Qt.MouseButton.LeftButton):
            return
        position = QPointF(event.position())
        if not self._dragging and (position - self._drag_start).manhattanLength() > 6:
            self._dragging = True
        if self._dragging:
            self._drag_position = position
            self._hover_square = self._square_at(position)
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton or not self.interactive:
            return
        if self._dragging and self.selected_square is not None:
            target = self._square_at(QPointF(event.position()))
            if target is not None and target in self._legal_targets():
                self._try_move(self.selected_square, target)
            elif target is None:
                self.selected_square = None
        self._reset_drag()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._reset_drag(clear_selection=True)
            event.accept()
            return
        if self.explorer_navigation_enabled and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            navigation = {
                Qt.Key.Key_Left: "previous",
                Qt.Key.Key_Right: "next",
                Qt.Key.Key_Home: "first",
                Qt.Key.Key_End: "last",
            }.get(event.key())
            if navigation is not None:
                self.navigation_requested.emit(navigation)
                event.accept()
                return
        super().keyPressEvent(event)

    def _draw_arrow(
        self,
        painter: QPainter,
        source: chess.Square,
        target: chess.Square,
        color_hex: str | None = None,
        alpha: int = 215,
        width: float = 5.5,
    ) -> None:
        start, end = self.arrow_endpoints(chess.Move(source, target))
        vector = end - start
        length = (vector.x() ** 2 + vector.y() ** 2) ** 0.5
        if length < 1:
            return
        direction = vector / length
        normal = QPointF(-direction.y(), direction.x())
        head_half = max(6.0, width * 1.65)
        shaft_end = end - direction * (head_half * 1.25)
        color = QColor(color_hex or self.board_theme.best_move)
        color.setAlpha(max(20, min(255, alpha)))
        painter.setPen(QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(start, shaft_end)
        painter.setBrush(color)
        painter.setPen(Qt.PenStyle.NoPen)
        arrow = QPolygonF(
            [
                end,
                shaft_end + normal * head_half,
                shaft_end - normal * head_half,
            ]
        )
        painter.drawPolygon(arrow)

    def _draw_piece(self, painter: QPainter, piece: chess.Piece, rect: QRectF) -> None:
        if self.piece_set == "cburnett":
            target = rect.adjusted(rect.width() * 0.03, rect.height() * 0.03, -rect.width() * 0.03, -rect.height() * 0.03)
            if pieces.render_piece(painter, piece, target):
                return
        pixmap = self._piece_pixmap(piece, max(1, int(rect.width() * 0.94)))
        if pixmap is not None:
            painter.drawPixmap(rect.toRect(), pixmap)
            return
        font = QFont("Segoe UI Symbol", max(1, int(rect.width() * 0.76)))
        painter.setFont(font)
        color = QColor(245, 247, 250) if piece.color == chess.WHITE else QColor(20, 22, 26)
        painter.setPen(color)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, PIECE_GLYPHS[piece.symbol().lower()])

    def paintEvent(self, event) -> None:
        tracker = self._perf_paint_tracker
        if tracker is None:
            self._paint_board(event)
            return
        tracker.paint_event_start()
        try:
            self._paint_board(event)
        finally:
            tracker.paint_event_end()

    def _paint_board(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.fillRect(self.rect(), QColor(self.board_theme.background))
        x, y, size = self._geometry()

        for square in chess.SQUARES:
            rect = self.square_rect(square)
            painter.fillRect(rect, self.square_color(square))
            if self.last_move and square in self.last_move:
                last_move = QColor(self.board_theme.last_move_square)
                last_move.setAlpha(120)
                painter.fillRect(rect, last_move)
            if square == self.selected_square:
                selected = QColor(self.board_theme.selected_square)
                selected.setAlpha(140)
                painter.fillRect(rect, selected)
            if square == self.hint_square:
                hint_color = QColor(self.board_theme.best_move)
                hint_color.setAlpha(150)
                painter.fillRect(rect, hint_color)
                painter.setPen(QPen(QColor(self.board_theme.best_move), 3))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(rect.adjusted(1.5, 1.5, -1.5, -1.5))

        if self.selected_square is not None and self.show_legal_moves:
            legal_move = QColor(self.board_theme.legal_move)
            for target in self._legal_targets():
                rect = self.square_rect(target)
                center = rect.center()
                if self.board.piece_at(target) is None:
                    legal_move.setAlpha(125)
                    painter.setBrush(legal_move)
                    painter.setPen(Qt.PenStyle.NoPen)
                    radius = size * 0.16
                    painter.drawEllipse(center, radius, radius)
                else:
                    legal_move.setAlpha(165)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.setPen(QPen(legal_move, max(2.5, size * 0.08)))
                    radius = size * 0.42
                    painter.drawEllipse(center, radius, radius)

        if self._dragging and self._hover_square in self._legal_targets():
            rect = self.square_rect(self._hover_square).adjusted(2, 2, -2, -2)
            painter.setPen(QPen(QColor(self.board_theme.selected_square), 3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rect)

        for square in chess.SQUARES:
            if self._dragging and square == self.selected_square:
                continue
            piece = self.board.piece_at(square)
            if piece is None:
                continue
            self._draw_piece(painter, piece, self.square_rect(square))

        if self.secondary_move:
            try:
                move = chess.Move.from_uci(self.secondary_move)
                self._draw_arrow(
                    painter,
                    move.from_square,
                    move.to_square,
                    color_hex=self.secondary_move_color,
                    alpha=185,
                )
            except ValueError:
                pass

        if self._explorer_recommendations_active:
            recommendations = self.explorer_recommendation_arrows
        else:
            recommendations = self.popular_arrows
        for spec in reversed(recommendations):
            try:
                move = chess.Move.from_uci(spec.uci)
                self._draw_arrow(
                    painter,
                    move.from_square,
                    move.to_square,
                    color_hex=spec.color or "#2F6FED",
                    alpha=spec.alpha,
                    width=spec.width,
                )
            except ValueError:
                pass

        if self.variation_arrows:
            for spec in reversed(self.variation_arrows):
                try:
                    move = chess.Move.from_uci(spec.uci)
                    self._draw_arrow(
                        painter,
                        move.from_square,
                        move.to_square,
                        color_hex=spec.color,
                        alpha=spec.alpha,
                        width=spec.width,
                    )
                except ValueError:
                    pass
        elif self.best_move:
            try:
                move = chess.Move.from_uci(self.best_move)
                self._draw_arrow(painter, move.from_square, move.to_square)
            except ValueError:
                pass

        if not self._explorer_recommendations_active:
            for spec in reversed(self.engine_arrows):
                try:
                    move = chess.Move.from_uci(spec.uci)
                    self._draw_arrow(
                        painter,
                        move.from_square,
                        move.to_square,
                        color_hex=spec.color or "#20B66A",
                        alpha=spec.alpha,
                        width=spec.width,
                    )
                except ValueError:
                    pass

        for spec in reversed(self.threat_arrows):
            try:
                move = chess.Move.from_uci(spec.uci)
                self._draw_arrow(
                    painter,
                    move.from_square,
                    move.to_square,
                    color_hex=spec.color or "#d9534f",
                    alpha=spec.alpha,
                    width=spec.width,
                )
            except ValueError:
                pass

        # Blue arrow marking the engine's best move after a good alternative. Drawn
        # last so it stays visible over the red threat arrows when both are present.
        if self.best_move_arrow:
            try:
                move = chess.Move.from_uci(self.best_move_arrow)
                self._draw_arrow(
                    painter,
                    move.from_square,
                    move.to_square,
                    color_hex=self.best_move_arrow_color,
                    alpha=225,
                    width=6.0,
                )
            except ValueError:
                pass

        # Draw review info (evaluation + classification) below the board
        if self._review_classification is not None or self._review_evaluation_cp is not None:
            painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            parts: list[str] = []
            if self._review_classification is not None:
                color = QColor(self.board_theme.best_move)
                if self._review_classification == "blunder":
                    color = QColor("#ff6b6b")
                elif self._review_classification == "mistake":
                    color = QColor("#ed9b4b")
                elif self._review_classification == "inaccuracy":
                    color = QColor("#e8c55b")
                else:
                    color = QColor("#62d68a")
                painter.setPen(color)
                parts.append(self._review_classification.upper())
            if self._review_eval_loss is not None:
                painter.setPen(QColor(self.board_theme.coordinate))
                parts.append(f"loss {self._review_eval_loss} cp")
            if parts:
                text = "  •  ".join(parts)
                painter.drawText(QRectF(x, y + size * 8 + 18, size * 8, 18), Qt.AlignmentFlag.AlignCenter, text)

        if self._dragging and self._drag_piece is not None and self._drag_position is not None:
            ghost_size = size * 0.94
            ghost_rect = QRectF(
                self._drag_position.x() - ghost_size / 2,
                self._drag_position.y() - ghost_size / 2,
                ghost_size,
                ghost_size,
            )
            painter.save()
            painter.setOpacity(0.88)
            self._draw_piece(painter, self._drag_piece, ghost_rect)
            painter.restore()

        if self.show_coordinates:
            painter.setFont(QFont("Segoe UI", 9))
            coordinate = QColor(self.board_theme.coordinate)
            painter.setPen(coordinate)
            for file in range(8):
                rect = self.square_rect(chess.square(file, 0))
                painter.drawText(QRectF(rect.left(), y + size * 8 + 2, size, 18), Qt.AlignmentFlag.AlignCenter, chr(97 + file))
            for rank in range(8):
                rect = self.square_rect(chess.square(0, rank))
                painter.drawText(QRectF(x - 20, rect.top(), 18, size), Qt.AlignmentFlag.AlignCenter, str(rank + 1))

        if self.explosion_squares:
            elapsed = time.monotonic() - self._explosion_started
            progress = min(1.0, elapsed / 0.7)
            alpha = int(220 * (1.0 - progress))
            for square in self.explosion_squares:
                center = self.square_center(square)
                radius = size * (0.25 + progress * 0.9)
                gradient = self._explosion_gradient(center, radius, alpha)
                painter.fillRect(self.square_rect(square), gradient)

    @staticmethod
    def _explosion_gradient(center: QPointF, radius: float, alpha: int):
        from PySide6.QtGui import QRadialGradient

        gradient = QRadialGradient(center, radius)
        gradient.setColorAt(0.0, QColor(255, 245, 180, alpha))
        gradient.setColorAt(0.35, QColor(255, 140, 40, alpha))
        gradient.setColorAt(0.75, QColor(220, 45, 25, int(alpha * 0.65)))
        gradient.setColorAt(1.0, QColor(120, 10, 0, 0))
        return gradient
