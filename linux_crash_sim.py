"""Simulated power loss on Linux, at every point of a save.

Each run gets a file system of its own on a network block device that this script
serves. The server records every write and every flush, in the order in which the
kernel issued them. The script then rebuilds the disk as a power failure at each
point could leave it, mounts it, and looks at the files:

- "flushed": what had been written before the last flush that completed. A device
  may lose everything after it.
- "issued": every write that had reached the device, flushed or not.
- "mixed": the flushed writes and a random part of the later ones, since a device
  may keep unflushed writes in any order.

The "flushed" and "mixed" disks are what a device that honors flushes can leave.
"""

from __future__ import annotations

import argparse
import collections
import gzip
import itertools
import json
import os
import pickle
import platform
import random
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import workload

WORK = Path("/mnt/crashsim")
STORE = WORK / "images"
DEVICE = "/dev/nbd0"
PORT = 10899
FILE_SYSTEMS = {
    "ext4": (64, ["mkfs.ext4", "-q", "-F"], []),
    "xfs": (320, ["mkfs.xfs", "-q", "-f"], ["-o", "nouuid"]),
    "btrfs": (256, ["mkfs.btrfs", "-q", "-f"], []),
    "vfat": (64, ["mkfs.vfat", "-F", "32"], []),
    "exfat": (64, ["mkfs.exfat"], []),
}
PROTOCOLS = [
    "publish",
    "publish in a new directory",
    "publish without the flush after the rename",
    "publish without the flush before the rename",
    "SQLite commits only",
    "save with a flushed rename",
    "save with a flushed rename, another writer flushes between them",
    "save into a numbered file",
    "save with a flushed rename, file then directory",
    "save with a flushed rename, directory then file",
    "publish in a new directory, its creation not flushed",
    *(protocol + workload.SETTING + "journal_mode=WAL" for protocol in workload.TURBOVEC_PROTOCOLS),
    *(
        protocol + workload.SETTING + "journal_mode=PERSIST"
        for protocol in [*workload.SPARE_PROTOCOLS, "save into a numbered file, another writer flushes first"]
    ),
    *workload.FIRST_PROTOCOLS,
    *(protocol + workload.SETTING + "journal_mode=WAL" for protocol in workload.FIRST_PROTOCOLS),
    "save holding the old index open, set journal_mode=WAL",
    "save with the old index set aside, set journal_mode=WAL",
    "save into a numbered file, another writer flushes first, set journal_mode=WAL",
    "save with a flushed rename, set journal_mode=WAL",
    "save with a flushed rename, another writer flushes between them, set journal_mode=WAL",
    "save with a flushed rename, file then directory, set journal_mode=WAL",
    *(
        protocol + workload.SETTING + setting
        for setting in ["journal_mode=PERSIST", "journal_mode=TRUNCATE", "journal_mode=WAL", "synchronous=EXTRA"]
        for protocol in ["SQLite commits only", "save into a numbered file"]
    ),
]


def sh(*command: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(command)}: {result.stdout}{result.stderr}")
    return result


class RecordingDisk(threading.Thread):
    """An NBD server that keeps its disk in memory and records writes and flushes."""

    def __init__(self, size: int) -> None:
        super().__init__(daemon=True)
        self.data, self.events, self.recording = bytearray(size), [], False
        self._listener = socket.create_server(("127.0.0.1", PORT))

    def _exact(self, size: int) -> bytes:
        parts = bytearray()
        while len(parts) < size:
            part = self._peer.recv(min(size - len(parts), 1 << 20))
            if not part:
                raise ConnectionError
            parts += part
        return bytes(parts)

    def _negotiate(self) -> None:
        self._peer.sendall(b"NBDMAGICIHAVEOPT" + struct.pack(">H", 3))
        no_zeroes = struct.unpack(">I", self._exact(4))[0] & 2
        flags = 1 | 4 | 8  # has flags, accepts flush, accepts forced unit access
        while True:
            _, option, length = struct.unpack(">QII", self._exact(16))
            self._exact(length)

            def reply(kind: int, body: bytes = b"", option: int = option) -> None:
                header = struct.pack(">QIII", 0x3E889045565A9, option, kind, len(body))
                self._peer.sendall(header + body)

            if option == 1:
                padding = b"" if no_zeroes else bytes(124)
                self._peer.sendall(struct.pack(">QH", len(self.data), flags) + padding)
                return
            if option in (6, 7):
                reply(3, struct.pack(">HQH", 0, len(self.data), flags))
                reply(1)
                if option == 7:
                    return
            elif option == 2:
                reply(1)
                raise ConnectionError
            else:
                reply(0x80000001)

    def run(self) -> None:
        self._peer, _ = self._listener.accept()
        self._peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            self._negotiate()
            while True:
                _, flags, kind, handle, offset, length = struct.unpack(">IHHQQI", self._exact(28))
                body = b""
                if kind == 0:
                    body = bytes(self.data[offset : offset + length])
                elif kind == 1:
                    data = self._exact(length)
                    self.data[offset : offset + length] = data
                    if self.recording:
                        self.events.append(("write", offset, data, bool(flags & 1)))
                elif kind == 2:
                    return
                elif kind == 3 and self.recording:
                    self.events.append(("flush",))
                self._peer.sendall(struct.pack(">IIQ", 0x67446698, 0, handle) + body)
        except ConnectionError:
            pass
        finally:
            self._peer.close()
            self._listener.close()


