typedef int int32_t;
typedef unsigned int uint32_t;
typedef unsigned long uint64_t;
typedef unsigned short uint16_t;
typedef unsigned char uint8_t;
typedef unsigned long size_t;

/*
 * Debounce Waydroid hwcomposer's zwp_idle_inhibitor_v1 create/destroy storm.
 *
 * During 4K YouTube playback in Waydroid, Android repeatedly calls
 * WaydroidWindow::setIdleInhibit("Waydroid", true/false) up to 100+ times/sec,
 * flooding phoc and gsd-screensaver (Inhibit/UnInhibit) until phoc crashes and
 * Phosh restarts.
 *
 * Zero-dependency LD_PRELOAD shim for android.hardware.graphics.composer@2.1-service.
 * Hooks the three non-variadic Wayland client calls used by hwcomposer.waydroid.so:
 *   - wl_proxy_marshal_array_constructor_versioned
 *   - wl_proxy_destroy
 *   - wl_display_flush
 *
 * Resolves the real functions directly from hwcomposer.waydroid.so's PT_DYNAMIC
 * via dl_iterate_phdr() so it works reliably across Android linker namespaces
 * even when hwcomposer.waydroid.so is opened with RTLD_LOCAL.
 */

#define CLOCK_MONOTONIC 1
#define DEBOUNCE_DESTROY_NS 3000000000ULL /* 3 seconds */

#define PT_DYNAMIC 2
#define DT_NULL 0
#define DT_STRTAB 5
#define DT_SYMTAB 6
#define DT_HASH 4
#define DT_GNU_HASH 0x6ffffef5

struct dl_phdr_info {
    uint64_t dlpi_addr;
    const char *dlpi_name;
    const void *dlpi_phdr;
    uint16_t dlpi_phnum;
};

struct elf64_phdr {
    uint32_t p_type;
    uint32_t p_flags;
    uint64_t p_offset;
    uint64_t p_vaddr;
    uint64_t p_paddr;
    uint64_t p_filesz;
    uint64_t p_memsz;
    uint64_t p_align;
};

struct elf64_dyn {
    long d_tag;
    uint64_t d_val;
};

struct elf64_sym {
    uint32_t st_name;
    uint8_t st_info;
    uint8_t st_other;
    uint16_t st_shndx;
    uint64_t st_value;
    uint64_t st_size;
};

extern int dl_iterate_phdr(int (*callback)(struct dl_phdr_info *, size_t, void *), void *data);

struct wl_interface {
    const char *name;
    int version;
    int method_count;
    const void *methods;
    int event_count;
    const void *events;
};

union wl_argument {
    int32_t i;
    uint32_t u;
    int32_t f;
    const char *s;
    void *o;
    uint32_t n;
    void *a;
    int32_t h;
};

typedef void *(*marshal_fn_t)(void *proxy, uint32_t opcode, union wl_argument *args,
                              const struct wl_interface *interface, uint32_t version);
typedef void (*destroy_fn_t)(void *proxy);
typedef int (*flush_fn_t)(void *display);

static marshal_fn_t real_marshal = 0;
static destroy_fn_t real_destroy = 0;
static flush_fn_t real_flush = 0;

static volatile int g_lock = 0;
static void *g_inhibitor = 0;
static void *g_surface = 0;
static int g_want = 0;
static uint64_t g_last_true_ns = 0;

static void lock_acquire(void) {
    int prev;
    do {
        __asm__ volatile(
            "ldaxrb %w0, [%1]\n"
            "cbnz %w0, 1f\n"
            "mov w2, #1\n"
            "stxrb %w0, w2, [%1]\n"
            "1:\n"
            : "=&r"(prev)
            : "r"(&g_lock)
            : "w2", "memory");
    } while (prev);
}

static void lock_release(void) {
    __asm__ volatile("stlrb wzr, [%0]" :: "r"(&g_lock) : "memory");
}

static int str_eq(const char *a, const char *b) {
    if (!a || !b) return 0;
    while (*a && *b) {
        if (*a++ != *b++) return 0;
    }
    return *a == *b;
}

static int str_ends_with(const char *s, const char *suffix) {
    if (!s || !suffix) return 0;
    size_t sl = 0, xl = 0;
    while (s[sl]) sl++;
    while (suffix[xl]) xl++;
    if (sl < xl) return 0;
    return str_eq(s + (sl - xl), suffix);
}

