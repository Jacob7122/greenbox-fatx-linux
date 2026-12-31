"""GUI tests: offscreen, on temporary image files only."""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
_config = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _config.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from PySide6.QtCore import QEvent, QMimeData, QPointF, Qt, QUrl
    from PySide6.QtGui import QDropEvent
    from PySide6.QtWidgets import QApplication
except ImportError:
    raise unittest.SkipTest("PySide6 is not installed")

from greenbox import eeprom, gui, gui_tools
from greenbox.atasec import AttemptFailed, LockFailed, NotSent, Security, save_recovery
from greenbox.devices import Device
from greenbox.disk import create_image
from greenbox.fatx import FatxError

app = QApplication.instance() or QApplication([])
SIZE = 12 * 10**9


class Window(gui.MainWindow):
    """Answers questions and records errors instead of opening message boxes."""

    def __init__(self):
        self.errors, self.questions, self.answer = [], [], True
        super().__init__()

    def show_error(self, title, text):
        self.errors.append((title, text))

    def ask(self, title, text, action, danger=False):
        self.questions.append(title)
        return self.answer


class GuiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.image = str(self.dir / "xbox.img")
        create_image(self.image, SIZE)
        self.win = Window()
        self.win.show()
        self.addCleanup(self.shut)

    def shut(self):
        self.idle()
        self.win.close()
        self.idle()
        self.assertFalse(self.win.isVisible())
        self.win.deleteLater()

    def idle(self, limit=20):
        end, calm = time.monotonic() + limit, 0
        while calm < 3:
            app.processEvents()
            calm = 0 if self.win.task else calm + 1
            self.assertLess(time.monotonic(), end, "the window stayed busy")
            time.sleep(0.002)

    def open(self, writable=True):
        self.win.open_source(gui.Source(self.image))
        self.idle()
        if writable:
            self.win.write_switch.click()
            self.idle()
        self.assertEqual(self.win.errors, [])

    def names(self):
        s = self.win.sorter
        return [s.index(r, 0).data() for r in range(s.rowCount())]

    def put(self, *paths):
        self.win.copy_in([str(p) for p in paths])
        self.idle()

    def sample(self):
        tree = self.dir / "UDATA"
        (tree / "4d530004").mkdir(parents=True)
        (tree / "4d530004" / "save.dat").write_bytes(b"halo" * 9000)
        (self.dir / "a.xbe").write_bytes(b"x" * 70000)
        (self.dir / "b.txt").write_bytes(b"hello")
        return tree, self.dir / "a.xbe", self.dir / "b.txt"

    def test_opens_read_only(self):
        self.open(writable=False)
        self.assertFalse(self.win.disk.io.writable)
        self.assertEqual(self.win.here.letter, "E")
        for name in ("in", "newfolder", "delete", "rename", "format", "format_disk"):
            self.assertFalse(self.win.actions_by_name[name].isEnabled(), name)
        self.put(self.sample()[2])
        self.assertEqual(self.names(), [])

    def test_copy_in_navigate_and_out(self):
        self.open()
        self.put(*self.sample())
        self.assertEqual(self.win.errors, [])
        self.assertEqual(self.names(), ["UDATA", "a.xbe", "b.txt"])
        self.win.view.sortByColumn(0, Qt.DescendingOrder)
        self.assertEqual(self.names(), ["UDATA", "b.txt", "a.xbe"])
        self.win.view.sortByColumn(1, Qt.AscendingOrder)
        self.assertEqual(self.names(), ["UDATA", "b.txt", "a.xbe"])
        self.win.go(gui.Location("E", "/UDATA/4d530004"))
        self.idle()
        self.assertEqual(self.names(), ["save.dat"])
        self.win.go_up()
        self.idle()
        self.assertEqual(self.win.here.path, "/UDATA")
        self.assertEqual([e.name for e in self.win.selected()], ["4d530004"])
        self.win.go_back()
        self.idle()
        self.win.go_back()
        self.idle()
        self.assertEqual(self.win.here.path, "/")
        self.win.go_forward()
        self.idle()
        self.assertEqual(self.win.here.path, "/UDATA/4d530004")
        self.win.go(gui.Location("E", "/"))
        self.idle()
        out = self.dir / "out"
        out.mkdir()
        self.win.copy_out(self.win.model.entries, str(out))
        self.idle()
        self.assertEqual((out / "UDATA/4d530004/save.dat").read_bytes(), b"halo" * 9000)
        self.assertEqual((out / "b.txt").read_bytes(), b"hello")
        self.assertEqual(self.win.errors, [])

    def test_conflicts_and_bad_names(self):
        self.open()
        _tree, _xbe, text = self.sample()
        self.put(text)
        text.write_bytes(b"second")
        self.win.answer = False
        self.put(text)
        volume = self.win.disk.volume("E")
        self.assertEqual(volume.read("/b.txt"), b"hello")
        self.win.answer = True
        self.put(text)
        self.assertEqual(volume.read("/b.txt"), b"second")
        bad = self.dir / ("n" * 43)
        bad.write_bytes(b"")
        self.put(bad)
        self.assertEqual(len(self.win.errors), 1)
        self.assertIn("42 characters", self.win.errors[0][1])

    def test_rename_new_folder_delete_attributes(self):
        self.open()
        self.put(self.sample()[2])
        self.win.model.setData(self.win.model.index(0, 0), "c.txt")
        self.idle()
        self.assertEqual(self.names(), ["c.txt"])
        with mock.patch.object(self.win, "run_dialog", return_value=True), \
                mock.patch.object(gui.NameDialog, "name", return_value="Games"):
            self.win.new_folder()
            self.idle()
        self.assertEqual(self.names(), ["Games", "c.txt"])
        self.win._select(["c.txt"])
        with mock.patch.object(self.win, "run_dialog", return_value=True), \
                mock.patch.object(gui.PropertiesDialog, "attributes", return_value=gui.HIDDEN):
            self.win.show_properties()
            self.idle()
        self.assertEqual(self.win.disk.volume("E").stat("/c.txt").attr, gui.HIDDEN)
        self.win._select(["Games", "c.txt"])
        self.win.answer = False
        self.win.delete_selected()
        self.idle()
        self.assertEqual(len(self.names()), 2)
        self.win.answer = True
        self.win.delete_selected()
        self.idle()
        self.assertEqual(self.names(), [])
        self.assertEqual(self.win.errors, [])

    def test_drop_and_drag(self):
        self.open()
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(self.sample()[0]))])
        event = QDropEvent(QPointF(50, 200), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        self.win.view.dropEvent(event)
        self.idle()
        self.assertEqual(self.names(), ["UDATA"])
        self.win._select(["UDATA"])
        with mock.patch.object(self.win, "_start_drag") as start:
            self.win.drag_out()
            self.idle()
            self.win.drag_out()  # the button was released: the prepared copy is reused
            self.idle()
            paths = start.call_args[0][0]
        self.assertEqual((Path(paths[0]) / "4d530004/save.dat").stat().st_size, 36000)

    def test_format_dialogs_need_the_name(self):
        self.open()
        rows = self.win._rows()
        for dialog in (gui_tools.FormatDiskDialog("xbox.img", "Disk image", SIZE), gui_tools.FormatPartitionDialog("xbox.img", rows, "F")):
            self.assertFalse(dialog.go.isEnabled())
            dialog.confirm.edit.setText("xbox")
            self.assertFalse(dialog.go.isEnabled())
            dialog.confirm.edit.setText("xbox.img")
            self.assertTrue(dialog.go.isEnabled())

    def accept(self, **changes):
        """Every dialog is accepted, after changes[ClassName](dialog)."""
        self.dialogs = []

        def run(dialog):
            name = type(dialog).__name__
            self.dialogs.append(dialog)
            result = changes[name](dialog) if name in changes else None
            return result is not False
        patch = mock.patch.object(self.win, "run_dialog", side_effect=run)
        patch.start()
        self.addCleanup(patch.stop)

    def test_format_disk_matches_preview(self):
        self.open()
        for preset in ("table-split", "table-custom", "table-f-max", "f-only-no-table", "stock"):
            with mock.patch.object(self.win, "run_dialog", side_effect=lambda d: d.options.set_preset(preset) or
                                   (preset != "table-custom" or d.options.sizes["F"].setValue(2.5)) is not False) as run:
                self.win.format_disk()
                self.idle()
                rows = run.call_args_list[0][0][0].options.rows()
            self.assertEqual(self.win.errors, [])
            made = {(p.letter, p.offset, p.size) for p in self.win.disk.partitions if p.formatted}
            self.assertEqual(made, {(r[0], r[2], r[3]) for r in rows})
            self.assertEqual([i.letter for i in self.win.infos if i.formatted], [p.letter for p in self.win.disk.partitions
                                                                                 if p.formatted])

    def test_custom_sizes_always_fit(self):
        options = gui_tools.LayoutOptions(120 * 10**9)
        options.set_preset("table-custom")
        for letter, value in (("F", 100), ("G", 60), ("F", 0), ("G", 104), ("F", 1e9)):
            options.sizes[letter].setValue(value)
            self.assertIsNotNone(options.plan, options.note.text())
        options.set_total(8 * 10**9)
        self.assertEqual(options.preset.currentData(), "stock")
        options.set_total(20 * 10**9)
        self.assertIn("F", [r[0] for r in options.rows()])

    def test_format_partition(self):
        self.open()
        self.put(self.sample()[2])
        with mock.patch.object(self.win, "run_dialog", return_value=True):
            self.win.format_partition()
            self.idle()
        self.assertEqual(self.names(), [])
        self.assertEqual(self.win.errors, [])

    def test_close_blocked_while_writing_and_cancel(self):
        self.open()
        release = threading.Event()

        def work(task):
            while not task.cancelled():
                time.sleep(0.005)
            release.wait(5)
            task.check()

        self.win.run("Copying", work, writes=True)
        self.win.close()
        self.assertTrue(self.win.isVisible())
        self.assertFalse(self.win.task.cancelled())
        dialog = self.win.findChild(gui.ProgressDialog)
        dialog.close()
        self.assertTrue(self.win.task.cancelled())
        release.set()
        self.idle()
        self.assertEqual(self.win.errors, [])

    def test_failed_write_mode_stays_read_only(self):
        self.open(writable=False)
        real = gui.MainWindow._open_io

        def refuse(source):
            if source.writable:
                raise FatxError("not today")
            return real(source)

        with mock.patch.object(gui.MainWindow, "_open_io", staticmethod(refuse)):
            self.win.write_switch.click()
            self.idle()
        self.assertFalse(self.win.writable)
        self.assertFalse(self.win.write_switch.isChecked())
        self.assertIn("not today", self.win.errors[0][1])
        self.assertIsNotNone(self.win.disk)

    def test_bad_image_and_device_path(self):
        junk = self.dir / "junk.img"
        junk.write_bytes(b"")
        self.win.open_source(gui.Source(str(junk)))
        self.idle()
        self.win.open_source(gui.Source("/dev"))
        self.idle()
        self.assertIn("Open Drive", self.win.errors[-1][1])
        self.assertIsNone(self.win.source)

    def test_device_picker_blocks_busy_drives(self):
        found = [Device("/dev/fake0", "System", 10**12, False, "nvme", True, True),
                 Device("/dev/fake1", "Busy", 10**12, False, "sata", True, False),
                 Device("/dev/fake2", "Xbox", 8 * 10**9, True, "usb", False, False)]
        dialog = gui.DeviceDialog(lambda show: show(found))
        dialog.refresh()
        self.assertEqual(dialog.chosen().path, "/dev/fake2")
        self.assertFalse(dialog.write.isChecked())
        for row in (1, 2):
            item = dialog.list.item(row)
            self.assertFalse(item.flags() & Qt.ItemIsEnabled)
            self.assertIn("Unavailable", item.text())

    def test_mount_blocks_format_and_is_released_on_close(self):
        self.open()
        live = mock.Mock(active=True, mountpoint="/mnt/x")
        live.unmount.side_effect = lambda: setattr(live, "active", False)
        with mock.patch("greenbox.fusefs.mount", return_value=live) as mount:
            self.win.mount_at("/mnt/x")
            self.idle()
        self.assertFalse(mount.call_args.kwargs["read_only"])
        self.assertFalse(self.win.actions_by_name["format"].isEnabled())
        self.win.close()
        self.idle()
        live.unmount.assert_called_once()
        self.assertFalse(self.win.isVisible())

    # ---- moving

    def test_cut_and_paste_and_drop(self):
        self.open()
        tree, xbe, text = self.sample()
        self.put(tree, xbe, text)
        volume = self.win.disk.volume("E")
        self.win._select(["a.xbe", "b.txt"])
        self.win.cut_selected()
        self.win.go(gui.Location("E", "/UDATA"))
        self.idle()
        self.win.paste()
        self.idle()
        self.assertEqual(self.names(), ["4d530004", "a.xbe", "b.txt"])
        self.assertEqual(volume.read("/UDATA/b.txt"), b"hello")
        self.assertFalse(volume.exists("/b.txt"))
        # onto a folder in the list, then onto a breadcrumb
        self.win._select(["b.txt"])
        self.win.dragged = ("E", self.win.selected())
        mime = QMimeData()
        mime.setData(gui.INTERNAL, b"drag")
        index = self.win.sorter.index(0, 0)
        point = QPointF(self.win.view.visualRect(index).center())
        with mock.patch.object(QDropEvent, "source", return_value=self.win.view):
            self.win.view.dropEvent(QDropEvent(point, Qt.MoveAction, mime, Qt.LeftButton, Qt.NoModifier))
        self.idle()
        self.assertEqual(volume.read("/UDATA/4d530004/b.txt"), b"hello")
        self.win._select(["a.xbe"])
        self.win.dragged = ("E", self.win.selected())
        button = next(b for b in self.win.crumbs.items if b.property("target") == "/")
        self.win.crumbs.dropEvent(QDropEvent(QPointF(button.geometry().center()), Qt.MoveAction, mime, Qt.LeftButton, Qt.NoModifier))
        self.idle()
        self.assertTrue(volume.exists("/a.xbe"))
        self.assertEqual(self.win.errors, [])
        # a folder cannot go into itself, and a name in use is refused
        entry = volume.stat("/UDATA")
        self.win.move_to([entry], "E", gui.Location("E", "/UDATA/4d530004"))
        self.idle()
        self.assertEqual(len(self.win.errors), 1)
        self.assertTrue(volume.exists("/UDATA/4d530004/b.txt"))
        self.assertEqual(volume.check(), [])

    def test_drag_that_leaves_the_window_prepares_files(self):
        self.open()
        self.put(self.sample()[2])
        self.win._select(["b.txt"])
        for events, left in (((QEvent.DragMove, QEvent.Drop, QEvent.DragLeave), False), ((QEvent.DragLeave,), True)):
            watch = gui.LeaveWatch()
            for kind in events:
                watch.eventFilter(None, QEvent(kind))
            self.assertEqual(watch.left, left)
        with mock.patch.object(self.win, "_start_drag", side_effect=[False, True]):
            self.win.drag_out()
            self.idle()
            self.assertEqual(self.win.drag_cache, {})
            self.win.drag_out()
            self.idle()
        self.assertEqual(len(self.win.drag_cache), 1)

    def test_move_to_another_partition_and_cancel(self):
        self.open()
        self.put(self.sample()[0])
        e, f = self.win.disk.volume("E"), self.win.disk.volume("F")
        stamp = e.stat("/UDATA/4d530004/save.dat").modified
        real = type(f).write_at

        def stop(volume, *args):
            self.win.task.stop.set()
            return real(volume, *args)

        with mock.patch.object(type(f), "write_at", stop):
            self.win.move_to([e.stat("/UDATA")], "E", gui.Location("F", "/"))
            self.idle()
        self.assertEqual((e.exists("/UDATA/4d530004/save.dat"), f.listdir("/")), (True, []))
        self.win.move_to([e.stat("/UDATA")], "E", gui.Location("F", "/"))
        self.idle()
        self.assertEqual(f.read("/UDATA/4d530004/save.dat"), b"halo" * 9000)
        self.assertEqual(f.stat("/UDATA/4d530004/save.dat").modified, stamp)
        self.assertFalse(e.exists("/UDATA"))
        self.assertEqual((e.check(), f.check(), self.win.errors), ([], [], []))

    def test_cancel_check_and_delete(self):
        self.open()
        self.put(*self.sample())
        self.accept()
        real = gui_tools.StoppableIO.pread

        def stop(io, *args):
            io._task.stop.set()
            return real(io, *args)

        with mock.patch.object(gui_tools.StoppableIO, "pread", stop):
            self.win.check_volume()
            self.idle()
        self.assertEqual((self.dialogs, self.win.errors), ([], []))
        self.win.check_volume()
        self.idle()
        self.assertEqual(type(self.dialogs[0]).__name__, "CheckDialog")
        volume, remove = self.win.disk.volume("E"), type(self.win.disk.volume("E")).remove

        def once(vol, *args, **kwargs):
            remove(vol, *args, **kwargs)
            self.win.task.stop.set()

        self.win._select(["a.xbe", "b.txt"])
        with mock.patch.object(type(volume), "remove", once):
            self.win.delete_selected()
            self.idle()
        self.assertEqual(len(self.names()), 2)
        self.assertEqual((volume.check(), self.win.errors), ([], []))

    # ---- tools

    def test_backup_and_restore_partition(self):
        self.open()
        self.put(self.sample()[2])
        saved = self.dir / "e.img"

        def backup(dialog):
            dialog.what.setCurrentIndex(dialog.what.findData("E"))
            dialog.file.edit.setText(str(saved))
            dialog.anyway.setChecked(True)  # the test folder may be small
            self.assertTrue(dialog.go.isEnabled(), dialog.problem.text())

        def restore(dialog):
            dialog.file.edit.setText(str(saved))
            self.assertFalse(dialog.smaller.isHidden())
            dialog.what.setCurrentIndex(dialog.what.findData("E"))
            self.assertTrue(dialog.smaller.isHidden())
            self.assertFalse(dialog.go.isEnabled())
            dialog.confirm.edit.setText("xbox.img")
            self.assertTrue(dialog.go.isEnabled(), dialog.problem.text())

        self.accept(BackupDialog=backup, RestoreDialog=restore)
        self.win.backup_disk()
        self.idle()
        self.assertEqual(saved.stat().st_size, 0x1312D6000)
        self.win._select(["b.txt"])
        self.win.delete_selected()
        self.idle()
        self.assertEqual(self.names(), [])
        self.win.restore_disk()
        self.idle()
        self.assertEqual((self.names(), self.win.errors), (["b.txt"], []))

    def test_recover_deleted(self):
        self.open()
        self.put(self.sample()[0])
        self.win._select(["UDATA"])
        self.win.delete_selected()
        self.idle()
        out = self.dir / "out"
        out.mkdir()
        self.accept(RecoverDialog=lambda d: d.view.selectAll())
        with mock.patch.object(gui_tools.QFileDialog, "getExistingDirectory", return_value=str(out)):
            self.win.recover_files()
            self.idle()
        self.assertEqual([p.read_bytes() for p in out.rglob("save.dat")], [b"halo" * 9000])
        self.assertEqual(self.win.errors, [])

    def test_partition_table(self):
        self.open()
        old, again = self.dir / "old.bin", self.dir / "again.bin"
        self.win.change_table("remove", str(old))
        self.idle()
        self.assertFalse(self.win.disk.has_table)
        self.win.change_table("restore", str(again), str(old))
        self.idle()
        self.assertTrue(self.win.disk.has_table)
        self.assertEqual(self.win.errors, [])
        # a layout that would hide F: asked first, and only written after a yes
        for answer in (False, True):
            self.win.answer = answer
            self.win.change_table("write", str(self.dir / f"b{answer}.bin"), "", {"f_size": 2 << 30, "g_size": 0})
            self.idle()
            self.assertEqual(self.win.info("F").formatted and self.win.info("F").size == 2 << 30, answer and
                             self.win.info("F").formatted)
        self.assertEqual(len(self.win.questions), 4)  # removing and restoring changed the size of F too
        self.assertTrue((self.dir / "bTrue.bin").exists())
        self.accept(TableDialog=lambda d: False)
        self.win.show_table()
        self.idle()
        self.assertEqual(self.dialogs[0].tree.topLevelItemCount(), 7)

    def test_format_with_files_and_wipe(self):
        self.open()
        tree = self.sample()[0]

        def choose(dialog):
            dialog.preload.toggle.setChecked(True)
            dialog.preload.edits["C"].setText(str(tree / "missing"))
            dialog.confirm.edit.setText("xbox.img")
            self.assertFalse(dialog.go.isEnabled())
            dialog.preload.edits["C"].setText(str(tree))
            self.assertTrue(dialog.go.isEnabled(), dialog.problem.text())

        self.accept(FormatDiskDialog=choose)
        self.win.format_disk()
        self.idle()
        self.assertEqual(self.win.errors, [])
        self.assertEqual(self.win.disk.volume("C").read("/4d530004/save.dat"), b"halo" * 9000)

    def test_repair_and_undo(self):
        self.open()
        self.put(self.sample()[1])
        volume = self.win.disk.volume("E")
        volume._set(volume.total_clusters, 0xFFFFFFFF if volume._width == 4 else 0xFFFF)  # an orphan
        volume.flush()
        self.assertTrue(volume.check())
        undo = self.dir / "e.undo"
        self.accept(RepairDialog=lambda d: d.file.edit.setText(str(undo)))
        self.win.check_volume()  # its dialog leads on to the repair
        self.idle()
        self.assertEqual(self.win.errors, [])
        self.assertEqual(self.win.disk.volume("E").check(), [])
        self.win.undo_from(str(undo))
        self.idle()
        self.assertTrue(self.win.disk.volume("E").check())
        self.assertEqual((self.names(), self.win.errors), (["a.xbe"], []))

    def test_create_images(self):
        unit, disk = self.dir / "mu.img", self.dir / "new.img"

        def big(dialog):
            dialog.path.setText(str(disk))
            dialog.size.setCurrentIndex(1)
            dialog.options.set_preset("table-split")

        self.accept(MemoryUnitDialog=lambda d: d.file.edit.setText(str(unit)), CreateImageDialog=big)
        self.win.create_memory_unit()
        self.idle()
        self.assertEqual((self.win.here.letter, unit.stat().st_size), ("FATX", 8 << 20))
        self.assertIn("single partition", self.win.actions_by_name["table"].toolTip())
        self.win.create_image()
        self.idle()
        self.assertEqual("".join(i.letter for i in self.win.infos if i.formatted), "CEXYZFG")
        self.assertEqual(self.win.errors, [])

    def test_blank_stick(self):
        stick = self.dir / "stick.img"
        with open(stick, "xb") as f:
            f.truncate(64 << 20)
        self.image = str(stick)
        self.open()
        self.accept(FormatPartitionDialog=lambda d: None)
        self.win.unformatted_button.click()
        self.idle()
        self.assertEqual((self.win.errors, [i.formatted for i in self.win.infos]), ([], [True]))

    def test_sector_viewer(self):
        self.open(writable=False)
        dialog = gui_tools.SectorDialog(self.win, self.win.disk, [])
        self.idle()
        dialog.number.setText("0x3")
        dialog._typed()
        self.idle()
        self.assertIn("BRFR", dialog.view.toPlainText())
        dialog.words.setText("46 41 54 58")
        dialog.kind.setCurrentIndex(1)
        dialog.find_next()
        self.idle()
        self.assertEqual((dialog.lba, dialog.hit), (0x400, (0, 4)))
        marked = "".join(m.cursor.selectedText() for m in dialog.view.extraSelections())
        self.assertEqual(marked, "46F41A54T58X")
        dialog.find_next()
        self.idle()
        self.assertEqual(dialog.lba, 0x2EE80000 // 512)
        dialog.show_sector(10**12)
        self.idle()
        self.assertFalse(dialog.next.isEnabled())
        dialog.close()

    def test_details(self):
        self.open(writable=False)
        self.accept()
        self.win.show_details()
        self.assertEqual(type(self.dialogs[0]).__name__, "DetailsDialog")
        rows, verdict = gui_tools.health_rows({"model": "M", "smart": {"passed": False, "bad_sectors": 9}})
        self.assertIn(("Bad sectors", "9"), rows)
        self.assertIn("failing", verdict)
        self.assertIn("not available", gui_tools.health_rows({"smart": None, "note": "SMART is not available"})[1])

    def test_eeprom_keys_stay_hidden(self):
        path = self.dir / "eeprom.bin"
        path.write_bytes(bytes(range(256)))
        key = bytes(range(0xA0, 0xB0))
        data = eeprom.Eeprom("1.1", "1", "2", "3", "4", True, key, key)
        with mock.patch.object(eeprom, "parse", return_value=data):
            dialog = gui_tools.EepromDialog()
            dialog.file.edit.setText(str(path))
        label = dialog.fields["Hard disk key"]
        self.assertNotIn("A0", label.text())
        dialog.show_keys.setChecked(True)
        self.assertTrue(label.text().startswith("A0 A1"))
        dialog.done(0)
        self.assertNotIn("A0", label.text())
        path.write_bytes(b"short")
        dialog.load()
        self.assertIn("256 bytes", dialog.problem.text())

    def test_unlock_dialog(self):
        found = [Device("/dev/fake0", "System", 10**12, False, "nvme", True, True),
                 Device("/dev/fake2", "Xbox", 8 * 10**9, True, "sata", False, False)]
        locked = Security(True, True, True, False, False, "MODEL", "SERIAL")
        with mock.patch.object(gui_tools.devices, "list_devices", return_value=found), \
                mock.patch.object(gui_tools.atasec, "status", return_value=locked), \
                mock.patch.object(gui_tools.atasec, "unlock", side_effect=AttemptFailed("no")) as unlock:
            dialog = gui_tools.SecurityDialog(self.win)
            self.idle()
            self.assertEqual([dialog.drive.itemData(i) for i in range(dialog.drive.count())], ["/dev/fake2"])
            dialog.source.setCurrentIndex(1)
            dialog.typed.setText("00" * 16)
            self.assertFalse(dialog.unlock.isEnabled())
            dialog.read_button.click()
            self.idle()
            self.assertTrue(dialog.unlock.isEnabled())
            self.assertFalse(dialog.remove.isEnabled())
            dialog.unlock.click()
            self.idle()
            self.assertEqual(unlock.call_args, mock.call("/dev/fake2", eeprom.hdd_password(bytes(16), "MODEL", "SERIAL"),
                                                         power_cycled=False))
            self.assertFalse(dialog.cycled.isHidden())
            dialog.done(0)
        self.assertEqual((dialog.typed.text(), dialog.key), ("", None))

    def test_lock_dialog(self):
        found = [Device("/dev/fake2", "Xbox", 8 * 10**9, True, "sata", False, False)]
        free = Security(True, False, False, False, False, "MODEL", "SER/IAL")
        password = eeprom.hdd_password(bytes(16), "MODEL", "SER/IAL")
        file = str(self.dir / "recovery.json")
        with mock.patch.object(gui_tools.devices, "list_devices", return_value=found), \
                mock.patch.object(gui_tools.atasec, "status", return_value=free) as status, \
                mock.patch.object(gui_tools.QFileDialog, "getSaveFileName", return_value=(file, "")) as save, \
                mock.patch.object(gui_tools.atasec, "lock") as lock:
            dialog = gui_tools.SecurityDialog(self.win)
            self.idle()
            self.assertIn("Lock", dialog.windowTitle())
            self.assertFalse(dialog.lock.isEnabled())
            dialog.source.setCurrentIndex(1)
            dialog.typed.setText("00" * 16)
            dialog.read_button.click()
            self.idle()
            self.assertTrue(dialog.lock.isEnabled())
            self.assertFalse(dialog.unlock.isEnabled() or dialog.remove.isEnabled())
            # No file, a taken name, or "no" to the question: nothing happens.
            save.return_value = ("", "")
            dialog.lock.click()
            save.return_value = (self.image, "")
            dialog.lock.click()
            self.assertIn("already exists", dialog.result.text())
            self.assertEqual(self.win.questions, [])
            save.return_value, self.win.answer = (file, ""), False
            dialog.lock.click()
            self.idle()
            lock.assert_not_called()
            self.assertIn("SERIAL", save.call_args[0][2])
            # A refusal before anything was sent.
            self.win.answer = True
            lock.side_effect = NotSent("frozen")
            dialog.lock.click()
            self.idle()
            lock.assert_called_once_with("/dev/fake2", password, file, power_cycled=False)
            self.assertTrue(dialog.lock.isEnabled())
            # A failure after something was sent: the old status no longer counts, and
            # nothing suggests turning the power off.
            lock.side_effect = LockFailed("keep the power ON")
            dialog.lock.click()
            self.idle()
            self.assertIn("power ON", dialog.result.text())
            self.assertFalse(dialog.lock.isEnabled())
            self.assertTrue(dialog.cycled.isHidden())
            self.assertIn("Read the status again", dialog.status.text())
            dialog.read_button.click()
            self.idle()
            lock.side_effect, lock.return_value = None, Security(True, True, False, False, False, "MODEL", "SER/IAL")
            dialog.lock.click()
            self.idle()
            self.assertIn(file, dialog.result.text())
            self.assertIn("until it loses power", dialog.result.text())
            self.assertIn(gui_tools.atasec.LOCKED_NOTE, dialog.result.text())
            self.assertFalse(dialog.lock.isEnabled())
            self.assertTrue(dialog.remove.isEnabled())
            # Removal went wrong in a way that needs the power on: no offer to say it was off.
            with mock.patch.object(gui_tools.atasec, "disable", side_effect=LockFailed("keep the power ON")):
                dialog.remove.click()
                self.idle()
            self.assertIn("power ON", dialog.result.text())
            self.assertTrue(dialog.cycled.isHidden())
            self.assertFalse(dialog.remove.isEnabled())
            self.assertEqual(self.win.errors, [])
            dialog.done(0)
        self.assertEqual((dialog.typed.text(), dialog.key, dialog.password), ("", None, None))

    def test_recovery_file_as_key(self):
        found = [Device("/dev/fake2", "Xbox", 8 * 10**9, True, "sata", False, False)]
        locked = Security(True, True, True, False, False, "MODEL", "SERIAL")
        path, password = self.dir / "r.json", bytes(range(32))
        save_recovery(path, locked, password)
        with mock.patch.object(gui_tools.devices, "list_devices", return_value=found), \
                mock.patch.object(gui_tools.atasec, "status", return_value=locked) as status, \
                mock.patch.object(gui_tools.atasec, "unlock", return_value=locked) as unlock:
            dialog = gui_tools.SecurityDialog(self.win)
            self.idle()
            dialog.source.setCurrentIndex(dialog.source.findData("recovery"))
            dialog.recovery.edit.setText(str(path))
            self.assertIn("status", dialog.key_note.text())
            self.assertFalse(dialog.unlock.isEnabled())
            status.return_value = Security(True, True, True, False, False, "MODEL", "OTHER")
            dialog.read_button.click()
            self.idle()
            self.assertIn("another drive", dialog.key_note.text())
            self.assertFalse(dialog.unlock.isEnabled())
            status.return_value = locked
            dialog.read_button.click()
            self.idle()
            dialog.unlock.click()
            self.idle()
            unlock.assert_called_once_with("/dev/fake2", password, power_cycled=False)
            dialog.done(0)
        self.assertIsNone(dialog.password)

    def test_tools_say_why_they_are_off(self):
        reasons = lambda name: self.win.actions_by_name[name].toolTip()
        self.assertIn("Open a disk first", reasons("backup"))
        self.assertTrue(self.win.actions_by_name["eeprom"].isEnabled())
        self.open(writable=False)
        self.assertIn("read-only", reasons("repair"))
        self.assertTrue(self.win.actions_by_name["backup"].isEnabled())
        self.win.write_switch.click()
        self.idle()
        for name in self.win.TOOLS:
            self.assertTrue(self.win.actions_by_name[name].isEnabled(), name)


if __name__ == "__main__":
    unittest.main()