def record(file_system: str, protocol: str) -> tuple[bytes, list]:
    """Run `protocol` on a new file system. Return the disk before it, and what it wrote."""
    size, mkfs, _ = FILE_SYSTEMS[file_system]
    disk = RecordingDisk(size << 20)
    disk.start()
    sh("nbd-client", "127.0.0.1", str(PORT), DEVICE, "-b", "512")
    live = WORK / "live"
    live.mkdir(exist_ok=True)
    try:
        sh(*mkfs, DEVICE)
        sh("mount", DEVICE, str(live))
        try:
            run = workload.Workload(live, "run")
            run.create(protocol)
            sh("sync", "-f", str(live))
            sh("umount", str(live))  # so that nothing of the setup is left to write
            sh("mount", DEVICE, str(live))
            sh("sync", "-f", str(live))
            time.sleep(0.2)
            base = bytes(disk.data)
            disk.recording = True
            run.run(protocol, lambda label: disk.events.append(("step", label)))
            disk.recording = False
        finally:
            sh("umount", str(live), check=False)
    finally:
        sh("nbd-client", "-d", DEVICE, check=False)
        disk.join(20)
    return base, disk.events


def patch(path: Path, writes: list) -> None:
    with open(path, "r+b") as image:
        for offset, data in writes:
            image.seek(offset)
            image.write(data)


REPAIR = {"vfat": ["fsck.vfat", "-a"], "exfat": ["fsck.exfat", "-y"]}


def look(image: Path, file_system: str, protocol: str) -> str:
    """What the store finds after a restart, and, if that is not usable, after a repair of the file system."""
    found = look_once(image, file_system, protocol, repair=False)
    if file_system not in REPAIR or found.startswith("ok"):
        return found
    return f"{found} || after a repair: {look_once(image, file_system, protocol, repair=True)}"


_LOOKS = itertools.count()


def look_once(image: Path, file_system: str, protocol: str, repair: bool) -> str:
    """Mount a copy of `image` as a restart would, and say what the store finds."""
    # A new file for each look. `mount` reuses a loop device that is still attached
    # to the file it is given, with what that device had cached of an earlier disk.
    check, at = STORE / f"check-{next(_LOOKS)}.img", WORK / "check"
    sh("cp", "--reflink=always", str(image), str(check))
    if repair:
        sh(*REPAIR[file_system], str(check), check=False)
    at.mkdir(exist_ok=True)
    mounted = sh("mount", "-o", "loop", *FILE_SYSTEMS[file_system][2], str(check), str(at), check=False)
    if mounted.returncode:
        check.unlink()
        return f"FILE SYSTEM does not mount: {mounted.stderr.strip()[-90:]}"
    try:
        return workload.verdict(at, "run", protocol)
    finally:
        for attempt in range(20):  # something on the machine can look at a new mount
            if sh("umount", str(at), check=attempt == 19).returncode == 0:
                break
            time.sleep(0.25)
        if file_system == "btrfs":
            sh("btrfs", "device", "scan", "--forget", check=False)
        check.unlink()


def keep(base: bytes, events: list, image: Path, name: str, found: str, file_system: str, protocol: str) -> None:
    """With KEEP set to a directory, save a disk that failed, how it came about, and three more looks at it."""
    directory = os.environ.get("KEEP")
    if not directory or found.startswith("ok"):
        return
    again = [look(image, file_system, protocol) for _ in range(3)]
    at = Path(directory) / f"{file_system}-{name}-{time.time_ns()}"
    Path(f"{at}.json").write_text(json.dumps({"protocol": protocol, "found": found, "again": again}, indent=1))
    with gzip.open(f"{at}.img.gz", "wb", 1) as stream:
        stream.write(image.read_bytes())
    with gzip.open(f"{at}.events.gz", "wb", 1) as stream:
        pickle.dump((base, events), stream)