static uint64_t now_ns(void) {
    struct {
        long tv_sec;
        long tv_nsec;
    } ts;
    register long x8 __asm__("x8") = 113; /* __NR_clock_gettime */
    register long x0 __asm__("x0") = CLOCK_MONOTONIC;
    register long x1 __asm__("x1") = (long)&ts;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x8), "r"(x1) : "memory");
    if (x0 != 0) return 0;
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static int phdr_cb(struct dl_phdr_info *info, size_t size, void *data) {
    (void)size;
    (void)data;
    if (!str_ends_with(info->dlpi_name, "hwcomposer.waydroid.so")) return 0;

    uint64_t base = info->dlpi_addr;
    const struct elf64_phdr *phdrs = (const struct elf64_phdr *)info->dlpi_phdr;
    const struct elf64_dyn *dyn = 0;
    for (uint16_t i = 0; i < info->dlpi_phnum; i++) {
        if (phdrs[i].p_type == PT_DYNAMIC) {
            dyn = (const struct elf64_dyn *)(base + phdrs[i].p_vaddr);
            break;
        }
    }
    if (!dyn) return 1;

    uint64_t strtab_v = 0, symtab_v = 0, hash_v = 0, gnu_hash_v = 0;
    for (const struct elf64_dyn *d = dyn; d->d_tag != DT_NULL; d++) {
        if (d->d_tag == DT_STRTAB) strtab_v = d->d_val;
        else if (d->d_tag == DT_SYMTAB) symtab_v = d->d_val;
        else if (d->d_tag == DT_HASH) hash_v = d->d_val;
        else if (d->d_tag == DT_GNU_HASH) gnu_hash_v = d->d_val;
    }
    if (!strtab_v || !symtab_v) return 1;

    const char *strtab = (const char *)(strtab_v < base ? base + strtab_v : strtab_v);
    const struct elf64_sym *symtab = (const struct elf64_sym *)(symtab_v < base ? base + symtab_v : symtab_v);

    uint32_t nsyms = 0;
    if (hash_v) {
        const uint32_t *hash = (const uint32_t *)(hash_v < base ? base + hash_v : hash_v);
        nsyms = hash[1]; /* nchain */
    } else if (gnu_hash_v) {
        const uint32_t *gh = (const uint32_t *)(gnu_hash_v < base ? base + gnu_hash_v : gnu_hash_v);
        uint32_t nbuckets = gh[0];
        uint32_t symoffset = gh[1];
        uint32_t bloom_size = gh[2];
        const uint64_t *bloom = (const uint64_t *)(gh + 4);
        const uint32_t *buckets = (const uint32_t *)(bloom + bloom_size);
        const uint32_t *chains = buckets + nbuckets;
        uint32_t max_idx = 0;
        for (uint32_t i = 0; i < nbuckets; i++) {
            if (buckets[i] > max_idx) max_idx = buckets[i];
        }
        if (max_idx >= symoffset) {
            while (!(chains[max_idx - symoffset] & 1)) max_idx++;
            nsyms = max_idx + 1;
        }
    }
    if (!nsyms && strtab_v > symtab_v) {
        nsyms = (uint32_t)((strtab_v - symtab_v) / sizeof(struct elf64_sym));
    }

    for (uint32_t i = 0; i < nsyms; i++) {
        if (symtab[i].st_shndx == 0 || symtab[i].st_value == 0) continue;
        const char *name = strtab + symtab[i].st_name;
        if (!real_marshal && str_eq(name, "wl_proxy_marshal_array_constructor_versioned")) {
            real_marshal = (marshal_fn_t)(base + symtab[i].st_value);
        } else if (!real_destroy && str_eq(name, "wl_proxy_destroy")) {
            real_destroy = (destroy_fn_t)(base + symtab[i].st_value);
        } else if (!real_flush && str_eq(name, "wl_display_flush")) {
            real_flush = (flush_fn_t)(base + symtab[i].st_value);
        }
    }
    return 1;
}

static void ensure_syms(void) {
    if (real_marshal && real_destroy && real_flush) return;
    dl_iterate_phdr(phdr_cb, 0);
}

static void destroy_inhibitor_locked(void) {
    if (!g_inhibitor) return;
    void *inh = g_inhibitor;
    g_inhibitor = 0;
    g_surface = 0;
    if (real_marshal) {
        real_marshal(inh, 0, 0, 0, 0); /* zwp_idle_inhibitor_v1.destroy */
    }
    if (real_destroy) {
        real_destroy(inh);
    }
}

void *wl_proxy_marshal_array_constructor_versioned(void *proxy, uint32_t opcode,
                                                   union wl_argument *args,
                                                   const struct wl_interface *interface,
                                                   uint32_t version) {
    ensure_syms();
    if (!real_marshal) return 0;

    if (interface && str_eq(interface->name, "zwp_idle_inhibitor_v1") && args) {
        void *surface = args[1].o;
        lock_acquire();
        g_want = 1;
        g_last_true_ns = now_ns();
        if (g_inhibitor && g_surface == surface) {
            void *ret = g_inhibitor;
            lock_release();
            return ret;
        }
        if (g_inhibitor) {
            destroy_inhibitor_locked();
        }
        void *ret = real_marshal(proxy, opcode, args, interface, version);
        if (ret) {
            g_inhibitor = ret;
            g_surface = surface;
        }
        lock_release();
        return ret;
    }

    lock_acquire();
    if (proxy && proxy == g_inhibitor && opcode == 0 && !interface) {
        g_want = 0;
        lock_release();
        return 0;
    }
    lock_release();

    return real_marshal(proxy, opcode, args, interface, version);
}

void wl_proxy_destroy(void *proxy) {
    ensure_syms();
    if (!real_destroy) return;

    lock_acquire();
    if (proxy && proxy == g_inhibitor) {
        lock_release();
        return;
    }
    if (proxy && proxy == g_surface && g_inhibitor) {
        g_want = 0;
        destroy_inhibitor_locked();
    }
    lock_release();

    real_destroy(proxy);
}

int wl_display_flush(void *display) {
    ensure_syms();
    if (!real_flush) return -1;

    lock_acquire();
    if (!g_want && g_inhibitor) {
        uint64_t t = now_ns();
        if (t && t >= g_last_true_ns && (t - g_last_true_ns) >= DEBOUNCE_DESTROY_NS) {
            destroy_inhibitor_locked();
        }
    }
    lock_release();

    return real_flush(display);
}
