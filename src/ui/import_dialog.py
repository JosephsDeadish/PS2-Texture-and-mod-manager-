"""Import and Edit Mod Metadata dialogs for PS2 Mod Manager."""

import logging
from pathlib import Path
from urllib.parse import urlparse

from PyQt6.QtCore import QObject, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from src.core.config_manager import save_config, ui_state_bucket
from src.models.mod import ModInfo, ModType

logger = logging.getLogger(__name__)


_REPLACEMENT_HINT_TEXT = (
    "⚠  This pack uses a folder named 'replacement'.\n"
    "Enter the Game ID (e.g. SLUS-21228) so PS2 Mod Manager can\n"
    "automatically place files in the correct PCSX2 location:\n"
    "  textures/<SERIAL>/replacements/"
)


def _import_validation_problem(
    mod_type: ModType, source: str, game_id: str, source_url: str,
) -> tuple[str, str] | None:
    if not source:
        return "No Source", "Please select a source folder or file."
    try:
        exists = Path(source).exists()
    except OSError as exc:
        logger.warning("Could not inspect import source %s: %s", source, exc)
        return "Source Unavailable", "The selected source cannot be inspected. Please choose it again."
    if not exists:
        return (
            "Missing Source",
            "The selected source folder or file no longer exists.\nPlease choose it again.",
        )
    if mod_type == ModType.TEXTURE_PACK:
        from src.core.game_registry import is_valid_serial
        if not is_valid_serial(game_id):
            return (
                "Game ID Required",
                "Texture packs need a valid PS2 serial so PCSX2 can place the files correctly.",
            )
    if source_url:
        try:
            parsed = urlparse(source_url)
            valid_url = parsed.scheme in ("http", "https") and bool(parsed.netloc)
        except ValueError:
            valid_url = False
        if not valid_url:
            return (
                "Invalid Source URL",
                "Please enter a valid http(s) source page URL, or leave the field blank.",
            )
    return None


# ---------------------------------------------------------------------------
# Import Mod Dialog
# ---------------------------------------------------------------------------

class _GameTitleResult(QObject):
    finished = pyqtSignal(str, str)


