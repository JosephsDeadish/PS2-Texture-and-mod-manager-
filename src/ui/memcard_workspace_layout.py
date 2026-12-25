"""Opt-in compact layout for the *existing* MemoryCardPanel widgets.

Integration (owned by the panel maintainer): after ``self._build()`` in
MemoryCardPanel.__init__, add::

    from src.ui.memcard_workspace_layout import install_memcard_workspace_layout
    install_memcard_workspace_layout(self)

Alternatively call the installer immediately after constructing the panel in
the main window. Call once on the GUI thread, before showing the panel. The
installer is idempotent and does not refresh, persist configuration, reconnect
operation signals, or change button state/text/tooltips.
It requires real PyQt6 widgets; stub-based tests should leave the hook disabled.
Only operation pages scroll at normal compact sizes; the existing outer scroll
area remains a fallback for very small windows or enlarged accessibility fonts.
"""

import re

from PyQt6.QtCore import QEvent, QObject, Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)


_GROUPS = (
    ("Selected save", (
        "_export_folder_btn", "_copy_id_btn", "_label_btn", "_restore_save_btn",
    )),
    ("Transfer / delete", (
        "_copy_filesystem_btn", "_move_filesystem_btn", "_delete_save_btn",
    )),
    ("Export saves", (
        "_export_psu_btn", "_export_xps_btn", "_export_cbs_btn", "_export_shown_btn",
    )),
    ("Import saves", (
        "_import_folder_btn", "_import_psu_btn", "_import_xps_btn",
    )),
    ("Packages / conversion", (
        "_extract_psu_btn", "_extract_xps_btn", "_convert_package_btn",
        "_convert_folder_btn", "_folder_to_psu_btn", "_folder_to_xps_btn",
    )),
    ("Raw pages", ("_export_btn", "_copy_btn", "_import_btn")),
)


def _widgets(layout):
    """Inspect nested layouts without changing them."""
    result = []
    for index in range(layout.count()):
        item = layout.itemAt(index)
        if item.widget() is not None:
            result.append(item.widget())
        elif item.layout() is not None:
            result.extend(_widgets(item.layout()))
    return result


def _clear(layout):
    while layout.count():
        item = layout.takeAt(0)
        if item.layout() is not None:
            _clear(item.layout())


def _scroll(widget):
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QScrollArea.Shape.NoFrame)
    scroll.setMinimumWidth(0)
    scroll.setWidget(widget)
    return scroll


