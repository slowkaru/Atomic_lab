from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from atomic_lab.ai.credentials import CredentialStore
from atomic_lab.gui.layout_parts import page_root
from atomic_lab.gui.wheel_safe import WheelSafeComboBox, WheelSafeDoubleSpinBox, WheelSafeSpinBox
from atomic_lab.gui.themes import (
    APP_PALETTES,
    BOARD_PRESETS,
    AppearanceSettings,
    BoardTheme,
    is_valid_color,
    load_appearance,
    save_appearance,
)
from atomic_lab.gui.workers import run_async
from atomic_lab.storage.database import Database
from atomic_lab.storage.repositories import MoveRepository, SettingsRepository


class SettingsPage(QWidget):
    settings_saved = Signal()
    profile_saved = Signal(str)
    performance_overlay_changed = Signal(bool)

    def __init__(
        self,
        database: Database,
        credentials: CredentialStore,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.database = database
        self.credentials = credentials
        self.repository = SettingsRepository(database)
        self._workers = []
        self._loading_appearance = False
        self._board_theme_template = BoardTheme()
        self._build_ui()
        self._load()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        container = QWidget()
        root = page_root(container)
        title = QLabel("Settings")
        title.setObjectName("Title")
        root.addWidget(title)

        profile_title = QLabel("Profile")
        profile_title.setObjectName("SectionTitle")
        root.addWidget(profile_title)
        profile_description = QLabel("Choose the name shown on your Home dashboard.")
        profile_description.setObjectName("Muted")
        profile_description.setWordWrap(True)
        root.addWidget(profile_description)
        profile_row = QHBoxLayout()
        self.display_name = QLineEdit()
        self.display_name.setMaxLength(48)
        self.display_name.setPlaceholderText("Display name")
        self.save_profile_button = QPushButton("Save Changes")
        profile_row.addWidget(self.display_name, 1)
        profile_row.addWidget(self.save_profile_button)
        root.addLayout(profile_row)
        self.profile_status = QLabel("")
        self.profile_status.setObjectName("Muted")
        root.addWidget(self.profile_status)

        ai_title = QLabel("AI coach")
        ai_title.setObjectName("SectionTitle")
        root.addWidget(ai_title)

        ai_warning_row = QHBoxLayout()
        ai_warning_icon = QLabel()
        ai_warning_icon.setPixmap(
            self.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning).pixmap(20, 20)
        )
        ai_warning_row.addWidget(ai_warning_icon, 0, Qt.AlignmentFlag.AlignTop)
        ai_warning = QLabel(
            "Experimental Feature\n\n"
            "LLM AI integration is currently untested and may not work as intended. It could "
            "produce unexpected results or cause application instability, including crashes.\n\n"
            "This feature is experimental and is still being developed."
        )
        ai_warning.setObjectName("Warning")
        ai_warning.setWordWrap(True)
        ai_warning.setStyleSheet(
            "background-color: rgba(237, 155, 75, 0.15);"
            "color: #ed9b4b;"
            "border: 1px solid #ed9b4b;"
            "border-radius: 6px;"
            "padding: 8px;"
        )
        ai_warning_row.addWidget(ai_warning, 1)
        root.addLayout(ai_warning_row)

        form = QFormLayout()
        self.provider = WheelSafeComboBox()
        self.provider.addItems(["ollama", "openai", "gemini"])
        self.model = QLineEdit()
        self.endpoint = QLineEdit()
        self.endpoint.setPlaceholderText("Leave blank for the provider default")
        self.temperature = WheelSafeDoubleSpinBox()
        self.temperature.setRange(0.0, 2.0)
        self.temperature.setSingleStep(0.1)
        self.timeout = WheelSafeDoubleSpinBox()
        self.timeout.setRange(1.0, 300.0)
        self.timeout.setSuffix(" s")
        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key.setPlaceholderText("Stored in Windows Credential Manager; never displayed")
        for label, widget in (
            ("Provider", self.provider),
            ("Model", self.model),
            ("Endpoint", self.endpoint),
            ("Temperature", self.temperature),
            ("Timeout", self.timeout),
            ("API key", self.api_key),
        ):
            form.addRow(label, widget)
        root.addLayout(form)

        ai_buttons = QHBoxLayout()
        self.save_button = QPushButton("Save settings")
        self.delete_key_button = QPushButton("Delete saved API key")
        self.test_button = QPushButton("Test provider")
        ai_buttons.addWidget(self.save_button)
        ai_buttons.addWidget(self.delete_key_button)
        ai_buttons.addWidget(self.test_button)
        root.addLayout(ai_buttons)
        self.status = QLabel("API keys are stored only in Windows Credential Manager.")
        self.status.setObjectName("Muted")
        root.addWidget(self.status)

        appearance_title = QLabel("Appearance")
        appearance_title.setObjectName("SectionTitle")
        root.addWidget(appearance_title)
        appearance_form = QFormLayout()
        self.app_theme = WheelSafeComboBox()
        for key, label in (
            ("dark", "Dark"),
            ("light", "Light"),
            ("midnight", "Midnight"),
            ("contrast", "High contrast"),
        ):
            self.app_theme.addItem(label, key)
        self.board_preset = WheelSafeComboBox()
        for key, label in (
            ("lichess_brown", "Lichess Brown"),
            ("lichess_blue", "Lichess Blue"),
            ("green", "Green"),
            ("walnut", "Walnut"),
            ("slate", "Slate"),
            ("custom", "Custom"),
        ):
            self.board_preset.addItem(label, key)
        appearance_form.addRow("App theme", self.app_theme)
        appearance_form.addRow("Board preset", self.board_preset)
        self.piece_set = WheelSafeComboBox()
        self.piece_set.addItem("Cburnett (Lichess)", "cburnett")
        self.piece_set.addItem("Unicode", "unicode")
        appearance_form.addRow("Piece set", self.piece_set)
        for label, attribute in (
            ("Light squares", "light_square"),
            ("Dark squares", "dark_square"),
            ("Last move", "last_move_square"),
            ("Selected square", "selected_square"),
            ("Coordinates", "coordinate"),
            ("Accent", "accent"),
        ):
            self._add_color_row(appearance_form, label, attribute)
        self.show_coordinates = QCheckBox("Show board coordinates")
        self.show_legal_moves = QCheckBox("Show legal move hints")
        appearance_form.addRow(self.show_coordinates)
        appearance_form.addRow(self.show_legal_moves)
        self.performance_overlay = QCheckBox("Developer Performance Overlay")
        self.performance_overlay.setToolTip(
            "Show an FPS / CPU / GPU readout in the corner. Disabled by default."
        )
        appearance_form.addRow(self.performance_overlay)
        root.addLayout(appearance_form)

        engine_title = QLabel("Engine defaults")
        engine_title.setObjectName("SectionTitle")
        root.addWidget(engine_title)
        engine_form = QFormLayout()
        self.depth = WheelSafeSpinBox()
        self.depth.setRange(1, 99)
        self.movetime = WheelSafeSpinBox()
        self.movetime.setRange(1, 600_000)
        self.movetime.setSuffix(" ms")
        self.threads = WheelSafeSpinBox()
        self.threads.setRange(1, 64)
        self.hash_mb = WheelSafeSpinBox()
        self.hash_mb.setRange(1, 4096)
        self.hash_mb.setSuffix(" MB")
        self.multipv = WheelSafeSpinBox()
        self.multipv.setRange(1, 10)
        for label, widget in (
            ("Depth", self.depth),
            ("Move time", self.movetime),
            ("Threads", self.threads),
            ("Hash", self.hash_mb),
            ("MultiPV", self.multipv),
        ):
            engine_form.addRow(label, widget)
        root.addLayout(engine_form)

        accounts_title = QLabel("Player accounts (Mistake Database)")
        accounts_title.setObjectName("SectionTitle")
        root.addWidget(accounts_title)
        accounts_form = QFormLayout()
        self.lichess_username = QLineEdit()
        self.lichess_username.setPlaceholderText("Your Lichess username")
        self.chesscom_username = QLineEdit()
        self.chesscom_username.setPlaceholderText("Your Chess.com username")
        accounts_form.addRow("Lichess username", self.lichess_username)
        accounts_form.addRow("Chess.com username", self.chesscom_username)
        root.addLayout(accounts_form)

        database_title = QLabel("Storage")
        database_title.setObjectName("SectionTitle")
        root.addWidget(database_title)
        root.addWidget(QLabel(f"Database: {Path(self.database.path).resolve()}"))
        root.addStretch(1)
        scroll.setWidget(container)
        outer.addWidget(scroll)

        self.provider.currentTextChanged.connect(self._provider_changed)
        self.board_preset.currentIndexChanged.connect(self._board_preset_changed)
        for attribute in (
            "light_square",
            "dark_square",
            "last_move_square",
            "selected_square",
            "coordinate",
        ):
            getattr(self, attribute).textChanged.connect(self._color_edited)
        self.save_button.clicked.connect(self._save)
        self.performance_overlay.toggled.connect(self._performance_overlay_toggled)
        self.save_profile_button.clicked.connect(self._save_profile)
        self.delete_key_button.clicked.connect(self._delete_key)
        self.test_button.clicked.connect(self._test_provider)

    def _add_color_row(self, form: QFormLayout, label: str, attribute: str) -> None:
        editor = QLineEdit()
        editor.setMaxLength(7)
        setattr(self, attribute, editor)
        button = QPushButton("Choose…")
        button.clicked.connect(lambda _checked=False, target=editor: self._choose_color(target))
        container = QWidget()
        row = QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(editor, 1)
        row.addWidget(button)
        form.addRow(label, container)

    def _choose_color(self, editor: QLineEdit) -> None:
        initial = QColor(editor.text())
        if not initial.isValid():
            initial = QColor("#ffffff")
        color = QColorDialog.getColor(initial, self, "Choose color")
        if color.isValid():
            editor.setText(color.name())

    def _board_preset_changed(self) -> None:
        if self._loading_appearance:
            return
        preset = self.board_preset.currentData()
        if preset not in BOARD_PRESETS:
            return
        theme = BOARD_PRESETS[preset]
        self._board_theme_template = theme
        self._loading_appearance = True
        self.light_square.setText(theme.light_square)
        self.dark_square.setText(theme.dark_square)
        self.last_move_square.setText(theme.last_move_square)
        self.selected_square.setText(theme.selected_square)
        self.coordinate.setText(theme.coordinate)
        self._loading_appearance = False

    def _color_edited(self) -> None:
        if self._loading_appearance:
            return
        custom_index = self.board_preset.findData("custom")
        if custom_index >= 0:
            self.board_preset.setCurrentIndex(custom_index)

    def _load(self) -> None:
        self.reload_profile()
        self.provider.setCurrentText(str(self.repository.get("ai.provider", "ollama")))
        self.model.setText(str(self.repository.get("ai.model", "")))
        self.endpoint.setText(str(self.repository.get("ai.endpoint", "")))
        self.temperature.setValue(float(self.repository.get("ai.temperature", 0.2)))
        self.timeout.setValue(float(self.repository.get("ai.timeout_seconds", 30.0)))
        self.depth.setValue(int(self.repository.get("engine.depth", 12)))
        self.movetime.setValue(int(self.repository.get("engine.movetime_ms", 1500)))
        self.threads.setValue(int(self.repository.get("engine.threads", 1)))
        self.hash_mb.setValue(int(self.repository.get("engine.hash_mb", 16)))
        self.multipv.setValue(int(self.repository.get("engine.multipv", 3)))
        lichess_user, chesscom_user = self.repository.main_accounts()
        self.lichess_username.setText(lichess_user)
        self.chesscom_username.setText(chesscom_user)
        self._provider_changed()
        self._load_appearance()
        self.performance_overlay.setChecked(
            self.repository.get("dev.performance_overlay", False) is True
        )

    def reload_profile(self) -> None:
        self.display_name.setText(str(self.repository.get("profile.display_name", "") or ""))

    def _save_profile(self) -> None:
        name = self.display_name.text().strip()
        if not name:
            self.profile_status.setText("Display name must not be empty.")
            self.profile_status.setStyleSheet("color: #ff6b6b;")
            self.display_name.setFocus()
            return
        # Only the profile keys are touched here, so saved statistics, game
        # history and training progress are never affected.
        self.repository.set("profile.display_name", name)
        self.repository.set("profile.setup_completed", True)
        self.profile_status.setText("Display name saved.")
        self.profile_status.setStyleSheet("color: #62d68a;")
        self.profile_saved.emit(name)

    def reload_accounts(self) -> None:
        lichess_user, chesscom_user = self.repository.main_accounts()
        self.lichess_username.setText(lichess_user)
        self.chesscom_username.setText(chesscom_user)

    def _load_appearance(self) -> None:
        appearance = load_appearance(self.repository)
        self._loading_appearance = True
        self.app_theme.setCurrentIndex(self.app_theme.findData(appearance.app_theme))
        self.board_preset.setCurrentIndex(self.board_preset.findData(appearance.board_preset))
        self.piece_set.setCurrentIndex(self.piece_set.findData(appearance.piece_set))
        self._board_theme_template = appearance.board_theme
        self.light_square.setText(appearance.board_theme.light_square)
        self.dark_square.setText(appearance.board_theme.dark_square)
        self.last_move_square.setText(appearance.board_theme.last_move_square)
        self.selected_square.setText(appearance.board_theme.selected_square)
        self.coordinate.setText(appearance.board_theme.coordinate)
        self.accent.setText(appearance.accent)
        self.show_coordinates.setChecked(appearance.show_coordinates)
        self.show_legal_moves.setChecked(appearance.show_legal_moves)
        self._loading_appearance = False

    def _appearance_from_controls(self) -> AppearanceSettings:
        preset = self.board_preset.currentData() or "lichess_brown"
        if preset in BOARD_PRESETS:
            board_theme = BOARD_PRESETS[preset]
        else:
            colors = {
                "light_square": self.light_square.text().strip(),
                "dark_square": self.dark_square.text().strip(),
                "last_move_square": self.last_move_square.text().strip(),
                "selected_square": self.selected_square.text().strip(),
                "coordinate": self.coordinate.text().strip(),
            }
            invalid = [name for name, value in colors.items() if not is_valid_color(value)]
            if invalid:
                raise ValueError(f"Invalid color for {invalid[0].replace('_', ' ')}; use #RRGGBB.")
            board_theme = BoardTheme(
                **colors,
                legal_move=self._board_theme_template.legal_move,
                best_move=self._board_theme_template.best_move,
                background=self._board_theme_template.background,
            )
        accent = self.accent.text().strip()
        if not is_valid_color(accent):
            raise ValueError("Invalid accent color; use #RRGGBB.")
        return AppearanceSettings(
            app_theme=self.app_theme.currentData() or "dark",
            board_preset=preset,
            board_theme=board_theme,
            accent=accent,
            show_coordinates=self.show_coordinates.isChecked(),
            show_legal_moves=self.show_legal_moves.isChecked(),
            piece_set=self.piece_set.currentData() or "cburnett",
        )

    def _provider_changed(self) -> None:
        is_ollama = self.provider.currentText() == "ollama"
        self.api_key.setEnabled(not is_ollama)
        self.delete_key_button.setEnabled(not is_ollama)

    def _performance_overlay_toggled(self, enabled: bool) -> None:
        """Store the developer overlay choice and apply it without a restart."""
        self.repository.set("dev.performance_overlay", bool(enabled))
        self.performance_overlay_changed.emit(bool(enabled))

    def _save(self) -> None:
        try:
            appearance = self._appearance_from_controls()
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        save_appearance(self.repository, appearance)
        self.repository.set("dev.performance_overlay", self.performance_overlay.isChecked())
        provider = self.provider.currentText()
        self.repository.set("ai.provider", provider)
        self.repository.set("ai.model", self.model.text().strip())
        self.repository.set("ai.endpoint", self.endpoint.text().strip())
        self.repository.set("ai.temperature", self.temperature.value())
        self.repository.set("ai.timeout_seconds", self.timeout.value())
        self.repository.set("engine.depth", self.depth.value())
        self.repository.set("engine.movetime_ms", self.movetime.value())
        self.repository.set("engine.threads", self.threads.value())
        self.repository.set("engine.hash_mb", self.hash_mb.value())
        self.repository.set("engine.multipv", self.multipv.value())
        lichess_user = self.lichess_username.text().strip()
        chesscom_user = self.chesscom_username.text().strip()
        self.repository.set("player.lichess_username", lichess_user)
        self.repository.set("player.chesscom_username", chesscom_user)
        MoveRepository(self.database).reclassify_player_accounts(lichess_user, chesscom_user)
        if provider != "ollama" and self.api_key.text().strip():
            self.credentials.set(provider, self.api_key.text())
            self.api_key.clear()
        self.status.setText("Settings saved.")
        self.settings_saved.emit()

    def _delete_key(self) -> None:
        provider = self.provider.currentText()
        if provider == "ollama":
            return
        self.credentials.delete(provider)
        self.api_key.clear()
        self.status.setText(f"Deleted the saved {provider} API key.")

    def _test_provider(self) -> None:
        from atomic_lab.ai.config import AISettings
        from atomic_lab.ai.providers import AIProviderError, build_client

        provider = self.provider.currentText()
        if not self.model.text().strip():
            self.status.setText("Enter a model name before testing.")
            return
        settings = AISettings(
            provider=provider,
            model=self.model.text().strip(),
            endpoint=self.endpoint.text().strip(),
            temperature=self.temperature.value(),
            timeout_seconds=self.timeout.value(),
        )

        def test() -> str:
            try:
                return build_client(settings, self.credentials).complete(
                    "Reply with exactly: OK", "Atomic Chess provider connection test."
                )
            except AIProviderError as exc:
                raise RuntimeError(str(exc)) from None

        self.status.setText("Testing provider…")
        self.test_button.setEnabled(False)

        def done(response: str) -> None:
            self.test_button.setEnabled(True)
            self.status.setText(f"Provider responded: {response[:120]}")

        def failed(message: str) -> None:
            self.test_button.setEnabled(True)
            self.status.setText(f"Provider test failed: {message}")

        self._workers.append(run_async(test, done, failed))