class ImportModDialog(QDialog):
    """
    Shown before importing a mod.  Lets the user choose a source
    (folder or archive file) and optionally fill in metadata.
    """

    def __init__(self, mod_type: ModType, parent=None):
        super().__init__(parent)
        self.mod_type = mod_type
        self.setWindowTitle(f"Import {_type_label(mod_type)}")
        self.setMinimumSize(560, 480)

        # Results filled on accept
        self.source_path: str = ""
        self.meta: dict = {}

        self._build()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(10)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setSpacing(14)
        layout.setContentsMargins(0, 0, 0, 0)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        # ---- Header ----
        header = QLabel(f"{_type_icon(self.mod_type)}  Import {_type_label(self.mod_type)}")
        header.setStyleSheet("font-size: 18px; font-weight: bold; color: #ffffff;")
        layout.addWidget(header)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(sep)

        # ---- Source ----
        src_group_lbl = QLabel("Source")
        src_group_lbl.setStyleSheet("font-weight: bold; color: #b0b0d0;")
        layout.addWidget(src_group_lbl)

        src_row = QHBoxLayout()
        self._src_edit = QLineEdit()
        self._src_edit.setPlaceholderText("No source selected")
        self._src_edit.setReadOnly(True)
        src_row.addWidget(self._src_edit, 1)

        if _supports_folder(self.mod_type):
            folder_btn = QPushButton("📁 Folder")
            folder_btn.clicked.connect(self._choose_folder)
            src_row.addWidget(folder_btn)

        archive_btn = QPushButton("📦 Archive")
        archive_btn.setToolTip("Choose a ZIP, 7z, RAR, or supported split archive part")
        archive_btn.clicked.connect(self._choose_archive)
        src_row.addWidget(archive_btn)

        if not _supports_folder(self.mod_type):
            file_btn = QPushButton("📄 File")
            file_btn.clicked.connect(self._choose_file)
            src_row.addWidget(file_btn)

        layout.addLayout(src_row)

        # ---- Metadata ----
        meta_lbl = QLabel("Metadata  (optional)")
        meta_lbl.setStyleSheet("font-weight: bold; color: #b0b0d0; margin-top: 8px;")
        layout.addWidget(meta_lbl)

        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("Inferred from folder/file name if blank")
        form.addRow("Name:", self._name_edit)

        self._author_edit = QLineEdit()
        self._author_edit.setPlaceholderText("Creator / uploader name")
        form.addRow("Author:", self._author_edit)

        self._version_edit = QLineEdit()
        self._version_edit.setPlaceholderText("e.g. 1.0.0")
        form.addRow("Version:", self._version_edit)

        self._gameid_edit = QLineEdit()
        if self.mod_type == ModType.TEXTURE_PACK:
            self._gameid_edit.setPlaceholderText(
                "e.g. SLUS-20062  ← required for PCSX2 to find textures"
            )
            game_id_label = "Game ID *:"
        else:
            self._gameid_edit.setPlaceholderText("e.g. SLUS-20062  (fetches cover art)")
            game_id_label = "Game ID:"
        form.addRow(game_id_label, self._gameid_edit)

        # Hint shown when a "replacement" folder pattern is detected
        self._replacement_hint = QLabel(_REPLACEMENT_HINT_TEXT)
        self._replacement_hint.setStyleSheet(
            "background: #1a1000; color: #e0a040; border: 1px solid #604010;"
            "border-radius: 4px; padding: 6px 8px; font-size: 11px;"
        )
        self._replacement_hint.setWordWrap(True)
        self._replacement_hint.hide()
        form.addRow("", self._replacement_hint)

        # Hint shown when a multi-part archive is detected
        self._multipart_hint = QLabel("")
        self._multipart_hint.setStyleSheet(
            "background: #001020; color: #60c0e0; border: 1px solid #204060;"
            "border-radius: 4px; padding: 6px 8px; font-size: 11px;"
        )
        self._multipart_hint.setWordWrap(True)
        self._multipart_hint.hide()
        form.addRow("", self._multipart_hint)

        self._desc_edit = QTextEdit()
        self._desc_edit.setPlaceholderText("Short description…")
        self._desc_edit.setMaximumHeight(80)
        form.addRow("Description:", self._desc_edit)

        self._url_edit = QLineEdit()
        self._url_edit.setPlaceholderText("https://…")
        form.addRow("Source URL:", self._url_edit)

        layout.addLayout(form)

        # ---- Notes ----
        if self.mod_type == ModType.TEXTURE_PACK:
            note = QLabel(
                "ℹ  Texture packs need a Game ID so PCSX2 can find them.\n"
                "The app will place textures in textures/<SERIAL>/replacements/\n"
                "automatically.  Check the Patreon/forum post for the serial\n"
                "(e.g. SLUS-21228).  If you enter a Game ID, cover art is\n"
                "also downloaded from GameTDB automatically."
            )
        else:
            note = QLabel(
                "ℹ  If you enter a Game ID, PS2 Mod Manager will automatically\n"
                "download the cover art from GameTDB as the thumbnail."
            )
        if self.mod_type in (ModType.TEXTURE_PACK, ModType.COVER_ART, ModType.PNACH, ModType.CHEAT):
            note.setStyleSheet("color: #6070a0; font-size: 11px;")
            layout.addWidget(note)

        layout.addStretch()

        self._readiness_lbl = QLabel()
        self._readiness_lbl.setWordWrap(True)
        self._readiness_lbl.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self._readiness_lbl)

        # ---- Buttons ----
        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._import_btn = btns.button(QDialogButtonBox.StandardButton.Ok)
        self._import_btn.setText("Import →")
        self._import_btn.setObjectName("primary_btn")
        btns.accepted.connect(self._accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)
        for field in (self._src_edit, self._gameid_edit, self._url_edit):
            field.textChanged.connect(self._update_import_state)
        self._update_import_state()

    def _update_import_state(self, *_args):
        problem = _import_validation_problem(
            self.mod_type, self._src_edit.text().strip(),
            self._gameid_edit.text().strip(), self._url_edit.text().strip(),
        )
        self._import_btn.setEnabled(problem is None)
        self._readiness_lbl.setText(
            problem[1] if problem else "✅ Ready to import. Your original source files will be kept."
        )
        self._readiness_lbl.setStyleSheet(
            f"color: {'#e0a040' if problem else '#60c090'}; font-size: 12px;"
        )

    # ------------------------------------------------------------------
    # Source pickers
    # ------------------------------------------------------------------

    def _dialog_config(self):
        parent = self.parent()
        return getattr(parent, "config", None)

    def _last_paths_bucket(self) -> dict:
        config = self._dialog_config()
        if config is None:
            return {}
        return ui_state_bucket(config, "last_paths")

    def _remember_last_path(self, key: str, path: str) -> None:
        config = self._dialog_config()
        if config is None:
            return
        ui_state_bucket(config, "last_paths")[key] = path
        try:
            save_config(config)
        except Exception as exc:
            logger.warning("Could not save import dialog state after %s: %s", key, exc)

    def _choose_folder(self):
        last_paths = self._last_paths_bucket()
        d = QFileDialog.getExistingDirectory(
            self,
            f"Select {_type_label(self.mod_type)} Folder",
            last_paths.get("import_folder", ""),
        )
        if d:
            self._multipart_hint.hide()
            self._src_edit.setText(d)
            self._remember_last_path("import_folder", d)
            # Auto-fill name from folder
            if not self._name_edit.text():
                self._name_edit.setText(Path(d).name)
            # Auto-detect game serial
            self._auto_detect_game_id(d)
            # Detect "replacement" folder pattern for texture packs
            if self.mod_type == ModType.TEXTURE_PACK:
                self._check_replacement_pattern(d)

    def _choose_archive(self):
        last_paths = self._last_paths_bucket()
        path, _ = QFileDialog.getOpenFileName(
            self,
            f"Select {_type_label(self.mod_type)} Archive",
            last_paths.get("import_archive", ""),
            "Archives (*.zip *.7z *.rar *.z01 *.001);;ZIP Files (*.zip);;7z Files (*.7z);;RAR Files (*.rar);;All Files (*)",
        )
        if path:
            self._src_edit.setText(path)
            self._remember_last_path("import_archive", str(Path(path).parent))
            if not self._name_edit.text():
                # Strip extension for default name; handle .7z.001 → stem up to first .7z
                stem = Path(path).stem
                if stem.lower().endswith(".7z"):
                    stem = Path(stem).stem  # strip the inner .7z too
                self._name_edit.setText(stem)
            # Auto-detect game serial
            self._auto_detect_game_id(path)
            # Detect multi-part archive and show status
            self._check_multipart_archive(path)
            # For archives, peek at top-level names to detect replacement pattern
            if self.mod_type == ModType.TEXTURE_PACK:
                self._check_replacement_pattern(path)

    def _choose_file(self):
        from src.ui.mod_panel import _TYPE_META
        ext_filter = _TYPE_META.get(self.mod_type, {}).get(
            "ext_filter", "All Files (*)"
        )
        last_paths = self._last_paths_bucket()
        path, _ = QFileDialog.getOpenFileName(
            self, f"Select {_type_label(self.mod_type)}", last_paths.get("import_file", ""), ext_filter
        )
        if path:
            self._multipart_hint.hide()
            self._src_edit.setText(path)
            self._remember_last_path("import_file", str(Path(path).parent))
            if not self._name_edit.text():
                self._name_edit.setText(Path(path).stem)
            # Auto-detect game serial
            self._auto_detect_game_id(path)

    def _auto_detect_game_id(self, path: str):
        """Auto-fill Game ID and Name if a PS2 serial is detected in the filename or path."""
        if self._gameid_edit.text():
            return  # don't overwrite user-entered value
        try:
            from src.core.game_registry import (
                detect_game_serial_from_file,
                detect_serial_from_path,
                serial_to_display,
                lookup_game_title,
            )
            # 1. Try reading the file / filename first
            serial = detect_game_serial_from_file(path)
            # 2. Fall back to scanning every component of the path
            #    (handles PCSX2 folder layout: textures/SLUS-20062/replacements/…)
            if not serial:
                serial = detect_serial_from_path(path)
            if serial:
                self._gameid_edit.setText(serial)
                # Show a helpful tooltip with the known game title (local lookup first)
                title = serial_to_display(serial)
                self._gameid_edit.setToolTip(title)
                self._gameid_edit.setPlaceholderText(title)

                # If not found locally, try an async online lookup to enrich the tooltip.
                # lookup_game_title() is the fast local-registry-only check (no network call).
                if not lookup_game_title(serial):
                    import threading
                    result = _GameTitleResult()
                    result.finished.connect(self._on_game_title_finished)

                    def _online_lookup():
                        from src.core.game_registry import serial_to_display_with_online_fallback
                        try:
                            display = serial_to_display_with_online_fallback(serial, timeout=5)
                            result.finished.emit(serial, display or "")
                        except Exception as exc:
                            logger.warning("Could not look up game title for %s: %s", serial, exc)
                        finally:
                            result.deleteLater()

                    threading.Thread(target=_online_lookup, daemon=True).start()
        except Exception as exc:
            logger.warning("Could not inspect import source %s: %s", path, exc)
            self._gameid_edit.setToolTip(
                "Could not inspect the selected source path. Enter the Game ID manually."
            )
            self._gameid_edit.setPlaceholderText("Could not inspect source path")
            self._gameid_edit.setStyleSheet(
                "background: #1a1000; color: #e0a040; border: 1px solid #604010;"
                "border-radius: 4px; padding: 6px 8px;"
            )

    @pyqtSlot(str, str)
    def _on_game_title_finished(self, serial: str, display: str):
        if not self.isVisible() or self._gameid_edit.text().strip() != serial:
            return
        if display and display != serial:
            self._gameid_edit.setToolTip(display)
            self._gameid_edit.setPlaceholderText(display)

    def _check_replacement_pattern(self, path: str) -> None:
        """Show a hint if the selected path looks like a 'replacement'-named pack.

        Many texture pack authors name their folder ``replacement`` or
        ``replacements`` instead of the game serial, expecting the user to place
        it inside ``textures/<SERIAL>/``.  PS2 Mod Manager handles this
        automatically when a Game ID is provided, but we want to alert the user
        to enter the serial.
        """
        if not hasattr(self, '_replacement_hint'):
            return  # hint widget not built (shouldn't happen for TEXTURE_PACK)

        self._replacement_hint.setText(_REPLACEMENT_HINT_TEXT)
        needs_hint = False
        p = Path(path)

        # Folder named "replacement" or "replacements"
        if p.is_dir() and p.name.lower() in ("replacement", "replacements"):
            needs_hint = True
        elif p.is_dir():
            # Contains a direct "replacement" or "replacements" subfolder
            for name in ("replacement", "replacements"):
                if (p / name).is_dir():
                    needs_hint = True
                    break
        elif p.suffix.lower() in (".zip", ".7z"):
            # Peek inside the archive at top-level names (without extracting)
            try:
                import zipfile
                if zipfile.is_zipfile(str(p)):
                    with zipfile.ZipFile(str(p)) as zf:
                        names = zf.namelist()
                    top_names = {n.split("/")[0].lower() for n in names}
                    if "replacement" in top_names or "replacements" in top_names:
                        needs_hint = True
            except Exception as exc:
                logger.warning("Could not inspect archive %s for replacement folders: %s", p, exc)
                self._replacement_hint.setStyleSheet(
                    "background: #1a1000; color: #e0a040; border: 1px solid #604010;"
                    "border-radius: 4px; padding: 6px 8px; font-size: 11px;"
                )
                self._replacement_hint.setText(
                    "⚠  Could not inspect this archive for replacement folders.\n"
                    "If this is a texture pack, please verify the archive contents manually or select the extracted folder."
                )
                self._replacement_hint.show()
                return

        if needs_hint:
            self._replacement_hint.show()
            # Highlight the Game ID field so the user notices it
            if not self._gameid_edit.text():
                self._gameid_edit.setStyleSheet(
                    "border: 1px solid #e0a040; background: #1a1200;"
                )
        else:
            self._replacement_hint.hide()
            self._gameid_edit.setStyleSheet("")

    def _check_multipart_archive(self, path: str) -> None:
        """Detect a multi-part archive and show status in the multipart hint label.

        When the user selects e.g. ``Pack_Part1.zip`` or ``Pack.7z.001``, this
        method scans the same folder for sibling parts and reports:
          • How many parts were found.
          • Which (if any) parts appear to be missing.
          • An instruction that all parts will be imported together automatically.
        """
        if not hasattr(self, '_multipart_hint'):
            return

        try:
            from src.core.archive import (
                is_multipart_archive,
                is_zip_split_archive,
                find_multipart_parts,
                check_multipart_completeness,
            )
        except ImportError as exc:
            logger.warning("Could not import archive helpers for multipart detection: %s", exc)
            self._multipart_hint.setStyleSheet(
                "background: #1a0800; color: #e09040; border: 1px solid #604020;"
                "border-radius: 4px; padding: 6px 8px; font-size: 11px;"
            )
            self._multipart_hint.setText(
                "⚠  Could not inspect this archive for multipart parts.\n"
                "If this is a split archive, make sure all parts are in the same folder."
            )
            self._multipart_hint.show()
            return

        try:
            if not is_multipart_archive(path):
                self._multipart_hint.hide()
                return

            if is_zip_split_archive(path):
                parts = find_multipart_parts(path)
                is_complete, _, missing = check_multipart_completeness(path)
                self._multipart_hint.setStyleSheet(
                    "background: #1a0800; color: #e09040; border: 1px solid #604020;"
                    "border-radius: 4px; padding: 6px 8px; font-size: 11px;"
                )
                if is_complete:
                    self._multipart_hint.setText(
                        f"📦  Complete split ZIP detected — {len(parts)} part(s) found.\n"
                        "Extraction uses 7-Zip if it is installed; otherwise reassemble the "
                        "volumes with an archive utility before importing."
                    )
                else:
                    self._multipart_hint.setText(
                        f"⚠  Incomplete split ZIP — {len(parts)} part(s) found; "
                        f"at least {missing} part(s) missing.\n"
                        "Place every .zNN volume and the final .zip in the same folder."
                    )
                self._multipart_hint.show()
                return

            is_complete, parts, missing = check_multipart_completeness(path)
        except Exception as exc:
            logger.warning("Could not inspect multipart archive %s: %s", path, exc)
            self._multipart_hint.setStyleSheet(
                "background: #1a0800; color: #e09040; border: 1px solid #604020;"
                "border-radius: 4px; padding: 6px 8px; font-size: 11px;"
            )
            self._multipart_hint.setText(
                "⚠  Could not inspect this archive for multipart parts.\n"
                "If this looks like a split archive, make sure all parts are in the same folder."
            )
            self._multipart_hint.show()
            return

        count = len(parts)

        part_names = [Path(p).name for p in parts]
        names_preview = ", ".join(part_names[:4])
        if len(part_names) > 4:
            names_preview += f", … (+{len(part_names) - 4} more)"

        if is_complete and count > 1:
            msg = (
                f"📦  Multi-part archive detected — {count} parts found in the same folder.\n"
                f"Parts: {names_preview}\n"
                "✅  All parts are present. They will all be extracted together on import."
            )
            self._multipart_hint.setStyleSheet(
                "background: #001020; color: #60c0e0; border: 1px solid #204060;"
                "border-radius: 4px; padding: 6px 8px; font-size: 11px;"
            )
        elif missing > 0:
            msg = (
                f"📦  Multi-part archive detected — {count} parts found, ~{missing} missing.\n"
                f"Parts found: {names_preview}\n"
                f"⚠  Download all parts to the same folder before importing.\n"
                "The pack will be incomplete if any parts are missing."
            )
            self._multipart_hint.setStyleSheet(
                "background: #1a0800; color: #e09040; border: 1px solid #604020;"
                "border-radius: 4px; padding: 6px 8px; font-size: 11px;"
            )
        else:
            msg = (
                "📦  This looks like a multi-part archive.\n"
                "Make sure all parts are in the same folder, then select Part 1 here.\n"
                "PS2 Mod Manager will find and extract all other parts automatically."
            )
            self._multipart_hint.setStyleSheet(
                "background: #001020; color: #60c0e0; border: 1px solid #204060;"
                "border-radius: 4px; padding: 6px 8px; font-size: 11px;"
            )

        self._multipart_hint.setText(msg)
        self._multipart_hint.show()

    # ------------------------------------------------------------------
    # Accept
    # ------------------------------------------------------------------

    def _accept(self):
        """Collect metadata and accept the dialog."""
        source = self._src_edit.text().strip()
        game_id = self._gameid_edit.text().strip()
        source_url = self._url_edit.text().strip()
        problem = _import_validation_problem(self.mod_type, source, game_id, source_url)
        if problem:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(self, *problem)
            return

        self.source_path = source
        self.meta = {
            "name": self._name_edit.text().strip(),
            "author": self._author_edit.text().strip(),
            "version": self._version_edit.text().strip(),
            "game_id": game_id,
            "description": self._desc_edit.toPlainText().strip(),
            "source_url": source_url,
        }
        self.accept()


