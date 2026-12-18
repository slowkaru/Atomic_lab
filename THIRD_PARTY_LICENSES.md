# Third-party components and licensing review

This inventory records third-party source, assets, and dependency metadata
observed for this candidate. The project license does not supersede any
dependency or asset license. Owner-reported authorship and permission is
identified as such; it is not independent legal clearance.

## Tracked third-party source and binary assets

| Component | Candidate material | Evidence and license status |
|---|---|---|
| Fairy-Stockfish 14 | `assets/engine/fairy-stockfish-x86-64.exe`; `third_party/Fairy-Stockfish-fairy_sf_14-f3e6969d.zip` | Official release `fairy_sf_14` identifies source commit `f3e6969d11d1bec17eba26e7ae0e629ad4af71dd`, tree `eb659919caef674ce3a98e15b34f8573e12d4030`. The complete Git archive of that exact commit is included, with upstream `Copying.txt`, `AUTHORS`, `README.md`, and `Top CPU Contributors.txt`; see `assets/engine/THIRD-PARTY-NOTICES-ENGINE.md`. The source archive SHA-256 is `140d8b1cb1c627083e56c9ee452f31ab8f26522d22d2f39ca0a1e26aa5fbd094`. The 1,735,168-byte bundled binary hashes to `28d5c18fd7352d66800d13e1fdd57ba7d64d95c38d93642fd12cbd89e9d0ed73`, matching both the prior recorded checksum and the official tagged Windows release asset downloaded for comparison. That byte match does not establish a build-from-source relationship; no build attestation identifies the exact source revision used to compile it. The executable is an engine runtime, not the Atomic Lab application executable. |
| Atomic NNUE network | `assets/engine/atomic-2cf13ff256cc.nnue` | The official Fairy-Stockfish NNUE index identifies the Atomic network, credits belzedar_, and lists 2022-08-24. The owner-provided record points to maintainer `ianfab`'s confirmation that variant NNUE authors agreed to CC0 1.0. The official CC0 legal code is included at `assets/engine/LICENSE-CC0-1.0.txt`. SHA-256: `2cf13ff256cc591bea08e18b228533e60dc58af539e57ae7aa20c9050eec2297`. |
| Cburnett piece artwork | `src/atomic_lab/gui/assets/pieces/cburnett/*.svg` | The adjacent notice identifies Colin M.L. Burnett, the Lichess mirror and Wikimedia source, and GPL-2.0-or-later. The complete GPL version 2 text is in `LICENSE-GPL-2.0.txt`. The notice describes the assets as unmodified; this review did not independently compare each SVG with upstream. These assets remain under their own license. |
| Atomic Lab application icon | `assets/icon/atomic-lab.ico`; `src/atomic_lab/gui/assets/icon/atomic-lab.ico` | Both copies are byte-identical (SHA-256 `61db568ee12bd67777d5414104a9cd010a7996c6d98759b4b46780d621612683`). The owner reports the icon was AI-generated using ChatGPT for Atomic Lab. No separate generation prompt/output record was located in the authorized worktree materials. No outside artist is attributed and no claim of uniqueness is made. This is owner-provided provenance, not independent legal clearance. |
| Other vendored libraries | None identified in the source tree | The Python modules under `src/atomic_lab/` are application source. Fairy-Stockfish source, Cburnett artwork, the NNUE network, and icon are identified separately above. |

## Package-managed dependencies and metadata snapshot

Direct dependencies are declared in `pyproject.toml` and `requirements.txt`.
The following version/license snapshot was read from already-installed
distribution metadata in the available Python 3.14.7 environment; it was not
installed or updated for this task. It is not a lockfile, a fresh resolution,
or a complete SBOM for all platform/optional extras. The package index and
original download source for that environment were not recorded. All listed
Python dependencies are installed separately by users; none of their package
source or native modules is bundled in this source archive.

### Direct dependencies

| Distribution | Declared scope | Observed version | Metadata license | Source/status |
|---|---|---:|---|---|
| `PySide6` | Runtime | 6.12.1 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | External install; Qt terms and notices apply to selected modules. |
| `python-chess` | Runtime | 1.999 | GPL-3.0+ | External install; `chess` is a separate distribution below. |
| `requests` | Runtime | 2.34.2 | Apache-2.0 | External install. |
| `keyring` | Runtime | 25.7.0 | MIT | External install. |
| `pytest` | Development | 9.2.0 | MIT | External install; not runtime application code. |
| `pytest-qt` | Development | 4.5.0 | MIT | External install; not runtime application code. |
| `PyInstaller` | Optional Windows packaging | 6.22.3 | GPL-2.0-or-later with its published application-building exception; certain files Apache-2.0 | External install; no PyInstaller-built Atomic Lab application is included. |
| `setuptools` | Build | 84.2.1 | MIT | External build dependency. |
| `wheel` | Build declaration | Not installed in inspected environment | Not established | Declared in `pyproject.toml`; metadata/version unavailable locally and not inferred. |

### Transitive distributions present in the inspected environment

The local metadata dependency relationships identified these distributions
under the installed direct dependencies. Platform markers were evaluated for
the current Windows environment. This snapshot does not claim that every
optional dependency or every future resolver outcome is covered.

