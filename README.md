# durability-ci

Simulated power loss on Windows, Linux, and macOS file systems, for the index
files of MemMachine's SQLite vector store. Its results are the evidence in
MemMachine pull request 1460, "Publish vector index files atomically and
durably".

## The scripts

- `crash_sim.py`, Windows: creates NTFS, exFAT, or FAT32 on a small virtual
  disk and runs sequences of file operations on it. After a sequence, or at a
  chosen step of one, it copies every block of the disk through the raw disk
  device, which sits below the file system and its cache. Each copy is later
  attached as a disk of its own, and the script reports which files it holds
  and what they contain.
- `linux_crash_sim.py`, Linux: serves the disk to the kernel as a network block
  device and records every write and every flush. It then rebuilds the disk as
  a power failure at each point could leave it, mounts it, and looks at the
  files. The file systems are ext4, XFS, btrfs, FAT32, and exFAT.
- `macos_crash_sim.py`, macOS: creates APFS, HFS+, exFAT, or FAT32 on a disk
  image and clones the image file at a chosen step. Each clone is later
  attached as a disk of its own.
- `workload.py`: the sequences that the three scripts run. They include what
  the store writes around a save (a SQLite commit, the publication of the
  index, and the commit that trims its log), alternatives to it, and turbovec's
  own saves. `verdict` reads what a copy holds, as a restarted store would.
- `index_persistence.py`: the store's helper that publishes an index file,
  copied from MemMachine. A note at its top says what changed.
- `crash_shim.c`: on Linux, loaded with `LD_PRELOAD`. While `CRASH_OTHER` names
  a file, another writer flushes that file before each `fsync` and after each
  `rename` of the process.
- `unreadable_load.py`: on Linux, run by hand. It loads, with hnswlib and
  USearch, an index that a simulated power failure left unreadable on FAT32.
- `selftest.py`: runs some of the sequences in a directory with no simulated
  power failure, and prints what `verdict` finds after each step.
- `windows_checks.py`: runs the calls that the helper relies on and records
  what each did: a rename over a file that `os.open` holds open, `os.fsync`
  through a read-only and a read-write descriptor, and `os.open` on a
  directory. With `--expect-windows` it fails if a result differs from what the
  helper's text says of Windows. It also records what removing the temp file
  of a publication in progress does.
- `simulate_power_failure.py`, Windows, Linux, and macOS: needs only Python and
  the file system tools. It runs the same general cases on every system: new
  and replaced files, new directories, SQLite commits in each journal mode, and
  copies at random moments during long runs of commits. It does not use the
  other scripts.

Controls leave a flush out, to show that a copy can miss a change that was not
flushed.

## Running it

The workflow `.github/workflows/crash-sim.yml` runs on a push to `main` and by
hand, with these inputs:

- `systems`: any of `windows`, `linux`, and `macos`.
- `only`: run only the sequences whose name contains one of these, separated by
  `|`.
- `linux_fs`: the Linux file systems, separated by spaces.
- `trials`: trials per sequence on Windows and macOS.

The Windows job runs on Windows Server 2022 and 2025, with NTFS, exFAT, and
FAT32 on each. Each job uploads its results as a `results-*.json` artifact.

The workflow `.github/workflows/windows-checks.yml` runs `windows_checks.py`
on Windows Server 2022 and 2025 with Python 3.12, 3.13, and 3.14, and records
the same calls on Linux and macOS. It runs by hand, and on a push to `main`
that changes the script, the helper, or the workflow.

The workflow `.github/workflows/simulate-power-failure.yml` runs
`simulate_power_failure.py` on Windows Server 2022 and 2025, Ubuntu 24.04, and
macOS, on each of their file systems.

## Limits

- A copy holds what the file system had written to the disk. No copy can show
  whether a physical drive completes a flush.
- On Windows and macOS a copy is taken between two operations of a sequence,
  and a write that the system issues while the copy runs can be in it. On
  Linux the disk is rebuilt at every point.

## License

Apache License 2.0. See `LICENSE`.
