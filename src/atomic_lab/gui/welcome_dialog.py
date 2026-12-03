from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QByteArray, QEasingCurve, QPropertyAnimation, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.gui.theme import DARK_STYLESHEET
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import SettingsRepository

WELCOME_ACKNOWLEDGED_KEY = "welcome.acknowledged"

# Local profile settings. Persisted through SettingsRepository (the existing
# SQLite-backed key/value store) so no extra database or account is required.
DISPLAY_NAME_KEY = "profile.display_name"
PROFILE_SETUP_KEY = "profile.setup_completed"
LAUNCH_COUNT_KEY = "profile.launch_count"

_LOGO_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="44" height="44">
  <circle cx="32" cy="32" r="29" fill="#10131a" stroke="#3d83c5" stroke-width="2.5"/>
  <ellipse cx="32" cy="32" rx="22" ry="9" fill="none" stroke="#62d68a" stroke-width="1.8" transform="rotate(30 32 32)"/>
  <ellipse cx="32" cy="32" rx="22" ry="9" fill="none" stroke="#3d83c5" stroke-width="1.8" transform="rotate(-30 32 32)"/>
  <circle cx="32" cy="32" r="5" fill="#e6eaf0"/>
</svg>"""

_FALLBACK_DOCS: dict[str, str] = {
    "FAIR_PLAY.md": (
        "# Fair Play & Responsible Use\n\n"
        "Atomic Lab is a chess improvement lab. That's it. That's the whole thing. "
        "It exists so you can figure out why you blundered, poke at weird positions, "
        "learn Atomic Chess, and stop hanging pieces like it's a personality trait.\n\n"
        "It is a training tool. Treat it like a training tool. Not a sidekick, not a cheat button, "
        "not a little guy in your ear during a rated game.\n\n"
        "### What this thing is for\n\n"
        "- Post-game analysis. After. The word \"after\" is doing a lot of work there.\n"
        "- Personal training and practice.\n"
        "- Tactics. Strategy. The stuff that actually makes you good.\n"
        "- Exploring Atomic Chess positions.\n"
        "- Learning and building.\n\n"
        "### What this thing is not for\n\n"
        "Running it during a live game. Not a little. Not \"just to check one line.\" Not ever. "
        "No engine output mid-game, no recommendations fed to you while the clock ticks, no "
        "\"assistance\" where the rules say none. If a platform or tournament bans engine help, "
        "that ban covers this too. The engine doesn't care how noble your intentions were.\n\n"
        "If you're sitting there wondering \"is this cheating?\" — you already know. That feeling is the answer.\n\n"
        "### You're an adult (probably)\n\n"
        "How you use Atomic Lab is your business. But a feature existing is not permission. "
        "Those are two different things and the gap between them is where people get banned "
        "and start writing forum posts about how unfair it all is.\n\n"
        "This was built to lift the chess community up. Not to hand you a shortcut that makes every win taste like nothing.\n\n"
        "**Play fair. Learn honestly. Respect your opponent — they're a person, not a ladder rung.**"
    ),
    "DEVELOPER_NOTE.md": (
        "# A Little Note From the Dev ❤️\n\n"
        "Atomic Lab wasn't built to make money. Wasn't built to hand anyone a cheat code either.\n\n"
        "It started because I love chess. Specifically, because I fell down the Atomic Chess rabbit hole "
        "and couldn't climb back out, and I wanted a tool that actually understood the game instead of "
        "treating it like a weird little cousin.\n\n"
        "So I built one. Slowly. With a lot of \"why the hell isn't this working,\" a lot of late nights, "
        "a lot of rewriting the same feature three times because the first two versions were garbage. "
        "Every improvement in here came from curiosity and stubbornness in roughly equal measure.\n\n"
        "To everyone who downloaded it, tried it, broke it, reported the breakage, suggested something, "
        "contributed, or just quietly used it:\n\n"
        "**Thank you. Genuinely.**\n\n"
        "The feedback and bug reports and \"hey this one thing is kinda janky\" messages mean more than you'd think. "
        "They're the reason this project keeps getting better instead of rotting in a repo somewhere.\n\n"
        "I hope Atomic Lab makes you a sharper player. But honestly? I hope it just makes you enjoy the game more. "
        "That was the whole point.\n\n"
        "Play fair. Keep learning. Have fun with it.\n\n"
        "Appreciate you all,\n\n"
        "**--Kero**"
    ),
}


def load_project_doc(filename: str) -> str:
    """Load a root documentation file cleanly in both source and frozen builds."""
    candidates: list[Path] = []
    if hasattr(sys, "_MEIPASS"):
        candidates.append(Path(getattr(sys, "_MEIPASS")) / filename)
    candidates.append(Path(__file__).resolve().parents[3] / filename)
    candidates.append(Path.cwd() / filename)
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8")
        except OSError:
            continue
    return _FALLBACK_DOCS.get(filename, "")


class _DocumentDialog(QDialog):
    """Modal markdown viewer for Fair Play Policy and Developer Message."""

    def __init__(self, title: str, markdown_text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setStyleSheet(DARK_STYLESHEET)

        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            self.resize(min(640, max(420, avail.width() - 80)), min(520, max(360, avail.height() - 80)))
        else:
            self.resize(640, 520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        viewer = QTextBrowser()
        viewer.setOpenExternalLinks(True)
        viewer.setMarkdown(markdown_text)
        viewer.setStyleSheet(
            "QTextBrowser { background: #10131a; color: #e6eaf0; border: 1px solid #344054; "
            "border-radius: 8px; padding: 14px; font-size: 13px; }"
        )
        layout.addWidget(viewer, 1)

        close_row = QHBoxLayout()
        close_row.addStretch(1)
        close_button = QPushButton("Close")
        close_button.setMinimumWidth(110)
        close_button.clicked.connect(self.accept)
        close_row.addWidget(close_button)
        layout.addLayout(close_row)


class WelcomeDialog(QDialog):
    """Centered modal welcome and about dialog for Atomic Lab."""

    def __init__(
        self,
        *,
        about_mode: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.about_mode = about_mode
        self._fade_anim: QPropertyAnimation | None = None
        self.setObjectName("WelcomeDialog")
        self.setWindowTitle("About Atomic Lab" if about_mode else "Welcome to Atomic Lab")
        self.setModal(True)
        self.setStyleSheet(
            DARK_STYLESHEET
            + """
            QDialog#WelcomeDialog {
                background: #171a21;
                color: #e6eaf0;
            }
            QFrame#WelcomeCard {
                background: #10131a;
                border: 1px solid #344054;
                border-radius: 10px;
            }
            QFrame#WelcomeSection {
                background: #131823;
                border: 1px solid #2a3444;
                border-radius: 10px;
            }
            QLabel#WelcomeTitle {
                font-size: 24px;
                font-weight: 700;
                color: #e6eaf0;
            }
            QLabel#WelcomeSubtitle {
                font-size: 13px;
                font-weight: 600;
                color: #62d68a;
                letter-spacing: 0.4px;
            }
            QLabel#CardTitle {
                font-size: 12px;
                font-weight: 700;
                color: #62d68a;
                letter-spacing: 1.0px;
            }
            QPushButton#WelcomePrimary {
                background: #285a8c;
                border: 1px solid #3d83c5;
                border-radius: 6px;
                color: #ffffff;
                font-weight: 700;
                padding: 9px 22px;
            }
            QPushButton#WelcomePrimary:hover {
                background: #336ea8;
            }
            QPushButton#WelcomePrimary:disabled {
                background: #1c222e;
                border-color: #2b3545;
                color: #6f7c90;
            }
            """
        )

        self._apply_responsive_geometry()
        self._build_ui()

    def _apply_responsive_geometry(self) -> None:
        target_w, target_h = 760, 580
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            width = min(target_w, max(480, avail.width() - 48))
            height = min(target_h, max(400, avail.height() - 48))
            self.resize(width, height)
            self.move(
                avail.x() + (avail.width() - width) // 2,
                avail.y() + (avail.height() - height) // 2,
            )
        else:
            self.resize(target_w, target_h)
        self.setMinimumSize(480, 400)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 18, 20, 18)
        outer.setSpacing(14)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(4, 2, 4, 4)
        body.setSpacing(14)

        # Header
        header_row = QHBoxLayout()
        header_row.setSpacing(14)
        logo = QSvgWidget()
        logo.load(QByteArray(_LOGO_SVG))
        logo.setFixedSize(48, 48)
        header_row.addWidget(logo, 0, Qt.AlignmentFlag.AlignTop)

        header_text = QVBoxLayout()
        header_text.setSpacing(2)
        title = QLabel("Atomic Lab")
        title.setObjectName("WelcomeTitle")
        subtitle = QLabel("Your Atomic Chess Workshop")
        subtitle.setObjectName("WelcomeSubtitle")
        welcome_msg = QLabel("A place to analyze, experiment, learn, and improve.")
        welcome_msg.setWordWrap(True)
        welcome_msg.setObjectName("Muted")
        header_text.addWidget(title)
        header_text.addWidget(subtitle)
        header_text.addWidget(welcome_msg)
        header_row.addLayout(header_text, 1)
        body.addLayout(header_row)

        # Feature cards
        cards_row = QHBoxLayout()
        cards_row.setSpacing(12)
        for heading, desc in (
            ("ANALYZE", "Review games and understand mistakes."),
            ("TRAIN", "Practice and improve through personalized quizzes."),
            ("EXPLORE", "Discover Atomic Chess positions and tactics."),
        ):
            card = QFrame()
            card.setObjectName("WelcomeCard")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(14, 12, 14, 12)
            card_layout.setSpacing(6)
            h_label = QLabel(heading)
            h_label.setObjectName("CardTitle")
            d_label = QLabel(desc)
            d_label.setWordWrap(True)
            card_layout.addWidget(h_label)
            card_layout.addWidget(d_label)
            card_layout.addStretch(1)
            cards_row.addWidget(card, 1)
        body.addLayout(cards_row)

        # Developer Message section
        dev_box = QFrame()
        dev_box.setObjectName("WelcomeSection")
        dev_layout = QVBoxLayout(dev_box)
        dev_layout.setContentsMargins(14, 12, 14, 12)
        dev_layout.setSpacing(8)
        dev_header = QLabel("Developer Message")
        dev_header.setStyleSheet("font-weight: 700; color: #e6eaf0;")
        dev_quote = QLabel(
            "\"Built out of passion, curiosity, and a genuine love for Atomic Chess. "
            "Thank you for being part of this.\""
        )
        dev_quote.setWordWrap(True)
        dev_footer = QHBoxLayout()
        sig = QLabel("— Kero")
        sig.setStyleSheet("font-weight: 600; color: #97a3b5;")
        self.read_dev_note_button = QPushButton("Read Developer Message")
        self.read_dev_note_button.clicked.connect(self._open_developer_note)
        dev_footer.addWidget(sig)
        dev_footer.addStretch(1)
        dev_footer.addWidget(self.read_dev_note_button)
        dev_layout.addWidget(dev_header)
        dev_layout.addWidget(dev_quote)
        dev_layout.addLayout(dev_footer)
        body.addWidget(dev_box)

        # Fair Play section
        fp_box = QFrame()
        fp_box.setObjectName("WelcomeSection")
        fp_layout = QVBoxLayout(fp_box)
        fp_layout.setContentsMargins(14, 12, 14, 12)
        fp_layout.setSpacing(8)
        fp_header = QLabel("Fair Play & Responsible Use")
        fp_header.setStyleSheet("font-weight: 700; color: #e6eaf0;")
        fp_text = QLabel(
            "Atomic Lab is for training and post-game analysis. "
            "Never use engine assistance where competition rules prohibit it."
        )
        fp_text.setWordWrap(True)
        fp_footer = QHBoxLayout()
        fp_footer.addStretch(1)
        self.read_fair_play_button = QPushButton("Read FAIR_PLAY.md")
        self.read_fair_play_button.clicked.connect(self._open_fair_play)
        fp_footer.addWidget(self.read_fair_play_button)
        fp_layout.addWidget(fp_header)
        fp_layout.addWidget(fp_text)
        fp_layout.addLayout(fp_footer)
        body.addWidget(fp_box)
        body.addStretch(1)

        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        # User acknowledgement footer
        footer = QHBoxLayout()
        footer.setSpacing(12)
        self.ack_checkbox = QCheckBox("I understand and agree to use Atomic Lab responsibly.")
        self.enter_button = QPushButton("Close" if self.about_mode else "ENTER ATOMIC LAB")
        self.enter_button.setObjectName("WelcomePrimary")
        if self.about_mode:
            self.ack_checkbox.setChecked(True)
            self.ack_checkbox.setEnabled(False)
            self.enter_button.setEnabled(True)
        else:
            self.ack_checkbox.setChecked(False)
            self.enter_button.setEnabled(False)
            self.ack_checkbox.toggled.connect(self.enter_button.setEnabled)
        self.enter_button.clicked.connect(self.accept)

        footer.addWidget(self.ack_checkbox, 1)
        footer.addWidget(self.enter_button, 0)
        outer.addLayout(footer)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._fade_anim is None:
            self.setWindowOpacity(0.0)
            anim = QPropertyAnimation(self, b"windowOpacity", self)
            anim.setDuration(200)
            anim.setStartValue(0.0)
            anim.setEndValue(1.0)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._fade_anim = anim
            anim.start()

    def _open_developer_note(self) -> None:
        dialog = _DocumentDialog(
            "Developer Message — Atomic Lab",
            load_project_doc("DEVELOPER_NOTE.md"),
            self,
        )
        dialog.exec()

    def _open_fair_play(self) -> None:
        dialog = _DocumentDialog(
            "Fair Play Policy — FAIR_PLAY.md",
            load_project_doc("FAIR_PLAY.md"),
            self,
        )
        dialog.exec()


def is_welcome_acknowledged(database: Database) -> bool:
    return SettingsRepository(database).get(WELCOME_ACKNOWLEDGED_KEY, False) is True


def ensure_welcome_acknowledged(database: Database, parent: QWidget | None = None) -> bool:
    """Show the first-launch welcome dialog if unacknowledged; return True if app may enter."""
    repo = SettingsRepository(database)
    if repo.get(WELCOME_ACKNOWLEDGED_KEY, False) is True:
        return True
    dialog = WelcomeDialog(about_mode=False, parent=parent)
    if dialog.exec() == int(QDialog.DialogCode.Accepted) and dialog.ack_checkbox.isChecked():
        repo.set(WELCOME_ACKNOWLEDGED_KEY, True)
        return True
    return False


class NameSetupDialog(QDialog):
    """Polished first-run dialog that asks the user what to call them.

    Uses the same dark visual language as the Home dashboard. Purely local:
    it needs no internet connection and no account registration.
    """

    def __init__(self, parent: QWidget | None = None, *, initial_name: str = "") -> None:
        super().__init__(parent)
        self._fade_anim: QPropertyAnimation | None = None
        self.setObjectName("NameSetupDialog")
        self.setWindowTitle("Welcome to Atomic Lab")
        self.setModal(True)
        self.setStyleSheet(
            DARK_STYLESHEET
            + """
            QDialog#NameSetupDialog {
                background: #171a21;
                color: #e6eaf0;
            }
            QFrame#NameSetupCard {
                background: #10131a;
                border: 1px solid #344054;
                border-radius: 12px;
            }
            QLabel#NameSetupTitle {
                font-size: 22px;
                font-weight: 750;
                color: #f3f4fa;
            }
            QLabel#NameSetupSubtitle {
                font-size: 13px;
                font-weight: 600;
                color: #39c5bb;
                letter-spacing: 0.4px;
            }
            QLabel#NameSetupBody {
                font-size: 12px;
                color: #a3abc0;
            }
            QLabel#NameSetupError {
                font-size: 12px;
                color: #ff6b6b;
            }
            QLineEdit#NameSetupInput {
                background: #0d101a;
                border: 1px solid #3d83c5;
                border-radius: 8px;
                padding: 10px 12px;
                color: #f3f4fa;
                font-size: 14px;
                min-height: 22px;
            }
            QLineEdit#NameSetupInput:focus {
                border: 1px solid #39c5bb;
            }
            QPushButton#WelcomePrimary {
                background: #285a8c;
                border: 1px solid #3d83c5;
                border-radius: 8px;
                color: #ffffff;
                font-weight: 700;
                padding: 10px 26px;
            }
            QPushButton#WelcomePrimary:hover {
                background: #336ea8;
            }
            """
        )
        self._apply_responsive_geometry()
        self._build_ui(initial_name)

    def _apply_responsive_geometry(self) -> None:
        target_w, target_h = 520, 360
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            width = min(target_w, max(420, avail.width() - 48))
            height = min(target_h, max(320, avail.height() - 48))
            self.resize(width, height)
            self.move(
                avail.x() + (avail.width() - width) // 2,
                avail.y() + (avail.height() - height) // 2,
            )
        else:
            self.resize(target_w, target_h)
        self.setMinimumSize(420, 320)

    def _build_ui(self, initial_name: str) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 20, 22, 20)
        outer.setSpacing(14)

        card = QFrame()
        card.setObjectName("NameSetupCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(22, 20, 22, 20)
        card_layout.setSpacing(12)

        header_row = QHBoxLayout()
        header_row.setSpacing(14)
        logo = QSvgWidget()
        logo.load(QByteArray(_LOGO_SVG))
        logo.setFixedSize(46, 46)
        header_row.addWidget(logo, 0, Qt.AlignmentFlag.AlignTop)

        header_text = QVBoxLayout()
        header_text.setSpacing(2)
        title = QLabel("Welcome to Atomic Lab")
        title.setObjectName("NameSetupTitle")
        subtitle = QLabel("What should we call you?")
        subtitle.setObjectName("NameSetupSubtitle")
        header_text.addWidget(title)
        header_text.addWidget(subtitle)
        header_row.addLayout(header_text, 1)
        card_layout.addLayout(header_row)

        body = QLabel(
            "This name is only used for your welcome message and is stored on this computer. "
            "No account or internet connection is required."
        )
        body.setObjectName("NameSetupBody")
        body.setWordWrap(True)
        card_layout.addWidget(body)

        self.name_input = QLineEdit()
        self.name_input.setObjectName("NameSetupInput")
        self.name_input.setMaxLength(48)
        self.name_input.setPlaceholderText("e.g. Kero")
        self.name_input.setText(initial_name)
        card_layout.addWidget(self.name_input)

        self.error_label = QLabel("")
        self.error_label.setObjectName("NameSetupError")
        self.error_label.setWordWrap(True)
        card_layout.addWidget(self.error_label)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.continue_button = QPushButton("Continue")
        self.continue_button.setObjectName("WelcomePrimary")
        self.continue_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.continue_button.clicked.connect(self._on_continue)
        button_row.addWidget(self.continue_button)
        card_layout.addLayout(button_row)

        outer.addWidget(card, 1)

        self.name_input.returnPressed.connect(self._on_continue)
        self.name_input.textChanged.connect(lambda _text: self.error_label.setText(""))
        self.name_input.setFocus()

    def display_name(self) -> str:
        """Return the trimmed display name (may be empty if the user typed none)."""
        return self.name_input.text().strip()

    def _on_continue(self) -> None:
        if not self.display_name():
            self.error_label.setText("Please enter a name so we know what to call you.")
            self.name_input.setFocus()
            return
        self.accept()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        if self._fade_anim is None:
            self.setWindowOpacity(0.0)
            anim = QPropertyAnimation(self, b"windowOpacity", self)
            anim.setDuration(180)
            anim.setStartValue(0.0)
            anim.setEndValue(1.0)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._fade_anim = anim
            anim.start()


def get_display_name(database: Database) -> str:
    """Return the locally saved display name, or an empty string if unset/corrupt."""
    try:
        value = SettingsRepository(database).get(DISPLAY_NAME_KEY, "")
    except Exception:
        return ""
    return str(value or "").strip()


def is_profile_set_up(database: Database) -> bool:
    """True when setup finished *and* a non-empty name is stored."""
    try:
        completed = SettingsRepository(database).get(PROFILE_SETUP_KEY, False) is True
    except Exception:
        return False
    return completed and bool(get_display_name(database))


def save_display_name(database: Database, name: str) -> str:
    """Validate and persist a display name, marking profile setup complete."""
    clean = str(name).strip()
    if not clean:
        raise ValueError("Display name must not be empty.")
    repo = SettingsRepository(database)
    repo.set(DISPLAY_NAME_KEY, clean)
    repo.set(PROFILE_SETUP_KEY, True)
    return clean


def register_launch(database: Database) -> bool:
    """Record an application launch.

    Returns ``True`` only for the first ever launch so the greeting can be based
    on launch history rather than page navigation. Safe against missing/corrupt
    values (falls back to treating the launch as the first one).
    """
    repo = SettingsRepository(database)
    try:
        launches = repo.get_int(LAUNCH_COUNT_KEY, 0)
    except Exception:
        launches = 0
    first_launch = launches <= 0
    try:
        repo.set(LAUNCH_COUNT_KEY, launches + 1)
    except Exception:
        pass
    return first_launch


def ensure_profile_setup(database: Database, parent: QWidget | None = None) -> str | None:
    """Show the first-run name dialog when needed.

    Returns the saved display name, or ``None`` if the user dismissed the dialog
    without providing one. Existing users who already have a name are never asked.
    """
    if is_profile_set_up(database):
        return get_display_name(database)
    dialog = NameSetupDialog(parent=parent, initial_name=get_display_name(database))
    if dialog.exec() == int(QDialog.DialogCode.Accepted):
        try:
            return save_display_name(database, dialog.display_name())
        except ValueError:
            return None
    return None
