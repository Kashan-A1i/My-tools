"""
File Converter - Simple, Clean Bulk PPT to PDF & Multi-Format Converter
Built with PyQt6
"""

import os
import re
import sys
import time
from pathlib import Path
from typing import List, Dict, Optional

# Ensure local module imports work regardless of the caller's working directory
_PROJECT_DIR = str(Path(__file__).resolve().parent)
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

from PyQt6.QtCore import Qt, QThread, pyqtSignal, QItemSelectionModel
from PyQt6.QtGui import QColor, QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QComboBox, QFileDialog, QTableWidget,
    QTableWidgetItem, QHeaderView, QProgressBar, QCheckBox,
    QLineEdit, QFrame, QMessageBox, QAbstractItemView
)

from converter_engine import (
    ConversionEngine, ALL_INPUT_EXTENSIONS, ALL_TARGET_FORMATS, can_convert
)

# Item data role on the Status cell: settings signature of a successful conversion
CONVERTED_ROLE = Qt.ItemDataRole.UserRole + 1

# Table column indices
COL_ORDER = 0
COL_NAME = 1
COL_TYPE = 2
COL_SIZE = 3
COL_STATUS = 4


def natural_sort_key(text: str):
    """Sort key that orders embedded numbers naturally (e.g. Slide 2 before Slide 10)."""
    return [
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", text)
    ]


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} MB"


class BatchConversionWorker(QThread):
    """Background worker for bulk file conversion."""
    item_started = pyqtSignal(int, str)
    item_finished = pyqtSignal(int, bool, str, str)  # row, success, out_path, status_text
    progress_updated = pyqtSignal(int, int)          # current, total
    batch_completed = pyqtSignal(int, int, float)    # success_count, fail_count, elapsed_sec

    def __init__(
        self,
        items: List[Dict],
        target_ext: str,
        output_dir: Optional[str],
        merge_pdf: bool
    ):
        super().__init__()
        self.items = items
        self.target_ext = target_ext.lower().lstrip(".")
        self.output_dir = output_dir
        self.merge_pdf = merge_pdf
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        start_time = time.time()
        total = len(self.items)
        success_count = 0
        fail_count = 0

        with ConversionEngine(dpi=200) as engine:
            if self.merge_pdf and self.target_ext == "pdf" and total > 1:
                try:
                    for item in self.items:
                        self.item_started.emit(item["row"], "Merging...")
                    first_path = Path(self.items[0]["path"])
                    out_folder = Path(self.output_dir) if self.output_dir else first_path.parent
                    out_folder.mkdir(parents=True, exist_ok=True)
                    merged_out = out_folder / f"Merged_{int(time.time())}.pdf"

                    src_paths = [it["path"] for it in self.items]
                    res_path = engine.merge_to_single_pdf(src_paths, str(merged_out))

                    for idx, item in enumerate(self.items, 1):
                        self.item_finished.emit(item["row"], True, res_path, "✓ Merged (Double-click to open)")
                        self.progress_updated.emit(idx, total)

                    success_count = total
                except Exception as e:
                    fail_count = total
                    for item in self.items:
                        self.item_finished.emit(item["row"], False, "", f"✗ Failed: {e}")
            else:
                for idx, item in enumerate(self.items, 1):
                    if self._cancelled:
                        break

                    row = item["row"]
                    src_path = item["path"]
                    src_ext = Path(src_path).suffix.lower().lstrip(".")

                    self.item_started.emit(row, "Converting...")

                    if not can_convert(src_ext, self.target_ext):
                        self.item_finished.emit(
                            row, False, "", f"✗ Cannot convert .{src_ext} to .{self.target_ext}"
                        )
                        fail_count += 1
                        self.progress_updated.emit(idx, total)
                        continue

                    try:
                        out_path = engine.convert_file(
                            src_path=src_path,
                            dst_ext=self.target_ext,
                            output_dir=self.output_dir,
                            overwrite=True
                        )
                        self.item_finished.emit(row, True, out_path, "✓ Done (Double-click to open)")
                        success_count += 1
                    except Exception as e:
                        err = str(e).splitlines()[0] if str(e) else "Conversion error"
                        self.item_finished.emit(row, False, "", f"✗ {err[:60]}")
                        fail_count += 1

                    self.progress_updated.emit(idx, total)

            # Notify the UI immediately, BEFORE the (potentially slow) Office
            # shutdown performed when the engine context exits.
            elapsed = time.time() - start_time
            self.batch_completed.emit(success_count, fail_count, elapsed)


