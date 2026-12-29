"""Simulated power loss on a Windows volume.

A power cut keeps what the file system has written to the disk and loses
everything it still holds in memory. This script reproduces that without
cutting power:

1. A file system is created on a small virtual disk.
2. One sequence of file operations runs (a case).
3. Straight after the sequence, every block of the virtual disk is read
   through the raw disk device, which sits below the file system and its
   cache. That copy is what a power cut at that instant would leave.
4. Later, each copy is attached as a disk of its own. Windows mounts it
   as it would after a crash (NTFS replays its log) and the script looks
   at which files are there and what they hold.

Every case with a flush has a control without one. A control that shows
the loss proves the copy can see a loss.

The copy holds every write the file system issued before the read
finished. It cannot tell whether a physical drive would have honored the
flush command, and a write issued in the instant after the sequence can
make a copy look better than the worst case; the controls bound that.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
import time
import zlib
from pathlib import Path

import workload

DISK_MEBIBYTES = 64
DISK_BYTES = DISK_MEBIBYTES * 1024 * 1024
FOOTER_BYTES = 512
PAYLOAD_BYTES = 256 * 1024
WORK = r"C:\crashsim"
BASE_VHD = WORK + r"\base.vhd"
SNAPSHOT_VHD = WORK + r"\snapshot.vhd"
LETTER = "T"
SNAPSHOT_LETTER = "S"
DIRECTORY = LETTER + r":\index"
ELSEWHERE = LETTER + r":\elsewhere"
DATABASES = LETTER + r":\databases"

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
SHARE_ALL = 0x1 | 0x2 | 0x4
CREATE_ALWAYS = 2
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
MOVEFILE_REPLACE_EXISTING = 0x1
MOVEFILE_WRITE_THROUGH = 0x8
FILE_BEGIN = 0
INVALID_HANDLE = wt.HANDLE(-1).value

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileW.argtypes = [
    wt.LPCWSTR,
    wt.DWORD,
    wt.DWORD,
    wt.LPVOID,
    wt.DWORD,
    wt.DWORD,
    wt.HANDLE,
]
k32.CreateFileW.restype = wt.HANDLE
k32.WriteFile.argtypes = [
    wt.HANDLE,
    wt.LPCVOID,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
    wt.LPVOID,
]
k32.WriteFile.restype = wt.BOOL
k32.ReadFile.argtypes = [
    wt.HANDLE,
    wt.LPVOID,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
    wt.LPVOID,
]
k32.ReadFile.restype = wt.BOOL
k32.FlushFileBuffers.argtypes = [wt.HANDLE]
k32.FlushFileBuffers.restype = wt.BOOL
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.CloseHandle.restype = wt.BOOL
k32.MoveFileExW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, wt.DWORD]
k32.MoveFileExW.restype = wt.BOOL
k32.SetFilePointerEx.argtypes = [
    wt.HANDLE,
    ctypes.c_longlong,
    ctypes.POINTER(ctypes.c_longlong),
    wt.DWORD,
]
k32.SetFilePointerEx.restype = wt.BOOL
msvcrt = ctypes.CDLL("msvcrt")
msvcrt.memcmp.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
msvcrt.memcmp.restype = ctypes.c_int


def _check(ok: object, what: str) -> None:
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error(), what)


def open_handle(
    path: str,
    *,
    disposition: int,
    access: int = GENERIC_READ | GENERIC_WRITE,
    flags: int = FILE_ATTRIBUTE_NORMAL,
) -> int:
    handle = k32.CreateFileW(path, access, SHARE_ALL, None, disposition, flags, None)
    if handle is None or handle == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error(), f"CreateFileW {path}")
    return handle


def write_all(handle: int, data: bytes) -> None:
    written = wt.DWORD(0)
    _check(k32.WriteFile(handle, data, len(data), ctypes.byref(written), None), "WriteFile")
    if written.value != len(data):
        raise OSError(f"short write: {written.value} of {len(data)}")


def flush(handle: int) -> None:
    _check(k32.FlushFileBuffers(handle), "FlushFileBuffers")


def close(handle: int) -> None:
    _check(k32.CloseHandle(handle), "CloseHandle")


def rename(source: str, target: str, flags: int = MOVEFILE_REPLACE_EXISTING) -> None:
    _check(k32.MoveFileExW(source, target, flags), f"MoveFileExW {source} -> {target}")


def payload(label: str) -> bytes:
    """Recognizable bytes that differ for every label."""
    block = hashlib.sha256(label.encode()).digest()
    return (block * (PAYLOAD_BYTES // len(block) + 1))[:PAYLOAD_BYTES]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def powershell(script: str) -> str:
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"powershell failed ({result.returncode}):\n{script}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result.stdout


def field(output: str, name: str) -> str:
    for line in output.splitlines():
        if line.startswith(name + "="):
            return line[len(name) + 1 :].strip()
    raise RuntimeError(f"no {name}= line in:\n{output}")


def create_base_disk(file_system: str) -> tuple[int, bytes]:
    """Create, attach, and format the virtual disk. Return its disk number and VHD footer."""
    os.makedirs(WORK, exist_ok=True)
    script_path = WORK + r"\create.txt"
    with open(script_path, "w") as script:
        script.write(f'create vdisk file="{BASE_VHD}" maximum={DISK_MEBIBYTES} type=fixed\n')
    created = subprocess.run(
        ["diskpart", "/s", script_path], capture_output=True, text=True, check=False
    )
    print(created.stdout)
    if created.returncode != 0 or not os.path.exists(BASE_VHD):
        raise RuntimeError(f"diskpart create vdisk failed:\n{created.stdout}\n{created.stderr}")
    size = os.path.getsize(BASE_VHD)
    if size != DISK_BYTES + FOOTER_BYTES:
        raise RuntimeError(f"unexpected VHD size {size}")
    with open(BASE_VHD, "rb") as vhd:
        vhd.seek(DISK_BYTES)
        footer = vhd.read(FOOTER_BYTES)
    if footer[:8] != b"conectix":
        raise RuntimeError("VHD footer not found where expected")
    output = powershell(
        f"""
        $ErrorActionPreference = 'Stop'
        $image = Mount-DiskImage -ImagePath '{BASE_VHD}' -PassThru
        $disk = $image | Get-Disk
        if ($disk.IsOffline) {{ Set-Disk -Number $disk.Number -IsOffline $false }}
        if ($disk.IsReadOnly) {{ Set-Disk -Number $disk.Number -IsReadOnly $false }}
        Initialize-Disk -Number $disk.Number -PartitionStyle MBR
        New-Partition -DiskNumber $disk.Number -UseMaximumSize -DriveLetter {LETTER} | Out-Null
        Format-Volume -DriveLetter {LETTER} -FileSystem {file_system} -Confirm:$false | Out-Null
        $disk = Get-Disk -Number $disk.Number
        Write-Output ("DISK=" + $disk.Number)
        Write-Output ("SIZE=" + $disk.Size)
        """
    )
    print(output)
    if int(field(output, "SIZE")) != DISK_BYTES:
        raise RuntimeError("virtual disk size differs from the VHD's data size")
    return int(field(output, "DISK")), footer


class Disk:
    """The raw device of the virtual disk, read below the file system."""

    def __init__(self, number: int) -> None:
        self._handle = open_handle(
            rf"\\.\PhysicalDrive{number}",
            disposition=OPEN_EXISTING,
            access=GENERIC_READ,
            flags=0,
        )
        self._buffer = ctypes.create_string_buffer(DISK_BYTES)
        self._second = ctypes.create_string_buffer(DISK_BYTES)

    def _read_into(self, buffer: ctypes.Array) -> None:
        _check(k32.SetFilePointerEx(self._handle, 0, None, FILE_BEGIN), "SetFilePointerEx")
        read = wt.DWORD(0)
        _check(
            k32.ReadFile(self._handle, buffer, DISK_BYTES, ctypes.byref(read), None),
            "ReadFile disk",
        )
        if read.value != DISK_BYTES:
            raise OSError(f"short disk read: {read.value}")

    def snapshot(self) -> tuple[bytes, dict]:
        """Return the disk's blocks, compressed, and how the copy went.

        The disk is read twice, back to back. If the two reads are
        identical, nothing was written while the first one ran, so the
        first is an exact image of one instant.
        """
        started = time.perf_counter()
        self._read_into(self._buffer)
        first_done = time.perf_counter()
        self._read_into(self._second)
        second_done = time.perf_counter()
        unchanged = msvcrt.memcmp(self._buffer, self._second, DISK_BYTES) == 0
        return zlib.compress(self._buffer.raw, 1), {
            "first_read_seconds": first_done - started,
            "both_reads_seconds": second_done - started,
            "unchanged_during_copy": unchanged,
        }

    def close(self) -> None:
        close(self._handle)


def flush_volume() -> None:
    """Make everything written so far durable, as a clean starting point."""
    handle = open_handle(rf"\\.\{LETTER}:", disposition=OPEN_EXISTING, flags=0)
    try:
        flush(handle)
    finally:
        close(handle)


# ---------------------------------------------------------------------------
# Cases. Each returns what to look for in the copy of the disk.
# ---------------------------------------------------------------------------


def _new_file(name: str) -> dict:
    return {"kind": "new_file", "path": name, "sha": digest(payload(name))}


def _replaced(name: str) -> dict:
    return {
        "kind": "rename",
        "target": name + ".idx",
        "temp": name + ".tmp",
        "old_sha": digest(payload(name + ":old")),
        "new_sha": digest(payload(name + ":new")),
    }


def _rewritten(name: str) -> dict:
    return {
        "kind": "rewrite",
        "path": name + ".dat",
        "old_sha": digest(payload(name + ":old")),
        "new_sha": digest(payload(name + ":new")),
    }


def _path(name: str) -> str:
    return DIRECTORY + "\\" + name


def case_new_file_flushed(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    handle = open_handle(_path(name), disposition=CREATE_ALWAYS)
    write_all(handle, payload(name))
    flush(handle)
    image, copy = disk.snapshot()
    close(handle)
    return _new_file(name), image, copy, {}


def case_new_file_not_flushed(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    handle = open_handle(_path(name), disposition=CREATE_ALWAYS)
    write_all(handle, payload(name))
    image, copy = disk.snapshot()
    close(handle)
    return _new_file(name), image, copy, {}


def case_other_handle_held(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """One handle creates the file and stays open; a second writes and closes; the first flushes."""
    holder = open_handle(_path(name), disposition=CREATE_ALWAYS)
    writer = open_handle(_path(name), disposition=CREATE_ALWAYS)
    write_all(writer, payload(name))
    close(writer)
    flush(holder)
    image, copy = disk.snapshot()
    close(holder)
    return _new_file(name), image, copy, {}


def case_other_handle_reopened(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """One handle writes and closes; a handle opened afterwards flushes."""
    writer = open_handle(_path(name), disposition=CREATE_ALWAYS)
    write_all(writer, payload(name))
    close(writer)
    later = open_handle(_path(name), disposition=OPEN_EXISTING)
    flush(later)
    image, copy = disk.snapshot()
    close(later)
    return _new_file(name), image, copy, {}


def _write_temp_and_rename(name: str, flags: int = MOVEFILE_REPLACE_EXISTING) -> None:
    temp = open_handle(_path(name + ".tmp"), disposition=CREATE_ALWAYS)
    write_all(temp, payload(name + ":new"))
    flush(temp)
    close(temp)
    rename(_path(name + ".tmp"), _path(name + ".idx"), flags)


def case_rename_not_flushed(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    _write_temp_and_rename(name)
    image, copy = disk.snapshot()
    return _replaced(name), image, copy, {}


def case_rename_then_flush_file(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    _write_temp_and_rename(name)
    handle = open_handle(_path(name + ".idx"), disposition=OPEN_EXISTING)
    flush(handle)
    image, copy = disk.snapshot()
    close(handle)
    return _replaced(name), image, copy, {}


def case_rename_write_through(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    _write_temp_and_rename(name, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)
    image, copy = disk.snapshot()
    return _replaced(name), image, copy, {}


def case_rename_then_flush_directory(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    _write_temp_and_rename(name)
    note: dict = {}
    try:
        handle = open_handle(
            DIRECTORY, disposition=OPEN_EXISTING, flags=FILE_FLAG_BACKUP_SEMANTICS
        )
    except OSError as error:
        note["directory_flush"] = f"open failed: {error}"
    else:
        try:
            flush(handle)
            note["directory_flush"] = "ok"
        except OSError as error:
            note["directory_flush"] = f"flush failed: {error}"
        finally:
            close(handle)
    image, copy = disk.snapshot()
    return _replaced(name), image, copy, note


def case_rename_then_flush_other_file(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """After the rename, an unrelated existing file on the volume is rewritten in place and flushed."""
    _write_temp_and_rename(name)
    other = open_handle(_path("other.db"), disposition=OPEN_EXISTING)
    write_all(other, payload(name + ":other")[:4096])
    flush(other)
    image, copy = disk.snapshot()
    close(other)
    return _replaced(name), image, copy, {}


def case_rename_then_flush_file_elsewhere(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """As above, but the unrelated file is in a different directory."""
    _write_temp_and_rename(name)
    other = open_handle(ELSEWHERE + "\\other.db", disposition=OPEN_EXISTING)
    write_all(other, payload(name + ":other")[:4096])
    flush(other)
    image, copy = disk.snapshot()
    close(other)
    return _replaced(name), image, copy, {}


def _rewrite_in_place(name: str) -> None:
    writer = open_handle(_path(name + ".dat"), disposition=OPEN_EXISTING)
    write_all(writer, payload(name + ":new"))
    close(writer)


def case_rewrite_not_flushed(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    _rewrite_in_place(name)
    image, copy = disk.snapshot()
    return _rewritten(name), image, copy, {}


def case_rewrite_flushed_by_other_handle(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """One handle overwrites an existing file in place and closes; a handle opened afterwards flushes."""
    _rewrite_in_place(name)
    later = open_handle(_path(name + ".dat"), disposition=OPEN_EXISTING)
    flush(later)
    image, copy = disk.snapshot()
    close(later)
    return _rewritten(name), image, copy, {}


def _write_unflushed_temp_and_rename(name: str) -> None:
    """As `_write_temp_and_rename`, but the temp file is not flushed before the rename."""
    temp = open_handle(_path(name + ".tmp"), disposition=CREATE_ALWAYS)
    write_all(temp, payload(name + ":new"))
    close(temp)
    rename(_path(name + ".tmp"), _path(name + ".idx"))


def case_unflushed_rename_nothing_after(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    _write_unflushed_temp_and_rename(name)
    image, copy = disk.snapshot()
    return _replaced(name), image, copy, {}


def case_unflushed_rename_then_flush_other_file(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """The renamed file's bytes were never flushed; an unrelated file in the directory is flushed."""
    _write_unflushed_temp_and_rename(name)
    other = open_handle(_path("other.db"), disposition=OPEN_EXISTING)
    write_all(other, payload(name + ":other")[:4096])
    flush(other)
    image, copy = disk.snapshot()
    close(other)
    return _replaced(name), image, copy, {}


