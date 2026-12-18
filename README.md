# Atomic Lab

Atomic Lab is a Windows desktop Atomic Chess analysis application built with Python, PySide6, python-chess, Fairy-Stockfish, and SQLite. It is local-first: games, analyses, imports, and training records are stored in a local SQLite database. Network access is needed to install package-managed dependencies, import from Lichess, or download missing engine assets; ordinary local use after installation can operate offline.

**Copyright (C) 2026 Kero.** This applies only to project-owned Atomic Lab material; it does not claim ownership of third-party code, artwork, or assets, which remain under their respective terms.

**Modified Atomic Lab release candidate.** Modified by Kero; prepared December 18, 2026; version: **v1.0.0 source release candidate**.

The application uses `chess.variant.AtomicBoard` as the rules authority. Fairy-Stockfish is started with `UCI_Variant=atomic`, and that setting is reasserted before every search. Engine best moves and principal variations are validated against Atomic legal moves before use.

This repository prepares a **source release bundle** for the v1.0.0 release candidate. It includes a Fairy-Stockfish Windows engine executable and Atomic NNUE binary, but no Atomic Lab application executable or installer. The Fairy-Stockfish executable is a third-party engine runtime, not the Atomic Lab application; its corresponding upstream source archive and the NNUE asset are documented in [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md). The owner-selected project license for project-owned code is GPL-3.0-or-later; third-party assets and dependencies retain their own terms. See [AUTHORS.md](AUTHORS.md), [NOTICE](NOTICE), and [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).

## Features

- Interactive Atomic Chess board with click-to-move, true drag/drop, promotion selection, legal-move markers, last-move highlights, best-move arrows, explosion effects, and board flipping.
- Lichess-style default board with customizable light/dark squares, highlights, coordinates, accent colors, app themes, and Cburnett SVG or Unicode pieces.
- Play as White, Black, or both players; undo, redo, restart, FEN loading, PGN import, and PGN export.
- Asynchronous Fairy-Stockfish analysis with fixed-depth or Auto iterative-deepening modes, configured or unlimited search time, thread, hash, and MultiPV 1–10 controls; live variation arrows refresh at a configurable 1/2/3/5-second interval.
- Full principal variations, a live White-perspective evaluation bar, clickable variation previews, and cancellation of obsolete searches.
- Automatic engine assessment and grounded explanation after every played move for both colors.
- PGN game review that analyzes every move, saves the result, and shows move-by-move classifications.
- Large local PGN streaming imports and official Lichess API imports with Atomic-only filtering, FEN deduplication, progress, cancellation, and resumable local checkpoints.
- Local Atomic position exploration over the imported corpus, with source-linked games and analysis.
- Manual PGN paste import (one or several games at once) for Chess.com and Lichess. Automated Chess.com archive importing is temporarily unavailable; see "Chess.com games (manual import)" below.
- On-demand Lichess training that samples imported positions, analyzes only that batch with Fairy-Stockfish, and saves source-linked quizzes with factual explanations.
- SQLite mistake database, imported-game corpus, recurring weakness queries, statistics, and personalized quizzes.
- Desktop interface with Analysis, Game Review, Lichess Import, Mistake Database, Training, Statistics, and Settings pages.

## Requirements

- Windows 10/11 x64 for the packaged application.
- Python 3.11+ for source development; Python 3.12 is recommended for packaging.
- The bundled Fairy-Stockfish 14 Windows executable and official Atomic NNUE network for engine analysis.
- Internet access to install dependencies, import from Lichess, or download missing assets; local analysis and training work offline after setup.

## Installation and development

```bat
py -3.12 -m venv .venv
.venv\Scripts\activate
python -m pip install -e ".[dev]"
```

See [INSTALLATION.md](INSTALLATION.md) for source-install steps, data compatibility limits, and engine asset requirements. See [BUILDING.md](BUILDING.md) for maintainer checks and the optional Windows packaging workflow.

Run the application from the source checkout:

```bat
python -m atomic_lab
```

or:

```bat
atomic-lab
```

Run the tests:

```bat
pytest -q
```

The engine integration tests are marked `engine` and are skipped automatically if the bundled executable is absent.

## Database compatibility

The current supported database schema is **13**. Fresh databases and supported existing schema-13 databases may be used. Atomic Lab does not automatically migrate existing schema-8 through schema-12 databases in place. `MIGRATION_UPGRADE_ENABLED` remains `False`; do not bypass the guard or open a legacy database expecting an upgrade. Follow a separately approved upgrade procedure when one is available.

