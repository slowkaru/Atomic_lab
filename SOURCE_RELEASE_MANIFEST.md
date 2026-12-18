# Atomic Lab v1.0.0 source release manifest

Status: local source-release candidate for owner review; **not published**

Project: Atomic Lab; owner/creator, as reported by the owner: Kero; creation year: 2026

Owner-selected project-code license: `GPL-3.0-or-later`

Prepared from branch `slowkaru-atomic-lab-source-release`, baseline/HEAD
`305d52a0878694a1b110cebc1c6cc4898debf2c6`; release preparation is
uncommitted and included in the local archive. No commit is created.

The archive is built from the intended tracked release files and named
additional materials, not by sweeping arbitrary local paths. The current final
candidate contains 215 files; `SOURCE_RELEASE_CHECKSUMS.txt` lists every
payload entry other than itself.

## Release contents and classifications

| File group | Classification | Treatment |
|---|---|---|
| `src/atomic_lab/**/*.py` | Project application source; rights are represented by owner report | Included. The project owner identifies Kero as creator/owner and selected GPL-3.0-or-later for project-owned code; see `AUTHORS.md` and `NOTICE`. |
| `tests/**/*.py` | Project test source | Included. Tests must use disposable databases. |
| `scripts/*.py`, `scripts/*.ps1`, `scripts/*.bat`, `AtomicLab.spec` | Project development/build source | Included as source/build instructions only. No Windows application packaging command is run for this candidate. |
| `README.md`, `INSTALLATION.md`, `BUILDING.md`, `RELEASE_NOTES.md`, `AUTHORS.md`, `NOTICE`, `THIRD_PARTY_LICENSES.md`, this manifest, `WINDOWS_DISTRIBUTION_COMPLIANCE.md`, `FAIR_PLAY.md`, `DEVELOPER_NOTE.md`, `docs/architecture/*.md` | Project documentation | Included. “Built with passion by Kero.” is preserved. Copilot is identified only as an AI development tool, not a human copyright holder. |
| `.env.example`, `.gitignore`, `pyproject.toml`, `requirements.txt`, `pytest.ini`, `MANIFEST.in` | Project configuration and dependency declarations | Included. `.env.example` contains placeholders, not credentials. Package-managed dependencies are installed separately. |
| `assets/engine/fairy-stockfish-x86-64.exe` | Third-party engine runtime, not the Atomic Lab application | Included. SHA-256 `28d5c18fd7352d66800d13e1fdd57ba7d64d95c38d93642fd12cbd89e9d0ed73`, matching the official tagged release asset. No reproducible-build attestation establishes its exact source revision. |
| `third_party/Fairy-Stockfish-fairy_sf_14-f3e6969d.zip` | Third-party engine source archive | Included as corresponding source material. Exact upstream commit `f3e6969d11d1bec17eba26e7ae0e629ad4af71dd`, tree `eb659919caef674ce3a98e15b34f8573e12d4030`; archive SHA-256 `140d8b1cb1c627083e56c9ee452f31ab8f26522d22d2f39ca0a1e26aa5fbd094`. Contains upstream `Copying.txt`, `AUTHORS`, `README.md`, and `Top CPU Contributors.txt`. |
| `assets/engine/atomic-2cf13ff256cc.nnue` | Third-party binary evaluation network | Included. SHA-256 `2cf13ff256cc591bea08e18b228533e60dc58af539e57ae7aa20c9050eec2297`; the official index credits belzedar_ (2022-08-24), and the cited maintainer confirmation records CC0 1.0 permission. |
| `assets/engine/LICENSE-CC0-1.0.txt` | Third-party license text | Included from Creative Commons' official CC0 1.0 legal code. |
| `src/atomic_lab/gui/assets/pieces/cburnett/*.svg` and adjacent GPL notice/license | Third-party artwork and licensing material | Included under the recorded GPL-2.0-or-later terms; the project does not claim authorship. |
| `assets/icon/atomic-lab.ico` and `src/atomic_lab/gui/assets/icon/atomic-lab.ico` | Project application icon assets | Included; byte-identical with SHA-256 `61db568ee12bd67777d5414104a9cd010a7996c6d98759b4b46780d621612683`. Owner reports AI-generation using ChatGPT for Atomic Lab. No separate generation record was located; no outside artist or uniqueness is claimed. |
| `python-chess`, `PySide6`, `Shiboken6`, `requests`, `keyring`, and development packages declared in manifests | Package-managed dependencies | Not copied as vendored source. Version/license evidence and limitations are listed in `THIRD_PARTY_LICENSES.md`; the environment snapshot is not a lockfile or complete SBOM. |

