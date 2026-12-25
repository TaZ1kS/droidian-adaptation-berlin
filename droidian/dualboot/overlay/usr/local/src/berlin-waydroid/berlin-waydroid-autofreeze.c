#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <gio/gio.h>
#include <glib-unix.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wayland-client.h>

#include "wlr-foreign-toplevel-client-protocol.h"

#define FREEZE_PATH "/sys/fs/cgroup/lxc.payload.waydroid/cgroup.freeze"
#define FREEZE_DELAY_SEC 5

typedef struct {
    struct zwlr_foreign_toplevel_handle_v1 *handle;
    char *app_id;
    char *title;
    bool activated;
    bool minimized;
    bool logged_once;
} Toplevel;

static struct wl_display *g_display = NULL;
static struct wl_registry *g_registry = NULL;
static struct zwlr_foreign_toplevel_manager_v1 *g_mgr = NULL;
static GDBusConnection *g_sysbus = NULL;
static GDBusConnection *g_sesbus = NULL;
static GMainLoop *g_loop = NULL;
static GList *g_toplevels = NULL;
static bool g_screen_locked = false;
static guint g_freeze_timer = 0;
static guint g_wl_src = 0;

static bool str_contains_ci(const char *hay, const char *needle) {
    if (!hay || !needle) return false;
    size_t nlen = strlen(needle);
    for (const char *p = hay; *p; p++) {
        size_t i = 0;
        while (i < nlen && p[i] && tolower((unsigned char)p[i]) == tolower((unsigned char)needle[i])) {
            i++;
        }
        if (i == nlen) return true;
    }
    return false;
}

static bool is_waydroid_toplevel(const Toplevel *t) {
    return str_contains_ci(t->app_id, "waydroid");
}

static int read_freeze_state(void) {
    FILE *f = fopen(FREEZE_PATH, "r");
    if (!f) return -1;
    int ch = fgetc(f);
    fclose(f);
    if (ch == '0') return 0;
    if (ch == '1') return 1;
    return -1;
}

static void call_container_method(const char *method) {
    if (!g_sysbus) return;
    GError *err = NULL;
    GVariant *res = g_dbus_connection_call_sync(
        g_sysbus,
        "id.waydro.Container",
        "/ContainerManager",
        "id.waydro.ContainerManager",
        method,
        NULL,
        NULL,
        G_DBUS_CALL_FLAGS_NONE,
        3000,
        NULL,
        &err);
    if (err) {
        g_warning("D-Bus %s failed: %s", method, err->message);
        g_error_free(err);
    } else if (res) {
        g_variant_unref(res);
    }
}

static bool compute_want_active(void) {
    if (g_screen_locked) return false;
    for (GList *l = g_toplevels; l; l = l->next) {
        Toplevel *t = l->data;
        if (is_waydroid_toplevel(t) && t->activated && !t->minimized) {
            return true;
        }
    }
    return false;
}

static gboolean on_freeze_timeout(gpointer user_data) {
    (void)user_data;
    g_freeze_timer = 0;
    if (compute_want_active()) return G_SOURCE_REMOVE;
    int st = read_freeze_state();
    if (st == 0) {
        g_message("frozen (waydroid idle/background)");
        call_container_method("Freeze");
    }
    return G_SOURCE_REMOVE;
}

static void update_policy(void) {
    bool want_active = compute_want_active();
    if (want_active) {
        if (g_freeze_timer != 0) {
            g_source_remove(g_freeze_timer);
            g_freeze_timer = 0;
        }
        int st = read_freeze_state();
        if (st == 1) {
            g_message("unfrozen (waydroid active)");
            call_container_method("Unfreeze");
        }
    } else {
        int st = read_freeze_state();
        if (st == 0 && g_freeze_timer == 0) {
            g_freeze_timer = g_timeout_add_seconds(FREEZE_DELAY_SEC, on_freeze_timeout, NULL);
        }
    }
}

static void handle_title(void *data, struct zwlr_foreign_toplevel_handle_v1 *h, const char *title) {
    (void)h;
    Toplevel *t = data;
    free(t->title);
    t->title = strdup(title ? title : "");
}

