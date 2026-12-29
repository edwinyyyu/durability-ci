"""What the SQLite vector store writes around a save, and what a restart finds.

The store commits an operation to SQLite, saves the index, and then commits the
trim: from then on the operation's vector is in the saved index alone. The index
is written through `index_persistence.py`, a copy of the helper in MemMachine
pull request 1460.

`Workload.run` calls `step(label)` after each stage, so that a harness can copy
the disk there. `verdict` opens what a copy holds, as a restarted store would.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import index_persistence

INDEX_BYTES = int(os.environ.get("INDEX_BYTES", 256 * 1024))
FULL_FLUSH = ", fullfsync on"
# A protocol's name can end with a SQLite setting, such as ", set journal_mode=PERSIST".
SETTING = ", set "


def _split(protocol: str) -> tuple[str, str, bool]:
    """The protocol's name, its SQLite setting if it has one, and whether fullfsync is on."""
    full = protocol.endswith(FULL_FLUSH)
    name, _, setting = protocol.removesuffix(FULL_FLUSH).partition(SETTING)
    return name, setting, full


def payload(label: str, size: int = INDEX_BYTES) -> bytes:
    return random.Random(label).randbytes(size)


# The turbovec protocols: how turbovec saves, then who flushes.
IN_PLACE, REWRITE = "turbovec saves in place", "turbovec rewrites its file"
STORE_FLUSH = ", the store flushes"
DISTURBED = ", another writer flushes first"
TURBOVEC_PROTOCOLS = [kind + rest for kind in (IN_PLACE, REWRITE) for rest in ("", DISTURBED, STORE_FLUSH + DISTURBED)]
TURBOVEC_RETURNED = "turbovec's save returned"
# The same index in numbered files with spare room at their end, so that a save
# in place never makes the file grow, and a whole save never replaces a file.
FILL, NEXT = "turbovec fills spare room in place", "turbovec moves to a new numbered file"
SPARE_PROTOCOLS = [kind + rest for kind in (FILL, NEXT) for rest in ("", DISTURBED)]
_SPARE_BYTES = 32 * 1024
# A partition's first save, which creates the directory that holds its index.
FIRST, TURBOVEC_FIRST = "first save in a partition directory", "turbovec's first save in a partition directory"
UNFLUSHED = ", its creation not flushed"
FIRST_PROTOCOLS = [kind + rest for kind in (FIRST, TURBOVEC_FIRST) for rest in ("", DISTURBED, UNFLUSHED)]
_DIMENSIONS, _VECTORS = 16, 4000


def _turbovec_add(index, seed: int, first_key: int, count: int) -> None:
    import numpy

    vectors = numpy.random.default_rng(seed).standard_normal((count, _DIMENSIONS)).astype(numpy.float32)
    vectors /= numpy.linalg.norm(vectors, axis=1, keepdims=True)
    index.add_with_ids(vectors, numpy.arange(first_key, first_key + count, dtype=numpy.uint64))


def _turbovec_old():
    from turbovec import IdMapIndex

    index = IdMapIndex(_DIMENSIONS, 4)
    _turbovec_add(index, 1, 0, _VECTORS)
    return index


def _turbovec_change(index, protocol: str) -> None:
    """Add and remove vectors. Enough removals make turbovec rewrite the file."""
    _turbovec_add(index, 2, 10 * _VECTORS, 200)
    for key in random.Random(3).sample(range(_VECTORS), 2000 if protocol.startswith(REWRITE) else 20):
        index.remove(key)


def _turbovec_digest(index) -> str:
    return hashlib.sha256(index.to_bytes()).hexdigest()


@functools.cache
def _turbovec_digests(protocol: str) -> dict[str, str]:
    index = _turbovec_old()
    old = _turbovec_digest(index)
    _turbovec_change(index, protocol)
    return {old: "old", _turbovec_digest(index): "new"}


