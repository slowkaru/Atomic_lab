from __future__ import annotations

from PySide6.QtCore import QByteArray, QSize, QTimer, QUrl, Qt
from PySide6.QtGui import QDesktopServices, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

DISCORD_USERNAME = "slowkaru"
LICHESS_ACCOUNTS = (
    ("krkrrom", "https://lichess.org/@/krkrrom"),
    ("slowkiru", "https://lichess.org/@/slowkiru"),
)
CHESSCOM_ACCOUNTS = (
    ("slowkaro", "https://www.chess.com/member/slowkaro"),
)

_DISCORD_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="16" height="16">
  <path fill="#9fb2cc" d="M19.5 5.4A15.4 15.4 0 0 0 15.7 4l-.2.4a13.8 13.8 0 0 1 3.3 1.7 11.4 11.4 0 0 0-4.3-1.4 12.2 12.2 0 0 0-5 0A11.4 11.4 0 0 0 5.2 6.1 13.8 13.8 0 0 1 8.5 4.4L8.3 4a15.4 15.4 0 0 0-3.8 1.4C2.1 9 1.4 12.5 1.8 16a15.6 15.6 0 0 0 4.7 2.4l1-1.6c-.5-.2-1-.5-1.5-.8l.4-.3a11 11 0 0 0 11.2 0l.4.3c-.5.3-1 .6-1.5.8l1 1.6a15.6 15.6 0 0 0 4.7-2.4c.5-4.1-.8-7.6-2.7-10.6ZM9.2 13.8c-.9 0-1.6-.8-1.6-1.8s.7-1.8 1.6-1.8 1.6.8 1.6 1.8-.7 1.8-1.6 1.8Zm5.6 0c-.9 0-1.6-.8-1.6-1.8s.7-1.8 1.6-1.8 1.6.8 1.6 1.8-.7 1.8-1.6 1.8Z"/>
</svg>"""

_LICHESS_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="16" height="16">
  <path fill="#c8d3e3" d="M12 2.5C7 2.5 3 6.5 3 11.5c0 4.3 3 7.9 7 8.8V17c-2.5-.8-4.2-3.1-4.2-5.8 0-3.4 2.8-6.2 6.2-6.2 2.7 0 5 1.7 5.9 4.2l2.5-.8C19.2 4.8 15.9 2.5 12 2.5Zm1.5 6.8-4.8 3.2 1.8 1.5-1.2 3.5h5.7l1.8-4.8-3.3-3.4Z"/>
</svg>"""

_CHESSCOM_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="16" height="16">
  <path fill="#82b366" d="M12 3a3.5 3.5 0 0 0-1.6 6.6c-1.7 1.1-2.9 3.1-3.1 5.4H6v2.2h12V15h-1.3c-.2-2.3-1.4-4.3-3.1-5.4A3.5 3.5 0 0 0 12 3ZM5 19v2h14v-2H5Z"/>