static void handle_app_id(void *data, struct zwlr_foreign_toplevel_handle_v1 *h, const char *app_id) {
    (void)h;
    Toplevel *t = data;
    free(t->app_id);
    t->app_id = strdup(app_id ? app_id : "");
}

static void handle_output_enter(void *data, struct zwlr_foreign_toplevel_handle_v1 *h, struct wl_output *o) {
    (void)data; (void)h; (void)o;
}

static void handle_output_leave(void *data, struct zwlr_foreign_toplevel_handle_v1 *h, struct wl_output *o) {
    (void)data; (void)h; (void)o;
}

static void handle_state(void *data, struct zwlr_foreign_toplevel_handle_v1 *h, struct wl_array *state) {
    (void)h;
    Toplevel *t = data;
    bool act = false, min = false;
    uint32_t *p;
    wl_array_for_each(p, state) {
        if (*p == ZWLR_FOREIGN_TOPLEVEL_HANDLE_V1_STATE_ACTIVATED) act = true;
        if (*p == ZWLR_FOREIGN_TOPLEVEL_HANDLE_V1_STATE_MINIMIZED) min = true;
    }
    t->activated = act;
    t->minimized = min;
}

static void handle_done(void *data, struct zwlr_foreign_toplevel_handle_v1 *h) {
    (void)h;
    Toplevel *t = data;
    if (!t->logged_once && t->app_id) {
        g_message("toplevel app_id='%s' title='%s' activated=%d minimized=%d",
                  t->app_id, t->title ? t->title : "", t->activated, t->minimized);
        t->logged_once = true;
    }
    update_policy();
}

static void handle_closed(void *data, struct zwlr_foreign_toplevel_handle_v1 *h) {
    Toplevel *t = data;
    g_toplevels = g_list_remove(g_toplevels, t);
    zwlr_foreign_toplevel_handle_v1_destroy(h);
    free(t->app_id);
    free(t->title);
    free(t);
    update_policy();
}

static void handle_parent(void *data, struct zwlr_foreign_toplevel_handle_v1 *h,
                          struct zwlr_foreign_toplevel_handle_v1 *parent) {
    (void)data; (void)h; (void)parent;
}

static const struct zwlr_foreign_toplevel_handle_v1_listener g_handle_listener = {
    .title = handle_title,
    .app_id = handle_app_id,
    .output_enter = handle_output_enter,
    .output_leave = handle_output_leave,
    .state = handle_state,
    .done = handle_done,
    .closed = handle_closed,
    .parent = handle_parent,
};

static void mgr_toplevel(void *data, struct zwlr_foreign_toplevel_manager_v1 *mgr,
                         struct zwlr_foreign_toplevel_handle_v1 *handle) {
    (void)data; (void)mgr;
    Toplevel *t = calloc(1, sizeof(*t));
    if (!t) return;
    t->handle = handle;
    g_toplevels = g_list_append(g_toplevels, t);
    zwlr_foreign_toplevel_handle_v1_add_listener(handle, &g_handle_listener, t);
}

static void mgr_finished(void *data, struct zwlr_foreign_toplevel_manager_v1 *mgr) {
    (void)data; (void)mgr;
    g_warning("foreign toplevel manager finished");
    if (g_loop) g_main_loop_quit(g_loop);
}

static const struct zwlr_foreign_toplevel_manager_v1_listener g_mgr_listener = {
    .toplevel = mgr_toplevel,
    .finished = mgr_finished,
};

static void reg_global(void *data, struct wl_registry *reg, uint32_t name,
                       const char *interface, uint32_t version) {
    (void)data;
    if (strcmp(interface, zwlr_foreign_toplevel_manager_v1_interface.name) == 0) {
        uint32_t ver = version < 3 ? version : 3;
        g_mgr = wl_registry_bind(reg, name, &zwlr_foreign_toplevel_manager_v1_interface, ver);
        zwlr_foreign_toplevel_manager_v1_add_listener(g_mgr, &g_mgr_listener, NULL);
        g_message("bound zwlr_foreign_toplevel_manager_v1 v%u", ver);
    }
}

static void reg_remove(void *data, struct wl_registry *reg, uint32_t name) {
    (void)data; (void)reg; (void)name;
}

static const struct wl_registry_listener g_reg_listener = {
    .global = reg_global,
    .global_remove = reg_remove,
};