def _turbovec_content(path: Path, protocol: str) -> str:
    """Whether the index that turbovec loads is exactly the old or the new one."""
    from turbovec import IdMapIndex

    try:
        if not path.exists():
            return "missing"
        index = IdMapIndex.load(str(path))
    except BaseException as error:  # a panic in turbovec is not an Exception
        return f"does not load ({type(error).__name__}: {str(error)[:70]})"
    return _turbovec_digests(protocol).get(_turbovec_digest(index), f"loads with other content ({len(index)} vectors)")


def _sync_numbered(index, path: Path) -> None:
    """Write the whole index to a new file and give it spare room, all before anything points at it."""
    index.sync(str(path))
    with open(path, "ab") as stream:
        stream.write(bytes(_SPARE_BYTES))
    index_persistence.flush_index_file(path)


class Workload:
    """The files of one run, named after `name`, under `root`."""

    def __init__(self, root: Path, name: str) -> None:
        self.index = root / "index" / f"{name}.idx"
        self.numbered = [root / "index" / f"{name}.{number}.idx" for number in (0, 1)]
        self.aside = root / "index" / f"{name}.old"
        self.turbovec = root / "index" / f"{name}.tv"
        self.fresh = root / f"{name}.fresh" / "inner"
        self.partition_index = root / "index" / f"{name}.partition" / "index"
        self.database = root / "databases" / f"{name}.db"
        self.other = root / "elsewhere" / "other.bin"
        self.name = name
        self.full_flush, self.setting = False, ""

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database)
        if self.setting:
            connection.execute(f"PRAGMA {self.setting}").fetchall()
        if self.full_flush:
            connection.execute("PRAGMA fullfsync = ON")
        return connection

    def create(self, protocol: str = "") -> None:
        _, self.setting, _ = _split(protocol)
        for directory in (self.index.parent, self.database.parent, self.other.parent):
            directory.mkdir(parents=True, exist_ok=True)
        if _split(protocol)[0] in SPARE_PROTOCOLS:
            _sync_numbered(_turbovec_old(), self.numbered[0])
        elif protocol.startswith("turbovec"):
            _turbovec_old().sync(str(self.turbovec))
        else:
            self.index.write_bytes(payload(self.name + ":old"))
            self.numbered[0].write_bytes(payload(self.name + ":old"))
        if not self.other.exists():
            self.other.write_bytes(payload("other", 4096))
        connection = self._connect()
        connection.execute(
            "CREATE TABLE state (operation TEXT, pending INTEGER, current INTEGER)"
        )
        connection.execute("CREATE TABLE filler (id INTEGER PRIMARY KEY, data BLOB)")
        connection.execute("INSERT INTO state VALUES ('old', 0, 0)")
        self._fill(connection, "old")
        connection.commit()
        connection.close()

    def _fill(self, connection: sqlite3.Connection, label: str) -> None:
        connection.executemany(
            "INSERT INTO filler (data) VALUES (?)",
            [(payload(f"{self.name}{label}{number}", 4096),) for number in range(8)],
        )

    def _commit(self, connection: sqlite3.Connection, change: str) -> None:
        connection.execute(f"UPDATE state SET {change}")
        self._fill(connection, change)
        connection.commit()

    def rewrite_and_flush_other(self) -> None:
        """What a save or commit of another partition does to the same volume."""
        with open(self.other, "r+b") as other:
            other.write(payload(self.name + "other", 4096))
            other.flush()
            index_persistence._fsync(other.fileno())

    def run(self, protocol: str, step) -> None:
        """Run `protocol`. With `FULL_FLUSH` after its name, SQLite flushes with F_FULLFSYNC on macOS."""
        name, self.setting, self.full_flush = _split(protocol)
        if name in FIRST_PROTOCOLS:
            self._save_first(step, name)
            return
        if name in SPARE_PROTOCOLS:
            self._save_spare(step, name)
            return
        if name in TURBOVEC_PROTOCOLS:
            self._save_turbovec(step, name)
            return
        {
            "publish": self._publish,
            "publish in a new directory": self._publish_in_new_directory,
            "publish without the flush after the rename": self._publish_unflushed_rename,
            "publish without the flush before the rename": self._publish_unflushed_data,
            "SQLite commits only": self._commits,
            "save with a flushed rename": self._save_renamed,
            "save with a flushed rename, another writer flushes between them": self._save_renamed_disturbed,
            "save into a numbered file": self._save_numbered,
            "save with a flushed rename, file then directory": self._save_file_then_directory,
            "save with a flushed rename, directory then file": self._save_directory_then_file,
            "publish in a new directory, its creation not flushed": self._publish_in_unflushed_directory,
            "save holding the old index open": self._save_holding_old,
            "save with the old index set aside": self._save_old_set_aside,
            "save into a numbered file, another writer flushes first": self._save_numbered_disturbed,
        }[name](step)

    def _publish(self, step, before_rename_flush=lambda: None, index: Path | None = None) -> None:
        index = index or self.index
        with _steps_in_helper(step, before_rename_flush):
            with index_persistence.index_file_replacement(index) as temp:
                temp.write_bytes(payload(self.name + ":new"))
        step("published")

    def _publish_in_new_directory(self, step) -> None:
        index_persistence.create_index_directory(self.fresh)
        self._publish(step, index=self.fresh / "i.idx")

    def _publish_in_unflushed_directory(self, step) -> None:
        self.fresh.mkdir(parents=True)
        self._publish(step, index=self.fresh / "i.idx")

    def _publish_unflushed_rename(self, step) -> None:
        temp = self.index.with_suffix(".tmp")
        with open(temp, "wb") as stream:
            stream.write(payload(self.name + ":new"))
            stream.flush()
            index_persistence._fsync(stream.fileno())
        temp.replace(self.index)
        step("renamed, not flushed")

    def _publish_unflushed_data(self, step) -> None:
        temp = self.index.with_suffix(".tmp")
        temp.write_bytes(payload(self.name + ":new"))
        temp.replace(self.index)
        step("renamed, data not flushed")
        self.rewrite_and_flush_other()
        step("renamed, data not flushed, another file flushed")

    def _commits(self, step) -> None:
        connection = self._connect()
        self._commit(connection, "operation = 'new', pending = 1")
        step("operation committed")
        self.rewrite_and_flush_other()
        step("operation committed, another file flushed")
        connection.close()

    def _save_renamed(self, step, before_rename_flush=lambda: None) -> None:
        connection = self._connect()
        self._commit(connection, "operation = 'new', pending = 1")
        step("operation committed")
        self._publish(step, before_rename_flush)
        self._commit(connection, "pending = 0")
        step("log trimmed")
        # SQLite leaves the deletion of its journal, which is the commit, unflushed.
        # A later transaction flushes it, so that the trim is on the disk.
        self._commit(connection, "pending = pending")
        step("log trimmed, another transaction committed")
        connection.close()

    def _save_renamed_disturbed(self, step) -> None:
        self._save_renamed(step, self.rewrite_and_flush_other)

    # Three ways to keep the old index on the disk until the new one is safe. In
    # each, another writer flushes a file at the moment that damages a rename
    # over the old index on FAT32 and exFAT.

    def _save_holding_old(self, step) -> None:
        """Linux and macOS: an open file keeps its blocks after a rename over it."""
        with open(self.index, "rb"), _both_flushed(self.index, file_first=True):
            self._save_renamed(step, self.rewrite_and_flush_other)

    def _save_old_set_aside(self, step) -> None:
        connection = self._connect()
        self._commit(connection, "operation = 'new', pending = 1")
        step("operation committed")
        temp = self.index.with_suffix(".tmp")
        with open(temp, "wb") as stream:
            stream.write(payload(self.name + ":new"))
            stream.flush()
            index_persistence._fsync(stream.fileno())
        step("temp file flushed")
        self.index.rename(self.aside)
        self.rewrite_and_flush_other()
        step("old index set aside")
        temp.rename(self.index)
        self.rewrite_and_flush_other()
        step("renamed")
        index_persistence._flush_path(self.index)
        if sys.platform != "win32":
            index_persistence._flush_path(self.index.parent)
        step("published")
        self._commit(connection, "pending = 0")
        step("log trimmed")
        self.aside.unlink()
        self.rewrite_and_flush_other()
        step("old index deleted")
        connection.close()

    def _save_numbered_disturbed(self, step) -> None:
        connection = self._connect()
        self._commit(connection, "operation = 'new', pending = 1")
        step("operation committed")
        with open(self.numbered[1], "wb") as stream:
            stream.write(payload(self.name + ":new"))
            stream.flush()
            self.rewrite_and_flush_other()
            step("numbered file written")
            index_persistence._fsync(stream.fileno())
        if sys.platform != "win32":
            index_persistence._flush_path(self.numbered[1].parent)
        self.rewrite_and_flush_other()
        step("published")
        self._commit(connection, "pending = 0, current = 1")
        step("log trimmed")
        self.numbered[0].unlink()
        self.rewrite_and_flush_other()
        step("old index deleted")
        connection.close()

    def _save_first(self, step, protocol: str) -> None:
        connection = self._connect()
        self._commit(connection, "operation = 'new', pending = 1")
        step("operation committed")
        if UNFLUSHED in protocol:
            self.partition_index.parent.mkdir()
        else:
            index_persistence.prepare_partition_index_directory(self.partition_index)
        step("directory ready")
        disturb = self.rewrite_and_flush_other if DISTURBED in protocol else lambda: None
        if protocol.startswith(TURBOVEC_FIRST):
            if DISTURBED in protocol:
                os.environ["CRASH_OTHER"] = str(self.other)  # read by crash_shim.c, where it is loaded
            try:
                _turbovec_old().sync(str(self.partition_index))
            finally:
                os.environ.pop("CRASH_OTHER", None)
            disturb()
            step(TURBOVEC_RETURNED)
            index_persistence.flush_index_file(self.partition_index)
            step("published")
        else:
            self._publish(step, disturb, index=self.partition_index)
        self._commit(connection, "pending = 0")
        step("log trimmed")
        self._commit(connection, "pending = pending")
        step("log trimmed, another transaction committed")
        connection.close()

    def _save_turbovec(self, step, protocol: str) -> None:
        """A save by turbovec itself, as in pull request 2045, whose store then flushes the file and its name."""
        from turbovec import IdMapIndex

        index = IdMapIndex.load(str(self.turbovec))
        _turbovec_change(index, protocol)
        connection = self._connect()
        self._commit(connection, "operation = 'new', pending = 1")
        step("operation committed")
        superblock = self.turbovec.read_bytes()[:64]
        if DISTURBED in protocol:
            os.environ["CRASH_OTHER"] = str(self.other)  # read by crash_shim.c, where it is loaded
        try:
            index.sync(str(self.turbovec))
        finally:
            os.environ.pop("CRASH_OTHER", None)
        # Each rewrite draws a new random number into the start of the file.
        rewritten = self.turbovec.read_bytes()[:64] != superblock
        assert rewritten == protocol.startswith(REWRITE), f"{protocol}: rewritten is {rewritten}"
        if DISTURBED in protocol:
            self.rewrite_and_flush_other()
        step(TURBOVEC_RETURNED)
        if STORE_FLUSH in protocol:
            index_persistence.flush_index_file(self.turbovec)
            step("published")
        self._commit(connection, "pending = 0")
        step("log trimmed")
        self._commit(connection, "pending = pending")
        step("log trimmed, another transaction committed")
        connection.close()

    def _save_spare(self, step, protocol: str) -> None:
        from turbovec import IdMapIndex

        old, new = self.numbered
        index = IdMapIndex.load(str(old))
        _turbovec_change(index, protocol)
        connection = self._connect()
        self._commit(connection, "operation = 'new', pending = 1")
        step("operation committed")
        size = old.stat().st_size
        if DISTURBED in protocol:
            os.environ["CRASH_OTHER"] = str(self.other)
        try:
            if protocol.startswith(NEXT):
                _sync_numbered(index, new)
            else:
                index.sync(str(old))
                index_persistence.flush_index_file(old)
                assert old.stat().st_size == size, "the file grew"
        finally:
            os.environ.pop("CRASH_OTHER", None)
        if DISTURBED in protocol:
            self.rewrite_and_flush_other()
        step("published")
        self._commit(connection, "pending = 0" + (", current = 1" if protocol.startswith(NEXT) else ""))
        step("log trimmed")
        if protocol.startswith(NEXT):
            old.unlink()
        if DISTURBED in protocol:
            self.rewrite_and_flush_other()
        self._commit(connection, "pending = pending")
        step("log trimmed, another transaction committed")
        connection.close()

    def _save_file_then_directory(self, step) -> None:
        with _both_flushed(self.index, file_first=True):
            self._save_renamed(step)

    def _save_directory_then_file(self, step) -> None:
        with _both_flushed(self.index, file_first=False):
            self._save_renamed(step)

    def _save_numbered(self, step) -> None:
        connection = self._connect()
        self._commit(connection, "operation = 'new', pending = 1")
        step("operation committed")
        with open(self.numbered[1], "wb") as stream:
            stream.write(payload(self.name + ":new"))
            stream.flush()
            index_persistence._fsync(stream.fileno())
        step("numbered file flushed")
        if sys.platform != "win32":
            index_persistence._flush_path(self.numbered[1].parent)
        step("published")
        self._commit(connection, "pending = 0, current = 1")
        step("log trimmed")
        # SQLite leaves the deletion of its journal, which is the commit, unflushed.
        # A later transaction flushes it, so that the trim is on the disk.
        self._commit(connection, "pending = pending")
        step("log trimmed, another transaction committed")
        connection.close()