## Fairy-Stockfish and Atomic NNUE

The official Fairy-Stockfish 14 binary is stored at:

```text
assets/engine/fairy-stockfish-x86-64.exe
```

Its SHA-256 is pinned to:

```text
28d5c18fd7352d66800d13e1fdd57ba7d64d95c38d93642fd12cbd89e9d0ed73
```

The corresponding Fairy-Stockfish source archive is included at
`third_party/Fairy-Stockfish-fairy_sf_14-f3e6969d.zip`. It is the official
upstream commit `f3e6969d11d1bec17eba26e7ae0e629ad4af71dd`; see
`assets/engine/THIRD-PARTY-NOTICES-ENGINE.md` for source URL and checksum.

The Atomic NNUE network is stored at:

```text
assets/engine/atomic-2cf13ff256cc.nnue
```

Its SHA-256 is pinned to:

```text
2cf13ff256cc591bea08e18b228533e60dc58af539e57ae7aa20c9050eec2297
```

Official sources:

- Fairy-Stockfish 14 release: https://github.com/fairy-stockfish/Fairy-Stockfish/releases/tag/fairy_sf_14
- NNUE index: https://fairy-stockfish.github.io/nnue/

The NNUE index attributes this 2022 Atomic network to belzedar and reports approximately +719 Elo over classical evaluation. That is an upstream network comparison, not a claim of parity with lichess.org's hosted analysis.

At engine startup, Atomic Lab verifies both pinned checksums, sets `UCI_Variant=atomic` and the absolute `EvalFile` path, enables `Use NNUE`, and requires Fairy-Stockfish's `eval` command to report an actual `NNUE evaluation`. It fails clearly rather than silently falling back to standard chess or classical evaluation. The network is discovered beside the engine, in the source or packaged assets, or through `ATOMIC_LAB_NNUE`.

The Fairy-Stockfish v14 source archive contains its upstream GPL license
(`Copying.txt`) and authorship records. The engine is identified upstream as
GPLv3-or-later. The existing bundled executable has the same SHA-256 as the
official v14 release download; available records do not independently prove
which exact source revision produced that binary.

The NNUE index credits this 2022 Atomic network to belzedar_ and reports
approximately +719 Elo over classical evaluation. The Fairy-Stockfish
maintainer confirmed the network is CC0 1.0 in the linked permission record
documented in `THIRD_PARTY_LICENSES.md`. The performance figure is an upstream
comparison, not a claim of parity with lichess.org's hosted analysis. Build
scripts verify checksums for downloaded engine assets.

The owner reports that the Atomic Lab icon was AI-generated using ChatGPT for
the project; no separate generation record was located in this worktree. This
is owner-provided provenance, not independent legal clearance. See
`THIRD_PARTY_LICENSES.md` for the inventory and source references.

## Themes and board appearance

Open **Settings** to choose an app theme, Lichess Brown/Blue or other board presets, custom square and highlight colors, coordinate visibility, legal-move hints, and piece set. Changes apply immediately to the Analysis, Game Review, and Training boards and persist in SQLite.

The bundled Cburnett SVG pieces come from Lichess and are distributed under GPLv2+. The full license and attribution are preserved beside the assets in `src/atomic_lab/gui/assets/pieces/cburnett/` and included in the Windows package.

## Lichess imports and corpus training

Open **Games Import** to choose one of these automated sources (the page also hosts the manual PGN importer described below):

- **Local PGN collection:** streams the file without loading it all into memory, accepts only explicit Atomic variants, skips malformed or illegal games, deduplicates positions by FEN, and writes positions in batches. Cancelled or failed local jobs can be resumed when the source file is unchanged.
- **Lichess API:** calls the official `GET /api/games/user/{username}` export with `perfType=atomic`, millisecond `since`/`until`, and optional `max`. The PGN response is consumed as a stream. HTTP 429 and 5xx responses are retried with bounded backoff, and failures are shown without exposing credentials.

Imported candidates are stored before analysis. In **Training**, choose the `lichess` mode to sample a small batch, analyze only those positions with Fairy-Stockfish, and create source-linked quizzes. Difficulty is derived from the engine's score gap, and every explanation is a factual engine summary rather than an invented tactical story.

The Lichess API is subject to upstream throttling and availability. Atomic Lab does not claim strength parity with lichess.org's hosted analysis.

### Chess.com games (manual import)

Automatic Chess.com archive importing is **temporarily unavailable** due to integration limitations. It is **deferred and may be restored** in a future update; it is not permanently discontinued. The Chess.com importer code remains in the codebase for that purpose but is not offered in the user interface.

