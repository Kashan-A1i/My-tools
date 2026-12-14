"""
File Compressor — Minimalist Multi-Format Desktop Compression Utility
Supports Video, Audio, Images, PDF, Office Documents, Archives, and Data files.
Modes: Best Compression, Dedicated Target Size, Dedicated Target Percentage.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional

_PROJECT_DIR = str(Path(__file__).resolve().parent)
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

from PyQt6.QtCore import Qt, QThread, pyqtSignal, QPoint
from PyQt6.QtGui import (
    QColor, QDragEnterEvent, QDropEvent, QKeySequence, QPalette, QShortcut, QAction
)
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox,
    QDoubleSpinBox, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QMainWindow, QMenu, QMessageBox, QProgressBar, QPushButton, QSpinBox,
    QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget
)

from compressor_engine import (
    ALL_SUPPORTED_EXTENSIONS,
    AUDIO_EXTENSIONS,
     IMAGE_EXTENSIONS,
    OFFICE_EXTENSIONS,
    PDF_EXTENSIONS,
    TEXT_DATA_EXTENSIONS,
    VIDEO_EXTENSIONS,
    CancelledError,
    CompressionConfig,
    CompressionEngine,
    CompressionResult,
    classify_extension,
    compute_batch_targets,
    format_bytes,
    get_ffmpeg_exe,
)

# Table columns
COL_NAME = 0
COL_TYPE = 1
COL_ORIG = 2
COL_TARGET = 3
COL_RESULT = 4
COL_STATUS = 5

ROLE_SRC_PATH = Qt.ItemDataRole.UserRole
ROLE_OUT_PATH = Qt.ItemDataRole.UserRole + 1
ROLE_ORIG_BYTES = Qt.ItemDataRole.UserRole + 2
ROLE_OUT_BYTES = Qt.ItemDataRole.UserRole + 3
ROLE_DONE_SIG = Qt.ItemDataRole.UserRole + 4


class BatchCompressionWorker(QThread):
    """Background worker executing file compression jobs."""
    item_started = pyqtSignal(int)
    item_progress = pyqtSignal(int, int)                    # row, pct (0..100)
    item_finished = pyqtSignal(int, bool, object, str)      # row, ok, CompressionResult|None, err_msg
    batch_progress = pyqtSignal(int, int)                   # completed_units, total_units (0..1000)
    batch_completed = pyqtSignal(int, int, float)           # ok_count, fail_count, elapsed_sec

    def __init__(self, items: List[Dict], config: CompressionConfig):
        super().__init__()
        self.items = items  # [{"row": int, "path": str}]
        self.config = config
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def is_cancelled(self) -> bool:
        return self._cancelled

    def run(self):
        t0 = time.time()
        engine = CompressionEngine()
        total = max(1, len(self.items))
        ok_count = 0
        fail_count = 0

        all_paths = [it["path"] for it in self.items if os.path.isfile(it["path"])]
        targets = compute_batch_targets(all_paths, self.config)

        for idx, item in enumerate(self.items):
            if self._cancelled:
                break

            row = item["row"]
            path = item["path"]
            file_target = targets.get(path)

            self.item_started.emit(row)

            def _on_pct(pct: int, r=row, i=idx):
                self.item_progress.emit(r, pct)
                overall = int(((i + pct / 100.0) / total) * 1000)
                self.batch_progress.emit(min(1000, overall), 1000)

            try:
                result = engine.compress_file(
                    src_path=path,
                    config=self.config,
                    file_target_bytes=file_target,
                    cancel_check=self.is_cancelled,
                    progress_cb=_on_pct,
                )
                ok_count += 1
                self.item_finished.emit(row, True, result, "")
            except CancelledError:
                self.item_finished.emit(row, False, None, "Cancelled")
                break
            except Exception as exc:
                fail_count += 1
                msg = str(exc).splitlines()[0] if str(exc) else "Compression failed"
                self.item_finished.emit(row, False, None, msg[:90])

            self.batch_progress.emit(int(((idx + 1) / total) * 1000), 1000)

        elapsed = time.time() - t0
        self.batch_completed.emit(ok_count, fail_count, elapsed)


class DropBanner(QFrame):
    """Understated drag-and-drop header bar."""
    files_dropped = pyqtSignal(list)
    add_files_clicked = pyqtSignal()
    add_folder_clicked = pyqtSignal()

    def __init__(self, ffmpeg_ready: bool):
        super().__init__()
        self.setAcceptDrops(True)
        self.setObjectName("DropBanner")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(14)

        text_col = QVBoxLayout()
        text_col.setSpacing(3)

        title = QLabel("Drop files or folders to compress")
        title.setObjectName("BannerTitle")

        formats_note = (
            "Video (MP4, MKV, MOV, AVI, WebM), Audio (MP3, WAV, FLAC, M4A), "
            "Images (JPG, PNG, WebP, GIF, TIFF), PDF, Office (PPTX, DOCX, XLSX), ZIP"
        )
        if not ffmpeg_ready:
            formats_note += "  ·  Video/Audio engine unavailable"
        sub = QLabel(formats_note)
        sub.setObjectName("MutedText")
        sub.setWordWrap(True)

        text_col.addWidget(title)
        text_col.addWidget(sub)
        layout.addLayout(text_col, stretch=1)

        btn_files = QPushButton("Add Files")
        btn_files.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_files.clicked.connect(self.add_files_clicked.emit)

        btn_folder = QPushButton("Add Folder")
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


class FileDropTable(QTableWidget):
    """Minimal table widget accepting external file drag-and-drop."""
    files_dropped = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(0, 6, parent)
        self.setHorizontalHeaderLabels([
            "File", "Type", "Original", "Target", "Compressed", "Status"
        ])
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(True)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(34)
        self.setShowGrid(False)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        hdr = self.horizontalHeader()
        hdr.setHighlightSections(False)
        hdr.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        hdr.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(COL_TYPE, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(COL_ORIG, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(COL_TARGET, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(COL_RESULT, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(COL_STATUS, QHeaderView.ResizeMode.Fixed)

        self.setColumnWidth(COL_TYPE, 96)
        self.setColumnWidth(COL_ORIG, 96)
        self.setColumnWidth(COL_TARGET, 112)
        self.setColumnWidth(COL_RESULT, 148)
        self.setColumnWidth(COL_STATUS, 165)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent):
        if event.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
            if paths:
                self.files_dropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()


class CompressorWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Compressor")
        self.resize(940, 640)
        self.setMinimumSize(780, 520)

        self.known_paths: set[str] = set()
        self.custom_output_dir: Optional[str] = None
        self.worker: Optional[BatchCompressionWorker] = None
        self._running = False
        self._active_signature = ""
        self._svg_files: List[str] = []

        self._build_ui()
        self._apply_minimal_stylesheet()
        self._connect_signals()
        self._refresh_targets_and_summary()

    def closeEvent(self, event):
        if self._running and self.worker:
            self.worker.cancel()
            self.worker.wait(2500)
        for p in self._svg_files:
            try:
                os.remove(p)
            except OSError:
                pass
        super().closeEvent(event)

    # =========================================================================
    # UI CONSTRUCTION
    # =========================================================================
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)

        root = QVBoxLayout(central)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        # 1. Drop Banner
        ffmpeg_ok = get_ffmpeg_exe() is not None
        self.drop_banner = DropBanner(ffmpeg_ready=ffmpeg_ok)
        root.addWidget(self.drop_banner)

        # 2. Queue Header Toolbar
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(2, 2, 2, 0)
        toolbar.setSpacing(8)

        self.lbl_summary = QLabel("0 files")
        self.lbl_summary.setObjectName("SummaryText")
        toolbar.addWidget(self.lbl_summary)
        toolbar.addStretch(1)

        self.btn_remove = QPushButton("Remove Selected")
        self.btn_remove.setObjectName("SmallBtn")
        self.btn_remove.setEnabled(False)

        self.btn_clear = QPushButton("Clear")
        self.btn_clear.setObjectName("SmallBtn")
        self.btn_clear.setEnabled(False)

        toolbar.addWidget(self.btn_remove)
        toolbar.addWidget(self.btn_clear)
        root.addLayout(toolbar)

        # 3. File Queue Table
        self.table = FileDropTable()
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        root.addWidget(self.table, stretch=1)

        # 4. Settings & Action Card
        controls = QFrame()
        controls.setObjectName("ControlsPanel")
        c_layout = QVBoxLayout(controls)
        c_layout.setContentsMargins(16, 14, 16, 14)
        c_layout.setSpacing(12)

        # Row A: Compression Mode + Mode-Specific Parameters
        row_mode = QHBoxLayout()
        row_mode.setSpacing(12)

        lbl_mode = QLabel("Mode")
        lbl_mode.setObjectName("FieldLabel")
        row_mode.addWidget(lbl_mode)

        # Segmented Mode Selector (Monochrome)
        seg_frame = QFrame()
        seg_frame.setObjectName("SegmentTrack")
        seg_layout = QHBoxLayout(seg_frame)
        seg_layout.setContentsMargins(2, 2, 2, 2)
        seg_layout.setSpacing(2)

        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)

        self.btn_mode_best = QPushButton("Best Compression")
        self.btn_mode_size = QPushButton("Target Size")
        self.btn_mode_pct = QPushButton("Target Percentage")

        for idx, btn in enumerate((self.btn_mode_best, self.btn_mode_size, self.btn_mode_pct)):
            btn.setCheckable(True)
            btn.setObjectName("SegmentBtn")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.mode_group.addButton(btn, idx)
            seg_layout.addWidget(btn)
        self.btn_mode_best.setChecked(True)

        row_mode.addWidget(seg_frame)
        row_mode.addSpacing(10)

        # Stacked mode parameters
        self.mode_stack = QStackedWidget()

        # Page 0: Best Compression
        page_best = QWidget()
        pb_layout = QHBoxLayout(page_best)
        pb_layout.setContentsMargins(0, 0, 0, 0)
        pb_layout.setSpacing(8)
        lbl_prof = QLabel("Profile")
        lbl_prof.setObjectName("FieldLabel")
        self.cmb_profile = QComboBox()
        self.cmb_profile.addItem("Balanced", "balanced")
        self.cmb_profile.addItem("Maximum compression", "maximum")
        self.cmb_profile.addItem("High quality", "high_quality")
        self.cmb_profile.setMinimumWidth(175)
        pb_layout.addWidget(lbl_prof)
        pb_layout.addWidget(self.cmb_profile)
        pb_layout.addStretch(1)
        self.mode_stack.addWidget(page_best)

        # Page 1: Dedicated Target Size
        page_size = QWidget()
        ps_layout = QHBoxLayout(page_size)
        ps_layout.setContentsMargins(0, 0, 0, 0)
        ps_layout.setSpacing(8)
        lbl_limit = QLabel("Limit")
        lbl_limit.setObjectName("FieldLabel")

        self.spin_size = QDoubleSpinBox()
        self.spin_size.setRange(0.01, 99999.0)
        self.spin_size.setDecimals(2)
        self.spin_size.setValue(2.00)
        self.spin_size.setSingleStep(0.5)
        self.spin_size.setMinimumWidth(90)

        self.cmb_unit = QComboBox()
        self.cmb_unit.addItem("KB", 1024)
        self.cmb_unit.addItem("MB", 1024 * 1024)
        self.cmb_unit.addItem("GB", 1024 * 1024 * 1024)
        self.cmb_unit.setCurrentIndex(1)  # MB
        self.cmb_unit.setFixedWidth(68)

        self.cmb_scope = QComboBox()
        self.cmb_scope.addItem("Per file", "per_file")
        self.cmb_scope.addItem("Total batch", "total_batch")
        self.cmb_scope.setMinimumWidth(110)

        ps_layout.addWidget(lbl_limit)
        ps_layout.addWidget(self.spin_size)
        ps_layout.addWidget(self.cmb_unit)
        ps_layout.addWidget(self.cmb_scope)
        ps_layout.addStretch(1)
        self.mode_stack.addWidget(page_size)

        # Page 2: Dedicated Target Percentage
        page_pct = QWidget()
        pp_layout = QHBoxLayout(page_pct)
        pp_layout.setContentsMargins(0, 0, 0, 0)
        pp_layout.setSpacing(8)
        lbl_pct = QLabel("Target")
        lbl_pct.setObjectName("FieldLabel")

        self.spin_pct = QSpinBox()
        self.spin_pct.setRange(5, 95)
        self.spin_pct.setSingleStep(5)
        self.spin_pct.setValue(50)
        self.spin_pct.setSuffix(" %")
        self.spin_pct.setFixedWidth(82)

        self.lbl_pct_hint = QLabel("of original size (50% reduction)")
        self.lbl_pct_hint.setObjectName("MutedText")

        pp_layout.addWidget(lbl_pct)
        pp_layout.addWidget(self.spin_pct)
        pp_layout.addWidget(self.lbl_pct_hint)
        pp_layout.addStretch(1)
        self.mode_stack.addWidget(page_pct)

        row_mode.addWidget(self.mode_stack, stretch=1)
        c_layout.addLayout(row_mode)

        # Subtle horizontal divider
        divider = QFrame()
        divider.setObjectName("Hairline")
        divider.setFixedHeight(1)
        c_layout.addWidget(divider)

        # Row B: Output Folder, Options, Progress & Compress Action
        row_bottom = QHBoxLayout()
        row_bottom.setSpacing(10)

        lbl_out = QLabel("Output")
        lbl_out.setObjectName("FieldLabel")
        row_bottom.addWidget(lbl_out)

        self.lbl_out_dir = QLabel("Same folder (_compressed)")
        self.lbl_out_dir.setObjectName("PathBadge")
        row_bottom.addWidget(self.lbl_out_dir)

        self.btn_choose_dir = QPushButton("Browse...")
        self.btn_choose_dir.setObjectName("SmallBtn")
        row_bottom.addWidget(self.btn_choose_dir)

        self.btn_reset_dir = QPushButton("Reset")
        self.btn_reset_dir.setObjectName("SmallBtn")
        self.btn_reset_dir.setVisible(False)
        row_bottom.addWidget(self.btn_reset_dir)

        row_bottom.addSpacing(8)

        self.chk_optimize_fmt = QCheckBox("Allow format optimization")
        self.chk_optimize_fmt.setToolTip(
            "When enabled, legacy uncompressed containers (e.g. BMP, TIFF, WAV, AVI, WMV) "
            "may convert to modern formats (WebP, M4A, MP4) for higher compression."
        )
        row_bottom.addWidget(self.chk_optimize_fmt)

        row_bottom.addStretch(1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        self.progress.setFormat("Idle")
        self.progress.setFixedWidth(185)
        self.progress.setFixedHeight(28)
        row_bottom.addWidget(self.progress)

        self.btn_run = QPushButton("Compress")
        self.btn_run.setObjectName("ActionBtn")
        self.btn_run.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_run.setMinimumWidth(128)
        self.btn_run.setFixedHeight(30)
        row_bottom.addWidget(self.btn_run)

        c_layout.addLayout(row_bottom)
        root.addWidget(controls)

    # =========================================================================
    # MONOCHROME MINIMAL STYLESHEET
    # =========================================================================
    def _create_svg_asset(self, content: str) -> str:
        fd, path = tempfile.mkstemp(suffix=".svg", prefix="comp_ui_")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        self._svg_files.append(path)
        return path.replace("\\", "/")

    def _apply_minimal_stylesheet(self):
        chevron_svg = self._create_svg_asset(
            '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
            '<path d="M3 4.5L6 7.5L9 4.5" fill="none" stroke="#52525b" stroke-width="1.4" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        )
        check_svg = self._create_svg_asset(
            '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
            '<path d="M2.5 6.2L5 8.6L9.5 3.5" fill="none" stroke="#18181b" stroke-width="1.6" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        )

        self.setStyleSheet(f"""
            QMainWindow, QWidget {{
                background-color: #f7f7f8;
                color: #18181b;
                font-family: "Segoe UI", "Inter", sans-serif;
                font-size: 12.5px;
            }}
            #DropBanner {{
                background-color: #ffffff;
                border: 1px dashed #d4d4d8;
                border-radius: 6px;
            }}
            #DropBanner[dragActive="true"] {{
                background-color: #f1f1f3;
                border: 1px solid #71717a;
            }}
            #ControlsPanel {{
                background-color: #ffffff;
                border: 1px solid #e4e4e7;
                border-radius: 6px;
            }}
            #ControlsPanel QWidget {{
                background-color: transparent;
            }}
            #Hairline {{
                background-color: #ececef;
                border: none;
            }}
            #BannerTitle {{
                font-size: 13.5px;
                font-weight: 600;
                color: #18181b;
                background: transparent;
            }}
            #FieldLabel {{
                font-size: 12px;
                font-weight: 500;
                color: #52525b;
            }}
            #SummaryText {{
                font-size: 12px;
                font-weight: 500;
                color: #3f3f46;
            }}
            #MutedText {{
                font-size: 11.5px;
                color: #71717a;
                background: transparent;
            }}
            #PathBadge {{
                background-color: #f4f4f5;
                color: #3f3f46;
                border: 1px solid #e4e4e7;
                border-radius: 4px;
                padding: 3px 9px;
                font-size: 11.5px;
            }}

            /* Quiet, Uniform Monochrome Buttons — No vibrant colors or standout fills */
            QPushButton {{
                background-color: #f4f4f5;
                color: #18181b;
                border: 1px solid #d4d4d8;
                border-radius: 5px;
                padding: 5px 13px;
                font-weight: 500;
            }}
            QPushButton:hover {{
                background-color: #eaeaeD;
                border-color: #b8b8c0;
            }}
            QPushButton:pressed {{
                background-color: #dedee3;
            }}
            QPushButton:disabled {{
                background-color: #fafafa;
                color: #a1a1aa;
                border-color: #e4e4e7;
            }}
            QPushButton#SmallBtn {{
                background-color: #ffffff;
                color: #3f3f46;
                border: 1px solid #dcdce0;
                border-radius: 4px;
                padding: 3px 10px;
                font-size: 11.5px;
            }}
            QPushButton#SmallBtn:hover {{
                background-color: #f2f2f4;
                color: #18181b;
            }}
            QPushButton#SmallBtn:disabled {{
                background-color: transparent;
                color: #b0b0b8;
                border-color: #e9e9ec;
            }}
            QPushButton#ActionBtn {{
                background-color: #ededf0;
                color: #18181b;
                border: 1px solid #c4c4cc;
                border-radius: 5px;
                padding: 5px 16px;
                font-weight: 500;
            }}
            QPushButton#ActionBtn:hover {{
                background-color: #e2e2e7;
                border-color: #a1a1aa;
            }}
            QPushButton#ActionBtn:pressed {{
                background-color: #d6d6dc;
            }}
            QPushButton#ActionBtn:disabled {{
                background-color: #f6f6f7;
                color: #a1a1aa;
                border-color: #e4e4e7;
            }}

            /* Segmented Control */
            #SegmentTrack {{
                background-color: #f1f1f3;
                border: 1px solid #e2e2e6;
                border-radius: 5px;
            }}
            QPushButton#SegmentBtn {{
                background-color: transparent;
                color: #52525b;
                border: 1px solid transparent;
                border-radius: 4px;
                padding: 4px 11px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#SegmentBtn:hover {{
                color: #18181b;
            }}
            QPushButton#SegmentBtn:checked {{
                background-color: #ffffff;
                color: #18181b;
                border: 1px solid #dcdce0;
            }}

            /* Table */
            QTableWidget {{
                background-color: #ffffff;
                alternate-background-color: #fafafa;
                border: 1px solid #e4e4e7;
                border-radius: 6px;
                color: #18181b;
                selection-background-color: #ededf0;
                selection-color: #18181b;
                outline: none;
            }}
            QTableWidget::item {{
                padding: 4px 10px;
                border: none;
            }}
            QTableWidget::item:selected {{
                background-color: #ededf0;
                color: #18181b;
            }}
            QHeaderView::section {{
                background-color: #f4f4f5;
                color: #52525b;
                font-size: 11.5px;
                font-weight: 600;
                padding: 7px 10px;
                border: none;
                border-bottom: 1px solid #e4e4e7;
            }}

            /* Inputs: ComboBox & SpinBox */
            QComboBox, QSpinBox, QDoubleSpinBox {{
                background-color: #ffffff;
                color: #18181b;
                border: 1px solid #d4d4d8;
                border-radius: 4px;
                padding: 4px 8px;
                min-height: 20px;
            }}
            QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {{
                border-color: #a1a1aa;
            }}
            QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
                border-color: #71717a;
            }}
            QComboBox::drop-down {{
                subcontrol-origin: padding;
                subcontrol-position: center right;
                width: 22px;
                border: none;
            }}
            QComboBox::down-arrow {{
                image: url({chevron_svg});
                width: 11px;
                height: 11px;
            }}
            QComboBox QAbstractItemView {{
                background-color: #ffffff;
                color: #18181b;
                border: 1px solid #d4d4d8;
                border-radius: 4px;
                padding: 3px;
                outline: none;
                selection-background-color: #f1f1f3;
                selection-color: #18181b;
            }}
            QComboBox QAbstractItemView::item {{
                min-height: 25px;
                padding: 2px 8px;
            }}

            /* CheckBox */
            QCheckBox {{
                color: #3f3f46;
                spacing: 6px;
                font-size: 12px;
            }}
            QCheckBox::indicator {{
                width: 14px;
                height: 14px;
                border: 1px solid #c4c4cc;
                border-radius: 3px;
                background-color: #ffffff;
            }}
            QCheckBox::indicator:hover {{
                border-color: #71717a;
            }}
            QCheckBox::indicator:checked {{
                background-color: #f4f4f5;
                border-color: #71717a;
                image: url({check_svg});
            }}

            /* Progress Bar */
            QProgressBar {{
                background-color: #f4f4f5;
                border: 1px solid #e4e4e7;
                border-radius: 4px;
                text-align: center;
                color: #3f3f46;
                font-size: 11.5px;
            }}
            QProgressBar::chunk {{
                background-color: #d8d8df;
                border-radius: 3px;
            }}

            /* Scrollbars */
            QScrollBar:vertical {{
                background: #fafafa;
                width: 9px;
                margin: 0px;
                border: none;
            }}
            QScrollBar::handle:vertical {{
                background: #d4d4d8;
                border-radius: 4px;
                min-height: 24px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: #a1a1aa;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            QMenu {{
                background-color: #ffffff;
                border: 1px solid #d4d4d8;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 5px 18px;
                color: #18181b;
                border-radius: 3px;
            }}
            QMenu::item:selected {{
                background-color: #f1f1f3;
            }}
            QToolTip {{
                background-color: #27272a;
                color: #fafafa;
                border: none;
                padding: 4px 8px;
                font-size: 11.5px;
            }}
        """)

    # =========================================================================
    # SIGNALS & INTERACTIONS
    # =========================================================================
    def _connect_signals(self):
        self.drop_banner.add_files_clicked.connect(self._browse_files)
        self.drop_banner.add_folder_clicked.connect(self._browse_folder)
        self.drop_banner.files_dropped.connect(self._ingest_paths)
        self.table.files_dropped.connect(self._ingest_paths)

        self.table.itemSelectionChanged.connect(self._update_toolbar_state)
        self.table.doubleClicked.connect(self._on_row_double_clicked)
        self.table.customContextMenuRequested.connect(self._show_context_menu)

        self.btn_remove.clicked.connect(self._remove_selected)
        self.btn_clear.clicked.connect(self._clear_all)

        del_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.table)
        del_shortcut.activated.connect(self._remove_selected)

        self.mode_group.idClicked.connect(self._on_mode_changed)
        self.cmb_profile.currentIndexChanged.connect(self._refresh_targets_and_summary)
        self.spin_size.valueChanged.connect(self._refresh_targets_and_summary)
        self.cmb_unit.currentIndexChanged.connect(self._refresh_targets_and_summary)
        self.cmb_scope.currentIndexChanged.connect(self._refresh_targets_and_summary)
        self.spin_pct.valueChanged.connect(self._on_pct_changed)
        self.chk_optimize_fmt.toggled.connect(self._refresh_targets_and_summary)

        self.btn_choose_dir.clicked.connect(self._choose_output_dir)
        self.btn_reset_dir.clicked.connect(self._reset_output_dir)
        self.btn_run.clicked.connect(self._toggle_run)

    def _on_mode_changed(self, mode_idx: int):
        self.mode_stack.setCurrentIndex(mode_idx)
        self._refresh_targets_and_summary()

    def _on_pct_changed(self, val: int):
        reduction = 100 - val
        self.lbl_pct_hint.setText(f"of original size ({reduction}% reduction)")
        self._refresh_targets_and_summary()

    # =========================================================================
    # FILE MANAGEMENT
    # =========================================================================
    def _browse_files(self):
        if self._running:
            return
        exts = " ".join(f"*.{e}" for e in sorted(ALL_SUPPORTED_EXTENSIONS))
        vids = " ".join(f"*.{e}" for e in sorted(VIDEO_EXTENSIONS))
        imgs = " ".join(f"*.{e}" for e in sorted(IMAGE_EXTENSIONS))
        auds = " ".join(f"*.{e}" for e in sorted(AUDIO_EXTENSIONS))
        docs = " ".join(f"*.{e}" for e in sorted(PDF_EXTENSIONS | OFFICE_EXTENSIONS))
        filt = (
            f"Supported Files ({exts});;"
            f"Video ({vids});;"
            f"Images ({imgs});;"
            f"PDF & Office ({docs});;"
            f"Audio ({auds});;"
            f"All Files (*.*)"
        )
        files, _ = QFileDialog.getOpenFileNames(self, "Select Files to Compress", "", filt)
        if files:
            self._ingest_paths(files)

    def _browse_folder(self):
        if self._running:
            return
        folder = QFileDialog.getExistingDirectory(self, "Select Folder")
        if folder:
            self._ingest_paths([folder])

    def _ingest_paths(self, raw_paths: List[str]):
        if self._running:
            return
        collected: List[Path] = []
        for raw in raw_paths:
            p = Path(raw)
            if p.is_file():
                collected.append(p)
            elif p.is_dir():
                for child in sorted(p.rglob("*")):
                    if child.is_file() and child.suffix.lower().lstrip(".") in ALL_SUPPORTED_EXTENSIONS:
                        if not child.stem.endswith("_compressed"):
                            collected.append(child)

        added = 0
        for p in collected:
            norm = os.path.normcase(str(p.resolve()))
            if norm in self.known_paths:
                continue
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            self.known_paths.add(norm)
            self._append_row(p, sz)
            added += 1

        if added:
            self._refresh_targets_and_summary()

    def _append_row(self, p: Path, size_bytes: int):
        r = self.table.rowCount()
        self.table.insertRow(r)

        ext = p.suffix.lower().lstrip(".")
        cat = classify_extension(ext)
        type_str = f"{ext.upper()} · {cat}" if ext else cat

        it_name = QTableWidgetItem(p.name)
        it_name.setData(ROLE_SRC_PATH, str(p))
        it_name.setData(ROLE_ORIG_BYTES, size_bytes)
        it_name.setToolTip(str(p))

        it_type = QTableWidgetItem(type_str)
        it_type.setForeground(QColor("#52525b"))

        it_orig = QTableWidgetItem(format_bytes(size_bytes))
        it_orig.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        it_target = QTableWidgetItem("Auto")
        it_target.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        it_target.setForeground(QColor("#71717a"))

        it_res = QTableWidgetItem("—")
        it_res.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        it_res.setForeground(QColor("#71717a"))

        it_status = QTableWidgetItem("Queued")
        it_status.setForeground(QColor("#71717a"))

        self.table.setItem(r, COL_NAME, it_name)
        self.table.setItem(r, COL_TYPE, it_type)
        self.table.setItem(r, COL_ORIG, it_orig)
        self.table.setItem(r, COL_TARGET, it_target)
        self.table.setItem(r, COL_RESULT, it_res)
        self.table.setItem(r, COL_STATUS, it_status)

    def _remove_selected(self):
        if self._running:
            return
        rows = sorted({idx.row() for idx in self.table.selectedIndexes()}, reverse=True)
        for r in rows:
            src = self.table.item(r, COL_NAME).data(ROLE_SRC_PATH)
            if src:
                self.known_paths.discard(os.path.normcase(str(Path(src).resolve())))
            self.table.removeRow(r)
        self._refresh_targets_and_summary()

    def _clear_all(self):
        if self._running:
            return
        self.table.setRowCount(0)
        self.known_paths.clear()
        self.progress.setValue(0)
        self.progress.setFormat("Idle")
        self._refresh_targets_and_summary()

    def _choose_output_dir(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose Output Directory")
        if folder:
            self.custom_output_dir = folder
            name = Path(folder).name or folder
            self.lbl_out_dir.setText(name)
            self.lbl_out_dir.setToolTip(folder)
            self.btn_reset_dir.setVisible(True)
            self._refresh_targets_and_summary()

    def _reset_output_dir(self):
        self.custom_output_dir = None
        self.lbl_out_dir.setText("Same folder (_compressed)")
        self.lbl_out_dir.setToolTip("")
        self.btn_reset_dir.setVisible(False)
        self._refresh_targets_and_summary()

    def _on_row_double_clicked(self, index):
        row = index.row()
        out_p = self.table.item(row, COL_STATUS).data(ROLE_OUT_PATH)
        src_p = self.table.item(row, COL_NAME).data(ROLE_SRC_PATH)
        target = out_p if (out_p and os.path.exists(out_p)) else src_p
        if target and os.path.exists(target):
            os.startfile(target)

    def _show_context_menu(self, pos: QPoint):
        item = self.table.itemAt(pos)
        if not item:
            return
        row = item.row()
        src_p = self.table.item(row, COL_NAME).data(ROLE_SRC_PATH)
        out_p = self.table.item(row, COL_STATUS).data(ROLE_OUT_PATH)

        menu = QMenu(self)
        if out_p and os.path.exists(out_p):
            act_open_out = QAction("Open Compressed File", self)
            act_open_out.triggered.connect(lambda: os.startfile(out_p))
            menu.addAction(act_open_out)

            act_reveal = QAction("Show in Explorer", self)
            act_reveal.triggered.connect(
                lambda: subprocess.Popen(["explorer", "/select,", os.path.normpath(out_p)])
            )
            menu.addAction(act_reveal)
            menu.addSeparator()

        if src_p and os.path.exists(src_p):
            act_open_src = QAction("Open Original File", self)
            act_open_src.triggered.connect(lambda: os.startfile(src_p))
            menu.addAction(act_open_src)

        if not self._running:
            act_rem = QAction("Remove from Queue", self)
            act_rem.triggered.connect(self._remove_selected)
            menu.addAction(act_rem)

        menu.exec(self.table.viewport().mapToGlobal(pos))

    # =========================================================================
    # CONFIG, TARGET PREVIEW & SUMMARY
    # =========================================================================
    def _build_config(self) -> CompressionConfig:
        mode_id = self.mode_group.checkedId()
        mode_str = {0: "best", 1: "target_size", 2: "target_percent"}.get(mode_id, "best")
        unit_mult = int(self.cmb_unit.currentData() or (1024 * 1024))
        target_bytes = max(128, int(round(self.spin_size.value() * unit_mult)))

        return CompressionConfig(
            mode=mode_str,
            target_bytes=target_bytes,
            target_percent=float(self.spin_pct.value()),
            best_profile=str(self.cmb_profile.currentData() or "balanced"),
            size_scope=str(self.cmb_scope.currentData() or "per_file"),
            allow_format_change=self.chk_optimize_fmt.isChecked(),
            archive_unsupported=True,
            output_dir=self.custom_output_dir,
            suffix="_compressed",
        )

    def _config_signature(self, cfg: CompressionConfig) -> str:
        base = (
            f"{cfg.mode}|{cfg.target_bytes}|{cfg.target_percent}|"
            f"{cfg.best_profile}|{cfg.size_scope}|{int(cfg.allow_format_change)}|{cfg.output_dir}"
        )
        if cfg.mode == "target_size" and cfg.size_scope == "total_batch":
            base += f"|n={self.table.rowCount()}"
        return base

    def _pending_rows(self, sig: str) -> List[int]:
        return [
            r for r in range(self.table.rowCount())
            if self.table.item(r, COL_STATUS).data(ROLE_DONE_SIG) != sig
        ]

    def _update_toolbar_state(self):
        has_rows = self.table.rowCount() > 0
        has_sel = len(self.table.selectedIndexes()) > 0
        self.btn_clear.setEnabled(has_rows and not self._running)
        self.btn_remove.setEnabled(has_sel and not self._running)

    def _refresh_targets_and_summary(self):
        cfg = self._build_config()
        sig = self._config_signature(cfg)
        n = self.table.rowCount()

        paths = [self.table.item(r, COL_NAME).data(ROLE_SRC_PATH) for r in range(n)]
        valid_paths = [p for p in paths if p and os.path.isfile(p)]
        targets = compute_batch_targets(valid_paths, cfg) if valid_paths else {}

        total_orig = 0
        total_out_done = 0
        total_orig_done = 0

        for r in range(n):
            it_name = self.table.item(r, COL_NAME)
            src_p = it_name.data(ROLE_SRC_PATH)
            orig_b = int(it_name.data(ROLE_ORIG_BYTES) or 0)
            total_orig += orig_b

            it_target = self.table.item(r, COL_TARGET)
            t_b = targets.get(src_p)
            if t_b is None:
                prof_label = {
                    "balanced": "Auto · Balanced",
                    "maximum": "Auto · Max",
                    "high_quality": "Auto · HQ",
                }.get(cfg.best_profile, "Auto")
                it_target.setText(prof_label)
            else:
                it_target.setText(f"≤ {format_bytes(t_b)}")

            it_res = self.table.item(r, COL_RESULT)
            out_b = it_res.data(ROLE_OUT_BYTES)
            if out_b is not None:
                total_out_done += int(out_b)
                total_orig_done += orig_b

        if n == 0:
            self.lbl_summary.setText("0 files")
        elif total_orig_done > 0:
            saved = max(0, total_orig_done - total_out_done)
            pct = (saved / total_orig_done * 100.0) if total_orig_done > 0 else 0.0
            self.lbl_summary.setText(
                f"{n} file{'s' if n != 1 else ''}  ·  "
                f"{format_bytes(total_orig_done)} → {format_bytes(total_out_done)}  "
                f"(saved {format_bytes(saved)}, −{pct:.1f}%)"
            )
        else:
            self.lbl_summary.setText(
                f"{n} file{'s' if n != 1 else ''}  ·  {format_bytes(total_orig)} total"
            )

        self._update_toolbar_state()

        if not self._running:
            pending = len(self._pending_rows(sig))
            if n == 0:
                self.btn_run.setText("Compress")
                self.btn_run.setEnabled(False)
            elif pending == 0:
                self.btn_run.setText("Completed")
                self.btn_run.setEnabled(False)
            elif pending < n:
                self.btn_run.setText(f"Compress ({pending})")
                self.btn_run.setEnabled(True)
            else:
                self.btn_run.setText("Compress")
                self.btn_run.setEnabled(True)

    # =========================================================================
    # EXECUTION
    # =========================================================================
    def _set_controls_enabled(self, enabled: bool):
        for w in (
            self.drop_banner, self.btn_mode_best, self.btn_mode_size, self.btn_mode_pct,
            self.cmb_profile, self.spin_size, self.cmb_unit, self.cmb_scope,
            self.spin_pct, self.btn_choose_dir, self.btn_reset_dir, self.chk_optimize_fmt,
        ):
            w.setEnabled(enabled)
        self._update_toolbar_state()

    def _toggle_run(self):
        if self._running and self.worker:
            self.worker.cancel()
            self.btn_run.setEnabled(False)
            self.btn_run.setText("Stopping...")
            return

        n = self.table.rowCount()
        if n == 0:
            return

        cfg = self._build_config()
        sig = self._config_signature(cfg)
        rows = self._pending_rows(sig)
        if not rows:
            return

        # In total_batch mode, run across all rows so budgets match the whole batch
        if cfg.mode == "target_size" and cfg.size_scope == "total_batch":
            rows = list(range(n))

        items = [
            {"row": r, "path": self.table.item(r, COL_NAME).data(ROLE_SRC_PATH)}
            for r in rows
        ]
        for r in rows:
            self.table.item(r, COL_STATUS).setData(ROLE_DONE_SIG, None)
            self.table.item(r, COL_STATUS).setText("Queued")
            self.table.item(r, COL_STATUS).setForeground(QColor("#71717a"))

        self._active_signature = sig
        self._running = True
        self._set_controls_enabled(False)

        self.progress.setValue(0)
        self.progress.setFormat("0%")
        self.btn_run.setText("Stop")
        self.btn_run.setEnabled(True)

        self.worker = BatchCompressionWorker(items=items, config=cfg)
        self.worker.item_started.connect(self._on_item_started)
        self.worker.item_progress.connect(self._on_item_progress)
        self.worker.item_finished.connect(self._on_item_finished)
        self.worker.batch_progress.connect(self._on_batch_progress)
        self.worker.batch_completed.connect(self._on_batch_completed)
        self.worker.start()

    def _on_item_started(self, row: int):
        if 0 <= row < self.table.rowCount():
            it = self.table.item(row, COL_STATUS)
            it.setText("Compressing...")
            it.setForeground(QColor("#3f3f46"))

    def _on_item_progress(self, row: int, pct: int):
        if 0 <= row < self.table.rowCount():
            it = self.table.item(row, COL_STATUS)
            it.setText(f"Compressing · {pct}%")

    def _on_item_finished(self, row: int, ok: bool, result: Optional[CompressionResult], err: str):
        if not (0 <= row < self.table.rowCount()):
            return

        it_res = self.table.item(row, COL_RESULT)
        it_status = self.table.item(row, COL_STATUS)

        if ok and result is not None:
            red = result.reduction_percent
            res_text = f"{format_bytes(result.out_bytes)} (−{red:.1f}%)" if red > 0.05 else format_bytes(result.out_bytes)
            it_res.setText(res_text)
            it_res.setData(ROLE_OUT_BYTES, result.out_bytes)
            it_res.setForeground(QColor("#18181b"))

            status_label = f"Done · {result.note}" if result.note else "Done"
            it_status.setText(status_label)
            it_status.setForeground(QColor("#18181b") if not result.note else QColor("#52525b"))
            it_status.setData(ROLE_OUT_PATH, result.out_path)
            it_status.setData(ROLE_DONE_SIG, self._active_signature)
            it_status.setToolTip(f"Double-click to open: {result.out_path}")
        else:
            it_status.setText(err if err == "Cancelled" else f"Error: {err}")
            it_status.setForeground(QColor("#52525b"))
            it_status.setToolTip(err)

    def _on_batch_progress(self, current: int, total: int):
        self.progress.setMaximum(total)
        self.progress.setValue(current)
        pct = int((current / max(1, total)) * 100)
        self.progress.setFormat(f"{pct}%")

    def _on_batch_completed(self, ok_count: int, fail_count: int, elapsed: float):
        was_cancelled = self.worker.is_cancelled() if self.worker else False
        self._running = False
        self._set_controls_enabled(True)

        if was_cancelled:
            self.progress.setFormat("Stopped")
        elif fail_count == 0:
            self.progress.setValue(1000)
            self.progress.setFormat(f"Done in {elapsed:.1f}s")
        else:
            self.progress.setFormat(f"{ok_count} done, {fail_count} failed")

        self._refresh_targets_and_summary()


def _apply_neutral_light_palette(app: QApplication):
    app.setStyle("Fusion")
    try:
        app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    except Exception:
        pass
    pal = QPalette()
    roles = {
        QPalette.ColorRole.Window: "#f7f7f8",
        QPalette.ColorRole.WindowText: "#18181b",
        QPalette.ColorRole.Base: "#ffffff",
        QPalette.ColorRole.AlternateBase: "#fafafa",
        QPalette.ColorRole.Text: "#18181b",
        QPalette.ColorRole.Button: "#f4f4f5",
        QPalette.ColorRole.ButtonText: "#18181b",
        QPalette.ColorRole.Highlight: "#ededf0",
        QPalette.ColorRole.HighlightedText: "#18181b",
        QPalette.ColorRole.ToolTipBase: "#27272a",
        QPalette.ColorRole.ToolTipText: "#fafafa",
        QPalette.ColorRole.PlaceholderText: "#a1a1aa",
    }
    for role, hex_color in roles.items():
        pal.setColor(role, QColor(hex_color))
    app.setPalette(pal)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Compressor")
    _apply_neutral_light_palette(app)
    win = CompressorWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
