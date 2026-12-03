from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules


root = Path(SPECPATH)
datas = [
    (str(root / "assets" / "engine" / "fairy-stockfish-x86-64.exe"), "engine"),
    (str(root / "assets" / "engine" / "atomic-2cf13ff256cc.nnue"), "engine"),
    (str(root / "assets" / "engine" / "LICENSE-Fairy-Stockfish.txt"), "engine"),
    (str(root / "assets" / "engine" / "THIRD-PARTY-NOTICES-ENGINE.md"), "engine"),
    (str(root / "FAIR_PLAY.md"), "."),
    (str(root / "DEVELOPER_NOTE.md"), "."),
]
datas += collect_data_files("atomic_lab.gui")
hiddenimports = collect_submodules("keyring.backends")

a = Analysis(
    [str(root / "src" / "atomic_lab" / "__main__.py")],
    pathex=[str(root / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AtomicLab",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(root / "assets" / "icon" / "atomic-lab.ico"),
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="AtomicLab",
)
