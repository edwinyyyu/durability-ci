/* Linux, loaded with LD_PRELOAD. While CRASH_OTHER names a file, another writer
 * flushes that file before each fsync and after each rename of this process. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <unistd.h>

static void other_writer(void) {
    const char *path = getenv("CRASH_OTHER");
    if (!path) return;
    int fd = syscall(SYS_openat, AT_FDCWD, path, O_RDWR);
    if (fd < 0) abort();
    static char block[4096];
    block[0]++;
    if (syscall(SYS_write, fd, block, sizeof block) != sizeof block || syscall(SYS_fsync, fd)) abort();
    syscall(SYS_close, fd);
}

int fsync(int fd) {
    other_writer();
    return syscall(SYS_fsync, fd);
}

int rename(const char *from, const char *to) {
    int result = syscall(SYS_renameat2, AT_FDCWD, from, AT_FDCWD, to, 0);
    if (!result) other_writer();
    return result;
}
