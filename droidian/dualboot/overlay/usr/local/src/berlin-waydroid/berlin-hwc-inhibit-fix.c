typedef int int32_t;
typedef unsigned int uint32_t;
typedef unsigned long uint64_t;
typedef unsigned short uint16_t;
typedef unsigned char uint8_t;
typedef unsigned long size_t;

/*
 * Waydroid hwcomposer stability and idle-inhibit shim for berlin dual-boot.
 *
 * Fixes four upstream bugs in android.hardware.graphics.composer@2.1-service:
 *   1. Debounces zwp_idle_inhibitor_v1 create/destroy storms during 4K playback
 *      so phoc and gsd-screensaver do not crash.
 *   2. Guards configureRpcThreadpool(1, true) called from hwc_binder_thread
 *      after main() already configured 4 threads ("Binder threadpool cannot be
 *      shrunk after starting" SIGABRT on every boot).
 *   3. Releases display->windowsMutex (display + 0x180) around synchronous HIDL
 *      BpHwWaydroidTask::_hidl_setFocusedTask() when called from
 *      keyboard_handle_enter(), breaking the 60s AB-BA Watchdog deadlock.
 *   4. Replaces xdg_toplevel_handle_close()'s unsafe post-removeTask access to
 *      the potentially freed window pointer with safe task removal (no UAF
 *      SIGSEGV on window close).
 *
 * Zero-dependency LD_PRELOAD shim (compiled with -ffreestanding -nostdlib).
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

/* Matches AArch64 40-byte indirect return buffer (x8) for android::hardware::Return<void>. */
typedef struct {
    uint64_t v[5];
} hidl_return_t;

typedef void *(*marshal_fn_t)(void *proxy, uint32_t opcode, union wl_argument *args,
                              const struct wl_interface *interface, uint32_t version);
typedef void (*destroy_fn_t)(void *proxy);
typedef int (*flush_fn_t)(void *display);
typedef int (*add_listener_fn_t)(void *proxy, void (**implementation)(void), void *data);
typedef const char *(*get_class_fn_t)(void *proxy);
typedef void (*configure_rpc_fn_t)(size_t maxThreads, int callerWillJoin);
typedef hidl_return_t (*hidl_set_focused_fn_t)(void *iface, void *instr, uint32_t taskID);
typedef hidl_return_t (*remove_task_fn_t)(void *self, uint32_t taskID);
typedef hidl_return_t (*remove_all_tasks_fn_t)(void *self);
typedef void (*rec_mutex_fn_t)(void *self);
typedef int (*property_set_fn_t)(const char *key, const char *value);

typedef void (*kbd_enter_fn_t)(void *display, void *kbd, uint32_t serial, void *surface, void *keys);
typedef void (*toplevel_close_fn_t)(void *window, void *xdg_toplevel);

static marshal_fn_t real_marshal = 0;
static destroy_fn_t real_destroy = 0;
static flush_fn_t real_flush = 0;
static add_listener_fn_t real_add_listener = 0;
static get_class_fn_t real_get_class = 0;

static configure_rpc_fn_t real_configure_rpc = 0;
static int g_hidlbase_is_vndk = 0;

static hidl_set_focused_fn_t real_hidl_set_focused = 0;
static remove_task_fn_t real_remove_task = 0;
static remove_all_tasks_fn_t real_remove_all_tasks = 0;

static rec_mutex_fn_t real_rec_mutex_lock = 0;
static rec_mutex_fn_t real_rec_mutex_unlock = 0;
static int g_libcpp_is_vendor_extra = 0;

static property_set_fn_t real_property_set = 0;

static volatile int g_lock = 0;
static volatile int g_rpc_lock = 0;
static size_t g_rpc_max_threads = 0;

static void *g_inhibitor = 0;
static void *g_surface = 0;
static int g_want = 0;
static uint64_t g_last_true_ns = 0;

static void (*g_kbd_listener[6])(void);
static kbd_enter_fn_t orig_kbd_enter = 0;
static void *g_in_kbd_enter_display = 0;

static void (*g_toplevel_listener[4])(void);
static toplevel_close_fn_t orig_toplevel_close = 0;

static void lock_acquire_var(volatile int *lk) {
    int prev;
    do {
        __asm__ volatile(
            "ldaxrb %w0, [%1]\n"
            "cbnz %w0, 1f\n"
            "mov w2, #1\n"
            "stxrb %w0, w2, [%1]\n"
            "1:\n"
            : "=&r"(prev)
            : "r"(lk)
            : "w2", "memory");
    } while (prev);
}

