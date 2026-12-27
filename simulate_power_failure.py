"""Show what a power failure right after a file change or an SQLite commit would leave on the disk.

Each case changes files on a disk image, and then copies the image while it is still mounted. The copy has what the file
system wrote to its disk, and not what it still held in memory. The script then mounts the copy and reads it. It cannot
show whether a physical drive keeps what it was told to write.

- On macOS, run it as a normal user, with APFS, HFS+J, ExFAT, or "MS-DOS FAT32".
- On Linux, run it as root in a disposable container or virtual machine that has the mkfs programs, with ext4, xfs,
  btrfs, exfat, or vfat.
- On Windows, run it as an administrator on a disposable computer, with NTFS, exFAT, or FAT32. It uses the drive letters
  S and T, and skips the flushes of directories, which Python cannot open there.

    python simulate_power_failure.py FILE_SYSTEM files
    python simulate_power_failure.py FILE_SYSTEM commits COMMIT_COUNT [JOURNAL_MODE]
    python simulate_power_failure.py FILE_SYSTEM records
    python simulate_power_failure.py FILE_SYSTEM databases
    python simulate_power_failure.py FILE_SYSTEM moments COPY_COUNT [JOURNAL_MODE]

The "moments" test copies the disk at random moments while another process commits. Each copy must be of a single
moment. So on Linux, TMPDIR must be on a file system that supports reflinks, such as XFS. On Windows, the test pauses
the process, and reads the disk until two reads in a row are the same.

Each commit writes at least 10 pages, so 100 commits are enough for SQLite to checkpoint in WAL mode, which it does by
default after 1,000 pages.
"""

import ctypes
import os
import pathlib
import platform
import plistlib
import random
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"
DISK_SIZE_MEBIBYTES = {"linux": 1000, "win32": 200}.get(sys.platform, 400)
MEBIBYTE = 1024 * 1024
VHD_FOOTER_SIZE_BYTES = 512
PROCESS_SUSPEND_RESUME = 0x0800
TRIAL_COUNT = 3
FULL_FLUSH = ["fullfsync=ON"]
SETTINGS = [
    ["journal_mode=DELETE"],
    ["journal_mode=DELETE", "synchronous=EXTRA"],
    ["journal_mode=TRUNCATE"],
    ["journal_mode=PERSIST"],
    ["journal_mode=WAL", "synchronous=FULL"],
    ["journal_mode=WAL", "synchronous=NORMAL"],
]
OLD_CONTENT, NEW_CONTENT = b"old " * 20_000, b"new " * 20_000

COMMIT_PROGRAM = """
import sqlite3, sys
database_path, commit_count, *pragmas = sys.argv[1:]
connection = sqlite3.connect(database_path, isolation_level=None)
for pragma in pragmas:
    connection.execute(f"PRAGMA {pragma}").fetchall()
for _ in range(int(commit_count)):
    connection.execute("INSERT INTO item (body) VALUES (randomblob(40000))")
print("ready", flush=True)
sys.stdin.read()  # The caller copies the disk now, and then kills this process, so that it never closes the connection.
"""
ENDLESS_COMMIT_PROGRAM = """
import os, random, sqlite3, sys
print(os.getpid(), flush=True)
database_path, count_path, *pragmas = sys.argv[1:]
connection = sqlite3.connect(database_path, isolation_level=None)
for pragma in pragmas:
    connection.execute(f"PRAGMA {pragma}").fetchall()
count_file, commit_count = open(count_path, "r+b", buffering=0), 0
while True:
    connection.execute("BEGIN")
    connection.execute("INSERT INTO item (body) VALUES (randomblob(?))", (random.choice([100, 40000, 200000]),))
    connection.execute("DELETE FROM item WHERE id = ?", (commit_count - 300,))  # Do not fill the disk.
    connection.execute("COMMIT")
    commit_count += 1
    count_file.seek(0)
    count_file.write(b"%09d" % commit_count)
"""
READ_PROGRAM = """
import sqlite3, sys
try:
    connection = sqlite3.connect(sys.argv[1])
    check = connection.execute("PRAGMA integrity_check").fetchone()[0]
    last_id = connection.execute("SELECT coalesce(max(id), 0) FROM item").fetchone()[0]
    lost_count = int(sys.argv[2]) - last_id
    print("damaged" if check != "ok" else f"lost {lost_count}" if lost_count > 0 else "kept")
except sqlite3.Error as error:
    print("does not open:", error)
"""


