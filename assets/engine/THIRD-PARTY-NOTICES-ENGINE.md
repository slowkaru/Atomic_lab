# Fairy-Stockfish and Atomic NNUE notices

## Fairy-Stockfish 14

The original Fairy-Stockfish 14 Windows executable is retained unchanged at
`fairy-stockfish-x86-64.exe`. The exact same byte sequence is available as the
Windows release asset for the `fairy_sf_14` release:

- Release: https://github.com/fairy-stockfish/Fairy-Stockfish/releases/tag/fairy_sf_14
- Asset: https://github.com/fairy-stockfish/Fairy-Stockfish/releases/download/fairy_sf_14/fairy-stockfish_x86-64.exe
- Bytes: 1,735,168
- SHA-256: `28d5c18fd7352d66800d13e1fdd57ba7d64d95c38d93642fd12cbd89e9d0ed73`

The release page identifies commit
`f3e6969d11d1bec17eba26e7ae0e629ad4af71dd`, titled "Fairy-Stockfish 14".
The commit API reports that commit as unsigned. Its complete corresponding
source is included separately at
`third_party/Fairy-Stockfish-fairy_sf_14-f3e6969d.zip`:

- Upstream: https://github.com/fairy-stockfish/Fairy-Stockfish
- Source commit: `f3e6969d11d1bec17eba26e7ae0e629ad4af71dd`
- Source tree: `eb659919caef674ce3a98e15b34f8573e12d4030`
- Exact-commit source archive:
  https://github.com/fairy-stockfish/Fairy-Stockfish/archive/f3e6969d11d1bec17eba26e7ae0e629ad4af71dd.zip
- Included upstream `Copying.txt`, `AUTHORS`, `README.md`, and
  `Top CPU Contributors.txt`
- Included source archive SHA-256:
  `140d8b1cb1c627083e56c9ee452f31ab8f26522d22d2f39ca0a1e26aa5fbd094`

The source `Copying.txt` is the complete GNU General Public License version 3
text. Fairy-Stockfish 14 is distributed under GPL version 3 or later. This
notice and the accompanying exact-revision source archive provide the source
and license separately from the executable.

The bundled executable SHA-256 was compared with a direct download of the
official tagged Windows release asset and matched exactly. This establishes
byte identity with that release asset, not a reproducible build record. No
available build attestation or provenance document establishes that the
binary was compiled from the exact source commit above; binary-to-source
revision identity remains unverified. The executable was not replaced or
rebuilt.

## Atomic NNUE network

Atomic Lab includes the unmodified `atomic-2cf13ff256cc.nnue` evaluation
network linked from the official Fairy-Stockfish NNUE index.

- Author credited by the index: belzedar_
- Publication date listed by the index: 2022-08-24
- Official index: https://fairy-stockfish.github.io/nnue/
- Official download: https://drive.google.com/uc?export=download&id=1bC7T3iDft8Kbuxlu3Vm2fERxk7cOSoDy
- SHA-256: `2cf13ff256cc591bea08e18b228533e60dc58af539e57ae7aa20c9050eec2297`

On 2026-12-03, Fairy-Stockfish maintainer `ianfab` confirmed that the
variant NNUE authors had agreed to release these networks under CC0:
https://github.com/fairy-stockfish/Fairy-Stockfish/discussions/1108#discussioncomment-20109074
The full official CC0 1.0 legal code is included at
`LICENSE-CC0-1.0.txt` and available at
https://creativecommons.org/publicdomain/zero/1.0/legalcode.txt .
The maintainer's reply refers to the authors' agreement in an FSF Discord
discussion; the repository retains the exact discussion link as the
permission record.
