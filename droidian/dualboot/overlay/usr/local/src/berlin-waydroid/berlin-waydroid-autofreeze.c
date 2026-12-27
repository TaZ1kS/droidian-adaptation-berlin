#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <gio/gio.h>
#include <glib-unix.h>
#include <pulse/glib-mainloop.h>
#include <pulse/pulseaudio.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wayland-client.h>

#include "wlr-foreign-toplevel-client-protocol.h"

#define FREEZE_PATH "/sys/fs/cgroup/lxc.payload.waydroid/cgroup.freeze"
#define FREEZE_DELAY_SEC 15
#define SLEEP_DELAY_SEC 3
#define PA_RECONNECT_DELAY_SEC 3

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
static guint g_sleep_timer = 0;
static bool g_android_asleep = false;
static bool g_ui_was_active = false;
static bool g_ui_logged_init = false;
static guint g_wl_src = 0;
static pa_glib_mainloop *g_pa_ml = NULL;
static pa_context *g_pa_ctx = NULL;
static guint g_pa_reconnect_timer = 0;
static GHashTable *g_wd_sink_inputs = NULL;
static GHashTable *g_wd_source_outputs = NULL;
static bool g_audio_active_logged = false;
static bool g_pa_shutting_down = false;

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

static bool is_waydroid_proplist(const pa_proplist *p) {
    if (!p) return false;
    static const char *const keys[] = {
        PA_PROP_APPLICATION_NAME,
        PA_PROP_APPLICATION_ICON_NAME,
        PA_PROP_APPLICATION_PROCESS_HOST,
        PA_PROP_APPLICATION_PROCESS_MACHINE_ID,
    };
    for (size_t i = 0; i < G_N_ELEMENTS(keys); i++) {
        const char *val = pa_proplist_gets(p, keys[i]);
        if (val && str_contains_ci(val, "waydroid")) {
            return true;
        }
    }
    return false;
}

