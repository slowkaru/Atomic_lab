# Atomic Lab v1.0.0 - Source release candidate

Atomic Lab is a Windows desktop application for Atomic Chess analysis. This
source-only candidate includes the Python application, tests, documentation,
maintainer build configuration, Cburnett piece artwork and notices, the
Fairy-Stockfish engine runtime and exact upstream source archive, and the
Atomic NNUE asset with its CC0 confirmation record. The portable Atomic Lab
executable and installer are intentionally excluded.

## Included capabilities

- Atomic Chess board, legal move handling, engine analysis, game review, and
  factual move explanations.
- Local-first SQLite storage for games, analyses, imports, settings,
  statistics, and training records.
- Local PGN import/export, Lichess Atomic game importing, and exploration of
  imported Atomic positions.
- Python source, tests, project documentation, required engine/assets, and
  third-party notices and corresponding source.

## Database compatibility

The supported database schema is 13. Fresh databases and supported existing
schema-13 databases may be used. No automatic in-place migration from schemas
8 through 12 is supported. `MIGRATION_UPGRADE_ENABLED=False` remains a
required safeguard.

## Known limitations

- Automatic Chess.com archive importing is unavailable; manual PGN paste is
  supported.
- Lichess import requires network access and is subject to upstream
  availability and rate limits.
- No parity with hosted Lichess analysis is claimed.

## Licensing and provenance

The project owner selected GPL-3.0-or-later for project-owned code. The owner
identifies Kero as creator/owner and reports that parents/guardians agree with
the publication and licensing plan. These are owner-reported statements, not
independent legal clearance or signed records. Preserve the project credit:
"Built with passion by Kero." GitHub Copilot was an AI development tool, not a
human author or copyright holder.

The owner reports the icon was AI-generated using ChatGPT for Atomic Lab. No
separate generation record was located in the authorized worktree materials;
no outside artist or uniqueness is claimed. Third-party assets and
package-managed dependencies retain their own licenses. See
`AUTHORS.md`, `NOTICE`, and `THIRD_PARTY_LICENSES.md`.

## Candidate status

Prepared for owner review only; not published. The bundled Fairy-Stockfish
binary matches the official `fairy_sf_14` release asset by SHA-256, while no
build attestation confirms the exact source revision used to produce it.
Future Windows application binary distribution remains uncleared; see
`WINDOWS_DISTRIBUTION_COMPLIANCE.md`.
