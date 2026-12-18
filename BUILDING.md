# Development and build checks

This document covers the source candidate. No portable Windows application
executable or installer is included in the v1.0.0 source release.

## Test suite

Create and activate a Python 3.12 virtual environment, then install the
development extra as described in `INSTALLATION.md`. Run the full suite from
the repository root:

```powershell
python -m pytest -q
```

Engine integration tests are marked `engine` and skip when the Fairy-Stockfish
executable is absent. Tests must use their own temporary databases; never run
validation against a personal database.

## Optional Windows packaging workflow

The existing maintainer script is `scripts/build_windows.ps1`; the
`scripts/build_windows.bat` wrapper is for Command Prompt. The script installs
the development dependencies, downloads missing engine assets, runs tests
unless `-SkipTests` is supplied, invokes PyInstaller, and exercises the
packaged storage self-test. Its output is a `dist\AtomicLab` portable
application directory. This source-release preparation does not run that
workflow or create an executable or installer.

Do not distribute a packaged application until the review in
`WINDOWS_DISTRIBUTION_COMPLIANCE.md` and all rights/notices reviews are
complete.

## Source archive policy

`SOURCE_RELEASE_MANIFEST.md` records the release contents and exclusions.
Local databases, PGNs, credentials, logs, caches, virtual environments, build
outputs, private development notes, and audit work are not part of the source
archive. Exclusions affect only the archive; development files remain in the
worktree.
