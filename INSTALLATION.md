# Installation

This candidate is a source distribution for Windows development and local use.
It does not include the portable Atomic Lab application executable or an
installer.

## Requirements

- Windows 10 or 11, x64, for the supported desktop environment.
- Python 3.11 or newer; Python 3.12 is recommended, especially for the
  maintainer packaging scripts.
- Network access when installing package-managed dependencies, importing from
  Lichess, or downloading missing engine assets.

The application uses PySide6, python-chess, requests, keyring, and SQLite.
Python dependencies are installed through the package manager; they are not
vendored as source in this repository. SQLite data, imported games, analyses,
and settings are kept locally. The packaged application defaults to
`%LOCALAPPDATA%\AtomicLab\atomic-lab.db`.

## Install from source

From the repository root in PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m atomic_lab
```

The development extras install test and packaging tools as well as runtime
dependencies. For only the application dependencies, use `python -m pip install
-e .`.

The source candidate includes the Fairy-Stockfish 14 Windows engine, its
GPL-covered exact-commit source archive, and the Atomic NNUE network with CC0
license text and maintainer-confirmed permission. Engine files are verified
against the pinned SHA-256 values documented in
`assets/engine/THIRD-PARTY-NOTICES-ENGINE.md`. If an engine asset is missing,
the maintainer build script can download it from the recorded upstream source
and verifies its hash. See `THIRD_PARTY_LICENSES.md` for provenance and the
dependency inventory.

## Database compatibility and data safety

The supported schema is version 13. Fresh databases and supported existing
schema-13 databases are accepted. Schemas 8 through 12 are not automatically
migrated in place. `MIGRATION_UPGRADE_ENABLED` must remain `False`; do not
override this safeguard or point the application at a personal or production
legacy database. No migration or validation procedure in this release
authorizes changing an existing schema-8-to-12 database.

Lichess imports require an explicit user action and network access; local game
analysis and database features operate offline when their dependencies and
engine assets are available.

## Licensing and Windows bundles

The project owner selected GPL-3.0-or-later for project-owned code. Other
assets and package-managed dependencies retain their own licensing terms.
This source candidate is not a clearance for a future Windows application
bundle; review `WINDOWS_DISTRIBUTION_COMPLIANCE.md` before distributing one.