class MemoryCardWorkspaceLayout(QObject):
    """Own the contextual selector and its pages for a real panel."""

    def __init__(self, panel, right, original_widgets):
        super().__init__(panel)
        layout = right.layout()
        _clear(layout)
        layout.setSpacing(6)
        title = original_widgets[0]
        layout.addWidget(title)

        filters = QHBoxLayout()
        filters.setSpacing(6)
        filters.addWidget(panel._search_edit, 1)
        sort_label = next(
            (widget for widget in original_widgets
             if isinstance(widget, QLabel) and widget.text() == "Sort:"),
            None,
        )
        if sort_label is not None:
            filters.addWidget(sort_label)
        filters.addWidget(panel._sort_combo)
        layout.addLayout(filters)
        self.content_splitter = QSplitter(Qt.Orientation.Vertical, right)
        self.content_splitter.setChildrenCollapsible(False)
        browser = QWidget()
        browser_layout = QVBoxLayout(browser)
        browser_layout.setContentsMargins(0, 0, 0, 0)
        browser_layout.setSpacing(6)
        browser_layout.addWidget(panel._saves_summary)
        browser_layout.addWidget(panel._saves_empty_state, 1)
        panel._saves_list.setMinimumHeight(80)
        panel._saves_list.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored
        )
        browser_layout.addWidget(panel._saves_list, 1)
        browser_layout.addWidget(panel._selected_save_info)
        self.content_splitter.addWidget(browser)

        actions = QWidget()
        actions_layout = QVBoxLayout(actions)
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.setSpacing(6)
        self.selector = QComboBox(actions)
        self.selector.setAccessibleName("Memory card operation category")
        self.selector.setToolTip(
            "Selected-save actions, transfers, exports, imports and package tools. "
            "Save selection and search are kept when changing categories."
        )
        actions_layout.addWidget(self.selector)
        self.operations = QStackedWidget(actions)
        self.operations.setMinimumWidth(0)
        self.operations.setMinimumHeight(80)
        self.pages = {}
        assigned = {
            title, sort_label, panel._search_edit, panel._sort_combo,
            panel._saves_summary, panel._saves_empty_state, panel._saves_list,
            panel._selected_save_info,
        }
        extra_groups = {
            "import": "Import saves",
            "restore": "Selected save",
            "convert": "Packages / conversion",
        }
        for label, names in _GROUPS:
            widgets = [getattr(panel, name) for name in names]
            for name, widget in vars(panel).items():
                if (name.startswith("_batch_") and isinstance(widget, QPushButton)
                        and widget in original_widgets and widget not in assigned
                        and extra_groups.get(name.split("_")[2]) == label
                        and widget not in widgets):
                    widgets.append(widget)
            assigned.update(widgets)
            self._add_page(label, widgets)

        # Retain explanatory labels and future controls, rather than discard
        # widgets that were not part of this version's known action groups.
        remaining = [widget for widget in original_widgets if widget not in assigned]
        if remaining:
            self._add_page("Notes / more", remaining)
        self.selector.currentIndexChanged.connect(self.operations.setCurrentIndex)
        actions_layout.addWidget(self.operations, 1)
        self.content_splitter.addWidget(actions)
        self.content_splitter.setStretchFactor(0, 1)
        self.content_splitter.setStretchFactor(1, 0)
        self.content_splitter.setSizes([320, 190])
        layout.addWidget(self.content_splitter, 1)

        info_frame = panel._splitter.widget(0)
        info_layout = info_frame.layout()
        info_widgets = _widgets(info_layout)
        _clear(info_layout)
        info_layout.setContentsMargins(10, 10, 10, 10)
        info_layout.setSpacing(6)
        details = QWidget()
        details_layout = QVBoxLayout(details)
        details_layout.setContentsMargins(0, 0, 0, 0)
        self.capacity_summary = QLabel()
        self.capacity_summary.setWordWrap(True)
        self.capacity_summary.setAccessibleName("Memory card capacity summary")
        self.usage_bar = QProgressBar()
        self.usage_bar.setRange(0, 1000)
        self.usage_bar.setTextVisible(False)
        self.usage_bar.setAccessibleName("Filesystem allocation used")
        self.panel = panel
        self.info_label = panel._info_lbl
        for widget in info_widgets:
            if not isinstance(widget, QPushButton):
                if widget is self.info_label:
                    details_layout.addWidget(self.capacity_summary)
                    details_layout.addWidget(self.usage_bar)
                    # Inherit the active theme's foreground instead of the
                    # panel's low-contrast fixed purple.
                    widget.setStyleSheet("font-size: 12px;")
                elif widget is info_widgets[0] and isinstance(widget, QLabel):
                    widget.setStyleSheet("font-weight: bold;")
                details_layout.addWidget(widget)
        details_layout.addStretch()
        self.details_scroll = _scroll(details)
        info_layout.addWidget(self.details_scroll, 1)
        for widget in info_widgets:
            if isinstance(widget, QPushButton):
                info_layout.addWidget(widget)
        self._last_info = None
        self.info_label.installEventFilter(self)
        details.installEventFilter(self)
        panel._saves_list.model().modelReset.connect(
            self._sync_capacity, Qt.ConnectionType.QueuedConnection
        )
        self._sync_capacity()

    def eventFilter(self, watched, event):
        if ((watched is self.info_label and event.type() in (QEvent.Type.Paint, QEvent.Type.Show))
                or event.type() == QEvent.Type.LayoutRequest):
            self._sync_capacity()
        return super().eventFilter(watched, event)

    def _sync_capacity(self):
        text = self.info_label.text()
        state = (text, self.panel._card_valid, self.panel._folder_card)
        if state == self._last_info:
            return
        self._last_info = state
        number = r"(\d{1,3}(?:,\d{3}){0,6}|\d{1,20})"
        allocation = re.search(
            rf"^Card geometry: {number} bytes data capacity\n"
            rf"Filesystem allocation: {number} used / {number} bytes · {number} free\n"
            rf"ECC pages checked: {number}\Z",
            text, re.MULTILINE,
        ) if self.panel._card_valid and not self.panel._folder_card else None
        folder = re.search(
            rf"^Declared virtual capacity: {number} bytes\n"
            rf"Stored save files: {number} bytes\n"
            r"Only browsing, local labels and complete save-folder exports are supported\.",
            text, re.MULTILINE,
        ) if self.panel._card_valid and self.panel._folder_card else None
        self.usage_bar.hide()
        self.usage_bar.setAccessibleDescription("")
        if allocation:
            capacity = int(allocation.group(1).replace(",", ""))
            used, total, free = (
                int(value.replace(",", "")) for value in allocation.groups()[1:4]
            )
            if total > 0 and used + free == total:
                self.capacity_summary.setText(
                    f"Data capacity: {capacity:,} bytes\n"
                    f"Filesystem: {used:,} used · {free:,} free\n"
                    f"Allocatable: {total:,} bytes"
                )
                self.usage_bar.setValue(round(1000 * used / total))
                self.usage_bar.setAccessibleDescription(
                    f"{used:,} of {total:,} allocatable bytes used; {free:,} bytes free"
                )
                self.usage_bar.show()
                return
        if folder:
            capacity = int(folder.group(1).replace(",", ""))
            self.capacity_summary.setText(
                f"Declared virtual capacity: {capacity:,} bytes\n"
                "Filesystem usage unavailable"
            )
        else:
            self.capacity_summary.setText("Capacity and usage unavailable")

    def _add_page(self, label, widgets):
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 4, 0)
        page_layout.setSpacing(4)
        for widget in widgets:
            # A wide button must not dictate the whole splitter's minimum
            # width. Its original text remains available in the scroll page.
            page_layout.addWidget(widget)
        page_layout.addStretch()
        scroll = _scroll(page)
        scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.pages[label] = scroll
        self.operations.addWidget(scroll)
        self.selector.addItem(label)


