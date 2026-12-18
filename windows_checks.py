"""What Windows does with the calls that the index publication helper relies on.

Each check runs the call and records what happened. With `--expect-windows`, the
script fails if a result differs from what the helper's text says of Windows:

- A rename over a file that `os.open` holds open raises `PermissionError`, so a
  body that replaces the helper's temp file fails at its rename.
- `os.fsync` on a descriptor opened read-only fails, and on one opened
  read-write succeeds.
- `os.open` refuses a directory.

It also records, with no expectation, what removing the temp file of a
publication in progress does. Without `--expect-windows` the script runs on any
system and only records.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import tempfile
from pathlib import Path

import index_persistence


def outcome(call) -> dict:
    """The error that `call` raised, if any."""
    try:
        call()
        return {"raised": None}
    except Exception as error:  # noqa: BLE001
        return {
            "raised": type(error).__name__,
            "errno": getattr(error, "errno", None),
            "winerror": getattr(error, "winerror", None),
            "message": str(error),
        }


def file_system(directory: Path) -> str | None:
    """The name of the file system that holds `directory`, on Windows."""
    if sys.platform != "win32":
        return None
    import ctypes

    name = ctypes.create_unicode_buffer(64)
    root = Path(directory.anchor)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(str(root), None, 0, None, None, None, name, len(name))
    return name.value if ok else None


def replace_held_file(directory: Path) -> dict:
    """Rename a file over one that `os.open` holds open, as the helper holds its temp file."""
    held, other = directory / "held", directory / "other"
    held.write_bytes(b"held")
    other.write_bytes(b"other")
    fd = os.open(held, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        return outcome(lambda: other.replace(held))
    finally:
        os.close(fd)


def replace_in_helper(directory: Path) -> dict:
    """A body that renames another file over the temp file that the helper yielded."""
    index, other = directory / "index", directory / "built-elsewhere"
    index.write_bytes(b"previous index")
    seen: dict = {}

    def save() -> None:
        with index_persistence.index_file_replacement(index) as temp:
            temp.write_bytes(b"new index")
            other.write_bytes(b"new index")
            seen["body_rename"] = outcome(lambda: other.replace(temp))
            if seen["body_rename"]["raised"]:
                other.replace(temp)  # raise it again, as a body without this script's bookkeeping would

    seen["block"] = outcome(save)
    seen["index_afterwards"] = index.read_bytes().decode()
    seen["files_afterwards"] = sorted(p.name for p in directory.iterdir() if p.name.startswith("index"))
    return seen


def remove_temp_of_open_block(directory: Path) -> dict:
    """Remove the temp file of a publication that is in progress, before and after the body writes it."""
    out = {}
    for when in ("before the body writes", "after the body writes"):
        index = directory / f"index-{when.split()[0]}"
        index.write_bytes(b"previous index")
        seen: dict = {}

        def save() -> None:
            with index_persistence.index_file_replacement(index) as temp:
                if when.startswith("after"):
                    temp.write_bytes(b"new index")
                seen["removal"] = outcome(lambda: index_persistence.remove_stale_index_temp_file(index))
                if when.startswith("before"):
                    temp.write_bytes(b"new index")

        seen["block"] = outcome(save)
        seen["index_afterwards"] = index.read_bytes().decode()
        seen["files_afterwards"] = sorted(p.name for p in directory.iterdir() if p.name.startswith(index.name))
        out[when] = seen
    return out


def fsync_by_access(directory: Path) -> dict:
    """`os.fsync` through a descriptor opened read-only, and through one opened read-write."""
    path = directory / "flushed"
    path.write_bytes(b"x" * 4096)
    out = {}
    for name, flags in (("read_only", os.O_RDONLY), ("read_write", os.O_RDWR)):
        fd = os.open(path, flags)
        try:
            out[name] = outcome(lambda: os.fsync(fd))
        finally:
            os.close(fd)
    return out


def open_directory(directory: Path) -> dict:
    def call() -> None:
        os.close(os.open(directory, os.O_RDONLY))

    return outcome(call)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="results-windows-checks.json")
    parser.add_argument("--expect-windows", action="store_true", help="fail if a result differs from what the helper's text says of Windows")
    args = parser.parse_args()

    checks = {}
    for check in (replace_held_file, replace_in_helper, remove_temp_of_open_block, fsync_by_access, open_directory):
        with tempfile.TemporaryDirectory() as directory:
            checks[check.__name__] = check(Path(directory))
    with tempfile.TemporaryDirectory() as directory:
        volume = file_system(Path(directory))
    results = {
        "system": platform.platform(),
        "windows": platform.version() if sys.platform == "win32" else None,
        "python": platform.python_version(),
        "file_system": volume,
        "checks": checks,
    }
    Path(args.out).write_text(json.dumps(results, indent=1))
    print(json.dumps(results, indent=1))

    if not args.expect_windows:
        return 0
    helper = checks["replace_in_helper"]
    expected = {
        "a rename over a held file raises PermissionError": checks["replace_held_file"]["raised"] == "PermissionError",
        "in the helper, the body's rename raises PermissionError": helper["body_rename"]["raised"] == "PermissionError",
        "that error propagates from the block": helper["block"]["raised"] == "PermissionError",
        "the index keeps its previous content": helper["index_afterwards"] == "previous index",
        "no temp file is left": helper["files_afterwards"] == ["index"],
        "fsync through a read-only descriptor fails": checks["fsync_by_access"]["read_only"]["raised"] is not None,
        "fsync through a read-write descriptor succeeds": checks["fsync_by_access"]["read_write"]["raised"] is None,
        "os.open refuses a directory": checks["open_directory"]["raised"] is not None,
    }
    for statement, holds in expected.items():
        print("ok  " if holds else "FAIL", statement)
    return 0 if all(expected.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
