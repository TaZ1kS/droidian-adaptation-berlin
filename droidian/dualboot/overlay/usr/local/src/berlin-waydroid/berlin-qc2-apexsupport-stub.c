#include <stddef.h>

/*
 * Minimal zero-dependency ARM32 stub for Android 17's libapexsupport.so
 * (required as DT_NEEDED by host /vendor/lib/libbinder.so, 0 symbols imported)
 * plus C23/Bionic API 34+ memset_explicit() missing from Waydroid Android 13 libc.
 */
void *memset_explicit(void *s, int c, size_t n) {
    volatile unsigned char *p = (volatile unsigned char *)s;
    while (n--) {
        *p++ = (unsigned char)c;
    }
    return s;
}