| Distribution | Observed version | Metadata license | Source / distribution status |
|---|---:|---|---|
| `PySide6_Essentials` | 6.12.1 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | External Qt for Python package; not bundled. |
| `PySide6_Addons` | 6.12.1 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | External Qt for Python package; not bundled. |
| `PySide6_WebEngine` | 6.12.1.140 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | External Qt for Python package; not bundled. |
| `PySide6_Pdf` | 6.12.1.140 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | External Qt for Python package; not bundled. |
| `shiboken6` | 6.12.1 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | External Qt for Python binding; not bundled. |
| `chess` | 1.11.2 | GPL-3.0+ | External distribution pulled by `python-chess`; not bundled. |
| `charset-normalizer` | 3.5.3 | MIT | External HTTP dependency; not bundled. |
| `idna` | 3.20 | BSD-3-Clause | External HTTP dependency; not bundled. |
| `urllib3` | 2.8.0 | MIT | External HTTP dependency; not bundled. |
| `certifi` | 2026.11.20 | MPL-2.0 | External HTTP dependency; not bundled. |
| `pywin32-ctypes` | 0.2.3 | BSD-3-Clause | External dependency; not bundled. |
| `jaraco.classes` | 3.4.0 | MIT | External keyring dependency; not bundled. |
| `jaraco.functools` | 4.6.0 | MIT | External keyring dependency; not bundled. |
| `jaraco.context` | 6.1.2 | MIT | External dependency; not bundled. |
| `more-itertools` | 11.2.1 | MIT | External keyring dependency; not bundled. |
| `colorama` | 0.4.6 | BSD | External test/tooling dependency; not bundled. |
| `iniconfig` | 2.3.1 | MIT | External test dependency; not bundled. |
| `packaging` | 26.4 | Apache-2.0 OR BSD-2-Clause | External build/test dependency; not bundled. |
| `pluggy` | 1.7.0 | MIT | External test dependency; not bundled. |
| `Pygments` | 2.21.0 | BSD-2-Clause | External test/documentation dependency; not bundled. |
| `typing_extensions` | 4.16.0 | PSF-2.0 | External package dependency; not bundled. |
| `altgraph` | 0.17.5 | MIT | External PyInstaller dependency; not bundled. |
| `pefile` | 2024.8.26 | MIT | External PyInstaller dependency; not bundled. |
| `pyinstaller-hooks-contrib` | 2026.10 | Apache/GPLv2 license classifiers; per-file mapping not established | External PyInstaller dependency; not bundled. |

Installed metadata supplied upstream project URLs for some distributions;
other source URLs and the original package registry were absent from the local
metadata and are not inferred here. Preserve each exact package version's
license/notices when installing or redistributing it. No third-party Python
package source, wheel, `.pyd`, or native `.dll` is included in this archive.

## Windows binary distribution status

This source candidate is separate from a Windows application bundle. It
includes no PySide6/Qt native libraries or plugins, PDFium binary, Microsoft
runtime DLL, portable Atomic Lab executable, or installer. The available
PySide6 metadata offers LGPL/GPL license choices; no module-specific Windows
packaging compliance review is claimed here. Future Windows binary
distribution is **not cleared**. See
`WINDOWS_DISTRIBUTION_COMPLIANCE.md` for a concise future-review checklist
based only on existing evidence.

## Owner-reported project and asset provenance

- The owner identifies Kero as creator/owner, creation year 2026, current
  GitHub identity `slowkaru` and former identity `slowkiru`; the owner reports
  parents/guardians agree with the publication/licensing plan. This report is
  not independent legal clearance or a signed record.
- The project owner selected `GPL-3.0-or-later` for project-owned code.
  `LICENSE` is the complete GNU GPL version 3 text; `pyproject.toml` uses the
  SPDX expression. This notice adds no GPL section 7 terms.
- The owner reports the application icon was AI-generated using ChatGPT for
  Atomic Lab. No separate generation record was located in this worktree.
  No unknown human artist is attributed and no uniqueness claim is made.
- GitHub Copilot was an AI development tool, not a human author or copyright
  holder.

The bundled Fairy-Stockfish binary is byte-identical by SHA-256 to the official
tagged release download. That does not independently establish a
reproducible-build or exact source-revision relationship.

## Source records

- Fairy-Stockfish 14 release:
  <https://github.com/fairy-stockfish/Fairy-Stockfish/releases/tag/fairy_sf_14>
- Fairy-Stockfish exact source commit:
  <https://github.com/fairy-stockfish/Fairy-Stockfish/commit/f3e6969d11d1bec17eba26e7ae0e629ad4af71dd>
- Fairy-Stockfish exact source archive:
  <https://github.com/fairy-stockfish/Fairy-Stockfish/archive/f3e6969d11d1bec17eba26e7ae0e629ad4af71dd.zip>
- Fairy-Stockfish NNUE index:
  <https://fairy-stockfish.github.io/nnue/>
- NNUE CC0 maintainer confirmation:
  <https://github.com/fairy-stockfish/Fairy-Stockfish/discussions/1108#discussioncomment-20109074>
- CC0 1.0 legal code:
  <https://creativecommons.org/publicdomain/zero/1.0/legalcode.txt>
- Cburnett pieces as mirrored by Lichess:
  <https://github.com/lichess-org/lila/tree/master/public/piece/cburnett>
- python-chess package metadata:
  <https://pypi.org/project/python-chess/>
- Qt for Python licensing:
  <https://doc.qt.io/qtforpython-6/licenses.html>
- Qt third-party component licensing:
  <https://doc.qt.io/qt-6/licenses-used-in-qt.html>
- Qt open-source licensing obligations:
  <https://www.qt.io/development/open-source-lgpl-obligations>
- PyInstaller license:
  <https://pyinstaller.org/en/stable/license.html>
