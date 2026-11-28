// dm_log for a test that links the host's Rust library without the host: the library's panic handler writes its line through it (dm/host/rust/src/sys.rs)
#include <stdarg.h>
#include <stdio.h>

void dm_log(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
}