static void lock_release_var(volatile int *lk) {
    __asm__ volatile("stlrb wzr, [%0]" :: "r"(lk) : "memory");
}

static void lock_acquire(void) {
    lock_acquire_var(&g_lock);
}

static void lock_release(void) {
    lock_release_var(&g_lock);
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

static int str_contains(const char *s, const char *needle) {
    if (!s || !needle) return 0;
    for (size_t i = 0; s[i]; i++) {
        size_t j = 0;
        while (needle[j] && s[i + j] == needle[j]) j++;
        if (!needle[j]) return 1;
    }
    return 0;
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

static int get_dso_syms(struct dl_phdr_info *info, const char **out_strtab,
                        const struct elf64_sym **out_symtab, uint32_t *out_nsyms) {
    uint64_t base = info->dlpi_addr;
    const struct elf64_phdr *phdrs = (const struct elf64_phdr *)info->dlpi_phdr;
    const struct elf64_dyn *dyn = 0;
    for (uint16_t i = 0; i < info->dlpi_phnum; i++) {
        if (phdrs[i].p_type == PT_DYNAMIC) {
            dyn = (const struct elf64_dyn *)(base + phdrs[i].p_vaddr);
            break;
        }
    }
    if (!dyn) return 0;

    uint64_t strtab_v = 0, symtab_v = 0, hash_v = 0, gnu_hash_v = 0;
    for (const struct elf64_dyn *d = dyn; d->d_tag != DT_NULL; d++) {
        if (d->d_tag == DT_STRTAB) strtab_v = d->d_val;
        else if (d->d_tag == DT_SYMTAB) symtab_v = d->d_val;
        else if (d->d_tag == DT_HASH) hash_v = d->d_val;
        else if (d->d_tag == DT_GNU_HASH) gnu_hash_v = d->d_val;
    }
    if (!strtab_v || !symtab_v) return 0;

    const char *strtab = (const char *)(strtab_v < base ? base + strtab_v : strtab_v);
    const struct elf64_sym *symtab = (const struct elf64_sym *)(symtab_v < base ? base + symtab_v : symtab_v);

    uint32_t nsyms = 0;
    if (hash_v) {
        const uint32_t *hash = (const uint32_t *)(hash_v < base ? base + hash_v : hash_v);
        nsyms = hash[1];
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
    if (!nsyms) return 0;

    *out_strtab = strtab;
    *out_symtab = symtab;
    *out_nsyms = nsyms;
    return 1;
}

static void *find_sym_in_dso(struct dl_phdr_info *info, const char *target) {
    const char *strtab = 0;
    const struct elf64_sym *symtab = 0;
    uint32_t nsyms = 0;
    if (!get_dso_syms(info, &strtab, &symtab, &nsyms)) return 0;

    for (uint32_t i = 0; i < nsyms; i++) {
        if (symtab[i].st_shndx == 0 || symtab[i].st_value == 0) continue;
        if (str_eq(strtab + symtab[i].st_name, target)) {
            return (void *)(info->dlpi_addr + symtab[i].st_value);
        }
    }
    return 0;
}

static int phdr_cb(struct dl_phdr_info *info, size_t size, void *data) {
    (void)size;
    (void)data;
    const char *name = info->dlpi_name;
    if (!name || !name[0]) return 0;

    if (str_ends_with(name, "hwcomposer.waydroid.so")) {
        const char *strtab = 0;
        const struct elf64_sym *symtab = 0;
        uint32_t nsyms = 0;
        if (get_dso_syms(info, &strtab, &symtab, &nsyms)) {
            uint64_t base = info->dlpi_addr;
            for (uint32_t i = 0; i < nsyms; i++) {
                if (symtab[i].st_shndx == 0 || symtab[i].st_value == 0) continue;
                const char *sn = strtab + symtab[i].st_name;
                if (!real_marshal && str_eq(sn, "wl_proxy_marshal_array_constructor_versioned")) {
                    real_marshal = (marshal_fn_t)(base + symtab[i].st_value);
                } else if (!real_destroy && str_eq(sn, "wl_proxy_destroy")) {
                    real_destroy = (destroy_fn_t)(base + symtab[i].st_value);
                } else if (!real_flush && str_eq(sn, "wl_display_flush")) {
                    real_flush = (flush_fn_t)(base + symtab[i].st_value);
                } else if (!real_add_listener && str_eq(sn, "wl_proxy_add_listener")) {
                    real_add_listener = (add_listener_fn_t)(base + symtab[i].st_value);
                } else if (!real_get_class && str_eq(sn, "wl_proxy_get_class")) {
                    real_get_class = (get_class_fn_t)(base + symtab[i].st_value);
                }
            }
        }
    } else if (str_ends_with(name, "libhidlbase.so")) {
        int is_vndk = str_contains(name, "com.android.vndk.v33");
        if (!real_configure_rpc || (is_vndk && !g_hidlbase_is_vndk)) {
            void *p = find_sym_in_dso(info, "_ZN7android8hardware22configureRpcThreadpoolEmb");
            if (p) {
                real_configure_rpc = (configure_rpc_fn_t)p;
                if (is_vndk) g_hidlbase_is_vndk = 1;
            }
        }
    } else if (str_ends_with(name, "vendor.waydroid.task@1.0.so")) {
        const char *strtab = 0;
        const struct elf64_sym *symtab = 0;
        uint32_t nsyms = 0;
        if (get_dso_syms(info, &strtab, &symtab, &nsyms)) {
            uint64_t base = info->dlpi_addr;
            for (uint32_t i = 0; i < nsyms; i++) {
                if (symtab[i].st_shndx == 0 || symtab[i].st_value == 0) continue;
                const char *sn = strtab + symtab[i].st_name;
                if (!real_hidl_set_focused &&
                    str_eq(sn, "_ZN6vendor8waydroid4task4V1_016BpHwWaydroidTask20_hidl_setFocusedTaskEPN7android8hardware10IInterfaceEPNS5_7details16HidlInstrumentorEj")) {
                    real_hidl_set_focused = (hidl_set_focused_fn_t)(base + symtab[i].st_value);
                } else if (!real_remove_task &&
                           str_eq(sn, "_ZN6vendor8waydroid4task4V1_016BpHwWaydroidTask10removeTaskEj")) {
                    real_remove_task = (remove_task_fn_t)(base + symtab[i].st_value);
                } else if (!real_remove_all_tasks &&
                           str_eq(sn, "_ZN6vendor8waydroid4task4V1_016BpHwWaydroidTask27removeAllVisibleRecentTasksEv")) {
                    real_remove_all_tasks = (remove_all_tasks_fn_t)(base + symtab[i].st_value);
                }
            }
        }
    } else if (str_ends_with(name, "libc++.so")) {
        int is_ve = str_contains(name, "vendor_extra");
        if (!real_rec_mutex_lock || !real_rec_mutex_unlock || (is_ve && !g_libcpp_is_vendor_extra)) {
            void *pl = find_sym_in_dso(info, "_ZNSt3__115recursive_mutex4lockEv");
            void *pu = find_sym_in_dso(info, "_ZNSt3__115recursive_mutex6unlockEv");
            if (pl && pu) {
                real_rec_mutex_lock = (rec_mutex_fn_t)pl;
                real_rec_mutex_unlock = (rec_mutex_fn_t)pu;
                if (is_ve) g_libcpp_is_vendor_extra = 1;
            }
        }
    } else if (str_ends_with(name, "libcutils.so")) {
        if (!real_property_set) {
            void *p = find_sym_in_dso(info, "property_set");
            if (p) real_property_set = (property_set_fn_t)p;
        }
    }

    return 0;
}

static void ensure_syms(void) {
    if (real_marshal && real_destroy && real_flush && real_add_listener && real_get_class &&
        real_configure_rpc && g_hidlbase_is_vndk &&
        real_hidl_set_focused && real_remove_task && real_remove_all_tasks &&
        real_rec_mutex_lock && real_rec_mutex_unlock && g_libcpp_is_vendor_extra &&
        real_property_set) {
        return;
    }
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

void _ZN7android8hardware22configureRpcThreadpoolEmb(size_t maxThreads, int callerWillJoin) {
    ensure_syms();
    if (!real_configure_rpc) return;

    lock_acquire_var(&g_rpc_lock);
    if (g_rpc_max_threads > 0 && maxThreads <= g_rpc_max_threads) {
        lock_release_var(&g_rpc_lock);
        return;
    }
    g_rpc_max_threads = maxThreads;
    lock_release_var(&g_rpc_lock);

    real_configure_rpc(maxThreads, callerWillJoin);
}

static void wrapped_kbd_enter(void *display, void *kbd, uint32_t serial, void *surface, void *keys) {
    ensure_syms();
    if (!orig_kbd_enter) return;
    void *prev = g_in_kbd_enter_display;
    g_in_kbd_enter_display = display;
    orig_kbd_enter(display, kbd, serial, surface, keys);
    g_in_kbd_enter_display = prev;
}

hidl_return_t _ZN6vendor8waydroid4task4V1_016BpHwWaydroidTask20_hidl_setFocusedTaskEPN7android8hardware10IInterfaceEPNS5_7details16HidlInstrumentorEj(
    void *iface, void *instr, uint32_t taskID) {
    hidl_return_t ret = { { 0, 0, 0, 0, 0 } };
    ensure_syms();
    if (!real_hidl_set_focused) return ret;

    void *disp = g_in_kbd_enter_display;
    if (disp && real_rec_mutex_unlock && real_rec_mutex_lock) {
        g_in_kbd_enter_display = 0;
        real_rec_mutex_unlock((char *)disp + 0x180);
        ret = real_hidl_set_focused(iface, instr, taskID);
        real_rec_mutex_lock((char *)disp + 0x180);
        g_in_kbd_enter_display = disp;
        return ret;
    }
    return real_hidl_set_focused(iface, instr, taskID);
}

static void wrapped_toplevel_close(void *window, void *xdg_toplevel) {
    ensure_syms();
    if (!window) return;

    void *display = *(void **)window;
    void *task_svc = display ? *(void **)((char *)display + 1104) : 0;

    const uint8_t *s = (const uint8_t *)window + 136;
    uint8_t b0 = s[0];
    size_t len = (b0 & 1) ? *(const size_t *)(s + 8) : (size_t)(b0 >> 1);
    const char *ptr = (b0 & 1) ? *(const char *const *)(s + 16) : (const char *)(s + 1);

    char tid[32];
    size_t cpy = len < (sizeof(tid) - 1) ? len : (sizeof(tid) - 1);
    for (size_t i = 0; i < cpy; i++) {
        tid[i] = ptr ? ptr[i] : '\0';
    }
    tid[cpy] = '\0';

    if (!task_svc || len == 0 || str_eq(tid, "none")) {
        if (orig_toplevel_close) orig_toplevel_close(window, xdg_toplevel);
        return;
    }

    if (str_eq(tid, "0")) {
        if (real_property_set) {
            real_property_set("waydroid.active_apps", "none");
        }
        if (real_remove_all_tasks) {
            (void)real_remove_all_tasks(task_svc);
        }
        return;
    }

    uint64_t val = 0;
    int valid = (len > 0 && len < sizeof(tid));
    for (size_t i = 0; valid && i < len; i++) {
        unsigned char ch = (unsigned char)tid[i];
        if (ch < '0' || ch > '9') {
            valid = 0;
        } else {
            val = val * 10ULL + (uint64_t)(ch - '0');
            if (val > 0xffffffffULL) valid = 0;
        }
    }

    if (valid && val > 0 && real_remove_task) {
        (void)real_remove_task(task_svc, (uint32_t)val);
        return;
    }

    if (orig_toplevel_close) orig_toplevel_close(window, xdg_toplevel);
}

int wl_proxy_add_listener(void *proxy, void (**implementation)(void), void *data) {
    ensure_syms();
    if (!real_add_listener) return -1;

    const char *cls = real_get_class ? real_get_class(proxy) : 0;
    if (cls && implementation) {
        if (str_eq(cls, "wl_keyboard") && implementation[1]) {
            if (implementation != g_kbd_listener) {
                for (int i = 0; i < 6; i++) {
                    g_kbd_listener[i] = implementation[i];
                }
                orig_kbd_enter = (kbd_enter_fn_t)implementation[1];
                g_kbd_listener[1] = (void (*)(void))wrapped_kbd_enter;
            }
            return real_add_listener(proxy, g_kbd_listener, data);
        }
        if (str_eq(cls, "xdg_toplevel") && implementation[1]) {
            if (implementation != g_toplevel_listener) {
                for (int i = 0; i < 4; i++) {
                    g_toplevel_listener[i] = implementation[i];
                }
                orig_toplevel_close = (toplevel_close_fn_t)implementation[1];
                g_toplevel_listener[1] = (void (*)(void))wrapped_toplevel_close;
            }
            return real_add_listener(proxy, g_toplevel_listener, data);
        }
    }

    return real_add_listener(proxy, implementation, data);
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
