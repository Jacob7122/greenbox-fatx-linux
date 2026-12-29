"""Cross-checks greenbox.fatx against an in-memory model and tools/fatxcheck.c.

Touches only image files in a temp dir. FATX_SEED and FATX_OPS (multiplier)
change the random runs; failures print the seed and the last operations.
"""
import datetime as dt
import os
import random
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from greenbox.blockio import BlockIO  # noqa: E402
from greenbox.fatx import FatxError, NoSpace, Volume  # noqa: E402

SEED = int(os.environ.get("FATX_SEED", "1"))
SCALE = float(os.environ.get("FATX_OPS", "1"))
OFF = 0x3000  # volumes sit at an offset, so a missing base offset shows up
TAIL = 0x2000  # guard bytes after the volume
SPACE_ONLY = {"LEAK", "LONG"}

TMP = None
CHECKER = None


def setUpModule():
    global TMP, CHECKER
    TMP = tempfile.mkdtemp(prefix="fatxcross")
    CHECKER = os.path.join(TMP, "fatxcheck")
    subprocess.run(["gcc", "-Wall", "-Wextra", "-Werror", "-O2", "-o", CHECKER,
                    str(ROOT / "tools" / "fatxcheck.c")], check=True)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def digest(data):
    return "%08x-%08x" % (zlib.crc32(data), zlib.adler32(data))


class Report:
    def __init__(self, path, size):
        r = subprocess.run([CHECKER, path, str(OFF), str(size)], capture_output=True,
                           text=True, timeout=60)
        if r.returncode not in (0, 1):
            raise AssertionError(f"checker died: {r.returncode} {r.stderr}")
        self.problems, self.files, self.dirs, self.volume = [], {}, {}, None
        for line in r.stdout.splitlines():
            f = line.split("\t")
            if f[0] == "P":
                self.problems.append((f[2], f[3]))
            elif f[0] == "F":
                self.files[f[2]] = {"attr": int(f[3], 16), "mtime": f[4], "size": int(f[5]),
                                    "hash": f[6], "frags": int(f[7])}
            elif f[0] == "D":
                self.dirs[f[2]] = {"attr": int(f[3], 16), "mtime": f[4]}
            elif f[0] == "V":
                self.volume = {"bpc": int(f[2]), "bits": int(f[3]), "total": int(f[4]),
                               "free": int(f[5])}
        assert (r.returncode == 1) == bool(self.problems)

    @property
    def classes(self):
        return {c for c, _ in self.problems}


def make_image(name, size, bpc, seed=0):
    """A volume formatted over garbage, so unwiped metadata shows up."""
    path = os.path.join(TMP, name)
    junk = random.Random(seed).randbytes(1 << 20)
    with open(path, "wb") as f:
        left = OFF + size + TAIL
        while left > 0:
            f.write(junk[:left])
            left -= len(junk)
    with BlockIO(path, writable=True) as io:
        Volume.format(io, OFF, size, bpc)
        io.flush()
    return path


def guard_bytes(path, size):
    with open(path, "rb") as f:
        head = f.read(OFF)
        f.seek(OFF + size)
        return head, f.read()


class Model:
    """Path -> bytearray for files, None for directories. Keys keep their case."""

    def __init__(self):
        self.nodes = {}
        self.attr = {}
        self.mtime = {}

    def find(self, path):
        low = path.lower()
        return next((p for p in self.nodes if p.lower() == low), None)

    def under(self, path):
        return [p for p in self.nodes if p == path or p.startswith(path + "/")]

    def drop(self, path):
        for p in self.under(path):
            for d in (self.nodes, self.attr, self.mtime):
                d.pop(p, None)

    def move(self, src, dst):
        for p in self.under(src):
            for d in (self.nodes, self.attr, self.mtime):
                if p in d:
                    d[dst + p[len(src):]] = d.pop(p)

    def files(self):
        return [p for p, v in self.nodes.items() if v is not None]

    def dirs(self):
        return [""] + [p for p, v in self.nodes.items() if v is None]


CHARS = "abcXYZ019 _-.~!#$%&'()@[]^`{}"


def new_name(rng):
    n = rng.choice([1, 2, 5, 8, 8, 12, 41, 42])
    while True:
        s = "".join(rng.choice(CHARS) for _ in range(n))
        if s == s.strip(" .") and s:  # edge dots and spaces are a policy choice
            return s


def flip_case(rng, path):
    return path.swapcase() if rng.random() < 0.2 else path


