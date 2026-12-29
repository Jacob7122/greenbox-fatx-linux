"""Partition and disk tools of the Greenbox window: their dialogs, and the steps that run them.

ToolsMixin is part of MainWindow. Each tool asks in a dialog, works through MainWindow.run() and,
if it changed the disk, ends in _rewrite(), which reads the whole layout again.
"""
from __future__ import annotations

import os
import re
import shutil
import time
from datetime import datetime

from PySide6.QtCore import QAbstractTableModel, QEvent, QModelIndex, QSettings, QSortFilterProxyModel, Qt, QTimer
from PySide6.QtGui import QFontDatabase, QPalette, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QPlainTextEdit,
    QPushButton, QSizePolicy, QTextEdit, QTreeView, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
    QWidget,
)

from . import atasec, backup, devices, disk as diskmod, eeprom, formatting, parttable, recover, repair, sectors
from .fatx import Cancelled, FatxError, Volume
from .gui_common import (
    F_START, GIB, PURPOSE, SECTOR, ConfirmErase, LayoutBar, LayoutTable, Location, Muted, Source, device_name,
    dialog_layout, heading, human_size, muted, readable_error, warn_color, when,
)

FIXED_LETTERS = ("X", "Y", "Z", "C", "E")
IMAGES = "Disk images (*.img *.bin *.raw *.dd *.hdd);;All files (*)"


# --------------------------------------------------------------------------- small pieces

def shown_letter(letter):
    return f"{letter}:" if len(letter) == 1 else "this partition"


def cluster_text(size):
    return human_size(size).replace(".0", "")


def sentences(notes):
    """Engine notes as readable sentences: capital letter, full stop, sizes in units."""
    out = []
    for note in notes:
        note = re.sub(r"\b(\d{1,3}(?:,\d{3}){2,})(?: bytes)?", lambda m: human_size(int(m[1].replace(",", ""))), note.strip())
        out.append(note[:1].upper() + note[1:] + ("" if note.endswith(".") else "."))
    return " ".join(out)


def paragraph(text=""):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    return label


def note_label(text=""):
    label = Muted(text)
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    return label


def value_label(text):
    label = paragraph(text)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


def facts_form(rows):
    form = QFormLayout()
    form.setHorizontalSpacing(20)
    form.setLabelAlignment(Qt.AlignLeft)
    for name, value in rows:
        form.addRow(Muted(name), value if isinstance(value, QWidget) else value_label(value))
    return form


def fixed_font():
    return QFontDatabase.systemFont(QFontDatabase.FixedFont)


def stamped(name, ending):
    return f"{name}-{datetime.now():%Y-%m-%d}{ending}"


class PathRow(QWidget):
    """A path field with a Browse button. mode: "save" for a new file, "open" for an existing one."""

    def __init__(self, path="", mode="save", title="", filters="All files (*)", parent=None):
        super().__init__(parent)
        self.mode, self.title, self.filters = mode, title, filters
        self.edit = QLineEdit(path)
        self.edit.setAccessibleName(title)
        self.button = QPushButton("Browse...")
        self.button.setAutoDefault(False)
        self.button.clicked.connect(self.browse)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.edit, 1)
        row.addWidget(self.button)

    def browse(self):
        start = self.edit.text() or QSettings("Greenbox", "Greenbox").value("local", "")
        if self.mode == "save":
            path, _ = QFileDialog.getSaveFileName(self, self.title, start, self.filters,
                                                  options=QFileDialog.DontConfirmOverwrite)
        else:
            path, _ = QFileDialog.getOpenFileName(self, self.title, start, self.filters)
        if path:
            self.edit.setText(path)

    def path(self):
        text = self.edit.text().strip()
        return os.path.abspath(os.path.expanduser(text)) if text else ""

    def problem(self):
        text = self.edit.text().strip()
        if self.mode == "open":
            return "" if text and os.path.isfile(self.path()) else ("That file does not exist." if text else "Choose a file.")
        if not text or text.endswith("/"):
            return "Choose where to save the file."
        if not os.path.isdir(os.path.dirname(self.path())):
            return "That folder does not exist."
        if os.path.lexists(self.path()):
            return "A file with that name already exists. Choose another name."
        return ""


class ToolDialog(QDialog):
    """Title, a line of explanation, a body, and one action."""
    compact = False

    def __init__(self, window_title, title, text, action="", parent=None, width=520):
        super().__init__(parent)
        self.setWindowTitle(window_title)
        self.setMinimumWidth(width)
        self.body = dialog_layout(self)
        self.body.addWidget(heading(title))
        self.text = paragraph(text)
        self.text.setVisible(bool(text))
        self.body.addWidget(self.text)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Cancel if action else QDialogButtonBox.Close)
        self.go = self.buttons.addButton(action, QDialogButtonBox.AcceptRole) if action else None
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

    def showEvent(self, event):
        super().showEvent(event)
        self.fit_height()

    def event(self, event):
        # Wrapped text that appears later does not make a dialog grow by itself.
        if event.type() == QEvent.LayoutRequest and self.isVisible() and self.compact \
                and self.body.totalHeightForWidth(self.width()) > self.height():
            QTimer.singleShot(0, self.fit_height)
        return super().event(event)

    def fit_height(self):
        """Take just the height the contents need, unless something in the dialog can use more."""
        if self.compact:
            self.body.activate()
            self.resize(self.width(), max(self.body.totalHeightForWidth(self.width()), self.body.totalMinimumSize().height()))

    def finish(self):
        self.compact = not any(self.body.stretch(i) for i in range(self.body.count()))
        if self.compact:
            self.body.addStretch(1)
        self.body.addWidget(self.buttons)


# --------------------------------------------------------------------------- format and create

class LayoutOptions(QWidget):
    """Which partitions a formatted disk gets, with a live preview from the engine's own plan."""
    CHOICES = (("table-f-max", "One large F"), ("table-split", "F and G, half each"),
               ("table-custom", "F and G, sizes you choose"), ("f-only-no-table", "F up to 137 GB, no partition table"),
               ("stock", "Original partitions only"))

    def __init__(self, total, parent=None):
        super().__init__(parent)
        self.total, self.plan, self.on_change = total, None, lambda: None
        self.preset = QComboBox()
        for key, label in self.CHOICES:
            self.preset.addItem(label, key)
        self.bar, self.table_view, self.note = LayoutBar(), LayoutTable(), note_label()
        self.sizes, self.clusters, self.labels = {}, {}, {}
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)
        grid.addWidget(QLabel("Layout"), 0, 0)
        grid.addWidget(self.preset, 0, 1, 1, 2)
        for row, letter in enumerate("FG", 1):
            label = QLabel(f"{letter}:")
            size, cluster = QDoubleSpinBox(), QComboBox()
            size.setDecimals(2)
            size.setSuffix(" GiB")
            size.setAccessibleName(f"Size of {letter}")
            cluster.setAccessibleName(f"Cluster size of {letter}")
            cluster.addItem("Automatic clusters", None)
            for kib in (16, 32, 64, 128):
                cluster.addItem(f"{kib} KiB clusters", kib * 1024)
            grid.addWidget(label, row, 0)
            grid.addWidget(size, row, 1)
            grid.addWidget(cluster, row, 2)
            self.sizes[letter], self.clusters[letter], self.labels[letter] = size, cluster, label
            size.valueChanged.connect(lambda _value, c=letter: self._resized(c))
            cluster.currentIndexChanged.connect(self.refresh)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addLayout(grid)
        layout.addWidget(self.bar)
        layout.addWidget(self.table_view)
        layout.addWidget(self.note)
        self.preset.currentIndexChanged.connect(self._preset_changed)
        self.no_room = False
        self.set_total(total)

    def set_total(self, total):
        self.total = total
        no_room = total - F_START < formatting.MIN_PARTITION
        if no_room != self.no_room:  # retail-size disks have nothing left for F
            self.no_room = no_room
            self.set_preset("stock" if no_room else "table-f-max")
        self._preset_changed()

    def _preset_changed(self, *_):
        room = max(self.total - F_START, 0) / GIB
        for letter in "FG":
            self._set_size(letter, room / 2, room)
        self.refresh()

    def _set_size(self, letter, value, most=None):
        size = self.sizes[letter]
        size.blockSignals(True)
        if most is not None:
            size.setRange(0, most)
        size.setValue(int(max(value, 0) * 100) / 100)
        size.blockSignals(False)

    def _resized(self, letter):
        """Growing one partition takes the space from the other."""
        other, room = "G" if letter == "F" else "F", max(self.total - F_START, 0) / GIB
        left = room - self.sizes[letter].value()
        if self.sizes[other].value() > left:
            self._set_size(other, left)
        self.refresh()

    def set_preset(self, key):
        self.preset.setCurrentIndex(self.preset.findData(key))

    def make_plan(self):
        key, sizes = self.preset.currentData(), {}
        if key == "table-custom":
            room = self.total - F_START
            g = int(self.sizes["G"].value() * GIB) // 4096 * 4096
            f = int(self.sizes["F"].value() * GIB) // 4096 * 4096
            if 0 < room - f - g < GIB // 50:
                f = (room - g) // 4096 * 4096  # the field shows hundredths; do not waste the rest
            sizes = {"f_size": f, "g_size": g}
        letters = {"stock": "", "f-only-no-table": "F", "table-f-max": "F"}.get(key, "FG")
        clusters = {c: self.clusters[c].currentData() for c in letters if self.clusters[c].currentData()}
        clusters = {c: v for c, v in clusters.items() if sizes.get(f"{c.lower()}_size", 1)}
        return formatting.plan(self.total, key, cluster_sizes=clusters or None, **sizes)

    def refresh(self, *_):
        key = self.preset.currentData()
        self.plan, problem = None, ""
        try:
            self.plan = self.make_plan()
        except FatxError as exc:
            problem = sentences([str(exc)])
        rows = self.rows()
        there = {r[0]: r[3] for r in rows}
        for letter in "FG":
            wanted = letter in there or key == "table-custom"
            for widget in (self.labels[letter], self.sizes[letter], self.clusters[letter]):
                widget.setVisible(wanted)
            self.sizes[letter].setEnabled(key == "table-custom")
            if key != "table-custom" and letter in there:
                self._set_size(letter, there[letter] / GIB)
        if self.plan:
            self.bar.set_rows(rows)
            self.table_view.set_rows(rows, {p.letter: p.cluster_size for p in self.plan.partitions})
        self.note.setText(problem or sentences(self.plan.warnings))
        self.note.setVisible(bool(self.note.text()))
        self.on_change()

    def rows(self):
        return [(p.letter, PURPOSE.get(p.letter, ""), p.offset, p.size)
                for p in sorted(self.plan.partitions, key=lambda p: p.offset)] if self.plan else []


