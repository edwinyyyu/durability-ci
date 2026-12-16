"""Load a FAT32 index that a power failure left unreadable, with the two search libraries.

Linux only. The store's sequence runs with real index files as its content. At
the first disk whose index cannot be read although the trim is on it, each
library loads that index in a process of its own, before and after a repair.
"""

from __future__ import annotations

import errno
import subprocess
import sys
import tempfile
from pathlib import Path

import hnswlib
import numpy
import usearch
from usearch.index import Index

import linux_crash_sim as sim
import workload

NDIM, COUNT = 32, 2000
LOAD = {
    "hnswlib": """
import hnswlib, sys
index = hnswlib.Index(space="cosine", dim=32)
index.load_index(sys.argv[1], allow_replace_deleted=True)
print("LOADS with", index.get_current_count(), "vectors")
""",
    "usearch": """
import sys
from pathlib import Path
from usearch.index import Index
index = Index(ndim=32, metric="cos")
index.load(Path(sys.argv[1]))
print("LOADS with", len(index), "vectors")
""",
}


def index_bytes(library: str, seed: int) -> bytes:
    vectors = numpy.random.default_rng(seed).standard_normal((COUNT, NDIM)).astype(numpy.float32)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "i.idx"
        if library == "hnswlib":
            index = hnswlib.Index(space="cosine", dim=NDIM)
            index.init_index(max_elements=COUNT, allow_replace_deleted=True)
            index.add_items(vectors, numpy.arange(COUNT))
            index.save_index(str(path))
        else:
            index = Index(ndim=NDIM, metric="cos")
            index.add(numpy.arange(COUNT), vectors)
            index.save(path)
        return path.read_bytes()


def load(library: str, path: Path) -> str:
    done = subprocess.run([sys.executable, "-c", LOAD[library], str(path)], capture_output=True, text=True, check=False)
    if done.returncode == 0:
        return done.stdout.strip()
    if done.returncode < 0:
        return f"process killed by signal {-done.returncode}"
    return "raises " + done.stderr.strip().splitlines()[-1][:160]


def read_error(path: Path) -> str:
    try:
        return f"reads, {len(path.read_bytes())} bytes"
    except OSError as error:
        return f"unreadable, {errno.errorcode[error.errno]}"


def main() -> None:
    print("hnswlib", getattr(hnswlib, "__version__", "?"), "usearch", usearch.__version__, flush=True)
    sim.WORK.mkdir(exist_ok=True)
    backing = Path("/var/tmp/unreadable-load.xfs")  # `look_once` makes reflink copies
    sim.sh("truncate", "-s", "2G", str(backing))
    sim.sh("mkfs.xfs", "-q", "-f", "-m", "reflink=1", str(backing))
    sim.STORE.mkdir(exist_ok=True)
    sim.sh("mount", "-o", "loop", str(backing), str(sim.STORE))
    real = workload.payload
    protocol = "save with a flushed rename, another writer flushes between them"
    for library in LOAD:
        contents = {"run:old": index_bytes(library, 1), "run:new": index_bytes(library, 2)}
        workload.payload = lambda label, size=0, contents=contents: contents.get(label) or (real(label, size) if size else real(label))
        good = sim.WORK / "good.idx"
        good.write_bytes(contents["run:new"])
        print(f"{library}: a good index: {load(library, good)}", flush=True)
        base, events = sim.record("vfat", protocol)
        disk, pending = sim.STORE / "disk.img", []
        disk.write_bytes(base)
        for number, event in enumerate(events):
            if event[0] == "write":
                pending.append((event[1], event[2]))
                continue
            if event[0] != "flush":
                continue
            sim.patch(disk, pending)
            pending = []
            found = sim.look_once(disk, "vfat", protocol, repair=False)
            if found.startswith("INDEX unusable") and "not in the log" in found:
                break
        else:
            raise SystemExit("no disk with the trim and an unreadable index")
        print(f"{library}: at event {number}: {found}", flush=True)
        for repair in (False, True):
            if repair:
                sim.sh(*sim.REPAIR["vfat"], str(disk), check=False)
            at = sim.WORK / "check"
            at.mkdir(exist_ok=True)
            sim.sh("mount", "-o", "loop", str(disk), str(at))
            path = at / "index" / "run.idx"
            size = path.stat().st_size
            print(f"{library}: {'after a repair' if repair else 'as left'}: size {size} of {len(contents['run:new'])}, {read_error(path)}; {load(library, path)}", flush=True)
            sim.sh("umount", str(at))


if __name__ == "__main__":
    main()
