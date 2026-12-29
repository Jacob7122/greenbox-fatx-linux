"""Pieces shared by the Greenbox window and its dialogs: wording, icons, the worker thread, small widgets."""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass

from PySide6.QtCore import QByteArray, QEvent, QRectF, Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from .fatx import Cancelled, FatxError

APP = "Greenbox"
GIB = 1 << 30
SECTOR = 512
F_START = 0x1DD156000
LBA28_END = 0x0FFFFFFF * SECTOR
LBA32_END = 0xFFFFFFFF * SECTOR
FIXED = [  # letter, purpose, offset, size, in on-disk order
    ("X", "Cache", 0x80000, 0x2EE00000), ("Y", "Cache", 0x2EE80000, 0x2EE00000),
    ("Z", "Cache", 0x5DC80000, 0x2EE00000), ("C", "System", 0x8CA80000, 0x1F400000),
    ("E", "Data", 0xABE80000, 0x1312D6000),
]
PURPOSE = {**{row[0]: row[1] for row in FIXED}, "F": "Extended", "G": "Extended", "FATX": "Single partition"}
READONLY, HIDDEN, SYSTEM, DIRECTORY, ARCHIVE = 0x01, 0x02, 0x04, 0x10, 0x20
MAX_NAME = 42
FORBIDDEN = set('<>=?:;"*+,/\\|')
TYPES = {
    "xbe": "Xbox program", "xbx": "Xbox data", "xip": "Dashboard archive", "xtf": "Xbox font",
    "xmv": "Xbox video", "xwb": "Sound bank", "wma": "WMA audio", "iso": "Disc image",
    "ini": "Settings", "cfg": "Settings", "txt": "Text", "xml": "XML document", "zip": "Zip archive",
}


# --------------------------------------------------------------------------- small helpers

def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    value = float(n)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if value < 100 else f"{value:.0f} {unit}"
    return ""


def type_name(entry) -> str:
    if entry.is_dir:
        return "Folder"
    ext = entry.name.rsplit(".", 1)[-1].lower() if "." in entry.name else ""
    return TYPES.get(ext) or (f"{ext.upper()} file" if ext else "File")


def when(value) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else "Unknown"


def join(folder: str, name: str) -> str:
    return folder.rstrip("/") + "/" + name