def run(*arguments):
    return subprocess.run([str(argument) for argument in arguments], capture_output=True, check=True).stdout


class Disk:
    def __init__(self, file_system, directory):
        self.image_path = directory / ("live.vhd" if IS_WINDOWS else "live.dmg")
        self.mount_path = pathlib.Path("T:/") if IS_WINDOWS else directory / "live"
        self.copy_mount_path = pathlib.Path("S:/") if IS_WINDOWS else directory / "copy"
        if IS_WINDOWS:
            create_windows_disk(self.image_path, file_system)
        elif IS_MACOS:
            run(
                "hdiutil",
                "create",
                "-size",
                f"{DISK_SIZE_MEBIBYTES}m",
                "-fs",
                file_system,
                "-volname",
                "PROBE",
                self.image_path,
            )
        else:
            run("truncate", "-s", f"{DISK_SIZE_MEBIBYTES}m", self.image_path)
            options = ["-F", "32"] if file_system == "vfat" else []
            run(f"mkfs.{file_system}", *options, self.image_path)
        self.device = mount(self.image_path, self.mount_path)

    def remount(self):
        """Write everything so far to the image."""
        unmount(self.device, self.mount_path)
        self.device = mount(self.image_path, self.mount_path)

    def copy(self, copy_path, writer=None):
        """Copy the disk at one moment. If a process still writes, the writer is its ID and its count file.

        Return the number of commits that the writer had finished before the copy.
        """
        commit_count = int(writer[1].read_bytes()) if writer else None
        if IS_WINDOWS:
            commit_count = copy_windows_disk(self.image_path, self.device, copy_path, writer)
        else:
            option = "-c" if IS_MACOS else "--reflink=always" if writer else "--sparse=always"
            run("cp", option, self.image_path, copy_path)
        return commit_count


def run_powershell(script):
    script = "$ErrorActionPreference = 'Stop'\n" + script
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stdout.decode(errors="replace") + result.stderr.decode(errors="replace"))
    return result.stdout.decode(errors="replace")


def create_windows_disk(image_path, file_system):
    script_path = image_path.with_suffix(".txt")
    script_path.write_text(f'create vdisk file="{image_path}" maximum={DISK_SIZE_MEBIBYTES} type=fixed\n')
    run("diskpart", "/s", script_path)
    run_powershell(f"""
        $disk = Mount-DiskImage -ImagePath '{image_path}' -PassThru | Get-Disk
        Initialize-Disk -Number $disk.Number -PartitionStyle MBR
        New-Partition -DiskNumber $disk.Number -UseMaximumSize -DriveLetter T | Out-Null
        Format-Volume -DriveLetter T -FileSystem {file_system} -Confirm:$false | Out-Null
        Write-VolumeCache -DriveLetter T
        Dismount-DiskImage -ImagePath '{image_path}' | Out-Null
    """)


def mount_windows_disk(image_path, mount_path):
    output = run_powershell(f"""
        $disk = Mount-DiskImage -ImagePath '{image_path}' -PassThru | Get-Disk
        if ($disk.IsOffline) {{ Set-Disk -Number $disk.Number -IsOffline $false }}
        if ($disk.IsReadOnly) {{ Set-Disk -Number $disk.Number -IsReadOnly $false }}
        $partition = Get-Partition -DiskNumber $disk.Number | Select-Object -First 1
        if ($partition.DriveLetter -ne '{mount_path.drive[0]}') {{
            $partition | Set-Partition -NewDriveLetter {mount_path.drive[0]}
        }}
        Write-Output ("DISK=" + $disk.Number)
    """)
    for _ in range(40):
        if mount_path.is_dir():
            break
        time.sleep(0.25)
    return image_path, int(output.split("DISK=")[1].split()[0])