Chess.com games themselves remain fully supported:

- **Manual PGN import:** copy or export a game's PGN from Chess.com and paste it into the **Manual PGN (paste)** box on the Import Games page. Atomic Chess PGNs — including Chess.com 2PC "Variants" exports — are imported with player names, ratings, result, time control, and date preserved. Multiple games can be pasted at once.
- **Game Review:** compatible, manually imported Chess.com Atomic games open in Game Review with engine analysis. As before, move classification labels stay off for Chess.com games and review runs in engine-analysis-only mode.
- **Already imported games:** existing Chess.com records in the database are preserved and remain browsable and reviewable.

Standard Chess and unsupported-variant PGNs are rejected with an explanation; they are never silently treated as Atomic.

## Data storage

The packaged application stores its database at:

```text
%LOCALAPPDATA%\AtomicLab\atomic-lab.db
```

The database contains games, move analyses, import jobs, imported games and positions, quizzes, quiz attempts, settings, and an explanation cache.

Game data and settings stay local unless a user explicitly starts an online Lichess import. Do not put personal databases, PGNs, credentials, logs, or machine-specific settings into a source archive or issue.

## Limitations

- Automatic Chess.com archive importing is unavailable; manual PGN paste remains supported.
- Lichess imports require network access and remain subject to the upstream service's availability and rate limits.
- No automatic in-place migration from database schemas 8–12 is supported; schema-13 compatibility and the disabled upgrade guard are described above.
- Local engine evaluation is not claimed to match lichess.org's hosted analysis.
- This source release bundle is not a portable Windows application package and contains no Atomic Lab application executable or installer.

## Windows build

From PowerShell:

```powershell
.\scripts\build_windows.ps1
```

Or from Command Prompt:

```bat
scripts\build_windows.bat
```

If PowerShell execution policy blocks the `.ps1` directly, use the `.bat` wrapper; it applies `ExecutionPolicy Bypass` only to the build process and does not change the system policy.

To build without rerunning tests:

```powershell
.\scripts\build_windows.ps1 -SkipTests
```

The build produces:

```text
dist\AtomicLab\AtomicLab.exe
```

Keep the entire `dist\AtomicLab` directory together. It contains the Qt runtime, Python runtime, Fairy-Stockfish executable, Atomic NNUE network, piece assets, and license notices.

This source release bundle does not clear a future Windows binary distribution.
Review [WINDOWS_DISTRIBUTION_COMPLIANCE.md](WINDOWS_DISTRIBUTION_COMPLIANCE.md)
before distributing any packaged application.

## Architecture

- `atomic_lab.domain`: Atomic rules helpers, game sessions, engine evidence, and move assessment.
- `atomic_lab.engine`: UCI process management, Atomic variant and NNUE verification, checksum-pinned assets, parsing, validation, cancellation, and async service.
- `atomic_lab.ai`: provider configuration, credential storage, provider adapters, grounded prompts, caching, and offline fallback.
- `atomic_lab.storage`: SQLite schema, migrations, repositories, statistics, imported corpus, and explanation cache.
- `atomic_lab.importing`: bounded-memory local PGN streaming, official Lichess API client, checkpoints, cancellation, and corpus persistence.
- `atomic_lab.review`: PGN import/export, mistake categorization, and automatic per-move review.
- `atomic_lab.training`: personalized and corpus quiz generation, answer validation, scoring, and history.
- `atomic_lab.gui`: PySide6 board, themes, evaluation bar, analysis workspace, review, import, database, training, statistics, and settings pages.
- `atomic_lab.packaging`: package initializer for deployment support.

## Verification notes

- Atomic rules are covered by rule-position tests, including explosions, pawn immunity, en passant, connected kings, castling, king explosion, and checkmate.
- Real Fairy-Stockfish tests verify Atomic mode, NNUE checksum and runtime activation, MultiPV 10, PV legality, cancellation, and obsolete-request replacement.
- GUI tests cover click and drag movement, promotion, themes, evaluation-bar normalization, all seven pages, settings persistence, import progress, training interaction, and a real-engine move-to-explanation-to-database flow.
- Importer tests cover large streaming collections, Atomic-only filtering, malformed-game skipping, FEN and game deduplication, cancellation, local resume, changed-source rejection, Lichess request parameters, 429/5xx retries, and mid-stream failures.
- A real-NNUE integration test verifies that sampled corpus positions produce legal, source-linked quizzes with factual explanations.
