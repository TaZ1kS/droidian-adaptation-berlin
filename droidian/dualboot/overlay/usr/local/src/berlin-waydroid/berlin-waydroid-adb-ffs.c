#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/usb/ch9.h>
#include <linux/usb/functionfs.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#define FFS_EP0_PATH "/dev/usb-ffs/adb/ep0"
#define FFS_EP_OUT_PATH "/dev/usb-ffs/adb/ep1"
#define FFS_EP_IN_PATH "/dev/usb-ffs/adb/ep2"

#define ADB_CLASS 0xff
#define ADB_SUBCLASS 0x42
#define ADB_PROTOCOL 0x01

#define A_CNXN 0x4e584e43U
#define MAX_PAYLOAD (4U * 1024U * 1024U)
#define USB_BUF_SIZE 16384U
#define WAYDROID_ADB_PORT 5555

#if __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
#define cpu_to_le16(x) ((uint16_t)(x))
#define cpu_to_le32(x) ((uint32_t)(x))
#else
#error "Little-endian target required"
#endif

struct __attribute__((packed)) adb_header {
    uint32_t command;
    uint32_t arg0;
    uint32_t arg1;
    uint32_t data_length;
    uint32_t data_check;
    uint32_t magic;
};

struct __attribute__((packed)) ffs_desc_block {
    struct usb_interface_descriptor intf;
    struct usb_endpoint_descriptor_no_audio ep_out;
    struct usb_endpoint_descriptor_no_audio ep_in;
};

struct __attribute__((packed)) ffs_ss_desc_block {
    struct usb_interface_descriptor intf;
    struct usb_endpoint_descriptor_no_audio ep_out;
    struct usb_ss_ep_comp_descriptor ep_out_comp;
    struct usb_endpoint_descriptor_no_audio ep_in;
    struct usb_ss_ep_comp_descriptor ep_in_comp;
};

static const struct __attribute__((packed)) {
    struct usb_functionfs_descs_head_v2 header;
    uint32_t fs_count;
    uint32_t hs_count;
    uint32_t ss_count;
    struct ffs_desc_block fs_descs;
    struct ffs_desc_block hs_descs;
    struct ffs_ss_desc_block ss_descs;
} ffs_descriptors = {
    .header = {
        .magic = cpu_to_le32(FUNCTIONFS_DESCRIPTORS_MAGIC_V2),
        .length = cpu_to_le32(sizeof(ffs_descriptors)),
        .flags = cpu_to_le32(FUNCTIONFS_HAS_FS_DESC |
                             FUNCTIONFS_HAS_HS_DESC |
                             FUNCTIONFS_HAS_SS_DESC),
    },
    .fs_count = cpu_to_le32(3),
    .hs_count = cpu_to_le32(3),
    .ss_count = cpu_to_le32(5),
    .fs_descs = {
        .intf = {
            .bLength = sizeof(struct usb_interface_descriptor),
            .bDescriptorType = USB_DT_INTERFACE,
            .bInterfaceNumber = 0,
            .bAlternateSetting = 0,
            .bNumEndpoints = 2,
            .bInterfaceClass = ADB_CLASS,
            .bInterfaceSubClass = ADB_SUBCLASS,
            .bInterfaceProtocol = ADB_PROTOCOL,
            .iInterface = 1,
        },
        .ep_out = {
            .bLength = USB_DT_ENDPOINT_SIZE,
            .bDescriptorType = USB_DT_ENDPOINT,
            .bEndpointAddress = 1 | USB_DIR_OUT,
            .bmAttributes = USB_ENDPOINT_XFER_BULK,
            .wMaxPacketSize = cpu_to_le16(64),
        },
        .ep_in = {
            .bLength = USB_DT_ENDPOINT_SIZE,
            .bDescriptorType = USB_DT_ENDPOINT,
            .bEndpointAddress = 2 | USB_DIR_IN,
            .bmAttributes = USB_ENDPOINT_XFER_BULK,
            .wMaxPacketSize = cpu_to_le16(64),
        },
    },
    .hs_descs = {
        .intf = {
            .bLength = sizeof(struct usb_interface_descriptor),
            .bDescriptorType = USB_DT_INTERFACE,
            .bInterfaceNumber = 0,
            .bAlternateSetting = 0,
            .bNumEndpoints = 2,
            .bInterfaceClass = ADB_CLASS,
            .bInterfaceSubClass = ADB_SUBCLASS,
            .bInterfaceProtocol = ADB_PROTOCOL,
            .iInterface = 1,
        },
        .ep_out = {
            .bLength = USB_DT_ENDPOINT_SIZE,
            .bDescriptorType = USB_DT_ENDPOINT,
            .bEndpointAddress = 1 | USB_DIR_OUT,
            .bmAttributes = USB_ENDPOINT_XFER_BULK,
            .wMaxPacketSize = cpu_to_le16(512),
        },
        .ep_in = {
            .bLength = USB_DT_ENDPOINT_SIZE,
            .bDescriptorType = USB_DT_ENDPOINT,
            .bEndpointAddress = 2 | USB_DIR_IN,
            .bmAttributes = USB_ENDPOINT_XFER_BULK,
            .wMaxPacketSize = cpu_to_le16(512),
        },
    },
    .ss_descs = {
        .intf = {
            .bLength = sizeof(struct usb_interface_descriptor),
            .bDescriptorType = USB_DT_INTERFACE,
            .bInterfaceNumber = 0,
            .bAlternateSetting = 0,
            .bNumEndpoints = 2,
            .bInterfaceClass = ADB_CLASS,
            .bInterfaceSubClass = ADB_SUBCLASS,
            .bInterfaceProtocol = ADB_PROTOCOL,
            .iInterface = 1,
        },
        .ep_out = {
            .bLength = USB_DT_ENDPOINT_SIZE,
            .bDescriptorType = USB_DT_ENDPOINT,
            .bEndpointAddress = 1 | USB_DIR_OUT,
            .bmAttributes = USB_ENDPOINT_XFER_BULK,
            .wMaxPacketSize = cpu_to_le16(1024),
        },
        .ep_out_comp = {
            .bLength = USB_DT_SS_EP_COMP_SIZE,
            .bDescriptorType = USB_DT_SS_ENDPOINT_COMP,
            .bMaxBurst = 0,
            .bmAttributes = 0,
            .wBytesPerInterval = 0,
        },
        .ep_in = {
            .bLength = USB_DT_ENDPOINT_SIZE,
            .bDescriptorType = USB_DT_ENDPOINT,
            .bEndpointAddress = 2 | USB_DIR_IN,
            .bmAttributes = USB_ENDPOINT_XFER_BULK,
            .wMaxPacketSize = cpu_to_le16(1024),
        },
        .ep_in_comp = {
            .bLength = USB_DT_SS_EP_COMP_SIZE,
            .bDescriptorType = USB_DT_SS_ENDPOINT_COMP,
            .bMaxBurst = 0,
            .bmAttributes = 0,
            .wBytesPerInterval = 0,
        },
    },
};

