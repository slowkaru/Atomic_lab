from __future__ import annotations

import io

import chess
import chess.pgn
import chess.variant
import pytest

from atomic_lab.domain.game import GameSession
from atomic_lab.review.pgn import PGNError, export_session, format_game_metadata, parse_pgn


ATOMIC_PGN = """[Event "Atomic test"]
[Site "local"]
[Date "2026.11.29"]
[White "White"]
[Black "Black"]
[Result "1-0"]
[Variant "Atomic"]

1. e4 e5 2. Nf3 Nc6 1-0
"""


def test_parse_atomic_pgn_replays_all_moves_with_atomic_rules() -> None:
    parsed = parse_pgn(ATOMIC_PGN)

    assert parsed.headers["Event"] == "Atomic test"
    assert parsed.initial_fen == chess.variant.AtomicBoard().fen()
    assert [record.move_uci for record in parsed.session.records] == [
        "e2e4",
        "e7e5",
        "g1f3",
        "b8c6",
    ]
    assert [record.mover for record in parsed.session.records] == [
        chess.WHITE,
        chess.BLACK,
        chess.WHITE,
        chess.BLACK,
    ]


def test_parse_pgn_rejects_non_atomic_variant() -> None:
    pgn = ATOMIC_PGN.replace('[Variant "Atomic"]', '[Variant "Standard"]')

    with pytest.raises(PGNError, match="Atomic"):
        parse_pgn(pgn)


def test_parse_pgn_rejects_illegal_atomic_move() -> None:
    pgn = ATOMIC_PGN.replace("1. e4 e5 2. Nf3 Nc6 1-0", "1. e4 e5 2. Nf3 Nf6 3. e5 1-0")

    with pytest.raises(PGNError):
        parse_pgn(pgn)


def test_export_session_round_trips_through_atomic_pgn_parser() -> None:
    session = GameSession()
    session.play("e2e4")
    session.play("e7e5")
    session.play("g1f3")

    exported = export_session(session, white="Alice", black="Bob", result="*")
    parsed = parse_pgn(exported)

    assert parsed.headers["White"] == "Alice"
    assert parsed.headers["Black"] == "Bob"
    assert parsed.headers["Variant"] == "Atomic"
    assert [record.move_uci for record in parsed.session.records] == [
        "e2e4",
        "e7e5",
        "g1f3",
    ]


def test_export_session_preserves_custom_initial_fen() -> None:
    session = GameSession()
    session.load_fen("7k/8/5K2/8/8/8/8/8 b - - 0 1")
    session.play("h8g8")

    parsed = parse_pgn(export_session(session))

    assert parsed.initial_fen == session.records[0].before_fen
    assert parsed.session.records[0].move_uci == "h8g8"


def test_parse_pgn_rejects_empty_input() -> None:
    with pytest.raises(PGNError):
        parse_pgn("")


def test_parse_chesscom_variants_2pc_atomic_pgn_and_metadata() -> None:
    pgn = """[GameNr "113793474"]
[TimeControl "0+1"]
[Variant "FFA"]
[RuleVariants "Atomic EnPassant Play4Mate"]
[StartFen4 "2PC"]
[White "THEGENERAL1000"]
[WhiteElo "2057"]
[Black "slowkaro"]
[BlackElo "1621"]
[Result "1-0"]
[Termination "Black forfeits on time • 1-0"]
[Site "www.chess.com/variants/atomic/game/113793474"]
[Date "Mon Nov 30 2026 07:12:23 GMT+0000 (Coordinated Universal Time)"]
[CurrentMove "38"]

1. Nj4-i6 .. i10-i9
2. h5-h6 .. g10-g8
3. g5-g7 .. Nj11-k9
4. j5-j7 .. Ne11-f9
5. e5-e7 .. h10-h8
6. f5-f6 .. Nk9xj7
7. Bi4-k6 .. Bf11-j7
8. Bk6xBj7 .. k10-k8
9. k5-k7 .. j10-j9
10. d5-d7 .. Bi11-k9
11. d7-d8 .. i9-i8
12. e7-e8 .. Nf9-e7
13. f6xNe7 .. e10-e9
14. d8xe9 .. Rd11-e11
15. Rd4xd10 .. f10-f9
16. e8-e9 .. Qg11-d11
17. Qg4-d7 .. Qd11-d8+
18. Qd7xQd8 .. O-O
19. e9-e10 .. T
"""
    parsed = parse_pgn(pgn)

    assert len(parsed.session.records) == 37
    assert parsed.session.records[0].move_uci == "g1f3"
    assert parsed.session.records[-1].move_uci == "b6b7"
    meta = format_game_metadata(parsed.headers)
    assert "THEGENERAL1000 (2057)" in meta
    assert "slowkaro (1621)" in meta
    assert "Time 0+1" in meta
