# Atomic Lab

Atomic Lab is a Windows desktop Atomic Chess analysis and coaching application built with Python, PySide6, python-chess, Fairy-Stockfish, and SQLite.

The application uses `chess.variant.AtomicBoard` as the rules authority. Fairy-Stockfish is started with `UCI_Variant=atomic`, and that setting is reasserted before every search. Engine best moves and principal variations are validated against Atomic legal moves before use.

## Features

- Interactive Atomic Chess board with click-to-move, true drag/drop, promotion selection, legal-move markers, last-move highlights, best-move arrows, explosion effects, and board flipping.
- Lichess-style default board with customizable light/dark squares, highlights, coordinates, accent colors, app themes, and Cburnett SVG or Unicode pieces.
- Play as White, Black, or both players; undo, redo, restart, FEN loading, PGN import, and PGN export.
- Asynchronous Fairy-Stockfish analysis with fixed-depth or Auto iterative-deepening modes, configured or unlimited search time, thread, hash, and MultiPV 1–10 controls; live variation arrows refresh at a configurable 1/2/3/5-second interval.
- Full principal variations, a live White-perspective evaluation bar, clickable variation previews, and cancellation of obsolete searches.
- Automatic engine assessment and grounded explanation after every played move for both colors.
- PGN game review that analyzes every move, saves the result, and shows move-by-move classifications.
- Large local PGN streaming imports and official Lichess API imports with Atomic-only filtering, FEN deduplication, progress, cancellation, and resumable local checkpoints.
- Manual PGN paste import (one or several games at once) for Chess.com and Lichess. Automated Chess.com archive importing is temporarily unavailable; see "Chess.com games (manual import)" below.
- On-demand Lichess training that samples imported positions, analyzes only that batch with Fairy-Stockfish, and saves source-linked quizzes with factual explanations.
- Provider-independent AI coaching for Ollama, OpenAI-compatible APIs, and Gemini.
- Windows Credential Manager storage for API keys. Keys are never written to SQLite, settings, logs, or PGN files.
- Factual offline explanations when no AI provider is configured or a provider fails. The UI explicitly labels these as offline summaries.
- SQLite mistake database, imported-game corpus, recurring weakness queries, statistics, and personalized quizzes.
- Desktop interface with Analysis, Game Review, Lichess Import, Mistake Database, Training, Statistics, and Settings pages.

## Requirements

- Windows 10/11 x64 for the packaged application.
- Python 3.11+ for source development; Python 3.12 is recommended for packaging.
- The bundled Fairy-Stockfish 14 Windows executable and official Atomic NNUE network for engine analysis.
- Internet access only for Lichess API imports, optional AI providers, and first-time asset downloads; local analysis and training work offline.

## Development setup

```bat
py -3.12 -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
python -m pip install -e .[dev]
```

Run the application:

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

## Fairy-Stockfish and Atomic NNUE

The official Fairy-Stockfish 14 binary is stored at:

```text
assets/engine/fairy-stockfish-x86-64.exe
```

Its SHA-256 is pinned to:

```text
28d5c18fd7352d66800d13e1fdd57ba7d64d95c38d93642fd12cbd89e9d0ed73
```

The official Atomic NNUE network is stored at:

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

The build script downloads missing assets from the official sources and validates their checksums before packaging. Fairy-Stockfish's GPLv3+ license remains in `assets/engine/LICENSE-Fairy-Stockfish.txt`; upstream attribution, download sources, and checksums are preserved in `assets/engine/THIRD-PARTY-NOTICES-ENGINE.md`.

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

## AI coach configuration

Open **Settings** in the application.

### Ollama

- Provider: `ollama`
- Model: the name of an installed Ollama model
- Endpoint: leave blank for `http://localhost:11434/api/chat`
- API key: not required

### OpenAI-compatible APIs

- Provider: `openai`
- Model: the model name expected by the endpoint
- Endpoint: leave blank for `https://api.openai.com/v1/chat/completions`, or provide another compatible Chat Completions endpoint
- API key: stored in Windows Credential Manager

### Gemini

- Provider: `gemini`
- Model: a Gemini model name
- Endpoint: leave blank for the official `generateContent` endpoint
- API key: stored in Windows Credential Manager

Prompts contain only engine-produced evidence and explicit instructions not to invent moves, variations, evaluations, or tactical claims. Provider adapter tests use fake transports; live provider quality and availability depend on the configured service, model, network, and credentials.

## Data storage

The packaged application stores its database at:

```text
%LOCALAPPDATA%\AtomicLab\atomic-lab.db
```

The database contains games, move analyses, import jobs, imported games and positions, quizzes, quiz attempts, settings, and an explanation cache. API keys are stored separately in Windows Credential Manager under the `AtomicLab` service.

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
- Live AI calls are not made without user-configured credentials. Offline behavior is always available and clearly labeled.