static gboolean on_wl_fd(gint fd, GIOCondition cond, gpointer user_data) {
    (void)fd; (void)user_data;
    if (cond & (G_IO_ERR | G_IO_HUP)) {
        g_warning("Wayland display disconnected");
        g_main_loop_quit(g_loop);
        return G_SOURCE_REMOVE;
    }
    if (wl_display_dispatch(g_display) < 0) {
        g_warning("wl_display_dispatch failed: %s", strerror(errno));
        g_main_loop_quit(g_loop);
        return G_SOURCE_REMOVE;
    }
    wl_display_flush(g_display);
    return G_SOURCE_CONTINUE;
}

static void on_screensaver_active_changed(GDBusConnection *conn, const gchar *sender,
                                          const gchar *path, const gchar *iface,
                                          const gchar *signal, GVariant *params,
                                          gpointer user_data) {
    (void)conn; (void)sender; (void)path; (void)iface; (void)signal; (void)user_data;
    gboolean active = FALSE;
    g_variant_get(params, "(b)", &active);
    g_screen_locked = active ? true : false;
    g_message("screensaver locked=%d", g_screen_locked);
    update_policy();
}

static gboolean on_sigterm(gpointer user_data) {
    (void)user_data;
    g_main_loop_quit(g_loop);
    return G_SOURCE_REMOVE;
}

int main(void) {
    setvbuf(stdout, NULL, _IOLBF, 0);
    setvbuf(stderr, NULL, _IOLBF, 0);

    GError *err = NULL;
    g_sysbus = g_bus_get_sync(G_BUS_TYPE_SYSTEM, NULL, &err);
    if (!g_sysbus) {
        g_critical("failed to connect to system bus: %s", err->message);
        g_error_free(err);
        return 1;
    }

    g_sesbus = g_bus_get_sync(G_BUS_TYPE_SESSION, NULL, &err);
    if (!g_sesbus) {
        g_warning("failed to connect to session bus: %s", err->message);
        g_error_free(err);
        err = NULL;
    } else {
        GVariant *res = g_dbus_connection_call_sync(
            g_sesbus, "org.gnome.ScreenSaver", "/org/gnome/ScreenSaver",
            "org.gnome.ScreenSaver", "GetActive", NULL, G_VARIANT_TYPE("(b)"),
            G_DBUS_CALL_FLAGS_NONE, 2000, NULL, NULL);
        if (res) {
            gboolean active = FALSE;
            g_variant_get(res, "(b)", &active);
            g_screen_locked = active ? true : false;
            g_variant_unref(res);
        }
        g_dbus_connection_signal_subscribe(
            g_sesbus, "org.gnome.ScreenSaver", "org.gnome.ScreenSaver",
            "ActiveChanged", "/org/gnome/ScreenSaver", NULL,
            G_DBUS_SIGNAL_FLAGS_NONE, on_screensaver_active_changed, NULL, NULL);
    }

    g_display = wl_display_connect(NULL);
    if (!g_display) {
        g_critical("wl_display_connect failed");
        return 1;
    }

    g_registry = wl_display_get_registry(g_display);
    wl_registry_add_listener(g_registry, &g_reg_listener, NULL);
    wl_display_roundtrip(g_display);
    if (!g_mgr) {
        g_critical("compositor does not expose zwlr_foreign_toplevel_manager_v1");
        return 1;
    }
    wl_display_roundtrip(g_display);
    wl_display_flush(g_display);

    g_loop = g_main_loop_new(NULL, FALSE);
    g_wl_src = g_unix_fd_add(wl_display_get_fd(g_display), G_IO_IN | G_IO_ERR | G_IO_HUP, on_wl_fd, NULL);
    g_unix_signal_add(SIGTERM, on_sigterm, NULL);
    g_unix_signal_add(SIGINT, on_sigterm, NULL);

    update_policy();
    g_main_loop_run(g_loop);

    if (g_freeze_timer) g_source_remove(g_freeze_timer);
    if (g_wl_src) g_source_remove(g_wl_src);
    g_main_loop_unref(g_loop);
    if (g_mgr) zwlr_foreign_toplevel_manager_v1_destroy(g_mgr);
    if (g_registry) wl_registry_destroy(g_registry);
    wl_display_disconnect(g_display);
    return 0;
}