class Fuzz:
    def __init__(self, test, name, size, bpc, seed, ops, max_file, fill=False):
        self.t, self.size, self.bpc = test, size, bpc
        self.rng = random.Random(seed)
        self.seed, self.ops, self.max_file, self.fill = seed, ops, max_file, fill
        self.path = make_image(name, size, bpc, seed)
        self.guards = guard_bytes(self.path, size)
        self.model = Model()
        self.log = []
        self.max_frags = 0
        self.nospace = 0

    def fail(self, why):
        self.t.fail(f"seed {self.seed}, after {len(self.log)} ops: {why}\nlast ops:\n  "
                    + "\n  ".join(self.log[-6:]))

    def run(self):
        self.open()
        try:
            for i in range(self.ops):
                self.step()
                if i % 25 == 24:
                    self.verify()
                if i % 200 == 199:
                    self.reopen()
            self.verify()
            for p in list(self.model.nodes):  # tear down: every cluster must come back
                if "/" not in p[1:]:
                    self.vol.remove(p, recursive=True)
                    self.model.drop(p)
            self.verify()
        finally:
            self.io.close()
        if guard_bytes(self.path, self.size) != self.guards:
            self.fail("bytes outside the volume changed")

    def open(self):
        self.io = BlockIO(self.path, writable=True)
        self.vol = Volume(self.io, OFF, self.size)

    def reopen(self):
        self.vol.flush()
        self.io.close()
        self.open()
        self.verify()

    # -- operations ----------------------------------------------------
    def call(self, text, fn, need=0):
        """Run fn; True on success, False on a justified NoSpace."""
        self.log.append(text)
        free = self.vol.free_bytes
        try:
            fn()
            return True
        except NoSpace:
            self.nospace += 1
            # One spare cluster in case the parent directory had to grow.
            if need + self.bpc <= free:
                self.fail(f"NoSpace, but {need} bytes needed and {free} free")
            return False
        except Exception as e:
            self.fail(f"unexpected {type(e).__name__}: {e}")

    def refused(self, text, fn):
        self.log.append("refused? " + text)
        try:
            fn()
        except FatxError:
            return
        except Exception as e:
            self.fail(f"{type(e).__name__} instead of FatxError: {e}")
        self.fail("operation was accepted, expected FatxError")

    def clusters(self, n):
        return -(-n // self.bpc) * self.bpc

    def data(self, n):
        return self.rng.randbytes(n)

    def pick_size(self):
        r = self.rng
        edge = self.bpc * r.randint(0, 4) + r.choice([-1, 0, 1])
        return max(0, min(self.max_file, r.choice([edge, r.randint(0, self.max_file)])))

    def step(self):
        r, m, v = self.rng, self.model, self.vol
        files, dirs = m.files(), m.dirs()
        weights = {"create": 14, "write": 30, "truncate": 10, "mkdir": 7, "remove": 9,
                   "rmtree": 1, "rename": 9, "attr": 4, "times": 4, "inject": 6, "errors": 6}
        if self.fill:
            weights.update(create=25, write=45, remove=6, truncate=6)
        op = r.choices(list(weights), list(weights.values()))[0]
        if op in ("create", "mkdir", "inject"):
            parent = r.choice(dirs)
            path = parent + "/" + new_name(r)
            if m.find(path) or path.count("/") > 6:
                return
            use = flip_case(r, parent) + path[len(parent):]
        if op == "create":
            if self.call(f"create({use!r})", lambda: v.create(use)):
                m.nodes[path] = bytearray()
        elif op == "mkdir":
            if self.call(f"mkdir({use!r})", lambda: v.mkdir(use), self.bpc):
                m.nodes[path] = None
        elif op == "inject":
            self.inject(path, use)
        elif op == "errors":
            self.errors()
        elif op in ("write", "truncate", "attr", "times") and files:
            path = r.choice(files)
            use = flip_case(r, path)
            getattr(self, op)(path, use, m.nodes[path])
        elif op == "remove" and files:
            path = r.choice(files)
            use = flip_case(r, path)
            self.call(f"remove({use!r})", lambda: v.remove(use))
            m.drop(path)
        elif op == "rmtree" and len(dirs) > 1:
            path = r.choice(dirs[1:])
            if len(m.under(path)) > 1:
                self.refused(f"remove({path!r}) while not empty", lambda: v.remove(path))
            self.call(f"remove({path!r}, recursive=True)", lambda: v.remove(path, recursive=True))
            m.drop(path)
        elif op == "rename" and m.nodes:
            self.rename()

    def write(self, path, use, old):
        r = self.rng
        off = r.choice([0, len(old), r.randint(0, len(old)), len(old) + r.randint(0, self.bpc * 2)])
        data = self.data(self.pick_size())
        end = off + len(data) if data else 0
        need = max(0, self.clusters(end) - self.clusters(len(old)))
        got = []
        if self.call(f"write_at({use!r}, {off}, <{len(data)}>)  # was {len(old)}",
                     lambda: got.append(self.vol.write_at(use, off, data)), need):
            if got != [len(data)]:
                self.fail(f"write_at returned {got}")
            if data:
                if off > len(old):
                    old.extend(bytes(off - len(old)))
                old[off:off + len(data)] = data
            self.model.mtime.pop(path, None)

    def truncate(self, path, use, old):
        n = self.pick_size()
        need = max(0, self.clusters(n) - self.clusters(len(old)))
        if self.call(f"truncate({use!r}, {n})  # was {len(old)}",
                     lambda: self.vol.truncate(use, n), need):
            del old[n:]
            old.extend(bytes(n - len(old)))
            self.model.mtime.pop(path, None)

    def attr(self, path, use, _old):
        a = self.rng.choice([0, 2, 4, 6, 0x20, 0x26])
        self.call(f"set_attr({use!r}, {a})", lambda: self.vol.set_attr(use, a))
        self.model.attr[path] = a

    def times(self, path, use, _old):
        when = dt.datetime(2000, 1, 1) + dt.timedelta(seconds=2 * self.rng.randrange(1500000000))
        self.call(f"set_times({use!r}, modified={when})",
                  lambda: self.vol.set_times(use, modified=when))
        self.model.mtime[path] = when

    def rename(self):
        r, m = self.rng, self.model
        src = r.choice(list(m.nodes))
        parent = r.choice([src.rpartition("/")[0], r.choice(m.dirs())])
        dst = parent + "/" + (src.rpartition("/")[2].swapcase() if r.random() < 0.2
                              else new_name(r))
        if dst.count("/") > 7 or dst == src:
            return
        text = f"rename({src!r}, {dst!r})"
        fn = lambda: self.vol.rename(src, dst)  # noqa: E731
        if (parent + "/").startswith(src + "/"):
            self.refused(text + " into itself", fn)
        elif m.find(dst) not in (None, src):
            self.refused(text + " onto another", fn)
        elif self.call(text, fn):
            m.move(src, dst)

    def inject(self, path, use):
        r, m = self.rng, self.model
        local = os.path.join(TMP, "local")
        shutil.rmtree(local, ignore_errors=True)
        tree = {}
        if r.random() < 0.6:
            data = self.data(self.pick_size())
            Path(local).mkdir()
            src = os.path.join(local, "one")
            Path(src).write_bytes(data)
            tree[path] = bytearray(data)
        else:
            src = os.path.join(local, "t")
            Path(src, "sub", "empty").mkdir(parents=True)
            tree = {path: None, path + "/sub": None, path + "/sub/empty": None}
            for i in range(r.randint(0, 10)):
                rel = r.choice(["", "sub/"]) + f"f{i}"
                data = self.data(self.pick_size())
                Path(src, rel).write_bytes(data)
                tree[path + "/" + rel] = bytearray(data)
        need = sum(self.bpc if d is None else self.clusters(len(d)) for d in tree.values())
        if self.call(f"inject(<{len(tree)} nodes, {need} bytes>, {use!r})",
                     lambda: self.vol.inject(src, use), need + 3 * self.bpc):
            m.nodes.update(tree)
        elif self.vol.exists(path):  # part of a tree may stay behind; clear it
            self.call(f"remove({path!r}, recursive=True)",
                      lambda: self.vol.remove(path, recursive=True))

    def errors(self):
        r, m, v = self.rng, self.model, self.vol
        d = r.choice(m.dirs())
        for bad in ("a" * 43, "a:b", "a*", "q?", "x\\y", "p|q", "\x07", "caf\u00e9", "a=b", "a+b"):
            if r.random() < 0.3:
                self.refused(f"create({d + '/' + bad!r})", lambda: v.create(d + "/" + bad))
        ghost = d + "/no such thing"
        for name in ("remove", "read", "listdir", "stat"):
            self.refused(f"{name}({ghost!r})", lambda: getattr(v, name)(ghost))
        if m.nodes:
            p = r.choice(list(m.nodes))
            self.refused(f"mkdir({p.swapcase()!r}) exists", lambda: v.mkdir(p.swapcase()))
            self.refused(f"create({p.swapcase()!r}) exists", lambda: v.create(p.swapcase()))
        self.refused("remove('/')", lambda: v.remove("/", recursive=True))

    # -- comparison ----------------------------------------------------
    def verify(self):
        v, m = self.vol, self.model
        v.flush()
        rep = Report(self.path, self.size)
        if rep.problems:
            self.fail(f"C checker: {rep.problems[:5]}")
        files, dirs = m.files(), m.dirs()[1:]
        want = {p: digest(m.nodes[p]) for p in files}
        got = {p: f["hash"] for p, f in rep.files.items()}
        if got != want:
            diff = {p for p in got.keys() | want.keys() if got.get(p) != want.get(p)}
            self.fail(f"C checker and model differ on files {sorted(diff)[:5]}")
        if set(rep.dirs) != set(dirs):
            self.fail(f"C checker and model differ on dirs {sorted(set(rep.dirs) ^ set(dirs))[:5]}")
        seen = {}
        for dirpath, _dirs, _files in v.walk("/"):
            for e in v.listdir(dirpath):
                seen[e.path] = e
        if set(seen) != set(m.nodes):
            self.fail(f"engine and model differ on {sorted(set(seen) ^ set(m.nodes))[:5]}")
        for p, data in m.nodes.items():
            e = seen[p]
            if e.is_dir != (data is None) or e.size != len(data or b""):
                self.fail(f"engine entry for {p!r} is wrong: {e}")
            if data is not None and v.read(p) != data:
                self.fail(f"engine reads {p!r} wrongly")
        for p in self.rng.sample(files, min(5, len(files))):
            a, n = self.rng.randint(0, len(m.nodes[p]) + 9), self.rng.randint(0, self.bpc * 3)
            if v.read(p, a, n) != m.nodes[p][a:a + n]:
                self.fail(f"read({p!r}, {a}, {n}) is wrong")
        for p, a in m.attr.items():
            if rep.files[p]["attr"] != a or seen[p].attr != a:
                self.fail(f"attr of {p!r}: want {a}, C {rep.files[p]['attr']}, engine {seen[p].attr}")
        for p, when in m.mtime.items():
            if rep.files[p]["mtime"] != str(when) or seen[p].modified != when:
                self.fail(f"mtime of {p!r}: want {when}, C {rep.files[p]['mtime']}, "
                          f"engine {seen[p].modified}")
        if v.check():
            self.fail(f"engine check(): {v.check()[:5]}")
        if v.free_bytes != rep.volume["free"] * self.bpc:
            self.fail(f"free_bytes {v.free_bytes}, C checker {rep.volume['free'] * self.bpc}")
        if v.total_clusters != rep.volume["total"]:
            self.fail(f"total_clusters {v.total_clusters}, C checker {rep.volume['total']}")
        self.max_frags = max([self.max_frags] + [f["frags"] for f in rep.files.values()])


class RandomOps(unittest.TestCase):
    def fuzz(self, name, size, bpc, ops, max_file, bits, **kw):
        for k in range(3):
            with self.subTest(run=k):
                f = Fuzz(self, name, size, bpc, SEED * 1000 + k, int(ops * SCALE), max_file, **kw)
                rep = Report(f.path, size)
                self.assertEqual((rep.problems, rep.volume["bits"]), ([], bits))
                f.run()
                yield f

    def test_fat16(self):
        for f in self.fuzz("fat16", 8 << 20, 512, 1200, 6000, 16):
            self.assertGreater(f.max_frags, 2)

    def test_fat16_16k(self):
        for _ in self.fuzz("fat16k", 24 << 20, 16384, 700, 90000, 16):
            pass

    def test_fat32(self):
        for f in self.fuzz("fat32", 40 << 20, 512, 700, 6000, 32):
            self.assertGreater(f.max_frags, 2)

    def test_near_full(self):
        for f in self.fuzz("full", 300 << 10, 512, 1500, 20000, 16, fill=True):
            self.assertGreater(f.nospace, 20)
            self.assertGreater(f.max_frags, 5)

    def test_near_full_16k(self):
        for f in self.fuzz("full16k", 1 << 20, 16384, 1000, 200000, 16, fill=True):
            self.assertGreater(f.nospace, 20)

    def test_geometry_edges(self):
        """Sizes around the FAT16/FAT32 switch and FAT rounding."""
        for bpc in (512, 4096):
            for n in (0xFFEE - 1, 0xFFEF - 1, 0xFFF0 - 1, 0xFFF1 - 1, 2047, 2048, 40):
                for extra in (0, 512):
                    size = n * bpc + (extra if bpc > 512 else 0)
                    with self.subTest(size=size, bpc=bpc):
                        path = os.path.join(TMP, "edge")
                        with open(path, "wb") as fh:
                            fh.truncate(OFF + size + TAIL)
                        with BlockIO(path, writable=True) as io:
                            Volume.format(io, OFF, size, bpc)
                            v = Volume(io, OFF, size)
                            v.create("/a")
                            v.write_at("/a", 0, b"z" * (bpc + 1))
                            v.flush()
                            rep = Report(path, size)
                            self.assertEqual(rep.problems, [])
                            self.assertEqual(rep.files["/a"]["hash"], digest(b"z" * (bpc + 1)))
                            self.assertEqual(rep.volume["total"], v.total_clusters)
                            self.assertEqual(rep.volume["bits"], 32 if n + 1 >= 0xFFF0 else 16)


class PowerCut(Exception):
    pass


class CutIO:
    """A BlockIO that stops for good after `limit` writes."""

    def __init__(self, io, limit):
        self.io, self.left, self.writes = io, limit, 0

    def pwrite(self, off, data):
        if self.left <= 0:
            raise PowerCut
        self.left -= 1
        self.writes += 1
        return self.io.pwrite(off, data)

    def flush(self):
        if self.left > 0:
            self.io.flush()

    def __getattr__(self, name):
        return getattr(self.io, name)


class FaultInjection(unittest.TestCase):
    SIZE, BPC = 400 << 10, 512

    @classmethod
    def setUpClass(cls):
        cls.base = make_image("fault-base", cls.SIZE, cls.BPC)
        rng = random.Random(SEED)
        cls.old = {f"/old{i}": rng.randbytes(rng.randint(1, 5000)) for i in range(7)}
        cls.old["/dir/deep"] = rng.randbytes(3000)
        cls.dirs = {"/dir", "/other"}
        with BlockIO(cls.base, writable=True) as io:
            v = Volume(io, OFF, cls.SIZE)
            v.mkdir("/dir")
            v.mkdir("/other")
            # Interleaved appends, so the old files are fragmented.
            for p in cls.old:
                v.create(p)
            for pos in range(0, 5000, 700):
                for p, data in cls.old.items():
                    if data[pos:pos + 700]:
                        v.write_at(p, pos, data[pos:pos + 700])
            v.flush()
        cls.new = rng.randbytes(4000)
        cls.local = os.path.join(TMP, "fault-local")
        Path(cls.local, "s").mkdir(parents=True)
        for rel in ("n1", "n2", "s/n3"):
            Path(cls.local, rel).write_bytes(cls.new)

    def cut_everywhere(self, op, states=None, extra_classes=()):
        """Stop op after 0, 1, 2... writes. `states` maps each old path the
        operation touches to its allowed contents (None: may be absent)."""
        states = states or {}
        path = os.path.join(TMP, "fault")
        for limit in range(2000):
            shutil.copyfile(self.base, path)
            with BlockIO(path, writable=True) as real:
                io = CutIO(real, limit)
                finished = True
                try:
                    v = Volume(io, OFF, self.SIZE)
                    op(v)
                    v.flush()
                except PowerCut:
                    finished = False
            rep = Report(path, self.SIZE)
            where = f"cut after {limit} writes"
            allowed = set() if finished else SPACE_ONLY | set(extra_classes)
            self.assertLessEqual(rep.classes, allowed, f"{where}: {rep.problems[:5]}")
            for p, data in self.old.items():
                want = {digest(d) if d is not None else None for d in states.get(p, [data])}
                got = rep.files.get(p, {}).get("hash")
                self.assertIn(got, want, f"{where}: {p} was damaged")
            with BlockIO(path) as real:  # the engine must agree
                v = Volume(real, OFF, self.SIZE)
                for p, f in rep.files.items():
                    self.assertEqual(digest(v.read(p)), f["hash"], where)
            if finished:
                self.assertGreater(limit, 0, "the operation wrote nothing")
                return limit
        self.fail("operation never finished")

    def test_changes_after_a_cut_move(self):
        """A cut move leaves two names; changing either one must not hurt the other."""
        src = next(p for p in self.old if p.count("/") == 1 and len(self.old[p]) > 1500)
        data, path = self.old[src], os.path.join(TMP, "cutmove")
        local = os.path.join(self.local, "n1")
        ops = {"remove": lambda v, p: v.remove(p), "empty": lambda v, p: v.truncate(p, 0),
               "shrink": lambda v, p: v.truncate(p, 600),
               "overwrite": lambda v, p: v.inject(local, p, overwrite=True)}
        both = 0
        for limit in range(12):
            for label, op in ops.items():
                for victim, other in ((src, "/dir/moved"), ("/dir/moved", src)):
                    shutil.copyfile(self.base, path)
                    with BlockIO(path, writable=True) as real:
                        try:
                            Volume(CutIO(real, limit), OFF, self.SIZE).rename(src, "/dir/moved")
                        except PowerCut:
                            pass
                        v = Volume(real, OFF, self.SIZE)
                        if not (v.exists(victim) and v.exists(other)):
                            continue
                        both += 1
                        op(v, victim)
                        v.write_at("/reuse", 0, b"") if v.exists("/reuse") else v.create("/reuse")
                        v.write_at("/reuse", 0, b"R" * min(v.free_bytes, 60000))
                        self.assertEqual(v.read(other), data, f"{label} {victim}, cut {limit}")
                        v.remove(other)  # the last name frees the chain
                        v.flush()
                    if label != "shrink":
                        self.assertLessEqual(Report(path, self.SIZE).classes, SPACE_ONLY)
        self.assertGreater(both, 0, "no cut left both names")

    def test_create(self):
        self.cut_everywhere(lambda v: v.create("/fresh"))

    def test_mkdir(self):
        self.cut_everywhere(lambda v: v.mkdir("/dir/fresh"))

    def test_directory_growth(self):
        self.cut_everywhere(lambda v: [v.create(f"/dir/g{i}") for i in range(20)])

    def test_inject_file(self):
        self.cut_everywhere(lambda v: v.inject(os.path.join(self.local, "n1"), "/fresh"))

    def test_inject_tree(self):
        self.cut_everywhere(lambda v: v.inject(self.local, "/fresh"))

    def test_inject_overwrite(self):
        self.cut_everywhere(
            lambda v: v.inject(os.path.join(self.local, "n1"), "/old2", overwrite=True),
            {"/old2": [self.old["/old2"], self.new]})

    def test_append(self):
        old = self.old["/old1"]
        self.cut_everywhere(lambda v: v.write_at("/old1", len(old), self.new),
                            {"/old1": [old, old + self.new]})

    def test_write_past_gap(self):
        old = self.old["/old1"]
        self.cut_everywhere(lambda v: v.write_at("/old1", len(old) + 2000, self.new),
                            {"/old1": [old, old + bytes(2000) + self.new]})

    def test_truncate_down(self):
        old = self.old["/old3"]
        self.cut_everywhere(lambda v: v.truncate("/old3", 100), {"/old3": [old, old[:100]]})

    def test_truncate_to_zero(self):
        self.cut_everywhere(lambda v: v.truncate("/old3", 0), {"/old3": [self.old["/old3"], b""]})

    def test_truncate_up(self):
        old = self.old["/old3"]
        self.cut_everywhere(lambda v: v.truncate("/old3", 9000),
                            {"/old3": [old, old + bytes(9000 - len(old))]})

    def test_remove(self):
        self.cut_everywhere(lambda v: v.remove("/old4"), {"/old4": [self.old["/old4"], None]})

    def test_remove_tree(self):
        self.cut_everywhere(lambda v: v.remove("/dir", recursive=True),
                            {"/dir/deep": [self.old["/dir/deep"], None]})

    def test_rename_in_place(self):
        self.cut_everywhere(lambda v: v.rename("/old5", "/moved"),
                            {"/old5": [self.old["/old5"], None]})

    def test_rename_across(self):
        """Between its two dirent writes a move shows the file twice (CROSS) or
        not at all; the file must never be lost."""
        data = digest(self.old["/old5"])
        path = os.path.join(TMP, "fault-move")
        for limit in range(100):
            shutil.copyfile(self.base, path)
            finished = True
            with BlockIO(path, writable=True) as real:
                try:
                    v = Volume(CutIO(real, limit), OFF, self.SIZE)
                    v.rename("/old5", "/other/moved")
                    v.flush()
                except PowerCut:
                    finished = False
            rep = Report(path, self.SIZE)
            hashes = {rep.files.get(p, {}).get("hash") for p in ("/old5", "/other/moved")}
            self.assertIn(data, hashes, f"file lost when cut after {limit} writes")
            self.assertLessEqual(rep.classes, SPACE_ONLY | {"CROSS"})
            if finished:
                self.assertEqual(rep.problems, [])
                return
        self.fail("rename never finished")


class FaultAcrossTablePages(FaultInjection):
    """The same cuts where one operation changes FAT pages far apart, so that
    the table itself takes several writes."""

    SIZE = 8 << 20
    # The parent's operations are covered there; only the ones below run here.
    for _name in [n for n in dir(FaultInjection) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    @classmethod
    def setUpClass(cls):
        cls.base = make_image("fault-wide", cls.SIZE, cls.BPC)
        rng = random.Random(SEED)
        cls.old = {"/low": rng.randbytes(700), "/high": rng.randbytes(900)}
        cls.new = rng.randbytes(4000)
        with BlockIO(cls.base, writable=True) as io:
            v = Volume(io, OFF, cls.SIZE)

            def put(path, data):
                v.create(path)
                v.write_at(path, 0, data)

            put("/low", cls.old["/low"])
            put("/hole", b"h" * 40 * cls.BPC)
            v.mkdir("/full")  # exactly one full cluster of entries
            for i in range(cls.BPC // 64):
                name = f"/full/e{i}"
                v.create(name)
                cls.old[name] = b""
            put("/filler", b"f" * (9000 * cls.BPC))
            put("/hole2", b"h" * 40 * cls.BPC)
            put("/filler2", b"f" * (v.free_bytes - 60 * cls.BPC))
            put("/high", cls.old["/high"])
            put("/rest", b"r" * v.free_bytes)
            v.remove("/hole")
            # /high continues in the low hole, /low and /full in the middle one.
            v.write_at("/high", 900, cls.new)
            cls.old["/high"] += cls.new
            v.remove("/hole2")
            low_free = v.free_bytes - 40 * cls.BPC
            put("/plug", b"p" * low_free)
            v.flush()
        rep = Report(cls.base, cls.SIZE)
        assert not rep.problems, rep.problems[:5]

    def test_append(self):
        old = self.old["/low"]
        self.cut_everywhere(lambda v: v.write_at("/low", len(old), self.new),
                            {"/low": [old, old + self.new]})

    def test_directory_growth(self):
        self.cut_everywhere(lambda v: v.create("/full/one-more"))

    def test_truncate_down(self):
        old = self.old["/high"]
        self.cut_everywhere(lambda v: v.truncate("/high", 800), {"/high": [old, old[:800]]})


class FlakyIO(CutIO):
    """Fails exactly one write, then works again."""

    def pwrite(self, off, data):
        self.writes += 1
        if self.writes == self.left + 1:
            raise FatxError("simulated write error")
        return self.io.pwrite(off, data)

    def flush(self):
        self.io.flush()


class OneBadWrite(unittest.TestCase):
    """After a failed write the same Volume object must stay consistent."""

    def test_keep_using_the_volume(self):
        fi = FaultInjection
        if not hasattr(fi, "base"):
            fi.setUpClass()
        local = os.path.join(fi.local, "n1")
        n = len(fi.old["/old1"])
        ops = {
            "create": lambda v: v.create("/fresh"),
            "mkdir": lambda v: v.mkdir("/dir/fresh"),
            "grow dir": lambda v: [v.create(f"/dir/g{i}") for i in range(9)],
            "inject": lambda v: v.inject(local, "/fresh"),
            "overwrite": lambda v: v.inject(local, "/old2", overwrite=True),
            "tree": lambda v: v.inject(fi.local, "/fresh"),
            "append": lambda v: v.write_at("/old1", n, fi.new),
            "truncate": lambda v: v.truncate("/old1", 10),
            "remove": lambda v: v.remove("/old1"),
        }
        path = os.path.join(TMP, "flaky")
        for name, op in ops.items():
            for bad in range(60):
                with self.subTest(op=name, failed_write=bad):
                    shutil.copyfile(fi.base, path)
                    with BlockIO(path, writable=True) as real:
                        io = FlakyIO(real, bad)
                        v = Volume(io, OFF, fi.SIZE)
                        try:
                            op(v)
                        except FatxError:
                            pass
                        hit = io.writes > bad
                        io.left = float("inf")  # no more failures from here on
                        v.create("/after")
                        v.write_at("/after", 0, fi.new)
                        v.flush()
                        rep = Report(path, fi.SIZE)
                        self.assertLessEqual(rep.classes, SPACE_ONLY, rep.problems[:5])
                        self.assertEqual(rep.volume["free"] * fi.BPC, v.free_bytes)
                        for p, data in fi.old.items():
                            if p not in ("/old1", "/old2"):
                                self.assertEqual(rep.files[p]["hash"], digest(data), p)
                        for p, f in rep.files.items():
                            self.assertEqual(digest(v.read(p)), f["hash"], p)
                if not hit:
                    break


class Threads(unittest.TestCase):
    def test_parallel_writers(self):
        size = 8 << 20
        path = make_image("threads", size, 512)
        src = os.path.join(TMP, "thread-src")
        Path(src).write_bytes(b"i" * 5000)
        errors, want = [], {}

        def work(v, k):
            try:
                r = random.Random(SEED * 100 + k)
                v.mkdir(f"/t{k}")
                for i in range(60):
                    p, data = f"/t{k}/f{i}", r.randbytes(r.randint(0, 4000))
                    v.create(p)
                    for o in range(0, len(data), 900):
                        v.write_at(p, o, data[o:o + 900])
                    if i % 3 == 2:
                        v.remove(p)
                    else:
                        want[p] = digest(data)
                    if i % 10 == 0:
                        v.inject(src, f"/t{k}/i{i}")
                        want[f"/t{k}/i{i}"] = digest(b"i" * 5000)
                        v.check()
            except BaseException as e:
                errors.append(repr(e))

        with BlockIO(path, writable=True) as io:
            v = Volume(io, OFF, size)
            ts = [threading.Thread(target=work, args=(v, k)) for k in range(6)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            v.flush()
        self.assertEqual(errors, [])
        rep = Report(path, size)
        self.assertEqual(rep.problems, [])
        self.assertEqual({p: f["hash"] for p, f in rep.files.items()}, want)


class DirectoryClusters(unittest.TestCase):
    SIZE, BPC = 400 << 10, 512

    def cluster(self, path, n):
        data = 0x2000  # superblock and one page of FAT
        with open(path, "rb") as f:
            f.seek(OFF + data + (n - 1) * self.BPC)
            return f.read(self.BPC)

    def test_new_clusters_are_filled_with_ff(self):
        path = make_image("dirfill", self.SIZE, self.BPC)
        with BlockIO(path, writable=True) as io:
            v = Volume(io, OFF, self.SIZE)
            v.mkdir("/d")
            v.flush()
            self.assertEqual(self.cluster(path, v.stat("/d").first_cluster), b"\xff" * self.BPC)
            for i in range(self.BPC // 64 + 1):  # one entry into a second cluster
                v.create(f"/d/f{i}")
            v.flush()
            second = v.stat("/d").first_cluster + 1
            self.assertEqual(self.cluster(path, second)[64:], b"\xff" * (self.BPC - 64))

    def test_garbage_after_the_end_marker(self):
        """Other tools may leave stale entries behind the marker."""
        path = make_image("dirgarbage", self.SIZE, self.BPC)
        stale = struct.pack("<BB42sII", 5, 0, b"stale".ljust(42, b"\xff"), 90, 9) + bytes(12)
        with open(path, "r+b") as f:
            f.seek(OFF + 0x2000 + 64)
            f.write(stale * (self.BPC // 64 - 1))
        with BlockIO(path, writable=True) as io:
            v = Volume(io, OFF, self.SIZE)
            for n in range(1, 12):
                v.create(f"/n{n}")
                v.flush()
                rep = Report(path, self.SIZE)
                self.assertEqual((rep.problems, len(rep.files)), ([], n))


class Hang(BaseException):
    pass


class Corruption(unittest.TestCase):
    SIZE, BPC = 400 << 10, 512

    def exercise(self, path, rng):
        """Everything a user might do to a damaged volume."""
        out = os.path.join(TMP, "corrupt-out")
        shutil.rmtree(out, ignore_errors=True)
        with BlockIO(path, writable=True) as io:
            try:
                v = Volume(io, OFF, self.SIZE)
            except FatxError:
                return
            paths = []

            def walk():
                for d, _ds, _fs in v.walk("/"):
                    for e in v.listdir(d):
                        paths.append(e.path)
                        if len(paths) > 20000:
                            raise AssertionError("walk does not end")

            def attempt(fn, *a, **k):
                try:
                    fn(*a, **k)
                except FatxError:
                    pass

            attempt(walk)
            attempt(v.check)
            for p in paths[:60]:
                attempt(v.stat, p)
                attempt(v.read, p, 0, 1 << 16)
            attempt(v.extract, "/", out)
            for p in rng.sample(paths, min(6, len(paths))):
                attempt(v.write_at, p, rng.randint(0, 3000), b"w" * 900)
                attempt(v.truncate, p, rng.randint(0, 3000))
                attempt(v.rename, p, "/renamed")
                attempt(v.remove, p, recursive=True)
            attempt(v.mkdir, "/newdir")
            attempt(v.create, "/newdir/f")
            attempt(v.write_at, "/newdir/f", 0, b"n" * 3000)
            attempt(v.check)
            attempt(v.flush)

    def test_random_corruption(self):
        base = make_image("corrupt-base", self.SIZE, self.BPC)
        rng = random.Random(SEED)
        with BlockIO(base, writable=True) as io:
            v = Volume(io, OFF, self.SIZE)
            for d in ("/a", "/a/b", "/a/b/c", "/d"):
                v.mkdir(d)
                for i in range(12):
                    v.create(f"{d}/f{i}")
                    v.write_at(f"{d}/f{i}", 0, rng.randbytes(rng.randint(0, 2500)))
            v.flush()
        clean = Path(base).read_bytes()
        clusters = Report(base, self.SIZE).volume["total"]
        fat = OFF + 0x1000
        data = OFF + self.SIZE - clusters * self.BPC
        data -= (data - OFF) % 0x1000
        # Clusters holding dirents: recognisable by 'f<digit>' name padding.
        dirents = [o for o in range(data, OFF + self.SIZE, 64)
                   if 1 <= clean[o] <= 3 and clean[o + 10:o + 40] == b"\xff" * 30]
        self.assertGreater(len(dirents), 40)
        path = os.path.join(TMP, "corrupt")

        def on_alarm(*_):
            raise Hang

        previous = signal.signal(signal.SIGALRM, on_alarm)
        try:
            for n in range(int(1500 * SCALE)):
                r = random.Random(SEED * 100000 + n)
                buf = bytearray(clean)
                notes = []
                for _ in range(r.choice([1, 1, 2, 5, 30])):
                    kind = r.choice(["super", "fat", "fat", "dirent", "dirent", "any"])
                    if kind == "super":
                        o, val = OFF + r.randrange(20), r.randbytes(1)
                    elif kind == "fat":
                        o = fat + 2 * r.randint(0, clusters)
                        val = struct.pack("<H", r.choice([r.randint(1, 200), 0, 1, 0xFFF7,
                                                          0xFFFF, r.randrange(65536)]))
                    elif kind == "dirent":
                        o = r.choice(dirents) + r.choice([0, 1, 2, 3, r.randrange(44, 64), 44, 48])
                        val = r.choice([r.randbytes(1), struct.pack("<I", r.randint(0, 200)),
                                        b"\xff\xff\xff\xff", b"/", b"\0"])
                    else:
                        o, val = OFF + r.randrange(self.SIZE - 8), r.randbytes(r.randint(1, 8))
                    buf[o:o + len(val)] = val
                    notes.append((kind, hex(o - OFF), val.hex()))
                Path(path).write_bytes(buf)
                Report(path, self.SIZE)  # the checker must survive as well
                signal.alarm(20)
                try:
                    self.exercise(path, r)
                except Hang:
                    self.fail(f"hang, n={n}, damage {notes}")
                except Exception as e:
                    raise AssertionError(f"n={n}, damage {notes}: {type(e).__name__}: {e}") from e
                finally:
                    signal.alarm(0)
                after = Path(path).read_bytes()
                self.assertEqual((after[:OFF], after[OFF + self.SIZE:]),
                                 (clean[:OFF], clean[OFF + self.SIZE:]),
                                 f"n={n}: wrote outside the volume, damage {notes}")
        finally:
            signal.signal(signal.SIGALRM, previous)


class CheckerHasTeeth(unittest.TestCase):
    """Hand-built image and deliberate damage: no engine involved."""

    SIZE = 100 * 512 + 0x2000
    DATA = 0x2000

    def image(self):
        b = bytearray(OFF + self.SIZE)
        v = bytearray(self.SIZE)
        v[:0x1000] = b"FATX" + struct.pack("<III", 7, 1, 1) + b"\0\0" + b"\xff" * (0x1000 - 18)
        fat = [0xFFF8, 0xFFFF, 0xFFFF, 4, 0xFFFF]  # root, dir, two-cluster file
        struct.pack_into("<5H", v, 0x1000, *fat)
        v[self.DATA:self.DATA + 1024] = b"\xff" * 1024
        v[self.DATA + 1024:self.DATA + 1624] = b"q" * 600
        self.dirent(v, 0, b"dir", 0x10, 2, 0)
        self.dirent(v, 1, b"file", 0, 3, 600)
        b[OFF:] = v
        return b

    def dirent(self, v, i, name, attr, first, size):
        struct.pack_into("<BB42sII", v, self.DATA + i * 64, len(name), attr,
                         name.ljust(42, b"\xff"), first, size)
        v[self.DATA + i * 64 + 52:self.DATA + i * 64 + 64] = bytes(12)

    def report(self, img):
        path = os.path.join(TMP, "teeth")
        Path(path).write_bytes(img)
        return Report(path, self.SIZE)

    def test_clean(self):
        r = self.report(self.image())
        self.assertEqual(r.problems, [])
        self.assertEqual(r.files["/file"]["hash"], digest(b"q" * 600))
        self.assertEqual(set(r.dirs), {"/dir"})
        self.assertEqual(r.volume["free"], r.volume["total"] - 4)

    def test_damage(self):
        fat, ent = OFF + 0x1000, OFF + self.DATA
        cases = [
            ("SUPER", OFF, b"X"), ("SUPER", OFF + 8, b"\3"), ("SUPER", OFF + 0x800, b"\0"),
            ("FAT", fat, b"\0\0"), ("FAT", fat + 20, b"\x00\x70"), ("FAT", fat + 0xF00, b"\1"),
            ("LEAK", fat + 20, b"\xff\xff"), ("CHAIN", fat + 6, b"\0\0"),
            ("CHAIN", fat + 6, b"\xf7\xff"), ("CROSS", fat + 6, b"\3\0"),
            ("CROSS", fat + 6, b"\2\0"), ("SIZE", fat + 6, b"\xff\xff"),
            ("LONG", ent + 64 + 48, b"\1\0"), ("SIZE", ent + 64 + 48, b"\1\5"),
            ("SIZE", ent + 48, b"\1"), ("CROSS", ent + 44, b"\1"), ("CHAIN", ent + 44, b"\0"),
            ("NAME", ent + 66, b"*"), ("PAD", ent + 64 + 20, b"\0"), ("ATTR", ent + 65, b"\x40"),
            ("DATE", ent + 64 + 52, b"\xff\xff\xff\xff"), ("DIRENT", ent + 64, b"\x2b"),
        ]
        for cls, off, val in cases:
            with self.subTest(cls=cls, off=hex(off - OFF)):
                img = self.image()
                img[off:off + len(val)] = val
                self.assertIn(cls, self.report(img).classes)

    def test_duplicate_name(self):
        img = self.image()
        v = img[OFF:]
        self.dirent(v, 2, b"FILE", 0, 0, 0)
        img[OFF:] = v
        self.assertEqual(self.report(img).classes, {"DUP"})


if __name__ == "__main__":
    unittest.main()