def case_unflushed_rename_then_flush_file_elsewhere(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """As above, with the unrelated file in a different directory."""
    _write_unflushed_temp_and_rename(name)
    other = open_handle(ELSEWHERE + "\\other.db", disposition=OPEN_EXISTING)
    write_all(other, payload(name + ":other")[:4096])
    flush(other)
    image, copy = disk.snapshot()
    close(other)
    return _replaced(name), image, copy, {}


def case_unflushed_rename_then_flush_file(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    _write_unflushed_temp_and_rename(name)
    handle = open_handle(_path(name + ".idx"), disposition=OPEN_EXISTING)
    flush(handle)
    image, copy = disk.snapshot()
    close(handle)
    return _replaced(name), image, copy, {}


def _file_in_new_directories(name: str) -> tuple[str, dict]:
    """Create two nested directories and return a file path inside the deeper one."""
    relative = name + ".outer\\inner"
    os.makedirs(_path(relative))
    return _path(relative + "\\file"), {
        "kind": "new_file",
        "path": relative + "\\file",
        "sha": digest(payload(name)),
    }


def case_new_directories_file_not_flushed(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    path, expected = _file_in_new_directories(name)
    handle = open_handle(path, disposition=CREATE_ALWAYS)
    write_all(handle, payload(name))
    image, copy = disk.snapshot()
    close(handle)
    return expected, image, copy, {}


def case_new_directories_file_flushed(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """Two new nested directories, then a new file in the deeper one, written and flushed."""
    path, expected = _file_in_new_directories(name)
    handle = open_handle(path, disposition=CREATE_ALWAYS)
    write_all(handle, payload(name))
    flush(handle)
    image, copy = disk.snapshot()
    close(handle)
    return expected, image, copy, {}


# A SQLite database in its own directory, with the settings Python opens it
# with: a rollback journal that is deleted to commit, and synchronous=FULL.


def create_database(path: str) -> None:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE marker (value TEXT NOT NULL)")
    connection.execute("CREATE TABLE filler (id INTEGER PRIMARY KEY, data BLOB NOT NULL)")
    connection.execute("INSERT INTO marker VALUES ('old')")
    connection.executemany(
        "INSERT INTO filler (data) VALUES (?)", [(payload(f"{number}")[:4096],) for number in range(16)]
    )
    connection.commit()
    connection.close()


def commit_transaction(path: str, value: str) -> sqlite3.Connection:
    """Commit one transaction that changes existing pages and grows the file.

    The connection is returned open, since closing it could write more.
    """
    connection = sqlite3.connect(path)
    connection.execute("UPDATE marker SET value = ?", (value,))
    connection.executemany(
        "INSERT INTO filler (data) VALUES (?)", [(payload(f"{value}{number}")[:4096],) for number in range(8)]
    )
    connection.commit()
    return connection


def _database(name: str) -> dict:
    return {"kind": "database", "path": name + ".db"}


def case_commit(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    connection = commit_transaction(f"{DATABASES}\\{name}.db", "new")
    image, copy = disk.snapshot()
    connection.close()
    return _database(name), image, copy, {}


def _write_and_flush_new_file(path: str, label: str) -> None:
    handle = open_handle(path, disposition=CREATE_ALWAYS)
    write_all(handle, payload(label))
    flush(handle)
    close(handle)


def case_commit_then_new_file_elsewhere(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """The commit, then what a save into a new numbered index file does."""
    connection = commit_transaction(f"{DATABASES}\\{name}.db", "new")
    _write_and_flush_new_file(_path(name + ".1.idx"), name)
    image, copy = disk.snapshot()
    connection.close()
    return _database(name), image, copy, {}


def case_commit_then_rewrite_file_elsewhere(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """The commit, then what an index that is saved in place does."""
    connection = commit_transaction(f"{DATABASES}\\{name}.db", "new")
    other = open_handle(ELSEWHERE + "\\other.db", disposition=OPEN_EXISTING)
    write_all(other, payload(name + ":other")[:4096])
    flush(other)
    image, copy = disk.snapshot()
    close(other)
    connection.close()
    return _database(name), image, copy, {}


def case_commit_then_new_file_beside(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    connection = commit_transaction(f"{DATABASES}\\{name}.db", "new")
    _write_and_flush_new_file(f"{DATABASES}\\{name}.1.idx", name)
    image, copy = disk.snapshot()
    connection.close()
    return _database(name), image, copy, {}


def case_commit_new_file_elsewhere_commit(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
    """A whole numbered save: a commit, the new index file, and the commit that records it."""
    commit_transaction(f"{DATABASES}\\{name}.db", "before").close()
    _write_and_flush_new_file(_path(name + ".1.idx"), name)
    connection = commit_transaction(f"{DATABASES}\\{name}.db", "new")
    image, copy = disk.snapshot()
    connection.close()
    return _database(name), image, copy, {}


class Stop(Exception):
    pass


def protocol_case(protocol: str, at: str):
    """Run one of workload.py's protocols, which call the real helper, and copy the disk at step `at`."""

    def case(name: str, disk: Disk) -> tuple[dict, bytes, dict, dict]:
        copied = []

        def step(label: str) -> None:
            if label == at:
                copied.append(disk.snapshot())
                raise Stop

        try:
            workload.Workload(Path(LETTER + ":\\"), name).run(protocol, step)
        except Stop:
            pass
        (image, copy), = copied
        return {"kind": "protocol", "name": name, "protocol": protocol}, image, copy, {}

    return case


PUBLISHED = ["temp file flushed", "renamed", "published"]
TRIM_ON_DISK = "log trimmed, another transaction committed"
PROTOCOL_STEPS = [
    *(("publish", step) for step in PUBLISHED),
    ("publish in a new directory", "published"),
    ("SQLite commits only", "operation committed"),
    ("SQLite commits only", "operation committed, another file flushed"),
    *(("save with a flushed rename", step) for step in ["operation committed", *PUBLISHED, "log trimmed", TRIM_ON_DISK]),
    ("save with a flushed rename, another writer flushes between them", "renamed"),
    *(("save into a numbered file", step) for step in ["numbered file flushed", "log trimmed", TRIM_ON_DISK]),
    *(
        ("save with a flushed rename" + workload.SETTING + "journal_mode=WAL", step)
        for step in ["operation committed", *PUBLISHED, "log trimmed", TRIM_ON_DISK]
    ),
    ("save with a flushed rename, another writer flushes between them, set journal_mode=WAL", "renamed"),
    *(
        (protocol + workload.SETTING + "journal_mode=PERSIST", step)
        for protocol in workload.SPARE_PROTOCOLS
        for step in ["operation committed", "published", "log trimmed", "log trimmed, another transaction committed"]
    ),
    *(
        (protocol + workload.SETTING + "journal_mode=WAL", step)
        for protocol in workload.TURBOVEC_PROTOCOLS
        for step in [
            workload.TURBOVEC_RETURNED,
            *(["published"] if workload.STORE_FLUSH in protocol else []),
            "log trimmed",
            "log trimmed, another transaction committed",
        ]
    ),
    *(
        (protocol + setting, step)
        for protocol in workload.FIRST_PROTOCOLS
        for setting in ["", workload.SETTING + "journal_mode=WAL"]
        for step in ["directory ready", "published", "log trimmed", TRIM_ON_DISK]
    ),
    *(
        ("save with the old index set aside, set journal_mode=WAL", step)
        for step in ["old index set aside", "renamed", "published", "log trimmed", "old index deleted"]
    ),
    *(
        ("save into a numbered file, another writer flushes first, set journal_mode=WAL", step)
        for step in ["numbered file written", "published", "log trimmed", "old index deleted"]
    ),
    *(
        (protocol + workload.SETTING + setting, step)
        for setting in ["journal_mode=PERSIST", "journal_mode=TRUNCATE", "journal_mode=WAL", "synchronous=EXTRA"]
        for protocol, steps in {
            "SQLite commits only": ["operation committed", "operation committed, another file flushed"],
            "save into a numbered file": ["numbered file flushed", "log trimmed", TRIM_ON_DISK],
        }.items()
        for step in steps
    ),
]


# Each case: its sequence, and the file that must exist with old content beforehand.
CASES = {
    **{f"protocol: {protocol}; copied after: {at}": (protocol_case(protocol, at), "protocol") for protocol, at in PROTOCOL_STEPS},
    "SQLite commit, nothing after": (case_commit, "database"),
    "SQLite commit, then write and flush a new file in another directory": (
        case_commit_then_new_file_elsewhere,
        "database",
    ),
    "SQLite commit, then rewrite and flush a file in another directory": (
        case_commit_then_rewrite_file_elsewhere,
        "database",
    ),
    "SQLite commit, then write and flush a new file in the same directory": (
        case_commit_then_new_file_beside,
        "database",
    ),
    "SQLite commit, then a new flushed file in another directory, then a second SQLite commit": (
        case_commit_new_file_elsewhere_commit,
        "database",
    ),
    "new file, written, not flushed (control)": (case_new_file_not_flushed, None),
    "new file, written, flushed": (case_new_file_flushed, None),
    "new file, written by one handle, flushed by a handle held since creation": (
        case_other_handle_held,
        None,
    ),
    "new file, written by one handle, flushed by a handle opened afterwards": (
        case_other_handle_reopened,
        None,
    ),
    "rename over an existing file, nothing after (control)": (case_rename_not_flushed, ".idx"),
    "rename over an existing file, then flush the renamed file": (
        case_rename_then_flush_file,
        ".idx",
    ),
    "rename over an existing file with MOVEFILE_WRITE_THROUGH, nothing after": (
        case_rename_write_through,
        ".idx",
    ),
    "rename over an existing file, then flush the directory": (
        case_rename_then_flush_directory,
        ".idx",
    ),
    "rename over an existing file, then rewrite and flush another file": (
        case_rename_then_flush_other_file,
        ".idx",
    ),
    "rename to a new name, nothing after (control)": (case_rename_not_flushed, None),
    "rename to a new name, then flush the renamed file": (case_rename_then_flush_file, None),
    "rename over an existing file, then rewrite and flush a file in another directory": (
        case_rename_then_flush_file_elsewhere,
        ".idx",
    ),
    "temp file not flushed, rename over an existing file, nothing after (control)": (
        case_unflushed_rename_nothing_after,
        ".idx",
    ),
    "temp file not flushed, rename over an existing file, then rewrite and flush another file": (
        case_unflushed_rename_then_flush_other_file,
        ".idx",
    ),
    "temp file not flushed, rename over an existing file, then rewrite and flush a file in another directory": (
        case_unflushed_rename_then_flush_file_elsewhere,
        ".idx",
    ),
    "temp file not flushed, rename over an existing file, then flush the renamed file": (
        case_unflushed_rename_then_flush_file,
        ".idx",
    ),
    "two new nested directories, then a new file in them, not flushed (control)": (
        case_new_directories_file_not_flushed,
        None,
    ),
    "two new nested directories, then a new file in them, flushed": (
        case_new_directories_file_flushed,
        None,
    ),
    "existing file rewritten in place, not flushed (control)": (case_rewrite_not_flushed, ".dat"),
    "existing file rewritten in place by one handle, flushed by a handle opened afterwards": (
        case_rewrite_flushed_by_other_handle,
        ".dat",
    ),
}


# ---------------------------------------------------------------------------
# Looking at a copy of the disk.
# ---------------------------------------------------------------------------


def attach_snapshot(image: bytes, footer: bytes) -> str:
    for attempt in range(20):
        try:
            with open(SNAPSHOT_VHD, "wb") as vhd:
                vhd.write(zlib.decompress(image))
                vhd.write(footer)
            break
        except OSError:
            if attempt == 19:
                raise
            time.sleep(0.25)
    output = powershell(
        f"""
        $ErrorActionPreference = 'Stop'
        $image = Mount-DiskImage -ImagePath '{SNAPSHOT_VHD}' -PassThru
        $disk = $image | Get-Disk
        if ($disk.IsOffline) {{ Set-Disk -Number $disk.Number -IsOffline $false }}
        if ($disk.IsReadOnly) {{ Set-Disk -Number $disk.Number -IsReadOnly $false }}
        $part = Get-Partition -DiskNumber $disk.Number | Select-Object -First 1
        if (-not $part.DriveLetter -or [int][char]$part.DriveLetter -eq 0) {{
            Set-Partition -DiskNumber $disk.Number -PartitionNumber $part.PartitionNumber -NewDriveLetter {SNAPSHOT_LETTER}
            $part = Get-Partition -DiskNumber $disk.Number -PartitionNumber $part.PartitionNumber
        }}
        Write-Output ("LETTER=" + $part.DriveLetter)
        """
    )
    letter = field(output, "LETTER")
    root = letter + ":\\"
    for _ in range(40):
        if os.path.isdir(root):
            return letter
        time.sleep(0.25)
    raise RuntimeError(f"snapshot volume {root} did not appear:\n{output}")


def detach_snapshot() -> None:
    powershell(f"Dismount-DiskImage -ImagePath '{SNAPSHOT_VHD}' | Out-Null")


class Unreadable:
    """A file whose name exists but whose content Windows refuses to return."""

    def __init__(self, error: OSError) -> None:
        self.reason = f"{type(error).__name__} errno={error.errno} winerror={getattr(error, 'winerror', None)}"


def _read(path: str) -> bytes | Unreadable | None:
    try:
        with open(path, "rb") as stream:
            return stream.read()
    except FileNotFoundError:
        return None
    except OSError as error:
        return Unreadable(error)


def examine_database(path: str) -> str:
    """Open a database as a restarted program would, and say what it holds."""
    journal = _read(path + "-journal")
    if journal is None:
        journal_note = "no journal"
    elif isinstance(journal, Unreadable):
        journal_note = f"journal UNREADABLE ({journal.reason})"
    else:
        journal_note = f"journal of {len(journal)} bytes"
    connection = sqlite3.connect(path)
    try:
        value = connection.execute("SELECT value FROM marker").fetchone()[0]
        check = connection.execute("PRAGMA integrity_check").fetchone()[0]
        rows = connection.execute("SELECT count(*), count(DISTINCT data) FROM filler").fetchone()
    except sqlite3.Error as error:
        return f"database does NOT open: {type(error).__name__}: {error}; {journal_note}"
    finally:
        connection.close()
    health = "intact" if check == "ok" else f"CORRUPT ({check[:80]})"
    return f"database opens, {health}, holds '{value}', {rows[0]} rows; {journal_note}"


def examine(letter: str, expected: dict) -> str:
    if expected["kind"] == "protocol":
        return workload.verdict(Path(f"{letter}:\\"), expected["name"], expected["protocol"])
    if expected["kind"] == "database":
        return examine_database(f"{letter}:\\databases\\{expected['path']}")
    directory = letter + ":\\index\\"
    if not os.path.isdir(directory):
        return "the directory itself is missing"
    if expected["kind"] == "new_file":
        data = _read(directory + expected["path"])
        if data is None:
            return "file missing"
        if isinstance(data, Unreadable):
            return f"file UNREADABLE ({data.reason})"
        if digest(data) == expected["sha"]:
            return "file complete"
        if len(data) == 0:
            return "file present but empty"
        if data.count(0) == len(data):
            return f"file present, {len(data)} bytes, all zero"
        return f"file present, {len(data)} bytes, wrong content"
    if expected["kind"] == "rewrite":
        data = _read(directory + expected["path"])
        if data is None:
            return "file missing"
        if isinstance(data, Unreadable):
            return f"file UNREADABLE ({data.reason})"
        if digest(data) == expected["new_sha"]:
            return "file holds the NEW content"
        if digest(data) == expected["old_sha"]:
            return "file holds the OLD content"
        return f"file holds {len(data)} bytes that are neither old nor new"
    target = _read(directory + expected["target"])
    temp = _read(directory + expected["temp"])
    temp_note = "temp name gone" if temp is None else "temp name still present"
    if target is None:
        state = "target name missing"
    elif isinstance(target, Unreadable):
        state = f"target UNREADABLE ({target.reason})"
    elif digest(target) == expected["new_sha"]:
        state = "target holds the NEW file"
    elif digest(target) == expected["old_sha"]:
        state = "target holds the OLD file"
    elif len(target) == 0:
        state = "target is EMPTY"
    elif target.count(0) == len(target):
        state = f"target holds {len(target)} bytes, all zero"
    else:
        state = f"target holds {len(target)} bytes that are neither the old file nor the new"
    return f"{state}; {temp_note}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fs", default="NTFS")
    parser.add_argument("--trials", type=int, default=8)
    parser.add_argument("--out", default="results.json")
    parser.add_argument("--only", default="", help="run the cases whose name contains one of these parts, separated by |")
    arguments = parser.parse_args()

    version = subprocess.run(["cmd", "/c", "ver"], capture_output=True, text=True).stdout.strip()
    print("Windows:", version, "| file system:", arguments.fs, flush=True)
    print("SQLite:", sqlite3.sqlite_version, flush=True)
    for case in [case for case in CASES if not any(part in case for part in arguments.only.split("|"))]:
        del CASES[case]

    disk_number, footer = create_base_disk(arguments.fs)
    os.makedirs(DIRECTORY)
    os.makedirs(ELSEWHERE)
    os.makedirs(DATABASES)
    for folder in (DIRECTORY, ELSEWHERE):
        with open(folder + "\\other.db", "wb") as other:
            other.write(payload("other.db"))

    rng = random.Random(20261211)
    plan: list[tuple[str, str]] = []
    for trial in range(arguments.trials):
        order = list(CASES)
        rng.shuffle(order)
        for case in order:
            plan.append((case, f"t{trial:02d}c{list(CASES).index(case):02d}"))
    # Files that a rename replaces exist, with their old content, before anything runs.
    for case, name in plan:
        suffix = CASES[case][1]
        if suffix == "protocol":
            workload.Workload(Path(LETTER + ":\\"), name).create(case.removeprefix("protocol: ").split("; ")[0])
        elif suffix == "database":
            create_database(f"{DATABASES}\\{name}.db")
        elif suffix:
            with open(_path(name + suffix), "wb") as target:
                target.write(payload(name + ":old"))
    flush_volume()
    time.sleep(3)

    disk = Disk(disk_number)
    baseline, _ = disk.snapshot()
    records: list[dict] = []
    for case, name in plan:
        function = CASES[case][0]
        expected, image, copy, note = function(name, disk)
        records.append(
            {
                "case": case,
                "name": name,
                "expected": expected,
                "image": image,
                "copy": copy,
                "note": note,
            }
        )
        time.sleep(rng.uniform(0.05, 0.4))
    disk.close()
    print(f"ran {len(records)} sequences; examining the copies", flush=True)

    powershell(f"Dismount-DiskImage -ImagePath '{BASE_VHD}' | Out-Null")

    # The baseline copy must show every to-be-replaced file with its old content.
    letter = attach_snapshot(baseline, footer)
    baseline_bad = [
        name
        for case, name in plan
        if CASES[case][1] not in (None, "database", "protocol")
        and _read(f"{letter}:\\index\\{name}{CASES[case][1]}") != payload(name + ":old")
    ]
    baseline_bad += [
        name
        for case, name in plan
        if CASES[case][1] == "database"
        and "opens, intact, holds 'old', 16 rows; no journal"
        not in examine_database(f"{letter}:\\databases\\{name}.db")
    ]
    detach_snapshot()
    print("baseline copy: files missing their old content:", len(baseline_bad), flush=True)

    for number, record in enumerate(records, 1):
        letter = attach_snapshot(record.pop("image"), footer)
        try:
            record["outcome"] = examine(letter, record["expected"])
        finally:
            detach_snapshot()
        if number % 10 == 0:
            print(f"examined {number}/{len(records)}", flush=True)

    summary: dict[str, dict[str, int]] = {case: {} for case in CASES}
    notes: dict[str, dict[str, int]] = {case: {} for case in CASES}
    changed = 0
    for record in records:
        outcomes = summary[record["case"]]
        outcome = record["outcome"]
        if not record["copy"]["unchanged_during_copy"]:
            changed += 1
            outcome += " [disk changed during the copy]"
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        for value in record["note"].values():
            notes[record["case"]][value] = notes[record["case"]].get(value, 0) + 1
    seconds = sorted(record["copy"]["first_read_seconds"] for record in records)

    lines = [
        f"## {version}, {arguments.fs}",
        "",
        f"{arguments.trials} trials per case. Copying the disk took "
        f"{seconds[len(seconds) // 2] * 1000:.0f} ms (median), {seconds[-1] * 1000:.0f} ms (longest). "
        f"Baseline files missing their old content: {len(baseline_bad)}. "
        f"Copies during which the disk changed: {changed} of {len(records)}.",
        "",
        "| Sequence before the simulated power cut | What the disk held afterwards |",
        "|---|---|",
    ]
    for case in CASES:
        outcome_text = "<br>".join(
            f"{count}x {outcome}" for outcome, count in sorted(summary[case].items())
        )
        if notes[case]:
            outcome_text += "<br>" + "<br>".join(
                f"(directory flush: {count}x {value})" for value, count in notes[case].items()
            )
        lines.append(f"| {case} | {outcome_text} |")
    report = "\n".join(lines) + "\n"
    print(report)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as stream:
            stream.write(report)
    with open(arguments.out, "w", encoding="utf-8") as stream:
        json.dump(
            {
                "windows": version,
                "file_system": arguments.fs,
                "trials": arguments.trials,
                "baseline_missing": baseline_bad,
                "changed_during_copy": changed,
                "summary": summary,
                "notes": notes,
                "records": records,
            },
            stream,
            indent=1,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
