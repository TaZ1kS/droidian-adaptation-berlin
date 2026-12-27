#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

/*
 * Workaround for libwlroots12a (0.17.4-1~git20250516...bbe45e2) hwcomposer
 * backend bug in backend/hwcomposer/output.c:output_commit().
 *
 * wlr_output_commit_state() unconditionally clears output->needs_frame and
 * sets output->frame_pending = true whenever the output remains enabled.
 * hwcomposer's output_commit() only calls wlr_output_send_present() and
 * hwc_schedule_frame() (arming the frame timerfd) for:
 *   - WLR_OUTPUT_STATE_BUFFER (bit 0)
 *   - state->committed == 0
 *   - WLR_OUTPUT_STATE_TRANSFORM (bit 5)
 * For WLR_OUTPUT_STATE_SCALE (bit 4) and other non-buffer commits while the
 * output is idle (no timerfd already armed), output->frame_pending stays true
 * forever, causing wlr_output_schedule_frame() to return immediately and
 * freezing the display at 0 fps until a power-mode cycle or transform change.
 *
 * Fix: after a successful non-buffer, non-transform, non-enable commit on an
 * enabled hwcomposer output with frame_pending == 1, invoke
 * output->impl->commit(output, &empty_state) (committed == 0), hitting the
 * existing branch that sends present and arms the hwcomposer frame timerfd
 * without emitting a duplicate commit event or altering transform.
 *
 * Offsets verified against /usr/lib/aarch64-linux-gnu/libwlroots.so.12a:
 *   struct wlr_output.impl          = 0x00 (ptr)
 *   struct wlr_output_impl.commit   = 0x20 (fn ptr)
 *   struct wlr_output.enabled       = 0x84 (bool / uint8_t)
 *   struct wlr_output.frame_pending = 0x9d (bool / uint8_t)
 *   struct wlr_output_state.committed = 0x00 (uint32_t)
 */

#define WLR_OUTPUT_STATE_BUFFER    (1u << 0)
#define WLR_OUTPUT_STATE_ENABLED   (1u << 3)
#define WLR_OUTPUT_STATE_TRANSFORM (1u << 5)

#define WLR_OUTPUT_OFF_IMPL          0x00
#define WLR_OUTPUT_IMPL_OFF_COMMIT   0x20
#define WLR_OUTPUT_OFF_ENABLED       0x84
#define WLR_OUTPUT_OFF_FRAME_PENDING 0x9d

typedef int (*wlr_commit_state_fn)(void *output, const void *state);
typedef int (*wlr_is_hwc_fn)(const void *output);
typedef void (*wlr_state_init_fn)(void *state);
typedef void (*wlr_state_finish_fn)(void *state);

static __thread int in_commit_hook = 0;

int wlr_output_commit_state(void *output, const void *state) {
    static wlr_commit_state_fn real_commit = NULL;
    static wlr_is_hwc_fn is_hwc = NULL;
    static wlr_state_init_fn state_init = NULL;
    static wlr_state_finish_fn state_finish = NULL;
    static int resolved = 0;

    if (!real_commit) {
        real_commit = (wlr_commit_state_fn)dlsym(RTLD_NEXT, "wlr_output_commit_state");
    }
    if (!real_commit) {
        fprintf(stderr, "[berlin-scale] missing wlr_output_commit_state\n");
        return 0;
    }

    if (in_commit_hook || !output || !state) {
        return real_commit(output, state);
    }

    if (!resolved) {
        is_hwc = (wlr_is_hwc_fn)dlsym(RTLD_DEFAULT, "wlr_output_is_hwcomposer");
        state_init = (wlr_state_init_fn)dlsym(RTLD_DEFAULT, "wlr_output_state_init");
        state_finish = (wlr_state_finish_fn)dlsym(RTLD_DEFAULT, "wlr_output_state_finish");
        resolved = 1;
    }

    uint32_t committed = 0;
    memcpy(&committed, state, sizeof(committed));

    in_commit_hook = 1;
    int ok = real_commit(output, state);

    if (ok && is_hwc && is_hwc(output) &&
        committed != 0 &&
        !(committed & WLR_OUTPUT_STATE_BUFFER)) {
        const unsigned char *out = (const unsigned char *)output;
        uint8_t enabled = out[WLR_OUTPUT_OFF_ENABLED];
        uint8_t frame_pending = out[WLR_OUTPUT_OFF_FRAME_PENDING];
        /*
         * wlr_output_commit_state() clears unchanged bits (MODE, ENABLED,
         * TRANSFORM) before invoking impl->commit(), so a scale-only change
         * arrives with phoc passing 0x3c/0x38 while hwcomposer receives 0x10.
         * Checking enabled && frame_pending after real_commit() returns handles
         * both stripped and unstripped non-buffer commits and skips disable
         * commits because enabled is already 0 on return.
         */
        if (enabled && frame_pending) {
            const void *impl = NULL;
            memcpy(&impl, out + WLR_OUTPUT_OFF_IMPL, sizeof(impl));
            if (impl) {
                wlr_commit_state_fn impl_commit = NULL;
                memcpy(&impl_commit,
                       (const unsigned char *)impl + WLR_OUTPUT_IMPL_OFF_COMMIT,
                       sizeof(impl_commit));
                if (impl_commit) {
                    unsigned char empty[256];
                    memset(empty, 0, sizeof(empty));
                    if (state_init) {
                        state_init(empty);
                    }
                    impl_commit(output, empty);
                    if (state_finish) {
                        state_finish(empty);
                    }
                    fprintf(stderr,
                            "[berlin-scale] armed frame timer after non-buffer commit 0x%x\n",
                            committed);
                }
            }
        }
    }

    in_commit_hook = 0;
    return ok;
}
