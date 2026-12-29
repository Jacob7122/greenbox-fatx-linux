"""The guided "Build Xbox Drive" window: target, console, layout, files, check, result.

Choosing and exploring only reads. The one place that writes to a drive or creates an image is
BuildDialog.build(), which needs the typed name. If the chosen files were edited in the explorer,
the check step first gathers them in a temporary folder on this computer, as hard links where possible.
"""
from __future__ import annotations

import os
import shutil
import stat
import tempfile
import threading
import time
from datetime import datetime
from types import SimpleNamespace

from PySide6.QtCore import QEvent, QSettings, QSize, Qt
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMenu, QProgressBar, QPushButton, QRadioButton,
    QScrollArea, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

from . import builder, devices, disk as diskmod, formatting, gui_tools
from .fatx import Cancelled, FatxError
from .gui import Breadcrumb, DeviceDialog, FileModel, FileSort, FileView
from .gui_common import (
    APP, F_START, PURPOSE, SECTOR, ConfirmErase, Muted, Source, heading, human_size, icon, join,
    name_problem, parent as parent_path, readable_error, warn_color,
)
from .gui_tools import IMAGES, CreateImageDialog, LayoutOptions, PathRow, facts_form, note_label, paragraph, sentences

MAX_FILE = 0xFFFFFFFF
MAX_ITEMS = 500_000
CHUNK = 1 << 20
LETTERS = "CEFG"
NO_PROMISE = ("Greenbox can only look at names, sizes and file headers. A passed check is not a promise that the console "
              "will boot.")
MODCHIP = ("A modchip is a small board added inside the console, or a rewritten BIOS chip, that lets it start software "
           "Microsoft did not sign.")
SOFTMOD = ("A softmod is a set of files on the hard drive that opens up a console whose hardware and BIOS are still "
           "original.")
WORDS = {"stop": "Must fix", "warn": "Please check", "ok": "Fine"}


# --------------------------------------------------------------------------- the chosen files

class Item:
    """A file or folder that will be copied. It has what FileModel needs from an entry."""
    __slots__ = ("name", "is_dir", "size", "modified", "local", "member", "children", "path", "problem")
    attr = 0

    def __init__(self, name, is_dir, size=0, modified=None, local=None, member=None):
        self.name, self.is_dir, self.size, self.modified = name, is_dir, size, modified
        self.local, self.member = local, member  # a path here, or (zip path, name inside it)
        self.children = [] if is_dir else None
        self.path = self.problem = ""

    def find(self, name):
        return next((c for c in self.children if c.name.lower() == name.lower()), None)


def everything(root):
    """Every item below root, folders before their contents."""
    stack = [root]
    while stack:
        for child in stack.pop().children:
            yield child
            if child.is_dir:
                stack.append(child)


def _stamp(value):
    try:
        return datetime.fromtimestamp(value)
    except (OverflowError, ValueError, OSError):
        return None


def read_local(path, check=lambda: None):
    """A file or folder of this computer as an Item, and how many links and special files it left out.

    Unlike the engine this keeps names that the Xbox cannot store, so that they can be seen and fixed.
    """
    top = os.path.realpath(path)
    info = os.stat(top)
    root = Item(os.path.basename(os.path.normpath(path)) or "files", stat.S_ISDIR(info.st_mode), info.st_size,
                _stamp(info.st_mtime), top)
    if not root.is_dir:
        if not stat.S_ISREG(info.st_mode):
            raise FatxError(f"{path} is not a normal file.")
        return root, 0
    root.size, left_out, count, stack = 0, 0, 0, [root]
    while stack:
        here = stack.pop()
        with os.scandir(here.local) as found:
            for entry in found:
                check()
                local = entry.path
                if entry.is_symlink():  # same rule as the engine: only links to files inside the folder
                    local = os.path.realpath(local)
                    if not (local.startswith(top.rstrip("/") + "/") and os.path.isfile(local)):
                        left_out += 1
                        continue
                info = os.stat(local, follow_symlinks=False)
                is_dir = stat.S_ISDIR(info.st_mode)
                if not is_dir and not stat.S_ISREG(info.st_mode):
                    left_out += 1
                    continue
                count += 1
                if count > MAX_ITEMS:
                    raise FatxError(f"{path} holds more than {MAX_ITEMS:,} items. Choose a smaller folder.")
                item = Item(entry.name, is_dir, 0 if is_dir else info.st_size, _stamp(info.st_mtime), local)
                here.children.append(item)
                if is_dir:
                    stack.append(item)
    return root, left_out


def _zip_date(info):
    try:
        return datetime(*info.date_time)
    except ValueError:
        return None


def read_zip(path, check=lambda: None):
    """The contents of a zip as a folder Item. The engine refuses unsafe or damaged zips."""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise FatxError(f"{path} is not a file.")
    source = formatting._Source(path)
    try:
        root = Item(os.path.basename(path), True)
        folders = {"": root}
        for rel in source.dirs:
            up, _, name = rel.rpartition("/")
            folders[rel.lower()] = item = Item(name, True)
            folders[up.lower()].children.append(item)
        for rel, size, _local, info in source.files:
            check()
            up, _, name = rel.rpartition("/")
            folders[up.lower()].children.append(Item(name, False, size, _zip_date(info), member=(path, rel)))
        return root, 0
    finally:
        source.close()


