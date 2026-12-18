from __future__ import annotations

import io
import re
from dataclasses import dataclass

import chess
import chess.pgn
import chess.variant

from atomic_lab.domain.game import GameSession
from atomic_lab.domain.rules import AtomicRulesError, board_from_fen


class PGNError(ValueError):
    pass


class PGNFilteredError(PGNError):
    """A valid PGN that is outside the Atomic import filter."""


@dataclass(frozen=True)
class ParsedGame:
    headers: dict[str, str]
    initial_fen: str
    session: GameSession
    pgn: str


_HEADER_RE = re.compile(r'^\s*\[([A-Za-z0-9_]+)\s+"((?:[^"\\]|\\.)*)"\]\s*$')
_CHESSCOM_2PC_MOVE_RE = re.compile(
    r"^(?:O-O-O|O-O|[KQRBN]?[d-k](?:[4-9]|1[01])[-x][KQRBN]?[d-k](?:[4-9]|1[01])(?:=[QRBN]|[QRBN])?)(?:\+\+|[+#])?$"
)
_CHESSCOM_2PC_SQ_RE = re.compile(r"^[KQRBN]?([d-k])(1[01]|[4-9])$")


def extract_pgn_headers(text: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for line in text.splitlines():
        match = _HEADER_RE.match(line)
        if match:
            headers[match.group(1)] = match.group(2).replace('\\"', '"')
        elif line.strip() and not line.strip().startswith("%"):
            if headers:
                break
    return headers


def _extract_pgn_body(text: str) -> str:
    lines: list[str] = []
    in_body = False
    for line in text.splitlines():
        if not in_body and _HEADER_RE.match(line):
            continue
        if line.strip() or in_body:
            in_body = True
            lines.append(line)
    return "\n".join(lines)


def _is_chesscom_variants_atomic(headers: dict[str, str], body: str) -> bool:
    rule_variants = headers.get("RuleVariants", "").lower()
    variant = headers.get("Variant", "").strip().lower()
    site = headers.get("Site", "").lower()
    start_fen4 = headers.get("StartFen4", "").strip().upper()
    is_atomic_rules = "atomic" in rule_variants or (variant == "ffa" and "atomic" in site)
    if not is_atomic_rules:
        return False
    # StartFen4 selects the starting preset. Only the two-player preset (2PC) is
    # supported; multi-player presets (e.g. 4PC) must not be interpreted as 2PC.
    if start_fen4 and start_fen4 != "2PC":
        return False
    return start_fen4 == "2PC" or ".." in body or bool(re.search(r"[d-k](?:1[01]|[4-9])[-x]", body))


def _map_2pc_square(file_ch: str, rank_str: str) -> str:
    file_idx = ord(file_ch) - ord("d")
    rank_idx = int(rank_str) - 4
    if not (0 <= file_idx <= 7 and 0 <= rank_idx <= 7):
        raise PGNError(f"Square {file_ch}{rank_str} is outside the 8x8 2PC Atomic board")
    return chess.square_name(chess.square(file_idx, rank_idx))


def _parse_chesscom_variants_atomic(text: str, headers: dict[str, str]) -> ParsedGame:
    body = _extract_pgn_body(text)
    # Strip brace comments and semicolon line comments
    cleaned = re.sub(r"\{[^}]*\}", " ", body)
    cleaned = re.sub(r";[^\n]*", " ", cleaned)

    initial_fen = headers.get("FEN") or chess.variant.AtomicBoard().fen()
    try:
        session = GameSession(board_from_fen(initial_fen))
    except AtomicRulesError as exc:
        raise PGNError(str(exc)) from exc

    raw_tokens = cleaned.split()
    move_count = 0
    for token in raw_tokens:
        tok = token.strip()
        if not tok or tok == ".." or tok == "...":
            continue
        if re.fullmatch(r"\d+\.+", tok):
            continue
        if tok in {"1-0", "0-1", "1/2-1/2", "*", "T", "R", "D", "S", "#", "draw"}:
            continue
        if re.match(r"^\d+\.", tok):
            tok = re.sub(r"^\d+\.+", "", tok)
            if not tok:
                continue
        if not _CHESSCOM_2PC_MOVE_RE.match(tok):
            raise PGNError(f"Unsupported Chess.com Atomic move token: {tok}")

        core = tok.rstrip("+#")
        board = session.board
        if core in {"O-O", "O-O-O"}:
            try:
                move = board.parse_san(core)
            except ValueError as exc:
                raise PGNError(f"Illegal castling move in PGN: {tok}") from exc
        else:
            promo: int | None = None
            if "=" in core:
                core, promo_ch = core.split("=", 1)
                promo = chess.PIECE_SYMBOLS.index(promo_ch.lower())
            elif core[-1] in {"Q", "R", "B", "N"}:
                promo = chess.PIECE_SYMBOLS.index(core[-1].lower())
                core = core[:-1]
            sep = "x" if "x" in core else "-"
            parts = core.split(sep, 1)
            if len(parts) != 2:
                raise PGNError(f"Invalid Chess.com Atomic move: {tok}")
            m_src = _CHESSCOM_2PC_SQ_RE.match(parts[0])
            m_dst = _CHESSCOM_2PC_SQ_RE.match(parts[1])
            if m_src is None or m_dst is None:
                raise PGNError(f"Invalid square in Chess.com Atomic move: {tok}")
            src = _map_2pc_square(m_src.group(1), m_src.group(2))
            dst = _map_2pc_square(m_dst.group(1), m_dst.group(2))
            uci = src + dst + (chess.piece_symbol(promo) if promo else "")
            try:
                move = chess.Move.from_uci(uci)
            except ValueError as exc:
                raise PGNError(f"Invalid UCI move {uci} from {tok}") from exc
            # Auto-queen if pawn reaches last rank without explicit promotion suffix
            if move not in board.legal_moves and promo is None:
                queen_move = chess.Move.from_uci(uci + "q")
                if queen_move in board.legal_moves:
                    move = queen_move

        try:
            session.play(move)
            move_count += 1
        except (AtomicRulesError, ValueError) as exc:
            raise PGNError(f"Illegal Atomic move {tok}: {exc}") from exc

    if move_count == 0 and not headers:
        raise PGNError("PGN contains no moves")

    normalized_headers = dict(headers)
    normalized_headers.setdefault("Result", "*")
    standardized_pgn = export_session(
        session,
        white=normalized_headers.get("White", "White"),
        black=normalized_headers.get("Black", "Black"),
        result=normalized_headers.get("Result", "*"),
        extra_headers=normalized_headers,
    )
    return ParsedGame(
        headers=normalized_headers,
        initial_fen=initial_fen,
        session=session,
        pgn=standardized_pgn,
    )


def format_game_metadata(headers: dict[str, str]) -> str:
    white = headers.get("White", "White")
    black = headers.get("Black", "Black")
    w_elo = headers.get("WhiteElo", "").strip()
    b_elo = headers.get("BlackElo", "").strip()
    w_label = f"{white} ({w_elo})" if w_elo and w_elo != "?" else white
    b_label = f"{black} ({b_elo})" if b_elo and b_elo != "?" else black
    parts = [f"{w_label} vs {b_label}"]
    if headers.get("Result"):
        parts.append(headers["Result"])
    tc = headers.get("TimeControl", "").strip()
    if tc and tc != "-":
        parts.append(f"Time {tc}")
    date = (headers.get("UTCDate") or headers.get("Date") or "").strip()
    if date and date != "????.??.??":
        parts.append(date)
    return "  •  ".join(parts)


def parse_pgn(text: str) -> ParsedGame:
    if not text.strip():
        raise PGNError("PGN is empty")
    headers = extract_pgn_headers(text)
    body = _extract_pgn_body(text)
    if _is_chesscom_variants_atomic(headers, body):
        return _parse_chesscom_variants_atomic(text, headers)

    try:
        game = chess.pgn.read_game(io.StringIO(text))
    except ValueError as exc:
        raise PGNError(f"Invalid PGN: {exc}") from exc
    if game is None:
        raise PGNError("PGN contains no game")
    if game.errors:
        raise PGNError(f"Invalid PGN: {game.errors[0]}")
    variant = game.headers.get("Variant", "Atomic").strip().lower()
    rule_variants = game.headers.get("RuleVariants", "").strip().lower()
    site = game.headers.get("Site", "").strip().lower()
    if variant != "atomic" and "atomic" not in rule_variants and not ("atomic" in site and variant in {"", "ffa"}):
        raise PGNFilteredError("Only Atomic Chess PGNs are supported")

    try:
        initial_fen = game.board().fen()
        session = GameSession(board_from_fen(initial_fen))
        node = game
        while node.variations:
            node = node.variations[0]
            if node.move is None:
                raise PGNError("PGN contains a null move")
            session.play(node.move)
    except (AtomicRulesError, ValueError) as exc:
        raise PGNError(str(exc)) from exc

    return ParsedGame(
        headers=dict(game.headers),
        initial_fen=initial_fen,
        session=session,
        pgn=text,
    )


def export_session(
    session: GameSession,
    *,
    white: str = "White",
    black: str = "Black",
    result: str = "*",
    extra_headers: dict[str, str] | None = None,
) -> str:
    game = chess.pgn.Game()
    game.headers["Event"] = (extra_headers or {}).get("Event", "Atomic Lab")
    game.headers["Site"] = (extra_headers or {}).get("Site", "local")
    game.headers["White"] = white
    game.headers["Black"] = black
    game.headers["Result"] = result
    game.headers["Variant"] = "Atomic"
    if extra_headers:
        for key in ("Date", "UTCDate", "UTCTime", "WhiteElo", "BlackElo", "TimeControl", "Termination"):
            val = extra_headers.get(key)
            if val:
                game.headers[key] = val
    if session.initial_fen != chess.variant.AtomicBoard().fen():
        game.headers["SetUp"] = "1"
        game.headers["FEN"] = session.initial_fen

    node = game
    board = board_from_fen(session.initial_fen)
    for record in session.records:
        move = chess.Move.from_uci(record.move_uci)
        node = node.add_variation(move)
        board.push(move)

    output = io.StringIO()
    print(game, file=output, end="")
    return output.getvalue()
