"""Installed texture-pack inspection with bounded asynchronous previews."""

from __future__ import annotations

import logging
import os
import re
import uuid
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from threading import Event

from PyQt6.QtCore import (
    QObject, QPoint, QRunnable, QSize, QThreadPool, QTimer, Qt, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui import QColor, QIcon, QImage, QImageReader, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from src.core.texture_hash_db import TEXTURE_EXTENSIONS
from src.models.mod import ModType

logger = logging.getLogger(__name__)

_THUMBNAIL_CACHE_LIMIT = 32
_MAX_PENDING_THUMBNAILS = 12
_MAX_TEXTURES = 50_000
_IMAGE_SIZE = 240
_METADATA_BATCH_SIZE = 256
_decision_pool_instance = None


def _decision_pool():
    global _decision_pool_instance
    if _decision_pool_instance is None:
        _decision_pool_instance = QThreadPool()
        _decision_pool_instance.setMaxThreadCount(1)
    return _decision_pool_instance


def texture_provider_map(db, manager, mod_id):
    """Build the browser's ordered, installed texture providers for one pack."""
    return texture_provider_map_for_mods(db, manager, {mod_id})


def texture_provider_map_for_mods(db, manager, mod_ids):
    """Build provider comparisons for targets claimed by any of the given packs."""
    mod_ids = set(mod_ids)
    conflicts = {}
    ordered_mods = db.by_type(ModType.TEXTURE_PACK)
    mods_by_id = {
        item.id: item for item in ordered_mods
        if not getattr(item, "discovered", False)
        and getattr(item, "author", "") != "Existing Installation"
    }
    order = {item.id: index for index, item in enumerate(ordered_mods)}
    try:
        detected = manager.detect_conflicts(ModType.TEXTURE_PACK)
        relevant_paths = {
            Path(relative_path).as_posix()
            for conflict in detected
            if mod_ids.intersection((conflict.mod_a_id, conflict.mod_b_id))
            for relative_path in conflict.conflicting_files
            if not Path(relative_path).is_absolute() and ".." not in Path(relative_path).parts
        }
        for conflict in detected:
            for relative_path in conflict.conflicting_files:
                path = Path(relative_path)
                key = path.as_posix()
                if path.is_absolute() or ".." in path.parts or key not in relevant_paths:
                    continue
                providers = conflicts.setdefault(key, set())
                providers.update((conflict.mod_a_id, conflict.mod_b_id))
        return {
            path: [
                (item.id, item.name, item.priority,
                 item.path if Path(item.path).is_file() else str(Path(item.path) / path))
                for item in sorted(
                    (mods_by_id[provider_id] for provider_id in ids if provider_id in mods_by_id),
                    key=lambda item: (-item.priority, order[item.id]),
                )
            ]
            for path, ids in conflicts.items()
        }
    except Exception as exc:
        logger.warning("Could not prepare texture conflict details: %s", exc)
        return {}


class _ImagePreview(QLabel):
    """Image preview with checkerboard transparency, wheel zoom and drag pan."""

    def __init__(self, text):
        super().__init__(text)
        self._zoom = 1.0
        self._offset = QPoint()
        self._drag_origin = None
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(120, 120)
        self.setMaximumSize(240, 240)
        self.setWordWrap(True)
        self.setToolTip("Use the mouse wheel to zoom and drag to pan. Double-click to reset.")

    def paintEvent(self, event):
        painter = QPainter(self)
        tile = 12
        for y in range(0, self.height(), tile):
            for x in range(0, self.width(), tile):
                painter.fillRect(x, y, tile, tile, QColor(
                    "#737373" if (x // tile + y // tile) % 2 else "#a5a5a5"
                ))
        pixmap = self.pixmap()
        if pixmap and not pixmap.isNull():
            scaled = pixmap.scaled(
                self.size() * self._zoom, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            point = QPoint((self.width() - scaled.width()) // 2, (self.height() - scaled.height()) // 2)
            painter.drawPixmap(point + self._offset, scaled)
        else:
            painter.setPen(QColor("#151515"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.text())
        painter.end()

    def wheelEvent(self, event):
        self._zoom = min(8.0, max(1.0, self._zoom * (1.25 if event.angleDelta().y() > 0 else 0.8)))
        if self._zoom == 1.0:
            self._offset = QPoint()
        self.update()
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.position().toPoint()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            point = event.position().toPoint()
            self._offset += point - self._drag_origin
            self._drag_origin = point
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event):
        self._drag_origin = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        self._zoom = 1.0
        self._offset = QPoint()
        self.update()
        event.accept()


@dataclass(frozen=True)
class _Texture:
    path: str
    name: str
    size: int
    conflict_key: str = ""
    source_mod_id: str = ""
    release_crc: str = ""
    release_region: str = ""
    release_revision: str = ""


class _WorkerSignals(QObject):
    finished = pyqtSignal(int, object, str)


class _TextureTask(QRunnable):
    def __init__(self, token: int, kind: str, value: str, size: int = _IMAGE_SIZE):
        super().__init__()
        self.token = token
        self.kind = kind
        self.value = value
        self.size = size
        self.signals = _WorkerSignals()
        self.cancel_event = Event()

    def cancel(self):
        self.cancel_event.set()

    def run(self):
        try:
            if self.cancel_event.is_set():
                return
            if self.kind == "scan":
                result = self._scan(self.value, self.cancel_event)
            elif self.kind == "metadata":
                provider, queries = self.value
                result = []
                for path, query in queries:
                    if self.cancel_event.is_set():
                        return
                    try:
                        result.append((path, tuple(provider.find(query))))
                    except Exception:
                        logger.exception("Could not look up texture metadata for %s", path)
                        result.append((path, ()))
            elif self.kind == "manifest":
                operation, provider, fresh, argument = self.value
                from src.core.texture_metadata_provider import OfflineTextureMetadataLibrary
                if fresh:
                    provider = OfflineTextureMetadataLibrary()
                elif isinstance(provider, OfflineTextureMetadataLibrary):
                    provider = OfflineTextureMetadataLibrary(provider.path)
                if operation == "import":
                    outcome = provider.import_manifest(argument)
                elif operation == "remove":
                    outcome = provider.remove_manifest(argument)
                elif operation == "list":
                    outcome = provider.list_manifest_ids()
                else:
                    outcome = None
                result = (operation, provider, outcome)
            elif self.kind == "index":
                records, claims, release_crc = self.value
                result = self._index_metadata(records, claims, release_crc, self.cancel_event)
            elif self.kind == "collection":
                manager, keys, provider_id, config = self.value
                count, warnings = manager.set_texture_collection_winner(
                    keys, provider_id, config, preserve_exceptions=True
                )
                try:
                    saved = manager.get_texture_winners()
                    skipped = sum(1 for key in keys
                                  if saved.get(key) not in (None, provider_id))
                except Exception:
                    logger.exception("Could not read saved texture choices after collection deployment")
                    skipped = None
                result = count, warnings, len(keys), skipped
            elif self.kind == "collection_prepare":
                manager, provider, provider_id, root_path, records, conflicts = self.value
                root = Path(root_path)
                is_directory = root.is_dir()
                keys = []
                for record in records:
                    path, name = record[:2]
                    if len(record) > 2 and record[2]:
                        key = record[2]
                    else:
                        try:
                            key = Path(path).relative_to(root).as_posix() if is_directory else name
                        except ValueError:
                            continue
                    providers = conflicts.get(key, ())
                    if (key and len(providers) > 1
                            and any(item[0] == provider_id for item in providers)
                            and manager._texture_source(provider, key) is not None):
                        keys.append(key)
                keys = list(dict.fromkeys(keys))
                result = keys, len(records) - len(keys)
            elif self.kind in ("dynamic_preview", "dynamic_apply"):
                manager, config, metadata, name, baseline, rules, plan = self.value
                from src.core import config_manager
                from src.core.mod_profile import ModProfileManager
                from src.core.texture_metadata_provider import OfflineTextureMetadataLibrary
                profiles = ModProfileManager(str(config_manager.PROFILES_FILE))
                if profiles.load_error:
                    raise ValueError(f"Could not load profiles: {profiles.load_error}")
                profile = profiles.get_active()
                if profile is None or profile.name != name:
                    raise ValueError("Active profile changed; refresh the rule manager.")
                if profile.texture_rules != baseline:
                    raise ValueError("Profile rules changed; refresh the rule manager.")
                if isinstance(metadata, QObject):
                    raise ValueError("This metadata provider cannot be evaluated in a background worker.")
                if isinstance(metadata, OfflineTextureMetadataLibrary):
                    metadata = OfflineTextureMetadataLibrary(metadata.path)
                if self.kind == "dynamic_preview":
                    result = manager.preview_dynamic_texture_rules(
                        profile, rules=rules, metadata=metadata, config=config
                    )
                else:
                    result = manager.apply_dynamic_texture_rules(
                        profile, rules=rules, metadata=metadata, config=config,
                        profiles=profiles, expected_plan=plan, expected_active=name,
                    )
            else:
                result = self._read_thumbnail(self.value, self.size)
            if self.cancel_event.is_set():
                return
            self.signals.finished.emit(self.token, result, "")
        except Exception as exc:
            if self.kind == "collection":
                logger.exception("Collection preference deployment failed")
            self.signals.finished.emit(self.token, None, str(exc))

    @staticmethod
    def _index_metadata(records, claims_by_path, release_crc, cancel_event):
        paths = {}
        records_by_path = {record.path: record for record in records}
        for path, claims in claims_by_path.items():
            if cancel_event.is_set():
                return {}, {}, {}, {}
            record = records_by_path.get(path)
            scoped_crc = (getattr(record, "release_crc", "") or release_crc)
            if any(getattr(claim, "ambiguous", False) or
                   (not scoped_crc and getattr(claim, "release_crc", "")) for claim in claims):
                continue
            for claim in claims:
                namespace = str(getattr(claim, "manifest_id", "") or "")
                category = str(getattr(claim, "category", "") or "").strip()
                if not category:
                    continue
                parents = tuple(str(value).strip() for value in
                                (getattr(claim, "category_parents", ()) or ()))
                if any(not parent for parent in parents) or len(set((category,) + parents)) != len(parents) + 1:
                    parents = ()
                paths.setdefault((namespace, category), set()).add(parents)
        paths = {key: next(iter(value)) for key, value in paths.items() if len(value) == 1}
        labels = {}
        for (namespace, category), parents in paths.items():
            chain = tuple(reversed(parents)) + (category,)
            for index, value in enumerate(chain):
                labels.setdefault((namespace, value), set()).add(" / ".join(chain[:index + 1]))
        labels = {key: next(iter(value)) for key, value in labels.items() if len(value) == 1}

        search_index, group_index, family_labels = {}, {}, {}
        for record in records:
            if cancel_event.is_set():
                return {}, {}, {}, {}
            claims = claims_by_path.get(record.path, ())
            scoped_crc = record.release_crc or release_crc
            values = [record.name]
            for claim in claims:
                for field in ("name", "description", "provenance", "source_reference",
                              "entity_id", "entity_name", "category", "category_name",
                              "role", "role_name", "lod_family", "lod_family_name",
                              "release_region", "release_revision", "game_name"):
                    values.append(str(getattr(claim, field, "") or ""))
                for field in ("relationships", "category_parents", "entity_relationships"):
                    values.extend(str(value) for value in (getattr(claim, field, ()) or ()))
                family_id = str(getattr(claim, "lod_family", "") or "").strip()
                family_name = str(getattr(claim, "lod_family_name", "") or "").strip()
                if family_id and family_name:
                    namespace = str(getattr(claim, "manifest_id", "") or "")
                    family_labels.setdefault((namespace, family_id), set()).add(family_name)
            search_index[record.path] = "\n".join(values).casefold()
            if not claims or any(getattr(claim, "ambiguous", False) or
                                 (not scoped_crc and getattr(claim, "release_crc", ""))
                                 for claim in claims):
                continue
            groups = {}
            for claim in claims:
                namespace = str(getattr(claim, "manifest_id", "") or "")
                fields = groups.setdefault(namespace, [set(), set(), set()])
                for index, field in enumerate(("entity_id", "category", "lod_family")):
                    value = str(getattr(claim, field, "") or "").strip()
                    if value:
                        fields[index].add((namespace, value))
                        if field == "category":
                            fields[index].update((namespace, parent) for parent in
                                                 paths.get((namespace, value), ()))
            group_index[record.path] = tuple(tuple(map(frozenset, fields))
                                             for fields in groups.values())
        family_labels = {
            key: next(iter(value)) for key, value in family_labels.items()
            if len(value) == 1
        }
        return search_index, group_index, labels, family_labels

    @staticmethod
    def _scan(source: str, cancel_event: Event):
        sources = source if isinstance(source, (tuple, list)) else ((None, source),)
        records = []
        seen = set()
        truncated = False
        for source_info in sources:
            if len(source_info) == 2:
                mod_id, source_path = source_info
                release_crc = release_region = release_revision = ""
            else:
                (
                    mod_id, source_path, release_crc, release_region, release_revision,
                ) = source_info
            root = Path(source_path)
            release_crc = str(release_crc or "").strip().upper()
            if not re.fullmatch(r"[0-9A-F]{8}", release_crc):
                release_crc = ""
            release_region = str(release_region or "").strip()
            release_revision = str(release_revision or "").strip()
            if root.is_file():
                paths = [root] if root.suffix.lower() in TEXTURE_EXTENSIONS else []
            elif root.is_dir():
                paths = []
                for directory, dirs, names in os.walk(root, followlinks=False):
                    if cancel_event.is_set():
                        return [], False
                    dirs[:] = [
                        name for name in dirs
                        if not (Path(directory) / name).is_symlink()
                    ]
                    for name in names:
                        if cancel_event.is_set():
                            return [], False
                        path = Path(directory) / name
                        try:
                            if path.suffix.lower() in TEXTURE_EXTENSIONS and not path.is_symlink():
                                paths.append(path)
                        except OSError:
                            continue
                        if len(records) + len(paths) >= _MAX_TEXTURES:
                            truncated = True
                            break
                    if truncated:
                        break
            else:
                continue

            for path in sorted(paths, key=lambda item: str(item).casefold()):
                if len(records) >= _MAX_TEXTURES:
                    truncated = True
                    break
                normalized = str(path)
                if normalized in seen:
                    continue
                seen.add(normalized)
                try:
                    key = (
                        path.relative_to(root).as_posix()
                        if root.is_dir() else path.name
                    )
                    records.append(_Texture(
                        normalized, path.name, path.stat().st_size, key, mod_id or "",
                        release_crc, release_region, release_revision,
                    ))
                except (OSError, ValueError):
                    continue
            if truncated:
                break
        return records, truncated

    @staticmethod
    def _read_thumbnail(path: str, size: int):
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        detected_format = bytes(reader.format()).decode("ascii", "replace").upper()
        original_size = reader.size()
        if original_size.isValid():
            scale = min(size / original_size.width(), size / original_size.height(), 1.0)
            reader.setScaledSize(QSize(
                max(1, round(original_size.width() * scale)),
                max(1, round(original_size.height() * scale)),
            ))
        image = reader.read()
        if image.isNull():
            return None
        fmt = detected_format or Path(path).suffix.lstrip(".").upper() or "Unknown"
        dimensions = (
            f"{original_size.width()} × {original_size.height()}"
            if original_size.isValid() else "Unknown"
        )
        return image, dimensions, fmt, image.hasAlphaChannel()


class _DynamicRulesDialog(QDialog):
    """Stage active-profile rule edits and preview them before deployment."""

    def __init__(self, browser, *, preview=True):
        super().__init__(browser)
        self.browser = browser
        self.name = ""
        self.baseline = []
        self.rules = []
        self._pending_rules = None
        self.setWindowTitle("Dynamic texture rules")
        self.resize(760, 550)
        layout = QVBoxLayout(self)
        self.profile_label = QLabel()
        layout.addWidget(self.profile_label)
        explanation = QLabel(
            "Rules match currently indexed identities from their exact metadata manifest. "
            "They are reevaluated on refresh and plan/apply, not saved as fixed path choices. "
            "Fixed individual choices take precedence; overlapping rules use the first rule."
        )
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        self.rule_list = QListWidget()
        self.rule_list.itemChanged.connect(self._enabled_changed)
        layout.addWidget(self.rule_list)
        row = QHBoxLayout()
        self.remove_button = QPushButton("Remove selected rule")
        self.remove_button.clicked.connect(self._remove)
        self.refresh_button = QPushButton("Reload profile and refresh evaluation")
        self.refresh_button.clicked.connect(self._reload_requested)
        self.preview_button = QPushButton("Preview rules")
        self.preview_button.clicked.connect(self.preview)
        for button in (self.remove_button, self.refresh_button, self.preview_button):
            row.addWidget(button)
        layout.addLayout(row)
        self.results = QTextEdit()
        self.results.setReadOnly(True)
        self.results.setAccessibleName("Dynamic rule preview")
        layout.addWidget(self.results)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.apply_button = buttons.addButton("Preview and apply…", QDialogButtonBox.ButtonRole.ActionRole)
        self.apply_button.clicked.connect(lambda: self.preview(apply=True))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.reload(preview=preview)

    def reload(self, *, preview=True):
        from src.core import config_manager
        from src.core.mod_profile import ModProfileManager
        profiles = ModProfileManager(str(config_manager.PROFILES_FILE))
        profile = profiles.get_active()
        if profiles.load_error or profile is None:
            self.name = ""
            self.baseline = []
            self.rules = []
            self.profile_label.setText(
                f"Profiles unavailable: {profiles.load_error}" if profiles.load_error
                else "Select an active profile before using dynamic rules."
            )
            self._render()
            return
        self.name = profile.name
        self.baseline = deepcopy(profile.texture_rules)
        self.rules = deepcopy(self.baseline)
        self.profile_label.setText(f"Active profile: {self.name}")
        self._render()
        if preview:
            self.preview()

    def _reload_requested(self):
        if self.rules != self.baseline and QMessageBox.question(
            self, "Discard staged rule edits?",
            "Reloading the active profile discards edits that have not been applied.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self.reload()

    def _render(self):
        self.rule_list.blockSignals(True)
        self.rule_list.clear()
        for rule in self.rules:
            item = QListWidgetItem(
                f"{rule['kind']} · {rule['collection_id']} ({rule['manifest_id']}; "
                f"{rule['game_serial']}; CRC {rule.get('release_crc') or 'any'}; "
                f"{rule.get('release_region') or 'any region'}; "
                f"{rule.get('release_revision') or 'any revision'}) → {rule['provider_id']}"
            )
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if rule["enabled"] else Qt.CheckState.Unchecked)
            self.rule_list.addItem(item)
        self.rule_list.blockSignals(False)
        self._set_busy(False)

    def _set_busy(self, busy):
        self.rule_list.setEnabled(not busy and bool(self.name))
        self.remove_button.setEnabled(not busy and bool(self.name))
        self.refresh_button.setEnabled(not busy)
        self.preview_button.setEnabled(not busy and bool(self.name))
        self.apply_button.setEnabled(not busy and bool(self.name))

    def _enabled_changed(self, item):
        self.rules[self.rule_list.row(item)]["enabled"] = item.checkState() == Qt.CheckState.Checked
        self.results.setPlainText("Rules changed. Preview again before applying.")

    def _remove(self):
        row = self.rule_list.currentRow()
        if row >= 0:
            del self.rules[row]
            self._render()
            self.results.setPlainText("Rules changed. Preview again before applying.")

    def add_scope(self, kind, scope, provider_id):
        if not self.name:
            return
        self.rules.append({
            "id": uuid.uuid4().hex, "kind": kind, "manifest_id": scope[0],
            "game_serial": self.browser._serial, "release_crc": self.browser._release_crc,
            "release_region": self.browser._release_region,
            "release_revision": self.browser._release_revision,
            "collection_id": scope[1], "provider_id": provider_id, "enabled": True,
        })
        self._render()
        self.results.setPlainText("Rule added. Preview before applying.")

    def preview(self, apply=False):
        if not self.name or self.browser._decision_token != -1:
            return
        self._pending_rules = deepcopy(self.rules)
        self.browser._start_dynamic(self, "dynamic_preview", self._pending_rules, None, apply)
        self._set_busy(True)
        self.results.setPlainText("Evaluating indexed identities in the background…")

    def finished_task(self, kind, result, error, apply):
        self._set_busy(False)
        if error:
            self.results.setPlainText(f"Evaluation failed: {error}")
            return
        if kind == "dynamic_apply":
            count, warnings = result
            self.baseline = deepcopy(self._pending_rules)
            self.results.setPlainText(
                f"Applied: {count} reconciled provider(s).\n" + "\n".join(warnings)
            )
            self.browser._refresh_conflict_cells()
            self.browser._show_selected()
            return
        targets = result["targets"]
        lines = [f"{len(targets)} indexed target(s):"]
        for path, decision in islice(targets.items(), 1000):
            lines.append(f"{path}: {decision['status']} — {decision['provider_id']} "
                         f"(rule {decision['rule_id']}; {decision['reason']})")
        if len(targets) > 1000:
            lines.append(f"… {len(targets) - 1000} additional targets not displayed.")
        if result["warnings"]:
            warnings = result["warnings"]
            lines.append("\nWarnings:\n" + "\n".join(warnings[:1000]))
            if len(warnings) > 1000:
                lines.append(f"… {len(warnings) - 1000} additional warnings not displayed.")
        self.results.setPlainText("\n".join(lines))
        if apply and QMessageBox.question(
            self, "Apply dynamic texture rules?",
            f"Apply the previewed rules to {self.name}? Review the preview and warnings first.\n"
            "Fixed path choices take precedence. Closing will not cancel deployment.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes and not self.browser._closed:
            self._set_busy(True)
            self.browser._start_dynamic(self, "dynamic_apply", self._pending_rules, result, False)


class TexturePackBrowserDialog(QDialog):
    """Browse one installed texture pack without rewriting texture contents."""

    def __init__(self, mod, config=None, conflicts=None, parent=None, manager=None,
                 metadata_provider=None, source_mods=None):
        super().__init__(parent)
        self.mod = mod
        self.config = config
        self.manager = manager
        self._default_metadata_provider = metadata_provider is None
        self._metadata_provider = metadata_provider
        self._source_mods = tuple(source_mods or ())
        self._metadata_claims = {}
        self._search_index = {}
        self._group_index = {}
        self._category_labels = {}
        self._lod_labels = {}
        self._metadata_token = -1
        self._index_token = -1
        self._metadata_generation = 0
        self._batch_generation = 0
        self._index_generation = 0
        self._decision_token = -1
        self._decision_phase = ""
        self._decision_context = None
        self._rules_dialog = None
        self._manifest_token = -1
        self._metadata_offset = 0
        self._metadata_done = False
        self._serial = str(getattr(mod, "game_id", "") or "").strip().upper()
        self._release_crc = str(getattr(mod, "release_crc", "") or "").strip().upper()
        if not re.fullmatch(r"[0-9A-F]{8}", self._release_crc):
            self._release_crc = ""
        self._release_region = str(getattr(mod, "release_region", "") or "").strip()
        self._release_revision = str(getattr(mod, "release_revision", "") or "").strip()
        if self._source_mods:
            contexts = {
                (
                    str(getattr(item, "release_crc", "") or "").strip().upper(),
                    str(getattr(item, "release_region", "") or "").strip(),
                    str(getattr(item, "release_revision", "") or "").strip(),
                )
                for item in self._source_mods
            }
            if len(contexts) > 1:
                self._release_crc = self._release_region = self._release_revision = ""
        self._release_context_override = False
        self._conflicts = conflicts or {}
        self._records = []
        self._filtered_records = []
        self._visible_records = []
        self._truncated = False
        self._page = 0
        self._page_size = 200
        self._cache = OrderedDict()
        self._failed_paths = set()
        self._workers = {}
        self._task_paths = {}
        self._pending_paths = set()
        self._next_token = 0
        self._scan_token = -1
        self._scan_complete = False
        self._selected_path = ""
        self._closed = False
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)
        self.setWindowTitle(f"Textures — {mod.name}")
        self.resize(1040, 680)
        self.setMinimumSize(680, 440)
        self._build()
        self.finished.connect(self._cancel_tasks)
        self._start_scan()

    def _build(self):
        root = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        self._search = QLineEdit()
        self._search.setPlaceholderText("Search filenames, names, categories, roles and LOD…")
        self._search.setClearButtonEnabled(True)
        self._search.setAccessibleName("Search textures in pack")
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(120)
        self._search_timer.timeout.connect(self._apply_filter)
        self._search.textChanged.connect(self._on_search_changed)
        toolbar.addWidget(self._search, 1)

        self._view = QComboBox()
        self._view.addItems(["Gallery", "Table"])
        self._view.setAccessibleName("Texture browser view")
        toolbar.addWidget(self._view)
        toolbar.addWidget(QLabel("Thumbnail size"))
        self._size = QSlider(Qt.Orientation.Horizontal)
        self._size.setRange(64, 224)
        self._size.setValue(128)
        self._size.setFixedWidth(120)
        self._size.setAccessibleName("Texture thumbnail size")
        self._size.valueChanged.connect(self._resize_thumbnails)
        toolbar.addWidget(self._size)
        root.addLayout(toolbar)

        release_row = QHBoxLayout()
        release_row.addWidget(QLabel(
            "Per-pack release identity (user override applies to all):"
            if self._source_mods else
            "Release identity (user-supplied; not runtime-detected):"
        ))
        self._release_edit = QLineEdit(self._release_crc)
        self._release_edit.setPlaceholderText("8 hex digits, or blank if unknown")
        self._release_edit.setAccessibleName("User-supplied release CRC, not detected")
        self._release_edit.setMaxLength(8)
        self._release_edit.editingFinished.connect(self._release_context_changed)
        release_row.addWidget(self._release_edit)
        self._region_edit = QLineEdit(self._release_region)
        self._region_edit.setPlaceholderText("Region (optional)")
        self._region_edit.setAccessibleName("User-supplied release region, not detected")
        self._region_edit.setMaxLength(128)
        self._region_edit.editingFinished.connect(self._release_context_changed)
        release_row.addWidget(self._region_edit)
        self._revision_edit = QLineEdit(self._release_revision)
        self._revision_edit.setPlaceholderText("Revision (optional)")
        self._revision_edit.setAccessibleName("User-supplied release revision, not detected")
        self._revision_edit.setMaxLength(128)
        self._revision_edit.editingFinished.connect(self._release_context_changed)
        release_row.addWidget(self._revision_edit)
        self._release_status = QLabel("")
        if self._source_mods:
            self._release_status.setText(
                "Each pack uses its own saved identity; entered values override all packs."
            )
        release_row.addWidget(self._release_status, 1)
        root.addLayout(release_row)

        scopes = QHBoxLayout()
        scopes.addWidget(QLabel("Collection:"))
        self._entity_scope = QComboBox()
        self._category_scope = QComboBox()
        self._lod_scope = QComboBox()
        for combo, label in ((self._entity_scope, "Entity"),
                             (self._category_scope, "Category"),
                             (self._lod_scope, "LOD family")):
            combo.setAccessibleName(f"{label} collection scope")
            combo.currentIndexChanged.connect(self._scope_changed)
            scopes.addWidget(combo)
        root.addLayout(scopes)
        manifests = QHBoxLayout()
        manifests.addWidget(QLabel("Offline metadata:"))
        self._import_manifest = QPushButton("Import manifest…")
        self._import_manifest.setAccessibleName("Import offline texture metadata manifest")
        self._import_manifest.clicked.connect(self._choose_manifest)
        self._refresh_manifest = QPushButton("Refresh library")
        self._refresh_manifest.setAccessibleName("Refresh offline texture metadata library")
        self._refresh_manifest.clicked.connect(lambda: self._manifest_action("refresh"))
        self._remove_manifest = QPushButton("Remove manifest…")
        self._remove_manifest.setAccessibleName("Remove offline texture metadata manifest")
        self._remove_manifest.clicked.connect(lambda: self._manifest_action("list"))
        for button in (self._import_manifest, self._refresh_manifest, self._remove_manifest):
            button.setEnabled(False)
            manifests.addWidget(button)
        manifests.addStretch()
        root.addLayout(manifests)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._gallery = QListWidget()
        self._gallery.setViewMode(QListWidget.ViewMode.IconMode)
        self._gallery.setResizeMode(QListWidget.ResizeMode.Adjust)
        self._gallery.setMovement(QListWidget.Movement.Static)
        self._gallery.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self._gallery.setWordWrap(True)
        self._gallery.setSpacing(8)
        self._gallery.currentItemChanged.connect(self._gallery_selection_changed)
        self._gallery.verticalScrollBar().valueChanged.connect(self._schedule_visible_thumbnails)

        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(
            ["Texture ID / file", "Size", "Dimensions", "Format", "Alpha", "Conflict"]
        )
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)
        for column, width in enumerate((150, 70, 92, 60, 58, 110)):
            self._table.setColumnWidth(column, width)
        self._table.currentCellChanged.connect(self._table_selection_changed)
        self._table.verticalScrollBar().valueChanged.connect(self._schedule_visible_thumbnails)

        self._stack = QStackedWidget()
        self._stack.addWidget(self._gallery)
        self._stack.addWidget(self._table)
        self._view.currentIndexChanged.connect(self._stack.setCurrentIndex)
        splitter.addWidget(self._stack)

        preview = QWidget()
        preview_layout = QVBoxLayout(preview)
        preview_layout.setContentsMargins(8, 0, 0, 0)
        self._preview_title = QLabel("Select a texture")
        self._preview_title.setWordWrap(True)
        self._preview_title.setStyleSheet("font-weight:bold; font-size:14px;")
        preview_layout.addWidget(self._preview_title)
        self._preview_grid = QGridLayout()
        self._replacement_title = QLabel("Installed replacement")
        self._comparison = QComboBox()
        self._comparison.setAccessibleName("Compare texture with")
        self._comparison.setToolTip(
            "Compare the original dump or any enabled competing pack. "
            "Choose a pack here before applying an individual or collection preference."
        )
        self._comparison.currentIndexChanged.connect(self._show_selected)
        self._preview_grid.addWidget(self._replacement_title, 0, 0)
        self._preview_grid.addWidget(self._comparison, 0, 1)
        self._replacement = self._preview_label("Replacement")
        self._original = self._preview_label("Original dump unavailable")
        self._preview_grid.addWidget(self._replacement, 1, 0)
        self._preview_grid.addWidget(self._original, 1, 1)
        preview_layout.addLayout(self._preview_grid)
        self._metadata = QLabel("Texture dimensions, format, transparency and file size appear here.")
        self._metadata.setWordWrap(True)
        self._metadata.setTextFormat(Qt.TextFormat.PlainText)
        preview_layout.addWidget(self._metadata)
        self._claims = QLabel("No attributed metadata available.")
        self._claims.setWordWrap(True)
        self._claims.setTextFormat(Qt.TextFormat.PlainText)
        preview_layout.addWidget(self._claims)
        self._conflict_label = QLabel("")
        self._conflict_label.setWordWrap(True)
        self._conflict_label.setTextFormat(Qt.TextFormat.PlainText)
        self._conflict_label.setStyleSheet("color:#ffb060;")
        preview_layout.addWidget(self._conflict_label)
        decision_row = QHBoxLayout()
        self._choose_winner = QPushButton("Use comparison pack")
        self._choose_winner.clicked.connect(self._apply_texture_winner)
        self._reset_winner = QPushButton("Reset to priority")
        self._reset_winner.clicked.connect(self._reset_texture_winner)
        decision_row.addWidget(self._choose_winner)
        decision_row.addWidget(self._reset_winner)
        preview_layout.addLayout(decision_row)
        self._choose_collection = QPushButton("Use comparison pack for collection")
        self._choose_collection.setToolTip(
            "Apply to the selected metadata collection across all pages, preserving existing individual choices."
        )
        self._choose_collection.clicked.connect(self._apply_collection_winner)
        self._choose_collection.setEnabled(False)
        preview_layout.addWidget(self._choose_collection)
        self._add_dynamic_rule = QPushButton("Add dynamic rule for comparison pack…")
        self._add_dynamic_rule.clicked.connect(self._add_rule_from_scope)
        self._add_dynamic_rule.setEnabled(False)
        preview_layout.addWidget(self._add_dynamic_rule)
        self._manage_dynamic_rules = QPushButton("Manage dynamic profile rules…")
        self._manage_dynamic_rules.setEnabled(bool(
            self.manager and hasattr(self.manager, "preview_dynamic_texture_rules")
        ))
        self._manage_dynamic_rules.clicked.connect(lambda: self._open_dynamic_rules())
        preview_layout.addWidget(self._manage_dynamic_rules)
        self._collection_progress = QLabel("")
        self._collection_progress.setWordWrap(True)
        preview_layout.addWidget(self._collection_progress)
        preview_layout.addStretch()
        splitter.addWidget(preview)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)

        self._status = QLabel("Scanning texture pack…")
        page_row = QHBoxLayout()
        page_row.addWidget(self._status, 1)
        self._previous_page = QPushButton("← Previous")
        self._previous_page.clicked.connect(self._go_previous_page)
        page_row.addWidget(self._previous_page)
        self._page_status = QLabel("")
        page_row.addWidget(self._page_status)
        self._next_page = QPushButton("Next →")
        self._next_page.clicked.connect(self._go_next_page)
        page_row.addWidget(self._next_page)
        root.addLayout(page_row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self._rebuild_scopes()

    @staticmethod
    def _preview_label(text):
        return _ImagePreview(text)

    def _start_scan(self):
        sources = tuple((
            item.id, item.path, getattr(item, "release_crc", ""),
            getattr(item, "release_region", ""), getattr(item, "release_revision", ""),
        ) for item in self._source_mods)
        self._scan_token = self._submit(
            "scan", sources if sources else self.mod.path,
        )

    def _submit(self, kind, value, size=_IMAGE_SIZE):
        self._next_token += 1
        token = self._next_token
        worker = _TextureTask(token, kind, value, size)
        worker.signals.finished.connect(self._task_finished)
        self._workers[token] = worker
        (_decision_pool() if kind.startswith(("collection", "dynamic")) else self._pool).start(worker)
        return token

    def _open_dynamic_rules(self, *, preview=True):
        if self._decision_token != -1 or self._manifest_token != -1:
            return None
        if self._rules_dialog is None:
            self._rules_dialog = _DynamicRulesDialog(self, preview=preview)
        elif not self._rules_dialog.isVisible() and self._rules_dialog.rules == self._rules_dialog.baseline:
            self._rules_dialog.reload(preview=preview)
        self._rules_dialog.show()
        self._rules_dialog.raise_()
        return self._rules_dialog

    def _add_rule_from_scope(self):
        provider_id = self._comparison.currentData(Qt.ItemDataRole.UserRole + 1)
        scopes = [(kind, combo.currentData(), combo.currentText()) for kind, combo in (
            ("entity", self._entity_scope), ("category", self._category_scope),
            ("lod_family", self._lod_scope),
        ) if combo.currentData()]
        if not provider_id or not scopes:
            return
        if not re.fullmatch(r"[A-Z]{4}-[0-9]{5}", self._serial):
            QMessageBox.warning(self, "Game serial required",
                                "Select a pack with a valid game serial before adding a rule.")
            return
        if self._release_edit.text().strip().upper() != self._release_crc:
            QMessageBox.warning(self, "Release context changed",
                                "Finish editing the release CRC and wait for metadata to refresh.")
            return
        selected = 0
        if len(scopes) > 1:
            labels = [f"{kind}: {label}" for kind, _scope, label in scopes]
            choice, accepted = QInputDialog.getItem(
                self, "Choose rule scope", "Create a rule for:", labels, 0, False
            )
            if not accepted:
                return
            selected = labels.index(choice)
        if not scopes[selected][1][0]:
            QMessageBox.warning(self, "Manifest required",
                                "Dynamic rules require an identified offline metadata manifest.")
            return
        dialog = self._open_dynamic_rules(preview=False)
        if dialog:
            kind, scope, _label = scopes[selected]
            dialog.add_scope(kind, scope, provider_id)
            dialog.preview()

    def _start_dynamic(self, dialog, kind, rules, plan, apply):
        self._decision_phase = kind
        self._decision_context = (dialog, apply)
        self._decision_token = self._submit(kind, (
            self.manager, self.config, self._metadata_provider, dialog.name,
            deepcopy(dialog.baseline), deepcopy(rules), plan,
        ))
        self._set_manifest_controls(False)
        self._show_selected()

    @pyqtSlot(int, object, str)
    def _task_finished(self, token, result, error):
        self._workers.pop(token, None)
        if self._closed:
            return
        if token == self._decision_token:
            if self._decision_phase.startswith("dynamic"):
                kind = self._decision_phase
                dialog, apply = self._decision_context
                self._decision_token = -1
                self._decision_phase = ""
                self._decision_context = None
                self._set_manifest_controls(self._metadata_done)
                self._show_selected()
                dialog.finished_task(kind, result, error, apply and dialog.isVisible())
                return
            if self._decision_phase == "prepare" and not error:
                keys, skipped = result
                provider_id, provider_name = self._decision_context
                if keys:
                    answer = QMessageBox.question(
                        self, "Preview collection winner change",
                        f"Prefer {provider_name} for {len(keys)} applicable texture(s) in this collection "
                        "across all pages? Search text does not limit the collection.\n\n"
                        f"{skipped} texture(s) are not applicable. Existing individual choices will be preserved.",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No,
                    )
                    if answer == QMessageBox.StandardButton.Yes and not self._closed:
                        self._decision_phase = "deploy"
                        self._decision_token = self._submit(
                            "collection", (self.manager, keys, provider_id, self.config)
                        )
                        self._collection_progress.setText(
                            "Applying collection preference in the background. Closing will not cancel it."
                        )
                        return
                else:
                    QMessageBox.information(
                        self, "No applicable texture decisions",
                        "The comparison pack does not compete for any texture in this collection.",
                    )
                self._decision_token = -1
                self._decision_phase = ""
                self._decision_context = None
                self._collection_progress.clear()
                self._set_manifest_controls(self._metadata_done)
                self._show_selected()
                return
            self._decision_token = -1
            self._decision_phase = ""
            self._decision_context = None
            self._collection_progress.clear()
            self._set_manifest_controls(self._metadata_done)
            self._show_selected()
            self._refresh_conflict_cells()
            if error:
                QMessageBox.warning(self, "Collection decision not completed", error)
            else:
                count, warnings, requested, skipped = result
                skipped_text = str(skipped) if skipped is not None else "unavailable"
                summary = (
                    f"Applicable texture keys requested: {requested}\n"
                    f"Exception-skipped keys (current saved choices snapshot): {skipped_text}\n"
                    f"Reconciled providers: {count}"
                )
                if warnings:
                    QMessageBox.warning(self, "Collection preference saved with deployment warnings",
                                        summary + "\n\n" + "\n".join(warnings))
                else:
                    QMessageBox.information(
                        self, "Collection preference applied",
                        summary,
                    )
            return
        if token == self._scan_token:
            if error:
                logger.warning("Could not scan texture pack %s: %s", self.mod.path, error)
                self._status.setText(f"Could not scan this pack: {error}")
                return
            self._records, truncated = result
            self._scan_complete = True
            self._truncated = truncated
            self._apply_filter()
            self._start_metadata_batch()
            return
        if token == self._metadata_token:
            self._metadata_token = -1
            if self._batch_generation != self._metadata_generation:
                self._start_metadata_batch()
                return
            if error:
                logger.warning("Texture metadata lookup failed: %s", error)
            records_by_path = {record.path: record for record in self._records}
            for path, claims in result or ():
                self._metadata_claims[path] = self._validated_claims(
                    claims, records_by_path.get(path),
                )
            self._start_metadata_batch()
            return
        if token == self._index_token:
            self._index_token = -1
            if self._index_generation != self._metadata_generation:
                self._start_metadata_batch()
                return
            if error:
                logger.warning("Could not index texture metadata: %s", error)
                self._search_index, self._group_index, self._category_labels, self._lod_labels = {}, {}, {}, {}
            else:
                self._search_index, self._group_index, self._category_labels, self._lod_labels = result
            self._metadata_done = True
            self._set_manifest_controls(True)
            self._rebuild_scopes()
            self._apply_filter()
            if (self._rules_dialog is None and self.manager
                    and hasattr(self.manager, "preview_dynamic_texture_rules")
                    and self._decision_token == -1):
                self._rules_dialog = _DynamicRulesDialog(self)
            elif self._rules_dialog:
                self._rules_dialog.preview()
            return
        if token == self._manifest_token:
            self._manifest_token = -1
            if error:
                QMessageBox.warning(self, "Offline metadata library", error)
                self._set_manifest_controls(True)
                return
            operation, self._metadata_provider, outcome = result
            if operation == "list":
                if not outcome:
                    QMessageBox.information(self, "Offline metadata library", "No imported manifests.")
                    self._set_manifest_controls(True)
                    return
                manifest_id, accepted = QInputDialog.getItem(
                    self, "Remove offline manifest", "Imported manifest:", list(outcome), 0, False
                )
                if accepted and QMessageBox.question(
                    self, "Remove offline manifest",
                    f"Remove {manifest_id} from the persistent offline library?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                ) == QMessageBox.StandardButton.Yes:
                    self._manifest_action("remove", manifest_id)
                else:
                    self._set_manifest_controls(True)
                return
            if operation == "import":
                QMessageBox.information(self, "Offline metadata library",
                                        f"Imported manifest: {outcome}")
            elif operation == "remove" and not outcome:
                QMessageBox.information(self, "Offline metadata library",
                                        "The manifest was already absent.")
            self._metadata_claims.clear()
            self._search_index.clear()
            self._group_index.clear()
            self._category_labels.clear()
            self._lod_labels.clear()
            self._lod_labels.clear()
            self._metadata_offset = 0
            self._metadata_done = False
            if self._rules_dialog:
                self._rules_dialog.results.setPlainText(
                    "Metadata changed; evaluation needs refresh before applying."
                )
            self._rebuild_scopes()
            self._apply_filter()
            self._start_metadata_batch()
            return
        if isinstance(result, tuple) and len(result) == 4 and isinstance(result[0], QImage):
            image_data = result
            path = self._task_paths.pop(token, "")
            self._pending_paths.discard(path)
            if path:
                self._cache[path] = image_data
                self._cache.move_to_end(path)
                while len(self._cache) > _THUMBNAIL_CACHE_LIMIT:
                    self._cache.popitem(last=False)
                self._update_items_for_path(path, image_data[0])
                if path == self._selected_path or path == self._comparison.currentData():
                    self._show_selected()
        else:
            path = self._task_paths.pop(token, "")
            self._pending_paths.discard(path)
            if path:
                self._failed_paths.add(path)
                self._update_failed_items(path)
                if path == self._selected_path or path == self._comparison.currentData():
                    self._show_selected()
        self._schedule_visible_thumbnails()

    def _on_search_changed(self, *_):
        self._page = 0
        self._search_timer.start()

    def _release_context_changed(self):
        if self._decision_token != -1 or self._manifest_token != -1:
            self._release_edit.setText(self._release_crc)
            self._region_edit.setText(self._release_region)
            self._revision_edit.setText(self._release_revision)
            return
        crc = self._release_edit.text().strip().upper()
        region = self._region_edit.text().strip()
        revision = self._revision_edit.text().strip()
        if crc and not re.fullmatch(r"[0-9A-F]{8}", crc):
            self._release_status.setText("Enter exactly 8 hexadecimal digits; previous context remains active.")
            self._release_edit.setText(self._release_crc)
            return
        if any(ord(char) < 32 or ord(char) == 127 for char in region + revision):
            self._release_status.setText("Region and revision cannot contain control characters.")
            self._region_edit.setText(self._release_region)
            self._revision_edit.setText(self._release_revision)
            return
        self._release_edit.setText(crc)
        self._region_edit.setText(region)
        self._revision_edit.setText(revision)
        self._release_status.setText(
            "User-supplied; not emulator-confirmed."
            if crc or region or revision else ""
        )
        if (crc, region, revision) == (
            self._release_crc, self._release_region, self._release_revision
        ):
            return
        self._release_context_override = True
        self._release_crc, self._release_region, self._release_revision = (
            crc, region, revision
        )
        self._metadata_generation += 1
        self._metadata_offset = 0
        self._metadata_done = False
        self._metadata_claims.clear()
        self._search_index.clear()
        self._group_index.clear()
        self._category_labels.clear()
        self._set_manifest_controls(False)
        self._rebuild_scopes()
        self._apply_filter()
        if self._metadata_token == -1 and self._index_token == -1 and self._manifest_token == -1:
            self._start_metadata_batch()

    def _start_metadata_batch(self):
        if self._closed or not self._scan_complete:
            return
        if self._metadata_provider is None and self._default_metadata_provider:
            self._manifest_action("refresh")
            return
        if not self._serial or self._metadata_offset >= len(self._records):
            self._index_generation = self._metadata_generation
            index_release_crc = (
                self._release_crc
                if not self._source_mods or self._release_context_override else ""
            )
            self._index_token = self._submit(
                "index", (tuple(self._records), dict(self._metadata_claims), index_release_crc)
            )
            return
        from src.core.texture_metadata_provider import TextureMetadataQuery
        records = self._records[self._metadata_offset:self._metadata_offset + _METADATA_BATCH_SIZE]
        self._metadata_offset += len(records)
        queries = [
            (record.path, TextureMetadataQuery(
                self._serial, record.name,
                self._release_crc if self._release_context_override or not self._source_mods
                else record.release_crc,
                self._release_region if self._release_context_override or not self._source_mods
                else record.release_region,
                self._release_revision if self._release_context_override or not self._source_mods
                else record.release_revision,
            ))
            for record in records
        ]
        self._batch_generation = self._metadata_generation
        self._metadata_token = self._submit("metadata", (self._metadata_provider, queries))

    def _set_manifest_controls(self, enabled):
        for button in (self._import_manifest, self._refresh_manifest, self._remove_manifest):
            button.setEnabled(enabled and self._decision_token == -1)
        for field in (self._release_edit, self._region_edit, self._revision_edit):
            field.setEnabled(self._decision_token == -1 and self._manifest_token == -1)
        if enabled and self._selected_path:
            self._show_selected()

    def _choose_manifest(self):
        if self._decision_token != -1:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Import PortableManifest v1", "", "JSON manifests (*.json);;All files (*)"
        )
        if path:
            self._manifest_action("import", path)

    def _manifest_action(self, operation, argument=""):
        if (self._manifest_token != -1 or self._metadata_token != -1
                or self._index_token != -1 or self._decision_token != -1):
            return
        if not self._default_metadata_provider and operation != "refresh" and not hasattr(self._metadata_provider, {
            "import": "import_manifest", "remove": "remove_manifest", "list": "list_manifest_ids"
        }[operation]):
            QMessageBox.information(self, "Offline metadata library",
                                    "This metadata provider does not support manifest management.")
            return
        self._set_manifest_controls(False)
        self._choose_collection.setEnabled(False)
        self._add_dynamic_rule.setEnabled(False)
        self._manifest_token = self._submit("manifest", (
            operation, self._metadata_provider, self._default_metadata_provider, argument
        ))
        self._release_edit.setEnabled(False)
        if self._selected_path:
            self._show_selected()

    def _validated_claims(self, claims, record=None):
        valid = []
        per_pack_context = bool(
            record is not None and self._source_mods and not self._release_context_override
        )
        release_crc = record.release_crc if per_pack_context else self._release_crc
        release_region = record.release_region if per_pack_context else self._release_region
        release_revision = record.release_revision if per_pack_context else self._release_revision
        for claim in claims:
            serial = str(getattr(claim, "game_serial", "") or "").strip().upper()
            crc = str(getattr(claim, "release_crc", "") or "").strip().upper()
            region = str(getattr(claim, "release_region", "") or "").strip().casefold()
            revision = str(getattr(claim, "release_revision", "") or "").strip().casefold()
            if (
                serial != self._serial
                or (release_crc and crc and crc != release_crc)
                or (release_region and region and region != release_region.casefold())
                or (release_revision and revision and revision != release_revision.casefold())
            ):
                continue
            valid.append(claim)
        return tuple(valid)

    def _collection_groups(self, record):
        return self._group_index.get(record.path, ())

    def _rebuild_scopes(self):
        groups = [group for record in self._records
                  for group in self._collection_groups(record)]
        combos = (self._entity_scope, self._category_scope, self._lod_scope)
        previous = [combo.currentData() or "" for combo in combos]
        for index, combo in enumerate(combos):
            choices = sorted({
                value for group in groups for value in group[index]
                if all(not previous[i] or previous[i] in group[i] for i in range(index))
            }, key=lambda value: (
                (self._category_labels.get(value, value[1]) if index == 1
                 else self._lod_labels.get(value, value[1]) if index == 2
                 else value[1]).casefold(), value[0].casefold()
            ))
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(("All entities", "All categories", "All LOD families")[index], "")
            for choice in choices:
                namespace, value = choice
                if index == 1:
                    value = self._category_labels.get(choice, value)
                elif index == 2:
                    value = self._lod_labels.get(choice, value)
                combo.addItem(f"{value} ({namespace})" if namespace else value, choice)
            selected = next((i for i in range(combo.count())
                             if combo.itemData(i) == previous[index]), 0)
            combo.setCurrentIndex(max(0, selected))
            previous[index] = combo.currentData() or ""
            combo.blockSignals(False)

    def _scope_changed(self, *_):
        self._page = 0
        self._rebuild_scopes()
        self._apply_filter()

    def _has_scope(self):
        return any(combo.currentData() for combo in (
            self._entity_scope, self._category_scope, self._lod_scope
        ))

    def _matches_scope(self, record, scopes=None):
        if scopes is None:
            scopes = tuple(combo.currentData() for combo in
                           (self._entity_scope, self._category_scope, self._lod_scope))
        if not any(scopes):
            return True
        return any(all(
            not scope or scope in group[index] for index, scope in enumerate(scopes)
        ) for group in self._collection_groups(record))

    def _search_text(self, record):
        return self._search_index.get(record.path, record.name.casefold())

    def _claims_text(self, record):
        claims = self._metadata_claims.get(record.path, ())
        if not claims:
            return ("No attributed metadata available." if self._metadata_done
                    else "Looking up offline metadata…")
        lines = []
        for claim in claims:
            details = [str(getattr(claim, "name", "") or "Unnamed claim")]
            for field, label in (("description", "Description"), ("entity_id", "Entity"),
                                 ("entity_name", "Entity name"), ("category", "Category"),
                                 ("category_name", "Category name"), ("role", "Role"),
                                 ("role_name", "Role name"),
                                 ("lod_family", "LOD family"),
                                 ("lod_family_name", "LOD family name"),
                                 ("relationships", "Relationships"),
                                 ("category_parents", "Category parents"),
                                 ("entity_relationships", "Entity relationships"),
                                 ("game_name", "Game title"), ("game_serial", "Game"),
                                 ("release_crc", "Release CRC"),
                                 ("release_region", "Release region"),
                                 ("release_revision", "Release revision")):
                value = getattr(claim, field, "")
                if value:
                    if field in ("relationships", "category_parents", "entity_relationships"):
                        value = ", ".join(value)
                    details.append(f"{label}: {value}")
            details.append(f"Provenance: {getattr(claim, 'provenance', '') or 'Not specified'}")
            details.append(f"Source: {getattr(claim, 'source_reference', '') or 'Not specified'}")
            if getattr(claim, "ambiguous", False) or (
                not self._release_crc and getattr(claim, "release_crc", "")
            ) or (
                not self._release_region and getattr(claim, "release_region", "")
            ) or (
                not self._release_revision and getattr(claim, "release_revision", "")
            ):
                details.append("Ambiguous: conflicting claims or release identity is incomplete; not used for collections.")
            lines.append("\n".join(details))
        if len(claims) > 1 and not self._collection_groups(record):
            lines.append("Claims are ambiguous; no collection grouping was inferred.")
        return "\n\n".join(lines)

    def _apply_filter(self):
        query = self._search.text().strip().casefold()
        selected = self._selected_path
        scopes = tuple(combo.currentData() for combo in
                       (self._entity_scope, self._category_scope, self._lod_scope))
        self._filtered_records = [
            record for record in self._records
            if self._matches_scope(record, scopes) and (
                not query or query in self._search_text(record)
            )
        ]
        page_count = max(1, (len(self._filtered_records) + self._page_size - 1) // self._page_size)
        self._page = min(self._page, page_count - 1)
        start = self._page * self._page_size
        self._visible_records = self._filtered_records[start:start + self._page_size]
        self._gallery.clear()
        self._table.setRowCount(0)
        for record in self._visible_records:
            cached = self._cache.get(record.path)
            failed = record.path in self._failed_paths
            gallery_item = QListWidgetItem(
                QIcon(self._pixmap_for(cached[0])) if cached else QIcon(),
                record.name,
            )
            gallery_item.setData(Qt.ItemDataRole.UserRole, record.path)
            gallery_item.setToolTip(f"{record.name}\n{self._format_size(record.size)}")
            if failed:
                gallery_item.setToolTip(
                    f"{record.name}\n{self._format_size(record.size)}\nPreview unavailable."
                )
            self._gallery.addItem(gallery_item)

            row = self._table.rowCount()
            self._table.insertRow(row)
            file_item = QTableWidgetItem(record.name)
            file_item.setData(Qt.ItemDataRole.UserRole, record.path)
            if cached:
                file_item.setIcon(QIcon(self._pixmap_for(cached[0])))
            self._table.setItem(row, 0, file_item)
            self._table.setItem(row, 1, QTableWidgetItem(self._format_size(record.size)))
            details = cached[1:] if cached else (
                ("Unreadable", "Unsupported", "—")
                if failed else ("Loading…", "—", "—")
            )
            self._table.setItem(row, 2, QTableWidgetItem(details[0]))
            self._table.setItem(row, 3, QTableWidgetItem(details[1]))
            self._table.setItem(row, 4, QTableWidgetItem(
                "Yes" if cached and details[2] else "No" if cached else "—"
            ))
            self._table.setItem(row, 5, QTableWidgetItem(
                self._conflict_table_label(record)
            ))
        total = len(self._filtered_records)
        if self._records:
            if total:
                end = min(start + len(self._visible_records), total)
                self._status.setText(
                    f"Showing {start + 1:,}–{end:,} of {total:,} matching textures"
                    + (" (scan capped at 50,000 files)" if self._truncated else "")
                )
            else:
                self._status.setText("No textures match this search.")
        else:
            self._status.setText("No supported texture images found.")
        self._page_status.setText(f"Page {self._page + 1} of {page_count}")
        self._previous_page.setEnabled(self._page > 0)
        self._next_page.setEnabled(self._page + 1 < page_count)
        if selected and any(record.path == selected for record in self._visible_records):
            self._select_path(selected)
        else:
            self._selected_path = ""
            self._preview_title.setText("Select a texture")
            self._metadata.setText("Texture dimensions, format, transparency and file size appear here.")
            self._claims.setText("No attributed metadata available.")
            self._choose_collection.setEnabled(False)
            self._choose_winner.setEnabled(False)
            self._reset_winner.setEnabled(False)
            self._replacement.clear()
            self._replacement.setText("Replacement")
            self._original.clear()
            self._original.setText("Original dump unavailable")
            self._conflict_label.clear()
        self._schedule_visible_thumbnails()

    def _go_previous_page(self):
        if self._page > 0:
            self._page -= 1
            self._apply_filter()

    def _go_next_page(self):
        if (self._page + 1) * self._page_size < len(self._filtered_records):
            self._page += 1
            self._apply_filter()

    @staticmethod
    def _format_size(size):
        if size < 1024:
            return f"{size} B"
        if size < 1024 ** 2:
            return f"{size / 1024:.1f} KB"
        if size < 1024 ** 3:
            return f"{size / 1024 ** 2:.1f} MB"
        return f"{size / 1024 ** 3:.2f} GB"

    @staticmethod
    def _pixmap_for(image):
        return QPixmap.fromImage(image)

    def _resize_thumbnails(self, value):
        self._gallery.setIconSize(QSize(value, value))
        self._gallery.setGridSize(QSize(value + 42, value + 56))
        self._schedule_visible_thumbnails()

    def _gallery_selection_changed(self, current, _previous):
        if current:
            self._select_path(current.data(Qt.ItemDataRole.UserRole))

    def _table_selection_changed(self, row, _column, _previous_row, _previous_column):
        item = self._table.item(row, 0) if row >= 0 else None
        if item:
            self._select_path(item.data(Qt.ItemDataRole.UserRole))

    def _select_path(self, path):
        previous_comparison = self._comparison.currentData() if path == self._selected_path else None
        self._selected_path = path or ""
        record = next((item for item in self._records if item.path == self._selected_path), None)
        self._comparison.blockSignals(True)
        self._comparison.clear()
        original = self._original_dump(record) if record else ""
        self._comparison.addItem("Original dump" if original else "Original dump unavailable", original)
        for provider_id, name, priority, source in self._providers(record):
            if provider_id != self.mod.id:
                self._comparison.addItem(f"{name} · priority {priority}", source)
                self._comparison.setItemData(
                    self._comparison.count() - 1, provider_id, Qt.ItemDataRole.UserRole + 1
                )
        if previous_comparison:
            index = self._comparison.findData(previous_comparison)
            if index >= 0:
                self._comparison.setCurrentIndex(index)
        self._comparison.blockSignals(False)
        self._show_selected()
        self._schedule_visible_thumbnails()

    def _show_selected(self, *_):
        record = next((item for item in self._records if item.path == self._selected_path), None)
        if not record:
            return
        self._preview_title.setText(record.name)
        self._claims.setText(self._claims_text(record))
        conflict = self._conflict_status(record)
        self._conflict_label.setText(conflict)
        providers = self._providers(record)
        key = self._conflict_key(record)
        selected_keys = [
            self._conflict_key(item) for item in self._selected_records_for_decision()
        ]
        saved_winner = self.manager.get_texture_winner(key) if self.manager and key else None
        busy = self._decision_token != -1 or self._manifest_token != -1
        self._choose_winner.setEnabled(
            bool(not busy and self.manager and len(providers) > 1
                 and self._comparison.currentData(Qt.ItemDataRole.UserRole + 1))
        )
        self._reset_winner.setEnabled(bool(not busy and self.manager and any(
            self.manager.get_texture_winner(item_key) for item_key in selected_keys if item_key
        )))
        self._choose_collection.setEnabled(bool(
            not busy and self.manager and self._metadata_done and self._has_scope()
            and self._comparison.currentData(Qt.ItemDataRole.UserRole + 1)
        ))
        self._add_dynamic_rule.setEnabled(bool(
            not busy and self.manager and hasattr(self.manager, "preview_dynamic_texture_rules")
            and self._metadata_done and self._has_scope()
            and self._comparison.currentData(Qt.ItemDataRole.UserRole + 1)
        ))
        cached = self._cache.get(record.path)
        if cached:
            image, dimensions, fmt, has_alpha = cached
            self._replacement.setPixmap(self._pixmap_for(image).scaled(
                230, 190, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))
            self._replacement.setText("")
            self._metadata.setText(
                f"{dimensions} • {fmt} • "
                f"{'Alpha channel' if has_alpha else 'No alpha channel'} • "
                f"{self._format_size(record.size)}"
            )
        else:
            if record.path in self._failed_paths:
                self._replacement.setText("Preview unavailable")
                self._metadata.setText(
                    f"File size: {self._format_size(record.size)} • "
                    "Image is unreadable or unsupported."
                )
            else:
                self._replacement.setText("Loading replacement preview…")
                self._metadata.setText(f"File size: {self._format_size(record.size)} • Loading image metadata…")
                self._request_thumbnail(record.path)
        original = self._comparison.currentData() or ""
        if original:
            original_data = self._cache.get(original)
            if original_data:
                self._original.setPixmap(self._pixmap_for(original_data[0]).scaled(
                    230, 190, Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                ))
                self._original.setText("")
            else:
                if original in self._failed_paths:
                    self._original.setText("Comparison preview unavailable")
                else:
                    self._original.setText("Loading comparison preview…")
                    self._request_thumbnail(original)
        else:
            self._original.clear()
            self._original.setText("Original dump unavailable")

    def _original_dump(self, record):
        serial = getattr(self.mod, "game_id", "")
        root = getattr(self.config, "textures_path", "") if self.config else ""
        if not serial or not root:
            return ""
        try:
            from src.core.game_registry import is_valid_serial
            if not is_valid_serial(serial):
                return ""
            from src.core.pcsx2_layout import get_texture_dumps_path
            path = Path(get_texture_dumps_path(root, serial)) / record.name
            return str(path) if path.is_file() and not path.is_symlink() else ""
        except (OSError, ValueError):
            return ""

    def _providers(self, record):
        if record is None:
            return []
        key = self._conflict_key(record)
        return self._conflicts.get(key, [])

    def _conflict_key(self, record):
        if record is None:
            return ""
        if record.conflict_key:
            return record.conflict_key
        try:
            root = Path(self.mod.path)
            return Path(record.path).relative_to(root).as_posix() if root.is_dir() else record.name
        except ValueError:
            return ""

    def _selected_records_for_decision(self):
        selected_paths = set()
        if self._stack.currentIndex() == 0:
            selected_paths.update(
                item.data(Qt.ItemDataRole.UserRole) for item in self._gallery.selectedItems()
            )
        else:
            selected_paths.update(
                item.data(Qt.ItemDataRole.UserRole)
                for item in self._table.selectedItems() if item.column() == 0
            )
        return [
            record for record in self._records
            if record.path in selected_paths
        ]

    def _conflict_status(self, record):
        providers = self._providers(record)
        key = self._conflict_key(record)
        saved = self.manager.get_texture_winner(key) if self.manager and key else None
        if not saved:
            if len(providers) < 2:
                return ""
        else:
            saved_mod = self.manager.db.get(saved)
            saved_source = (
                self.manager._texture_source(saved_mod, key)
                if saved_mod and saved_mod.enabled
                and not getattr(saved_mod, "discovered", False)
                and getattr(saved_mod, "author", "") != "Existing Installation"
                else None
            )
            if saved_source is None:
                label = saved_mod.name if saved_mod else saved
                return f"Unresolved manual preference: {label} unavailable · automatic priority fallback"
            winner = next((provider for provider in providers if provider[0] == saved), None)
            if winner:
                return f"Manual preference: {winner[1]} · {len(providers)} enabled providers"
            return f"Manual preference: {saved_mod.name} · no active competing provider"
        if len(providers) < 2:
            return ""
        leader = providers[0]
        role = "Priority leader" if leader[0] == self.mod.id else f"Priority leader: {leader[1]}"
        return f"Automatic priority winner: {role} · {len(providers)} enabled providers"

    def _apply_texture_winner(self):
        if self._decision_token != -1 or self._manifest_token != -1:
            return
        provider_id = self._comparison.currentData(Qt.ItemDataRole.UserRole + 1)
        provider = self.manager.db.get(provider_id) if self.manager and provider_id else None
        records = self._selected_records_for_decision()
        if not provider:
            return
        if not records:
            QMessageBox.information(self, "No textures selected", "Select one or more textures to change.")
            return
        choices = {}
        skipped = []
        for record in records:
            key = self._conflict_key(record)
            if len(self._providers(record)) < 2:
                skipped.append(key)
                continue
            source = self.manager._texture_source(provider, key)
            if source is not None:
                choices[key] = provider_id
            else:
                skipped.append(key)
        if not choices:
            QMessageBox.information(
                self, "No applicable texture decisions",
                "The selected provider does not compete for any selected texture.",
            )
            return
        preview = "\n".join(f"  {key} → {provider.name}" for key in list(choices)[:12])
        if len(choices) > 12:
            preview += f"\n  … and {len(choices) - 12} more"
        if skipped:
            preview += f"\n\n{len(skipped)} selected texture(s) are not provided by {provider.name} and will be skipped."
        answer = QMessageBox.question(
            self, "Preview texture winner change",
            f"Apply {provider.name} as the manual preference for {len(choices)} selected texture(s)?\n\n"
            f"{preview}\n\n"
            "This reconciles the selected texture files through the guarded PCSX2 deployment path.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            _count, warnings = self.manager.set_texture_winners(choices, self.config)
        except Exception as exc:
            self._show_selected()
            QMessageBox.warning(self, "Texture decision not completed", str(exc))
            return
        self._show_selected()
        self._refresh_conflict_cells()
        if warnings:
            QMessageBox.warning(
                self, "Texture preference saved with deployment warnings",
                "\n".join(warnings),
            )
        else:
            QMessageBox.information(
                self, "Texture winner applied",
                f"{len(choices)} selected texture(s) now prefer {provider.name}.",
            )

    def _apply_collection_winner(self):
        if (self._decision_token != -1 or self._manifest_token != -1
                or not self.manager or not self._metadata_done or not self._has_scope()):
            return
        provider_id = self._comparison.currentData(Qt.ItemDataRole.UserRole + 1)
        provider = self.manager.db.get(provider_id) if provider_id else None
        if not provider:
            return
        scopes = tuple(combo.currentData() for combo in
                       (self._entity_scope, self._category_scope, self._lod_scope))
        records = [record for record in self._records if self._matches_scope(record, scopes)]
        self._decision_phase = "prepare"
        self._decision_context = (provider_id, provider.name)
        self._decision_token = self._submit(
            "collection_prepare", (self.manager, provider, provider_id, self.mod.path,
                                   tuple((record.path, record.name, self._conflict_key(record))
                                         for record in records),
                                   self._conflicts)
        )
        self._collection_progress.setText("Preparing collection preference…")
        self._set_manifest_controls(False)
        self._show_selected()

    def _reset_texture_winner(self):
        if self._decision_token != -1 or self._manifest_token != -1 or not self.manager:
            return
        keys = [
            self._conflict_key(record)
            for record in self._selected_records_for_decision()
            if self._conflict_key(record)
            and self.manager.get_texture_winner(self._conflict_key(record))
        ]
        if not keys:
            QMessageBox.information(self, "No texture choices selected", "Select textures with saved choices to reset.")
            return
        answer = QMessageBox.question(
            self, "Reset texture winner",
            f"Remove manual choices for {len(keys)} selected texture(s) and deploy by mod priority?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            _count, warnings = self.manager.reset_texture_winners(keys, self.config)
        except Exception as exc:
            self._show_selected()
            QMessageBox.warning(self, "Texture decision not completed", str(exc))
            return
        self._show_selected()
        self._refresh_conflict_cells()
        if warnings:
            QMessageBox.warning(self, "Texture choice reset with deployment warnings", "\n".join(warnings))
        else:
            QMessageBox.information(self, "Texture winner reset", "Priority-based deployment is restored.")

    def _refresh_conflict_cells(self):
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item:
                record = next(
                    (entry for entry in self._visible_records
                     if entry.path == item.data(Qt.ItemDataRole.UserRole)),
                    None,
                )
                if record:
                    self._table.item(row, 5).setText(self._conflict_table_label(record))

    def _conflict_table_label(self, record):
        providers = self._providers(record)
        key = self._conflict_key(record)
        saved = self.manager.get_texture_winner(key) if self.manager and key else None
        if saved:
            mod = self.manager.db.get(saved)
            available = (
                mod and mod.enabled and not getattr(mod, "discovered", False)
                and getattr(mod, "author", "") != "Existing Installation"
                and self.manager._texture_source(mod, key) is not None
            )
            if not available:
                return "Unresolved choice"
            return "Manual preference"
        if len(providers) < 2:
            return "—"
        return "Priority leader" if providers[0][0] == self.mod.id else "Lower priority"

    def _schedule_visible_thumbnails(self, *_):
        if self._closed or len(self._pending_paths) >= _MAX_PENDING_THUMBNAILS:
            return
        if self._stack.currentIndex() == 0:
            visible = []
            viewport = self._gallery.viewport().rect()
            for index in range(self._gallery.count()):
                item = self._gallery.item(index)
                if self._gallery.visualItemRect(item).intersects(viewport):
                    visible.append(item.data(Qt.ItemDataRole.UserRole))
        else:
            visible = []
            viewport = self._table.viewport().rect()
            for row in range(self._table.rowCount()):
                item = self._table.item(row, 0)
                if item and self._table.visualItemRect(item).intersects(viewport):
                    visible.append(item.data(Qt.ItemDataRole.UserRole))
        candidates = visible[:_MAX_PENDING_THUMBNAILS]
        if self._selected_path:
            candidates.append(self._selected_path)
            original = self._comparison.currentData() or ""
            if original:
                candidates.append(original)
        for path in dict.fromkeys(candidates):
            if path and path not in self._cache and path not in self._pending_paths:
                self._request_thumbnail(path)
                if len(self._pending_paths) >= _MAX_PENDING_THUMBNAILS:
                    break

    def _request_thumbnail(self, path):
        if path in self._pending_paths or path in self._cache or path in self._failed_paths:
            return
        self._pending_paths.add(path)
        token = self._submit("thumbnail", path, _IMAGE_SIZE)
        self._task_paths[token] = path

    def _update_items_for_path(self, path, image):
        pixmap = self._pixmap_for(image)
        for index in range(self._gallery.count()):
            item = self._gallery.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == path:
                item.setIcon(QIcon(pixmap))
                break
        data = self._cache.get(path)
        if not data:
            return
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item and item.data(Qt.ItemDataRole.UserRole) == path:
                item.setIcon(QIcon(pixmap))
                self._table.item(row, 2).setText(data[1])
                self._table.item(row, 3).setText(data[2])
                self._table.item(row, 4).setText("Yes" if data[3] else "No")
                break

    def _update_failed_items(self, path):
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item and item.data(Qt.ItemDataRole.UserRole) == path:
                self._table.item(row, 2).setText("Unreadable")
                self._table.item(row, 3).setText("Unsupported")
                self._table.item(row, 4).setText("—")
                break

    def closeEvent(self, event):
        self._cancel_tasks()
        super().closeEvent(event)

    def _cancel_tasks(self, *_):
        self._closed = True
        for token, worker in self._workers.items():
            if token != self._decision_token:
                worker.cancel()
        self._pool.clear()
        self._workers = {
            token: worker for token, worker in self._workers.items()
            if token == self._decision_token
        }
        self._task_paths.clear()
        self._pending_paths.clear()
