from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtGui import QFontDatabase

from atomic_lab.gui.themes import build_stylesheet


def load_application_fonts() -> None:
    font_dir = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    for filename in ("segoeui.ttf", "segoeuib.ttf", "seguisym.ttf"):
        path = font_dir / filename
        if path.is_file():
            QFontDatabase.addApplicationFont(str(path))


DARK_STYLESHEET = build_stylesheet("dark")


CLASSIFICATION_COLORS = {
    "best": "#62d68a",
    "good": "#9bd68a",
    "inaccuracy": "#e8c55b",
    "mistake": "#ed9b4b",
    "blunder": "#ff6b6b",
}