class PreloadOptions(QWidget):
    """A folder or zip per partition, copied in right after the format."""

    def __init__(self, letters, parent=None):
        super().__init__(parent)
        self.on_change = lambda: None
        self.toggle = QCheckBox("Copy files onto the new partitions")
        self.toggle.setToolTip("Everything is checked for names, damage and space before anything is erased.")
        self.panel, self.edits, self.rows = QWidget(), {}, {}
        grid = QGridLayout(self.panel)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setVerticalSpacing(6)
        for i, letter in enumerate(letters):
            edit, button, label = QLineEdit(), QPushButton("Choose"), QLabel(f"{letter}:" if len(letter) == 1 else "Files")
            edit.setPlaceholderText("Folder or zip file, or leave empty")
            edit.setAccessibleName(f"Files for {letter}")
            edit.textChanged.connect(lambda _text: self.on_change())
            button.setAutoDefault(False)
            menu = QMenu(button)
            menu.addAction("Folder...", lambda e=edit: self._folder(e))
            menu.addAction("Zip file...", lambda e=edit: self._zip(e))
            button.setMenu(menu)
            for column, widget in enumerate((label, edit, button)):
                grid.addWidget(widget, i, column)
            self.edits[letter], self.rows[letter] = edit, (label, edit, button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.toggle)
        layout.addWidget(self.panel)
        self.panel.hide()
        self.toggle.toggled.connect(self._toggled)

    def _toggled(self, on):
        self.panel.setVisible(on)
        self.on_change()
        QTimer.singleShot(0, self.window().fit_height)

    def _folder(self, edit):
        path = QFileDialog.getExistingDirectory(self, "Folder to Copy In", edit.text())
        if path:
            edit.setText(path)

    def _zip(self, edit):
        path, _ = QFileDialog.getOpenFileName(self, "Zip File to Copy In", edit.text(), "Zip files (*.zip);;All files (*)")
        if path:
            edit.setText(path)

    def show_letters(self, letters):
        for letter, widgets in self.rows.items():
            for widget in widgets:
                widget.setVisible(letter in letters)

    def sources(self):
        """{letter: path}, only for partitions of the chosen layout."""
        if not self.toggle.isChecked():
            return {}
        return {letter: os.path.abspath(os.path.expanduser(edit.text().strip())) for letter, edit in self.edits.items()
                if edit.text().strip() and not edit.isHidden()}

    def problem(self):
        for letter, path in self.sources().items():
            if not os.path.exists(path):
                return f"{letter}: {path} does not exist."
        return ""


class EraseDialog(ToolDialog):
    """A dialog whose action needs both valid choices and the typed name."""

    def __init__(self, *args, name, **kwargs):
        super().__init__(*args, **kwargs)
        self.confirm = ConfirmErase(name, self.go)
        self.problem = note_label()
        self.confirm.edit.textChanged.connect(self.sync)

    def finish(self):
        self.body.addWidget(self.problem)
        self.body.addWidget(self.confirm)
        super().finish()
        self.confirm.edit.setFocus()
        self.sync()

    def find_problem(self):
        return ""

    def sync(self, *_):
        problem = self.find_problem()
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        self.go.setEnabled(not problem and self.confirm.edit.text() == self.confirm.name)


WIPE_TIP = "Writes zeros over all of it, so deleted files cannot be recovered. This can take hours on a real drive."


class FormatDiskDialog(EraseDialog):
    def __init__(self, name, description, size, parent=None):
        super().__init__("Format Whole Disk", f"Erase everything on {name}?",
                         f"{description}, {human_size(size)}. All files on every partition will be lost, including the "
                         "Xbox dashboard and saved games. This cannot be undone.", "Erase and format disk", parent, 540, name=name)
        self.options = LayoutOptions(size)
        self.wipe = QCheckBox("Overwrite the whole disk with zeros first (slow)")
        self.wipe.setToolTip(WIPE_TIP)
        self.preload = PreloadOptions("CEFG")
        self.options.on_change = self.preload.on_change = self.sync
        for widget in (self.options, self.wipe, self.preload):
            self.body.addWidget(widget)
        self.finish()

    def find_problem(self):
        if self.options.plan:
            self.preload.show_letters([p.letter for p in self.options.plan.partitions])
        return "Choose a layout that fits this disk." if not self.options.plan else self.preload.problem()


class FormatPartitionDialog(EraseDialog):
    def __init__(self, name, rows, letter, parent=None):
        shown = shown_letter(letter)
        row = next(r for r in rows if r[0] == letter)
        size = row[3]
        super().__init__("Format Partition", f"Erase {shown} on {name}?",
                         f"{row[1]}, {human_size(size)}. All files on {shown} will be lost. This cannot be undone."
                         + (" Other partitions are not touched." if len(rows) > 1 else ""),
                         f"Erase and format {shown}", parent, 500, name=name)
        self.letter = letter
        if len(rows) > 1:
            bar = LayoutBar()
            bar.set_rows(rows)
            self.body.addWidget(bar)
        small = letter == "FATX" and size < F_START
        fixed = letter in FIXED_LETTERS
        default = 16384 if fixed or small else formatting.default_cluster_size(size)
        choices = (16,) if fixed else (2, 4, 8, 16) if small else (16, 32, 64, 128)
        self.cluster = QComboBox()
        for kib in choices:
            self.cluster.addItem(f"{kib} KiB" + (" (recommended)" if kib * 1024 == default and not fixed else ""), kib * 1024)
        self.cluster.setCurrentIndex(self.cluster.findData(default))
        self.cluster.setEnabled(not fixed)
        form = QFormLayout()
        form.addRow("Cluster size", self.cluster)
        if fixed:
            form.addRow("", note_label("The console expects 16 KiB here."))
        self.body.addLayout(form)
        self.wipe = QCheckBox(f"Overwrite {shown} with zeros first (slow)")
        self.wipe.setToolTip(WIPE_TIP)
        self.preload = PreloadOptions([letter])
        self.preload.toggle.setText("Copy files onto the new partition")
        self.preload.on_change = self.sync
        self.body.addWidget(self.wipe)
        self.body.addWidget(self.preload)
        self.finish()

    def find_problem(self):
        return self.preload.problem()


class CreateImageDialog(ToolDialog):
    PRESETS = ((8, "8 GB, retail size"), (20, "20 GB"), (120, "120 GB"), (250, "250 GB"), (500, "500 GB"), (1000, "1 TB"))

    def __init__(self, folder, parent=None):
        super().__init__("Create Disk Image", "Create a formatted disk image", "", "Create image", parent, 540)
        self.file = PathRow(os.path.join(folder, "xbox.img"), "save", "Create Disk Image", IMAGES)
        self.path = self.file.edit
        self.size = QComboBox()
        for size, label in self.PRESETS:
            self.size.addItem(label, size)
        self.size.addItem("Custom", None)
        self.custom = QDoubleSpinBox()
        self.custom.setRange(8, 16000)
        self.custom.setDecimals(0)
        self.custom.setSuffix(" GB")
        self.custom.setValue(60)
        size_row = QHBoxLayout()
        size_row.addWidget(self.size)
        size_row.addWidget(self.custom)
        size_row.addStretch(1)
        form = QFormLayout()
        form.addRow("Save as", self.file)
        form.addRow("Size", size_row)
        self.options = LayoutOptions(self.size_bytes())
        self.problem = note_label()
        self.body.addLayout(form)
        self.body.addWidget(self.options)
        self.body.addWidget(self.problem)
        self.finish()
        self.options.on_change = self._sync
        self.size.currentIndexChanged.connect(self._resize)
        self.custom.valueChanged.connect(self._resize)
        self.path.textChanged.connect(self._sync)
        self._resize()

    def size_bytes(self):
        gb = self.size.currentData() or self.custom.value()
        # The 8 GB retail drives were slightly larger than E's end, so keep at least that much.
        return max(int(gb * 10**9), F_START) // SECTOR * SECTOR

    def _resize(self):
        self.custom.setVisible(self.size.currentData() is None)
        self.options.set_total(self.size_bytes())
        self._sync()

    def _sync(self):
        problem = self.file.problem()
        self.problem.setText(problem or "The file grows as you add files, up to the full size.")
        self.go.setEnabled(not problem and self.options.plan is not None)


class MemoryUnitDialog(ToolDialog):
    def __init__(self, folder, parent=None):
        super().__init__("Create Memory Unit Image", "Create a memory unit image",
                         "One small FATX partition, like the memory cards that plug into a controller.", "Create image", parent)
        self.file = PathRow(os.path.join(folder, "memory-unit.img"), "save", "Create Memory Unit Image", IMAGES)
        self.size, self.cluster = QComboBox(), QComboBox()
        for mib in (8, 16, 32, 64, 128, 256, 512, 1024, 2048):
            self.size.addItem(human_size(mib << 20).replace(".0", "") + (", retail size" if mib == 8 else ""), mib << 20)
        for kib in (16, 8, 4, 2):
            self.cluster.addItem(f"{kib} KiB", kib << 10)
        form = QFormLayout()
        form.addRow("Save as", self.file)
        form.addRow("Size", self.size)
        form.addRow("Cluster size", self.cluster)
        self.body.addLayout(form)
        self.body.addWidget(note_label("Not verified on a console: which cluster sizes a real Xbox accepts on a memory unit has "
                                       "not been tested."))
        self.problem = note_label()
        self.body.addWidget(self.problem)
        self.finish()
        self.file.edit.textChanged.connect(self._sync)
        self._sync()

    def _sync(self):
        problem = self.file.problem()
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        self.go.setEnabled(not problem)


