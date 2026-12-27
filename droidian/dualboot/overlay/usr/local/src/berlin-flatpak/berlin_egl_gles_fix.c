#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define EGL_FALSE 0
#define EGL_SUCCESS 0x3000
#define EGL_NONE 0x3038
#define EGL_COLOR_BUFFER_TYPE 0x303F
#define EGL_BIND_TO_TEXTURE_RGB 0x3039
#define EGL_BIND_TO_TEXTURE_RGBA 0x303A
#define EGL_RENDERABLE_TYPE 0x3040
#define EGL_CONFORMANT 0x3042

#define EGL_OPENGL_ES2_BIT 0x0004
#define EGL_OPENGL_BIT 0x0008

#define EGL_OPENGL_ES_API 0x30A0
#define EGL_OPENGL_API 0x30A2

#define EGL_CONTEXT_MAJOR_VERSION 0x3098
#define EGL_CONTEXT_MINOR_VERSION 0x30FB
#define EGL_CONTEXT_FLAGS_KHR 0x30FC
#define EGL_CONTEXT_OPENGL_PROFILE_MASK 0x30FD
#define EGL_CONTEXT_OPENGL_DEBUG 0x31B0
#define EGL_CONTEXT_OPENGL_FORWARD_COMPATIBLE 0x31B1

typedef unsigned int EGLBoolean;
typedef unsigned int EGLenum;
typedef int EGLint;
typedef void *EGLDisplay;
typedef void *EGLConfig;
typedef void *EGLContext;
typedef void *EGLSurface;
typedef uintptr_t EGLNativeWindowType;
typedef void (*__eglMustCastToProperFunctionPointerType)(void);

typedef EGLint (*eglGetError_fn)(void);
typedef EGLBoolean (*eglChooseConfig_fn)(EGLDisplay, const EGLint *, EGLConfig *, EGLint, EGLint *);
typedef EGLBoolean (*eglBindAPI_fn)(EGLenum);
typedef EGLContext (*eglCreateContext_fn)(EGLDisplay, EGLConfig, EGLContext, const EGLint *);
typedef EGLBoolean (*eglDestroyContext_fn)(EGLDisplay, EGLContext);
typedef EGLSurface (*eglCreateWindowSurface_fn)(EGLDisplay, EGLConfig, EGLNativeWindowType, const EGLint *);
typedef EGLBoolean (*eglDestroySurface_fn)(EGLDisplay, EGLSurface);
typedef EGLBoolean (*eglMakeCurrent_fn)(EGLDisplay, EGLSurface, EGLSurface, EGLContext);
typedef EGLBoolean (*eglSwapBuffers_fn)(EGLDisplay, EGLSurface);
typedef __eglMustCastToProperFunctionPointerType (*eglGetProcAddress_fn)(const char *);
typedef unsigned int (*glGetGraphicsResetStatus_fn)(void);

static eglGetError_fn g_real_eglGetError = NULL;
static glGetGraphicsResetStatus_fn g_real_reset_status = NULL;

static int trace_enabled(void) {
    static int enabled = -1;
    if (enabled < 0) {
        const char *env = getenv("BERLIN_EGL_TRACE");
        enabled = (env && env[0] == '1') ? 1 : 0;
    }
    return enabled;
}

static EGLint real_egl_get_error(void) {
    if (!g_real_eglGetError) {
        g_real_eglGetError = (eglGetError_fn)dlsym(RTLD_NEXT, "eglGetError");
    }
    return g_real_eglGetError ? g_real_eglGetError() : -1;
}

EGLint eglGetError(void) {
    EGLint err = real_egl_get_error();
    if (trace_enabled() && err != EGL_SUCCESS) {
        fprintf(stderr, "[berlin_egl_fix] eglGetError() -> 0x%x\n", err);
        fflush(stderr);
    }
    return err;
}

static unsigned int my_glGetGraphicsResetStatus(void) {
    /* libhybris/Adreno returns a garbage pointer value (e.g. 0x8450e680) instead of GL_NO_ERROR (0). */
    return 0;
}