@contextmanager
def _both_flushed(index: Path, file_first: bool):
    """Make the helper flush the renamed file beside its directory, not the directory alone."""
    real = index_persistence._flush_path

    def flush_both(path: Path) -> None:
        for each in (index, path) if file_first else (path, index):
            real(each)

    index_persistence._flush_path = flush_both
    try:
        yield
    finally:
        index_persistence._flush_path = real


@contextmanager
def _steps_in_helper(step, before_rename_flush):
    """Call `step` around the helper's two flushes, which run in the real helper."""
    real, calls = index_persistence._fsync, []

    def stepping(fd: int) -> None:
        calls.append(fd)
        if len(calls) == 2:
            index_persistence._fsync = real
            before_rename_flush()
            step("renamed")
        real(fd)
        if len(calls) == 1:
            step("temp file flushed")

    index_persistence._fsync = stepping
    try:
        yield
    finally:
        index_persistence._fsync = real


# SQLite keeps state in a process for the files it has open there, so each look
# at a copy opens the database in a process of its own, as a restart would.
_OPEN = """
import json, sqlite3, sys
try:
    connection = sqlite3.connect(sys.argv[1])
    state = connection.execute("SELECT * FROM state").fetchone()
    check = connection.execute("PRAGMA integrity_check").fetchone()[0]
    connection.close()
    print(json.dumps({"state": state, "check": check}))
except sqlite3.Error as error:
    print(json.dumps({"error": f"{error} [{getattr(error, 'sqlite_errorname', '')}]"}))
"""