def parent(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[0] or "/"


def name_problem(name: str) -> str:
    """Why this cannot be a FATX name, or an empty string if it can."""
    if not name:
        return "Enter a name."
    if name in (".", ".."):
        return "That name is reserved."
    bad = sorted({c for c in name if c in FORBIDDEN or ord(c) < 32 or ord(c) >= 127})
    if bad:
        return "Xbox names cannot contain " + " ".join(c if c.isprintable() else "control characters" for c in bad)
    if len(name) > MAX_NAME:
        return f"Xbox names hold {MAX_NAME} characters at most. This one has {len(name)}."
    return ""


def default_cluster(size: int) -> int:
    for limit, kib in ((256, 16), (512, 32), (1024, 64)):
        if size <= limit * GIB:
            return kib * 1024
    return 128 * 1024


def readable_error(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    if isinstance(exc, PermissionError):
        return f"You do not have permission to open this. {text}"
    if isinstance(exc, FatxError):
        return text
    if isinstance(exc, OSError):
        where = f" ({exc.filename})" if exc.filename else ""
        return f"{exc.strerror or text}{where}"
    return f"{type(exc).__name__}: {text}"


def tree_size(path: str) -> int:
    """Bytes in a local file or tree, not following links."""
    if os.path.islink(path):
        return 0
    if not os.path.isdir(path):
        return os.path.getsize(path)
    total = 0
    for folder, _dirs, files in os.walk(path):
        for name in files:
            full = os.path.join(folder, name)
            if not os.path.islink(full):
                total += os.path.getsize(full)
    return total


def device_name(path: str) -> str:
    return os.path.basename(path.rstrip("/")) or path


def device_block_reason(dev) -> str:
    if dev.is_system:
        return "This computer is using it"
    if dev.in_use:
        return "In use by another program or volume"
    if not dev.size:
        return "No media, or the drive is locked"
    return ""


# --------------------------------------------------------------------------- icons

GLYPHS = {
    "back": '<path d="M15 5l-7 7 7 7"/>', "forward": '<path d="M9 5l7 7-7 7"/>',
    "up": '<path d="M12 20V5M5 12l7-7 7 7"/>',
    "image": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    "drive": '<rect x="3" y="6" width="18" height="12" rx="2"/><path d="M3 13h18M16.5 15.6h1"/>',
    "in": '<path d="M12 4v11M7 10.500l5 5 5-5M4 20h16"/>', "out": '<path d="M12 16V4M7 9l5-5 5 5M4 20h16"/>',
    "newfolder": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM12 10.500v6M9 13.500h6"/>',
    "delete": '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5"/>',
    "more": '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
    "file": '<path d="M6 3h8l4 4v14H6zM14 3v4h4"/>',
    "program": '<rect x="4" y="4" width="16" height="16" rx="3"/><path d="M10 8.500v7l5.500-3.500z"/>',
    "refresh": '<path d="M19 12a7 7 0 1 1-2-5M19 3v5h-5"/>',
}


def glyph(name: str, color: QColor, size: int = 20, fill: float = 0.0) -> QPixmap:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="{color.name()}" '
           f'fill-opacity="{fill}" stroke="{color.name()}" stroke-width="1.6" stroke-linecap="round" '
           f'stroke-linejoin="round">{GLYPHS[name]}</svg>')
    ratio = 2
    pixmap = QPixmap(size * ratio, size * ratio)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    QSvgRenderer(QByteArray(svg.encode())).render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


def icon(name: str, palette: QPalette, fill: float = 0.0, role=QPalette.WindowText) -> QIcon:
    result = QIcon(glyph(name, palette.color(QPalette.Active, role), fill=fill))
    result.addPixmap(glyph(name, palette.color(QPalette.Disabled, role), fill=fill), QIcon.Disabled)
    result.addPixmap(glyph(name, palette.color(QPalette.HighlightedText), fill=fill), QIcon.Selected)
    return result


def muted(palette: QPalette, role=QPalette.WindowText) -> QColor:
    color = QColor(palette.color(role))
    color.setAlphaF(0.68)
    return color


def is_dark(palette: QPalette) -> bool:
    return palette.color(QPalette.Window).lightness() < 128


def warn_color(palette: QPalette) -> QColor:
    return QColor("#f0a94a") if is_dark(palette) else QColor("#9a5300")


class Muted(QLabel):
    """Secondary text that follows the palette when the theme changes."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._tint()

    def _tint(self):
        palette = QPalette()
        if palette.color(QPalette.WindowText) == getattr(self, "_base", None):
            return
        self._base = QColor(palette.color(QPalette.WindowText))
        palette.setColor(QPalette.WindowText, muted(palette))
        self.setPalette(palette)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.ApplicationPaletteChange, QEvent.ThemeChange):
            self._tint()


# --------------------------------------------------------------------------- worker

class Task(QThread):
    progressed = Signal(object, object, str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn
        self.stop = threading.Event()
        self.result = None
        self.error: BaseException | None = None
        self._last = 0.0

    def run(self):
        try:
            self.result = self.fn(self)
        except BaseException as exc:  # reported on the UI thread
            self.error = exc

    def cancelled(self) -> bool:
        return self.stop.is_set()

    def check(self):
        if self.stop.is_set():
            raise Cancelled("Cancelled")

    def progress(self, done, total, name=""):
        now = time.monotonic()
        if now - self._last > 0.05 or done >= total:
            self._last = now
            self.progressed.emit(done, total, str(name))


class ProgressDialog(QDialog):
    def __init__(self, title, task: Task, cancellable, writing, parent, note=""):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setWindowModality(Qt.WindowModal)
        self.setMinimumWidth(420)
        self.task, self.cancellable, self.finished_ok = task, cancellable, False
        self.started = time.monotonic()
        self.count = ""
        self.name = QLabel(title)
        self.name.setTextFormat(Qt.PlainText)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setTextVisible(False)
        if not cancellable:
            note = " ".join(filter(None, (note, "This step cannot be interrupted.",
                                          "Do not unplug the drive." if writing else "")))
        self.note = Muted(note)
        self.note.setWordWrap(True)
        self.note.setVisible(bool(note))
        self.detail = Muted()
        self.button = QPushButton("Cancel")
        self.button.setVisible(cancellable)
        self.button.clicked.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(self.detail, 1)
        row.addWidget(self.button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 14)
        layout.setSpacing(10)
        layout.addWidget(self.name)
        layout.addWidget(self.bar)
        layout.addWidget(self.note)
        layout.addLayout(row)
        task.progressed.connect(self.update_progress)

    def update_progress(self, done, total, name):
        if self.task.cancelled():
            return
        metrics = self.name.fontMetrics()
        if name:
            self.name.setText(metrics.elidedText(name, Qt.ElideMiddle, max(self.width() - 40, 300)))
        if not total:
            return
        self.bar.setRange(0, 1000)
        self.bar.setValue(int(min(done / total, 1) * 1000))
        elapsed = time.monotonic() - self.started
        speed = f", {human_size(int(done / elapsed))}/s" if elapsed > 1 and done else ""
        if self.count:
            self.detail.setText(f"{done:,} of {total:,} {self.count}")
        else:
            self.detail.setText(f"{human_size(done)} of {human_size(total)}{speed}")

    def reject(self):  # Escape, the close button and Cancel all land here
        if self.cancellable and not self.task.cancelled():
            self.task.stop.set()
            self.button.setEnabled(False)
            self.bar.setRange(0, 0)
            self.detail.setText("Stopping safely...")

    def closeEvent(self, event):
        if not self.finished_ok:
            event.ignore()
            self.reject()

    def done_with(self):
        self.finished_ok = True
        self.hide()
        self.deleteLater()


@dataclass
class PartInfo:
    letter: str
    size: int
    label: str = ""
    formatted: bool = False
    total: int = 0
    free: int = 0
    cluster: int = 0
    error: str = ""

    @property
    def used(self):
        return max(self.total - self.free, 0)


class LayoutBar(QWidget):
    """Proportional strip of a disk's partitions, with a readable minimum width."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []
        self.setFixedHeight(44)
        self.setMinimumWidth(360)

    def set_rows(self, rows):
        self.rows = rows
        self.setAccessibleName("Layout: " + ", ".join(f"{r[0]} {human_size(r[3])}" for r in rows))
        self.update()

    def paintEvent(self, _event):
        if not self.rows:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        gap, least = 2, 26
        space = self.width() - gap * (len(self.rows) - 1)
        spare = max(space - least * len(self.rows), 0)
        total = sum(r[3] for r in self.rows)
        accent = self.palette().color(QPalette.Highlight)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()), 6, 6)
        painter.setClipPath(clip)
        x = 0.0
        for letter, purpose, _offset, size in self.rows:
            width = least + spare * size / total
            color = QColor(accent)
            color.setAlphaF({"Cache": 0.22, "System": 0.36, "Data": 0.5}.get(purpose, 1.0))
            rect = QRectF(x, 0, width, self.height())
            painter.fillRect(rect, color)
            strong = purpose == "Extended"
            painter.setPen(self.palette().color(QPalette.HighlightedText if strong else QPalette.WindowText))
            text = f"{letter}  {human_size(size)}" if width > 110 else letter
            painter.drawText(rect, Qt.AlignCenter, text)
            x += width + gap