#define STR_INTERFACE "ADB Interface"

static const struct __attribute__((packed)) {
    struct usb_functionfs_strings_head header;
    struct __attribute__((packed)) {
        uint16_t code;
        const char str1[sizeof(STR_INTERFACE)];
    } lang0;
} ffs_strings = {
    .header = {
        .magic = cpu_to_le32(FUNCTIONFS_STRINGS_MAGIC),
        .length = cpu_to_le32(sizeof(ffs_strings)),
        .str_count = cpu_to_le32(1),
        .lang_count = cpu_to_le32(1),
    },
    .lang0 = {
        .code = cpu_to_le16(0x0409),
        .str1 = STR_INTERFACE,
    },
};

static volatile sig_atomic_t g_stop = 0;
static int g_ep0_fd = -1;
static int g_ep_out_fd = -1;
static int g_ep_in_fd = -1;

static pthread_mutex_t g_tcp_lock = PTHREAD_MUTEX_INITIALIZER;
static int g_tcp_fd = -1;
static uint64_t g_tcp_gen = 0;

static void handle_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

static void close_tcp_locked(void) {
    if (g_tcp_fd >= 0) {
        shutdown(g_tcp_fd, SHUT_RDWR);
        close(g_tcp_fd);
        g_tcp_fd = -1;
    }
    g_tcp_gen++;
}

static void close_tcp(uint64_t expected_gen, int only_if_match) {
    pthread_mutex_lock(&g_tcp_lock);
    if (!only_if_match || g_tcp_gen == expected_gen) {
        close_tcp_locked();
    }
    pthread_mutex_unlock(&g_tcp_lock);
}

static int get_tcp_fd(uint64_t *gen_out) {
    int fd;
    pthread_mutex_lock(&g_tcp_lock);
    fd = g_tcp_fd;
    if (gen_out) *gen_out = g_tcp_gen;
    pthread_mutex_unlock(&g_tcp_lock);
    return fd;
}

