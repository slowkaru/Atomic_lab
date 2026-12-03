from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from atomic_lab.gui.layout_parts import page_root


class ExplorePage(QWidget):
    """Polished offline placeholder for the upcoming Atomic Explorer."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        root = page_root(self)
        title = QLabel("Explore")
        title.setObjectName("Title")
        root.addWidget(title)

        stage = QFrame()
        stage.setObjectName("ExploreStage")
        stage.setStyleSheet(
            """
            QFrame#ExploreStage {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 #171e31, stop:1 #111622);
                border: 1px solid #2d3449;
                border-radius: 16px;
            }
            QLabel#ExploreIcon { color: #39c5bb; font-size: 56px; }
            QLabel#ExploreHeadline { color: #f3f4fa; font-size: 25px; font-weight: 700; }
            QLabel#ExploreBody { color: #a3abc0; font-size: 13px; }
            """
        )
        body = QVBoxLayout(stage)
        body.setContentsMargins(32, 34, 32, 34)
        body.addStretch(1)
        icon = QLabel("◈")
        icon.setObjectName("ExploreIcon")
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        headline = QLabel("Atomic Explorer is coming soon")
        headline.setObjectName("ExploreHeadline")
        headline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        message = QLabel(
            "A dedicated space for discovering Atomic Chess positions, tactics, "
            "and ideas from your games."
        )
        message.setObjectName("ExploreBody")
        message.setWordWrap(True)
        message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        message.setMaximumWidth(480)
        body.addWidget(icon)
        body.addSpacing(12)
        body.addWidget(headline)
        body.addSpacing(8)
        body.addWidget(message, 0, Qt.AlignmentFlag.AlignHCenter)
        body.addStretch(1)
        root.addWidget(stage, 1)
