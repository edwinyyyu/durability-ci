"""Simulated power loss on macOS.

A file system is created on a disk image, and the runs write to it one after
another. At a chosen step of a run, the image file is cloned: the clone holds
what the file system had written to the disk, not what it still cached. Each
clone is later attached as a disk of its own, and its files are compared with
what the run wrote. The controls, which skip a flush, show whether a clone can
miss a change that was not flushed.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import platform
import plistlib
import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import workload

FILE_SYSTEMS = {"APFS": "APFS", "HFS+": "HFS+J", "exFAT": "ExFAT", "FAT32": "MS-DOS FAT32"}
PUBLISHED = ["temp file flushed", "renamed", "published"]
TRIM_ON_DISK = "log trimmed, another transaction committed"
CASES = [
    *(("publish", step) for step in PUBLISHED),
    ("publish in a new directory", "published"),
    ("publish without the flush after the rename", "renamed, not flushed"),
    ("publish without the flush before the rename", "renamed, data not flushed"),
    ("publish without the flush before the rename", "renamed, data not flushed, another file flushed"),
    ("SQLite commits only", "operation committed"),
    ("SQLite commits only", "operation committed, another file flushed"),
    *(("save with a flushed rename", step) for step in ["operation committed", *PUBLISHED, "log trimmed", TRIM_ON_DISK]),
    ("save with a flushed rename, another writer flushes between them", "renamed"),
    *(
        ("save into a numbered file", step)
        for step in ["numbered file flushed", "published", "log trimmed", TRIM_ON_DISK]
    ),
    *(
        (protocol + workload.FULL_FLUSH, step)
        for protocol, step in [
            ("SQLite commits only", "operation committed"),
            ("save with a flushed rename", "operation committed"),
            ("save with a flushed rename", "log trimmed"),
            ("save into a numbered file", "log trimmed"),
            ("save with a flushed rename", TRIM_ON_DISK),
            ("save into a numbered file", TRIM_ON_DISK),
        ]
    ),
    ("publish in a new directory, its creation not flushed", "published"),
    *(
        ("save with a flushed rename" + workload.SETTING + "journal_mode=WAL" + full, step)
        for full in ["", workload.FULL_FLUSH]
        for step in ["operation committed", *PUBLISHED, "log trimmed", TRIM_ON_DISK]
    ),
    ("save with a flushed rename, another writer flushes between them, set journal_mode=WAL" + workload.FULL_FLUSH, "renamed"),
    *(
        (protocol + workload.SETTING + "journal_mode=PERSIST" + workload.FULL_FLUSH, step)
        for protocol in workload.SPARE_PROTOCOLS
        for step in ["operation committed", "published", "log trimmed", "log trimmed, another transaction committed"]
    ),
    *(
        (protocol + workload.SETTING + "journal_mode=WAL" + workload.FULL_FLUSH, step)
        for protocol in workload.TURBOVEC_PROTOCOLS
        for step in [
            workload.TURBOVEC_RETURNED,
            *(["published"] if workload.STORE_FLUSH in protocol else []),
            "log trimmed",
            "log trimmed, another transaction committed",
        ]
    ),
    *(
        (protocol + setting + workload.FULL_FLUSH, step)
        for protocol in workload.FIRST_PROTOCOLS
        for setting in ["", workload.SETTING + "journal_mode=WAL"]
        for step in ["directory ready", "published", "log trimmed", "log trimmed, another transaction committed"]
    ),
    *(
        ("SQLite commits only" + workload.SETTING + setting + full, step)
        for setting in ["journal_mode=PERSIST", "journal_mode=TRUNCATE", "journal_mode=WAL"]
        for full in ["", workload.FULL_FLUSH]
        for step in ["operation committed", "operation committed, another file flushed"]
    ),
]


# SQLite keeps state for each file it has open in a process, and in WAL mode maps
# one into memory. A process that outlives a disk image would carry that over to
# the next one, so every run and every look at a copy has a process of its own.


def child(action: str, root: str, name: str, protocol: str, *rest: str) -> None:
    if action == "verdict":
        print(workload.verdict(Path(root), name, protocol))
        return
    if action == "create":
        workload.Workload(Path(root), name).create(protocol)
        return
    at, image, clone = rest

    def step(label: str) -> None:
        if label == at:
            subprocess.run(["cp", "-c", image, clone], check=True)
            os._exit(0)  # leaves the database as it is

    workload.Workload(Path(root), name).run(protocol, step)


def in_child(*arguments: object) -> str:
    result = subprocess.run(
        [sys.executable, __file__, "--child", *map(str, arguments)], capture_output=True, text=True, check=False
    )
    if result.returncode:
        return f"PROCESS ended with {result.returncode}: {result.stderr.strip()[-120:]}"
    return result.stdout.strip()


def hdiutil(*arguments: str) -> bytes:
    for attempt in range(5):
        result = subprocess.run(["hdiutil", *arguments], capture_output=True, check=False)
        if result.returncode == 0:
            return result.stdout
        time.sleep(1 + attempt)
    raise RuntimeError(f"hdiutil {arguments}: {result.stderr.decode()[-300:]}")


def attach(image: Path, at: Path) -> str:
    at.mkdir(exist_ok=True)
    output = plistlib.loads(hdiutil("attach", "-plist", "-nobrowse", "-mountpoint", str(at), str(image)))
    return output["system-entities"][0]["dev-entry"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--trials", type=int, default=4)
    parser.add_argument("--fs", nargs="*", default=list(FILE_SYSTEMS))
    parser.add_argument("--only", default="", help="run the protocols whose name contains one of these, separated by |")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--out", default="results-macos.json")
    arguments = parser.parse_args()
    CASES[:] = [case for case in CASES if any(part in case[0] for part in arguments.only.split("|"))]
    version = f"macOS {platform.mac_ver()[0]}, Darwin {platform.release()}, {platform.machine()}, SQLite {sqlite3.sqlite_version}"
    print(version, flush=True)
    work = arguments.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    results, lines = {}, [f"## {version}", "", f"{arguments.trials} trials per case.", ""]
    for file_system in arguments.fs:
        image, live, check = work / "live.dmg", work / "live", work / "check"
        image.unlink(missing_ok=True)
        hdiutil("create", "-size", "320m", "-fs", FILE_SYSTEMS[file_system], "-volname", "CRASH", str(image))
        device = attach(image, live)
        rng = random.Random(20261215)
        plan = [(case, f"t{trial}c{number}") for trial in range(arguments.trials) for number, case in enumerate(CASES)]
        rng.shuffle(plan)
        for (protocol, _), name in plan:
            in_child("create", live, name, protocol)
        hdiutil("detach", device)
        device = attach(image, live)
        os.sync()
        time.sleep(3)
        clones = []
        for (protocol, at), name in plan:
            clone = work / f"{name}.dmg"

            in_child("run", live, name, protocol, at, image, clone)
            if clone.exists():
                clones.append((protocol, at, name, clone))
            time.sleep(rng.uniform(0.02, 0.2))
        assert len(clones) == len(plan), "a step was not reached"
        hdiutil("detach", "-force", device)
        found: dict = collections.defaultdict(collections.Counter)
        for protocol, at, name, clone in clones:
            try:
                device = attach(clone, check)
            except RuntimeError as error:
                found[protocol, at][f"FILE SYSTEM does not mount: {str(error)[-120:]}"] += 1
            else:
                found[protocol, at][in_child("verdict", check, name, protocol)] += 1
                hdiutil("detach", "-force", device)
            clone.unlink()
        image.unlink()
        results[file_system] = [[*key, dict(counts)] for key, counts in found.items()]
        lines += [f"### {file_system}", "", "| Sequence | Copied after | What a restart finds |", "|---|---|---|"]
        for case in CASES:
            lines.append(f"| {case[0]} | {case[1]} | " + "<br>".join(f"{n}x {o}" for o, n in found[case].items()) + " |")
        lines.append("")
        print(f"{file_system} done", flush=True)
    report = "\n".join(lines) + "\n"
    print(report)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(report)
    Path(arguments.out).write_text(json.dumps({"version": version, "trials": arguments.trials, "results": results}, indent=1))
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        child(*sys.argv[2:])
    else:
        sys.exit(main())
