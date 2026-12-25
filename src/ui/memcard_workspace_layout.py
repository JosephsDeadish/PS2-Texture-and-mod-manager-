"""Opt-in compact layout for the *existing* MemoryCardPanel widgets.

Integration (owned by the panel maintainer): after ``self._build()`` in
MemoryCardPanel.__init__, add::

    from src.ui.memcard_workspace_layout import install_memcard_workspace_layout
    install_memcard_workspace_layout(self)

Alternatively call the installer immediately after constructing the panel in
the main window. Call once on the GUI thread, before showing the panel. The
installer is idempotent and does not refresh, persist configuration, reconnect
operation signals, change button state/text/tooltips, or apply a stylesheet.
It requires real PyQt6 widgets; stub-based tests should leave the hook disabled.
Only operation pages scroll at normal compact sizes; the existing outer scroll
area remains a fallback for very small windows or enlarged accessibility fonts.
"""

from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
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
        layout.addWidget(panel._saves_summary)
        layout.addWidget(panel._saves_empty_state, 1)
        panel._saves_list.setMinimumHeight(80)
        panel._saves_list.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored
        )
        layout.addWidget(panel._saves_list, 1)
        layout.addWidget(panel._selected_save_info)

        self.selector = QComboBox(right)
        self.selector.setAccessibleName("Memory card operation category")
        self.selector.setToolTip(
            "Selected-save actions, transfers, exports, imports and package tools. "
            "Save selection and search are kept when changing categories."
        )
        layout.addWidget(self.selector)
        self.operations = QStackedWidget(right)
        self.operations.setMinimumWidth(0)
        self.operations.setMinimumHeight(136)
        self.operations.setMaximumHeight(184)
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
        layout.addWidget(self.operations)

        info_frame = panel._splitter.widget(0)
        info_layout = info_frame.layout()
        info_widgets = _widgets(info_layout)
        _clear(info_layout)
        info_layout.setContentsMargins(10, 10, 10, 10)
        info_layout.setSpacing(6)
        details = QWidget()
        details_layout = QVBoxLayout(details)
        details_layout.setContentsMargins(0, 0, 0, 0)
        for widget in info_widgets:
            if not isinstance(widget, QPushButton):
                details_layout.addWidget(widget)
        details_layout.addStretch()
        self.details_scroll = _scroll(details)
        info_layout.addWidget(self.details_scroll, 1)
        for widget in info_widgets:
            if isinstance(widget, QPushButton):
                info_layout.addWidget(widget)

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
    installed = MemoryCardWorkspaceLayout(panel, right, original_widgets)
    panel._memcard_workspace_layout = installed
    return installed