def read_windows_disk(disk_number):
    """Read the raw disk, below the file system and its cache."""
    with open(rf"\\.\PhysicalDrive{disk_number}", "rb", buffering=0) as raw_disk:
        chunks = [raw_disk.read(MEBIBYTE) for _ in range(DISK_SIZE_MEBIBYTES)]
    content = b"".join(chunks)
    assert len(content) == DISK_SIZE_MEBIBYTES * MEBIBYTE
    return content


def change_windows_process(process_id, function_name):
    """Pause or resume a process. It must report its own ID, because python.exe can be a launcher for another."""
    kernel32, ntdll = ctypes.WinDLL("kernel32"), ctypes.WinDLL("ntdll")
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, process_id)
    status = getattr(ntdll, function_name)(ctypes.c_void_p(handle))
    kernel32.CloseHandle(ctypes.c_void_p(handle))
    if status != 0:
        raise RuntimeError(f"{function_name} failed with status {status & 0xFFFFFFFF:#x}")


def copy_windows_disk(image_path, device, copy_path, writer):
    commit_count = None
    if writer:
        process_id, count_path = writer
        change_windows_process(process_id, "NtSuspendProcess")
        commit_count = int(count_path.read_bytes())
    content = read_windows_disk(device[1])
    for _ in range(20):
        previous_content, content = content, read_windows_disk(device[1])
        if content == previous_content:
            break
    else:
        raise RuntimeError("the disk kept changing while it was read")
    with open(image_path, "rb") as image:
        image.seek(DISK_SIZE_MEBIBYTES * MEBIBYTE)
        footer = image.read(VHD_FOOTER_SIZE_BYTES)
    copy_path.write_bytes(content + footer)
    if writer:  # Only now, because its flushes make the copy slow to save.
        assert int(count_path.read_bytes()) == commit_count, "the writer was not paused"
        change_windows_process(process_id, "NtResumeProcess")
    return commit_count


def mount(image_path, mount_path):
    if IS_WINDOWS:
        return mount_windows_disk(image_path, mount_path)
    mount_path.mkdir(exist_ok=True)
    if not IS_MACOS:
        # Copies of a btrfs disk have the same ID, so make the kernel forget the disk that it saw last.
        subprocess.run(["btrfs", "device", "scan", "--forget"], capture_output=True, check=False)
        run("mount", "-o", "loop", image_path, mount_path)
        return None
    output = run("hdiutil", "attach", "-plist", "-nobrowse", "-mountpoint", mount_path, image_path)
    return plistlib.loads(output)["system-entities"][0]["dev-entry"]


def unmount(device, mount_path):
    if IS_WINDOWS:
        run_powershell(f"""
            Write-VolumeCache -DriveLetter {mount_path.drive[0]} -ErrorAction SilentlyContinue
            Dismount-DiskImage -ImagePath '{device[0]}' | Out-Null
        """)
    elif IS_MACOS:
        for _ in range(20):  # The disk can be busy for a moment, such as when Spotlight reads it.
            if subprocess.run(["hdiutil", "detach", "-force", device], capture_output=True).returncode == 0:
                return
            time.sleep(1)
        raise RuntimeError(f"{device} is still busy")
    else:
        run("umount", mount_path)


def flush(file_path, name):
    if IS_WINDOWS and file_path.is_dir():
        return
    file_descriptor = os.open(file_path, os.O_RDONLY if file_path.is_dir() else os.O_RDWR | getattr(os, "O_BINARY", 0))
    if name == "F_FULLFSYNC":
        import fcntl

        fcntl.fcntl(file_descriptor, fcntl.F_FULLFSYNC)
    else:
        os.fsync(file_descriptor)
    os.close(file_descriptor)