def crash_everywhere(file_system: str, protocol: str, rng: random.Random, mixed: int) -> dict:
    base, events = record(file_system, protocol)
    flushed, issued, mix = (STORE / f"{name}.img" for name in ("flushed", "issued", "mixed"))
    for path in (flushed, issued):
        path.write_bytes(base)
    found: dict = collections.defaultdict(collections.Counter)
    points = {"write": 0, "flush": 0}
    pending, step = [], "before the first step"
    chosen = set(rng.sample(range(len(events)), min(mixed, len(events))))

    def see(kind: str, image: Path) -> None:
        outcome = look(image, file_system, protocol)
        found[step][kind, outcome] += 1
        if file_system in ("ext4", "xfs", "btrfs"):
            keep(base, events[: number + 1], image, f"{kind}-{number}", outcome, file_system, protocol)

    for number, event in enumerate(events):
        if event[0] == "write":
            points["write"] += 1
            _, offset, data, forced = event
            patch(issued, [(offset, data)])
            pending.append((offset, data))
            if forced:
                patch(flushed, [(offset, data)])
                see("flushed", flushed)
            see("issued", issued)
        elif event[0] == "flush":
            points["flush"] += 1
            patch(flushed, pending)
            pending = []
            see("flushed", flushed)
        else:
            step = event[1]
            see("flushed", flushed)
            see("issued", issued)
        if number in chosen and pending:
            for _ in range(2):
                sh("cp", "--reflink=always", str(flushed), str(mix))
                patch(mix, [write for write in pending if rng.random() < 0.5])
                see("mixed", mix)
    return {
        "events": points,
        "found": {
            at: [[kind, outcome, count] for (kind, outcome), count in sorted(counts.items())]
            for at, counts in found.items()
        },
    }


def recheck(directory: Path, looks: int) -> None:
    """Look again at each disk that `keep` saved."""
    for image in sorted(directory.glob("*.img.gz")):
        saved = json.loads(Path(str(image).replace(".img.gz", ".json")).read_text())
        at = STORE / "kept.img"
        at.write_bytes(gzip.decompress(image.read_bytes()))
        seen = collections.Counter(look(at, image.name.split("-")[0], saved["protocol"]) for _ in range(looks))
        print(f"RECHECK {image.name}: {dict(seen)}; first seen as {saved['found'][:60]}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fs", nargs="*", default=list(FILE_SYSTEMS))
    parser.add_argument("--only", default="", help="run the protocols whose name contains this")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--mixed", type=int, default=20, help="points per run to rebuild mixed disks at")
    parser.add_argument("--out", default="results-linux.json")
    parser.add_argument("--recheck", type=Path, help="look again at the disks saved in this directory, and stop")
    arguments = parser.parse_args()
    version = f"Linux {platform.release()}, SQLite {sqlite3.sqlite_version}"
    print(version, flush=True)

    WORK.mkdir(exist_ok=True)
    backing = Path("/var/tmp/crashsim-images.xfs")
    sh("truncate", "-s", "6G", str(backing))
    sh("mkfs.xfs", "-q", "-f", "-m", "reflink=1", str(backing))
    STORE.mkdir(exist_ok=True)
    sh("mount", "-o", "loop", str(backing), str(STORE))
    results, lines = {}, [f"## {version}", ""]
    try:
        if arguments.recheck:
            recheck(arguments.recheck, looks=10)
            return 0
        for file_system in arguments.fs:
            supported = sh("modprobe", file_system, check=False)
            if file_system not in Path("/proc/filesystems").read_text():
                lines.append(f"{file_system}: not supported by this kernel ({supported.stderr.strip()})")
                continue
            for protocol in [name for name in PROTOCOLS if any(part in name for part in arguments.only.split("|"))]:
                started = time.time()
                total: dict = collections.defaultdict(collections.Counter)
                events = collections.Counter()
                for number in range(arguments.runs):
                    one = crash_everywhere(
                        file_system, protocol, random.Random(f"{file_system}{protocol}{number}"), arguments.mixed
                    )
                    events.update(one["events"])
                    for at, rows in one["found"].items():
                        for kind, outcome, count in rows:
                            total[at][kind, outcome] += count
                results.setdefault(file_system, {})[protocol] = {
                    "events": dict(events),
                    "found": {at: [[*key, n] for key, n in sorted(c.items())] for at, c in total.items()},
                }
                print(f"{file_system} | {protocol}: {dict(events)} in {time.time() - started:.0f} s", flush=True)
                lines += [f"### {file_system}: {protocol}", "", "| After | Disk | What a restart finds | Crash points |", "|---|---|---|---|"]
                for at, counts in total.items():
                    for (kind, outcome), n in sorted(counts.items()):
                        lines.append(f"| {at} | {kind} | {outcome} | {n} |")
                lines.append("")
    finally:
        sh("umount", str(STORE), check=False)
        backing.unlink(missing_ok=True)
        Path(arguments.out).write_text(json.dumps({"version": version, "runs": arguments.runs, "results": results}, indent=1))
    report = "\n".join(lines) + "\n"
    print(report)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(report[:900_000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
