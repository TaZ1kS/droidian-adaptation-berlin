#define _GNU_SOURCE
#include <dlfcn.h>
#include <gio/gio.h>
#include <glib.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define SELF_LIB_BASENAME "libberlin_phosh_screenshot_delay.so"
#define SCREENSHOT_DELAY_MS 400

typedef void (*ActionActivateFn)(GSimpleAction *action, GVariant *parameter, gpointer user_data);
typedef void (*AddActionEntriesFn)(GActionMap *action_map,
                                   const GActionEntry *entries,
                                   gint n_entries,
                                   gpointer user_data);

typedef struct {
    GSimpleAction *action;
    GVariant *param;
    gpointer data;
} DelayedShotCtx;

static int g_is_phosh = 0;
static ActionActivateFn g_toggle_activate = NULL;
static gpointer g_toggle_data = NULL;
static ActionActivateFn g_orig_screenshot_activate = NULL;
static gboolean g_pending = FALSE;

static void strip_self_from_ld_preload(void) {
    const char *preload = getenv("LD_PRELOAD");
    if (!preload || !*preload)
        return;

    if (!strstr(preload, SELF_LIB_BASENAME))
        return;

    GString *out = g_string_new(NULL);
    const char *p = preload;
    while (*p) {
        while (*p == ' ' || *p == ':')
            p++;
        if (!*p)
            break;
        const char *start = p;
        while (*p && *p != ' ' && *p != ':')
            p++;
        size_t len = (size_t)(p - start);
        char *tok = g_strndup(start, len);
        if (!strstr(tok, SELF_LIB_BASENAME)) {
            if (out->len > 0)
                g_string_append_c(out, ':');
            g_string_append(out, tok);
        }
        g_free(tok);
    }

    if (out->len == 0)
        unsetenv("LD_PRELOAD");
    else
        setenv("LD_PRELOAD", out->str, 1);

    g_string_free(out, TRUE);
}

__attribute__((constructor))
static void berlin_screenshot_delay_init(void) {
    char exe[512];
    ssize_t n = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    if (n > 0) {
        exe[n] = '\0';
        const char *suffix = "/phosh";
        size_t elen = (size_t)n;
        size_t slen = strlen(suffix);
        if (elen >= slen && strcmp(exe + elen - slen, suffix) == 0) {
            g_is_phosh = 1;
            strip_self_from_ld_preload();
        }
    }
}

static gboolean berlin_fire_screenshot_cb(gpointer user_data) {
    DelayedShotCtx *ctx = (DelayedShotCtx *)user_data;
    g_pending = FALSE;

    if (g_orig_screenshot_activate) {
        g_orig_screenshot_activate(ctx->action, ctx->param, ctx->data);
    }

    if (ctx->action)
        g_object_unref(ctx->action);
    if (ctx->param)
        g_variant_unref(ctx->param);
    if (ctx->data)
        g_object_unref(ctx->data);
    g_free(ctx);
    return G_SOURCE_REMOVE;
}

static void berlin_delayed_screenshot_activate(GSimpleAction *action,
                                               GVariant *param,
                                               gpointer data) {
    if (g_pending)
        return;

    /* Close the power menu immediately before scheduling the screenshot. */
    if (g_toggle_activate && g_toggle_data == data) {
        g_toggle_activate(NULL, NULL, data);
    }

    DelayedShotCtx *ctx = g_new0(DelayedShotCtx, 1);
    ctx->action = action ? g_object_ref(action) : NULL;
    ctx->param = param ? g_variant_ref(param) : NULL;
    ctx->data = data ? g_object_ref(data) : NULL;

    g_pending = TRUE;
    g_timeout_add(SCREENSHOT_DELAY_MS, berlin_fire_screenshot_cb, ctx);
}

void g_action_map_add_action_entries(GActionMap *action_map,
                                     const GActionEntry *entries,
                                     gint n_entries,
                                     gpointer user_data) {
    static AddActionEntriesFn real_fn = NULL;
    if (!real_fn) {
        real_fn = (AddActionEntriesFn)dlsym(RTLD_NEXT, "g_action_map_add_action_entries");
    }
    if (!real_fn)
        return;

    if (!g_is_phosh || !entries || n_entries <= 0) {
        real_fn(action_map, entries, n_entries, user_data);
        return;
    }

    if (n_entries == 1 && entries[0].name &&
        strcmp(entries[0].name, "power.toggle-menu") == 0) {
        g_toggle_activate = entries[0].activate;
        g_toggle_data = user_data;
        real_fn(action_map, entries, n_entries, user_data);
        return;
    }

    if (n_entries >= 4) {
        gboolean has_poweroff = FALSE;
        gboolean has_screenshot = FALSE;
        gint shot_idx = -1;
        for (gint i = 0; i < n_entries; i++) {
            if (!entries[i].name)
                continue;
            if (strcmp(entries[i].name, "poweroff") == 0)
                has_poweroff = TRUE;
            else if (strcmp(entries[i].name, "screenshot") == 0) {
                has_screenshot = TRUE;
                shot_idx = i;
            }
        }
        if (has_poweroff && has_screenshot && shot_idx >= 0 && entries[shot_idx].activate) {
            GActionEntry *copy = g_memdup2(entries, (gsize)n_entries * sizeof(GActionEntry));
            g_orig_screenshot_activate = copy[shot_idx].activate;
            copy[shot_idx].activate = berlin_delayed_screenshot_activate;
            real_fn(action_map, copy, n_entries, user_data);
            g_free(copy);
            return;
        }
    }

    real_fn(action_map, entries, n_entries, user_data);
}