## Tracked-file audit and exclusions

The baseline had 207 tracked files. The archive includes the 203 selected
baseline tracked files, eight release license/documentation files, the
Fairy-Stockfish exact-commit source archive, CC0 legal text, and checksum
manifest. It excludes these four retained development-only tracked files:

- `docs/archive/phase-reports/2026-12-04-dashboard-visual-refinement-design.md`
- `docs/archive/phase-reports/2026-12-04-dashboard-visual-refinement.md`
- `docs/development/SESSION_HANDOFF_2026-12-07.md`
- `docs/development/performance-scalability-report.md`

They are internal planning, handoff, or performance-report material, not
public release documentation. `DRAFT_GITHUB_RELEASE.md` is also excluded as
an internal proposed description.

The archive excludes `.git`, `dist/`, `build/`, `.venv/`, local databases and
SQLite sidecars, personal PGNs, private logs, temporary benchmarks, caches,
credentials, machine-specific configuration, private audit material, release
drafts, Qt/PySide native `.dll`/`.pyd` files and plugins, PDFium binaries,
Microsoft runtime DLLs, wheels, the packaged Atomic Lab application, and any
installer. No such content is swept from ignored or untracked paths. The
Fairy-Stockfish engine `.exe` is a distinct, required third-party runtime.
The tracked `scripts/bench_scalability.py` is source code; generated benchmark
output is excluded.

The archive assembly uses the tracked-file selection plus the named release
materials and checksum manifest. The resulting ZIP was inspected entry by
entry for prohibited content and actual high-confidence secret markers.
`.env.example` was separately inspected and contains placeholders/comments,
not credentials. No personal database was opened.

`SOURCE_RELEASE_CHECKSUMS.txt` records SHA-256 for each archive payload entry
except itself. The adjacent `.zip.sha256` sidecar records the outer archive
hash. The old `AtomicLab-1.0.0-source.zip` candidate is preserved unchanged;
the final candidate uses the distinct name
`AtomicLab-1.0.0-source-final-candidate.zip`.

## Owner-reported provenance and license scope

The owner identifies Kero as creator/owner, creation year 2026, current
GitHub identity `slowkaru`, and former identity `slowkiru`; the owner reports
that parents/guardians agree with the publication/licensing plan. These are
owner-reported statements, not independent legal clearance or signed legal
records. The project-code license is `GPL-3.0-or-later`; third-party
dependencies and assets retain their own licenses. The complete GPLv3 text
is provided in `LICENSE`; no additional GPL section 7 terms are added.

The owner reports the icon was AI-generated using ChatGPT for Atomic Lab. No
separate generation record was located in this worktree. No unknown artist is
attributed; no uniqueness claim is made. GitHub Copilot was an AI development
tool, not a human author or copyright holder.

## Review status before publication

- The owner must approve the final archive and release description before
  publication. No publication is performed by preparing this candidate.
- The Fairy-Stockfish engine binary matches the SHA-256 of the official
  `fairy_sf_14` release asset, but there is no build attestation proving it
  was compiled from the exact included source revision. Do not claim that
  relationship as verified.
- Future Windows binary distribution is not cleared; see
  `WINDOWS_DISTRIBUTION_COMPLIANCE.md`. This is separate from the source-only
  candidate and does not claim completion of Qt, PDFium, or Microsoft runtime
  investigations.

Database policy is unchanged: fresh schema-13 and supported existing
schema-13 databases only; no automatic in-place migrations from schemas 8–12;
`MIGRATION_UPGRADE_ENABLED=False`. The archive contains no user database.

This manifest and archive are local preparation artifacts only. No release,
upload, or publication is authorized by their creation.