def install_memcard_workspace_layout(panel):
    """Reorganize existing controls, or fail before mutation if incompatible."""
    installed = getattr(panel, "_memcard_workspace_layout", None)
    if installed is not None:
        return installed
    if not isinstance(panel, QWidget):
        raise TypeError("The compact memory card workspace requires a real Qt panel")
    names = (
        "_search_edit", "_sort_combo", "_saves_summary", "_saves_empty_state",
        "_saves_list", "_selected_save_info",
        *(name for _, group in _GROUPS for name in group),
    )
    if any(not isinstance(getattr(panel, name, None), QWidget) for name in names):
        raise ValueError("The memory card panel has not finished building its controls")
    scroll = getattr(panel, "_right_scroll", None)
    splitter = getattr(panel, "_splitter", None)
    if (not isinstance(scroll, QScrollArea) or splitter is None
            or splitter.count() != 2 or splitter.widget(1) is not scroll
            or scroll.widget() is None or scroll.widget().layout() is None
            or splitter.widget(0).layout() is None):
        raise ValueError("Unsupported memory card workspace structure")
    right = scroll.widget()
    original_widgets = _widgets(right.layout())
    if (not original_widgets or not isinstance(original_widgets[0], QLabel)
            or any(getattr(panel, name) not in original_widgets for name in names)):
        raise ValueError("Unsupported memory card workspace controls")
    if (getattr(panel, "_info_lbl", None) not in _widgets(splitter.widget(0).layout())
            or not hasattr(panel, "_card_valid") or not hasattr(panel, "_folder_card")):
        raise ValueError("Unsupported memory card details")
    installed = MemoryCardWorkspaceLayout(panel, right, original_widgets)
    panel._memcard_workspace_layout = installed
    return installed