</svg>"""


def _svg_icon(svg_bytes: bytes, size: int = 14) -> QIcon:
    renderer = QSvgRenderer(QByteArray(svg_bytes))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    return QIcon(pixmap)


def _svg_label(svg_bytes: bytes, tooltip: str, size: int = 14) -> QLabel:
    lbl = QLabel()
    lbl.setPixmap(_svg_icon(svg_bytes, size).pixmap(QSize(size, size)))
    lbl.setFixedSize(size + 2, size + 2)
    lbl.setToolTip(tooltip)
    return lbl


class DeveloperContactsWidget(QWidget):
    """Permanent sidebar footer with developer links and copyable Discord handle."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DeveloperContacts")
        self._collapsed = False

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 6)
        root.setSpacing(6)

        separator = QFrame()
        separator.setFrameShape(QFrame.Shape.HLine)
        separator.setFrameShadow(QFrame.Shadow.Sunken)
        separator.setStyleSheet("color: #2f3b4d;")
        root.addWidget(separator)

        # Expanded panel
        self.expanded_widget = QFrame()
        self.expanded_widget.setObjectName("DevContactsCard")
        self.expanded_widget.setStyleSheet(
            """
            QFrame#DevContactsCard {
                background: #10131a;
                border: 1px solid #2b3545;
                border-radius: 8px;
            }
            QLabel#DevContactsTitle {
                font-size: 11px;
                font-weight: 700;
                color: #97a3b5;
                letter-spacing: 0.4px;
            }
            QLabel#DevContactText {
                font-size: 11px;
                color: #d6dde8;
            }
            QLabel#DevFooter {
                font-size: 10px;
                color: #7c899d;
            }
            QPushButton#DevCopyBtn {
                font-size: 10px;
                padding: 2px 6px;
                border-radius: 4px;
                border: 1px solid #344054;
                background: #1b2230;
                color: #d6dde8;
            }
            QPushButton#DevCopyBtn:hover {
                border-color: #3d83c5;
                color: #ffffff;
            }
            """
        )
        exp_layout = QVBoxLayout(self.expanded_widget)
        exp_layout.setContentsMargins(8, 8, 8, 8)
        exp_layout.setSpacing(5)

        header = QLabel("Find the Developer")
        header.setObjectName("DevContactsTitle")
        exp_layout.addWidget(header)

        # Discord (copyable text, no invented link)
        discord_row = QHBoxLayout()
        discord_row.setContentsMargins(0, 0, 0, 0)
        discord_row.setSpacing(5)
        discord_row.addWidget(_svg_label(_DISCORD_SVG, "Discord handle"))
        self.discord_label = QLabel(f"Discord: {DISCORD_USERNAME}")
        self.discord_label.setObjectName("DevContactText")
        self.discord_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.discord_label.setToolTip(f"Discord username: {DISCORD_USERNAME}")
        self.copy_discord_button = QPushButton("Copy")
        self.copy_discord_button.setObjectName("DevCopyBtn")
        self.copy_discord_button.setToolTip(f"Copy Discord username ({DISCORD_USERNAME})")
        self.copy_discord_button.clicked.connect(self._copy_discord)
        discord_row.addWidget(self.discord_label, 1)
        discord_row.addWidget(self.copy_discord_button, 0)
        exp_layout.addLayout(discord_row)

        # Lichess links
        lichess_row = QHBoxLayout()
        lichess_row.setContentsMargins(0, 0, 0, 0)
        lichess_row.setSpacing(5)
        lichess_row.addWidget(_svg_label(_LICHESS_SVG, "Lichess profiles"))
        lichess_links_html = " · ".join(
            f"<a href='{url}' style='color:#7cb7f2; text-decoration:none;'>{name}</a>"
            for name, url in LICHESS_ACCOUNTS
        )
        self.lichess_label = QLabel(f"Lichess: {lichess_links_html}")
        self.lichess_label.setObjectName("DevContactText")
        self.lichess_label.setOpenExternalLinks(True)
        self.lichess_label.setTextFormat(Qt.TextFormat.RichText)
        self.lichess_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.lichess_label.setWordWrap(True)
        lichess_row.addWidget(self.lichess_label, 1)
        exp_layout.addLayout(lichess_row)

        # Chess.com link
        chesscom_row = QHBoxLayout()
        chesscom_row.setContentsMargins(0, 0, 0, 0)
        chesscom_row.setSpacing(5)
        chesscom_row.addWidget(_svg_label(_CHESSCOM_SVG, "Chess.com profile"))
        chesscom_links_html = " · ".join(
            f"<a href='{url}' style='color:#62d68a; text-decoration:none;'>{name}</a>"
            for name, url in CHESSCOM_ACCOUNTS
        )
        self.chesscom_label = QLabel(f"Chess.com: {chesscom_links_html}")
        self.chesscom_label.setObjectName("DevContactText")
        self.chesscom_label.setOpenExternalLinks(True)
        self.chesscom_label.setTextFormat(Qt.TextFormat.RichText)
        self.chesscom_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        chesscom_row.addWidget(self.chesscom_label, 1)
        exp_layout.addLayout(chesscom_row)

        footer = QLabel("Built with passion by Kero.")
        footer.setObjectName("DevFooter")
        exp_layout.addWidget(footer)
        root.addWidget(self.expanded_widget)

        # Collapsed icon strip (remains accessible via icons + tooltips when sidebar collapses)
        self.collapsed_widget = QWidget()
        col_layout = QVBoxLayout(self.collapsed_widget)
        col_layout.setContentsMargins(0, 2, 0, 2)
        col_layout.setSpacing(4)

        self.collapsed_discord_btn = QToolButton()
        self.collapsed_discord_btn.setIcon(_svg_icon(_DISCORD_SVG, 16))
        self.collapsed_discord_btn.setToolTip(f"Copy Discord username: {DISCORD_USERNAME}")
        self.collapsed_discord_btn.clicked.connect(self._copy_discord)
        col_layout.addWidget(self.collapsed_discord_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        self.collapsed_lichess_buttons: list[QToolButton] = []
        for name, url in LICHESS_ACCOUNTS:
            btn = QToolButton()
            btn.setIcon(_svg_icon(_LICHESS_SVG, 16))
            btn.setToolTip(f"Open Lichess profile: {name} ({url})")
            btn.clicked.connect(lambda _checked=False, target=url: QDesktopServices.openUrl(QUrl(target)))
            col_layout.addWidget(btn, 0, Qt.AlignmentFlag.AlignHCenter)
            self.collapsed_lichess_buttons.append(btn)

        self.collapsed_chesscom_btn = QToolButton()
        c_name, c_url = CHESSCOM_ACCOUNTS[0]
        self.collapsed_chesscom_btn.setIcon(_svg_icon(_CHESSCOM_SVG, 16))
        self.collapsed_chesscom_btn.setToolTip(f"Open Chess.com profile: {c_name} ({c_url})")
        self.collapsed_chesscom_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(c_url)))
        col_layout.addWidget(self.collapsed_chesscom_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        self.collapsed_widget.hide()
        root.addWidget(self.collapsed_widget)

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = collapsed
        self.expanded_widget.setVisible(not collapsed)
        self.collapsed_widget.setVisible(collapsed)

    def _copy_discord(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(DISCORD_USERNAME)
        self.copy_discord_button.setText("Copied!")
        QTimer.singleShot(1400, self._reset_copy_button)

    def _reset_copy_button(self) -> None:
        self.copy_discord_button.setText("Copy")
