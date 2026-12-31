"""Greenbox desktop app (PySide6).

Every disk operation goes through MainWindow.run(), which executes it on a worker
thread, one at a time, behind a modal progress dialog that appears only if the
operation takes long enough to notice.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel, QByteArray, QEvent, QObject, QItemSelectionModel, QMimeData, QModelIndex, QRectF, QSettings,
    QSize, QSortFilterProxyModel, Qt, QTimer, QUrl, Signal,
)
from PySide6.QtGui import QAction, QColor, QDrag, QFont, QIcon, QKeySequence, QPainter, QPalette
from PySide6.QtWidgets import (
    QAbstractButton, QAbstractItemView, QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMenu, QMessageBox, QPushButton, QSizePolicy, QSplitter, QStackedWidget,
    QStyle, QStyledItemDelegate, QStyleOptionViewItem, QToolButton, QTreeView, QVBoxLayout, QWidget,
)

from . import devices, disk as diskmod
from .blockio import BlockIO
from .fatx import Cancelled, FatxError
from .gui_common import (
    APP, ARCHIVE, device_block_reason, device_name, dialog_layout, glyph, heading, HIDDEN, human_size, icon,
    join, Location, MAX_NAME, muted, Muted, name_problem, parent, PartInfo, ProgressDialog, PURPOSE,
    readable_error, READONLY, Source, SYSTEM, Task, tree_size, type_name, warn_color, when,
)
from .gui_tools import ToolsMixin


# --------------------------------------------------------------------------- widgets

class Switch(QAbstractButton):
    """A labelled on/off switch."""

    def __init__(self, text, parent=None):
        super().__init__(parent)
        self.setText(text)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)

    def sizeHint(self):
        metrics = self.fontMetrics()
        return QSize(48 + metrics.horizontalAdvance(self.text()) + 6, max(26, metrics.height() + 8))

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        palette = self.palette()
        if not self.isEnabled():
            painter.setOpacity(0.45)
        track = QRectF(2, self.height() / 2 - 9, 34, 18)
        color = warn_color(palette) if self.isChecked() else muted(palette)
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(track, 9, 9)
        painter.setBrush(palette.color(QPalette.Base))
        painter.drawEllipse(QRectF(track.right() - 16 if self.isChecked() else track.left() + 2, track.top() + 2, 14, 14))
        painter.setPen(palette.color(QPalette.WindowText))
        painter.drawText(self.rect().adjusted(46, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, self.text())
        if self.hasFocus():
            painter.setPen(palette.color(QPalette.Highlight))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 5, 5)


class PartitionDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(180, option.fontMetrics.height() * 2 + 26)

    def paint(self, painter, option, index):
        info: PartInfo = index.data(Qt.UserRole)
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        palette = opt.palette
        selected = bool(opt.state & QStyle.State_Selected)
        ink = palette.color(QPalette.HighlightedText if selected else QPalette.WindowText)
        soft = QColor(ink)
        soft.setAlphaF(0.85 if selected else 0.68)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        box = opt.rect.adjusted(12, 7, -12, -8)
        line = opt.fontMetrics.height()
        bold = QFont(opt.font)
        bold.setWeight(QFont.DemiBold)
        painter.setFont(bold)
        painter.setPen(ink)
        name = info.letter if len(info.letter) > 1 else f"{info.letter}:"
        painter.drawText(box, Qt.AlignLeft | Qt.AlignTop, name)
        offset = painter.fontMetrics().horizontalAdvance(name) + 8
        painter.setFont(opt.font)
        painter.setPen(soft)
        purpose = PURPOSE.get(info.letter, "")
        painter.drawText(box.adjusted(offset, 0, 0, 0), Qt.AlignLeft | Qt.AlignTop, purpose)
        ok = info.formatted and not info.error
        text = (f"{human_size(info.free)} free of {human_size(info.total)}" if ok
                else "Cannot be read" if info.error else f"Not formatted, {human_size(info.size)}")
        painter.drawText(box.adjusted(0, line + 1, 0, 0), Qt.AlignLeft | Qt.AlignTop, text)
        if ok and info.total:
            track = QRectF(box.left(), box.bottom() - 4, box.width(), 5)
            groove = QColor(ink)
            groove.setAlphaF(0.18)
            painter.setPen(Qt.NoPen)
            painter.setBrush(groove)
            painter.drawRoundedRect(track, 2.5, 2.5)
            share = info.used / info.total
            if share > 0.002:  # an empty file system still uses a cluster
                bar = QColor(ink if selected else palette.color(QPalette.Highlight))
                if share > 0.95 and not selected:
                    bar = warn_color(palette)
                painter.setBrush(bar)
                painter.drawRoundedRect(QRectF(track.left(), track.top(), max(track.width() * share, 5), 5), 2.5, 2.5)
        painter.restore()


class Breadcrumb(QWidget):
    """Clickable path. Leading folders collapse into a menu when space runs out."""
    navigate = Signal(str)
    moved_in = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.root, self.path, self.items = "", "/", []
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(32)

    def set_path(self, root, path):
        self.root, self.path = root, path
        for widget in self.items:
            widget.hide()
            widget.deleteLater()
        self.items = []
        self.crumbs = []
        if root:
            full = "/"
            self.crumbs = [(root, "/")]
            for part in [p for p in path.split("/") if p]:
                full = join(full, part)
                self.crumbs.append((part, full))
        self._build()

    def _button(self, text, target, current):
        button = QToolButton(self)
        button.setText(button.fontMetrics().elidedText(text, Qt.ElideMiddle, 220).replace("&", "&&"))
        button.setAutoRaise(True)
        if current:
            font = button.font()
            font.setWeight(QFont.DemiBold)
            button.setFont(font)
        button.setToolTip(text)
        button.clicked.connect(lambda: self.navigate.emit(target))
        button.setProperty("target", target)
        return button

    def _target(self, event):
        child = self.childAt(event.position().toPoint())
        target = child.property("target") if child and event.mimeData().hasFormat(INTERNAL) else None
        return target if target != self.path else None

    def dragEnterEvent(self, event):
        event.setAccepted(event.mimeData().hasFormat(INTERNAL))

    def dragMoveEvent(self, event):
        event.setDropAction(Qt.MoveAction)
        event.setAccepted(bool(self._target(event)))

    def dropEvent(self, event):
        target = self._target(event)
        if target:
            event.setDropAction(Qt.MoveAction)
            event.accept()
            self.moved_in.emit(target)

    def _build(self):
        for widget in self.items:
            widget.hide()
            widget.deleteLater()
        self.items = []
        if not getattr(self, "crumbs", None):
            return
        last = len(self.crumbs) - 1
        buttons = [self._button(text, target, i == last) for i, (text, target) in enumerate(self.crumbs)]
        gap = 14
        width = lambda widgets: sum(b.sizeHint().width() + gap for b in widgets)
        hidden = []
        while len(buttons) - len(hidden) > 2 and width([buttons[0]] + buttons[1 + len(hidden):]) + (40 if hidden else 0) > self.width():
            hidden.append(buttons[1 + len(hidden)])
        shown = [buttons[0]] + buttons[1 + len(hidden):]
        if hidden:
            menu_button = QToolButton(self)
            menu_button.setText("...")
            menu_button.setAutoRaise(True)
            menu_button.setToolTip("Show hidden folders")
            menu_button.setPopupMode(QToolButton.InstantPopup)
            menu = QMenu(menu_button)
            for text, target in self.crumbs[1:1 + len(hidden)]:
                menu.addAction(text.replace("&", "&&"), lambda t=target: self.navigate.emit(t))
            menu_button.setMenu(menu)
            menu_button.setStyleSheet("QToolButton::menu-indicator { image: none; }")
            shown.insert(1, menu_button)
            for button in hidden:
                button.hide()
                button.deleteLater()
        x = 0
        for i, button in enumerate(shown):
            if i:
                mark = Muted("\u203a", self)
                mark.setGeometry(x, 0, gap, self.height())
                mark.setAlignment(Qt.AlignCenter)
                mark.show()
                self.items.append(mark)
                x += gap
            size = button.sizeHint()
            button.setGeometry(x, (self.height() - size.height()) // 2, size.width(), size.height())
            button.show()
            self.items.append(button)
            x += size.width()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._build()


class FileModel(QAbstractTableModel):
    HEADERS = ("Name", "Size", "Type", "Modified")
    rename_requested = Signal(object, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.entries = []
        self.cut = set()  # paths waiting to be moved, shown dimmed
        self.writable = False
        self.make_icons()

    def make_icons(self):
        palette = QApplication.palette()
        self.icons = {
            "folder": icon("image", palette, 0.28, QPalette.Highlight),
            "file": icon("file", palette, 0.05, QPalette.Text),
            "program": icon("program", palette, 0.12, QPalette.Text),
        }

    def set_entries(self, entries):
        self.beginResetModel()
        self.entries = list(entries)
        self.endResetModel()

    def set_cut(self, paths):
        self.cut = paths
        if self.entries:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.entries) - 1, 3), [Qt.ForegroundRole])

    def rowCount(self, index=QModelIndex()):
        return 0 if index.isValid() else len(self.entries)

    def columnCount(self, index=QModelIndex()):
        return 0 if index.isValid() else 4

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal:
            if role == Qt.DisplayRole:
                return self.HEADERS[section]
            if role == Qt.TextAlignmentRole:
                return Qt.AlignVCenter | (Qt.AlignRight if section == 1 else Qt.AlignLeft)
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        entry, column = self.entries[index.row()], index.column()
        if role == Qt.UserRole:
            return entry
        if role in (Qt.DisplayRole, Qt.EditRole):
            if column == 0:
                return entry.name
            if column == 1:
                return "" if entry.is_dir else human_size(entry.size)
            return type_name(entry) if column == 2 else when(entry.modified)
        if role == Qt.TextAlignmentRole and column == 1:
            return Qt.AlignRight | Qt.AlignVCenter
        if role == Qt.DecorationRole and column == 0:
            kind = "folder" if entry.is_dir else "program" if entry.name.lower().endswith(".xbe") else "file"
            return self.icons[kind]
        if role == Qt.ToolTipRole and column == 1 and not entry.is_dir:
            return f"{entry.size:,} bytes"
        if role == Qt.ForegroundRole and (column or entry.attr & HIDDEN or entry.path in self.cut):
            return muted(QApplication.palette(), QPalette.Text)
        return None

    def flags(self, index):
        flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsDragEnabled
        if self.writable:
            flags |= Qt.ItemIsDropEnabled
            if index.isValid() and index.column() == 0:
                flags |= Qt.ItemIsEditable
        return flags

    def setData(self, index, value, role=Qt.EditRole):
        entry = self.entries[index.row()]
        if role == Qt.EditRole and value and value != entry.name:
            self.rename_requested.emit(entry, value)
        return False  # the listing is reloaded once the disk has changed


class FileSort(QSortFilterProxyModel):
    """Folders stay above files in both directions."""

    def lessThan(self, left, right):
        a, b = left.data(Qt.UserRole), right.data(Qt.UserRole)
        if a.is_dir != b.is_dir:
            return a.is_dir == (self.sortOrder() == Qt.AscendingOrder)
        name = lambda e: e.name.lower()
        column = left.column()
        if column == 1:
            return (a.size, name(a)) < (b.size, name(b))
        if column == 2:
            return (type_name(a).lower(), name(a)) < (type_name(b).lower(), name(b))
        if column == 3:
            stamp = lambda e: e.modified.timestamp() if e.modified else 0
            return (stamp(a), name(a)) < (stamp(b), name(b))
        return name(a) < name(b)


INTERNAL = "application/x-greenbox-entries"


class LeaveWatch(QObject):
    """Ends a drag that leaves the window before anything was dropped in it."""

    def __init__(self):
        super().__init__()
        self.left = self.dropped = False

    def eventFilter(self, _window, event):
        if event.type() == QEvent.Drop:
            self.dropped = True
        elif event.type() == QEvent.DragLeave and not self.dropped:
            self.left = True
            QDrag.cancel()
        return False


class PartitionList(QListWidget):
    """Partitions. Files dragged from the file list can be dropped on one."""
    moved_in = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    def _letter(self, event):
        item = self.itemAt(event.position().toPoint())
        info = item.data(Qt.UserRole) if item and event.mimeData().hasFormat(INTERNAL) else None
        return info.letter if info and info.formatted and not info.error else ""

    def dragEnterEvent(self, event):
        event.setAccepted(event.mimeData().hasFormat(INTERNAL))

    def dragMoveEvent(self, event):
        event.setDropAction(Qt.MoveAction)
        event.setAccepted(bool(self._letter(event)))

    def dropEvent(self, event):
        letter = self._letter(event)
        if letter:
            event.setDropAction(Qt.MoveAction)
            event.accept()
            self.moved_in.emit(letter)


class FileView(QTreeView):
    dropped = Signal(list, object)  # local paths, Entry of the folder under the cursor or None
    moved_in = Signal(str)  # folder path; the entries are those being dragged
    drag_started = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setRootIsDecorated(False)
        self.setItemsExpandable(False)
        self.setUniformRowHeights(True)
        self.setAllColumnsShowFocus(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setSortingEnabled(True)
        self.setEditTriggers(QAbstractItemView.EditKeyPressed)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setFrameShape(QFrame.NoFrame)
        self.setIconSize(QSize(20, 20))
        self.writable = False
        self.hint = ""

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.hint and self.model() and not self.model().rowCount():
            painter = QPainter(self.viewport())
            painter.setPen(muted(self.palette(), QPalette.Text))
            painter.drawText(self.viewport().rect().adjusted(40, 0, -40, 0), Qt.AlignCenter | Qt.TextWordWrap, self.hint)

    def startDrag(self, _actions):
        self.drag_started.emit()

    @staticmethod
    def local_paths(mime):
        return [u.toLocalFile() for u in mime.urls() if u.isLocalFile()]

    def _folder_at(self, event):
        index = self.indexAt(event.position().toPoint())
        entry = index.data(Qt.UserRole) if index.isValid() else None
        return entry if entry and entry.is_dir else None

    def _inside(self, event):
        """The folder under the cursor, for a drag that started in this view."""
        if event.source() is not self or not self.writable or not event.mimeData().hasFormat(INTERNAL):
            return None
        folder = self._folder_at(event)
        picked = {i.data(Qt.UserRole).path for i in self.selectionModel().selectedRows(0)}
        return folder if folder and folder.path not in picked else None

    def _acceptable(self, event):
        return self.writable and event.source() is not self and bool(self.local_paths(event.mimeData()))

    def dragEnterEvent(self, event):
        if event.source() is self and self.writable:
            self.setState(QAbstractItemView.DraggingState)
            event.setDropAction(Qt.MoveAction)
            event.accept()
        elif self._acceptable(event):
            self.setState(QAbstractItemView.DraggingState)
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            if not self.writable and event.source() is not self and event.mimeData().hasUrls():
                self.window().statusBar().showMessage("This disk is read-only. Turn on Allow changes to copy files here.", 6000)
            event.ignore()

    def dragMoveEvent(self, event):
        if self._inside(event):
            super().dragMoveEvent(event)
            event.setDropAction(Qt.MoveAction)
            event.accept()
            return
        if not self._acceptable(event):
            event.ignore()
            return
        super().dragMoveEvent(event)  # keeps auto-scroll and the drop highlight
        event.setDropAction(Qt.CopyAction)
        event.accept()

    def dropEvent(self, event):
        self.setState(QAbstractItemView.NoState)
        folder = self._inside(event)
        if folder:
            event.setDropAction(Qt.MoveAction)
            event.accept()
            self.moved_in.emit(folder.path)
        elif self._acceptable(event):
            event.setDropAction(Qt.CopyAction)
            event.accept()
            paths, folder = self.local_paths(event.mimeData()), self._folder_at(event)
            # Return from the drop first, so the source application is not kept waiting.
            QTimer.singleShot(0, lambda: self.dropped.emit(paths, folder))
        self.viewport().update()


class DeviceDialog(QDialog):
    """Lists drives. `load` starts an async listing and calls back with devices or an error."""

    def __init__(self, load, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Open Drive")
        self.resize(560, 420)
        self.load = load
        self.list = QListWidget()
        self.list.setIconSize(QSize(24, 24))
        self.list.setSpacing(1)
        self.list.itemSelectionChanged.connect(self._sync)
        self.list.itemDoubleClicked.connect(lambda item: self.chosen() and self.accept())
        self.note = Muted("Looking for drives...")
        self.note.setWordWrap(True)
        self.write = QCheckBox("Allow changes to this drive")
        self.write.setToolTip("You can also turn this on later. Leave it off to browse and copy files out safely.")
        self.buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.open_button = self.buttons.addButton("Open read-only", QDialogButtonBox.AcceptRole)
        self.open_button.setDefault(True)
        refresh = self.buttons.addButton("Refresh", QDialogButtonBox.ResetRole)
        refresh.clicked.connect(self.refresh)
        self.write.toggled.connect(lambda on: self.open_button.setText("Open with changes allowed" if on else "Open read-only"))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout = dialog_layout(self)
        layout.addWidget(heading("Choose a drive"))
        layout.addWidget(self.list, 1)
        layout.addWidget(self.note)
        layout.addWidget(self.write)
        layout.addWidget(self.buttons)
        self._sync()
        self.list.setFocus()
        QTimer.singleShot(0, self.refresh)

    def refresh(self):
        self.list.clear()
        self.note.setText("Looking for drives...")
        self.load(self.show_devices)

    def show_devices(self, found, error=None):
        self.list.clear()
        if error:
            self.note.setText(readable_error(error))
            return
        found = sorted(found, key=lambda d: (bool(device_block_reason(d)), d.path))
        for dev in found:
            reason = device_block_reason(dev)
            facts = [device_name(dev.path), human_size(dev.size) if dev.size else "size unknown"]
            if dev.transport:
                facts.append(str(dev.transport).upper())
            detail = ", ".join(facts) + (f"\nUnavailable. {reason}" if reason else
                                         "\nRead-only. Contains PC data" if dev.foreign else "")
            item = QListWidgetItem(icon("drive", self.palette(), role=QPalette.Text), f"{(dev.model or 'Drive').strip()}\n{detail}")
            item.setData(Qt.UserRole, dev)
            if reason:
                item.setFlags(Qt.NoItemFlags)
                item.setForeground(muted(self.palette(), QPalette.Text))
            self.list.addItem(item)
        usable = [d for d in found if not device_block_reason(d)]
        if len(usable) == 1 and not usable[0].foreign:
            self.list.setCurrentRow(0)
        self.note.setText("Drives in use by this computer cannot be opened." if usable else
                          "No drive can be opened. Connect the Xbox drive with a USB or SATA adapter, then refresh. "
                          "A drive that still has its original Xbox lock must be unlocked first.")
        self._sync()

    def _sync(self):
        dev = self.chosen()
        self.open_button.setEnabled(dev is not None)
        blocked = bool(dev and dev.foreign)
        if blocked:
            self.write.setChecked(False)
        self.write.setEnabled(not blocked)

    def chosen(self):
        items = self.list.selectedItems()
        return items[0].data(Qt.UserRole) if items else None


class NameDialog(QDialog):
    def __init__(self, title, label, taken=(), parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(380)
        self.taken = {t.lower() for t in taken}
        self.edit = QLineEdit()
        self.edit.setMaxLength(200)
        self.problem = Muted()
        self.problem.setWordWrap(True)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.ok = self.buttons.addButton("Create", QDialogButtonBox.AcceptRole)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout = dialog_layout(self)
        name = QLabel(label)
        name.setBuddy(self.edit)
        layout.addWidget(name)
        layout.addWidget(self.edit)
        layout.addWidget(self.problem)
        layout.addWidget(self.buttons)
        self.edit.textChanged.connect(self._sync)
        self._sync()

    def _sync(self):
        text = self.edit.text()
        problem = name_problem(text) or ("That name is already used here." if text.lower() in self.taken else "")
        self.problem.setText(problem if text else f"Up to {MAX_NAME} characters.")
        self.ok.setEnabled(not problem)

    def name(self):
        return self.edit.text()


class PropertiesDialog(QDialog):
    FLAGS = ((READONLY, "Read-only"), (HIDDEN, "Hidden"), (SYSTEM, "System"), (ARCHIVE, "Archive"))

    def __init__(self, drive, entry, contents, writable, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Properties")
        self.setMinimumWidth(400)
        self.entry = entry
        layout = dialog_layout(self)
        layout.addWidget(heading(entry.name))
        form = QFormLayout()
        form.setHorizontalSpacing(20)
        form.setLabelAlignment(Qt.AlignLeft)
        size = f"{human_size(entry.size)} ({entry.size:,} bytes)"
        if entry.is_dir:
            files, folders, total = contents
            size = f"{human_size(total)} in {files:,} files and {folders:,} folders"
        for label, value in (("Type", type_name(entry)), ("Location", f"{drive}{parent_dir(entry.path)}"), ("Size", size),
                             ("Modified", when(entry.modified)), ("Created", when(entry.created)),
                             ("Accessed", when(entry.accessed)), ("First cluster", f"{entry.first_cluster:,}")):
            text = QLabel(value)
            text.setTextInteractionFlags(Qt.TextSelectableByMouse)
            text.setTextFormat(Qt.PlainText)
            text.setWordWrap(True)
            form.addRow(Muted(label), text)
        layout.addLayout(form)
        row = QGridLayout()
        self.boxes = {}
        for i, (bit, label) in enumerate(self.FLAGS):
            box = QCheckBox(label)
            box.setChecked(bool(entry.attr & bit))
            box.setEnabled(writable)
            self.boxes[bit] = box
            row.addWidget(box, i // 2, i % 2)
        layout.addLayout(row)
        if not writable:
            layout.addWidget(Muted("Turn on Allow changes to edit attributes."))
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel | QDialogButtonBox.Save if writable else QDialogButtonBox.Close)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def attributes(self):
        kept = self.entry.attr & ~sum(self.boxes)
        return kept | sum(bit for bit, box in self.boxes.items() if box.isChecked())


parent_dir = parent  # the name `parent` is shadowed inside dialog constructors


# --------------------------------------------------------------------------- main window

class MainWindow(ToolsMixin, QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP)
        self.resize(1000, 660)
        self.setMinimumSize(720, 460)
        self.setAcceptDrops(True)
        self.disk = None
        self.source: Source | None = None
        self.infos: list[PartInfo] = []
        self.here = Location()
        self.back_stack, self.forward_stack = [], []
        self.task: Task | None = None
        self.task_writes = False
        self.close_wanted = False
        self.mounted = None  # fusefs.Mount
        self.temp: tempfile.TemporaryDirectory | None = None
        self.drag_cache = {}
        self.cut = self.dragged = None  # (letter, entries)
        self.watch = QTimer(self)
        self.watch.timeout.connect(self._watch_mount)
        self._build_actions()
        self._build_ui()
        self._build_menus()
        self._sync()
        settings = QSettings(APP, APP)
        geometry = settings.value("geometry")
        if isinstance(geometry, QByteArray):
            self.restoreGeometry(geometry)

    # ---- construction

    def _action(self, name, text, slot, keys=(), glyph_name="", tip=""):
        action = QAction(text, self)
        action.setShortcuts([QKeySequence(k) for k in keys])
        action.triggered.connect(lambda _checked=False: slot())
        if tip or keys:
            plain = tip or text.replace("&", "").rstrip(".")
            action.setToolTip(plain + (f" ({action.shortcuts()[0].toString(QKeySequence.NativeText)})" if keys else ""))
        action.setProperty("glyph", glyph_name)
        self.addAction(action)
        self.actions_by_name[name] = action
        return action

    def _build_actions(self):
        self.actions_by_name: dict[str, QAction] = {}
        a = self._action
        a("open", "&Open Image...", self.choose_image, ["Ctrl+O"], "image")
        a("device", "Open &Drive...", self.choose_device, ["Ctrl+D"], "drive")
        a("create", "&Create Image...", self.create_image, ["Ctrl+Shift+N"])
        a("close", "C&lose Disk", self.close_disk, ["Ctrl+W"])
        a("quit", "&Quit", self.close, ["Ctrl+Q"])
        a("in", "Copy &In...", self.choose_copy_in, ["Ctrl+I"], "in", "Copy files into this folder")
        a("in_folder", "Copy In &Folder...", self.choose_copy_in_folder, ["Ctrl+Shift+I"])
        a("out", "Copy &Out...", self.choose_copy_out, ["Ctrl+E"], "out", "Copy the selection to this computer")
        a("newfolder", "New &Folder...", self.new_folder, ["Ctrl+N"], "newfolder")
        a("rename", "&Rename", self.rename_current, ["F2"])
        a("delete", "&Delete...", self.delete_selected, ["Delete"], "delete")
        a("properties", "&Properties", self.show_properties, ["Alt+Return"])
        a("back", "&Back", self.go_back, ["Alt+Left"], "back")
        a("forward", "&Forward", self.go_forward, ["Alt+Right"], "forward")
        a("up", "&Up", self.go_up, ["Alt+Up", "Backspace"], "up")
        a("refresh", "&Refresh", self.reload, ["F5"], "refresh")
        a("cut", "Cu&t", self.cut_selected, ["Ctrl+X"], tip="Mark the selection to be moved to another folder of this disk")
        a("paste", "&Paste", self.paste, ["Ctrl+V"])
        a("memory_unit", "Create Me&mory Unit Image...", self.create_memory_unit)
        a("check", "&Check for Problems", self.check_volume, ["Ctrl+K"])
        a("repair", "&Repair...", self.repair_volume)
        a("recover", "Recover &Deleted Files...", self.recover_files)
        a("format", "&Format Partition...", self.format_partition)
        a("mount", "&Mount as Folder...", self.toggle_mount, ["Ctrl+M"])
        a("backup", "&Back Up...", self.backup_disk, ["Ctrl+B"])
        a("restore", "Re&store Backup...", self.restore_disk)
        a("table", "Partition &Table...", self.show_table)
        a("undo_repair", "&Undo a Repair...", self.undo_repair)
        a("format_disk", "Format &Whole Disk...", self.format_disk)
        a("build", "Build &Xbox Drive...", self.build_drive)
        a("details", "Drive Details and &Health...", self.show_details)
        a("sectors", "&View Sectors...", self.show_sectors)
        a("eeprom", "Console &EEPROM...", self.show_eeprom)
        a("security", "Un&lock Drive (Experimental)...", self.unlock_drive)

    def _tool(self, name, text=True):
        button = QToolButton()
        action = self.actions_by_name[name]
        button.setDefaultAction(action)
        button.setAutoRaise(True)
        button.setIconSize(QSize(20, 20))
        button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon if text else Qt.ToolButtonIconOnly)
        if text:
            label = action.text().replace("&", "").rstrip(".")
            action.setIconText(label)
        return button

    def _build_ui(self):
        # Sidebar: which disk this is, whether it can be changed, and its partitions.
        self.disk_name = QLabel()
        font = self.disk_name.font()
        font.setPointSizeF(font.pointSizeF() * 1.15)
        font.setWeight(QFont.DemiBold)
        self.disk_name.setFont(font)
        self.disk_name.setTextFormat(Qt.PlainText)
        self.disk_detail = Muted()
        self.disk_detail.setTextFormat(Qt.PlainText)
        self.write_switch = Switch("Allow changes")
        self.write_switch.setToolTip("Off: the disk is opened read-only and cannot be modified.")
        self.write_switch.clicked.connect(self.toggle_writing)
        head = QVBoxLayout()
        head.setContentsMargins(14, 12, 12, 10)
        head.setSpacing(3)
        head.addWidget(self.disk_name)
        head.addWidget(self.disk_detail)
        head.addSpacing(5)
        head.addWidget(self.write_switch, 0, Qt.AlignLeft)
        self.parts = PartitionList()
        self.parts.setFrameShape(QFrame.NoFrame)
        self.parts.setItemDelegate(PartitionDelegate(self.parts))
        self.parts.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.parts.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.parts.setMouseTracking(True)
        self.parts.viewport().setAutoFillBackground(False)
        self.parts.setAccessibleName("Partitions")
        self.parts.currentRowChanged.connect(self._partition_chosen)
        self.parts.setContextMenuPolicy(Qt.CustomContextMenu)
        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(0)
        side_layout.addLayout(head)
        side_layout.addWidget(self.parts, 1)
        side.setMinimumWidth(190)

        # File pane: path row, action row, table.
        self.crumbs = Breadcrumb()
        self.crumbs.navigate.connect(lambda path: self.go(Location(self.here.letter, path)))
        nav = QHBoxLayout()
        nav.setContentsMargins(8, 7, 8, 1)
        nav.setSpacing(2)
        for name in ("back", "forward", "up"):
            nav.addWidget(self._tool(name, text=False))
        nav.addSpacing(6)
        nav.addWidget(self.crumbs, 1)
        nav.addWidget(self._tool("refresh", text=False))
        tools = QHBoxLayout()
        tools.setContentsMargins(8, 0, 8, 6)
        tools.setSpacing(2)
        for name in ("in", "out", "newfolder", "delete"):
            tools.addWidget(self._tool(name))
        tools.addStretch(1)
        self.more = QToolButton()
        self.more.setAutoRaise(True)
        self.more.setPopupMode(QToolButton.InstantPopup)
        self.more.setIconSize(QSize(20, 20))
        self.more.setToolTip("Partition and disk tools")
        self.more.setAccessibleName("Partition and disk tools")
        self.more.setStyleSheet("QToolButton::menu-indicator { image: none; }")
        tools.addWidget(self.more)
        self.model = FileModel(self)
        self.model.rename_requested.connect(self.rename)
        self.sorter = FileSort(self)
        self.sorter.setSourceModel(self.model)
        self.view = FileView()
        self.view.setModel(self.sorter)
        self.view.sortByColumn(0, Qt.AscendingOrder)
        self.view.setAccessibleName("Files")
        header = self.view.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for column, width in ((1, 90), (2, 130), (3, 145)):
            header.setSectionResizeMode(column, QHeaderView.Interactive)
            self.view.setColumnWidth(column, width)
        self.view.activated.connect(self._activated)
        self.view.customContextMenuRequested.connect(self._context_menu)
        self.view.dropped.connect(self.copy_in)
        self.view.drag_started.connect(self.drag_out)
        self.view.moved_in.connect(lambda path: self._dropped_inside("", path))
        self.crumbs.moved_in.connect(lambda path: self._dropped_inside("", path))
        self.parts.moved_in.connect(lambda letter: self._dropped_inside(letter, "/"))
        self.view.selectionModel().selectionChanged.connect(lambda *_: self._sync())
        pane = QWidget()
        pane_layout = QVBoxLayout(pane)
        pane_layout.setContentsMargins(0, 0, 0, 0)
        pane_layout.setSpacing(0)
        pane_layout.addLayout(nav)
        pane_layout.addLayout(tools)
        pane_layout.addWidget(self.view, 1)
        self.unformatted = self._unformatted_page()
        self.pane_stack = QStackedWidget()
        self.pane_stack.addWidget(pane)
        self.pane_stack.addWidget(self.unformatted)

        self.splitter = QSplitter()
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(1)
        self.splitter.addWidget(side)
        self.splitter.addWidget(self.pane_stack)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([235, 765])
        self.pages = QStackedWidget()
        self.pages.addWidget(self._empty_page())
        self.pages.addWidget(self.splitter)
        self.setCentralWidget(self.pages)
        self.count_label = Muted()
        self.count_label.setContentsMargins(6, 0, 0, 0)
        self.mount_label = Muted()
        self.statusBar().addWidget(self.count_label)
        self.statusBar().addPermanentWidget(self.mount_label)
        self.statusBar().setSizeGripEnabled(False)
        self._tint()

    def _empty_page(self):
        page = QWidget()
        self.empty_icon = QLabel()
        self.empty_icon.setPixmap(app_icon().pixmap(72, 72))
        title = heading("Open an original Xbox disk")
        text = Muted("Browse a hard drive or disk image, copy files both ways, and format it for the console. "
                     "Disks open read-only until you allow changes.")
        text.setWordWrap(True)
        row = QHBoxLayout()
        row.setSpacing(8)
        for name, default in (("open", True), ("device", False), ("create", False)):
            action = self.actions_by_name[name]
            button = QPushButton(action.text().replace("&", ""))
            button.setDefault(default)
            button.setMinimumHeight(34)
            button.clicked.connect(action.trigger)
            row.addWidget(button)
        row.addStretch(1)
        column = QVBoxLayout()
        column.setSpacing(12)
        column.addWidget(self.empty_icon)
        column.addWidget(title)
        column.addWidget(text)
        column.addSpacing(4)
        column.addLayout(row)
        column.addWidget(Muted("You can also drop a disk image here."))
        holder = QWidget()
        holder.setLayout(column)
        holder.setFixedWidth(470)
        outer = QVBoxLayout(page)
        outer.addStretch(2)
        outer.addWidget(holder, 0, Qt.AlignHCenter)
        outer.addStretch(3)
        return page

    def _unformatted_page(self):
        page = QWidget()
        self.unformatted_title = heading("")
        self.unformatted_text = Muted()
        self.unformatted_text.setWordWrap(True)
        self.unformatted_button = QPushButton("Format Partition...")
        self.unformatted_button.clicked.connect(self.format_partition)
        column = QVBoxLayout()
        column.setSpacing(10)
        column.addWidget(self.unformatted_title)
        column.addWidget(self.unformatted_text)
        column.addWidget(self.unformatted_button, 0, Qt.AlignLeft)
        holder = QWidget()
        holder.setLayout(column)
        holder.setFixedWidth(400)
        outer = QVBoxLayout(page)
        outer.addStretch(2)
        outer.addWidget(holder, 0, Qt.AlignHCenter)
        outer.addStretch(3)
        return page

    def _build_menus(self):
        partition = ("check", "repair", "recover", None, "format")
        layout = {
            "&Disk": ("open", "device", None, "create", "memory_unit", None, "close", "quit"),
            "&File": ("in", "in_folder", "out", None, "cut", "paste", None, "newfolder", "rename", "delete", None, "properties"),
            "&Go": ("back", "forward", "up", None, "refresh"),
        }
        for title, names in layout.items():
            self._fill(self.menuBar().addMenu(title), names)
        # The same tools hang off the menu bar and the "more" button. Sections follow what a tool acts on.
        self.tool_menus = []
        for menu in (self.menuBar().addMenu("&Tools"), QMenu(self)):
            head = menu.addSection("Partition")
            self._fill(menu, partition[:3] + partition[4:])
            menu.addSection("Whole disk")
            self._fill(menu, ("mount", "backup", "restore", "table", "undo_repair", "format_disk", "build"))
            menu.addSection("Look closer")
            self._fill(menu, ("details", "sectors"))
            menu.addSection("Console")
            self._fill(menu, ("eeprom", "security"))
            menu.setToolTipsVisible(True)
            self.tool_menus.append((menu, head))
        self.more.setMenu(self.tool_menus[1][0])
        help_menu = self.menuBar().addMenu("&Help")
        help_menu.addAction("&About Greenbox", self.about)
        menu = QMenu(self)
        self._fill(menu, partition)
        menu.setToolTipsVisible(True)
        self.parts.customContextMenuRequested.connect(
            lambda pos: self.parts.itemAt(pos) and menu.exec(self.parts.viewport().mapToGlobal(pos)))

    def _fill(self, menu, names):
        for name in names:
            menu.addAction(self.actions_by_name[name]) if name else menu.addSeparator()

    TOOLS = ("check", "repair", "recover", "format", "mount", "backup", "restore", "table", "undo_repair", "format_disk",
             "details", "sectors", "eeprom", "security", "memory_unit")

    def _sync_tools(self):
        """Enable what applies. A tool that does not says why, in its tooltip and the status bar."""
        for name in self.TOOLS:
            action, why = self.actions_by_name[name], self.tool_block(name)
            action.setEnabled(not why)
            plain = action.text().replace("&", "").rstrip(".")
            action.setToolTip(f"{plain}: {why}" if why else plain)
            action.setStatusTip(why)
        letter = self.here.letter
        for _menu, head in getattr(self, "tool_menus", ()):
            head.setText(f"Partition {letter}:" if len(letter) == 1 else "Partition")

    def _tint(self):
        palette = QApplication.palette()
        for action in self.actions_by_name.values():
            if action.property("glyph"):
                action.setIcon(icon(action.property("glyph"), palette))
                action.setIconVisibleInMenu(False)
        self.more.setIcon(icon("more", palette, 1.0))
        self.model.make_icons()
        side = QPalette(palette)
        side.setColor(QPalette.Base, palette.color(QPalette.Window))
        self.parts.setPalette(side)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.ApplicationPaletteChange, QEvent.ThemeChange) and hasattr(self, "more"):
            self._tint()

    # ---- messages (one place, so tests can replace them)

    def show_error(self, title, text):
        box = QMessageBox(QMessageBox.Warning, title, title, QMessageBox.Close, self)
        box.setInformativeText(text)
        box.exec()

    def ask(self, title, text, action, danger=False) -> bool:
        box = QMessageBox(QMessageBox.Warning if danger else QMessageBox.Question, title, title, parent=self)
        box.setInformativeText(text)
        go = box.addButton(action, QMessageBox.AcceptRole)
        cancel = box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(cancel if danger else go)
        box.exec()
        return box.clickedButton() is go

    def run_dialog(self, dialog) -> bool:
        accepted = dialog.exec() == QDialog.Accepted
        dialog.deleteLater()
        return accepted

    # ---- running work

    def run(self, title, fn, done=None, writes=False, cancellable=True, failed=None, note="", over=None, count=""):
        """Run fn(task) on a worker thread. Returns False if something is already running.

        note: what the user should know meanwhile. over: the open dialog that asked for the work.
        count: what progress counts, when it is not bytes.
        """
        if self.task:
            return False
        task = Task(fn, self)
        self.task, self.task_writes = task, writes
        dialog = ProgressDialog(title, task, cancellable, writes, over or self, note)
        dialog.count = count
        delay = QTimer(dialog)
        delay.setSingleShot(True)
        delay.timeout.connect(dialog.open)
        delay.start(100 if writes else 350)
        self._sync()

        def finish():
            delay.stop()
            task.wait()
            dialog.done_with()
            self.task, self.task_writes = None, False
            task.deleteLater()
            self._sync()
            if task.error is None:
                if done:
                    done(task.result)
            elif failed:
                failed(task.error)
            elif isinstance(task.error, Cancelled):
                self.statusBar().showMessage("Cancelled", 4000)
            else:
                self.show_error(f"{title}: failed", readable_error(task.error))
            if self.close_wanted and not self.task:
                self.close()

        task.finished.connect(finish)
        task.start()
        return True

    # ---- opening and closing

    def choose_image(self):
        folder = QSettings(APP, APP).value("folder", str(Path.home()))
        path, _ = QFileDialog.getOpenFileName(self, "Open Disk Image", folder,
                                              "Disk images (*.img *.bin *.raw *.dd *.hdd);;All files (*)")
        if path:
            QSettings(APP, APP).setValue("folder", os.path.dirname(path))
            self.open_source(Source(path))

    def choose_device(self):
        dialog = DeviceDialog(self._load_devices, self)
        accepted = dialog.exec() == QDialog.Accepted
        dev = dialog.chosen()
        writable = dialog.write.isChecked()
        dialog.deleteLater()
        if accepted and dev:
            self.open_source(Source(dev.path, True, (dev.model or "").strip(), writable))

    def _load_devices(self, show):
        self.run("Looking for drives", lambda _task: devices.list_devices(), show,
                 failed=lambda error: show([], error))

    @staticmethod
    def _open_io(source: Source):
        """Worker thread only."""
        if source.is_device:
            return devices.open_device(source.path, source.writable)
        if not os.path.isfile(source.path):
            # Devices must go through the picker, which knows which ones are safe.
            raise FatxError("That is not a disk image file. Use Open Drive for a real drive.")
        return BlockIO(source.path, writable=source.writable)

    @classmethod
    def _open_disk(cls, source: Source):
        io = cls._open_io(source)
        try:
            return diskmod.Disk(io)
        except BaseException:
            io.close()
            raise

    @staticmethod
    def _survey(disk) -> list[PartInfo]:
        """Worker thread only: usage of every partition. One bad partition does not hide the rest."""
        infos = []
        for part in disk.partitions:
            info = PartInfo(part.letter, part.size, part.label or "", part.formatted)
            if part.formatted:
                try:
                    volume = disk.volume(part.letter)
                    info.total, info.free, info.cluster = volume.total_bytes, volume.free_bytes, volume.cluster_size
                except (FatxError, OSError) as exc:
                    info.error = readable_error(exc)
            infos.append(info)
        return infos

    def open_source(self, source: Source, keep_place=False):
        if self.task:
            return
        if self.mounted:
            self._release_mount(lambda: self.open_source(source, keep_place))
            return
        old, old_source = self.disk, self.source
        place = Location(self.here.letter, self.here.path) if keep_place else Location()

        def work(_task):
            if old:
                old.close()  # the lock must be released before the same disk is reopened
            try:
                disk = self._open_disk(source)
            except BaseException as exc:
                if not (keep_place and old_source):
                    raise
                # Changing the mode failed: go back to what was open before.
                disk = self._open_disk(Source(old_source.path, old_source.is_device, old_source.model, False))
                return disk, self._survey(disk), exc
            return disk, self._survey(disk), None

        def done(result):
            self.disk, self.infos, problem = result
            self.cut = self.dragged = None
            self.source = source
            if problem:
                source.writable = False
            self._clear_drag_cache()
            if not keep_place:
                self.back_stack, self.forward_stack = [], []
            self._show_partitions(place)
            if problem:
                self.show_error("The disk stays read-only", readable_error(problem))

        def failed(error):
            self._forget_disk()
            self.show_error(f"Could not open {source.name}", readable_error(error))

        self.disk = None
        if not self.run(f"Opening {source.name}", work, done, cancellable=False, failed=failed):
            self.disk = old

    def _forget_disk(self):
        self.disk = self.source = None
        self.cut = self.dragged = None
        self.infos = []
        self.here = Location()
        self.back_stack, self.forward_stack = [], []
        self.model.set_entries([])
        self._clear_drag_cache()
        self._sync()

    def close_disk(self):
        if not self.disk or self.task:
            return
        if self.mounted:
            self._release_mount(self.close_disk)
            return
        disk = self.disk
        self.run("Closing the disk", lambda _task: disk.close(), lambda _: self._forget_disk(),
                 writes=self.writable, cancellable=False)

    @property
    def writable(self):
        return bool(self.source and self.source.writable)

    def toggle_writing(self):
        want = self.write_switch.isChecked()
        self.write_switch.setChecked(self.writable)  # shows the real state until the reopen succeeds
        if not self.source or self.task or want == self.writable:
            return
        source = self.source
        if want and source.is_device and not self.ask(
                f"Allow changes to {source.name}?",
                f"{source.description}. Greenbox will be able to add, delete and format on this drive. "
                "Your system may ask for your password.", "Allow changes"):
            return
        self.open_source(Source(source.path, source.is_device, source.model, want), keep_place=True)

    # ---- navigation

    def info(self, letter=None) -> PartInfo | None:
        letter = letter or self.here.letter
        return next((i for i in self.infos if i.letter == letter), None)

    def _show_partitions(self, place=None):
        self.parts.blockSignals(True)
        self.parts.clear()
        for info in self.infos:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, info)
            state = f"{human_size(info.free)} free" if info.formatted and not info.error else "not readable"
            item.setData(Qt.AccessibleTextRole, f"{info.letter} {PURPOSE.get(info.letter, '')}, {state}")
            if info.label:
                item.setToolTip(info.label)
            self.parts.addItem(item)
        self.parts.blockSignals(False)
        place = place or self.here
        if not self.info(place.letter):
            usable = [i for i in self.infos if i.formatted and not i.error]
            best = next((i for i in usable if i.letter in ("E", "FATX")), None) or next(iter(usable or self.infos), None)
            place = Location(best.letter if best else "")
        self._load(place)

    def _partition_chosen(self, row):
        if 0 <= row < len(self.infos):
            if not self.go(Location(self.infos[row].letter)):
                self._mark_partition()

    def _mark_partition(self):
        self.parts.blockSignals(True)
        for row, info in enumerate(self.infos):
            if info.letter == self.here.letter:
                self.parts.setCurrentRow(row)
        self.parts.blockSignals(False)

    def go(self, place: Location) -> bool:
        if self.task or not self.disk:
            return False
        if place == self.here:
            return True
        origin = self.here

        def moved():
            self.back_stack.append(origin)
            self.forward_stack.clear()

        return self._load(place, moved)

    def _load(self, place: Location, moved=None, select=None) -> bool:
        """List a folder. The window changes only once the listing has succeeded."""
        info = self.info(place.letter)
        disk = self.disk

        def show(entries):
            origin = self.here
            if moved:
                moved()
            self.here = place
            self.model.set_entries(entries)
            self._show_cut()
            self._mark_partition()
            self.crumbs.set_path(place.letter if len(place.letter) != 1 else f"{place.letter}:", place.path)
            came_from = origin.path.rstrip("/").rsplit("/", 1)[-1] if parent(origin.path) == place.path and origin.path != place.path else None
            self._select(select or ([came_from] if came_from else []))
            self._sync()

        def failed(error):
            self._mark_partition()
            if isinstance(error, FatxError) and not isinstance(error, Cancelled) and place.path != "/" and not moved:
                self._load(Location(place.letter, "/"))  # the folder is gone after a change
            elif not isinstance(error, Cancelled):
                self.show_error("Could not open the folder", readable_error(error))

        if not info or not info.formatted or info.error:
            show([])
            return True
        return self.run("Reading folder", lambda _task: disk.volume(place.letter).listdir(place.path), show,
                        cancellable=False, failed=failed)

    def _select(self, names):
        selection = self.view.selectionModel()
        selection.clearSelection()
        wanted = {n.lower() for n in names}
        first = None
        for row in range(self.sorter.rowCount()):
            index = self.sorter.index(row, 0)
            if index.data().lower() in wanted:
                selection.select(index, QItemSelectionModel.Select | QItemSelectionModel.Rows)
                first = first or index
        if first is None and self.sorter.rowCount():
            first = self.sorter.index(0, 0)
        if first:
            selection.setCurrentIndex(first, QItemSelectionModel.NoUpdate)
            self.view.scrollTo(first)

    def go_back(self):
        self._travel(self.back_stack, self.forward_stack)

    def go_forward(self):
        self._travel(self.forward_stack, self.back_stack)

    def _travel(self, source, target):
        if source and not self.task and self.disk:
            origin = self.here

            def moved():
                source.pop()
                target.append(origin)

            self._load(source[-1], moved)

    def go_up(self):
        if self.here.path != "/":
            self.go(Location(self.here.letter, parent(self.here.path)))

    def reload(self, select=None):
        """Re-read usage and the current folder."""
        if not self.disk:
            return
        disk = self.disk

        def done(infos):
            self.infos = infos
            self._clear_drag_cache()
            self.parts.blockSignals(True)
            if [self.parts.item(i).data(Qt.UserRole).letter for i in range(self.parts.count())] == [i.letter for i in infos]:
                for row, info in enumerate(infos):
                    self.parts.item(row).setData(Qt.UserRole, info)
                self.parts.blockSignals(False)
                self._load(self.here, select=select)
            else:
                self.parts.blockSignals(False)
                self._show_partitions()

        self.run("Refreshing", lambda _task: self._survey(disk), done, cancellable=False)

    def _activated(self, index):
        entry = index.data(Qt.UserRole)
        if entry.is_dir:
            self.go(Location(self.here.letter, entry.path))
        else:
            self.show_properties()

    def selected(self):
        return [i.data(Qt.UserRole) for i in self.view.selectionModel().selectedRows(0)]

    def _context_menu(self, pos):
        menu = QMenu(self)
        if self.view.indexAt(pos).isValid():
            self._fill(menu, ("out", "cut", None, "rename", "delete", None, "properties"))
        else:
            self._fill(menu, ("in", "in_folder", "paste", "newfolder", None, "refresh"))
        menu.exec(self.view.viewport().mapToGlobal(pos))
        menu.deleteLater()

    # ---- state shown by the window

    def _sync(self):
        if not hasattr(self, "count_label"):
            return
        has_disk, idle = self.source is not None, self.task is None
        info = self.info()
        usable = bool(has_disk and info and info.formatted and not info.error)
        picked = self.selected() if usable else []
        edit = usable and self.writable and idle
        enabled = {
            "open": idle, "device": idle, "create": idle, "close": has_disk and idle,
            "in": edit, "in_folder": edit, "newfolder": edit, "rename": edit and len(picked) == 1,
            "delete": edit and bool(picked), "out": usable and idle and bool(picked),
            "properties": usable and idle and len(picked) == 1,
            "back": bool(self.back_stack), "forward": bool(self.forward_stack), "up": usable and self.here.path != "/",
            "refresh": has_disk, "cut": edit and bool(picked), "paste": edit,
        }
        for name, on in enabled.items():
            self.actions_by_name[name].setEnabled(bool(on))
        self.actions_by_name["mount"].setText("Un&mount Folder" if self.mounted else "&Mount as Folder...")
        self._sync_tools()
        self.pages.setCurrentIndex(1 if has_disk else 0)
        self.setWindowTitle(f"{self.source.name} - {APP}" if has_disk else APP)
        self.model.writable = self.view.writable = bool(usable and self.writable)
        self.write_switch.setChecked(self.writable)
        self.write_switch.setEnabled(idle)
        self.view.hint = ("This folder is empty. Drop files here to copy them in." if self.writable else
                          "This folder is empty.")
        if has_disk:
            width = max(self.parts.width() - 26, 150)
            self.disk_name.setText(self.disk_name.fontMetrics().elidedText(self.source.name, Qt.ElideMiddle, width))
            self.disk_name.setToolTip(self.source.path)
            total = self.disk.io.size if self.disk and hasattr(self.disk, "io") else 0
            detail = self.source.description + (f", {human_size(total)}" if total else "")
            if total or not self.disk_detail.text():
                self.disk_detail.setText(self.disk_detail.fontMetrics().elidedText(detail, Qt.ElideRight, width))
        self.pane_stack.setCurrentIndex(0 if usable or not has_disk or (not info and self.infos) else 1)
        if has_disk and not usable:
            self._describe_unusable(info)
        if usable:
            count = len(self.model.entries)
            text = f"{count} item{'s' * (count != 1)}"
            if picked:
                size = sum(e.size for e in picked if not e.is_dir)
                text = f"{len(picked)} of {text} selected" + (f", {human_size(size)}" if size else "")
            self.count_label.setText(text)
        else:
            self.count_label.setText("")
        self.mount_label.setText(f"Mounted at {self.mounted.mountpoint}" if self.mounted else "")

    def _describe_unusable(self, info):
        if not info and self.infos:
            return  # still loading
        whole = not any(i.formatted for i in self.infos)
        if whole:
            whole = not info or info.letter != "FATX"  # a blank memory unit or USB stick
            title, text = "No Xbox partitions here", "This disk is blank, or it belongs to something other than an original Xbox."
        elif info.error:
            title, text = f"{info.letter}: cannot be read", info.error
        else:
            title = f"{info.letter}: is not formatted"
            text = f"This {human_size(info.size)} partition holds no Xbox file system."
        if not self.writable:
            text += " Turn on Allow changes if you want to format it."
        self.unformatted_title.setText(title)
        self.unformatted_text.setText(text)
        self.unformatted_button.setText("Format Whole Disk..." if whole else "Format Partition...")
        self.unformatted_button.clicked.disconnect()
        self.unformatted_button.clicked.connect(self.format_disk if whole else self.format_partition)
        self.unformatted_button.setEnabled(self.writable and not self.task and not self.mounted)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync()

    # ---- copying

    def choose_copy_in(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Copy In", self._local_folder())
        if paths:
            QSettings(APP, APP).setValue("local", os.path.dirname(paths[0]))
            self.copy_in(paths)

    def choose_copy_in_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Copy In Folder", self._local_folder())
        if path:
            QSettings(APP, APP).setValue("local", os.path.dirname(path))
            self.copy_in([path])

    def _local_folder(self):
        return QSettings(APP, APP).value("local", str(Path.home()))

    def copy_in(self, paths, folder=None):
        """Copy local files or folders into `folder` (an Entry) or the folder on screen."""
        if not self.writable or self.task or not self.disk:
            return
        paths = [p.rstrip("/") for p in paths]
        target = folder.path if folder else self.here.path
        volume = self.disk.volume(self.here.letter)
        problems = [f"{os.path.basename(p)}: {name_problem(os.path.basename(p))}" for p in paths
                    if name_problem(os.path.basename(p))]
        if problems:
            self.show_error("These names do not work on an Xbox", "\n".join(problems[:8]) + "\n\nRename them, then copy again.")
            return

        def inspect(task):
            sizes = []
            for path in paths:
                task.check()
                sizes.append(tree_size(path))
            present = {e.name.lower() for e in volume.listdir(target)}
            clash = [os.path.basename(p) for p in paths if os.path.basename(p).lower() in present]
            return sizes, clash, volume.free_bytes

        def decide(result):
            sizes, clash, free = result
            if sum(sizes) > free:
                self.show_error("Not enough space", f"The files need {human_size(sum(sizes))}, and {self.here.letter}: "
                                                    f"has {human_size(free)} free.")
                return
            if clash and not self.ask(f"Replace {clash[0]}?" if len(clash) == 1 else f"Replace {len(clash)} items?",
                                      "Files with the same name will be overwritten. Folders are merged.", "Replace", True):
                return
            self._start_copy_in(volume, paths, sizes, target, bool(clash), folder is not None)

        self.run("Checking files", inspect, decide)

    def _start_copy_in(self, volume, paths, sizes, target, overwrite, into_folder):
        total = sum(sizes)

        def work(task):
            before, skipped = 0, 0
            for path, size in zip(paths, sizes):
                task.check()
                volume.inject(path, join(target, os.path.basename(path)),
                              progress=lambda done, _all, name, base=before: task.progress(base + done, total, name),
                              cancel=task.cancelled, overwrite=overwrite)
                skipped += len(volume.skipped)
                before += size
            volume.flush()
            return skipped

        def copied(skipped):
            note = f". Skipped {skipped} links or special files" if skipped else ""
            finish(f"Copied {human_size(total)}{note}")

        def finish(message=""):
            self.reload([] if into_folder else [os.path.basename(p) for p in paths])
            if message:
                self.statusBar().showMessage(message, 6000)

        def failed(error):
            if isinstance(error, Cancelled):
                finish("Cancelled. Files that had finished copying were kept.")
            else:
                self.show_error("The copy stopped", readable_error(error))
                finish()

        self.run("Copying in", work, copied, writes=True, failed=failed)

    def choose_copy_out(self):
        entries = self.selected()
        if not entries:
            return
        folder = QFileDialog.getExistingDirectory(self, "Copy Out To", self._local_folder())
        if folder:
            QSettings(APP, APP).setValue("local", folder)
            self.copy_out(entries, folder)

    @staticmethod
    def _measure(volume, entries, task):
        sizes = []
        for entry in entries:
            total = entry.size
            if entry.is_dir:
                total = 0
                for _folder, _dirs, files in volume.walk(entry.path):
                    task.check()
                    total += sum(getattr(f, "size", 0) for f in files)
            sizes.append(total)
        return sizes

    @classmethod
    def _extract(cls, task, volume, entries, folder):
        """Worker thread only. Returns the local paths written."""
        sizes = cls._measure(volume, entries, task)
        total, before, written = sum(sizes), 0, []
        if total > shutil.disk_usage(folder).free:
            raise FatxError(f"The files need {human_size(total)}, and {folder} does not have that much free space.")
        for entry, size in zip(entries, sizes):
            task.check()
            target = os.path.join(folder, safe_local_name(entry.name))
            volume.extract(entry.path, target,
                           progress=lambda done, _all, name, base=before: task.progress(base + done, total, name),
                           cancel=task.cancelled)
            written.append(target)
            before += size
        return written

    def copy_out(self, entries, folder):
        if self.task or not self.disk:
            return
        clash = [e.name for e in entries if os.path.lexists(os.path.join(folder, safe_local_name(e.name)))]
        if clash and not self.ask(f"Replace {clash[0]}?" if len(clash) == 1 else f"Replace {len(clash)} items?",
                                  f"{folder} already has files with the same name. They will be overwritten.", "Replace", True):
            return
        volume = self.disk.volume(self.here.letter)
        self.run("Copying out", lambda task: self._extract(task, volume, entries, folder),
                 lambda done: self.statusBar().showMessage(f"Copied {len(done)} item{'s' * (len(done) != 1)} to {folder}", 6000))

    def _clear_drag_cache(self):
        self.drag_cache = {}
        if self.temp:
            # Another application may still be reading a dropped file, so only drop the name here;
            # the directory itself goes when the window closes.
            self.old_temps = getattr(self, "old_temps", []) + [self.temp]
            self.temp = None

    def drag_out(self):
        """Drag to another application: extract to a temporary folder, then start the drag."""
        entries = self.selected()
        if not entries or self.task or not self.disk:
            return
        key = (self.here.letter, tuple(e.path for e in entries))
        if key in self.drag_cache:
            self._start_drag(self.drag_cache[key])
            return
        # A drag that may end on a folder of this disk starts at once. Files are prepared only
        # when the pointer leaves the window for another application.
        if self.writable and not self._start_drag([]):
            return
        if not self.temp:
            self.temp = tempfile.TemporaryDirectory(prefix="greenbox-", ignore_cleanup_errors=True)
        folder = tempfile.mkdtemp(dir=self.temp.name)
        volume = self.disk.volume(self.here.letter)

        def ready(paths):
            self.drag_cache[key] = paths
            if QApplication.mouseButtons() & Qt.LeftButton:
                self._start_drag(paths)
            else:
                self.statusBar().showMessage("Ready. Drag the files again to drop them.", 8000)

        self.run("Preparing files to drag", lambda task: self._extract(task, volume, entries, folder), ready)

    def _start_drag(self, paths) -> bool:
        """Returns True if the pointer left the window with files that still have to be prepared."""
        mime = QMimeData()
        if paths:
            mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        if self.writable:
            mime.setData(INTERNAL, b"drag")
            self.dragged = (self.here.letter, self.selected())
        drag = QDrag(self.view)
        drag.setMimeData(mime)
        many = len(self.selected()) != 1
        drag.setPixmap(glyph("image" if many else "file", QApplication.palette().color(QPalette.Highlight), 32, 0.3))
        watch = LeaveWatch()
        if not paths:
            self.windowHandle().installEventFilter(watch)
        drag.exec(Qt.CopyAction | Qt.MoveAction if self.writable else Qt.CopyAction)
        self.windowHandle().removeEventFilter(watch)
        return watch.left

    def _dropped_inside(self, letter, path):
        """Entries dragged from this window onto a folder, a breadcrumb or a partition."""
        origin, entries = self.dragged or ("", ())
        self.dragged = None
        if entries:
            QTimer.singleShot(0, lambda: self.move_to(entries, origin, Location(letter or self.here.letter, path)))

    # ---- editing

    def _change(self, title, fn, select=None, cancellable=False, note="", stopped=""):
        """A short write followed by a refresh, also after an error so the view stays truthful."""
        volume = self.disk.volume(self.here.letter)

        def work(task):
            try:
                fn(volume, task)
            finally:
                volume.flush()

        def failed(error):
            if not isinstance(error, Cancelled):
                self.show_error(f"{title}: failed", readable_error(error))
            self.reload()
            if isinstance(error, Cancelled):
                self.statusBar().showMessage(stopped or "Cancelled", 8000)

        self.run(title, work, lambda _: self.reload(select), writes=True, cancellable=cancellable, failed=failed,
                 note=note, count="items")

    def new_folder(self):
        dialog = NameDialog("New Folder", "Folder name", [e.name for e in self.model.entries], self)
        if self.run_dialog(dialog):
            name = dialog.name()
            path = join(self.here.path, name)
            self._change("Creating the folder", lambda volume, _task: volume.mkdir(path), [name])

    def rename_current(self):
        index = self.view.currentIndex()
        if self.writable and index.isValid():
            self.view.edit(index.siblingAtColumn(0))

    def rename(self, entry, name):
        problem = name_problem(name)
        if not problem and name.lower() != entry.name.lower() and any(e.name.lower() == name.lower() for e in self.model.entries):
            problem = "Another item here already has that name."
        if problem:
            QTimer.singleShot(0, lambda: self.show_error("That name does not work", problem))
            return
        target = join(parent(entry.path), name)
        QTimer.singleShot(0, lambda: self._change("Renaming", lambda volume, _task: volume.rename(entry.path, target), [name]))

    def delete_selected(self):
        entries = self.selected()
        if not entries or not self.writable:
            return
        title = f"Delete {entries[0].name}?" if len(entries) == 1 else f"Delete {len(entries)} items?"
        text = "Everything inside is deleted too. " if any(e.is_dir for e in entries) else ""
        if not self.ask(title, text + "There is no trash on an Xbox disk, so this cannot be undone.", "Delete", True):
            return

        def work(volume, task):
            for i, entry in enumerate(entries):
                task.check()
                task.progress(i, len(entries), entry.name)
                volume.remove(entry.path, recursive=entry.is_dir)

        # The engine deletes each item, with everything in it, as one step: stopping halfway could
        # leave space that belongs to nothing.
        many = len(entries) > 1
        self._change("Deleting", work, cancellable=many,
                     note="Cancel stops before the next item. Items already deleted stay deleted." if many else "",
                     stopped="Stopped. Items deleted so far stay deleted, the rest were kept.")

    # ---- moving inside the disk

    def cut_selected(self):
        entries = self.selected()
        if entries and self.writable:
            self.cut = (self.here.letter, entries)
            mime = QMimeData()
            mime.setData(INTERNAL, b"cut")
            QApplication.clipboard().setMimeData(mime)
            self._show_cut()
            count = f"{len(entries)} items" if len(entries) != 1 else entries[0].name
            self.statusBar().showMessage(f"Open the destination folder, then paste to move {count}.", 8000)

    def _show_cut(self):
        letter, entries = self.cut or ("", ())
        self.model.set_cut({e.path for e in entries} if letter == self.here.letter else set())

    @staticmethod
    def _clipboard():
        return QApplication.clipboard().mimeData() or QMimeData()

    def paste(self):
        mime = self._clipboard()
        if mime.hasFormat(INTERNAL):
            if self.cut:
                letter, entries = self.cut
                self.move_to(entries, letter, Location(self.here.letter, self.here.path))
        elif FileView.local_paths(mime):
            self.copy_in(FileView.local_paths(mime))

    def move_to(self, entries, letter, target: Location):
        """Move entries of partition `letter` into a folder of this disk."""
        info = self.info(target.letter)
        if not entries or not self.writable or self.task or not self.disk:
            return
        if not info or not info.formatted or info.error:
            self.show_error("Nothing was moved", f"{target.letter}: has no readable file system.")
            return
        if letter == target.letter and all(parent(e.path) == target.path for e in entries):
            return  # already there
        source, dest, same = self.disk.volume(letter), self.disk.volume(target.letter), letter == target.letter

        def work(task):
            present = {e.name.lower() for e in dest.listdir(target.path)}
            clash = [e.name for e in entries if e.name.lower() in present]
            if clash:
                raise FatxError(f"The destination already has {', '.join(clash[:5])}. Rename or delete it first.")
            for entry in entries:
                if same and entry.is_dir and (target.path + "/").lower().startswith(entry.path.lower() + "/"):
                    raise FatxError(f"{entry.name} cannot be moved into itself.")
            sizes = [0] * len(entries) if same else self._measure(source, entries, task)
            if sum(sizes) > dest.free_bytes:
                raise FatxError(f"The files need {human_size(sum(sizes))}, and {target.letter}: has "
                                f"{human_size(dest.free_bytes)} free.")
            done = 0
            try:
                for entry, size in zip(entries, sizes):
                    task.check()
                    goal = join(target.path, entry.name)
                    if same:
                        source.rename(entry.path, goal)
                    else:
                        move_across(source, entry, dest, goal, task, done, sum(sizes))
                    done += size
            finally:
                source.flush()
                dest.flush()

        def finish(message):
            self.cut = None
            if self._clipboard().hasFormat(INTERNAL):
                QApplication.clipboard().clear()
            self.reload([e.name for e in entries])
            self.statusBar().showMessage(message, 8000)

        def failed(error):
            if isinstance(error, Cancelled):
                finish("Stopped. Items that had finished moving stay in the new folder, the rest were not moved.")
            else:
                self.show_error("The move stopped", readable_error(error))
                self.reload()

        self.run("Moving", work, lambda _: finish(f"Moved {len(entries)} item{'s' * (len(entries) != 1)}"), writes=True,
                 failed=failed, note="" if same else "Each original is deleted only after its copy is complete.")

    def show_properties(self):
        entries = self.selected()
        if len(entries) != 1 or not self.disk:
            return
        entry, volume, letter = entries[0], self.disk.volume(self.here.letter), self.here.letter

        def work(task):
            files = folders = total = 0
            if entry.is_dir:
                for _path, subfolders, names in volume.walk(entry.path):
                    task.check()
                    folders += len(subfolders)
                    files += len(names)
                    total += sum(getattr(f, "size", 0) for f in names)
            return files, folders, total

        def show(contents):
            drive = f"{letter}:" if len(letter) == 1 else letter
            dialog = PropertiesDialog(drive, entry, contents, self.writable, self)
            if self.run_dialog(dialog) and self.writable and dialog.attributes() != entry.attr:
                attributes = dialog.attributes()
                self._change("Saving attributes", lambda vol, _task: vol.set_attr(entry.path, attributes), [entry.name])

        self.run("Reading properties", work, show)

    # ---- partition and disk tools

    def _rows(self):
        parts = sorted(self.disk.partitions, key=lambda p: p.offset)
        return [(p.letter, PURPOSE.get(p.letter, ""), p.offset, p.size) for p in parts]

    # ---- mounting

    def toggle_mount(self):
        if self.mounted:
            self._release_mount(lambda: None)
            return
        if not self.disk or self.task:
            return
        path = QFileDialog.getExistingDirectory(self, "Choose an Empty Folder to Mount On", self._local_folder())
        if path:
            self.mount_at(path)

    def mount_at(self, path):
        disk, read_only = self.disk, not self.writable

        def work(_task):
            from . import fusefs  # needs libfuse, which the rest of the app does not
            return fusefs.mount(disk, path, foreground=False, read_only=read_only)

        def done(mounted):
            self.mounted = mounted
            self.watch.start(1000)
            self._sync()
            self.statusBar().showMessage(f"Mounted. Open {path} in your file manager.", 8000)

        self.run("Mounting", work, done, cancellable=False,
                 failed=lambda error: self.show_error("Could not mount the disk", readable_error(error)))

    def _watch_mount(self):
        if self.mounted and not self.mounted.active and not self.task:  # unmounted from outside
            self._release_mount(lambda: None)

    def _release_mount(self, then, failed=None):
        """Unmount if mounted, then call `then`. Unmounting waits for unwritten data."""
        if not self.mounted:
            then()
            return
        mounted, letter = self.mounted, self.here.letter

        def gone(error=None):
            if mounted.active:
                self.show_error("Could not unmount", readable_error(error) + "\n\nClose programs using the folder and try again.")
                if failed:
                    failed()
                return
            self.watch.stop()
            self.mounted = None
            self._sync()
            if error:
                self.show_error("The mount ended with a problem", readable_error(error))
            then()
            if self.disk and self.writable and not self.task and letter == self.here.letter:
                self.reload()  # files may have changed through the folder

        self.run("Unmounting", lambda _task: mounted.unmount(), lambda _: gone(), writes=True, cancellable=False, failed=gone)

    # ---- window events

    def build_drive(self):
        from .gui_build import build_drive  # it builds on the widgets of this module
        build_drive(self)

    def about(self):
        QMessageBox.about(self, f"About {APP}", f"<b>{APP}</b><p>Manages original Xbox (FATX) hard drives and disk images "
                          "on Linux.</p><p>Not affiliated with Microsoft.</p>")

    def dragEnterEvent(self, event):
        paths = FileView.local_paths(event.mimeData())
        if not self.source and not self.task and len(paths) == 1 and os.path.isfile(paths[0]):
            event.setDropAction(Qt.CopyAction)
            event.accept()

    def dropEvent(self, event):
        paths = FileView.local_paths(event.mimeData())
        if paths and not self.source:
            event.setDropAction(Qt.CopyAction)
            event.accept()
            QTimer.singleShot(0, lambda: self.open_source(Source(paths[0])))

    def closeEvent(self, event):
        if self.task:
            event.ignore()
            if self.task_writes:
                self.statusBar().showMessage("Still writing to the disk. Wait for it to finish, or cancel it first.", 6000)
            else:
                self.close_wanted = True
                self.task.stop.set()
            return
        self.close_wanted = False
        if self.mounted:
            event.ignore()
            self._release_mount(self.close)
            return
        if self.disk:
            # Closing flushes, which can block on a slow drive: do it on a worker, then close again.
            event.ignore()
            disk = self.disk
            self.close_wanted = True

            def failed(error):
                self._forget_disk()
                self.show_error("The disk did not close cleanly", readable_error(error))

            self.run("Closing the disk", lambda _task: disk.close(), lambda _: self._forget_disk(),
                     writes=self.writable, cancellable=False, failed=failed)
            return
        QSettings(APP, APP).setValue("geometry", self.saveGeometry())
        for temp in getattr(self, "old_temps", []) + ([self.temp] if self.temp else []):
            temp.cleanup()
        self.temp, self.old_temps = None, []
        event.accept()


def move_across(source, entry, dest, goal, task, before, total):
    """Move between partitions: copy everything, then delete the original."""
    done = before

    def copy(item, target):
        nonlocal done
        task.check()
        if item.is_dir:
            dest.mkdir(target)
            for child in source.listdir(item.path):
                copy(child, join(target, child.name))
        else:
            dest.create(target)
            position = 0
            while position < item.size:
                task.check()
                data = source.read(item.path, position, 1 << 20)
                if not data:
                    raise FatxError(f"{item.path} cannot be read completely.")
                dest.write_at(target, position, data)
                position += len(data)
                done += len(data)
                task.progress(done, total, item.name)
        dest.set_attr(target, item.attr)
        dest.set_times(target, modified=item.modified, created=item.created, accessed=item.accessed)

    try:
        copy(entry, goal)
        dest.flush()
        task.check()
    except BaseException:
        if dest.exists(goal):
            dest.remove(goal, recursive=entry.is_dir)
        raise
    source.remove(entry.path, recursive=entry.is_dir)


def safe_local_name(name: str) -> str:
    """A name read from a disk must never escape the destination folder."""
    name = "".join("_" if c in "/\0" else c for c in name)
    return "_" if name in ("", ".", "..") else name


def app_icon() -> QIcon:
    return QIcon(str(Path(__file__).with_name("icon.svg")))


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    app = QApplication.instance() or QApplication([APP])
    app.setApplicationName(APP)
    app.setApplicationDisplayName("")
    app.setDesktopFileName("greenbox")
    app.setWindowIcon(app_icon())
    window = MainWindow()
    window.show()
    if args:
        QTimer.singleShot(0, lambda: window.open_source(Source(os.path.abspath(args[0]))))
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
