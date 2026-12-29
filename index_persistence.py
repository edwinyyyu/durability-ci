# Copied from MemMachine (https://github.com/MemMachine/MemMachine), pull request 1460,
# Copyright 2025 MemVerge Inc., under the Apache License 2.0. Changed: one docstring
# sentence is worded differently, and `flush_index_file` is added from pull request 2045,
# with a shorter docstring.
"""Atomic, durable publication of an index file."""

import contextlib
import os
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path


@contextlib.contextmanager
def index_file_replacement(index_file_path: Path) -> Iterator[Path]:
    """
    Yield a temp file path, and publish that file at `index_file_path`.

    The body must write the index into the yielded file in place. If the body
    finishes without raising, the file is flushed and renamed onto
    `index_file_path`, and the rename is flushed, so the new index stays there
    through a power failure. If the body raises, the temp file is removed and
    the exception propagates. A reader of `index_file_path` finds its previous
    content or the whole new index. The caller must keep at most one block
    open per index file.

    Args:
        index_file_path (Path):
            The path of the index file.

    Yields:
        Path:
            The path of the temp file to write the index to.

    Raises:
        RuntimeError:
            If the body replaced the yielded file instead of writing it in
            place. `index_file_path` holds its previous content. This holds
            the yielded file open while the body runs, so on Windows the
            replacement itself fails, and the body's error propagates.
        OSError:
            If a file operation or a flush fails. If it failed after the
            rename, `index_file_path` holds the new index, and after a power
            failure it can hold its previous content. If it failed before or
            during the rename, `index_file_path` holds its previous content.
    """
    index_temp_file_path = _index_temp_file_path(index_file_path)
    # `os.open` below keeps an existing file's bytes, so a stale temp file is
    # removed first.
    index_temp_file_path.unlink(missing_ok=True)
    # Opened before the body writes: on Linux, a flush through a descriptor
    # opened after a writeback error was recorded can succeed without reporting
    # the error.
    temp_fd = os.open(index_temp_file_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            yield index_temp_file_path
            if not os.path.samestat(os.fstat(temp_fd), index_temp_file_path.stat()):
                raise RuntimeError(
                    f"{index_temp_file_path} was replaced while it was being written, "
                    f"so the descriptor held across the write no longer refers "
                    f"to it"
                )
            # Flushed before the rename, so that after a power failure that
            # keeps the rename, `index_file_path` holds the complete index.
            _fsync(temp_fd)
        finally:
            os.close(temp_fd)
        index_temp_file_path.replace(index_file_path)
        # A rename changes the directory that holds `index_file_path`, so that
        # directory is flushed. On Windows, where `os.open` refuses a
        # directory, flushing the renamed file writes the rename.
        _flush_path(
            index_file_path if sys.platform == "win32" else index_file_path.parent
        )
    except BaseException:
        index_temp_file_path.unlink(missing_ok=True)
        raise


def remove_stale_index_temp_file(index_file_path: Path) -> None:
    """
    Remove the temp file an interrupted publication left beside `index_file_path`, if any.

    The caller must call this outside any `index_file_replacement` block for
    `index_file_path`.

    Args:
        index_file_path (Path):
            The path of the index file.

    Raises:
        OSError:
            If the temp file exists and cannot be removed.
    """
    _index_temp_file_path(index_file_path).unlink(missing_ok=True)


# A fixed suffix gives each index file one temp file path, so that
# `index_file_replacement` and `remove_stale_index_temp_file` find the temp file
# an interrupted publication left.
_INDEX_TEMP_FILE_NAME_SUFFIX = ".tmp"


def _index_temp_file_path(index_file_path: Path) -> Path:
    """Return the path of the temp file for an index published at `index_file_path`."""
    return index_file_path.with_name(
        f"{index_file_path.name}{_INDEX_TEMP_FILE_NAME_SUFFIX}"
    )


def create_index_directory(path: Path) -> None:
    """
    Create the directory at `path` and its missing parents.

    On Windows their creation is written when a file in the directory is
    flushed. On other platforms this flushes each directory it creates, and
    the existing directory that holds the topmost of them, before it returns,
    so that they survive a power failure. If a directory exists at `path`,
    this returns without flushing.

    Args:
        path (Path):
            The path of the directory.

    Raises:
        OSError:
            If a directory cannot be created or flushed.
    """
    missing_directory_paths = [
        directory_path
        for directory_path in (path, *path.parents)
        if not directory_path.exists()
    ]
    path.mkdir(parents=True, exist_ok=True)
    # `os.open` refuses a directory on Windows.
    if sys.platform == "win32" or not missing_directory_paths:
        return
    # A directory's entry is held by its parent.
    for directory_path in (
        *missing_directory_paths,
        missing_directory_paths[-1].parent,
    ):
        _flush_path(directory_path)


def prepare_partition_index_directory(index_file_path: Path) -> None:
    """
    Make the directory of `index_file_path` ready for a save of the index.

    The directory belongs to one partition, and only its index file is kept in
    it. This creates the directory if it is missing, and removes everything
    else that an interrupted save left there. Once this returns, a power
    failure does not remove the directory. The directory that holds it must
    exist. The caller must not run two calls for one directory, or a call and a
    save into it, at the same time.

    Args:
        index_file_path (Path):
            The path of the partition's index file.

    Raises:
        OSError:
            If the directory cannot be created or flushed, or a leftover
            cannot be removed.
    """
    partition_index_directory_path = index_file_path.parent
    partition_index_directory_path.mkdir(exist_ok=True)
    for entry_path in partition_index_directory_path.iterdir():
        if entry_path == index_file_path:
            continue
        if entry_path.is_dir() and not entry_path.is_symlink():
            shutil.rmtree(entry_path)
        else:
            entry_path.unlink()
    # An index file is there only after a save that ran this first, so the
    # directory's entry was flushed then. On Windows, the flush of a file in the
    # directory writes the entry.
    if sys.platform != "win32" and not index_file_path.exists():
        _flush_path(partition_index_directory_path.parent)


def flush_index_file(path: Path) -> None:
    """From pull request 2045: flush an index file that its library wrote, and its name."""
    _flush_path(path)
    if sys.platform != "win32":
        _flush_path(path.parent)


def _flush_path(path: Path) -> None:
    """
    Flush the file at `path` to the storage device.

    On platforms other than Windows, `path` may be a directory.

    Raises:
        OSError:
            If `path` cannot be opened or the flush fails.
    """
    # A flush on Windows needs a descriptor with write access.
    fd = os.open(path, os.O_RDWR if sys.platform == "win32" else os.O_RDONLY)
    try:
        _fsync(fd)
    finally:
        os.close(fd)


def _fsync(fd: int) -> None:
    """
    Flush `fd` to the storage device.

    Raises:
        OSError:
            If the flush fails.
    """
    if sys.platform == "darwin":
        import fcntl

        # `fsync` on macOS can leave the data in the device's volatile cache,
        # which the device can write out of order and a power failure can
        # lose. `F_FULLFSYNC` asks the device to write that cache to permanent
        # storage.
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        return

    os.fsync(fd)