__eglMustCastToProperFunctionPointerType eglGetProcAddress(const char *procname) {
    static eglGetProcAddress_fn real_fn = NULL;
    if (!real_fn) {
        real_fn = (eglGetProcAddress_fn)dlsym(RTLD_NEXT, "eglGetProcAddress");
    }
    if (!real_fn) {
        return NULL;
    }
    __eglMustCastToProperFunctionPointerType ptr = real_fn(procname);
    if (ptr && procname &&
        (strcmp(procname, "glGetGraphicsResetStatus") == 0 ||
         strcmp(procname, "glGetGraphicsResetStatusKHR") == 0 ||
         strcmp(procname, "glGetGraphicsResetStatusEXT") == 0 ||
         strcmp(procname, "glGetGraphicsResetStatusARB") == 0)) {
        if (!g_real_reset_status) {
            g_real_reset_status = (glGetGraphicsResetStatus_fn)ptr;
        }
        return (__eglMustCastToProperFunctionPointerType)my_glGetGraphicsResetStatus;
    }
    return ptr;
}

static void log_attribs(const char *tag, const EGLint *attrib_list) {
    if (!attrib_list) {
        fprintf(stderr, "[berlin_egl_fix] %s: (null)\n", tag);
        fflush(stderr);
        return;
    }
    fprintf(stderr, "[berlin_egl_fix] %s:", tag);
    for (int i = 0; i < 256 && attrib_list[i] != EGL_NONE; i += 2) {
        fprintf(stderr, " 0x%x=0x%x", attrib_list[i], attrib_list[i + 1]);
    }
    fprintf(stderr, "\n");
    fflush(stderr);
}

EGLBoolean eglChooseConfig(EGLDisplay dpy,
                           const EGLint *attrib_list,
                           EGLConfig *configs,
                           EGLint config_size,
                           EGLint *num_config) {
    static eglChooseConfig_fn real_fn = NULL;
    if (!real_fn) {
        real_fn = (eglChooseConfig_fn)dlsym(RTLD_NEXT, "eglChooseConfig");
    }
    if (!real_fn) {
        if (num_config) *num_config = 0;
        return EGL_FALSE;
    }

    EGLBoolean ret = real_fn(dpy, attrib_list, configs, config_size, num_config);
    if (ret != EGL_FALSE && num_config && *num_config > 0) {
        return ret;
    }
    if (!attrib_list) {
        return ret;
    }

    EGLint pairs[128 * 2 + 1];
    int count = 0;
    while (count < 128 && attrib_list[count * 2] != EGL_NONE) {
        pairs[count * 2] = attrib_list[count * 2];
        pairs[count * 2 + 1] = attrib_list[count * 2 + 1];
        count++;
    }
    pairs[count * 2] = EGL_NONE;

    EGLint pass1[128 * 2 + 1];
    int changed1 = 0;
    for (int i = 0; i < count; i++) {
        EGLint k = pairs[i * 2];
        EGLint v = pairs[i * 2 + 1];
        if ((k == EGL_RENDERABLE_TYPE || k == EGL_CONFORMANT) && (v & EGL_OPENGL_BIT)) {
            v = (v & ~EGL_OPENGL_BIT) | EGL_OPENGL_ES2_BIT;
            changed1 = 1;
        }
        pass1[i * 2] = k;
        pass1[i * 2 + 1] = v;
    }
    pass1[count * 2] = EGL_NONE;

    if (changed1) {
        ret = real_fn(dpy, pass1, configs, config_size, num_config);
        if (ret != EGL_FALSE && num_config && *num_config > 0) {
            return ret;
        }
    }

    EGLint pass2[128 * 2 + 1];
    int n2 = 0;
    int has_rend = 0;
    for (int i = 0; i < count; i++) {
        EGLint k = pairs[i * 2];
        EGLint v = pairs[i * 2 + 1];
        if (k == EGL_CONFORMANT ||
            k == EGL_BIND_TO_TEXTURE_RGB ||
            k == EGL_BIND_TO_TEXTURE_RGBA ||
            k == EGL_COLOR_BUFFER_TYPE) {
            continue;
        }
        if (k == EGL_RENDERABLE_TYPE) {
            v = EGL_OPENGL_ES2_BIT;
            has_rend = 1;
        }
        pass2[n2 * 2] = k;
        pass2[n2 * 2 + 1] = v;
        n2++;
    }
    if (!has_rend && n2 < 128) {
        pass2[n2 * 2] = EGL_RENDERABLE_TYPE;
        pass2[n2 * 2 + 1] = EGL_OPENGL_ES2_BIT;
        n2++;
    }
    pass2[n2 * 2] = EGL_NONE;

    ret = real_fn(dpy, pass2, configs, config_size, num_config);
    if (ret != EGL_FALSE && num_config && *num_config > 0) {
        return ret;
    }

    log_attribs("eglChooseConfig 0 configs", attrib_list);
    return ret;
}

