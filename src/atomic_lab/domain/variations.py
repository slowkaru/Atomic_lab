"""Manual variation trees for Analysis and Game Review.

A :class:`VariationTree` layers user-created branches on top of an existing
:class:`~atomic_lab.domain.game.GameSession` mainline. The mainline session is
shared by reference and is **never** mutated here: every variation owns its own
``GameSession`` seeded from the exact mainline position where the branch was
created. This reuses the single move-history / Atomic-rules implementation
(legality checks, exploding captures, castling, promotion and terminal handling)
instead of duplicating it.

Typical use:

    tree = VariationTree(session)          # session is the imported mainline
    branch = tree.start_variation(base_ply=4)
    tree.play("e2e4")                      # recorded on the branch, not the game
    tree.return_to_mainline()              # back to the untouched original line
"""

from __future__ import annotations

from dataclasses import dataclass

import chess

from atomic_lab.domain.game import GameSession, MoveRecord
from atomic_lab.domain.rules import AtomicRulesError, board_from_fen


def mainline_fen_at(mainline: GameSession, ply: int) -> str:
    """FEN of the mainline position after ``ply`` moves (clamped to range)."""
    records = mainline.records
    if ply <= 0 or not records:
        return mainline.initial_fen
    if ply >= len(records):
        return records[-1].after_fen
    return records[ply - 1].after_fen


@dataclass
class Variation:
    """A user-created branch seeded from a mainline position."""

    id: str
    base_ply: int
    base_fen: str
    session: GameSession
    parent_id: str | None = None

    @property
    def move_count(self) -> int:
        return self.session.move_count

    @property
    def ply(self) -> int:
        return self.session.ply

    @property
    def records(self) -> tuple[MoveRecord, ...]:
        return self.session.records

    def label(self, index: int) -> str:
        if self.move_count == 0:
            return f"Variation {index} (from ply {self.base_ply})"
        first = self.records[0].san
        return f"Variation {index} (from ply {self.base_ply}: {first}…)"


class VariationTree:
    """Store and navigate user-created manual variations over a mainline."""

    def __init__(self, mainline: GameSession) -> None:
        self.mainline = mainline
        self._variations: dict[str, Variation] = {}
        self._order: list[str] = []
        self._counter = 0
        self.active_id: str | None = None

    # -- lifecycle ---------------------------------------------------------
    def reset(self, mainline: GameSession) -> None:
        """Point the tree at a new mainline and drop every existing variation."""
        self.mainline = mainline
        self._variations = {}
        self._order = []
        self._counter = 0
        self.active_id = None

    # -- creation ----------------------------------------------------------
    def start_variation(
        self,
        *,
        base_ply: int | None = None,
        base_fen: str | None = None,
        parent_id: str | None = None,
    ) -> Variation:
        """Create a branch from ``base_ply`` (default: the mainline cursor).

        ``base_fen`` may be supplied to branch from an arbitrary position (for
        example from inside another variation); otherwise the mainline FEN at
        ``base_ply`` is used.
        """
        if base_fen is None:
            if base_ply is None:
                base_ply = self.mainline.ply
            base_fen = mainline_fen_at(self.mainline, base_ply)
        elif base_ply is None:
            base_ply = self.mainline.ply
        self._counter += 1
        variation = Variation(
            id=f"var{self._counter}",
            base_ply=base_ply,
            base_fen=base_fen,
            session=GameSession(board_from_fen(base_fen)),
            parent_id=parent_id,
        )
        self._variations[variation.id] = variation
        self._order.append(variation.id)
        self.active_id = variation.id
        return variation

    def discard(self, variation_id: str) -> None:
        """Remove an empty variation again (e.g. an illegal first move)."""
        variation = self._variations.get(variation_id)
        if variation is None:
            return
        self._variations.pop(variation_id, None)
        if variation_id in self._order:
            self._order.remove(variation_id)
        if self.active_id == variation_id:
            self.active_id = None

    def discard_active_if_empty(self) -> None:
        variation = self.active_variation()
        if variation is not None and variation.move_count == 0:
            self.discard(variation.id)

    # -- access ------------------------------------------------------------
    def variations(self) -> list[Variation]:
        return [self._variations[vid] for vid in self._order]

    def get(self, variation_id: str) -> Variation | None:
        return self._variations.get(variation_id)

    def active_variation(self) -> Variation | None:
        if self.active_id is None:
            return None
        return self._variations.get(self.active_id)

    def is_variation_active(self) -> bool:
        return self.active_variation() is not None

    def active_session(self) -> GameSession:
        variation = self.active_variation()
        return variation.session if variation is not None else self.mainline

    def has_variations(self) -> bool:
        return bool(self._order)

    # -- navigation --------------------------------------------------------
    def select(self, variation_id: str) -> None:
        if variation_id in self._variations:
            self.active_id = variation_id

    def return_to_mainline(self) -> None:
        self.active_id = None

    # -- moves -------------------------------------------------------------
    def play(self, move: chess.Move | str) -> MoveRecord:
        """Play a manual move on the active line (variation or the mainline).

        Raises :class:`AtomicRulesError` for illegal Atomic moves, leaving the
        active session unchanged (the underlying ``GameSession`` validates).
        """
        return self.active_session().play(move)

    def undo(self) -> None:
        self.active_session().undo()

    def redo(self) -> None:
        self.active_session().redo()

    def go_to_ply(self, ply: int) -> None:
        self.active_session().go_to_ply(ply)

    def can_undo(self) -> bool:
        return self.active_session().can_undo

    def can_redo(self) -> bool:
        return self.active_session().can_redo


__all__ = ["Variation", "VariationTree", "mainline_fen_at", "AtomicRulesError"]
