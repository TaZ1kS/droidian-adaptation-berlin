#include <stddef.h>
#include <stdint.h>

typedef long ssize_t;

extern int *__errno(void);

#define AT_FDCWD (-100)

#if defined(__aarch64__)
#define SYS_readlinkat 78

static inline long raw_readlinkat(int dirfd, const char *path, char *buf, size_t bufsiz) {
    register long x0 __asm__("x0") = (long)dirfd;
    register long x1 __asm__("x1") = (long)path;
    register long x2 __asm__("x2") = (long)buf;
    register long x3 __asm__("x3") = (long)bufsiz;
    register long x8 __asm__("x8") = SYS_readlinkat;
    __asm__ volatile("svc #0"
                     : "+r"(x0)
                     : "r"(x1), "r"(x2), "r"(x3), "r"(x8)
                     : "memory");
    return x0;
}
#elif defined(__arm__)
#define SYS_readlinkat 332

static inline long raw_readlinkat(int dirfd, const char *path, char *buf, size_t bufsiz) {
    register long r0 __asm__("r0") = (long)dirfd;
    register long r1 __asm__("r1") = (long)path;
    register long r2 __asm__("r2") = (long)buf;
    register long r3 __asm__("r3") = (long)bufsiz;
    register long r7 __asm__("r7") = SYS_readlinkat;
    __asm__ volatile("svc #0"
                     : "+r"(r0)
                     : "r"(r1), "r"(r2), "r"(r3), "r"(r7)
                     : "memory");
    return r0;
}
#else
#error "Unsupported architecture"
#endif

static ssize_t fix_readlinkat(int dirfd, const char *path, char *buf, size_t bufsiz) {
    long r = raw_readlinkat(dirfd, path, buf, bufsiz);
    if (r < 0) {
        *__errno() = (int)(-r);
        return -1;
    }
    static const char prefix[] = "/droidian/root";
    const ssize_t plen = 14;
    if (r >= plen) {
        int match = 1;
        for (ssize_t i = 0; i < plen; i++) {
            if (buf[i] != prefix[i]) {
                match = 0;
                break;
            }
        }
        if (match) {
            if (r == plen) {
                buf[0] = '/';
                return 1;
            }
            if (buf[plen] == '/') {
                ssize_t new_len = r - plen;
                for (ssize_t i = 0; i < new_len; i++) {
                    buf[i] = buf[i + plen];
                }
                return new_len;
            }
        }
    }
    return (ssize_t)r;
}

ssize_t readlinkat(int dirfd, const char *path, char *buf, size_t bufsiz) {
    return fix_readlinkat(dirfd, path, buf, bufsiz);
}

ssize_t readlink(const char *path, char *buf, size_t bufsiz) {
    return fix_readlinkat(AT_FDCWD, path, buf, bufsiz);
}

ssize_t __readlinkat_chk(int dirfd, const char *path, char *buf, size_t bufsiz, size_t buflen) {
    (void)buflen;
    return fix_readlinkat(dirfd, path, buf, bufsiz);
}

ssize_t __readlink_chk(const char *path, char *buf, size_t bufsiz, size_t buflen) {
    (void)buflen;
    return fix_readlinkat(AT_FDCWD, path, buf, bufsiz);
}
