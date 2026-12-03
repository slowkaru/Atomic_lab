from __future__ import annotations

from pathlib import Path

import chess
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer


PIECE_DIRECTORY = Path(__file__).with_name("assets") / "pieces" / "cburnett"
_PIECE_FILES = {
    chess.PAWN: "P",
    chess.KNIGHT: "N",
    chess.BISHOP: "B",
    chess.ROOK: "R",
    chess.QUEEN: "Q",
    chess.KING: "K",
}
_RENDERER_CACHE: dict[Path, QSvgRenderer] = {}


def piece_asset_path(piece: chess.Piece) -> Path | None:
    prefix = "w" if piece.color == chess.WHITE else "b"
    path = PIECE_DIRECTORY / f"{prefix}{_PIECE_FILES[piece.piece_type]}.svg"
    return path if path.is_file() else None


def load_svg_renderer(piece: chess.Piece) -> QSvgRenderer | None:
    path = piece_asset_path(piece)
    if path is None:
        return None
    resolved = path.resolve()
    renderer = _RENDERER_CACHE.get(resolved)
    if renderer is None:
        renderer = QSvgRenderer(str(resolved))
        if not renderer.isValid():
            return None
        _RENDERER_CACHE[resolved] = renderer
    return renderer


def render_piece(painter: QPainter, piece: chess.Piece, rect: QRectF) -> bool:
    renderer = load_svg_renderer(piece)
    if renderer is None:
        return False
    renderer.render(painter, rect)
    return True


def load_piece_pixmap(
    piece: chess.Piece,
    size: int,
    device_pixel_ratio: float = 1.0,
) -> QPixmap | None:
    renderer = load_svg_renderer(piece)
    if renderer is None:
        return None
    logical_size = max(1, int(size))
    dpr = max(1.0, float(device_pixel_ratio))
    pixel_size = max(1, round(logical_size * dpr))
    pixmap = QPixmap(pixel_size, pixel_size)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(dpr)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    renderer.render(painter, QRectF(0.0, 0.0, float(logical_size), float(logical_size)))
    painter.end()
    return pixmap