class DropZone(QFrame):
    """Simple drag-and-drop box with Add Files and Add Folder buttons."""
    files_dropped = pyqtSignal(list)
    add_files_clicked = pyqtSignal()
    add_folder_clicked = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self.setObjectName("DropZone")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(16)

        text_col = QVBoxLayout()
        text_col.setSpacing(4)
        title = QLabel("Step 1: Add or Drag & Drop Files Here")
        title.setObjectName("StepTitle")
        sub = QLabel("Supports PowerPoint (.pptx, .ppt), PDF, Word, Excel, Images, CSV, and Text")
        sub.setObjectName("StepSub")
        text_col.addWidget(title)
        text_col.addWidget(sub)

        layout.addLayout(text_col, stretch=1)

        btn_files = QPushButton("+ Add Files")
        btn_files.setObjectName("AddBtn")
        btn_files.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_files.clicked.connect(self.add_files_clicked.emit)

        btn_folder = QPushButton("+ Add Folder")
        btn_folder.setObjectName("AddSecondaryBtn")
        btn_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_folder.clicked.connect(self.add_folder_clicked.emit)

        layout.addWidget(btn_files)
        layout.addWidget(btn_folder)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.setProperty("dragActive", True)
            self.style().unpolish(self)
            self.style().polish(self)

    def dragLeaveEvent(self, event):
        self.setProperty("dragActive", False)
        self.style().unpolish(self)
        self.style().polish(self)

    def dropEvent(self, event: QDropEvent):
        self.setProperty("dragActive", False)
        self.style().unpolish(self)
        self.style().polish(self)
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.files_dropped.emit(paths)


class ReorderableFileTable(QTableWidget):
    """File table supporting drag-and-drop row reordering, Up/Down moves, and external file drops."""
    rows_reordered = pyqtSignal()
    files_dropped = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(0, 5, parent)
        self._reordering_enabled = True

        self.setHorizontalHeaderLabels(["#", "File Name", "Type", "Size", "Status"])
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(True)
        self.verticalHeader().setVisible(False)
        self.setShowGrid(False)

        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDragDropOverwriteMode(False)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)

    def set_reordering_enabled(self, enabled: bool):
        self._reordering_enabled = enabled
        self.setDragEnabled(enabled)
        self.setAcceptDrops(enabled)
        self.viewport().setAcceptDrops(enabled)

    def selected_row_indices(self) -> List[int]:
        return sorted({idx.row() for idx in self.selectedIndexes()})

    def _select_rows(self, rows: List[int]):
        self.clearSelection()
        if not rows:
            return
        sel_model = self.selectionModel()
        flags = (
            QItemSelectionModel.SelectionFlag.Select
            | QItemSelectionModel.SelectionFlag.Rows
        )
        for r in rows:
            if 0 <= r < self.rowCount():
                sel_model.select(self.model().index(r, 0), flags)
        self.setCurrentCell(
            rows[0], COL_NAME,
            QItemSelectionModel.SelectionFlag.NoUpdate
        )

    def _swap_rows(self, r1: int, r2: int):
        for col in range(self.columnCount()):
            item1 = self.takeItem(r1, col)
            item2 = self.takeItem(r2, col)
            if item2 is not None:
                self.setItem(r1, col, item2)
            if item1 is not None:
                self.setItem(r2, col, item1)

    def move_rows(self, src_rows: List[int], target_row: int) -> bool:
        """Move `src_rows` so they are placed at `target_row` (in pre-removal indices)."""
        if not self._reordering_enabled or not src_rows:
            return False

        row_count = self.rowCount()
        src_rows = sorted({r for r in src_rows if 0 <= r < row_count})
        if not src_rows:
            return False

        target_row = max(0, min(target_row, row_count))
        shift = sum(1 for r in src_rows if r < target_row)
        insert_at = target_row - shift

        src_set = set(src_rows)
        remaining = [r for r in range(row_count) if r not in src_set]
        new_order = remaining[:insert_at] + src_rows + remaining[insert_at:]
        if new_order == list(range(row_count)):
            return False

        # Extract items from all rows in the desired final order
        taken_rows = [
            [self.takeItem(r, c) for c in range(self.columnCount())]
            for r in new_order
        ]
        for new_r, row_items in enumerate(taken_rows):
            for c, item in enumerate(row_items):
                if item is not None:
                    self.setItem(new_r, c, item)

        self._select_rows(list(range(insert_at, insert_at + len(src_rows))))
        self.rows_reordered.emit()
        return True

    def move_selected_up(self) -> bool:
        if not self._reordering_enabled:
            return False
        src_rows = self.selected_row_indices()
        if not src_rows or src_rows[0] == 0:
            return False
        for r in src_rows:
            self._swap_rows(r, r - 1)
        self._select_rows([r - 1 for r in src_rows])
        self.rows_reordered.emit()
        return True

    def move_selected_down(self) -> bool:
        if not self._reordering_enabled:
            return False
        src_rows = self.selected_row_indices()
        if not src_rows or src_rows[-1] >= self.rowCount() - 1:
            return False
        for r in reversed(src_rows):
            self._swap_rows(r, r + 1)
        self._select_rows([r + 1 for r in src_rows])
        self.rows_reordered.emit()
        return True

    def sort_by_name(self, reverse: bool = False) -> bool:
        if not self._reordering_enabled or self.rowCount() < 2:
            return False
        row_count = self.rowCount()
        selected_paths = {
            self.item(r, COL_NAME).data(Qt.ItemDataRole.UserRole)
            for r in self.selected_row_indices()
        }
        new_order = sorted(
            range(row_count),
            key=lambda r: natural_sort_key(self.item(r, COL_NAME).text()),
            reverse=reverse,
        )
        if new_order == list(range(row_count)):
            return False

        taken_rows = [
            [self.takeItem(r, c) for c in range(self.columnCount())]
            for r in new_order
        ]
        for new_r, row_items in enumerate(taken_rows):
            for c, item in enumerate(row_items):
                if item is not None:
                    self.setItem(new_r, c, item)

        new_sel = [
            r for r in range(row_count)
            if self.item(r, COL_NAME).data(Qt.ItemDataRole.UserRole) in selected_paths
        ]
        self._select_rows(new_sel)
        self.rows_reordered.emit()
        return True

    def keyPressEvent(self, event):
        if self._reordering_enabled and event.modifiers() == Qt.KeyboardModifier.AltModifier:
            if event.key() == Qt.Key.Key_Up:
                self.move_selected_up()
                return
            if event.key() == Qt.Key.Key_Down:
                self.move_selected_down()
                return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if not self._reordering_enabled:
            event.ignore()
            return
        if event.source() is self or event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if not self._reordering_enabled:
            event.ignore()
            return
        if event.source() is self:
            super().dragMoveEvent(event)
            event.acceptProposedAction()
        elif event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent):
        if not self._reordering_enabled:
            event.ignore()
            return
        if event.source() is not self:
            if event.mimeData().hasUrls():
                paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
                if paths:
                    self.files_dropped.emit(paths)
                event.acceptProposedAction()
            else:
                event.ignore()
            return

        src_rows = self.selected_row_indices()
        if not src_rows:
            event.ignore()
            return

        drop_index = self.indexAt(event.position().toPoint())
        indicator = self.dropIndicatorPosition()
        if not drop_index.isValid() or indicator == QAbstractItemView.DropIndicatorPosition.OnViewport:
            target_row = self.rowCount()
        elif indicator == QAbstractItemView.DropIndicatorPosition.BelowItem:
            target_row = drop_index.row() + 1
        elif indicator == QAbstractItemView.DropIndicatorPosition.AboveItem:
            target_row = drop_index.row()
        else:  # OnItem
            target_row = drop_index.row() + 1 if drop_index.row() > src_rows[0] else drop_index.row()

        self.move_rows(src_rows, target_row)
        # Prevent QAbstractItemView.startDrag from deleting the moved rows after MoveAction
        event.setDropAction(Qt.DropAction.IgnoreAction)
        event.accept()


class OmniConvertApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("File Converter — PPT to PDF & Bulk File Converter")
        self.resize(860, 600)
        self.setMinimumSize(720, 500)

        self.worker: Optional[BatchConversionWorker] = None
        self._all_workers: List[BatchConversionWorker] = []
        self._converting = False
        self._active_signature = ""
        self._sort_ascending = True
        self.file_records: Dict[str, str] = {}
        self.custom_output_dir: str = ""

        self._init_ui()
        self._apply_stylesheet()
        self._update_reorder_buttons()

    def _init_ui(self):
        central = QWidget()
        central.setObjectName("Central")
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)

        # STEP 1: Drop Zone
        self.drop_zone = DropZone()
        self.drop_zone.files_dropped.connect(self.add_paths)
        self.drop_zone.add_files_clicked.connect(self.browse_files)
        self.drop_zone.add_folder_clicked.connect(self.browse_folder)
        layout.addWidget(self.drop_zone)

        # File List Header
        list_header = QHBoxLayout()
        list_header.setSpacing(6)
        self.lbl_count = QLabel("0 files selected")
        self.lbl_count.setObjectName("CountLabel")
        list_header.addWidget(self.lbl_count)

        self.lbl_reorder_hint = QLabel("• Drag rows or use ↑ / ↓ to set conversion & merge order")
        self.lbl_reorder_hint.setObjectName("SubtleLabel")
        self.lbl_reorder_hint.setVisible(False)
        list_header.addWidget(self.lbl_reorder_hint)
        list_header.addStretch()

        self.btn_move_up = QPushButton("↑ Up")
        self.btn_move_up.setObjectName("TextBtn")
        self.btn_move_up.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_move_up.setToolTip("Move selected file(s) up (Alt+Up)")
        self.btn_move_up.clicked.connect(self.move_selected_up)

        self.btn_move_down = QPushButton("↓ Down")
        self.btn_move_down.setObjectName("TextBtn")
        self.btn_move_down.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_move_down.setToolTip("Move selected file(s) down (Alt+Down)")
        self.btn_move_down.clicked.connect(self.move_selected_down)

        self.btn_sort = QPushButton("Sort A–Z")
        self.btn_sort.setObjectName("TextBtn")
        self.btn_sort.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sort.setToolTip("Sort files naturally by name (toggles A–Z / Z–A)")
        self.btn_sort.clicked.connect(self.sort_files_by_name)

        self.btn_remove = QPushButton("Remove Selected")
        self.btn_remove.setObjectName("TextBtn")
        self.btn_remove.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_remove.clicked.connect(self.remove_selected)

        self.btn_clear = QPushButton("Clear List")
        self.btn_clear.setObjectName("TextBtn")
        self.btn_clear.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_clear.clicked.connect(self.clear_all)

        list_header.addWidget(self.btn_move_up)
        list_header.addWidget(self.btn_move_down)
        list_header.addWidget(self.btn_sort)
        list_header.addSpacing(6)
        list_header.addWidget(self.btn_remove)
        list_header.addWidget(self.btn_clear)
        layout.addLayout(list_header)

        # File Table (Order # + 4 columns, drag-and-drop reorderable)
        self.table = ReorderableFileTable()
        self.table.doubleClicked.connect(self._on_row_double_click)
        self.table.rows_reordered.connect(self._on_rows_reordered)
        self.table.files_dropped.connect(self.add_paths)
        self.table.itemSelectionChanged.connect(self._update_reorder_buttons)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(COL_ORDER, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(COL_ORDER, 44)
        header.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(COL_TYPE, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(COL_SIZE, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(COL_STATUS, QHeaderView.ResizeMode.Stretch)

        layout.addWidget(self.table, stretch=1)

        # STEP 2 & 3: Bottom Action Card
        bottom_card = QFrame()
        bottom_card.setObjectName("BottomCard")
        bottom_layout = QVBoxLayout(bottom_card)
        bottom_layout.setContentsMargins(18, 16, 18, 16)
        bottom_layout.setSpacing(14)

        # Row 1: Target format
        settings_row = QHBoxLayout()
        settings_row.setSpacing(12)

        lbl_to = QLabel("Step 2: Convert To:")
        lbl_to.setObjectName("StepTitle")
        settings_row.addWidget(lbl_to)

        self.cmb_target = QComboBox()
        self.cmb_target.setMinimumWidth(260)
        self.cmb_target.setMaxVisibleItems(8)  # scroll instead of covering the screen
        self.cmb_target.view().setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        for ext, desc in ALL_TARGET_FORMATS:
            self.cmb_target.addItem(f"{ext.upper()}  —  {desc}", ext)
        self.cmb_target.currentIndexChanged.connect(self._on_format_changed)
        settings_row.addWidget(self.cmb_target)

        settings_row.addSpacing(8)
        self.chk_merge = QCheckBox("Combine into one PDF")
        self.chk_merge.setToolTip("Merge all files in the list into a single PDF file")
        self.chk_merge.toggled.connect(lambda _: self._refresh_convert_button())
        settings_row.addWidget(self.chk_merge)
        settings_row.addStretch()

        bottom_layout.addLayout(settings_row)

        # Row 2: Output folder
        folder_row = QHBoxLayout()
        folder_row.setSpacing(10)

        lbl_save = QLabel("Save to:")
        lbl_save.setObjectName("SubtleLabel")
        folder_row.addWidget(lbl_save)

        self.lbl_output_path = QLabel("Same folder as original files")
        self.lbl_output_path.setObjectName("FolderBadge")
        self.lbl_output_path.setMaximumWidth(420)
        folder_row.addWidget(self.lbl_output_path)

        btn_change_folder = QPushButton("Change...")
        btn_change_folder.setObjectName("SmallBtn")
        btn_change_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_change_folder.clicked.connect(self.choose_output_folder)
        folder_row.addWidget(btn_change_folder)

        self.btn_reset_folder = QPushButton("Reset")
        self.btn_reset_folder.setObjectName("SmallBtn")
        self.btn_reset_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_folder.setVisible(False)
        self.btn_reset_folder.clicked.connect(self.reset_output_folder)
        folder_row.addWidget(self.btn_reset_folder)
        folder_row.addStretch()

        bottom_layout.addLayout(folder_row)

        # Divider
        divider = QFrame()
        divider.setObjectName("Divider")
        divider.setFixedHeight(1)
        bottom_layout.addWidget(divider)

        # Row 3: Progress + actions
        action_row = QHBoxLayout()
        action_row.setSpacing(12)

        self.progress = QProgressBar()
        self.progress.setValue(0)
        self.progress.setFormat("Ready")
        self.progress.setFixedHeight(42)
        action_row.addWidget(self.progress, stretch=1)

        self.btn_open_folder = QPushButton("Open Output Folder")
        self.btn_open_folder.setObjectName("AddSecondaryBtn")
        self.btn_open_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_folder.setFixedHeight(42)
        self.btn_open_folder.clicked.connect(self.open_output_folder)
        action_row.addWidget(self.btn_open_folder)

        self.btn_convert = QPushButton("Step 3: Convert Files")
        self.btn_convert.setObjectName("ConvertBtn")
        self.btn_convert.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_convert.setMinimumWidth(200)
        self.btn_convert.setFixedHeight(42)
        self.btn_convert.clicked.connect(self.toggle_conversion)
        action_row.addWidget(self.btn_convert)

        bottom_layout.addLayout(action_row)
        layout.addWidget(bottom_card)

    @staticmethod
    def _icon_paths() -> Dict[str, str]:
        """Write tiny SVG icons used by the stylesheet to a temp folder."""
        import tempfile
        icon_dir = Path(tempfile.gettempdir()) / "file_converter_icons"
        icon_dir.mkdir(parents=True, exist_ok=True)
        icons = {
            "check.svg": (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
                '<path d="M3.5 8.5l3 3 6-7" fill="none" stroke="#ffffff" '
                'stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>'
            ),
            "arrow.svg": (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 12 12">'
                '<path d="M2.5 4.5l3.5 3.5 3.5-3.5" fill="none" stroke="#475569" '
                'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>'
            ),
        }
        paths = {}
        for name, svg in icons.items():
            p = icon_dir / name
            try:
                p.write_text(svg, encoding="utf-8")
            except Exception:
                pass
            paths[name] = p.as_posix()
        return paths

    def _apply_stylesheet(self):
        icons = self._icon_paths()
        self.setStyleSheet("""
            QMainWindow, QWidget#Central {
                background-color: #f8fafc;
            }
            QWidget {
                color: #1e293b;
                font-family: 'Segoe UI', system-ui, sans-serif;
                font-size: 13px;
            }
            QLabel, QCheckBox {
                background: transparent;
            }
            QCheckBox {
                spacing: 8px;
            }
            QCheckBox::indicator {
                width: 16px;
                height: 16px;
                border: 1.5px solid #94a3b8;
                border-radius: 4px;
                background: #ffffff;
            }
            QCheckBox::indicator:hover {
                border-color: #2563eb;
            }
            QCheckBox::indicator:checked {
                background: #2563eb;
                border-color: #2563eb;
                image: url(__CHECK_SVG__);
            }
            #Divider {
                background-color: #e2e8f0;
                border: none;
            }
            #DropZone {
                background-color: #ffffff;
                border: 2px dashed #94a3b8;
                border-radius: 10px;
            }
            #DropZone[dragActive="true"] {
                background-color: #eff6ff;
                border: 2px dashed #2563eb;
            }
            #BottomCard {
                background-color: #ffffff;
                border: 1px solid #e2e8f0;
                border-radius: 10px;
            }
            #StepTitle {
                font-size: 14px;
                font-weight: 700;
                color: #0f172a;
            }
            #StepSub, #SubtleLabel {
                font-size: 12px;
                color: #64748b;
            }
            #CountLabel {
                font-size: 13px;
                font-weight: 600;
                color: #475569;
            }
            #FolderBadge {
                background-color: #f1f5f9;
                color: #334155;
                border-radius: 5px;
                padding: 4px 10px;
                font-size: 12px;
            }
            QPushButton#AddBtn {
                background-color: #2563eb;
                color: #ffffff;
                border: none;
                border-radius: 7px;
                padding: 9px 18px;
                font-weight: 600;
            }
            QPushButton#AddBtn:hover {
                background-color: #1d4ed8;
            }
            QPushButton#AddSecondaryBtn {
                background-color: #f1f5f9;
                color: #1e293b;
                border: 1px solid #cbd5e1;
                border-radius: 7px;
                padding: 9px 16px;
                font-weight: 600;
            }
            QPushButton#AddSecondaryBtn:hover {
                background-color: #e2e8f0;
            }
            QPushButton#TextBtn, QPushButton#SmallBtn {
                background-color: transparent;
                color: #475569;
                border: 1px solid #cbd5e1;
                border-radius: 5px;
                padding: 4px 10px;
                font-size: 12px;
            }
            QPushButton#TextBtn:hover, QPushButton#SmallBtn:hover {
                background-color: #e2e8f0;
                color: #0f172a;
            }
            QPushButton#TextBtn:disabled, QPushButton#SmallBtn:disabled {
                color: #94a3b8;
                border-color: #e2e8f0;
                background-color: transparent;
            }
            QPushButton#ConvertBtn {
                background-color: #16a34a;
                color: #ffffff;
                border: none;
                border-radius: 8px;
                font-size: 14px;
                font-weight: 700;
                padding: 8px 22px;
            }
            QPushButton#ConvertBtn:hover {
                background-color: #15803d;
            }
            QPushButton#ConvertBtn:disabled {
                background-color: #dcfce7;
                color: #15803d;
                border: 1px solid #86efac;
            }
            QPushButton#ConvertBtn[stopping="true"] {
                background-color: #dc2626;
                color: #ffffff;
                border: none;
            }
            QTableWidget {
                background-color: #ffffff;
                alternate-background-color: #f8fafc;
                border: 1px solid #e2e8f0;
                border-radius: 8px;
                color: #1e293b;
                selection-background-color: #dbeafe;
                selection-color: #1e3a8a;
            }
            QHeaderView::section {
                background-color: #f1f5f9;
                color: #475569;
                font-weight: 600;
                padding: 8px 12px;
                border: none;
                border-bottom: 1px solid #e2e8f0;
            }
            QComboBox {
                combobox-popup: 0;
                background-color: #ffffff;
                color: #0f172a;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                padding: 6px 10px;
                font-weight: 500;
            }
            QComboBox:hover {
                border-color: #2563eb;
            }
            QComboBox::drop-down {
                subcontrol-origin: padding;
                subcontrol-position: center right;
                width: 26px;
                border: none;
            }
            QComboBox::down-arrow {
                image: url(__ARROW_SVG__);
                width: 12px;
                height: 12px;
            }
            QComboBox QAbstractItemView {
                background-color: #ffffff;
                color: #0f172a;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                padding: 4px;
                outline: none;
                selection-background-color: #dbeafe;
                selection-color: #1e3a8a;
            }
            QComboBox QAbstractItemView::item {
                min-height: 28px;
                padding: 2px 8px;
                color: #0f172a;
            }
            QComboBox QAbstractItemView::item:hover,
            QComboBox QAbstractItemView::item:selected {
                background-color: #dbeafe;
                color: #1e3a8a;
            }
            QToolTip {
                background-color: #0f172a;
                color: #ffffff;
                border: none;
                padding: 4px 8px;
            }
            QComboBox QAbstractItemView QScrollBar:vertical {
                background: #f8fafc;
                width: 10px;
                margin: 2px;
                border: none;
            }
            QComboBox QAbstractItemView QScrollBar::handle:vertical {
                background: #cbd5e1;
                border-radius: 3px;
                min-height: 24px;
            }
            QComboBox QAbstractItemView QScrollBar::handle:vertical:hover {
                background: #94a3b8;
            }
            QComboBox QAbstractItemView QScrollBar::add-line:vertical,
            QComboBox QAbstractItemView QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QComboBox QAbstractItemView QScrollBar::add-page:vertical,
            QComboBox QAbstractItemView QScrollBar::sub-page:vertical {
                background: none;
            }
            QProgressBar {
                background-color: #f1f5f9;
                border: 1px solid #e2e8f0;
                border-radius: 7px;
                text-align: center;
                color: #0f172a;
                font-weight: 600;
                min-height: 26px;
            }
            QProgressBar::chunk {
                background-color: #2563eb;
                border-radius: 6px;
            }
        """.replace("__CHECK_SVG__", icons["check.svg"])
           .replace("__ARROW_SVG__", icons["arrow.svg"]))

    # =========================================================================
    # ACTIONS
    # =========================================================================
    def _on_format_changed(self):
        is_pdf = self.cmb_target.currentData() == "pdf"
        self.chk_merge.setVisible(is_pdf)
        if not is_pdf:
            self.chk_merge.setChecked(False)
        self._refresh_convert_button()

    def choose_output_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose Output Folder")
        if folder:
            self.custom_output_dir = folder
            fm = self.lbl_output_path.fontMetrics()
            shown = fm.elidedText(folder, Qt.TextElideMode.ElideMiddle, 390)
            self.lbl_output_path.setText(shown)
            self.lbl_output_path.setToolTip(folder)
            self.btn_reset_folder.setVisible(True)
            self._refresh_convert_button()

    def reset_output_folder(self):
        self.custom_output_dir = ""
        self.lbl_output_path.setText("Same folder as original files")
        self.lbl_output_path.setToolTip("")
        self.btn_reset_folder.setVisible(False)
        self._refresh_convert_button()

    def open_output_folder(self):
        if self.custom_output_dir and os.path.isdir(self.custom_output_dir):
            os.startfile(self.custom_output_dir)
            return
        if self.table.rowCount() > 0:
            first_path = self.table.item(0, COL_NAME).data(Qt.ItemDataRole.UserRole)
            if first_path and os.path.exists(first_path):
                os.startfile(str(Path(first_path).parent))
                return
        os.startfile(os.getcwd())

    def browse_files(self):
        ext_filters = " ".join(f"*.{ext}" for ext in ALL_INPUT_EXTENSIONS)
        filter_str = (
            f"Supported Files ({ext_filters});;"
            "PowerPoint (*.pptx *.ppt);;"
            "PDF (*.pdf);;"
            "Word (*.docx *.doc *.rtf);;"
            "Excel & CSV (*.xlsx *.xls *.csv *.json);;"
            "Images (*.png *.jpg *.jpeg *.webp *.bmp *.tiff);;"
            "All Files (*.*)"
        )
        files, _ = QFileDialog.getOpenFileNames(self, "Select Files", "", filter_str)
        if files:
            self.add_paths(files)

    def browse_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Folder to Add Files From")
        if folder:
            self.add_paths([folder])

    def add_paths(self, paths: List[str]):
        valid_exts = set(ALL_INPUT_EXTENSIONS)
        collected = []

        for p in paths:
            p_obj = Path(p)
            if p_obj.is_file():
                collected.append(p_obj)
            elif p_obj.is_dir():
                dir_files = [
                    sub for sub in p_obj.rglob("*")
                    if sub.is_file()
                    and not sub.name.startswith("~$")
                    and sub.suffix.lower().lstrip(".") in valid_exts
                ]
                dir_files.sort(key=lambda f: natural_sort_key(str(f)))
                collected.extend(dir_files)

        for fpath in collected:
            norm = os.path.normcase(os.path.abspath(str(fpath)))
            ext = fpath.suffix.lower().lstrip(".")
            if ext not in valid_exts or norm in self.file_records:
                continue

            try:
                size_str = format_size(fpath.stat().st_size)
            except Exception:
                size_str = "-"

            row = self.table.rowCount()
            self.table.insertRow(row)

            order_item = QTableWidgetItem(str(row + 1))
            order_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            order_item.setForeground(QColor("#64748b"))
            order_item.setToolTip("Drag row or use Up/Down buttons to reorder")

            name_item = QTableWidgetItem(fpath.name)
            name_item.setData(Qt.ItemDataRole.UserRole, str(fpath.resolve()))
            name_item.setToolTip(str(fpath.resolve()))

            type_item = QTableWidgetItem(ext.upper())
            type_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            size_item = QTableWidgetItem(size_str)
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            status_item = QTableWidgetItem("Ready")
            status_item.setForeground(QColor("#64748b"))

            self.table.setItem(row, COL_ORDER, order_item)
            self.table.setItem(row, COL_NAME, name_item)
            self.table.setItem(row, COL_TYPE, type_item)
            self.table.setItem(row, COL_SIZE, size_item)
            self.table.setItem(row, COL_STATUS, status_item)

            self.file_records[norm] = str(fpath.resolve())

        self._renumber_rows()
        self._update_count()

    def move_selected_up(self):
        self.table.move_selected_up()

    def move_selected_down(self):
        self.table.move_selected_down()

    def sort_files_by_name(self):
        reverse = not self._sort_ascending
        self.table.sort_by_name(reverse=reverse)
        self._sort_ascending = not self._sort_ascending
        self.btn_sort.setText("Sort A–Z" if self._sort_ascending else "Sort Z–A")

    def _renumber_rows(self):
        for r in range(self.table.rowCount()):
            item = self.table.item(r, COL_ORDER)
            if item is not None:
                item.setText(str(r + 1))

    def _on_rows_reordered(self):
        self._renumber_rows()
        self._update_reorder_buttons()
        self._refresh_convert_button()

    def _update_reorder_buttons(self):
        can_edit = not self._converting
        row_count = self.table.rowCount()
        selected_rows = self.table.selected_row_indices()

        self.btn_move_up.setEnabled(can_edit and bool(selected_rows) and selected_rows[0] > 0)
        self.btn_move_down.setEnabled(can_edit and bool(selected_rows) and selected_rows[-1] < row_count - 1)
        self.btn_sort.setEnabled(can_edit and row_count > 1)
        self.btn_remove.setEnabled(can_edit and bool(selected_rows))
        self.btn_clear.setEnabled(can_edit and row_count > 0)

    def remove_selected(self):
        rows = sorted(self.table.selected_row_indices(), reverse=True)
        for row in rows:
            path = self.table.item(row, COL_NAME).data(Qt.ItemDataRole.UserRole)
            self.file_records.pop(os.path.normcase(os.path.abspath(path)), None)
            self.table.removeRow(row)
        self._renumber_rows()
        self._update_count()

    def clear_all(self):
        self.table.setRowCount(0)
        self.file_records.clear()
        self._sort_ascending = True
        self.btn_sort.setText("Sort A–Z")
        self.progress.setValue(0)
        self.progress.setFormat("Ready")
        self._update_count()

    def _update_count(self):
        n = self.table.rowCount()
        self.lbl_count.setText(f"{n} file{'s' if n != 1 else ''} selected")
        self.lbl_reorder_hint.setVisible(n > 1)
        self._update_reorder_buttons()
        self._refresh_convert_button()

    def _on_row_double_click(self, index):
        row = index.row()
        out_path = self.table.item(row, COL_STATUS).data(Qt.ItemDataRole.UserRole)
        src_path = self.table.item(row, COL_NAME).data(Qt.ItemDataRole.UserRole)
        target = out_path if (out_path and os.path.exists(out_path)) else src_path
        if target and os.path.exists(target):
            os.startfile(target)

    # =========================================================================
    # CONVERSION START / STOP
    # =========================================================================
    def toggle_conversion(self):
        if self._converting and self.worker:
            self.worker.cancel()
            self.btn_convert.setEnabled(False)
            self.btn_convert.setText("Stopping...")
            return

        row_count = self.table.rowCount()
        if row_count == 0:
            QMessageBox.information(self, "No Files", "Please add files or a folder first.")
            return

        target_ext = self.cmb_target.currentData()
        merge_pdf = self.chk_merge.isChecked() and target_ext == "pdf"
        output_dir = self.custom_output_dir if self.custom_output_dir else None

        pending = self._pending_rows()
        if not pending:
            self._refresh_convert_button()
            return

        # Merging needs every file in the list, so re-run all of them in table order.
        rows_to_run = list(range(row_count)) if merge_pdf else pending
        items = [
            {"row": r, "path": self.table.item(r, COL_NAME).data(Qt.ItemDataRole.UserRole)}
            for r in rows_to_run
        ]
        self._active_signature = self._current_signature()
        for r in rows_to_run:
            self.table.item(r, COL_STATUS).setData(CONVERTED_ROLE, None)

        self.progress.setMaximum(len(items))
        self.progress.setValue(0)
        self.progress.setFormat("Converting %v of %m (%p%)")

        self.btn_convert.setText("Stop")
        self.btn_convert.setProperty("stopping", True)
        self.btn_convert.style().unpolish(self.btn_convert)
        self.btn_convert.style().polish(self.btn_convert)

        self.worker = BatchConversionWorker(
            items=items,
            target_ext=target_ext,
            output_dir=output_dir,
            merge_pdf=merge_pdf
        )
        self.worker.item_started.connect(self._on_item_started)
        self.worker.item_finished.connect(self._on_item_finished)
        self.worker.progress_updated.connect(self._on_progress_updated)
        self.worker.batch_completed.connect(self._on_batch_completed)
        # Keep a reference until the thread fully exits (Office shutdown may
        # continue in the background after the UI has been reset).
        worker = self.worker
        self._all_workers.append(worker)
        worker.finished.connect(lambda w=worker: self._all_workers.remove(w) if w in self._all_workers else None)
        self._converting = True
        self._set_list_editing_enabled(False)
        self.worker.start()

    def _on_item_started(self, row: int, text: str):
        if row < self.table.rowCount():
            it = self.table.item(row, COL_STATUS)
            it.setText(text)
            it.setForeground(QColor("#d97706"))

    def _on_item_finished(self, row: int, success: bool, out_path: str, status_text: str):
        if row < self.table.rowCount():
            it = self.table.item(row, COL_STATUS)
            it.setText(status_text)
            it.setForeground(QColor("#16a34a") if success else QColor("#dc2626"))
            if success and out_path:
                it.setData(Qt.ItemDataRole.UserRole, out_path)
                it.setToolTip(f"Double-click to open: {out_path}")
            # Remember the settings this file was successfully converted with.
            it.setData(CONVERTED_ROLE, self._active_signature if success else None)

    def _on_progress_updated(self, current: int, total: int):
        self.progress.setMaximum(total)
        self.progress.setValue(current)

    def _on_batch_completed(self, success_count: int, fail_count: int, elapsed: float):
        self._converting = False
        self._set_list_editing_enabled(True)
        self.btn_convert.setProperty("stopping", False)
        self.btn_convert.style().unpolish(self.btn_convert)
        self.btn_convert.style().polish(self.btn_convert)
        self._refresh_convert_button()

        if fail_count == 0:
            self.progress.setFormat(f"✓ Completed {success_count} file(s) in {elapsed:.1f}s")
        else:
            self.progress.setFormat(f"Finished: {success_count} done, {fail_count} failed")

    # =========================================================================
    # CONVERTED-FILE TRACKING
    # =========================================================================
    def _ordered_paths(self) -> List[str]:
        return [
            self.table.item(r, COL_NAME).data(Qt.ItemDataRole.UserRole)
            for r in range(self.table.rowCount())
        ]

    def _current_signature(self) -> str:
        """Settings that determine a file's output. Changing any of them
        means already-converted files need converting again."""
        target_ext = self.cmb_target.currentData() or ""
        merge = self.chk_merge.isChecked() and target_ext == "pdf"
        base = f"{target_ext}|{int(merge)}|{self.custom_output_dir}"
        if merge:
            # Merged PDF depends on the exact file list and order
            return f"{base}|{'||'.join(self._ordered_paths())}"
        return base

    def _pending_rows(self) -> List[int]:
        sig = self._current_signature()
        return [
            r for r in range(self.table.rowCount())
            if self.table.item(r, COL_STATUS).data(CONVERTED_ROLE) != sig
        ]

    def _refresh_convert_button(self):
        if self._converting:
            return
        total = self.table.rowCount()
        pending = len(self._pending_rows())
        done = total - pending

        if total == 0 or done == 0:
            text, enabled = "Step 3: Convert Files", True
        elif pending == 0:
            text, enabled = "✓ All Files Converted", False
        else:
            text, enabled = f"Convert {pending} New File{'s' if pending != 1 else ''}", True

        self.btn_convert.setText(text)
        self.btn_convert.setEnabled(enabled)
        self.btn_convert.setToolTip(
            "Add new files, reorder for merge, or change the format / output folder to convert again"
            if not enabled else ""
        )

    def _set_list_editing_enabled(self, enabled: bool):
        """Prevent the list from changing while a conversion is running."""
        for w in (self.cmb_target, self.chk_merge, self.drop_zone):
            w.setEnabled(enabled)
        self.table.set_reordering_enabled(enabled)
        self._update_reorder_buttons()


def _force_light_theme(app: QApplication):
    """Use a consistent light look even when Windows is in dark mode."""
    from PyQt6.QtGui import QPalette
    app.setStyle("Fusion")
    try:
        app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    except Exception:
        pass
    pal = QPalette()
    roles = {
        QPalette.ColorRole.Window: "#f8fafc",
        QPalette.ColorRole.WindowText: "#1e293b",
        QPalette.ColorRole.Base: "#ffffff",
        QPalette.ColorRole.AlternateBase: "#f8fafc",
        QPalette.ColorRole.Text: "#0f172a",
        QPalette.ColorRole.Button: "#f1f5f9",
        QPalette.ColorRole.ButtonText: "#1e293b",
        QPalette.ColorRole.Highlight: "#dbeafe",
        QPalette.ColorRole.HighlightedText: "#1e3a8a",
        QPalette.ColorRole.ToolTipBase: "#0f172a",
        QPalette.ColorRole.ToolTipText: "#ffffff",
        QPalette.ColorRole.PlaceholderText: "#94a3b8",
    }
    for role, color in roles.items():
        pal.setColor(role, QColor(color))
    app.setPalette(pal)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("File Converter")
    _force_light_theme(app)
    window = OmniConvertApp()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