def change_file(change, flush_name, directory):
    """Change directory/file, which has the old content, or create directory/new."""
    file_path, new_path = directory / "file", directory / "new"
    if "new directories" in change:
        new_path = directory / "outer" / "inner" / "new"
        new_path.parent.mkdir(parents=True)
    if change == "create a file, flush the file":
        new_path.write_bytes(NEW_CONTENT)
        flushed_paths = [new_path]
    elif change == "create a file in new directories, flush the file and its directory":
        new_path.write_bytes(NEW_CONTENT)
        flushed_paths = [new_path, new_path.parent]
    elif change == "create a file in new directories, flush the file and every directory":
        new_path.write_bytes(NEW_CONTENT)
        flushed_paths = [new_path, new_path.parent, new_path.parent.parent, directory]
    elif change == "create a file, flush the file and its directory":
        new_path.write_bytes(NEW_CONTENT)
        flushed_paths = [new_path, directory]
    else:
        new_path.write_bytes(NEW_CONTENT)
        if flush_name:
            flush(new_path, flush_name)
        new_path.replace(file_path)
        flushed_paths = {
            "replace, flush only the new file before": [],
            "replace, then flush the directory": [directory],
            "replace, then flush the file and the directory": [file_path, directory],
        }[change]
    if flush_name:
        for flushed_path in flushed_paths:
            flush(flushed_path, flush_name)


def describe_file(change, directory):
    name = "outer/inner/new" if "new directories" in change else "new" if change.startswith("create") else "file"
    file_path = directory / name
    try:
        content = file_path.read_bytes()
    except FileNotFoundError:
        return "missing"
    except OSError as error:
        return f"unreadable ({error.strerror})"
    known_contents = {OLD_CONTENT: "old", NEW_CONTENT: "new", b"": "empty", bytes(len(NEW_CONTENT)): "zeros"}
    return known_contents.get(content, "other content")


def print_outcomes(name, outcomes):
    print(f"{name}: {', '.join(outcomes)}", flush=True)


def test_files(disk, directory):
    changes = [
        "create a file, flush the file",
        "create a file, flush the file and its directory",
        "create a file in new directories, flush the file and its directory",
        "create a file in new directories, flush the file and every directory",
        "replace, flush only the new file before",
        "replace, then flush the directory",
        "replace, then flush the file and the directory",
    ]
    flush_names = [None, "fsync", "F_FULLFSYNC"] if IS_MACOS else [None, "fsync"]
    cases = [(change, name, trial) for change in changes for name in flush_names for trial in range(TRIAL_COUNT)]
    for number, _ in enumerate(cases):
        case_path = disk.mount_path / f"case{number}"
        case_path.mkdir()
        (case_path / "file").write_bytes(OLD_CONTENT)
    disk.remount()
    for number, (change, flush_name, _) in enumerate(cases):
        change_file(change, flush_name, disk.mount_path / f"case{number}")
        disk.copy(directory / f"copy{number}.vhd")
    unmount(disk.device, disk.mount_path)
    outcomes = {}
    for number, (change, flush_name, _) in enumerate(cases):
        copy_path = directory / f"copy{number}.vhd"
        device = mount(copy_path, disk.copy_mount_path)
        outcome = describe_file(change, disk.copy_mount_path / f"case{number}")
        outcomes.setdefault((change, flush_name or "no flush"), []).append(outcome)
        unmount(device, disk.copy_mount_path)
    for (change, flush_name), found in outcomes.items():
        print_outcomes(f"{change}, {flush_name}", found)


def test_commits(disk, directory, commit_count, journal_mode=""):
    settings = SETTINGS + ([pragmas + FULL_FLUSH for pragmas in SETTINGS] if IS_MACOS else [])
    cases = [pragmas for pragmas in settings if journal_mode in pragmas[0] for _ in range(TRIAL_COUNT)]
    for number, _ in enumerate(cases):
        case_path = disk.mount_path / f"case{number}"
        case_path.mkdir()
        connection = sqlite3.connect(case_path / "probe.db")
        connection.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, body BLOB)")
        connection.close()
    disk.remount()
    for number, pragmas in enumerate(cases):
        database_path = disk.mount_path / f"case{number}" / "probe.db"
        command = [sys.executable, "-c", COMMIT_PROGRAM, database_path, str(commit_count), *pragmas]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            assert process.stdout.readline().strip() == b"ready"
            disk.copy(directory / f"copy{number}.vhd")
            process.kill()
    unmount(disk.device, disk.mount_path)
    outcomes = {}
    for number, pragmas in enumerate(cases):
        copy_path = directory / f"copy{number}.vhd"
        device = mount(copy_path, disk.copy_mount_path)
        database_path = disk.copy_mount_path / f"case{number}" / "probe.db"
        outcome = run(sys.executable, "-c", READ_PROGRAM, database_path, commit_count).decode().strip()
        outcomes.setdefault(", ".join(pragmas), []).append(outcome)
        unmount(device, disk.copy_mount_path)
    for name, found in outcomes.items():
        print_outcomes(f"{commit_count} commits, {name}", found)