def _open(database: Path) -> dict:
    result = subprocess.run([sys.executable, "-c", _OPEN, str(database)], capture_output=True, text=True, check=False)
    if result.returncode:
        return {"error": f"the process ended with {result.returncode}"}
    return json.loads(result.stdout)


def _side_file(path: Path) -> str:
    try:
        return f"{path.suffix}: {len(path.read_bytes())} bytes"
    except FileNotFoundError:
        return f"{path.suffix}: none"
    except OSError as error:
        return f"{path.suffix}: unreadable ({error.errno})"


def _content(path: Path, name: str) -> str:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return "missing"
    except OSError as error:
        return f"unreadable ({type(error).__name__} {error.errno})"
    for label in ("old", "new"):
        if data == payload(f"{name}:{label}"):
            return label
    if not data:
        return "empty"
    return "zeros" if data.count(0) == len(data) else "other bytes"


def verdict(root: Path, name: str, protocol: str) -> str:
    """What a restarted store finds. Starts with "ok" if nothing is lost or unusable."""
    run, (protocol, _, _) = Workload(root, name), _split(protocol)
    if protocol.startswith("publish"):
        path = run.fresh / "i.idx" if "new directory" in protocol else run.index
        return f"index {_content(path, name)}"
    journal = Path(f"{run.database}-journal")
    journal_note = "no journal"
    try:
        if journal.exists():
            journal_note = f"journal of {len(journal.read_bytes())} bytes"
    except OSError as error:
        journal_note = f"journal unreadable ({type(error).__name__} {error.errno})"
    sides = " ".join(_side_file(Path(f"{run.database}{end}")) for end in ("-wal", "-shm"))
    opened = _open(run.database)
    if "error" in opened:
        again, note = _open(run.database), f"{opened['error']}; {journal_note}; {sides}"
        if "error" not in again:
            return f"DATABASE opens at the second try only: {note}"
        try:
            Path(f"{run.database}-shm").unlink(missing_ok=True)
        except OSError as error:
            return f"DATABASE does not open, and -shm cannot be deleted ({error.strerror}): {note}"
        rebuilt = _open(run.database)
        if "error" not in rebuilt:
            return f"DATABASE opens once its -shm file is deleted, with {rebuilt['state']}: {note}"
        return f"DATABASE does not open: {note}"
    (operation, pending, current), check = opened["state"], opened["check"]
    if check != "ok":
        return f"DATABASE corrupt: {check[:60]}; {journal_note}"
    state = f"operation {operation}, {'in the log' if pending else 'not in the log'}"
    if protocol == "SQLite commits only":
        return f"ok: {state}"
    if protocol in FIRST_PROTOCOLS:
        if protocol.startswith(TURBOVEC_FIRST):
            # The index that the first save writes is the one other sequences call old.
            content = {"old": "new"}.get(found := _turbovec_content(run.partition_index, IN_PLACE), found)
        else:
            content = _content(run.partition_index, name)
        if content == "missing" and (operation == "old" or pending):
            return f"ok: no index yet; {state}"  # the store starts empty and replays its log
        if content != "new":
            return f"INDEX unusable: {content}; {state}"
        return f"ok: index new; {state}"
    if protocol in SPARE_PROTOCOLS:
        content = _turbovec_content(run.numbered[current], protocol)
    elif protocol.startswith("turbovec"):
        content = _turbovec_content(run.turbovec, protocol)
    else:
        content = _content(run.numbered[current] if "numbered" in protocol else run.index, name)
    if "set aside" in protocol and content not in ("old", "new"):
        for other in (run.aside, run.index.with_suffix(".tmp")):  # what a load would fall back to
            if (content := _content(other, name)) in ("old", "new"):
                break
    if content not in ("old", "new"):
        return f"INDEX unusable: {content}; {state}"
    if operation == "new" and not pending and content == "old":
        return f"VECTOR lost: index {content}; {state}"
    return f"ok: index {content}; {state}"