# ---------------------------------------------------------------------------
# Edit Mod Metadata Dialog
# ---------------------------------------------------------------------------

class _ThumbnailResult(QObject):
    finished = pyqtSignal(str, str, str)


class EditModDialog(QDialog):
    """Dialog for editing an existing mod's metadata fields."""

    def __init__(self, mod: ModInfo, parent=None, *, save_callback=None):
        super().__init__(parent)
        self.mod = mod
        self._save_callback = save_callback
        self._dialog_closed = False
        self._fetching_game_id = ""
        self._discard_thumbnail_result = False
        self._fetched_thumbnail = ""
        self._fetched_game_id = ""
        self.setWindowTitle(f"Edit — {mod.name}")
        self.resize(560, 560)
        self.updated_meta: dict = {}
        self._build()
        self._original_meta = self._draft()
        self._update_readiness()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(20, 20, 20, 20)

        header = QLabel(f"✏️  Edit Mod Metadata")
        header.setStyleSheet("font-size: 16px; font-weight: bold; color: #ffffff;")
        layout.addWidget(header)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(sep)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        body = QVBoxLayout(content)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self._name_edit = QLineEdit(self.mod.name)
        form.addRow("Name:", self._name_edit)

        self._author_edit = QLineEdit(self.mod.author)
        form.addRow("Author:", self._author_edit)

        self._version_edit = QLineEdit(self.mod.version)
        form.addRow("Version:", self._version_edit)

        self._gameid_edit = QLineEdit(self.mod.game_id)
        self._gameid_edit.setPlaceholderText("e.g. SLUS-20062")
        # Show known game title as tooltip if available
        try:
            from src.core.game_registry import serial_to_display
            if self.mod.game_id:
                self._gameid_edit.setToolTip(serial_to_display(self.mod.game_id))
        except ImportError as exc:
            logger.warning("Could not import game registry for edit dialog: %s", exc)
        form.addRow("Game ID:", self._gameid_edit)

        self._tags_edit = QLineEdit(", ".join(self.mod.tags))
        self._tags_edit.setPlaceholderText("comma-separated tags")
        form.addRow("Tags:", self._tags_edit)

        self._category_edit = QLineEdit(getattr(self.mod, "category", ""))
        self._category_edit.setPlaceholderText("e.g. Graphics, UI, Gameplay")
        form.addRow("Category:", self._category_edit)

        self._desc_edit = QTextEdit()
        self._desc_edit.setPlainText(self.mod.description)
        self._desc_edit.setMaximumHeight(90)
        form.addRow("Description:", self._desc_edit)

        self._url_edit = QLineEdit(self.mod.source_url)
        self._url_edit.setPlaceholderText("https://…")
        form.addRow("Source URL:", self._url_edit)

        body.addLayout(form)

        # Thumbnail refresh
        thumb_row = QHBoxLayout()
        thumb_row.addWidget(QLabel("Thumbnail:"))
        if self.mod.thumbnail_path and Path(self.mod.thumbnail_path).exists():
            thumb_status = QLabel("✅ Image present")
            thumb_status.setStyleSheet("color: #22c870;")
        else:
            thumb_status = QLabel("❌ No image")
            thumb_status.setStyleSheet("color: #e94560;")
        thumb_row.addWidget(thumb_status)
        thumb_row.addStretch()

        self._fetch_thumb_btn = QPushButton("🖼 Fetch from GameTDB")
        self._fetch_thumb_btn.clicked.connect(self._fetch_thumbnail)
        thumb_row.addWidget(self._fetch_thumb_btn)

        body.addLayout(thumb_row)

        self._thumb_status_lbl = QLabel("")
        self._thumb_status_lbl.setStyleSheet("color: #7070a0; font-size: 11px;")
        self._thumb_status_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._thumb_status_lbl.setWordWrap(True)
        body.addWidget(self._thumb_status_lbl)
        body.addStretch()

        self._readiness_lbl = QLabel()
        self._readiness_lbl.setWordWrap(True)
        self._readiness_lbl.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._readiness_lbl)
        self._revert_btn = QPushButton("Revert Changes")
        self._revert_btn.clicked.connect(self._revert)
        layout.addWidget(self._revert_btn)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        self._save_btn = btns.button(QDialogButtonBox.StandardButton.Save)
        self._save_btn.setObjectName("primary_btn")
        btns.accepted.connect(self._save)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)
        for edit in (
            self._name_edit, self._author_edit, self._version_edit, self._gameid_edit,
            self._tags_edit, self._category_edit, self._url_edit,
        ):
            edit.textChanged.connect(self._update_readiness)
        self._desc_edit.textChanged.connect(self._update_readiness)

    def _draft(self):
        from src.core.game_registry import is_valid_serial, normalise_serial
        game_id = self._gameid_edit.text().strip()
        if is_valid_serial(game_id):
            game_id = normalise_serial(game_id)
        tags = list(dict.fromkeys(
            tag.strip() for tag in self._tags_edit.text().split(",") if tag.strip()
        ))
        return {
            "name": self._name_edit.text().strip(),
            "author": self._author_edit.text().strip(),
            "version": self._version_edit.text().strip(),
            "game_id": game_id,
            "description": self._desc_edit.toPlainText().strip(),
            "source_url": self._url_edit.text().strip(),
            "tags": tags,
            "category": self._category_edit.text().strip(),
        }

    def _validation_problem(self, draft):
        from src.core.game_registry import is_valid_serial
        if not draft["name"]:
            return "Name Required", "Enter a mod name."
        if self.mod.mod_type == ModType.TEXTURE_PACK and not is_valid_serial(draft["game_id"]):
            return "Game ID Required", "Texture packs need a valid PS2 serial, e.g. SLUS-20062."
        if draft["source_url"]:
            try:
                parsed = urlparse(draft["source_url"])
                valid = (
                    parsed.scheme in ("http", "https") and bool(parsed.hostname)
                    and parsed.username is None and parsed.password is None
                )
                parsed.port
            except ValueError:
                valid = False
            if not valid:
                return "Invalid Source URL", "Enter a valid http(s) source page URL without credentials, or leave it blank."
        return None

    def _update_readiness(self, *_):
        from src.core.game_registry import is_valid_serial
        draft = self._draft()
        if self._fetching_game_id and draft["game_id"] != self._fetching_game_id:
            self._discard_thumbnail_result = True
        if draft["game_id"] != self._fetched_game_id:
            if self._fetched_thumbnail:
                self._thumb_status_lbl.setText("Game ID changed; fetched thumbnail cleared.")
            self._fetched_thumbnail = ""
        problem = self._validation_problem(draft)
        dirty = draft != self._original_meta or bool(self._fetched_thumbnail)
        self._save_btn.setEnabled(dirty and problem is None)
        self._revert_btn.setEnabled(dirty)
        self._fetch_thumb_btn.setEnabled(
            not self._fetching_game_id and is_valid_serial(draft["game_id"])
        )
        self._readiness_lbl.setText(
            problem[1] if problem else "Unsaved changes — ready to save." if dirty else "No unsaved changes."
        )

    def _revert(self):
        self._discard_thumbnail_result = True
        for field, edit in (
            ("name", self._name_edit), ("author", self._author_edit),
            ("version", self._version_edit), ("game_id", self._gameid_edit),
            ("source_url", self._url_edit),
        ):
            edit.setText(self._original_meta[field])
        self._tags_edit.setText(", ".join(self._original_meta["tags"]))
        self._category_edit.setText(self._original_meta["category"])
        self._desc_edit.setPlainText(self._original_meta["description"])
        self._fetched_thumbnail = ""
        self._fetched_game_id = ""
        self._thumb_status_lbl.clear()
        self._update_readiness()

    def _fetch_thumbnail(self):
        from src.core.game_registry import is_valid_serial
        game_id = self._draft()["game_id"]
        if self._fetching_game_id or not is_valid_serial(game_id):
            return
        self._fetching_game_id = game_id
        self._discard_thumbnail_result = False
        self._fetch_thumb_btn.setEnabled(False)
        self._thumb_status_lbl.setText(
            "Fetching… You can save metadata now; a pending image will not be kept."
        )

        import threading
        from src.core.downloader import fetch_gametdb_art
        import src.core.config_manager as _cfg

        # No dialog parent: the worker must keep this relay alive after close.
        result = _ThumbnailResult()
        result.finished.connect(self._on_thumbnail_finished)

        def _run():
            error = ""
            try:
                path = fetch_gametdb_art(game_id.replace("-", ""), str(_cfg.THUMBNAILS_DIR)) or ""
            except Exception as exc:
                logger.warning("Could not fetch edit-dialog thumbnail for %s: %s", game_id, exc)
                path, error = "", str(exc)
            result.finished.emit(game_id, path, error)
            result.deleteLater()
        try:
            threading.Thread(target=_run, daemon=True).start()
        except RuntimeError as exc:
            result.deleteLater()
            self._fetching_game_id = ""
            self._thumb_status_lbl.setText(f"Could not start thumbnail fetch: {exc}")
            self._update_readiness()

    @pyqtSlot(str, str, str)
    def _on_thumbnail_finished(self, game_id, path, error):
        if self._dialog_closed:
            return
        self._fetching_game_id = ""
        if self._discard_thumbnail_result or game_id != self._draft()["game_id"]:
            self._thumb_status_lbl.setText("Thumbnail result ignored after edits or Revert.")
        elif path:
            self._fetched_thumbnail = path
            self._fetched_game_id = game_id
            self._thumb_status_lbl.setText("Thumbnail ready — Save to keep this image.")
        else:
            self._thumb_status_lbl.setText(
                f"Thumbnail fetch failed: {error}" if error else "No image found on GameTDB. You can retry."
            )
        self._update_readiness()

    def closeEvent(self, event):
        """Mark dialog as closed so background thumbnail fetch won't touch widgets."""
        self._dialog_closed = True
        super().closeEvent(event)

    def reject(self):
        self._dialog_closed = True
        super().reject()

    def accept(self):
        self._dialog_closed = True
        super().accept()

    def _save(self):
        from PyQt6.QtWidgets import QMessageBox
        draft = self._draft()
        problem = self._validation_problem(draft)
        if problem:
            self._update_readiness()
            QMessageBox.warning(self, *problem)
            return
        if self._fetched_thumbnail and self._fetched_game_id == draft["game_id"]:
            draft["thumbnail_path"] = self._fetched_thumbnail
        try:
            if self._save_callback:
                self._save_callback(draft)
        except Exception as exc:
            logger.warning("Could not save metadata for %s: %s", self.mod.id, exc)
            self._readiness_lbl.setText(f"Could not save: {exc}. Your changes are still here; retry Save.")
            return
        self.updated_meta = draft
        self.accept()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _type_label(mod_type: ModType) -> str:
    return {
        ModType.TEXTURE_PACK: "Texture Pack",
        ModType.PNACH: "PNACH Patch",
        ModType.COVER_ART: "Cover Art",
        ModType.SAVE_FILE: "Save File",
        ModType.CHEAT: "Cheat File",
    }.get(mod_type, "Mod")


def _type_icon(mod_type: ModType) -> str:
    return {
        ModType.TEXTURE_PACK: "🎨",
        ModType.PNACH: "🔧",
        ModType.COVER_ART: "🖼️",
        ModType.SAVE_FILE: "💾",
        ModType.CHEAT: "⚡",
    }.get(mod_type, "📦")


def _supports_folder(mod_type: ModType) -> bool:
    """Return True for mod types that are typically delivered as folders."""
    return mod_type == ModType.TEXTURE_PACK