def change_record(disk, directory, pragmas, copy_path):
    """Write version 2 under a new name, record the name, and delete version 1."""
    best_flush = "F_FULLFSYNC" if IS_MACOS else "fsync"
    (directory / "version2").write_bytes(NEW_CONTENT)
    flush(directory / "version2", best_flush)
    flush(directory, best_flush)
    connection = sqlite3.connect(directory / "database" / "probe.db", isolation_level=None)
    for pragma in pragmas:
        connection.execute(f"PRAGMA {pragma}").fetchall()
    connection.execute("UPDATE current SET name = 'version2'")
    (directory / "version1").unlink()
    flush(directory, best_flush)
    if IS_WINDOWS:
        # A flush of another file in the directory writes the deletion.
        (directory / "other").write_bytes(NEW_CONTENT)
        flush(directory / "other", best_flush)
    disk.copy(copy_path)
    connection.close()


def describe_record(directory):
    program = (
        "import sqlite3, sys; print(sqlite3.connect(sys.argv[1]).execute('SELECT name FROM current').fetchone()[0])"
    )
    result = subprocess.run(
        [sys.executable, "-c", program, directory / "database" / "probe.db"], capture_output=True, text=True
    )
    if result.returncode:
        return "database: " + result.stderr.strip().splitlines()[-1]
    name = result.stdout.strip()
    return f"{name} recorded, file {'exists' if (directory / name).exists() else 'MISSING'}"


def test_records(disk, directory):
    cases = [pragmas + FULL_FLUSH * IS_MACOS for pragmas in SETTINGS for _ in range(TRIAL_COUNT)]
    for number, _ in enumerate(cases):
        case_path = disk.mount_path / f"case{number}"
        case_path.mkdir()
        (case_path / "version1").write_bytes(OLD_CONTENT)
        (case_path / "database").mkdir()
        with sqlite3.connect(case_path / "database" / "probe.db") as connection:
            connection.execute("CREATE TABLE current AS SELECT 'version1' AS name")
        connection.close()
    disk.remount()
    for number, pragmas in enumerate(cases):
        change_record(disk, disk.mount_path / f"case{number}", pragmas, directory / f"copy{number}.vhd")
    unmount(disk.device, disk.mount_path)
    outcomes = {}
    for number, pragmas in enumerate(cases):
        device = mount(directory / f"copy{number}.vhd", disk.copy_mount_path)
        outcomes.setdefault(", ".join(pragmas), []).append(describe_record(disk.copy_mount_path / f"case{number}"))
        unmount(device, disk.copy_mount_path)
    for name, found in outcomes.items():
        print_outcomes(f"new name, record, delete the old file, {name}", found)


