"""The guided Build Xbox Drive window, offscreen, on image files in a temporary folder."""
import os
import struct
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
_config = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _config.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from PySide6.QtWidgets import QApplication
except ImportError:
    raise unittest.SkipTest("PySide6 is not installed")

from greenbox import builder, gui, gui_build, gui_tools
from greenbox.blockio import BlockIO
from greenbox.devices import Device
from greenbox.disk import Disk, create_image
from greenbox.fatx import Cancelled, FatxError

app = QApplication.instance() or QApplication([])
SIZE = 12 * 10**9


def xbe(size=8192):
    """A made-up program whose header is sane. It contains no code."""
    base, head = 0x10000, 0x1000
    data = bytearray(size)
    data[:4] = b"XBEH"
    struct.pack_into("<8I", data, 0x104, base, head, 0x4000, 0x178, 0, base + 0x200, 1, base + 0x300)
    struct.pack_into("<II", data, 0x300 + 12, head, 0x1000)
    return bytes(data)


def make_kit(folder):
    """Placeholder files with the usual names."""
    files = {"C/xboxdash.xbe": xbe(), "C/evoxdash.xbe": xbe(20000), "C/Audio/a.wav": b"a" * 50000, "C/fonts/x.xtf": b"f" * 9000,
             "C/xodash/default.xip": b"d" * 30000, "E/Apps/Tool/default.xbe": xbe(40000), "E/UDATA/4d530004/save.dat": b"s" * 70000,
             "F/Games/Demo/default.xbe": xbe(90000), "F/Games/Demo/level.dat": b"l" * 300000, "readme.txt": b"notes"}
    for name, data in files.items():
        path = Path(folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return Path(folder)


class Window(gui.MainWindow):
    def __init__(self):
        self.errors, self.questions, self.answer = [], [], True
        super().__init__()

    def show_error(self, title, text):
        self.errors.append((title, text))

    def ask(self, title, text, action, danger=False):
        self.questions.append(title)
        return self.answer


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        cache = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.dir / "cache")})
        cache.start()
        self.addCleanup(cache.stop)
        # Nothing in here may ever reach a real drive.
        for name in ("open_device", "list_devices"):
            guard = mock.patch.object(gui_build.devices, name, side_effect=AssertionError("a real drive was asked for"))
            guard.start()
            self.addCleanup(guard.stop)
        self.kit = make_kit(self.dir / "kit")
        self.image = str(self.dir / "old.img")
        self.win = Window()
        self.win.show()
        self.addCleanup(self.shut)

    def shut(self):
        self.idle()
        self.win.close()
        self.idle()
        self.win.deleteLater()

    def idle(self, limit=30):
        end, calm = time.monotonic() + limit, 0
        while calm < 3:
            app.processEvents()
            calm = 0 if self.win.task else calm + 1
            self.assertLess(time.monotonic(), end, "the window stayed busy")
            time.sleep(0.002)

    def dialog(self):
        dialog = gui_build.BuildDialog(self.win)
        dialog.show()
        self.addCleanup(dialog.deleteLater)
        return dialog

    def next(self, dialog, step):
        self.assertTrue(dialog.next.isEnabled(), dialog.problem.text())
        dialog.next.click()
        self.idle()
        self.assertEqual(dialog.at, step, dialog.files.note.text())

    def to_files(self, dialog, mode="modchip", new=True):
        if new:
            dialog.new.setChecked(True)
            dialog.file.edit.setText(str(self.dir / "new.img"))
            dialog.size.setCurrentIndex(dialog.size.findData(20))
        self.next(dialog, dialog.MODE)
        getattr(dialog, mode).setChecked(True)
        self.next(dialog, dialog.LAYOUT)
        self.next(dialog, dialog.FILES)

    def load_kit(self, dialog):
        dialog.files.load_kit(str(self.kit))
        self.idle()

    def names(self, dialog):
        s = dialog.files.sorter
        return [s.index(r, 0).data() for r in range(s.rowCount())]

    def select(self, dialog, *names):
        view, s = dialog.files.view, dialog.files.sorter
        view.clearSelection()
        for row in range(s.rowCount()):
            if s.index(row, 0).data() in names:
                view.selectionModel().select(s.index(row, 0), view.selectionModel().SelectionFlag.Select
                                             | view.selectionModel().SelectionFlag.Rows)

    def cached(self):
        cache = self.dir / "cache" / "greenbox"
        for _ in range(500):  # deleted on a thread
            left = os.listdir(cache) if cache.is_dir() else []
            if not left:
                break
            time.sleep(0.005)
        return left

    def test_new_image_from_a_kit(self):
        dialog, goal = self.dialog(), self.dir / "new.img"
        self.assertFalse(dialog.next.isEnabled())
        self.assertFalse(dialog.back.isEnabled())
        self.to_files(dialog)
        self.load_kit(dialog)
        self.assertIn("readme.txt", dialog.files.note.text())
        self.assertEqual(self.names(dialog), ["Audio", "fonts", "xodash", "evoxdash.xbe", "xboxdash.xbe"])
        self.next(dialog, dialog.CONFIRM)
        self.assertEqual((dialog.plan.files, dialog.temp), (9, ""))
        self.assertFalse(goal.exists())
        self.assertFalse(dialog.next.isEnabled())
        dialog.confirm.edit.setText("new")
        self.assertFalse(dialog.next.isEnabled())
        dialog.build()  # even called directly it needs the typed name
        self.idle()
        self.assertFalse(goal.exists())
        dialog.confirm.edit.setText("new.img")
        self.next(dialog, dialog.RESULT)
        self.assertEqual(dialog.title.text(), "The drive is ready to try", dialog.result_text.text())
        self.assertIn("not a promise", dialog.result_text.text())
        self.assertTrue(dialog.lock_button.isHidden())
        self.assertFalse(dialog.back.isVisible())
        dialog.explore_button.click()
        self.assertEqual(dialog.explore.path, str(goal))
        self.assertFalse(dialog.explore.writable)
        with Disk(BlockIO(str(goal))) as disk:
            self.assertEqual(disk.volume("F").read("/Games/Demo/level.dat"), b"l" * 300000)
            self.assertTrue(disk.volume("E").exists("/TDATA"))
        self.assertEqual(self.win.errors, [])

    def test_editing_the_files(self):
        outside = self.dir / "outside"
        outside.mkdir()
        (outside / "evoxdash.xbe").write_bytes(xbe(12000))
        (outside / "a name that is much too long for an xbox drive.txt").write_bytes(b"x")
        with zipfile.ZipFile(self.dir / "more.zip", "w") as z:
            z.writestr("skins/one/skin.xbx", b"skin" * 5000)
        dialog = self.dialog()
        self.to_files(dialog)
        files = dialog.files
        self.load_kit(dialog)
        self.select(dialog, "Audio")
        files.remove_button.click()
        self.assertNotIn("Audio", self.names(dialog))
        # Replacing asks first, and No changes nothing.
        self.win.answer = False
        files.add_paths([str(outside / "evoxdash.xbe")])
        self.idle()
        self.assertEqual(files.selection.root.find("evoxdash.xbe").size, 20000)
        self.win.answer = True
        files.add_paths([str(outside / "evoxdash.xbe")])
        self.idle()
        self.assertEqual(files.selection.root.find("EVOXDASH.XBE").size, 12000)
        files.add_contents(str(self.dir / "more.zip"))
        self.idle()
        files.go("/skins/one")
        self.assertEqual(self.names(dialog), ["skin.xbx"])
        # A name the Xbox cannot store blocks the step until it is renamed.
        files.add_paths([str(outside)], "/")
        self.idle()
        self.assertFalse(dialog.next.isEnabled())
        self.assertIn("42 characters", files.problem.text())
        files.show_problem.click()
        self.assertEqual(files.path, "/outside")
        item = files.selected()[0]
        files.rename(item, "bad?")
        self.assertIn("cannot contain", files.note.text())
        files.rename(item, "short.txt")
        self.next(dialog, dialog.CONFIRM)
        self.assertTrue(dialog.temp)
        self.assertNotIn("cache", " ".join(c.text for c in dialog.checks.checks))
        dialog.confirm.edit.setText("new.img")
        self.next(dialog, dialog.RESULT)
        self.assertEqual(dialog.title.text(), "The drive is ready to try", dialog.result_text.text())
        with Disk(BlockIO(str(self.dir / "new.img"))) as disk:
            volume = disk.volume("C")
            self.assertFalse(volume.exists("/Audio"))
            self.assertEqual(volume.stat("/evoxdash.xbe").size, 12000)
            self.assertEqual(volume.read("/skins/one/skin.xbx"), b"skin" * 5000)
            self.assertEqual(volume.read("/outside/short.txt"), b"x")
        self.assertEqual(self.cached(), [])
        self.assertTrue((self.kit / "C/Audio/a.wav").exists())  # the originals are untouched
        self.assertEqual((self.kit / "C/evoxdash.xbe").stat().st_size, 20000)

    def test_open_disk_is_rebuilt(self):
        create_image(self.image, SIZE)
        with Disk(BlockIO(self.image, writable=True)) as disk:
            disk.volume("E").create("/old.txt")
        self.win.open_source(gui.Source(self.image))
        self.idle()
        dialog = self.dialog()
        self.assertTrue(dialog.existing.isChecked())
        self.to_files(dialog, "softmod", new=False)
        self.load_kit(dialog)
        self.next(dialog, dialog.CONFIRM)
        self.assertTrue(self.win.disk.volume("E").exists("/old.txt"))
        dialog.confirm.edit.setText("old.img")
        self.next(dialog, dialog.RESULT)
        self.assertIsNone(self.win.disk)
        dialog.done(0)
        with Disk(BlockIO(self.image)) as disk:
            self.assertFalse(disk.volume("E").exists("/old.txt"))
            self.assertTrue(disk.volume("C").exists("/xboxdash.xbe"))

    def test_too_full_and_back(self):
        dialog = self.dialog()
        self.to_files(dialog)
        with open(self.dir / "huge.bin", "wb") as f:
            f.truncate(600 << 20)
        with open(self.dir / "giant.bin", "wb") as f:
            f.truncate(5 << 30)
        dialog.files.add_paths([str(self.dir / "huge.bin")])
        self.idle()
        self.assertIn("too full", dialog.files.problem.text())
        self.assertFalse(dialog.next.isEnabled())
        dialog.files.clear_button.click()
        self.assertTrue(dialog.next.isEnabled())
        dialog.files.list.setCurrentRow(2)
        dialog.files.add_paths([str(self.dir / "giant.bin")])
        self.idle()
        self.assertIn("4 GiB", dialog.files.problem.text())
        # Going back to a layout without F leaves its files out, and says so.
        dialog.back.click()
        dialog.options.set_preset("stock")
        self.next(dialog, dialog.FILES)
        self.assertIn("F:", dialog.files.note.text())
        self.assertEqual(list(dialog.files.parts), ["C", "E"])
        self.next(dialog, dialog.CONFIRM)
        dialog.back.click()
        self.assertEqual(dialog.at, dialog.FILES)
        dialog.done(0)

    def test_custom_layout_reaches_the_engine(self):
        dialog = self.dialog()
        self.to_files(dialog)
        dialog.back.click()
        dialog.options.set_preset("table-custom")
        dialog.options.sizes["G"].setValue(3)
        wanted = {p.letter: (p.size, p.cluster_size) for p in dialog.options.plan.partitions}
        self.next(dialog, dialog.FILES)
        self.next(dialog, dialog.CONFIRM)
        self.assertEqual({p.letter: (p.size, p.cluster_size) for p in dialog.plan.partitions}, wanted)
        self.assertIn("G", wanted)

    def test_failures_and_cancel(self):
        dialog, goal = self.dialog(), self.dir / "new.img"
        self.to_files(dialog)
        self.load_kit(dialog)
        for error, title in ((FatxError("the cable fell out"), "The drive was not built"), (Cancelled("cancelled"), "Stopped")):
            self.next(dialog, dialog.CONFIRM)
            dialog.confirm.edit.setText("new.img")
            with mock.patch.object(builder, "build", side_effect=error):
                self.next(dialog, dialog.RESULT)
            self.assertEqual(dialog.title.text(), title)
            self.assertIn("image was deleted", dialog.result_text.text())
            self.assertFalse(goal.exists())
            self.assertTrue(dialog.explore_button.isHidden())
            dialog.back.click()
            self.assertEqual(dialog.at, dialog.FILES)
        # A real cancel in the middle of the engine's work.
        self.next(dialog, dialog.CONFIRM)
        dialog.confirm.edit.setText("new.img")
        real = builder.build

        def stopped(disk, plan, progress, cancel, **more):
            self.win.task.stop.set()
            return real(disk, plan, progress, cancel, **more)

        with mock.patch.object(builder, "build", side_effect=stopped):
            self.next(dialog, dialog.RESULT)
        self.assertEqual(dialog.title.text(), "Stopped")
        self.assertFalse(goal.exists())

    def test_cannot_close_while_writing(self):
        dialog = self.dialog()
        self.to_files(dialog)
        self.next(dialog, dialog.CONFIRM)
        dialog.confirm.edit.setText("new.img")
        seen, real = [], builder.build

        def slow(*args, **kwargs):
            time.sleep(0.3)
            return real(*args, **kwargs)

        with mock.patch.object(builder, "build", side_effect=slow):
            dialog.next.click()
            for _ in range(20):
                app.processEvents()
                dialog.close()
                dialog.reject()
                self.win.close()
                seen.append(dialog.isVisible() and self.win.isVisible())
                time.sleep(0.005)
            self.idle()
        self.assertTrue(all(seen))
        self.assertEqual(dialog.at, dialog.RESULT)

    def test_target_choices(self):
        small = self.dir / "small.img"
        small.write_bytes(bytes(4096))
        dialog = self.dialog()
        dialog.pick_image(str(small))
        self.assertIn("too small", dialog.problem.text())
        drives = [Device("/dev/fake1", "PC disk", SIZE, False, "sata", False, False, foreign=["NTFS"]),
                  Device("/dev/fake2", "Xbox", SIZE, True, "usb", False, False)]
        row = [0]

        def pick(chooser):
            chooser.show()
            self.idle()
            chooser.list.setCurrentRow(row[0])
            return True

        with mock.patch.object(self.win, "run_dialog", side_effect=pick), \
                mock.patch.object(gui_build.devices, "list_devices", return_value=drives):
            dialog.drive_button.click()
            self.assertIn("PC data", dialog.problem.text())
            self.assertFalse(dialog.next.isEnabled())
            row[0] = 1
            dialog.drive_button.click()
        self.assertTrue(dialog.next.isEnabled(), dialog.problem.text())
        self.assertEqual(dialog.target()[0].path, "/dev/fake2")
        dialog.new.setChecked(True)
        dialog.file.edit.setText(str(small))
        self.assertIn("already exists", dialog.problem.text())

    def test_a_drive_build_offers_the_lock(self):
        """A drive that is really an image: the open call is replaced."""
        create_image(self.image, SIZE)
        dialog = self.dialog()
        dialog._pick(gui.Source("/dev/fake2", True, "Xbox"), SIZE)
        self.to_files(dialog, "softmod", new=False)
        self.load_kit(dialog)
        self.next(dialog, dialog.CONFIRM)
        dialog.confirm.edit.setText("fake2")
        with mock.patch.object(gui_build.devices, "open_device", side_effect=lambda path, writable:
                               BlockIO(self.image, writable=writable)) as opened:
            self.next(dialog, dialog.RESULT)
        self.assertEqual(opened.call_args_list, [mock.call("/dev/fake2", True)])
        self.assertFalse(dialog.lock_button.isHidden())
        with mock.patch.object(gui_tools, "SecurityDialog") as lock, mock.patch.object(self.win, "run_dialog") as shown:
            dialog.lock_button.click()
        shown.assert_called_once_with(lock.return_value)

    def test_engine_stop_blocks_the_build(self):
        dialog = self.dialog()
        self.to_files(dialog)
        real = builder.make_plan

        def bad(*args, **kwargs):
            plan = real(*args, **kwargs)
            plan.checks.append(builder.Check("stop", "this is broken"))
            return plan

        with mock.patch.object(builder, "make_plan", side_effect=bad):
            self.next(dialog, dialog.CONFIRM)
        self.assertIsNone(dialog.confirm)
        self.assertFalse(dialog.next.isEnabled())
        self.assertEqual(dialog.checks.checks[0].text, "this is broken")

    def test_leaving_asks_when_files_were_chosen(self):
        dialog = self.dialog()
        self.to_files(dialog)
        self.load_kit(dialog)
        self.win.answer = False
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        self.win.answer = True
        dialog.reject()
        self.assertFalse(dialog.isVisible())

    def test_menu_opens_it_and_explores_the_result(self):
        create_image(self.image, SIZE)

        def pick(dialog):
            dialog.explore = gui.Source(self.image)
            return True

        with mock.patch.object(self.win, "run_dialog", side_effect=pick):
            self.win.actions_by_name["build"].trigger()
        self.idle()
        self.assertEqual(self.win.source.path, self.image)
        self.assertFalse(self.win.writable)
        self.assertIn(self.win.actions_by_name["build"], self.win.tool_menus[0][0].actions())


if __name__ == "__main__":
    unittest.main()
