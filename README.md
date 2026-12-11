# windows-ci

Simulated power loss on Windows file systems.

`crash_sim.py` creates a file system on a small virtual disk, runs a sequence
of file operations, and straight afterwards copies every block of the disk
through the raw disk device, which sits below the file system and its cache.
The copy is what a power cut at that instant would leave. Each copy is then
attached as its own disk, Windows mounts it as it would after a crash, and
the script reports which files are there and what they hold.

Every sequence that ends in a flush has a control without one.

The workflow runs it on NTFS and exFAT, on two Windows Server versions. The
results are in each job's summary and in its `results-*.json` artifact.

## Limits

- A copy holds every write the file system issued before the copy finished.
  It cannot show whether a physical drive would have honored a flush command.
- A write issued in the instant after a sequence can make a copy look better
  than the worst case. The controls show how often that happens.
- The results describe the Windows versions the workflow ran on.