def test_databases(disk, directory):
    """Create a database in two new directories, and commit five times."""
    best_flush = "F_FULLFSYNC" if IS_MACOS else "fsync"
    cases = [
        (are_directories_flushed, pragmas + FULL_FLUSH * IS_MACOS)
        for are_directories_flushed in (False, True)
        for pragmas in SETTINGS
        for _ in range(TRIAL_COUNT)
    ]
    for number, _ in enumerate(cases):
        (disk.mount_path / f"case{number}").mkdir()
    disk.remount()
    for number, (are_directories_flushed, pragmas) in enumerate(cases):
        case_path = disk.mount_path / f"case{number}"
        database_path = case_path / "outer" / "inner" / "probe.db"
        database_path.parent.mkdir(parents=True)
        if are_directories_flushed:
            for new_path in (database_path.parent, database_path.parent.parent, case_path):
                flush(new_path, best_flush)
        connection = sqlite3.connect(database_path, isolation_level=None)
        for pragma in pragmas:
            connection.execute(f"PRAGMA {pragma}").fetchall()
        connection.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, body BLOB)")
        for _ in range(5):
            connection.execute("INSERT INTO item (body) VALUES (randomblob(4000))")
        disk.copy(directory / f"copy{number}.vhd")
        connection.close()
    unmount(disk.device, disk.mount_path)
    outcomes = {}
    for number, case in enumerate(cases):
        device = mount(directory / f"copy{number}.vhd", disk.copy_mount_path)
        database_path = disk.copy_mount_path / f"case{number}" / "outer" / "inner" / "probe.db"
        outcome = "database MISSING"
        if database_path.exists():
            outcome = run(sys.executable, "-c", READ_PROGRAM, database_path, 5).decode().strip()
        outcomes.setdefault((case[0], ", ".join(case[1])), []).append(outcome)
        unmount(device, disk.copy_mount_path)
    for (are_directories_flushed, name), found in outcomes.items():
        state = "flushed" if are_directories_flushed else "not flushed"
        print_outcomes(f"new database, new directories {state}, 5 commits, {name}", found)


def test_moments(disk, directory, copy_count, journal_mode=""):
    for pragmas in SETTINGS:
        if journal_mode not in pragmas[0]:
            continue
        pragmas = pragmas + FULL_FLUSH * IS_MACOS
        database_path = disk.mount_path / f"{'-'.join(pragmas)}.db"
        with sqlite3.connect(database_path) as connection:
            connection.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, body BLOB)")
        connection.close()
        disk.remount()
        count_path = directory / "count"
        count_path.write_bytes(b"000000000")
        command = [sys.executable, "-c", ENDLESS_COMMIT_PROGRAM, database_path, count_path, *pragmas]
        writer = subprocess.Popen(command, stdout=subprocess.PIPE)
        process_id = int(writer.stdout.readline())
        time.sleep(0.5)
        commit_counts = []
        try:
            for number in range(copy_count):
                time.sleep(random.random() / 4)
                assert writer.poll() is None, "the writer stopped"
                started_at = time.monotonic()
                commit_counts.append(disk.copy(directory / f"copy{number}.vhd", (process_id, count_path)))
                seconds = time.monotonic() - started_at
                print(f"copy {number} at {commit_counts[-1]} commits, {seconds:.1f} s", file=sys.stderr, flush=True)
        finally:
            if writer.poll() is None:
                os.kill(process_id, signal.SIGTERM if IS_WINDOWS else signal.SIGKILL)
            writer.wait()
            writer.stdout.close()
        unmount(disk.device, disk.mount_path)
        outcomes = {}
        for number, commit_count in enumerate(commit_counts):
            device = mount(directory / f"copy{number}.vhd", disk.copy_mount_path)
            copied_path = disk.copy_mount_path / database_path.name
            outcome = run(sys.executable, "-c", READ_PROGRAM, copied_path, commit_count).decode().strip()
            outcome = "lost commits" if outcome.startswith("lost") else outcome
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
            unmount(device, disk.copy_mount_path)
            (directory / f"copy{number}.vhd").unlink()
        counts = [f"{count} {outcome}" for outcome, count in outcomes.items()]
        print_outcomes(f"{copy_count} copies during {commit_counts[-1]} commits, {', '.join(pragmas)}", counts)
        disk.device = mount(disk.image_path, disk.mount_path)
        database_path.unlink()
    unmount(disk.device, disk.mount_path)


def main():
    file_system, test_name, *arguments = sys.argv[1:]
    print(f"{platform.platform()}, Python {platform.python_version()}, SQLite {sqlite3.sqlite_version}, {file_system}")
    with tempfile.TemporaryDirectory() as temporary_directory:
        directory = pathlib.Path(temporary_directory).resolve()
        disk = Disk(file_system, directory)
        if test_name == "files":
            test_files(disk, directory)
        elif test_name == "records":
            test_records(disk, directory)
        elif test_name == "databases":
            test_databases(disk, directory)
        elif test_name == "moments":
            test_moments(disk, directory, int(arguments[0]), *arguments[1:])
        else:
            test_commits(disk, directory, int(arguments[0]), *arguments[1:])


main()
