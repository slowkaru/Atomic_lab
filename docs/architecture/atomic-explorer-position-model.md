# Atomic Explorer position model

## Default aggregation identity

Explorer groups a position by the Atomic board state that determines legal
continuations: Atomic variant/rule identity, piece placement (including
promoted-piece state), side to move, cleaned castling rights, and an en-passant
square only when an en-passant capture is legally available. The key excludes
the halfmove and fullmove clocks. It is a board-position key, not a complete
game-state identity.

The schema stores the full FEN clocks and a per-game, per-ply position timeline
separately. That timeline preserves occurrences and their order, including the
repetition count at each indexed position and whether history before the PGN's
initial position is known. A PGN that starts from a custom FEN has no supplied
pre-FEN move history, so Explorer marks that context incomplete rather than
inventing it. The default statistics are explicitly history-agnostic: equal
board-position keys do not imply equal repetition histories or draw context.

## Counting and continuation rules

Each game's first occurrence of a board-position key is the only occurrence
that contributes to the default game counts and move statistics. If the game
reaches the same board position again, the row remains in the history timeline
but is not counted a second time. Continuation statistics therefore use the
move after that earliest occurrence, not a later continuation.

Unknown (`*`, missing, or otherwise unrecognized) results remain visible in the
matched-game count but are excluded from win/draw/loss numerators and from the
known-result percentage denominator. The UI labels both denominators.

## Bounded corpus checks

Position statistics and popular continuations use a deterministic sample of up
to the configured Games to Check limit (1,000–100,000; default 10,000). Active
player, source/platform, result, date, and variant filters are applied before
sampling. To avoid a chronological prefix/suffix, eligible imported-game IDs
are ordered by `((id % 2147483647) * 48271) % 2147483647`, with ID as a
tie-breaker, before the limit is applied. The sample is stable for an unchanged
eligible corpus, but adding or removing imports can change its membership.

The UI distinguishes eligible games, selected/checked sample games, selected
games with index rows (indexed/considered), matched games, known-result games,
and unknown-result games. W/D/L rates use only known results. Matching-game
pages remain keyset-paginated over all filtered indexed matches and are not
restricted to the statistics sample.

Legacy imported games are indexed asynchronously and resumably only when their
stored PGN is present and parseable. A missing PGN is never replaced with a
fabricated move or repetition history. New imports write Explorer rows as part
of the same database transaction as their imported-game positions.

## Filters and corpus mutations

Explorer filters the indexed game set by player, source/platform, result,
inclusive date bounds, and stored variant. Date bounds accept ISO dates; the
query normalizes stored PGN (`YYYY.MM.DD`) and ISO (`YYYY-MM-DD`) date strings
before comparing them.

Imports that include positions update the Explorer index in their import
transaction. Metadata-only imported rows advance the Explorer cache generation
and re-open resumable backfill when necessary. Clearing the imported corpus
deletes its index rows, resets backfill, and advances the generation. The
Database page's individual edit/delete operations apply to analyzed games in
the separate `games` tables; they do not mutate the Explorer corpus.

There is currently no per-imported-game metadata/PGN edit or deletion API.
Direct SQL updates or deletes against `imported_games` or
`explorer_positions` are unsupported: metadata edits would need to invalidate
query caches, and PGN/position edits would additionally need to rebuild that
game's timeline transactionally.

## Explorer navigation and overlays

The board keeps the current `GameSession` mainline as its navigation timeline.
Left/Right/Home/End work while the board has focus; visible First, Previous,
Next, and Last buttons provide the same navigation. Editing widgets retain their
normal keyboard behavior. Playing a legal move after navigating backward uses
the session's branch semantics and discards the abandoned future.

Recommendation arrows use the same square-center geometry as piece rendering;
board orientation and resize affect both through the shared square transform.
Popular frequencies come only from the sampled Explorer query. Engine PV rank
and opacity remain separate: PV1–PV5+ use 100%, 75%, 55%, 40%, and 30% opacity.
An identical popular/engine PV1 move is drawn once in purple and identified as
both sources; lower engine PV overlaps keep the popular classification and
include their engine rank in the arrow label.

Threat display defaults to Off to avoid unsolicited engine work and stale or
misleading tactical annotations. Always analyzes each selected position.
Smart first checks the opponent-to-move Atomic position for a legal move that
captures, gives check, or immediately wins; only then does it ask the engine,
and an arrow is still drawn only when the existing Atomic threat detector
validates one of the returned candidate moves. These are candidate-generation
gates, not claims that a threat exists.