static int write_all(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    while (len > 0) {
        ssize_t n = write(fd, p, len);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        p += n;
        len -= (size_t)n;
    }
    return 0;
}

static int read_exact_tcp(int fd, void *buf, size_t len) {
    uint8_t *p = (uint8_t *)buf;
    while (len > 0 && !g_stop) {
        ssize_t n = read(fd, p, len);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        p += n;
        len -= (size_t)n;
    }
    return (len == 0) ? 0 : -1;
}

static int write_usb_in(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    while (len > 0 && !g_stop) {
        size_t chunk = (len > USB_BUF_SIZE) ? USB_BUF_SIZE : len;
        ssize_t n = write(fd, p, chunk);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        p += n;
        len -= (size_t)n;
    }
    return (len == 0) ? 0 : -1;
}

static int parse_ipv4(const char *s, char *out, size_t out_sz) {
    struct in_addr addr;
    if (inet_pton(AF_INET, s, &addr) == 1) {
        strncpy(out, s, out_sz - 1);
        out[out_sz - 1] = '\0';
        return 0;
    }
    return -1;
}

static int resolve_waydroid_ip(char *out, size_t out_sz) {
    FILE *fp = fopen("/var/lib/misc/dnsmasq.waydroid0.leases", "r");
    if (fp) {
        char line[256];
        char ip[64];
        int found = 0;
        while (fgets(line, sizeof(line), fp)) {
            if (sscanf(line, "%*s %*s %63s", ip) == 1 &&
                parse_ipv4(ip, out, out_sz) == 0) {
                found = 1;
            }
        }
        fclose(fp);
        if (found) return 0;
    }

    fp = popen("ip neigh show dev waydroid0 2>/dev/null", "r");
    if (fp) {
        char line[256];
        char ip[64];
        int found = 0;
        while (fgets(line, sizeof(line), fp)) {
            if (strstr(line, "FAILED") || strstr(line, "INCOMPLETE")) continue;
            if (sscanf(line, "%63s", ip) == 1 &&
                parse_ipv4(ip, out, out_sz) == 0) {
                found = 1;
                break;
            }
        }
        pclose(fp);
        if (found) return 0;
    }

    fp = popen("lxc-info -n waydroid -iH 2>/dev/null", "r");
    if (fp) {
        char line[128];
        while (fgets(line, sizeof(line), fp)) {
            line[strcspn(line, "\r\n \t")] = '\0';
            if (parse_ipv4(line, out, out_sz) == 0) {
                pclose(fp);
                return 0;
            }
        }
        pclose(fp);
    }

    return -1;
}

static int connect_waydroid_tcp(void) {
    char ip[64];
    if (resolve_waydroid_ip(ip, sizeof(ip)) != 0) {
        fprintf(stderr, "adb-ffs: Waydroid IP not available\n");
        return -1;
    }

    int fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;

    int flags = fcntl(fd, F_GETFL, 0);
    if (flags >= 0) fcntl(fd, F_SETFL, flags | O_NONBLOCK);

    struct sockaddr_in sin;
    memset(&sin, 0, sizeof(sin));
    sin.sin_family = AF_INET;
    sin.sin_port = htons(WAYDROID_ADB_PORT);
    inet_pton(AF_INET, ip, &sin.sin_addr);

    int rc = connect(fd, (struct sockaddr *)&sin, sizeof(sin));
    if (rc < 0 && errno != EINPROGRESS) {
        fprintf(stderr, "adb-ffs: connect %s:%d failed: %s\n",
                ip, WAYDROID_ADB_PORT, strerror(errno));
        close(fd);
        return -1;
    }
    if (rc < 0) {
        struct pollfd pfd = { .fd = fd, .events = POLLOUT };
        int prc = poll(&pfd, 1, 2000);
        if (prc <= 0) {
            fprintf(stderr, "adb-ffs: connect %s:%d timed out\n",
                    ip, WAYDROID_ADB_PORT);
            close(fd);
            return -1;
        }
        int err = 0;
        socklen_t errlen = sizeof(err);
        if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &errlen) < 0 || err != 0) {
            fprintf(stderr, "adb-ffs: connect %s:%d error: %s\n",
                    ip, WAYDROID_ADB_PORT, strerror(err ? err : errno));
            close(fd);
            return -1;
        }
    }

    if (flags >= 0) fcntl(fd, F_SETFL, flags & ~O_NONBLOCK);
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    fprintf(stderr, "adb-ffs: connected to Waydroid %s:%d\n", ip, WAYDROID_ADB_PORT);
    return fd;
}

struct tcp_reader_arg {
    int fd;
    uint64_t gen;
};