# --------------------------------------------------------------------------- back up and restore

class BackupDialog(ToolDialog):
    def __init__(self, name, targets, current, folder, parent=None):
        """targets: [(key, label, offset, size)], the whole disk under the key ""."""
        super().__init__("Back Up", f"Back up {name}", "Makes an exact copy, including free space and deleted files. "
                         "The disk is only read.", "Back up", parent)
        self.name, self.folder = os.path.splitext(name)[0], folder
        self.targets = {t[0]: t for t in targets}
        self.what = QComboBox()
        for key, label, _offset, size in targets:
            self.what.addItem(f"{label}, {human_size(size)}", key)
        self.what.setCurrentIndex(max(self.what.findData(current), 0))
        self.file = PathRow(self.suggest(), "save", "Save Backup As", IMAGES)
        self.verify = QCheckBox("Read the copy back and compare it")
        self.verify.setChecked(True)
        form = QFormLayout()
        form.addRow("Copy", self.what)
        form.addRow("Save as", self.file)
        self.body.addLayout(form)
        self.body.addWidget(self.verify)
        self.anyway = QCheckBox("Try anyway, in case much of the disk is empty")
        self.anyway.toggled.connect(lambda _on: self._sync())
        self.problem = note_label()
        self.body.addWidget(self.problem)
        self.body.addWidget(self.anyway)
        self.finish()
        self.what.currentIndexChanged.connect(self._retarget)
        self.file.edit.textChanged.connect(self._sync)
        self._sync()

    def suggest(self):
        key = self.what.currentData()
        base = f"{self.name}-{key or 'disk'}" if key != "FATX" else self.name
        path, n = os.path.join(self.folder, stamped(base, ".img")), 1
        while os.path.lexists(path):
            n += 1
            path = os.path.join(self.folder, stamped(base, f"-{n}.img"))
        return path

    def _retarget(self):
        self.folder = os.path.dirname(self.file.path()) or self.folder
        self.file.edit.setText(self.suggest())
        self._sync()

    def target(self):
        return self.targets[self.what.currentData()]

    def _sync(self):
        problem, size = self.file.problem(), self.target()[3]
        text, tight = problem, False
        if not problem:
            free = shutil.disk_usage(os.path.dirname(self.file.path())).free
            text = f"{human_size(free)} free there. Empty areas take no space in the copy."
            tight = free < size
            if tight:
                text = (f"The copy may need {human_size(size)}, and only {human_size(free)} is free there. Empty areas take no "
                        "space. If the space runs out, the backup stops and the unfinished copy is deleted.")
        self.anyway.setVisible(tight)
        if tight and not self.anyway.isChecked():
            problem = text
        self.problem.setText(text)
        self.go.setEnabled(not problem)


class RestoreDialog(EraseDialog):
    def __init__(self, name, targets, current, parent=None):
        super().__init__("Restore Backup", f"Restore a backup onto {name}", "Everything in the chosen target is replaced by the "
                         "backup. This cannot be undone.", "Erase and restore", parent, name=name)
        self.targets = {t[0]: t for t in targets}
        self.file = PathRow("", "open", "Choose Backup", IMAGES)
        self.what = QComboBox()
        for key, label, _offset, size in targets:
            self.what.addItem(f"{label}, {human_size(size)}", key)
        self.what.setCurrentIndex(max(self.what.findData(current), 0))
        self.sha = QLineEdit()
        self.sha.setPlaceholderText("Optional. Checked before anything is erased")
        self.smaller = QCheckBox("The backup is from a smaller disk. Restore it anyway")
        self.fit = note_label()
        form = QFormLayout()
        form.addRow("Backup", self.file)
        form.addRow("Restore to", self.what)
        form.addRow("SHA-256", self.sha)
        self.body.addLayout(form)
        self.body.addWidget(self.fit)
        self.body.addWidget(self.smaller)
        self.finish()
        self.file.edit.textChanged.connect(self.sync)
        self.sha.textChanged.connect(self.sync)
        self.what.currentIndexChanged.connect(self.sync)
        self.smaller.toggled.connect(self.sync)

    def target(self):
        return self.targets[self.what.currentData()]

    def find_problem(self):
        self.smaller.hide()
        self.fit.hide()
        problem = self.file.problem()
        if problem:
            return problem
        key, _label, _offset, room = self.target()
        size = os.path.getsize(self.file.path())
        self.fit.setText(f"The backup holds {human_size(size)} and the target {human_size(room)}.")
        self.fit.show()
        if size > room:
            return "The backup is larger than the target."
        if size < room:
            if key:
                return f"A partition backup must be exactly as large as the partition ({room:,} bytes, not {size:,})."
            self.smaller.show()
            if not self.smaller.isChecked():
                return "The backup is smaller than the disk, so the end of the disk would keep its old contents."
        if self.sha.text().strip() and not re.fullmatch(r"\s*[0-9a-fA-F]{64}\s*", self.sha.text()):
            return "A SHA-256 has 64 hexadecimal digits."
        return ""


class ResultDialog(ToolDialog):
    """What came out of a long job, with the text ready to copy."""

    def __init__(self, title, text, rows=(), report="", parent=None):
        super().__init__("Finished", title, text, "", parent, 480)
        if rows:
            self.body.addLayout(facts_form(rows))
        if report:
            box = QPlainTextEdit(report)
            box.setReadOnly(True)
            self.body.addWidget(box, 1)
        copied = report or "\n".join(f"{k}: {v}" for k, v in rows)
        if copied:
            button = self.buttons.addButton("Copy details", QDialogButtonBox.ActionRole)
            button.clicked.connect(lambda: QApplication.clipboard().setText(copied))
        self.finish()


# --------------------------------------------------------------------------- deleted files

CHANCE = {"good": "Good", "partial": "Partly overwritten", "poor": "Overwritten"}
CHANCE_ORDER = {"good": 0, "partial": 1, "poor": 2}


class DeletedModel(QAbstractTableModel):
    HEADERS = ("Name", "Size", "Chance", "Modified", "Was in")

    def __init__(self, items, parent=None):
        super().__init__(parent)
        self.items = items

    def rowCount(self, index=QModelIndex()):
        return 0 if index.isValid() else len(self.items)

    def columnCount(self, index=QModelIndex()):
        return 0 if index.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.HEADERS[section]
        if role == Qt.TextAlignmentRole and orientation == Qt.Horizontal:
            return Qt.AlignVCenter | (Qt.AlignRight if section == 1 else Qt.AlignLeft)
        return None

    @staticmethod
    def folder(item):
        return item.path_hint.rstrip("/").rpartition("/")[0] or "/"

    def data(self, index, role=Qt.DisplayRole):
        item, column = self.items[index.row()], index.column()
        if role == Qt.DisplayRole:
            return (item.name + ("/" if item.is_dir else ""), "Folder" if item.is_dir else human_size(item.size),
                    CHANCE.get(item.chance, item.chance), when(item.modified), self.folder(item))[column]
        if role == Qt.UserRole:
            return item
        if role == Qt.UserRole + 1:  # sort key
            return (item.name.lower(), -1 if item.is_dir else item.size, CHANCE_ORDER.get(item.chance, 3),
                    item.modified.timestamp() if item.modified else 0, item.path_hint.lower())[column]
        if role == Qt.TextAlignmentRole and column == 1:
            return Qt.AlignRight | Qt.AlignVCenter
        if role == Qt.ToolTipRole:
            return item.path_hint
        if role == Qt.ForegroundRole and column:
            palette = QApplication.palette()
            return warn_color(palette) if column == 2 and item.chance != "good" else muted(palette, QPalette.Text)
        return None


