typedef long ssize_t;
typedef unsigned long size_t;
extern void *dlsym(void *handle, const char *symbol);

static int str_eq(const char *a, const char *b) {
    if (!a || !b) return 0;
    while (*a && *b && *a == *b) { a++; b++; }
    return *a == 0 && *b == 0;
}

static ssize_t copy_target(char *buf, size_t bufsiz) {
    static const char tgt[] = "/dev/block/platform/soc/1d84000.ufshc";
    size_t n = sizeof(tgt) - 1;
    if (n > bufsiz) n = bufsiz;
    for (size_t i = 0; i < n; i++) buf[i] = tgt[i];
    return (ssize_t)n;
}

ssize_t readlink(const char *path, char *buf, size_t bufsiz) {
    if (str_eq(path, "/dev/block/bootdevice")) return copy_target(buf, bufsiz);
    ssize_t (*real_fn)(const char *, char *, size_t) = dlsym((void *)-1L, "readlink");
    return real_fn ? real_fn(path, buf, bufsiz) : -1;
}

ssize_t __readlink_chk(const char *path, char *buf, size_t bufsiz, size_t bos) {
    (void)bos;
    if (str_eq(path, "/dev/block/bootdevice")) return copy_target(buf, bufsiz);
    ssize_t (*real_fn)(const char *, char *, size_t, size_t) = dlsym((void *)-1L, "__readlink_chk");
    return real_fn ? real_fn(path, buf, bufsiz, bos) : -1;
}

ssize_t readlinkat(int dirfd, const char *path, char *buf, size_t bufsiz) {
    if (str_eq(path, "/dev/block/bootdevice")) return copy_target(buf, bufsiz);
    ssize_t (*real_fn)(int, const char *, char *, size_t) = dlsym((void *)-1L, "readlinkat");
    return real_fn ? real_fn(dirfd, path, buf, bufsiz) : -1;
}