static void *tcp_to_usb_thread(void *arg) {
    struct tcp_reader_arg *targ = (struct tcp_reader_arg *)arg;
    int fd = targ->fd;
    uint64_t gen = targ->gen;
    free(targ);

    uint8_t *payload = malloc(MAX_PAYLOAD);
    if (!payload) {
        close_tcp(gen, 1);
        return NULL;
    }

    while (!g_stop) {
        struct adb_header hdr;
        if (read_exact_tcp(fd, &hdr, sizeof(hdr)) != 0) break;

        uint32_t dlen = le32toh(hdr.data_length);
        if (dlen > MAX_PAYLOAD) {
            fprintf(stderr, "adb-ffs: invalid TCP payload len %u\n", dlen);
            break;
        }
        if (dlen > 0 && read_exact_tcp(fd, payload, dlen) != 0) break;

        if (write_usb_in(g_ep_in_fd, &hdr, sizeof(hdr)) != 0) {
            fprintf(stderr, "adb-ffs: ep_in header write failed: %s\n", strerror(errno));
            break;
        }
        if (dlen > 0 && write_usb_in(g_ep_in_fd, payload, dlen) != 0) {
            fprintf(stderr, "adb-ffs: ep_in payload write failed: %s\n", strerror(errno));
            break;
        }
    }

    free(payload);
    close_tcp(gen, 1);
    return NULL;
}

static void *ep0_event_thread(void *arg) {
    (void)arg;
    struct usb_functionfs_event ev[8];
    while (!g_stop) {
        struct pollfd pfd = { .fd = g_ep0_fd, .events = POLLIN };
        int prc = poll(&pfd, 1, 500);
        if (prc <= 0) continue;

        ssize_t n = read(g_ep0_fd, ev, sizeof(ev));
        if (n < 0) {
            if (errno == EINTR || errno == EAGAIN) continue;
            fprintf(stderr, "adb-ffs: ep0 read error: %s\n", strerror(errno));
            break;
        }
        int count = (int)(n / (ssize_t)sizeof(ev[0]));
        for (int i = 0; i < count; i++) {
            switch (ev[i].type) {
            case FUNCTIONFS_BIND:
                fprintf(stderr, "adb-ffs: BIND\n");
                break;
            case FUNCTIONFS_ENABLE:
                fprintf(stderr, "adb-ffs: ENABLE\n");
                break;
            case FUNCTIONFS_DISABLE:
                fprintf(stderr, "adb-ffs: DISABLE\n");
                close_tcp(0, 0);
                break;
            case FUNCTIONFS_UNBIND:
                fprintf(stderr, "adb-ffs: UNBIND\n");
                close_tcp(0, 0);
                break;
            case FUNCTIONFS_SUSPEND:
                fprintf(stderr, "adb-ffs: SUSPEND\n");
                break;
            case FUNCTIONFS_RESUME:
                fprintf(stderr, "adb-ffs: RESUME\n");
                break;
            default:
                break;
            }
        }
    }
    return NULL;
}

struct usb_rx_buf {
    uint8_t data[USB_BUF_SIZE];
    size_t pos;
    size_t len;
};

static ssize_t usb_read_exact(int fd, struct usb_rx_buf *rb, uint8_t *dst, size_t need) {
    size_t got = 0;
    while (got < need && !g_stop) {
        if (rb->pos < rb->len) {
            size_t avail = rb->len - rb->pos;
            size_t take = (avail < (need - got)) ? avail : (need - got);
            memcpy(dst + got, rb->data + rb->pos, take);
            rb->pos += take;
            got += take;
            continue;
        }
        ssize_t n = read(fd, rb->data, USB_BUF_SIZE);
        if (n < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == ESHUTDOWN ||
                errno == ENODEV || errno == ECONNRESET || errno == EPIPE) {
                if (got > 0) return -1;
                usleep(50000);
                continue;
            }
            fprintf(stderr, "adb-ffs: ep_out read error: %s\n", strerror(errno));
            usleep(100000);
            if (got > 0) return -1;
            continue;
        }
        if (n == 0) {
            if (got > 0) return -1;
            usleep(50000);
            continue;
        }
        rb->pos = 0;
        rb->len = (size_t)n;
    }
    return (got == need) ? (ssize_t)got : -1;
}