class DeletedFilter(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.worst, self.words = 1, ""
        self.setSortRole(Qt.UserRole + 1)

    def choose(self, worst, words):
        self.worst, self.words = worst, words.lower()
        self.invalidate()

    def filterAcceptsRow(self, row, _parent):
        item = self.sourceModel().items[row]
        return CHANCE_ORDER.get(item.chance, 3) <= self.worst and self.words in item.path_hint.lower()


class RecoverDialog(ToolDialog):
    def __init__(self, drive, items, parent=None):
        super().__init__("Recover Deleted Files", f"{len(items):,} deleted item{'s' * (len(items) != 1)} found on {drive}",
                         "Recovered files are copied to this computer. The Xbox disk is not changed. Avoid adding files to it until "
                         "you have what you need.", "Copy to computer...", parent, 640)
        self.resize(800, 520)
        self.model, self.filter = DeletedModel(items, self), DeletedFilter(self)
        self.filter.setSourceModel(self.model)
        self.view = QTreeView()
        self.view.setModel(self.filter)
        self.view.setRootIsDecorated(False)
        self.view.setUniformRowHeights(True)
        self.view.setAllColumnsShowFocus(True)
        self.view.setSortingEnabled(True)
        self.view.sortByColumn(2, Qt.AscendingOrder)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        header = self.view.header()
        header.setStretchLastSection(True)
        for column, width in enumerate((230, 85, 135, 135)):
            self.view.setColumnWidth(column, width)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter by name or folder")
        self.search.setClearButtonEnabled(True)
        self.which = QComboBox()
        for label, worst in (("Worth trying", 1), ("Good chance only", 0), ("Everything found", 2)):
            self.which.addItem(label, worst)
        row = QHBoxLayout()
        row.addWidget(self.search, 1)
        row.addWidget(self.which)
        self.note = note_label()
        self.body.addLayout(row)
        self.body.addWidget(self.view, 1)
        self.body.addWidget(self.note)
        self.finish()
        self.search.textChanged.connect(self._refilter)
        self.which.currentIndexChanged.connect(self._refilter)
        self.view.selectionModel().selectionChanged.connect(lambda *_: self._sync())
        self._refilter()

    def _refilter(self):
        self.filter.choose(self.which.currentData(), self.search.text().strip())
        self._sync()

    def chosen(self):
        return [i.data(Qt.UserRole) for i in self.view.selectionModel().selectedRows(0)]

    def _sync(self):
        items = self.chosen()
        self.go.setEnabled(bool(items))
        shown = self.filter.rowCount()
        size = f", {human_size(sum(i.size for i in items if not i.is_dir))}" if items else ""
        self.note.setText((f"{len(items):,} of {shown:,} selected{size}. " if items else f"{shown:,} shown. ") +
                          "Even a good chance is a guess: files stored in several pieces come back damaged.")


def without_nested(items):
    """Leave out items that a selected folder already brings along."""
    inside, stack = set(), [c for i in items for c in i.children]
    while stack:
        child = stack.pop()
        if id(child) not in inside:
            inside.add(id(child))
            stack += child.children
    return [i for i in items if id(i) not in inside]


def free_name(folder, name):
    stem, ending = os.path.splitext(name)
    path, n = os.path.join(folder, name), 1
    while os.path.lexists(path):
        n += 1
        path = os.path.join(folder, f"{stem} ({n}){ending}")
    return path


# --------------------------------------------------------------------------- partition table

class TableDialog(ToolDialog):
    """Shows the table. Its action buttons close it and leave the choice in `picked`."""

    def __init__(self, name, table, blocked, parent=None):
        text = ("The table on this disk tells a modified BIOS where each partition is." if table else
                "This disk has no partition table. The console uses its built-in layout, and F ends at 137 GB at most.")
        super().__init__("Partition Table", f"Partition table of {name}", text, "", parent, 620)
        self.picked = ""
        if table:
            self.tree = QTreeWidget()
            self.tree.setRootIsDecorated(False)
            self.tree.setHeaderLabels(["Drive", "Label", "First sector", "Size", "In use"])
            for e in table.entries:
                if e.in_use or e.letter in "ECXYZFG":
                    item = QTreeWidgetItem([f"{e.letter}:", e.label, f"{e.offset // SECTOR:,}" if e.size else "",
                                            human_size(e.size) if e.size else "", "Yes" if e.in_use else "No"])
                    for column in (2, 3):
                        item.setTextAlignment(column, Qt.AlignRight | Qt.AlignVCenter)
                    self.tree.addTopLevelItem(item)
            header = self.tree.header()
            header.setStretchLastSection(False)
            header.setSectionResizeMode(QHeaderView.ResizeToContents)
            header.setSectionResizeMode(1, QHeaderView.Stretch)
            rows = self.tree.topLevelItemCount()
            self.tree.setMinimumHeight(min(rows, 14) * (self.fontMetrics().height() + 3) + 30)
            self.body.addWidget(self.tree, 1)
            if table.warnings:
                self.body.addWidget(note_label("Problems: " + sentences(table.warnings)))
        row = QHBoxLayout()
        self.tools = {}
        for key, label, on in (("save", "Save a copy...", True), ("restore", "Restore a copy...", not blocked),
                               ("write", "Write a standard table...", not blocked),
                               ("remove", "Remove table...", not blocked and bool(table))):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.setEnabled(on)
            if not on:
                button.setToolTip(blocked or "There is no table to remove.")
            button.clicked.connect(lambda _=False, k=key: self._pick(k))
            row.addWidget(button)
            self.tools[key] = button
        row.addStretch(1)
        self.body.addLayout(row)
        self.body.addWidget(note_label(blocked or "Changing the table never touches the files in the partitions. The old table is "
                                       "always saved to a file first."))
        self.finish()

    def _pick(self, key):
        self.picked = key
        self.accept()


class TableChangeDialog(ToolDialog):
    """One change to the table: what to write, and where the old table is saved."""
    WORDS = {
        "restore": ("Restore a saved partition table", "The saved table replaces the one on the disk.", "Restore table"),
        "write": ("Write a standard partition table", "Lists the original partitions plus F and G. Nothing is formatted.", "Write table"),
        "remove": ("Remove the partition table", "The console goes back to its built-in layout. F then runs to the end of the disk "
                   "or to 137 GB, and G is lost.", "Remove table"),
    }

    def __init__(self, kind, name, size, folder, parent=None):
        super().__init__("Partition Table", *self.WORDS[kind], parent)
        self.kind = kind
        form = QFormLayout()
        self.source = PathRow("", "open", "Saved Table", "Saved tables (*.bin);;All files (*)")
        self.keep = QCheckBox("Keep F and G where they are now")
        self.keep.setChecked(True)
        self.sizes = {}
        if kind == "restore":
            form.addRow("Saved table", self.source)
        if kind == "write":
            form.addRow("", self.keep)
            room = max(size - F_START, 0) / GIB
            for letter, value in (("F", room), ("G", 0)):
                box = QDoubleSpinBox()
                box.setRange(0, room)
                box.setDecimals(2)
                box.setSuffix(" GiB")
                box.setValue(int(value * 100) / 100)
                box.setEnabled(False)
                self.keep.toggled.connect(box.setDisabled)
                form.addRow(f"{letter}:", box)
                self.sizes[letter] = box
        base = os.path.splitext(name)[0]
        self.backup = PathRow(free_name(folder, stamped(f"{base}-old-table", ".bin")), "save", "Save the Old Table As",
                              "Saved tables (*.bin);;All files (*)")
        form.addRow("Save old table as", self.backup)
        self.body.addLayout(form)
        self.problem = note_label()
        self.body.addWidget(self.problem)
        self.finish()
        for edit in (self.source.edit, self.backup.edit):
            edit.textChanged.connect(self._sync)
        self._sync()

    def _sync(self):
        problem = (self.source.problem() if self.kind == "restore" else "") or self.backup.problem()
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        self.go.setEnabled(not problem)

    def arguments(self):
        if self.kind != "write" or self.keep.isChecked():
            return {}
        return {f"{letter.lower()}_size": int(box.value() * GIB) // 4096 * 4096 for letter, box in self.sizes.items()}


# --------------------------------------------------------------------------- check and repair

class CheckDialog(ToolDialog):
    def __init__(self, name, problems, repairable="", parent=None):
        """repairable: why repair is not available, or empty."""
        count = f"{len(problems)} problem{'s' * (len(problems) != 1)}"
        super().__init__("Check Volume", f"{name} has {count}" if problems else f"{name} has no problems",
                         "Copy out the files you need most before you repair anything." if problems else
                         "Every file and folder is readable and its space is accounted for.", "", parent, 440)
        if problems:
            self.resize(580, 400)
            report = QPlainTextEdit("\n".join(problems))
            report.setReadOnly(True)
            self.body.addWidget(report, 1)
            copy = self.buttons.addButton("Copy report", QDialogButtonBox.ActionRole)
            copy.clicked.connect(lambda: QApplication.clipboard().setText("\n".join(problems)))
            self.repair = self.buttons.addButton("Choose repairs...", QDialogButtonBox.AcceptRole)
            self.repair.setEnabled(not repairable)
            if repairable:
                self.body.addWidget(note_label(f"To repair: {repairable}"))
        self.finish()


class RepairDialog(ToolDialog):
    def __init__(self, name, fixes, undo_path, parent=None):
        super().__init__("Repair Volume", f"{len(fixes)} repair{'s' * (len(fixes) != 1)} suggested for {name}",
                         "Untick what you want to leave alone. Every sector that changes is saved to the undo file first, so the "
                         "repair can be reversed as long as nothing else is written afterwards.", "Repair", parent, 560)
        self.resize(680, 480)
        self.fixes = fixes
        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setHeaderLabels(["Item", "What will be done"])
        self.tree.setColumnWidth(0, 220)
        self.tree.setWordWrap(True)
        for fix in fixes:
            item = QTreeWidgetItem([fix.path or "Whole volume", fix.description])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(0, Qt.Checked)
            item.setToolTip(0, fix.path)
            item.setToolTip(1, fix.description)
            self.tree.addTopLevelItem(item)
        self.file = PathRow(undo_path, "save", "Save Undo File As", "Undo files (*.undo);;All files (*)")
        form = QFormLayout()
        form.addRow("Undo file", self.file)
        self.problem = note_label()
        self.body.addWidget(self.tree, 1)
        self.body.addLayout(form)
        self.body.addWidget(self.problem)
        self.finish()
        self.tree.itemChanged.connect(lambda *_: self._sync())
        self.file.edit.textChanged.connect(self._sync)
        self._sync()

    def chosen(self):
        return [f for i, f in enumerate(self.fixes) if self.tree.topLevelItem(i).checkState(0) == Qt.Checked]

    def _sync(self):
        problem = self.file.problem() or ("" if self.chosen() else "Tick at least one repair.")
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        self.go.setEnabled(not problem)
        self.go.setText(f"Make {len(self.chosen())} repair{'s' * (len(self.chosen()) != 1)}")


class UndoDialog(ToolDialog):
    def __init__(self, name, parent=None):
        super().__init__("Undo Repair", f"Undo a repair on {name}",
                         "Puts back the sectors that a repair changed. Only do this if nothing was added, renamed or deleted on the "
                         "disk since that repair.", "Undo repair", parent)
        self.file = PathRow("", "open", "Choose Undo File", "Undo files (*.undo);;All files (*)")
        form = QFormLayout()
        form.addRow("Undo file", self.file)
        self.body.addLayout(form)
        self.finish()
        self.file.edit.textChanged.connect(self._sync)
        self._sync()

    def _sync(self):
        self.go.setEnabled(not self.file.problem())


# --------------------------------------------------------------------------- sector viewer

class SectorDialog(ToolDialog):
    def __init__(self, window, disk, places, start=0):
        super().__init__("Sector Viewer", "Sectors", "", "", window, 660)
        self.main, self.disk, self.lba, self.hit = window, disk, start, None
        self.last = disk.io.size // SECTOR - 1
        self.go_to = QComboBox()
        self.go_to.setAccessibleName("Jump to")
        self.go_to.addItem("Jump to...", None)
        for label, lba in places:
            self.go_to.addItem(label, lba)
        self.number = QLineEdit()
        self.number.setAccessibleName("Sector number")
        self.number.setToolTip("A sector number, or a hexadecimal one starting with 0x")
        self.number.setMaximumWidth(150)
        self.previous, self.next = QPushButton("Previous"), QPushButton("Next")
        row = QHBoxLayout()
        row.addWidget(QLabel("Sector"))
        row.addWidget(self.number)
        self.of = Muted(f"of {self.last:,}")
        row.addWidget(self.of)
        row.addWidget(self.previous)
        row.addWidget(self.next)
        row.addStretch(1)
        row.addWidget(self.go_to)
        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setFont(fixed_font())
        self.view.setLineWrapMode(QPlainTextEdit.NoWrap)
        metrics = self.view.fontMetrics()
        self.view.setMinimumWidth(metrics.horizontalAdvance("0" * 80) + 34)
        self.view.setMinimumHeight(metrics.lineSpacing() * 32 + 16)
        self.words, self.kind = QLineEdit(), QComboBox()
        self.words.setPlaceholderText("Find on the disk")
        self.kind.addItem("Text", "text")
        self.kind.addItem("Hex bytes", "hex")
        self.search = QPushButton("Find next")
        find = QHBoxLayout()
        find.addWidget(self.words, 1)
        find.addWidget(self.kind)
        find.addWidget(self.search)
        self.note = note_label("Viewing only. Nothing here can change the disk.")
        self.body.addLayout(row)
        self.body.addWidget(self.view, 1)
        self.body.addLayout(find)
        self.body.addWidget(self.note)
        self.finish()
        for button in self.findChildren(QPushButton):  # Enter belongs to the two fields
            button.setAutoDefault(False)
            button.setDefault(False)
        self.previous.clicked.connect(lambda: self.show_sector(self.lba - 1))
        self.next.clicked.connect(lambda: self.show_sector(self.lba + 1))
        self.number.returnPressed.connect(self._typed)
        self.go_to.activated.connect(self._jumped)
        self.search.clicked.connect(self.find_next)
        self.words.returnPressed.connect(self.find_next)
        QTimer.singleShot(0, lambda: self.show_sector(start))

    def _typed(self):
        text = self.number.text().strip().replace(",", "").replace(" ", "")
        try:
            self.show_sector(int(text, 16 if text.lower().startswith("0x") else 10))
        except ValueError:
            self.note.setText("Enter a sector number, such as 1536 or 0x600.")

    def _jumped(self, _index):
        lba = self.go_to.currentData()
        self.go_to.setCurrentIndex(0)
        if lba is not None:
            self.show_sector(lba)

    def show_sector(self, lba, hit=None):
        lba, disk = min(max(lba, 0), self.last), self.disk

        def show(data):
            self.lba, self.hit = lba, hit
            self.number.setText(str(lba))
            self.previous.setEnabled(lba > 0)
            self.next.setEnabled(lba < self.last)
            self.view.setPlainText(sectors.hexdump(data, lba * SECTOR))
            self._mark()

        def failed(error):
            self.lba = lba
            self.number.setText(str(lba))
            self.view.setPlainText("")
            self.note.setText(f"Sector {lba:,} cannot be read. {readable_error(error)}")

        self.main.run("Reading the sector", lambda _task: sectors.read(disk.io, lba, 1), show, cancellable=False,
                      failed=failed, over=self)

    def _mark(self):
        marks = []
        if self.hit:
            start, length = self.hit
            color = QTextCharFormat()
            color.setBackground(self.palette().color(QPalette.Highlight))
            color.setForeground(self.palette().color(QPalette.HighlightedText))
            for i in range(start, min(start + length, SECTOR)):
                line, column = divmod(i, 16)
                block = self.view.document().findBlockByNumber(line)
                for at, width in ((12 + column * 3 + (column >= 8), 2), (63 + column, 1)):
                    mark = QTextEdit.ExtraSelection()
                    mark.cursor = QTextCursor(block)
                    mark.cursor.setPosition(block.position() + at)
                    mark.cursor.setPosition(block.position() + at + width, QTextCursor.KeepAnchor)
                    mark.format = color
                    marks.append(mark)
        self.view.setExtraSelections(marks)

    def pattern(self):
        text = self.words.text()
        if self.kind.currentData() == "hex":
            try:
                return bytes.fromhex(text.replace("0x", ""))
            except ValueError:
                raise FatxError("Hex bytes look like this: 46 41 54 58") from None
        return text.encode("latin-1", "replace")

    def find_next(self):
        try:
            pattern = self.pattern()
        except FatxError as exc:
            self.note.setText(str(exc))
            return
        if not pattern:
            self.note.setText("Enter something to find.")
            return
        disk, start = self.disk, self.lba * SECTOR + (self.hit[0] + 1 if self.hit else 0)

        def found(position):
            if position is None:
                self.note.setText("Not found between here and the end of the disk.")
                return
            lba, at = divmod(position, SECTOR)
            self.note.setText(f"Found in sector {lba:,}, byte {at}.")
            self.show_sector(lba, (at, len(pattern)))

        self.main.run("Searching", lambda task: sectors.find(disk.io, pattern, start, progress=task.progress, cancel=task.cancelled),
                      found, over=self, failed=lambda error: self.note.setText(
                          "Search stopped." if isinstance(error, Cancelled) else readable_error(error)))


# --------------------------------------------------------------------------- drive details

def health_rows(facts):
    """-> (rows, verdict) from devices.health()."""
    rows = [(name, facts.get(key)) for name, key in
            (("Model", "model"), ("Serial number", "serial"), ("Firmware", "firmware")) if facts.get(key)]
    smart = facts.get("smart")
    if not smart:
        return rows, sentences([facts.get("note") or "The drive gives no health information"])
    passed = smart.get("passed")
    rows.append(("Self-assessment", "Unknown" if passed is None else "Passed" if passed else "Failing"))
    for name, key, unit in (("Temperature", "temperature_c", " \u00b0C"), ("Powered on", "power_on_hours", " hours"),
                            ("Bad sectors", "bad_sectors", ""), ("Failing attributes", "failing_attributes", "")):
        if smart.get(key) is not None:
            rows.append((name, f"{smart[key]:,}{unit}"))
    if smart.get("updated"):
        rows.append(("Last read", time.strftime("%Y-%m-%d %H:%M", time.localtime(smart["updated"]))))
    if passed is False:
        return rows, "This drive reports that it is failing. Back it up now."
    if smart.get("bad_sectors") or smart.get("failing_attributes"):
        return rows, "This drive shows wear. Keep a backup of anything you need."
    return rows, ("The drive reports no problems. That is no promise, so keep backups." if passed else
                  "The drive does not say whether it is healthy.")


class DetailsDialog(ToolDialog):
    def __init__(self, title, rows, verdict, parent=None):
        super().__init__("Drive Details and Health", title, "", "", parent, 460)
        self.body.addLayout(facts_form(rows))
        self.body.addWidget(paragraph(verdict))
        copy = self.buttons.addButton("Copy details", QDialogButtonBox.ActionRole)
        copy.clicked.connect(lambda: QApplication.clipboard().setText("\n".join(f"{k}: {v}" for k, v in rows)))
        self.finish()


# --------------------------------------------------------------------------- console keys

HIDDEN_KEY = "\u2022" * 16 + "  hidden"


def spaced(key: bytes) -> str:
    return key.hex(" ").upper()


def read_eeprom(path):
    try:
        size = os.path.getsize(path)
        if size != 256:
            raise FatxError(f"An Xbox EEPROM backup is 256 bytes. This file has {size:,}.")
        with open(path, "rb") as f:
            return eeprom.parse(f.read(257))
    except OSError as exc:
        raise FatxError(f"The file cannot be read. {exc.strerror}") from None


class EepromDialog(ToolDialog):
    def __init__(self, parent=None):
        super().__init__("Console EEPROM", "Look inside an EEPROM backup",
                         "Open the 256-byte file saved from your own console. It is only read, and nothing leaves this computer.",
                         "", parent, 560)
        self.data = None
        self.file = PathRow("", "open", "Open EEPROM Backup", "EEPROM backups (*.bin *.eep);;All files (*)")
        self.body.addWidget(self.file)
        self.fields = {name: value_label("") for name in ("Console version", "Serial number", "Network address", "Region",
                                                          "Video standard", "Checksums", "Hard disk key", "Online key")}
        for name in ("Hard disk key", "Online key"):
            self.fields[name].setFont(fixed_font())
        self.panel = QWidget()
        form = facts_form(self.fields.items())
        form.setContentsMargins(0, 0, 0, 0)
        self.panel.setLayout(form)
        self.show_keys = QCheckBox("Show the keys")
        self.show_keys.setToolTip("Anyone with the hard disk key can unlock this console's drive.")
        self.problem = note_label()
        self.body.addWidget(self.panel)
        self.body.addWidget(self.show_keys)
        self.body.addWidget(self.problem)
        self.finish()
        self.file.edit.textChanged.connect(self.load)
        self.show_keys.toggled.connect(self._keys)
        self.finished.connect(self._forget)
        self.load()

    def load(self):
        self.data, problem = None, ""
        self.show_keys.setChecked(False)
        if self.file.edit.text().strip():
            problem = self.file.problem()
            if not problem:
                try:
                    self.data = read_eeprom(self.file.path())
                except FatxError as exc:
                    problem = sentences([str(exc)])
        self.panel.setVisible(self.data is not None)
        self.show_keys.setVisible(self.data is not None)
        if self.data:
            d = self.data
            for name, value in (("Console version", d.version or "Not recognised"), ("Serial number", d.serial),
                                ("Network address", d.mac), ("Region", d.region or "Not readable"), ("Video standard", d.video),
                                ("Checksums", "Correct" if d.checksums_ok else "Wrong. The backup may be damaged")):
                self.fields[name].setText(value)
            if d.hdd_key is None:
                problem = "The protected part cannot be read, so there is no hard disk key. The backup may be damaged."
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        self._keys()
        QTimer.singleShot(0, self.fit_height)

    def _keys(self):
        shown = self.show_keys.isChecked()
        for name, key in (("Hard disk key", self.data and self.data.hdd_key), ("Online key", self.data and self.data.online_key)):
            label = self.fields[name]
            label.setText("Not readable" if key is None else spaced(key) if shown else HIDDEN_KEY)
            label.setTextInteractionFlags(Qt.TextSelectableByMouse if shown else Qt.NoTextInteraction)

    def _forget(self):
        self.show_keys.setChecked(False)
        self.data = None
        self._keys()


def security_text(state):
    if not state.supported:
        return "This drive has no ATA security, so it can be neither locked nor unlocked."
    text = ("Locked. Its contents cannot be read until it is unlocked." if state.locked else
            "Has a password, but is unlocked for now. It locks when it loses power or is reset." if state.enabled else "This drive has no password.")
    if state.frozen and state.enabled and not state.locked:
        text += " It is frozen, so the password cannot be removed until its power has been off."
    elif state.frozen:
        text += " It is frozen: disconnect and reconnect its power while Linux is running, then read the status again."
    if state.expired:
        text += (" It has had too many wrong passwords. Copy off anything you need before you turn its power off: after that only the "
                 "right password opens it." if state.enabled and not state.locked else
                 " It has had too many wrong passwords. Turn its power off and on before trying again.")
    return text


RECOVERY_FILES = "Drive recovery files (*.json);;All files (*)"


class SecurityDialog(ToolDialog):
    def __init__(self, window):
        super().__init__("Lock or Unlock Drive (Experimental)", "Lock or unlock an Xbox drive",
                         "Experimental, and never tried on a real drive yet. A console with its original BIOS needs its drive locked "
                         "with a password made from the console's own key. Use the EEPROM backup or key of the console this drive "
                         "belongs to.", "", window, 600)
        self.main, self.state, self.key, self.password = window, None, None, None
        self.drive = QComboBox()
        self.drive.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.read_button = QPushButton("Read status")
        row = QHBoxLayout()
        row.addWidget(self.drive, 1)
        row.addWidget(self.read_button)
        self.status = note_label("Looking for drives...")
        self.source = QComboBox()
        self.source.addItem("From an EEPROM backup", "file")
        self.source.addItem("Type the hard disk key", "key")
        self.source.addItem("From a recovery file", "recovery")
        self.file = PathRow("", "open", "Open EEPROM Backup", "EEPROM backups (*.bin *.eep);;All files (*)")
        self.recovery = PathRow("", "open", "Open Recovery File", RECOVERY_FILES)
        self.typed = QLineEdit()
        self.typed.setEchoMode(QLineEdit.Password)
        self.typed.setPlaceholderText("32 hexadecimal digits")
        self.typed.setAccessibleName("Hard disk key")
        self.form = QFormLayout()
        self.form.addRow("Drive", row)
        self.form.addRow("", self.status)
        self.form.addRow("Key", self.source)
        self.form.addRow("", self.file)
        self.form.addRow("", self.typed)
        self.form.addRow("", self.recovery)
        self.key_note = note_label()
        self.form.addRow("", self.key_note)
        self.cycled = QCheckBox("I have turned the drive's power off and on since the last failed try")
        self.cycled.hide()
        self.body.addLayout(self.form)
        self.body.addWidget(self.cycled)
        self.result = paragraph()
        self.result.hide()
        self.body.addWidget(self.result)
        self.lock = self.buttons.addButton("Lock...", QDialogButtonBox.ActionRole)
        self.remove = self.buttons.addButton("Remove password...", QDialogButtonBox.ActionRole)
        self.unlock = self.buttons.addButton("Unlock", QDialogButtonBox.ActionRole)
        self.finish()
        self.read_button.clicked.connect(self.read_status)
        self.drive.currentIndexChanged.connect(self._forget_state)
        self.source.currentIndexChanged.connect(self._sync)
        self.file.edit.textChanged.connect(self._sync)
        self.typed.textChanged.connect(self._sync)
        self.recovery.edit.textChanged.connect(self._sync)
        self.lock.clicked.connect(self.ask_lock)
        self.unlock.clicked.connect(lambda: self.act("unlock"))
        self.remove.clicked.connect(lambda: self.act("disable"))
        self.finished.connect(self._forget_key)
        for button in self.findChildren(QPushButton):  # Enter must never send anything to a drive
            button.setAutoDefault(False)
        self._sync()
        QTimer.singleShot(0, self.list_drives)

    def list_drives(self):
        def show(found):
            self.drive.clear()
            for dev in found:
                if not (dev.is_system or dev.in_use):
                    self.drive.addItem(f"{dev.model or 'Drive'} ({device_name(dev.path)}, {human_size(dev.size)})", dev.path)
            self.status.setText("Read the status first. Your system will ask for your password." if self.drive.count() else
                                "No idle drive was found. Connect the drive to a SATA or IDE port, then reopen this window.")
            self._sync()

        self.main.run("Looking for drives", lambda _task: devices.list_devices(), show, over=self,
                      failed=lambda error: self.status.setText(readable_error(error)))

    def _forget_state(self):
        self.state = None
        self.status.setText("Read the status first. Your system will ask for your password.")
        self.cycled.hide()
        self.cycled.setChecked(False)
        self._sync()

    def _forget_key(self):
        self.typed.clear()
        self.key = self.password = None

    def _sync(self):
        kind = self.source.currentData()
        by_file, by_recovery = kind == "file", kind == "recovery"
        self.form.setRowVisible(self.file, by_file)
        self.form.setRowVisible(self.typed, kind == "key")
        self.form.setRowVisible(self.recovery, by_recovery)
        self.key, self.password, note = None, None, ""
        try:
            if by_file and self.file.edit.text().strip():
                note = self.file.problem()
                if not note:
                    self.key = read_eeprom(self.file.path()).hdd_key
                    note = "Key found. It is not shown here." if self.key else "This backup has no readable hard disk key."
            elif by_recovery and self.recovery.edit.text().strip():
                note = self.recovery.problem()
                if not note and not self.state:
                    note = "Read the drive's status, so that the file can be compared with the drive."
                elif not note:
                    self.password = atasec.load_recovery(self.recovery.path(), self.state)
                    note = "This file belongs to this drive."
            elif kind == "key" and self.typed.text().strip():
                self.key = eeprom.parse_hdd_key(self.typed.text())
            if self.key and self.state:
                self.password = eeprom.hdd_password(self.key, self.state.model, self.state.serial)
        except FatxError as exc:
            note = sentences([str(exc)])
        self.key_note.setText(note)
        self.form.setRowVisible(self.key_note, bool(note))
        self.read_button.setEnabled(self.drive.count() > 0)
        ready = bool(self.state and self.password and not self.state.frozen and not self.state.expired)
        self.lock.setEnabled(ready and self.state.supported and not self.state.enabled and not by_recovery)
        self.unlock.setEnabled(ready and self.state.locked)
        self.remove.setEnabled(ready and self.state.enabled and not self.state.locked)
        self.lock.setToolTip("" if self.lock.isEnabled() else
                             "Needs the status of a drive without a password, and the console's EEPROM backup or key.")
        self.unlock.setToolTip("" if self.unlock.isEnabled() else
                               "Needs the status of a locked drive, and the key or recovery file.")
        self.remove.setToolTip("" if self.remove.isEnabled() else
                               "Needs an unlocked drive that has a password, and the key or recovery file.")

    def _show_state(self, state):
        self.state = state
        self.status.setText(security_text(state))
        self._sync()

    def say(self, text):
        self.result.setText(text)
        self.result.setVisible(bool(text))
        QTimer.singleShot(0, self.fit_height)

    def read_status(self):
        path = self.drive.currentData()
        self.say("")
        self.main.run("Reading the drive's status", lambda _task: atasec.status(path), self._show_state, cancellable=False,
                      over=self, failed=lambda error: self.status.setText(sentences([readable_error(error)])))

    def ask_lock(self):
        path, password, state = self.drive.currentData(), self.password, self.state
        if not (path and password and state):
            return
        serial = re.sub(r"[^A-Za-z0-9-]+", "", state.serial) or "drive"
        start = os.path.join(QSettings("Greenbox", "Greenbox").value("local", "") or os.path.expanduser("~"),
                             stamped(f"xbox-drive-{serial}-password", ".json"))
        file, _ = QFileDialog.getSaveFileName(self, "Save Recovery File", start, RECOVERY_FILES,
                                              options=QFileDialog.DontConfirmOverwrite)
        if not file:
            return
        file, typed = os.path.abspath(file), self.source.currentData() == "key"
        if os.path.lexists(file):
            self.say("A file with that name already exists. Choose a new name for the recovery file.")
            return
        if not self.main.ask(
                f"Lock {self.drive.currentText()}?",
                f"Drive serial number: {state.serial.strip()}\n\n"
                "Use the key of the console that will use this drive. A console with its original BIOS refuses a drive locked with "
                "another console's key." + (" Greenbox cannot tell whether a typed key is right, so check it again." if typed else "") +
                "\n\nNothing on the drive changes, and it stays readable until it loses power or is reset. After that it opens only in that console, "
                "or with its key or the recovery file.\n\n"
                f"The password will be saved in {file}. Keep a copy away from this drive.\n\n"
                "Leave the drive's power on, and the computer awake, until Greenbox says it is done.", "Lock drive", True):
            return
        cycled = self.cycled.isChecked()

        def done(after):
            self._show_state(after)
            self.cycled.hide()
            self.say("The password is set. The drive stays readable until it loses power or is reset, and then it is locked. "
                     f"Recovery file: {file}\n\n{atasec.LOCKED_NOTE}")

        def failed(error):
            if isinstance(error, atasec.AttemptFailed):     # what was read before may no longer be true
                self._forget_state()
                self.status.setText("Read the status again to see whether the drive has a password.")
            else:
                self.cycled.setChecked(False)
                self.cycled.show()
            self.say(sentences([readable_error(error)]))

        self.say("")
        self.main.run("Locking the drive", lambda _task: atasec.lock(path, password, file, power_cycled=cycled),
                      done, writes=True, cancellable=False, failed=failed, over=self,
                      note="Do not disconnect the drive, turn off its power or let the computer sleep.")

    def act(self, kind):
        path, password, state = self.drive.currentData(), self.password, self.state
        if not (path and password and state):
            return
        if kind == "disable" and not self.main.ask(
                "Remove the drive's password?",
                "A console with its original BIOS refuses a drive without its password. You can lock the drive again later, but only "
                "with that console's EEPROM backup or key.", "Remove password", True):
            return
        cycled, call = self.cycled.isChecked(), atasec.unlock if kind == "unlock" else atasec.disable

        def done(after):
            self._show_state(after)
            self.cycled.hide()
            self.say("The drive is unlocked. Close this window and open it with Open Drive. If it is not listed there, refresh the "
                     "list." if kind == "unlock" else "The password is gone.")

        def failed(error):
            if isinstance(error, atasec.LockFailed):    # its power must stay on
                self._forget_state()
                self.status.setText("Read the status again to see whether the drive has a password.")
            else:
                self.cycled.setChecked(False)
                self.cycled.show()
            self.say(sentences([readable_error(error)]))

        self.main.run("Unlocking the drive" if kind == "unlock" else "Removing the password",
                      lambda _task: call(path, password, power_cycled=cycled),
                      done, writes=True, cancellable=False, failed=failed, over=self)


# --------------------------------------------------------------------------- the steps

class StoppableIO:
    """Read-only view of a BlockIO that lets a check without a cancel option be stopped."""
    writable = False

    def __init__(self, io, task):
        self._io, self._task, self.size, self.path = io, task, io.size, io.path

    def pread(self, offset, n):
        self._task.check()
        return self._io.pread(offset, n)

    def flush(self):
        pass


def check_stoppable(disk, letter, task):
    """Volume.check() on a second, read-only view of the partition."""
    disk.flush()
    part = disk.partition(letter)
    try:
        problems = Volume(StoppableIO(disk.io, task), part.offset, part.size).check()
    finally:
        task.check()  # check() lists read errors as problems, and a cancel looks like one
    return problems


class ToolsMixin:
    """Needs run(), ask(), show_error(), run_dialog(), reload() and the state of MainWindow."""

    # ---- shared steps

    def _targets(self):
        whole = [] if any(p.letter == "FATX" for p in self.disk.partitions) else [("", "Whole disk", 0, self.disk.io.size)]
        parts = [p for p in sorted(self.disk.partitions, key=lambda p: p.offset) if p.offset + p.size <= self.disk.io.size]
        return whole + [(p.letter, f"{p.letter}: {PURPOSE.get(p.letter, '')}".strip() if len(p.letter) == 1 else "Whole image",
                         p.offset, p.size) for p in parts]

    def _rewrite(self, title, fn, message="", then=None, cancellable=False, note="", stopped=""):
        """Run fn(task), which may change anything on the disk, then read the layout again."""
        disk = self.disk

        def look():
            disk.reload()
            return self._survey(disk)

        def work(task):
            disk.flush()
            try:
                result, error = fn(task), None
                disk.io.flush()
            except Exception as exc:
                result, error = None, exc
            return result, error, look()

        def done(outcome):
            result, error, infos = outcome
            self.infos = infos
            self.back_stack, self.forward_stack, self.cut = [], [], None
            self._clear_drag_cache()
            if isinstance(error, Cancelled):
                self.show_error(f"{title}: stopped", stopped or sentences([str(error)]))
            elif error:
                self.show_error(f"{title}: failed", readable_error(error))
            else:
                if message:
                    self.statusBar().showMessage(message, 8000)
                if then:
                    then(result)
            if not self.task:  # `then` may have started another change, which ends here too
                self._show_partitions(Location(self.here.letter))

        def failed(error):  # the disk itself can no longer be read
            self.show_error(f"{title}: failed", readable_error(error))
            self._forget_disk()

        return self.run(title, work, done, writes=True, cancellable=cancellable, failed=failed, note=note)

    # ---- format and create

    def format_partition(self):
        if self.tool_block("format"):
            return
        letter, disk = self.here.letter, self.disk
        dialog = FormatPartitionDialog(self.source.name, self._rows(), letter, self)
        if self.run_dialog(dialog):
            cluster, wipe, preload = dialog.cluster.currentData(), dialog.wipe.isChecked(), dialog.preload.sources().get(letter)
            self._format(f"Formatting {letter}", wipe, preload, lambda task: formatting.format_partition(
                disk, letter, cluster, wipe=wipe, preload=preload, progress=task.progress, cancel=task.cancelled))

    def format_disk(self):
        if self.tool_block("format_disk"):
            return
        disk = self.disk
        dialog = FormatDiskDialog(self.source.name, self.source.description, disk.io.size, self)
        if self.run_dialog(dialog):
            plan, wipe, preload = dialog.options.plan, dialog.wipe.isChecked(), dialog.preload.sources()
            self._format("Formatting the disk", wipe, preload, lambda task: formatting.apply(
                disk, plan, wipe=wipe, preload=preload, progress=task.progress, cancel=task.cancelled))

    def _format(self, title, wipe, preload, fn):
        """A plain format takes a moment and must finish. Wiping and copying can stop, at a price."""
        slow = bool(wipe or preload)

        def finished(skipped):
            if skipped:
                self.show_error("Some items were left out", "Links and special files cannot be stored on an Xbox disk:\n"
                                + "\n".join(str(s) for s in skipped[:10]))

        self._rewrite(title, fn, "Format finished", finished, cancellable=slow,
                      note="You can cancel, but the old files are lost once erasing starts, and you must format again." if slow
                      else "Stopping halfway would leave it unusable.",
                      stopped="If erasing had started, the old files are gone and the format is not complete. Format again before "
                      "using it.")

    def create_image(self):
        dialog = CreateImageDialog(self._local_folder(), self)
        if not self.run_dialog(dialog):
            return
        path, size, plan = dialog.file.path(), dialog.size_bytes(), dialog.options.plan

        def work(_task):
            diskmod.create_image(path, size)
            try:
                with diskmod.Disk(diskmod.BlockIO(path, writable=True)) as made:
                    formatting.apply(made, plan)
            except BaseException:
                os.unlink(path)
                raise

        self.run("Creating the image", work, lambda _: self.open_source(Source(path)), writes=True, cancellable=False)

    def create_memory_unit(self):
        dialog = MemoryUnitDialog(self._local_folder(), self)
        if self.run_dialog(dialog):
            path, size, cluster = dialog.file.path(), dialog.size.currentData(), dialog.cluster.currentData()
            self.run("Creating the image", lambda _task: formatting.create_memory_unit(path, size, cluster),
                     lambda _: self.open_source(Source(path)), writes=True, cancellable=False)

    # ---- back up and restore

    def backup_disk(self):
        if self.tool_block("backup"):
            return
        disk = self.disk
        dialog = BackupDialog(self.source.name, self._targets(), "", self._local_folder(), self)
        if not self.run_dialog(dialog):
            return
        (_key, label, offset, size), path, verify = dialog.target(), dialog.file.path(), dialog.verify.isChecked()
        check_space = dialog.anyway.isHidden()
        QSettings("Greenbox", "Greenbox").setValue("local", os.path.dirname(path))

        def work(task):
            disk.flush()
            return backup.backup(disk.io, path, offset, size, verify=verify, check_space=check_space,
                                 progress=task.progress, cancel=task.cancelled)

        def done(digest):
            self.run_dialog(ResultDialog("Backup finished", "The copy was read back and matches the disk." if verify else
                                         "The copy was not read back.",
                                         (("Copied", f"{label}, {human_size(size)}"), ("Saved as", path), ("SHA-256", digest)),
                                         parent=self))

        self.run("Backing up", work, done, note="Cancel is safe. The unfinished copy is deleted.")

    def restore_disk(self):
        if self.tool_block("restore"):
            return
        disk = self.disk
        dialog = RestoreDialog(self.source.name, self._targets(), "", self)
        if not self.run_dialog(dialog):
            return
        (key, _label, offset, size), path = dialog.target(), dialog.file.path()
        smaller, sha = dialog.smaller.isChecked() and not dialog.smaller.isHidden(), dialog.sha.text().strip() or None
        self._rewrite("Restoring", lambda task: backup.restore(
            path, disk.io, offset, size if key else None, allow_smaller=smaller, sha256=sha, progress=task.progress,
            cancel=task.cancelled), "Backup restored and checked", cancellable=True,
            note="Do not unplug the drive. If you cancel, the target stays incomplete and must be restored again or formatted.",
            stopped="If writing had started, the target is incomplete. Restore the backup again, or format it.")

    # ---- deleted files

    def recover_files(self):
        if self.tool_block("recover"):
            return
        letter, volume = self.here.letter, self.disk.volume(self.here.letter)
        drive = shown_letter(letter)

        def found(items):
            if not items:
                self.run_dialog(ResultDialog(f"No deleted files found on {drive}", "Formatting, or new files in the same "
                                             "folders, may have removed the traces.", parent=self))
                return
            dialog = RecoverDialog(drive, items, self)
            if self.run_dialog(dialog):
                chosen = without_nested(dialog.chosen())
                folder = QFileDialog.getExistingDirectory(self, "Copy Recovered Files To", self._local_folder())
                if folder and chosen:
                    self.recover_to(volume, chosen, folder)

        self.run(f"Looking for deleted files on {drive}",
                 lambda task: recover.scan(volume, progress=task.progress, cancel=task.cancelled), found, count="folders",
                 note="Cancel is safe. Searching only reads.")

    def recover_to(self, volume, items, folder):
        def size_of(item):
            return item.size + sum(size_of(c) for c in item.children)

        def work(task):
            sizes, notes, saved = [size_of(i) for i in items], [], 0
            if sum(sizes) > shutil.disk_usage(folder).free:
                raise FatxError(f"The files need {human_size(sum(sizes))}, and {folder} does not have that much free space.")
            for i, item in enumerate(items):
                task.check()
                before = sum(sizes[:i])
                try:
                    notes += recover.recover(volume, item, free_name(folder, item.name), cancel=task.cancelled,
                                             progress=lambda done, _total, name, base=before: task.progress(base + done, sum(sizes), name))
                    saved += 1
                except Cancelled:
                    raise
                except FatxError as exc:
                    notes.append(f"{item.path_hint}: {exc}")
            return saved, notes

        def done(result):
            saved, notes = result
            unit = f"{saved} item{'s' * (saved != 1)}"
            self.run_dialog(ResultDialog(f"Copied {unit} to this computer" if saved else "Nothing could be recovered",
                                         f"Saved in {folder}. Open the files to see whether they are intact." +
                                         (" Greenbox has doubts about these:" if notes else ""), report="\n".join(notes), parent=self))

        self.run("Recovering files", work, done, note="Cancel is safe. Files already copied are kept.")

    # ---- partition table

    def show_table(self):
        if self.tool_block("table"):
            return
        disk = self.disk

        def show(table):
            dialog = TableDialog(self.source.name, table, self.tool_block("restore"), self)
            if self.run_dialog(dialog) and dialog.picked:
                if dialog.picked == "save":
                    self._save_table()
                else:
                    self._change_table(dialog.picked)

        self.run("Reading the partition table", lambda _task: parttable.read(disk.io), show, cancellable=False)

    def _save_table(self):
        base = os.path.splitext(self.source.name)[0]
        start = free_name(self._local_folder(), stamped(f"{base}-table", ".bin"))
        path, _ = QFileDialog.getSaveFileName(self, "Save Partition Table", start, "Saved tables (*.bin);;All files (*)",
                                              options=QFileDialog.DontConfirmOverwrite)
        if path:
            disk = self.disk
            self.run("Saving the partition table", lambda _task: parttable.save(disk.io, path),
                     lambda _: self.statusBar().showMessage(f"Partition table saved to {path}", 8000), cancellable=False)

    def _change_table(self, kind):
        dialog = TableChangeDialog(kind, self.source.name, self.disk.io.size, self._local_folder(), self)
        if self.run_dialog(dialog):
            self.change_table(kind, dialog.backup.path(), dialog.source.path(), dialog.arguments())

    def change_table(self, kind, backup_path, source="", sizes=None, force=False):
        io = self.disk.io
        call = {"restore": lambda: parttable.restore(source, io, backup_path=backup_path, force=force),
                "write": lambda: parttable.write_standard(io, **(sizes or {}), backup_path=backup_path, force=force),
                "remove": lambda: parttable.remove(io, backup_path=backup_path, force=force)}[kind]

        def work(_task):
            try:
                call()
            except FatxError as exc:
                if force or "would become unreadable" not in str(exc):
                    raise
                return str(exc)

        def finished(refused):
            if refused and self.ask("Some partitions would stop being readable",
                                    sentences([refused]) + " Their files stay on the disk, and putting the old table back makes "
                                    "them readable again.", "Change the table anyway", True):
                self.change_table(kind, backup_path, source, sizes, True)
            elif not refused:
                self.statusBar().showMessage(f"Partition table changed. The old one is in {backup_path}", 10000)

        self._rewrite("Changing the partition table", work, then=finished)

    # ---- check and repair

    def check_volume(self):
        if self.tool_block("check"):
            return
        letter, disk = self.here.letter, self.disk
        name = shown_letter(letter) if len(letter) == 1 else self.source.name
        live = bool(self.mounted and self.writable)  # files may change meanwhile, so check under the volume's lock

        def show(problems):
            if self.run_dialog(CheckDialog(name, problems, self.tool_block("repair"), self)):
                self.repair_volume()

        self.run(f"Checking {name}",
                 (lambda _task: disk.volume(letter).check()) if live else (lambda task: check_stoppable(disk, letter, task)),
                 show, cancellable=not live, note="" if live else "Cancel is safe. Checking only reads.")

    def repair_volume(self):
        if self.tool_block("repair"):
            return
        letter, disk, volume = self.here.letter, self.disk, self.disk.volume(self.here.letter)
        name = shown_letter(letter) if len(letter) == 1 else self.source.name

        def show(fixes):
            if not fixes:
                self.run_dialog(ResultDialog(f"Nothing to repair on {name}", "No problem was found that Greenbox can fix.", parent=self))
                return
            base = f"{os.path.splitext(self.source.name)[0]}-{letter}-repair"
            dialog = RepairDialog(name, fixes, free_name(self._local_folder(), stamped(base, ".undo")), self)
            if self.run_dialog(dialog):
                self._repair(letter, dialog.chosen(), dialog.file.path())

        self.run(f"Looking for repairs on {name}", lambda task: repair.plan(volume, progress=task.progress, cancel=task.cancelled),
                 show, note="Cancel is safe. Nothing is changed yet.", count="items")

    def _repair(self, letter, chosen, undo):
        disk = self.disk

        def finished(done):
            if len(done) < len(chosen):
                skipped = [f for f in chosen if f not in done]
                self.run_dialog(ResultDialog(
                    f"Made {len(done)} of {len(chosen)} repairs", "These were left out, because they depend on repairs that were not "
                    f"chosen. The undo file is {undo}" if done else "The chosen repairs depend on others. Choose all of them together.",
                    report="\n".join(f"{f.path or 'Whole volume'}: {f.description}" for f in skipped), parent=self))

        self._rewrite("Repairing", lambda task: repair.apply(
            disk.volume(letter), chosen, undo, progress=task.progress, cancel=task.cancelled),
            f"Repair finished. The undo file is {undo}", finished, cancellable=True,
            note="Do not unplug the drive. Cancel puts everything back the way it was.",
            stopped="The volume is as it was before the repair.")

    def undo_repair(self):
        if self.tool_block("undo_repair"):
            return
        dialog = UndoDialog(self.source.name, self)
        if self.run_dialog(dialog):
            self.undo_from(dialog.file.path())

    def undo_from(self, path):
        disk = self.disk
        self._rewrite("Undoing the repair", lambda task: repair.undo(disk.io, path, progress=task.progress),
                      "The repair was undone", note="Stopping halfway would leave the volume half repaired.")

    # ---- looking closer

    def show_sectors(self):
        if self.tool_block("sectors"):
            return
        parts = sorted(self.disk.partitions, key=lambda p: p.offset)
        places = [("Start of the disk", 0)] + [(f"Start of {shown_letter(p.letter)}", p.offset // SECTOR) for p in parts if p.offset]
        self.run_dialog(SectorDialog(self, self.disk, places))

    def show_details(self):
        if self.tool_block("details"):
            return
        source, disk = self.source, self.disk
        good = [i.letter for i in self.infos if i.formatted and not i.error]
        rows = [("Opened from", source.path), ("Size", f"{human_size(disk.io.size)} ({disk.io.size:,} bytes)"),
                ("Partition table", "Yes" if disk.has_table else "No"),
                ("Readable partitions", ", ".join(f"{c}:" if len(c) == 1 else "one" for c in good) or "None"),
                ("Opened", "With changes allowed" if self.writable else "Read-only")]
        if not source.is_device:
            used = os.stat(source.path).st_blocks * 512
            rows.append(("Space used on this computer", human_size(used)))
            self.run_dialog(DetailsDialog(source.name, rows, "This is an image file, so there is no drive health to show.", self))
            return

        def show(facts):
            more, verdict = health_rows(facts)
            self.run_dialog(DetailsDialog(source.description, more + rows, verdict, self))

        self.run("Reading drive health", lambda _task: devices.health(source.path), show, cancellable=False,
                 failed=lambda error: self.run_dialog(DetailsDialog(
                     source.description, rows, f"Health is not available. {readable_error(error)}", self)))

    def show_eeprom(self):
        self.run_dialog(EepromDialog(self))

    def unlock_drive(self):
        if not self.tool_block("security"):
            self.run_dialog(SecurityDialog(self))

    # ---- what is available

    def tool_block(self, name) -> str:
        """Why a tool cannot be used right now, or an empty string if it can."""
        if self.task:
            return "Wait for the current work to finish."
        if name in ("eeprom", "memory_unit"):
            return ""
        if name == "security":
            return "Close the open drive first." if self.source and self.source.is_device else ""
        if not self.disk:
            return "Open a disk first."
        info, lone = self.info(), any(i.letter == "FATX" for i in self.infos)
        if lone and name in ("format_disk", "table"):
            return "This is a single partition, not a whole disk."
        if name in ("check", "repair", "recover", "format"):
            if not info:
                return "Choose a partition first."
            if name != "format" and (not info.formatted or info.error):
                return "This partition has no readable file system."
        if name in ("format", "format_disk", "restore", "repair", "undo_repair"):
            if self.mounted:
                return "Unmount the folder first."
            if not self.writable:
                return "The disk is read-only. Turn on Allow changes."
        if name in ("backup", "recover") and self.mounted and self.writable:
            return "Unmount the folder first, so that nothing changes during the copy."
        return ""
