from __future__ import annotations

import chess
import pytest

from atomic_lab.gui import pieces
from atomic_lab.gui.board_widget import BoardWidget
from atomic_lab.gui.themes import BoardTheme


def test_cburnett_piece_assets_load_for_every_piece(qtbot) -> None:
    for color in (chess.WHITE, chess.BLACK):
        for piece_type in chess.PIECE_TYPES:
            piece = chess.Piece(piece_type, color)
            path = pieces.piece_asset_path(piece)
            assert path is not None and path.is_file()
            assert pieces.load_piece_pixmap(piece, 64) is not None


def test_missing_piece_asset_returns_none_for_unicode_fallback(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(pieces, "PIECE_DIRECTORY", tmp_path)
    piece = chess.Piece(chess.PAWN, chess.WHITE)

    assert pieces.piece_asset_path(piece) is None
    assert pieces.load_piece_pixmap(piece, 64) is None


def test_board_widget_uses_selected_svg_piece_set(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.set_appearance(BoardTheme(), piece_set="cburnett")
    piece = chess.Piece(chess.KNIGHT, chess.WHITE)

    pixmap = widget._piece_pixmap(piece, 64)

    assert pixmap is not None
    assert not pixmap.isNull()
    widget.grab()


def test_board_widget_falls_back_to_unicode_for_unknown_piece_set(qtbot) -> None:
    widget = BoardWidget()
    qtbot.addWidget(widget)
    widget.set_appearance(BoardTheme(), piece_set="unknown")

    assert widget._piece_pixmap(chess.Piece(chess.PAWN, chess.WHITE), 64) is None
    assert widget.piece_set == "unknown"


def test_svg_renders_at_requested_hidpi_resolution_without_upscaling(qtbot) -> None:
    piece = chess.Piece(chess.QUEEN, chess.WHITE)

    pixmap = pieces.load_piece_pixmap(piece, 128, device_pixel_ratio=2.0)

    assert pixmap is not None
    assert pixmap.width() == 256
    assert pixmap.height() == 256
    assert pixmap.devicePixelRatio() == pytest.approx(2.0)