class LayoutTable(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(24)
        self.grid.setVerticalSpacing(3)
        self.grid.setColumnStretch(1, 1)

    def set_rows(self, rows, clusters=None):
        while self.grid.count():
            widget = self.grid.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        for column, text in enumerate(("Drive", "Use", "Size", "Cluster")):
            self.grid.addWidget(Muted(text), 0, column, Qt.AlignRight if column > 1 else Qt.AlignLeft)
        for i, (letter, purpose, _offset, size) in enumerate(rows, 1):
            cluster = (clusters or {}).get(letter) or (default_cluster(size) if letter in "FG" else 16384)
            for column, text in enumerate((f"{letter}:", purpose, human_size(size), human_size(cluster).replace(".0", ""))):
                self.grid.addWidget(QLabel(text), i, column, Qt.AlignRight if column > 1 else Qt.AlignLeft)


# --------------------------------------------------------------------------- dialogs

def heading(text):
    label = QLabel(text)
    font = label.font()
    font.setPointSizeF(font.pointSizeF() * 1.25)
    font.setWeight(QFont.DemiBold)
    label.setFont(font)
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    return label


def dialog_layout(dialog):
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(20, 18, 20, 16)
    layout.setSpacing(12)
    return layout


class ConfirmErase(QWidget):
    """'Type sdb to confirm' row that drives a destructive button."""

    def __init__(self, name, button, parent=None):
        super().__init__(parent)
        self.name, self.button = name, button
        self.edit = QLineEdit()
        self.edit.setAccessibleName(f"Type {name} to confirm")
        prompt = QLabel(f"Type <b>{name.replace('&', '&amp;').replace('<', '&lt;')}</b> to confirm")
        prompt.setWordWrap(True)
        prompt.setBuddy(self.edit)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(prompt)
        layout.addWidget(self.edit)
        button.setEnabled(False)
        self.edit.textChanged.connect(lambda text: button.setEnabled(text == name))


@dataclass
class Source:
    """What is open: an image file or a device."""
    path: str
    is_device: bool = False
    model: str = ""
    writable: bool = False

    @property
    def name(self):
        return device_name(self.path)

    @property
    def description(self):
        return (self.model or "Drive") if self.is_device else "Disk image"


@dataclass
class Location:
    letter: str = ""
    path: str = "/"