class Selection:
    """What goes onto one partition."""

    def __init__(self):
        self.clear()

    def clear(self):
        self.root, self.origin, self.left_out = Item("", True), "", 0

    def replace(self, root, origin, left_out=0):
        self.root, self.origin, self.left_out = root, origin, left_out

    def folder(self, path):
        here = self.root
        for part in [p for p in path.split("/") if p]:
            here = next((c for c in here.children if c.name == part and c.is_dir), None)
            if here is None:
                return None
        return here

    @staticmethod
    def clashes(dest, items):
        """Names of files that adding items to dest would replace."""
        found, stack = [], [(dest, items)]
        while stack:
            here, new = stack.pop()
            old = {c.name.lower(): c for c in here.children}
            for item in new:
                there = old.get(item.name.lower())
                if there is None:
                    continue
                if there.is_dir and item.is_dir:
                    stack.append((there, item.children))
                else:
                    found.append(item.name)
        return found

    def add(self, dest, items):
        """Merge folders, replace files."""
        self.origin = ""
        stack = [(dest, items)]
        while stack:
            here, new = stack.pop()
            old = {c.name.lower(): c for c in here.children}
            for item in new:
                there = old.get(item.name.lower())
                if there is not None and there.is_dir and item.is_dir:
                    stack.append((there, item.children))
                    continue
                if there is not None:
                    here.children.remove(there)
                here.children.append(item)

    def remove(self, folder, items):
        self.origin = ""
        gone = {id(i) for i in items}
        folder.children = [c for c in folder.children if id(c) not in gone]

    def measure(self, cluster):
        """Sizes of every folder, clusters needed, and what the Xbox cannot store."""
        files = size = 0
        needed, bad, order = max(1, -(-len(self.root.children) * 64 // cluster)), [], [self.root]
        self.root.path, stack = "/", [self.root]
        while stack:
            here = stack.pop()
            names = {}
            for child in here.children:
                names[child.name.lower()] = names.get(child.name.lower(), 0) + 1
            for child in here.children:
                child.path = join(here.path, child.name)
                child.problem = name_problem(child.name)
                if names[child.name.lower()] > 1:
                    child.problem = "Another item here has the same name apart from capital letters."
                if child.is_dir:
                    needed += max(1, -(-len(child.children) * 64 // cluster))
                    child.size = 0
                    order.append(child)
                    stack.append(child)
                else:
                    files += 1
                    size += child.size
                    needed += -(-child.size // cluster)
                    if child.size > MAX_FILE:
                        child.problem = "The Xbox cannot store files of 4 GiB or more."
                if child.problem:
                    bad.append(child)
        for folder in reversed(order):  # contents before their folder
            folder.size = sum(c.size for c in folder.children)
        return SimpleNamespace(files=files, bytes=size, needed=needed * cluster, bad=bad)


def gather(selection, target, task):
    """Build the edited selection as a real folder at target, for the engine to read."""
    items = list(everything(selection.root))
    device = os.stat(os.path.dirname(target)).st_dev
    copies = sum(i.size for i in items if not i.is_dir and (i.member or os.stat(i.local).st_dev != device))
    if copies > shutil.disk_usage(os.path.dirname(target)).free:
        raise FatxError(f"The files you edited need {human_size(copies)} of temporary space on this computer, in "
                        f"{os.path.dirname(target)}. Free some space, or choose folders without editing them here.")
    total, done, zips = sum(i.size for i in items if not i.is_dir), 0, {}
    os.mkdir(target)
    try:
        for item in items:
            task.check()
            goal = target + item.path
            if item.is_dir:
                os.mkdir(goal)
                continue
            if item.member:
                archive, rel = item.member
                if archive not in zips:
                    source = formatting._Source(archive)
                    zips[archive] = source, {f[0]: f[3] for f in source.files}
                source, members = zips[archive]
                if rel not in members:
                    raise FatxError(f"{archive} changed since you chose it. Add it again.")
                with source._open(rel, members[rel]) as reader, open(goal, "xb") as out:
                    done = _pour(reader, out, item, done, total, task)
                    reader.finish()
                if item.modified:
                    stamp = time.mktime(item.modified.timetuple())
                    os.utime(goal, (stamp, stamp))
                continue
            try:
                os.link(item.local, goal, follow_symlinks=False)
                done += item.size
                task.progress(done, total, item.name)
            except OSError:  # another file system, or not our file
                with open(item.local, "rb") as reader, open(goal, "xb") as out:
                    done = _pour(reader, out, item, done, total, task)
                shutil.copystat(item.local, goal)
    finally:
        for source, _members in zips.values():
            source.close()


def _pour(reader, out, item, done, total, task):
    while data := reader.read(CHUNK):
        task.check()
        out.write(data)
        done += len(data)
        task.progress(done, total, item.name)
    return done


# --------------------------------------------------------------------------- the explorer

class ChosenModel(FileModel):
    """FileModel that also shows folder sizes and marks what the Xbox cannot store."""

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid():
            item = self.entries[index.row()]
            if role == Qt.DisplayRole and index.column() == 1:
                return human_size(item.size)
            if item.problem and role == Qt.ToolTipRole:
                return item.problem
            if item.problem and role == Qt.ForegroundRole:
                return warn_color(QApplication.palette())
        return super().data(index, role)


class FilesPage(QWidget):
    """The chosen files per partition. Nothing here writes; it only edits the lists."""

    def __init__(self, dialog):
        super().__init__()
        self.dialog, self.main = dialog, dialog.main
        self.selections = {c: Selection() for c in LETTERS}
        self.parts, self.facts = {}, {}
        self.letter, self.path = "C", "/"
        self.on_change = lambda: None

        intro = paragraph("Greenbox includes no Xbox files. You supply your own dashboard and softmod files. Pick a kit folder "
                          "that has folders named C, E, F or G in it, or choose a partition and add files to it.")
        self.kit = QPushButton("Choose kit folder...")
        self.kit.clicked.connect(lambda: self.choose_kit())
        top = QHBoxLayout()
        top.setSpacing(16)
        top.addWidget(intro, 1)
        top.addWidget(self.kit, 0, Qt.AlignTop)

        self.list = QListWidget()
        self.list.setFixedWidth(170)
        self.list.setSpacing(1)
        self.list.setAccessibleName("Partitions")
        self.list.currentRowChanged.connect(self._picked)

        self.add_button = QPushButton("Add")
        menu = QMenu(self.add_button)
        menu.addAction("Files...", self.choose_files)
        menu.addAction("A folder and everything in it...", self.choose_folder)
        menu.addSeparator()
        menu.addAction("Only what is inside a folder...", self.choose_contents)
        menu.addAction("Unpack a zip file...", self.choose_zip)
        self.add_button.setMenu(menu)
        self.remove_button = QPushButton("Remove")
        self.remove_button.setToolTip("Leave the selected items out. The originals on this computer are not deleted.")
        self.remove_button.clicked.connect(self.remove_selected)
        self.clear_button = QPushButton("Remove all")
        self.clear_button.clicked.connect(self.clear)
        self.up_button = QToolButton()
        self.up_button.setAutoRaise(True)
        self.up_button.setToolTip("Up one folder")
        self.up_button.clicked.connect(lambda: self.go(parent_path(self.path)))
        self.crumbs = Breadcrumb()
        self.crumbs.setAcceptDrops(False)
        self.crumbs.navigate.connect(self.go)
        tools = QHBoxLayout()
        tools.setSpacing(6)
        tools.addWidget(self.up_button)
        tools.addWidget(self.crumbs, 1)
        for button in (self.add_button, self.remove_button, self.clear_button):
            tools.addWidget(button)

        self.model = ChosenModel(self)
        self.sorter = FileSort(self)
        self.sorter.setSourceModel(self.model)
        self.view = FileView()
        self.view.setFrameShape(QFrame.StyledPanel)
        self.view.setModel(self.sorter)
        self.view.setAccessibleName("Files that will be copied")
        self.view.sortByColumn(0, Qt.AscendingOrder)
        self.view.setDragEnabled(False)
        self.view.writable = self.model.writable = True
        self.view.header().setStretchLastSection(False)
        self.view.header().setSectionResizeMode(0, self.view.header().ResizeMode.Stretch)
        for column, width in ((1, 90), (2, 130), (3, 130)):
            self.view.setColumnWidth(column, width)
        self.view.activated.connect(self._opened)
        self.view.dropped.connect(lambda paths, folder: self.add_paths(paths, folder.path if folder else self.path))
        self.view.customContextMenuRequested.connect(self._context_menu)
        self.view.selectionModel().selectionChanged.connect(lambda *_: self._sync())
        self.model.rename_requested.connect(self.rename, Qt.QueuedConnection)  # the editor closes first

        self.space = QProgressBar()
        self.space.setTextVisible(False)
        self.space.setFixedHeight(8)
        self.space.setRange(0, 1000)
        self.space_text = Muted()
        space = QHBoxLayout()
        space.addWidget(self.space, 1)
        space.addWidget(self.space_text)

        side = QVBoxLayout()
        side.setSpacing(6)
        side.addLayout(tools)
        side.addWidget(self.view, 1)
        side.addLayout(space)
        middle = QHBoxLayout()
        middle.setSpacing(12)
        middle.addWidget(self.list)
        middle.addLayout(side, 1)

        self.folders = QCheckBox("Also make the usual empty folders, such as E:/UDATA, E:/TDATA and E:/Games")
        self.folders.setChecked(True)
        self.note = note_label()
        self.note.hide()
        self.problem = paragraph()
        self.show_problem = QPushButton("Show")
        self.show_problem.clicked.connect(self.go_to_problem)
        problem = QHBoxLayout()
        problem.addWidget(self.problem, 1)
        problem.addWidget(self.show_problem)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addLayout(top)
        layout.addLayout(middle, 1)
        layout.addWidget(self.folders)
        layout.addWidget(self.note)
        layout.addLayout(problem)
        self.tint()

    def tint(self):
        palette = QApplication.palette()
        self.up_button.setIcon(icon("up", palette))
        self.model.make_icons()
        self.problem.setStyleSheet(f"color: {warn_color(palette).name()}")

    # ---- what is shown

    def set_layout(self, plan):
        """The partitions of the chosen layout that can take files."""
        self.parts = {p.letter: p for p in sorted(plan.partitions, key=lambda p: p.letter) if p.letter in LETTERS}
        unused = [c for c in LETTERS if c not in self.parts and self.selections[c].root.children]
        self.say(f"The files you chose for {' and '.join(f'{c}:' for c in unused)} are not used, because the layout has no "
                 "such partition." if unused else "")
        self.list.blockSignals(True)
        self.list.clear()
        for letter in self.parts:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, letter)
            item.setSizeHint(QSize(150, 46))
            self.list.addItem(item)
        if self.letter not in self.parts:
            self.letter, self.path = "C", "/"
        self.list.setCurrentRow(list(self.parts).index(self.letter))
        self.list.blockSignals(False)
        for letter in self.parts:
            self._measure(letter)
        self.go(self.path)

    def say(self, text):
        self.note.setText(text)
        self.note.setVisible(bool(text))

    def _measure(self, letter):
        part = self.parts[letter]
        facts = self.selections[letter].measure(part.cluster_size)
        facts.room = formatting._geometry(part.size, part.cluster_size)[2] * part.cluster_size
        self.facts[letter] = facts
        item = self.list.item(list(self.parts).index(letter))
        state = "Too full" if facts.needed > facts.room else "Needs attention" if facts.bad else \
            f"{human_size(facts.bytes)}, {facts.files:,} file{'' if facts.files == 1 else 's'}" if facts.files else "Nothing chosen"
        item.setText(f"{letter}: {PURPOSE[letter]}\n{state}")

    @property
    def selection(self):
        return self.selections[self.letter]

    def _picked(self, row):
        if row >= 0:
            self.letter = self.list.item(row).data(Qt.UserRole)
            self.go("/")

    def go(self, path, select=()):
        folder = self.selection.folder(path)
        if folder is None:
            path, folder = "/", self.selection.root
        self.path = path
        self.model.set_entries(folder.children)
        self.crumbs.set_path(f"{self.letter}:", path)
        self.view.hint = ("This folder is empty." if path != "/" else
                          f"Nothing chosen for {self.letter}: yet. Use Add, or drop files here. "
                          + ("The dashboard goes here, next to its own folders." if self.letter == "C" else
                             "You can leave it empty."))
        for row in range(self.sorter.rowCount()):
            index = self.sorter.index(row, 0)
            if index.data(Qt.UserRole).name in select:
                self.view.setCurrentIndex(index)
                self.view.scrollTo(index)
                break
        self._sync()

    def _opened(self, index):
        item = index.data(Qt.UserRole)
        if item and item.is_dir:
            self.go(item.path)

    def selected(self):
        return [i.data(Qt.UserRole) for i in self.view.selectionModel().selectedRows(0)]

    def find_problem(self):
        """Why these files cannot be used, and the item to show."""
        for letter, facts in self.facts.items():
            if letter in self.parts and facts.bad:
                more = f" {len(facts.bad) - 1:,} more items need attention." if len(facts.bad) > 1 else ""
                return f"{letter}:{facts.bad[0].path}: {facts.bad[0].problem} Rename it with F2, or remove it.{more}", facts.bad[0]
        for letter, facts in self.facts.items():
            if letter in self.parts and facts.needed > facts.room:
                return (f"{letter}: is {human_size(facts.needed - facts.room)} too full. Remove something, or move it to another "
                        "partition."), None
        return "", None

    def _sync(self):
        facts = self.facts.get(self.letter)
        if not facts:
            return
        self.space.setValue(int(min(facts.needed / facts.room, 1) * 1000) if self.selection.root.children else 0)
        free = facts.room - facts.needed
        self.space_text.setText(f"{human_size(facts.bytes)} chosen, {human_size(free)} free of {human_size(facts.room)}" if free >= 0
                                else f"{human_size(facts.bytes)} chosen, {human_size(-free)} more than fits")
        self.up_button.setEnabled(self.path != "/")
        self.remove_button.setEnabled(bool(self.selected()))
        self.clear_button.setEnabled(bool(self.selection.root.children))
        problem, item = self.find_problem()
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        self.show_problem.setVisible(item is not None)
        self.on_change()

    def go_to_problem(self):
        item = self.find_problem()[1]
        if item:
            letter = next(c for c, f in self.facts.items() if c in self.parts and item in f.bad)
            self.list.setCurrentRow(list(self.parts).index(letter))
            self.go(parent_path(item.path), [item.name])
            self.view.setFocus()

    def _changed(self, letter=None, select=()):
        self._measure(letter or self.letter)
        self.go(self.path, select)

    def _context_menu(self, pos):
        items = self.selected()
        menu = QMenu(self)
        if len(items) == 1 and items[0].is_dir:
            menu.addAction("Open", lambda: self.go(items[0].path))
        if len(items) == 1:
            menu.addAction("Rename", lambda: self.view.edit(self.view.currentIndex()))
        if items:
            menu.addAction("Remove", self.remove_selected)
            menu.exec(self.view.viewport().mapToGlobal(pos))
        menu.deleteLater()

    # ---- changing the lists

    def rename(self, item, name):
        problem = name_problem(name)
        folder = self.selection.folder(self.path)
        if not problem and any(c is not item and c.name.lower() == name.lower() for c in folder.children):
            problem = "Another item here already has that name."
        if problem:
            self.say(problem)
            return
        self.say("")
        self.selection.origin = ""
        item.name = name
        self._changed(select=[name])

    def remove_selected(self):
        items = self.selected()
        if items and not self.main.task:
            self.say("")
            self.selection.remove(self.selection.folder(self.path), items)
            self._changed()

    def clear(self):
        if not self.main.task:
            self.say("")
            self.selection.clear()
            self.path = "/"
            self._changed()

    def _start_folder(self):
        return QSettings(APP, APP).value("local", os.path.expanduser("~"))

    def _remember(self, path):
        QSettings(APP, APP).setValue("local", os.path.dirname(path))

    def choose_kit(self):
        path = QFileDialog.getExistingDirectory(self, "Kit Folder", self._start_folder())
        if path:
            self._remember(path)
            self.load_kit(path)

    def choose_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, f"Add Files to {self.letter}:", self._start_folder())
        if paths:
            self._remember(paths[0])
            self.add_paths(paths)

    def choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, f"Add a Folder to {self.letter}:", self._start_folder())
        if path:
            self._remember(path)
            self.add_paths([path])

    def choose_contents(self):
        path = QFileDialog.getExistingDirectory(self, f"Add What Is Inside a Folder to {self.letter}:", self._start_folder())
        if path:
            self._remember(path)
            self.add_contents(path)

    def choose_zip(self):
        path, _ = QFileDialog.getOpenFileName(self, f"Unpack a Zip File to {self.letter}:", self._start_folder(),
                                              "Zip files (*.zip);;All files (*)")
        if path:
            self._remember(path)
            self.add_contents(path)

    def _read(self, fn, done):
        def failed(error):
            self.say("Cancelled. Nothing was added." if isinstance(error, Cancelled) else
                     "Nothing was added. " + sentences([readable_error(error)]))

        self.say("")
        return self.main.run("Reading the files", fn, done, failed=failed, over=self.dialog)

    def add_paths(self, paths, into=None):
        """Add files and folders under their own names."""
        letter, into = self.letter, into or self.path

        def done(found):
            self._merge(letter, into, [item for item, _ in found], sum(n for _, n in found))

        self._read(lambda task: [read_local(p, task.check) for p in paths], done)

    def add_contents(self, path):
        """Add what is inside a folder or zip."""
        letter, into = self.letter, self.path

        def work(task):
            return read_local(path, task.check) if os.path.isdir(path) else read_zip(path, task.check)

        def done(found):
            root, left_out = found
            selection = self.selections[letter]
            if into == "/" and not selection.root.children:
                selection.replace(root, path, left_out)
                self._after_adding(letter, [], left_out)
            else:
                self._merge(letter, into, root.children, left_out)

        self._read(work, done)

    def _merge(self, letter, into, items, left_out):
        selection = self.selections[letter]
        dest = selection.folder(into) or selection.root
        clashes = selection.clashes(dest, items)
        if clashes:
            some = ", ".join(clashes[:3]) + (f" and {len(clashes) - 3:,} more" if len(clashes) > 3 else "")
            if not self.main.ask("Replace items in your list?", f"Already chosen for {letter}: {some}. Your files on this computer "
                                 "are not changed.", "Replace"):
                return
        selection.add(dest, items)
        self._after_adding(letter, [i.name for i in items], left_out)

    def _after_adding(self, letter, select, left_out):
        self._changed(letter, select)
        if left_out:
            self.say(f"Left out {left_out:,} links or special files, which an Xbox drive cannot store.")

    def load_kit(self, path):
        if any(s.root.children for s in self.selections.values()) and not self.main.ask(
                "Replace the files you chose?", "The kit folder replaces the list for every partition.", "Replace"):
            return

        def work(task):
            kit = builder.read_kit(path)
            return {c: (folder, *read_local(folder, task.check)) for c, folder in kit.items()}, builder.kit_leftovers(path)

        def done(result):
            found, others = result
            notes = []
            for letter, selection in self.selections.items():
                selection.clear()
                if letter in found:
                    folder, root, left_out = found[letter]
                    selection.replace(root, folder, left_out)
                    if left_out:
                        notes.append(f"{left_out:,} links or special files for {letter}: are left out.")
            unused = [c for c in found if c not in self.parts]
            if unused:
                notes.append(f"Not used, because the layout has no such partition: {', '.join(unused)}.")
            if others:
                notes.append(f"Not used, because only folders named C, E, F and G count: {', '.join(others[:4])}"
                             + (f" and {len(others) - 4:,} more." if len(others) > 4 else "."))
            for letter in self.parts:
                self._measure(letter)
            self.go("/")
            self.say(" ".join(notes))

        self._read(work, done)

    def used(self):
        return {c: self.selections[c] for c in self.parts if self.selections[c].root.children}


# --------------------------------------------------------------------------- the window

def choice(title, text):
    """A radio button with an explanation below it."""
    button, note = QRadioButton(title), note_label(text)
    font = button.font()
    font.setWeight(font.Weight.DemiBold)
    button.setFont(font)
    button.setAccessibleDescription(text)
    note.setContentsMargins(26, 0, 0, 0)
    return button, note


def page(*rows):
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(10)
    for row in rows:
        if isinstance(row, int):
            layout.addSpacing(row)
        elif isinstance(row, QWidget):
            layout.addWidget(row)
        else:
            layout.addLayout(row)
    layout.addStretch(1)
    return widget


def scrolled(widget):
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    area.setWidget(widget)
    return area


class CheckList(QScrollArea):
    """Findings as rows of a word and a sentence, the serious ones first."""

    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.setMinimumHeight(90)
        self.checks, self.words = [], WORDS

    def set_checks(self, checks, words=WORDS):
        order = list(WORDS)
        self.words = words
        self.checks = sorted(checks, key=lambda c: order.index(c.level))
        body = QWidget()
        grid = QGridLayout(body)
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        for row, check in enumerate(self.checks):
            word = Muted(words[check.level])
            if check.level != "ok":
                weight = "600" if check.level == "stop" else "400"
                word.setStyleSheet(f"color: {warn_color(QApplication.palette()).name()}; font-weight: {weight}")
            text = paragraph(sentences([check.text]))
            text.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(word, row, 0, Qt.AlignTop)
            grid.addWidget(text, row, 1)
        grid.setRowStretch(len(self.checks), 1)
        self.setWidget(body)


class BuildDialog(QDialog):
    TITLES = ("Where should the Xbox drive be built?", "How is the console modified?", "How should the space be divided?",
              "Which files go on it?", "Check everything before writing", "")
    TARGET, MODE, LAYOUT, FILES, CONFIRM, RESULT = range(6)

    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.setWindowTitle("Build Xbox Drive")
        self.resize(900, 600)
        self.setMinimumSize(720, 520)
        self.picked = None     # (Source, size, why it cannot be used)
        self.plan = None       # builder.BuildPlan
        self.temp = ""         # edited files, gathered for the engine
        self.explore = None    # Source to open once this window has closed
        self.built = None      # Source of a finished build
        self.suggested = None  # what the layout suggestion was made for
        self.finished_build = False

        self.step = Muted()
        self.title = heading(self.TITLES[0])
        self.stack = QStackedWidget()
        self.problem = note_label()
        self.cancel = QPushButton("Cancel")
        self.back = QPushButton("Back")
        self.next = QPushButton("Next")
        self.cancel.clicked.connect(self.reject)
        self.back.clicked.connect(self.go_back)
        self.next.clicked.connect(self.go_next)
        self.files = FilesPage(self)
        for widget in (scrolled(self._target_page()), scrolled(self._mode_page()), scrolled(self._layout_page()), self.files,
                       self._confirm_page(), self._result_page()):
            self.stack.addWidget(widget)
        row = QHBoxLayout()
        row.addWidget(self.cancel)
        row.addStretch(1)
        row.addWidget(self.back)
        row.addWidget(self.next)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(10)
        head = QVBoxLayout()
        head.setSpacing(2)
        head.addWidget(self.step)
        head.addWidget(self.title)
        layout.addLayout(head)
        layout.addWidget(self.stack, 1)
        layout.addWidget(self.problem)
        layout.addLayout(row)
        for button in self.findChildren(QPushButton):  # Enter only ever means Next
            button.setAutoDefault(False)
        self.next.setDefault(True)
        self.files.on_change = self.sync
        self._use_open_disk()
        self.show_step(self.TARGET)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.ApplicationPaletteChange, QEvent.ThemeChange) and hasattr(self, "back"):
            self.files.tint()
            for checks in (self.checks, self.result_checks):
                checks.set_checks(checks.checks, checks.words)

    # ---- pages

    def _target_page(self):
        self.existing, existing_note = choice(
            "A drive or image I already have", "Everything on it is erased at the end, after you confirm. Up to then it is not touched.")
        self.new, new_note = choice(
            "A new disk image", "A file on this computer that stands in for a drive. A safe way to try this first: no drive is "
            "touched, and you can look through the result.")
        self.kinds = QButtonGroup(self)
        self.kinds.addButton(self.existing)
        self.kinds.addButton(self.new)
        self.kinds.buttonToggled.connect(lambda *_: self.sync())
        self.picked_text = paragraph("Nothing chosen yet.")
        self.drive_button, self.image_button = QPushButton("Choose drive..."), QPushButton("Choose image...")
        self.drive_button.clicked.connect(self.choose_drive)
        self.image_button.clicked.connect(self.choose_image)
        picked = QHBoxLayout()
        picked.setContentsMargins(26, 0, 0, 0)
        picked.addWidget(self.picked_text, 1)
        picked.addWidget(self.drive_button)
        picked.addWidget(self.image_button)

        self.file = PathRow(free_image_name(self.main._local_folder()), "save", "New Disk Image", IMAGES)
        self.size = QComboBox()
        self.size.setAccessibleName("Size")
        for size, label in CreateImageDialog.PRESETS:
            self.size.addItem(label, size)
        self.size.addItem("Custom", None)
        self.custom = QDoubleSpinBox()
        self.custom.setRange(8, 16000)
        self.custom.setDecimals(0)
        self.custom.setSuffix(" GB")
        self.custom.setValue(60)
        self.custom.hide()
        sizes = QHBoxLayout()
        sizes.addWidget(self.size)
        sizes.addWidget(self.custom)
        sizes.addStretch(1)
        grid = QGridLayout()
        grid.setContentsMargins(26, 0, 0, 0)
        grid.setColumnStretch(1, 1)
        grid.addWidget(QLabel("Save as"), 0, 0)
        grid.addWidget(self.file, 0, 1)
        grid.addWidget(QLabel("Size"), 1, 0)
        grid.addLayout(sizes, 1, 1)
        self.file.edit.textEdited.connect(lambda _text: self.new.setChecked(True))
        self.file.edit.textChanged.connect(self.sync)
        self.size.activated.connect(lambda _index: self.new.setChecked(True))
        self.size.currentIndexChanged.connect(self.sync)
        self.custom.valueChanged.connect(self.sync)
        return page(paragraph("This prepares a hard drive for a modified original Xbox. You can go back at any step, and nothing is "
                              "written until you type a confirmation at the end."),
                    8, self.existing, existing_note, picked, 12, self.new, new_note, grid)

    def _mode_page(self):
        self.modchip, chip_note = choice(
            "With a modchip or a modified BIOS", MODCHIP + " It usually accepts any drive, locked or not.")
        self.softmod, soft_note = choice(
            "With a softmod", SOFTMOD + " Such a console only accepts a drive that is locked with that console's own key, so you also need the "
            "console's EEPROM backup.")
        self.modes = QButtonGroup(self)
        self.modes.addButton(self.modchip)
        self.modes.addButton(self.softmod)
        self.modes.buttonToggled.connect(lambda *_: self.sync())
        return page(paragraph("A console with no modification at all cannot use a drive made here."), 8,
                    self.modchip, chip_note, 12, self.softmod, soft_note, 12,
                    note_label("Not sure? If nobody has opened the console to add a chip or rewrite one, it is most likely a softmod."))

    def _layout_page(self):
        self.layout_text = paragraph()
        self.options = LayoutOptions(F_START)
        self.options.on_change = self.sync
        return page(self.layout_text, 4, self.options)

    def _confirm_page(self):
        self.summary = QVBoxLayout()
        self.checks = CheckList()
        self.checks.setAccessibleName("Findings")
        self.confirm_box = QVBoxLayout()
        self.confirm = None
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addLayout(self.summary)
        layout.addWidget(self.checks, 1)
        layout.addWidget(note_label(NO_PROMISE))
        layout.addLayout(self.confirm_box)
        return widget

    def _result_page(self):
        self.result_text = paragraph()
        self.result_checks = CheckList()
        self.result_checks.setAccessibleName("Results")
        self.explore_button = QPushButton("Explore the drive")
        self.explore_button.clicked.connect(self.open_result)
        self.lock_button = QPushButton("Lock this drive...")
        self.lock_button.clicked.connect(self.lock_result)
        self.lock_note = note_label()
        row = QHBoxLayout()
        row.addWidget(self.explore_button)
        row.addWidget(self.lock_button)
        row.addStretch(1)
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self.result_text)
        layout.addWidget(self.result_checks, 1)
        layout.addWidget(self.lock_note)
        layout.addLayout(row)
        self.filler = QWidget()
        layout.addWidget(self.filler, 1)  # keeps the text of a failed build at the top
        return widget

    # ---- the choices

    def _use_open_disk(self):
        source, disk = self.main.source, self.main.disk
        if source and disk:
            lone = any(p.letter == "FATX" for p in disk.partitions)
            self._pick(Source(source.path, source.is_device, source.model), disk.io.size,
                       "This is a single partition, not a whole disk. Choose another one." if lone else "")

    def _pick(self, source, size, problem=""):
        if not problem and size < F_START:
            problem = f"This is too small. An Xbox drive needs at least {human_size(F_START)}."
        self.picked = (source, size, problem)
        self.picked_text.setText(f"{source.name}\n{source.description}, {human_size(size)}")
        self.picked_text.setToolTip(source.path)
        self.existing.setChecked(True)
        self.sync()

    def choose_drive(self):
        def load(show):
            self.main.run("Looking for drives", lambda _task: devices.list_devices(), show, over=dialog,
                          failed=lambda error: show([], error))

        dialog = DeviceDialog(load, self)
        dialog.setWindowTitle("Choose Drive")
        dialog.write.hide()
        dialog.open_button.setText("Choose drive")
        accepted = self.main.run_dialog(dialog)
        device = dialog.chosen()
        if accepted and device:
            self._pick(Source(device.path, True, (device.model or "").strip()), device.size,
                       "This drive contains PC data, so Greenbox does not write to it. Choose another drive." if device.foreign else "")

    def choose_image(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose Disk Image", self.main._local_folder(), IMAGES)
        if path:
            self.pick_image(path)

    def pick_image(self, path):
        if os.path.isfile(path):
            self._pick(Source(path), os.path.getsize(path))

    @property
    def is_new(self):
        return self.new.isChecked()

    def target(self):
        """(Source, size, problem) of what is to be built."""
        if self.is_new:
            gb = self.size.currentData() or self.custom.value()
            return Source(self.file.path()), max(int(gb * 10**9), F_START) // SECTOR * SECTOR, self.file.problem()
        if not self.existing.isChecked():
            return None, 0, "Choose one of the two."
        if not self.picked:
            return None, 0, "Choose a drive or an image."
        source, size, problem = self.picked
        if self.main.mounted and self._is_open(source):
            problem = "This disk is mounted as a folder. Cancel, unmount it, and start again."
        return source, size, problem

    def _is_open(self, source):
        return bool(self.main.source and self.main.disk
                    and os.path.realpath(self.main.source.path) == os.path.realpath(source.path))

    @property
    def mode(self):
        return "modchip" if self.modchip.isChecked() else "softmod" if self.softmod.isChecked() else ""

    # ---- moving between steps

    @property
    def at(self):
        return self.stack.currentIndex()

    def show_step(self, step):
        self.stack.setCurrentIndex(step)
        self.step.setText(f"Step {step + 1} of {len(self.TITLES)}")
        if self.TITLES[step]:
            self.title.setText(self.TITLES[step])
        self.sync()

    def sync(self, *_):
        if self.stack.count() <= self.RESULT:
            return  # still being built
        step, problem = self.at, ""
        self.custom.setVisible(self.size.currentData() is None)
        if step == self.TARGET:
            problem = self.target()[2]
        elif step == self.MODE:
            problem = "" if self.mode else "Choose one of the two."
        elif step == self.LAYOUT:
            problem = "" if self.options.plan else "Choose a layout that fits this size."
        elif step == self.CONFIRM:
            problem = "" if self.plan and self.plan.can_build else "Go back and fix what is marked Must fix. Nothing has been written."
        blocked = bool(problem) or (step == self.FILES and bool(self.files.find_problem()[0]))
        if step == self.CONFIRM and not blocked:
            blocked = not self.confirm or self.confirm.edit.text() != self.confirm.name
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        self.next.setEnabled(not blocked)
        self.next.setText("Next" if step < self.CONFIRM else "Close" if step == self.RESULT else
                          "Create and build" if self.is_new else "Erase and build")
        self.back.setVisible(not self.finished_build)
        self.back.setEnabled(step > self.TARGET)
        self.cancel.setVisible(step != self.RESULT)

    def go_back(self):
        if not self.main.task and self.at > self.TARGET:
            self.show_step(self.FILES if self.at == self.RESULT else self.at - 1)

    def go_next(self):
        if self.main.task or not self.next.isEnabled():
            return
        step = self.at
        if step == self.RESULT:
            self.accept()
        elif step == self.CONFIRM:
            self.build()
        elif step == self.FILES:
            self.check_files()
        else:
            if step == self.MODE:
                self._suggest_layout()
            elif step == self.LAYOUT:
                self.files.set_layout(self.options.plan)
            self.show_step(step + 1)

    def _suggest_layout(self):
        _source, size, _problem = self.target()
        if self.suggested != size:
            self.suggested = size
            self.options.set_total(size)
            self.options.set_preset(builder.default_preset(size))
        self.layout_text.setText("C holds the dashboard and E holds saved games. F and G are extra space for games and apps. Not sure? "
                                 "Keep the suggested layout, which asks the least of the console.")

    # ---- checking

    def _drop_temp(self):
        if self.temp:
            # Only links and copies made by gather(). A large tree takes a moment to delete.
            threading.Thread(target=shutil.rmtree, args=(self.temp,), kwargs={"ignore_errors": True}).start()
            self.temp = ""

    def check_files(self):
        """Read-only for the drive: let the engine judge the files, then show the summary."""
        _source, size, _problem = self.target()
        chosen, layout, mode = self.files.used(), self.options.plan, self.mode
        folders = self.files.folders.isChecked()
        sizes = {p.letter: p.size for p in layout.partitions}
        extra = {"cluster_sizes": {p.letter: p.cluster_size for p in layout.partitions if p.letter in "FG"}}
        if layout.preset == "table-custom":
            extra.update(f_size=sizes.get("F", 0), g_size=sizes.get("G", 0))
        self._drop_temp()

        def work(task):
            temp, sources = "", {}
            try:
                for letter, selection in chosen.items():
                    if selection.origin:
                        sources[letter] = selection.origin
                        continue
                    if not temp:
                        cache = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "greenbox")
                        os.makedirs(cache, exist_ok=True)
                        temp = tempfile.mkdtemp(prefix="build-", dir=cache)
                    sources[letter] = os.path.join(temp, letter)
                    gather(selection, sources[letter], task)
                task.check()
                plan = builder.make_plan(size, layout.preset, sources, mode, folders, cancel=task.cancelled, **extra)
            except BaseException:
                if temp:
                    shutil.rmtree(temp, ignore_errors=True)
                raise
            return temp, plan

        def done(result):
            self.temp, self.plan = result
            self._fill_summary()
            self.show_step(self.CONFIRM)
            if self.confirm:
                self.confirm.edit.setFocus()

        def failed(error):
            self.files.say("Stopped. Nothing was written." if isinstance(error, Cancelled) else
                           "The files could not be checked. " + sentences([readable_error(error)]))

        self.main.run("Checking your files", work, done, failed=failed, over=self)

    def _shown(self, text):
        """Engine text without the temporary folder's name."""
        for letter in LETTERS if self.temp else "":
            text = text.replace(os.path.join(self.temp, letter), f"your files for {letter}")
        return text

    def _fill_summary(self):
        source, size, _problem = self.target()
        clear_layout(self.summary)
        clear_layout(self.confirm_box)
        self.confirm = None
        plan = self.plan
        parts = ", ".join(f"{p.letter} {human_size(p.size)}" for p in sorted(plan.partitions, key=lambda p: p.letter)
                          if p.letter in LETTERS)
        files = f"{plan.files:,} file{'' if plan.files == 1 else 's'}, {human_size(plan.bytes)}" if plan.files else "None"
        if plan.folders:
            files += f", and {len(plan.folders)} empty folders"
        self.summary.addLayout(facts_form((
            ("Drive", f"{source.path} ({'new image' if self.is_new else source.description}, {human_size(size)})"),
            ("Console", "Modchip or modified BIOS" if plan.mode == "modchip" else "Softmod"),
            ("Partitions", parts), ("Files", files))))
        self.checks.set_checks([builder.Check(c.level, self._shown(c.text)) for c in plan.checks])
        if plan.can_build:
            warning = paragraph("This creates the image. No drive is changed." if self.is_new else
                                f"Everything on {source.name} will be erased, on every partition. This cannot be undone.")
            self.confirm = ConfirmErase(source.name, self.next)
            self.confirm.edit.textChanged.connect(self.sync)
            self.confirm_box.addWidget(warning)
            self.confirm_box.addWidget(self.confirm)

    # ---- building

    def build(self):
        """The only step that writes."""
        source, size, problem = self.target()
        if problem or not (self.plan and self.plan.can_build and self.confirm
                           and self.confirm.edit.text() == self.confirm.name == source.name):
            self.sync()
            return
        plan, new, main = self.plan, self.is_new, self.main
        goal = Source(source.path, source.is_device, source.model, True)
        opened = main.disk if not new and self._is_open(source) else None
        began = threading.Event()

        def work(task):
            if opened:
                opened.close()  # its lock must go before the same disk is opened for writing
            if new:
                diskmod.create_image(goal.path, size)
            try:
                with main._open_disk(goal) as disk:
                    began.set()
                    return builder.build(disk, plan, task.progress, task.cancelled)
            except BaseException:
                if new:
                    os.unlink(goal.path)
                raise

        def finish(show, value):
            if opened:
                main._forget_disk()
            show(value)

        def done(report):
            self.finished_build = True
            self.built = Source(source.path, source.is_device, source.model)
            self._drop_temp()
            self._show_report(report)

        def failed(error):
            self._show_failure(error, new, began.is_set())

        if opened:
            main.disk = None
        self.title.setText(f"Building {source.name}")
        self.step.setText(f"Step {self.RESULT + 1} of {len(self.TITLES)}")
        if not main.run(f"Building {source.name}", work, lambda r: finish(done, r), writes=True,
                        failed=lambda e: finish(failed, e), over=self,
                        note="The unfinished image is deleted if you cancel." if new else
                        "Do not unplug the drive. You can cancel, but the old files are lost once erasing starts, and the drive "
                        "must be built again."):
            if opened:
                main.disk = opened
            self.show_step(self.CONFIRM)

    def _show_failure(self, error, new, began):
        stopped = isinstance(error, Cancelled)
        self.title.setText("Stopped" if stopped else "The drive was not built")
        text = "" if stopped else sentences([self._shown(readable_error(error))]) + " "
        if new:
            text += "The unfinished image was deleted. Nothing else was changed." if began else "Nothing was written."
        elif not began:
            text += "Nothing was written to the drive."
        else:
            text += (("" if not stopped else sentences([str(error)]) + " ")
                     + "If erasing had started, the old files are gone and the drive is not complete. Build it again before using it.")
        self.result_text.setText(text)
        for widget in (self.result_checks, self.explore_button, self.lock_button, self.lock_note):
            widget.hide()
        self.filler.show()
        self.show_step(self.RESULT)

    def _show_report(self, report):
        self.title.setText("The drive is ready to try" if report.ok else "Finished, but with problems")
        good = f"{report.files:,} file{'' if report.files == 1 else 's'} ({human_size(report.bytes)}) copied and compared with " \
               "the originals."
        self.result_text.setText(good + (" " if report.ok else " Read the problems below before using it. ") + NO_PROMISE)
        findings = [builder.Check("stop", self._shown(text)) for text in report.problems]
        findings += [builder.Check("warn", f"left out (link or special file): {self._shown(str(x))}") for x in report.skipped]
        self.result_checks.set_checks(findings + list(report.checks), {**WORDS, "stop": "Problem"})
        softmod, device = self.plan.mode == "softmod", self.built.is_device
        self.lock_note.setText(
            ("Look through the drive first, then lock it with the console's key. An original BIOS does not accept an unlocked drive."
             if softmod else "Most modified BIOSes do not need a locked drive.") if device else
            "This is an image file, so there is nothing to lock."
            + " When you are happy with it, build again and choose the real drive"
            + (", then lock that drive with the console's key." if softmod else "."))
        for widget in (self.result_checks, self.explore_button, self.lock_note):
            widget.show()
        self.lock_button.setVisible(device)
        self.filler.hide()
        self.show_step(self.RESULT)

    def open_result(self):
        self.explore = self.built
        self.accept()

    def lock_result(self):
        blocked = self.main.tool_block("security")
        if blocked:
            self.lock_note.setText(blocked)
        else:
            self.main.run_dialog(gui_tools.SecurityDialog(self.main))

    # ---- closing

    def reject(self):  # Escape, the close button and Cancel all land here
        if self.main.task:
            return
        if not self.finished_build and self.files.used() and not self.main.ask(
                "Stop building this drive?", "Your list of files is forgotten. The files themselves stay where they are.", "Stop"):
            return
        super().reject()

    def done(self, result):
        self._drop_temp()
        super().done(result)


def free_image_name(folder):
    """A free name for a new image in folder."""
    for number in range(1, 1000):
        path = os.path.join(folder, "xbox-build.img" if number == 1 else f"xbox-build-{number}.img")
        if not os.path.lexists(path):
            break
    return path


def clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        if item.widget():
            item.widget().hide()
            item.widget().deleteLater()
        elif item.layout():
            clear_layout(item.layout())


def build_drive(main):
    """Tools > Build Xbox Drive..."""
    if main.task:
        return
    dialog = BuildDialog(main)
    main.run_dialog(dialog)
    if dialog.explore:
        main.open_source(dialog.explore)