static bool is_waydroid_audio_active(void) {
    if (g_wd_sink_inputs && g_hash_table_size(g_wd_sink_inputs) > 0) return true;
    if (g_wd_source_outputs && g_hash_table_size(g_wd_source_outputs) > 0) return true;
    return false;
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

static bool call_set_display_awake(bool awake) {
    if (!g_sysbus) return false;
    GError *err = NULL;
    GVariant *res = g_dbus_connection_call_sync(
        g_sysbus,
        "id.waydro.Container",
        "/ContainerManager",
        "id.waydro.ContainerManager",
        "SetDisplayAwake",
        g_variant_new("(b)", awake ? TRUE : FALSE),
        G_VARIANT_TYPE("(b)"),
        G_DBUS_CALL_FLAGS_NONE,
        4000,
        NULL,
        &err);
    if (err) {
        g_warning("D-Bus SetDisplayAwake(%d) failed: %s", awake, err->message);
        g_error_free(err);
        return false;
    }
    gboolean ok = FALSE;
    if (res) {
        g_variant_get(res, "(b)", &ok);
        g_variant_unref(res);
    }
    return ok ? true : false;
}

static bool call_can_autofreeze(void) {
    if (!g_sysbus) return true;
    GError *err = NULL;
    GVariant *res = g_dbus_connection_call_sync(
        g_sysbus,
        "id.waydro.Container",
        "/ContainerManager",
        "id.waydro.ContainerManager",
        "CanAutoFreeze",
        NULL,
        G_VARIANT_TYPE("(b)"),
        G_DBUS_CALL_FLAGS_NONE,
        3500,
        NULL,
        &err);
    if (err) {
        g_warning("D-Bus CanAutoFreeze failed: %s", err->message);
        g_error_free(err);
        return true;
    }
    gboolean ok = TRUE;
    if (res) {
        g_variant_get(res, "(b)", &ok);
        g_variant_unref(res);
    }
    return ok ? true : false;
}

static bool compute_want_ui(void) {
    if (g_screen_locked) return false;
    for (GList *l = g_toplevels; l; l = l->next) {
        Toplevel *t = l->data;
        if (is_waydroid_toplevel(t) && t->activated && !t->minimized) {
            return true;
        }
    }
    return false;
}

static bool compute_want_active(void) {
    return compute_want_ui() || is_waydroid_audio_active();
}

static gboolean on_sleep_timeout(gpointer user_data) {
    (void)user_data;
    g_sleep_timer = 0;
    if (!compute_want_ui() && is_waydroid_audio_active() && read_freeze_state() == 0 && !g_android_asleep) {
        if (call_set_display_awake(false)) {
            g_android_asleep = true;
            g_message("android display asleep (background audio)");
        }
    }
    return G_SOURCE_REMOVE;
}

static gboolean on_freeze_timeout(gpointer user_data) {
    (void)user_data;
    g_freeze_timer = 0;
    if (compute_want_active()) return G_SOURCE_REMOVE;
    int st = read_freeze_state();
    if (st == 0) {
        if (!call_can_autofreeze()) {
            g_freeze_timer = g_timeout_add_seconds(FREEZE_DELAY_SEC, on_freeze_timeout, NULL);
            return G_SOURCE_REMOVE;
        }
        g_message("frozen (waydroid idle/background)");
        call_container_method("Freeze");
    }
    return G_SOURCE_REMOVE;
}

static void update_policy(void) {
    bool want_ui = compute_want_ui();
    bool audio_active = is_waydroid_audio_active();

    if (!g_ui_logged_init || want_ui != g_ui_was_active) {
        g_ui_logged_init = true;
        g_message("waydroid ui active=%d", want_ui ? 1 : 0);
    }

    if (want_ui) {
        if (g_freeze_timer != 0) {
            g_source_remove(g_freeze_timer);
            g_freeze_timer = 0;
        }
        if (g_sleep_timer != 0) {
            g_source_remove(g_sleep_timer);
            g_sleep_timer = 0;
        }
        if (read_freeze_state() == 1) {
            g_message("unfrozen (waydroid active)");
            call_container_method("Unfreeze");
        }
        if (g_android_asleep || !g_ui_was_active) {
            if (read_freeze_state() == 0) {
                call_set_display_awake(true);
                if (g_android_asleep) {
                    g_message("android display awake");
                }
                g_android_asleep = false;
            }
        }
        g_ui_was_active = true;
    } else if (audio_active) {
        g_ui_was_active = false;
        if (g_freeze_timer != 0) {
            g_source_remove(g_freeze_timer);
            g_freeze_timer = 0;
        }
        if (read_freeze_state() == 1) {
            g_message("unfrozen (waydroid audio active)");
            call_container_method("Unfreeze");
        }
        if (!g_android_asleep && g_sleep_timer == 0) {
            g_sleep_timer = g_timeout_add_seconds(SLEEP_DELAY_SEC, on_sleep_timeout, NULL);
        }
    } else {
        g_ui_was_active = false;
        if (g_sleep_timer != 0) {
            g_source_remove(g_sleep_timer);
            g_sleep_timer = 0;
        }
        if (read_freeze_state() == 0 && g_freeze_timer == 0) {
            g_freeze_timer = g_timeout_add_seconds(FREEZE_DELAY_SEC, on_freeze_timeout, NULL);
        }
    }
}

static void on_audio_state_changed(void) {
    bool cur = is_waydroid_audio_active();
    if (cur != g_audio_active_logged) {
        g_audio_active_logged = cur;
        g_message("waydroid audio active=%d (sink_inputs=%u source_outputs=%u)",
                  cur,
                  g_wd_sink_inputs ? g_hash_table_size(g_wd_sink_inputs) : 0,
                  g_wd_source_outputs ? g_hash_table_size(g_wd_source_outputs) : 0);
    }
    update_policy();
}

static void on_sink_input_info(pa_context *c, const pa_sink_input_info *info,
                               int eol, void *userdata) {
    (void)c; (void)userdata;
    if (eol != 0) {
        on_audio_state_changed();
        return;
    }
    if (!info || !g_wd_sink_inputs) return;
    if (is_waydroid_proplist(info->proplist) && !info->corked) {
        g_hash_table_add(g_wd_sink_inputs, GUINT_TO_POINTER(info->index));
    } else {
        g_hash_table_remove(g_wd_sink_inputs, GUINT_TO_POINTER(info->index));
    }
}

static void on_source_output_info(pa_context *c, const pa_source_output_info *info,
                                  int eol, void *userdata) {
    (void)c; (void)userdata;
    if (eol != 0) {
        on_audio_state_changed();
        return;
    }
    if (!info || !g_wd_source_outputs) return;
    if (is_waydroid_proplist(info->proplist) && !info->corked) {
        g_hash_table_add(g_wd_source_outputs, GUINT_TO_POINTER(info->index));
    } else {
        g_hash_table_remove(g_wd_source_outputs, GUINT_TO_POINTER(info->index));
    }
}

static void on_pa_subscribe(pa_context *c, pa_subscription_event_type_t t,
                            uint32_t idx, void *userdata) {
    (void)userdata;
    pa_subscription_event_type_t fac = t & PA_SUBSCRIPTION_EVENT_FACILITY_MASK;
    pa_subscription_event_type_t type = t & PA_SUBSCRIPTION_EVENT_TYPE_MASK;
    pa_operation *op = NULL;

    if (fac == PA_SUBSCRIPTION_EVENT_SINK_INPUT) {
        if (type == PA_SUBSCRIPTION_EVENT_REMOVE) {
            if (g_wd_sink_inputs) g_hash_table_remove(g_wd_sink_inputs, GUINT_TO_POINTER(idx));
            on_audio_state_changed();
        } else if (type == PA_SUBSCRIPTION_EVENT_NEW || type == PA_SUBSCRIPTION_EVENT_CHANGE) {
            op = pa_context_get_sink_input_info(c, idx, on_sink_input_info, NULL);
        }
    } else if (fac == PA_SUBSCRIPTION_EVENT_SOURCE_OUTPUT) {
        if (type == PA_SUBSCRIPTION_EVENT_REMOVE) {
            if (g_wd_source_outputs) g_hash_table_remove(g_wd_source_outputs, GUINT_TO_POINTER(idx));
            on_audio_state_changed();
        } else if (type == PA_SUBSCRIPTION_EVENT_NEW || type == PA_SUBSCRIPTION_EVENT_CHANGE) {
            op = pa_context_get_source_output_info(c, idx, on_source_output_info, NULL);
        }
    }

    if (op) pa_operation_unref(op);
}

static void pa_connect(void);

static gboolean on_pa_reconnect(gpointer user_data) {
    (void)user_data;
    g_pa_reconnect_timer = 0;
    if (!g_pa_shutting_down) {
        pa_connect();
    }
    return G_SOURCE_REMOVE;
}

static gboolean on_pa_deferred_teardown(gpointer user_data) {
    pa_context *c = user_data;
    if (c) {
        pa_context_unref(c);
    }
    if (!g_pa_shutting_down && g_pa_reconnect_timer == 0) {
        g_pa_reconnect_timer = g_timeout_add_seconds(PA_RECONNECT_DELAY_SEC, on_pa_reconnect, NULL);
    }
    return G_SOURCE_REMOVE;
}

static void on_pa_state(pa_context *c, void *userdata) {
    (void)userdata;
    if (c != g_pa_ctx) return;

    pa_context_state_t st = pa_context_get_state(c);
    if (st == PA_CONTEXT_READY) {
        pa_operation *op;
        if (g_wd_sink_inputs) g_hash_table_remove_all(g_wd_sink_inputs);
        if (g_wd_source_outputs) g_hash_table_remove_all(g_wd_source_outputs);
        pa_context_set_subscribe_callback(c, on_pa_subscribe, NULL);
        op = pa_context_subscribe(
            c,
            PA_SUBSCRIPTION_MASK_SINK_INPUT | PA_SUBSCRIPTION_MASK_SOURCE_OUTPUT,
            NULL,
            NULL);
        if (op) pa_operation_unref(op);
        op = pa_context_get_sink_input_info_list(c, on_sink_input_info, NULL);
        if (op) pa_operation_unref(op);
        op = pa_context_get_source_output_info_list(c, on_source_output_info, NULL);
        if (op) pa_operation_unref(op);
        g_message("connected to PulseAudio");
    } else if (st == PA_CONTEXT_FAILED || st == PA_CONTEXT_TERMINATED) {
        g_warning("PulseAudio connection %s: %s",
                  st == PA_CONTEXT_FAILED ? "failed" : "terminated",
                  pa_strerror(pa_context_errno(c)));
        if (g_wd_sink_inputs) g_hash_table_remove_all(g_wd_sink_inputs);
        if (g_wd_source_outputs) g_hash_table_remove_all(g_wd_source_outputs);
        on_audio_state_changed();
        pa_context_set_state_callback(c, NULL, NULL);
        pa_context_set_subscribe_callback(c, NULL, NULL);
        g_pa_ctx = NULL;
        g_idle_add(on_pa_deferred_teardown, c);
    }
}

static void pa_connect(void) {
    if (!g_pa_ml || g_pa_ctx || g_pa_shutting_down) return;
    pa_context *c = pa_context_new(pa_glib_mainloop_get_api(g_pa_ml), "berlin-waydroid-autofreeze");
    if (!c) {
        g_warning("pa_context_new failed");
        if (g_pa_reconnect_timer == 0) {
            g_pa_reconnect_timer = g_timeout_add_seconds(PA_RECONNECT_DELAY_SEC, on_pa_reconnect, NULL);
        }
        return;
    }
    g_pa_ctx = c;
    pa_context_set_state_callback(c, on_pa_state, NULL);
    if (pa_context_connect(c, NULL, PA_CONTEXT_NOFAIL, NULL) < 0) {
        g_warning("pa_context_connect failed: %s", pa_strerror(pa_context_errno(c)));
        pa_context_set_state_callback(c, NULL, NULL);
        pa_context_unref(c);
        g_pa_ctx = NULL;
        if (g_pa_reconnect_timer == 0) {
            g_pa_reconnect_timer = g_timeout_add_seconds(PA_RECONNECT_DELAY_SEC, on_pa_reconnect, NULL);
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
    g_wd_sink_inputs = g_hash_table_new(g_direct_hash, g_direct_equal);
    g_wd_source_outputs = g_hash_table_new(g_direct_hash, g_direct_equal);
    g_pa_ml = pa_glib_mainloop_new(g_main_loop_get_context(g_loop));
    if (g_pa_ml) {
        pa_connect();
    } else {
        g_warning("pa_glib_mainloop_new failed");
    }

    g_wl_src = g_unix_fd_add(wl_display_get_fd(g_display), G_IO_IN | G_IO_ERR | G_IO_HUP, on_wl_fd, NULL);
    g_unix_signal_add(SIGTERM, on_sigterm, NULL);
    g_unix_signal_add(SIGINT, on_sigterm, NULL);

    update_policy();
    g_main_loop_run(g_loop);

    g_pa_shutting_down = true;
    if (g_pa_reconnect_timer) {
        g_source_remove(g_pa_reconnect_timer);
        g_pa_reconnect_timer = 0;
    }
    if (g_pa_ctx) {
        pa_context_set_state_callback(g_pa_ctx, NULL, NULL);
        pa_context_set_subscribe_callback(g_pa_ctx, NULL, NULL);
        pa_context_disconnect(g_pa_ctx);
        pa_context_unref(g_pa_ctx);
        g_pa_ctx = NULL;
    }
    if (g_pa_ml) {
        pa_glib_mainloop_free(g_pa_ml);
        g_pa_ml = NULL;
    }
    if (g_wd_sink_inputs) {
        g_hash_table_destroy(g_wd_sink_inputs);
        g_wd_sink_inputs = NULL;
    }
    if (g_wd_source_outputs) {
        g_hash_table_destroy(g_wd_source_outputs);
        g_wd_source_outputs = NULL;
    }
    if (g_sleep_timer) g_source_remove(g_sleep_timer);
    if (g_freeze_timer) g_source_remove(g_freeze_timer);
    if (g_wl_src) g_source_remove(g_wl_src);
    g_main_loop_unref(g_loop);
    if (g_mgr) zwlr_foreign_toplevel_manager_v1_destroy(g_mgr);
    if (g_registry) wl_registry_destroy(g_registry);
    wl_display_disconnect(g_display);
    return 0;
}