EGLBoolean eglBindAPI(EGLenum api) {
    static eglBindAPI_fn real_fn = NULL;
    if (!real_fn) {
        real_fn = (eglBindAPI_fn)dlsym(RTLD_NEXT, "eglBindAPI");
    }
    if (!real_fn) {
        return EGL_FALSE;
    }

    EGLBoolean ret = real_fn(api);
    if (ret == EGL_FALSE && api == EGL_OPENGL_API) {
        return real_fn(EGL_OPENGL_ES_API);
    }
    return ret;
}

EGLContext eglCreateContext(EGLDisplay dpy,
                            EGLConfig config,
                            EGLContext share_context,
                            const EGLint *attrib_list) {
    static eglCreateContext_fn real_fn = NULL;
    static eglBindAPI_fn real_bind = NULL;
    if (!real_fn) {
        real_fn = (eglCreateContext_fn)dlsym(RTLD_NEXT, "eglCreateContext");
    }
    if (!real_bind) {
        real_bind = (eglBindAPI_fn)dlsym(RTLD_NEXT, "eglBindAPI");
    }
    if (!real_fn) {
        return NULL;
    }

    EGLContext ctx = real_fn(dpy, config, share_context, attrib_list);
    if (ctx != NULL) {
        if (trace_enabled()) {
            fprintf(stderr, "[berlin_egl_fix] eglCreateContext(cfg=%p, share=%p) -> ctx=%p (direct)\n",
                    config, share_context, ctx);
            fflush(stderr);
        }
        return ctx;
    }

    EGLint orig_err = real_egl_get_error();

    EGLint filtered[64 * 2 + 1];
    int n = 0;
    int major_idx = -1;
    int minor_idx = -1;
    if (attrib_list) {
        for (int i = 0; i < 64 && attrib_list[i * 2] != EGL_NONE; i++) {
            EGLint k = attrib_list[i * 2];
            EGLint v = attrib_list[i * 2 + 1];
            if (k == EGL_CONTEXT_OPENGL_PROFILE_MASK ||
                k == EGL_CONTEXT_OPENGL_FORWARD_COMPATIBLE ||
                k == EGL_CONTEXT_FLAGS_KHR ||
                k == EGL_CONTEXT_OPENGL_DEBUG) {
                continue;
            }
            if (k == EGL_CONTEXT_MAJOR_VERSION) {
                if (v > 3) v = 3;
                major_idx = n;
            } else if (k == EGL_CONTEXT_MINOR_VERSION) {
                minor_idx = n;
            }
            filtered[n * 2] = k;
            filtered[n * 2 + 1] = v;
            n++;
        }
    }
    if (major_idx >= 0 && minor_idx >= 0) {
        if (filtered[major_idx * 2 + 1] == 3 && filtered[minor_idx * 2 + 1] > 2) {
            filtered[minor_idx * 2 + 1] = 2;
        }
    }
    filtered[n * 2] = EGL_NONE;

    if (real_bind) real_bind(EGL_OPENGL_ES_API);
    ctx = real_fn(dpy, config, share_context, filtered);
    if (ctx != NULL) {
        if (trace_enabled()) {
            fprintf(stderr, "[berlin_egl_fix] eglCreateContext(cfg=%p, share=%p) -> ctx=%p (filtered, orig_err=0x%x)\n",
                    config, share_context, ctx, orig_err);
            log_attribs("  orig", attrib_list);
        }
        return ctx;
    }

    static const EGLint gles32[] = {
        EGL_CONTEXT_MAJOR_VERSION, 3,
        EGL_CONTEXT_MINOR_VERSION, 2,
        EGL_NONE
    };
    ctx = real_fn(dpy, config, share_context, gles32);
    if (ctx != NULL) {
        if (trace_enabled()) {
            fprintf(stderr, "[berlin_egl_fix] eglCreateContext(cfg=%p, share=%p) -> ctx=%p (gles32, orig_err=0x%x)\n",
                    config, share_context, ctx, orig_err);
            log_attribs("  orig", attrib_list);
        }
        return ctx;
    }

    static const EGLint gles20[] = {
        EGL_CONTEXT_MAJOR_VERSION, 2,
        EGL_NONE
    };
    ctx = real_fn(dpy, config, share_context, gles20);
    if (ctx != NULL) {
        if (trace_enabled()) {
            fprintf(stderr, "[berlin_egl_fix] eglCreateContext(cfg=%p, share=%p) -> ctx=%p (gles20, orig_err=0x%x)\n",
                    config, share_context, ctx, orig_err);
            log_attribs("  orig", attrib_list);
        }
        return ctx;
    }

    fprintf(stderr, "[berlin_egl_fix] eglCreateContext FAILED err=0x%x config=%p share=%p\n",
            orig_err, config, share_context);
    log_attribs("eglCreateContext orig attribs", attrib_list);
    return NULL;
}