static void start_tcp_session(const struct adb_header *hdr, const uint8_t *payload, uint32_t dlen) {
    close_tcp(0, 0);
    int fd = connect_waydroid_tcp();
    if (fd < 0) return;

    uint64_t gen;
    pthread_mutex_lock(&g_tcp_lock);
    close_tcp_locked();
    g_tcp_fd = fd;
    gen = g_tcp_gen;
    pthread_mutex_unlock(&g_tcp_lock);

    struct tcp_reader_arg *targ = malloc(sizeof(*targ));
    if (!targ) {
        close_tcp(gen, 1);
        return;
    }
    targ->fd = fd;
    targ->gen = gen;

    pthread_t th;
    if (pthread_create(&th, NULL, tcp_to_usb_thread, targ) != 0) {
        free(targ);
        close_tcp(gen, 1);
        return;
    }
    pthread_detach(th);

    if (write_all(fd, hdr, sizeof(*hdr)) != 0 ||
        (dlen > 0 && write_all(fd, payload, dlen) != 0)) {
        close_tcp(gen, 1);
    }
}

int main(void) {
    signal(SIGPIPE, SIG_IGN);
    signal(SIGINT, handle_signal);
    signal(SIGTERM, handle_signal);

    g_ep0_fd = open(FFS_EP0_PATH, O_RDWR | O_CLOEXEC);
    if (g_ep0_fd < 0) {
        fprintf(stderr, "adb-ffs: open %s failed: %s\n", FFS_EP0_PATH, strerror(errno));
        return 1;
    }

    if (write_all(g_ep0_fd, &ffs_descriptors, sizeof(ffs_descriptors)) != 0) {
        fprintf(stderr, "adb-ffs: write descriptors failed: %s\n", strerror(errno));
        return 1;
    }
    if (write_all(g_ep0_fd, &ffs_strings, sizeof(ffs_strings)) != 0) {
        fprintf(stderr, "adb-ffs: write strings failed: %s\n", strerror(errno));
        return 1;
    }

    g_ep_out_fd = open(FFS_EP_OUT_PATH, O_RDONLY | O_CLOEXEC);
    if (g_ep_out_fd < 0) {
        fprintf(stderr, "adb-ffs: open %s failed: %s\n", FFS_EP_OUT_PATH, strerror(errno));
        return 1;
    }
    g_ep_in_fd = open(FFS_EP_IN_PATH, O_WRONLY | O_CLOEXEC);
    if (g_ep_in_fd < 0) {
        fprintf(stderr, "adb-ffs: open %s failed: %s\n", FFS_EP_IN_PATH, strerror(errno));
        return 1;
    }

    pthread_t ev_th;
    if (pthread_create(&ev_th, NULL, ep0_event_thread, NULL) != 0) {
        fprintf(stderr, "adb-ffs: failed to start ep0 thread\n");
        return 1;
    }

    fprintf(stderr, "adb-ffs: ready (ep0/ep1/ep2 open)\n");

    struct usb_rx_buf *rb = calloc(1, sizeof(*rb));
    uint8_t *payload = malloc(MAX_PAYLOAD);
    if (!rb || !payload) return 1;

    while (!g_stop) {
        struct adb_header hdr;
        if (usb_read_exact(g_ep_out_fd, rb, (uint8_t *)&hdr, sizeof(hdr)) != (ssize_t)sizeof(hdr)) {
            rb->pos = rb->len = 0;
            continue;
        }

        uint32_t cmd = le32toh(hdr.command);
        uint32_t magic = le32toh(hdr.magic);
        uint32_t dlen = le32toh(hdr.data_length);
        if (magic != (cmd ^ 0xffffffffU) || dlen > MAX_PAYLOAD) {
            fprintf(stderr, "adb-ffs: bad header cmd=0x%08x magic=0x%08x dlen=%u\n",
                    cmd, magic, dlen);
            rb->pos = rb->len = 0;
            continue;
        }

        if (dlen > 0 && usb_read_exact(g_ep_out_fd, rb, payload, dlen) != (ssize_t)dlen) {
            rb->pos = rb->len = 0;
            continue;
        }

        if (cmd == A_CNXN) {
            start_tcp_session(&hdr, payload, dlen);
        } else {
            uint64_t gen;
            int fd = get_tcp_fd(&gen);
            if (fd >= 0) {
                if (write_all(fd, &hdr, sizeof(hdr)) != 0 ||
                    (dlen > 0 && write_all(fd, payload, dlen) != 0)) {
                    close_tcp(gen, 1);
                }
            }
        }
    }

    close_tcp(0, 0);
    pthread_join(ev_th, NULL);
    free(payload);
    free(rb);
    close(g_ep_in_fd);
    close(g_ep_out_fd);
    close(g_ep0_fd);
    return 0;
}