EGLBoolean eglDestroyContext(EGLDisplay dpy, EGLContext ctx) {
    static eglDestroyContext_fn real_fn = NULL;
    if (!real_fn) {
        real_fn = (eglDestroyContext_fn)dlsym(RTLD_NEXT, "eglDestroyContext");
    }
    if (!real_fn) {
        return EGL_FALSE;
    }
    EGLBoolean ret = real_fn(dpy, ctx);
    if (trace_enabled()) {
        fprintf(stderr, "[berlin_egl_fix] eglDestroyContext(ctx=%p) -> %u\n", ctx, ret);
        fflush(stderr);
    }
    return ret;
}

EGLSurface eglCreateWindowSurface(EGLDisplay dpy,
                                  EGLConfig config,
                                  EGLNativeWindowType win,
                                  const EGLint *attrib_list) {
    static eglCreateWindowSurface_fn real_fn = NULL;
    if (!real_fn) {
        real_fn = (eglCreateWindowSurface_fn)dlsym(RTLD_NEXT, "eglCreateWindowSurface");
    }
    if (!real_fn) {
        return NULL;
    }
    EGLSurface surf = real_fn(dpy, config, win, attrib_list);
    if (surf == NULL) {
        EGLint err = real_egl_get_error();
        fprintf(stderr, "[berlin_egl_fix] eglCreateWindowSurface(cfg=%p, win=%p) -> NULL err=0x%x\n",
                config, (void *)win, err);
        fflush(stderr);
    } else if (trace_enabled()) {
        fprintf(stderr, "[berlin_egl_fix] eglCreateWindowSurface(cfg=%p, win=%p) -> surf=%p\n",
                config, (void *)win, surf);
        fflush(stderr);
    }
    return surf;
}

EGLBoolean eglDestroySurface(EGLDisplay dpy, EGLSurface surf) {
    static eglDestroySurface_fn real_fn = NULL;
    if (!real_fn) {
        real_fn = (eglDestroySurface_fn)dlsym(RTLD_NEXT, "eglDestroySurface");
    }
    if (!real_fn) {
        return EGL_FALSE;
    }
    EGLBoolean ret = real_fn(dpy, surf);
    if (trace_enabled()) {
        fprintf(stderr, "[berlin_egl_fix] eglDestroySurface(surf=%p) -> %u\n", surf, ret);
        fflush(stderr);
    }
    return ret;
}

EGLBoolean eglMakeCurrent(EGLDisplay dpy,
                          EGLSurface draw,
                          EGLSurface read,
                          EGLContext ctx) {
    static eglMakeCurrent_fn real_fn = NULL;
    if (!real_fn) {
        real_fn = (eglMakeCurrent_fn)dlsym(RTLD_NEXT, "eglMakeCurrent");
    }
    if (!real_fn) {
        return EGL_FALSE;
    }

    EGLBoolean ret = real_fn(dpy, draw, read, ctx);
    if (ret == EGL_FALSE) {
        EGLint err = real_egl_get_error();
        fprintf(stderr, "[berlin_egl_fix] eglMakeCurrent(draw=%p, read=%p, ctx=%p) -> 0 err=0x%x\n",
                draw, read, ctx, err);
        fflush(stderr);
    } else if (trace_enabled()) {
        fprintf(stderr, "[berlin_egl_fix] eglMakeCurrent(draw=%p, read=%p, ctx=%p) -> 1\n",
                draw, read, ctx);
        fflush(stderr);
    }
    return ret;
}

EGLBoolean eglSwapBuffers(EGLDisplay dpy, EGLSurface surface) {
    static eglSwapBuffers_fn real_fn = NULL;
    if (!real_fn) {
        real_fn = (eglSwapBuffers_fn)dlsym(RTLD_NEXT, "eglSwapBuffers");
    }
    if (!real_fn) {
        return EGL_FALSE;
    }

    EGLBoolean ret = real_fn(dpy, surface);
    if (ret == EGL_FALSE) {
        EGLint err = real_egl_get_error();
        fprintf(stderr, "[berlin_egl_fix] eglSwapBuffers(surf=%p) -> 0 err=0x%x\n",
                surface, err);
        fflush(stderr);
    } else if (trace_enabled()) {
        fprintf(stderr, "[berlin_egl_fix] eglSwapBuffers(surf=%p) -> 1\n",
                surface);
        fflush(stderr);
    }
    return ret;
}
