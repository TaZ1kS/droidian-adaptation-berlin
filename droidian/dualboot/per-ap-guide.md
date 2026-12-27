# Motorola Edge 20 (`berlin`, SM7325) - Per-App Fixes

App-specific workarounds and root-cause notes for Droidian (`berlin`). System-level fixes live in `guide.md`.

---

## Materialgram (`io.github.kukuruzka165.materialgram`, Flatpak)

- **Symptoms:**
  1. Process stayed alive in the background (~470 MB RAM) with no window; subsequent launches sent `show` to the stuck instance and exited.
  2. `data/materialgram/log.txt` reported `Cannot find EGLConfig, returning null config`, `Could not create EGL surface (EGL error 0x3005)`, `eglSwapBuffers failed with 0x300d, surface: 0x0`, and `Rhi backingstore: failed to reinitialize after losing the device`.
  3. With a temporary `QT_WAYLAND_CLIENT_BUFFER_INTEGRATION=shm` / `Raster` override, the window opened on software rendering, with right and top gaps showing the wallpaper until toggling the OSK.
  4. After fixing `eglChooseConfig`, Qt still logged `QEGLPlatformContext: Failed to create context: 3009` and `QRhiGles2: Context is lost.` right after the first successful `eglSwapBuffers`.
- **Root cause:**
  1. `HYBRIS_EGLPLATFORM=null` leaked from `/etc/systemd/system/phosh.service.d/60-berlin-hybris.conf` into the user session and Flatpak.
  2. Materialgram's bundled static Qt 6.11 links against desktop `libOpenGL.so.0` and requests `EGL_OPENGL_BIT (0x08)` and OpenGL `4.3`. `libhybris` on Adreno 642L exposes only `ES1|ES2|ES3` (`0x45`).
  3. `glGetGraphicsResetStatus*()` on `libhybris`/Adreno returned a garbage value (e.g. `0x8450e680`) instead of `GL_NO_ERROR (0)`, causing `QRhiGles2` to flag the context as lost after the first frame.
- **Fix (global, no app-specific override needed):**
  - `droidian/dualboot/overlay/var/lib/flatpak/overrides/global`: sets `HYBRIS_EGLPLATFORM=wayland` and `EGL_PLATFORM=wayland`.
  - `droidian/dualboot/overlay/usr/local/src/berlin-flatpak/berlin_egl_gles_fix.c` compiled to `libberlin_egl_gles_fix.so` (installed to `/var/lib/flatpak/extension/org.freedesktop.Platform.GL.hybris/aarch64/1.4/lib64/` and `/usr/lib/aarch64-linux-gnu/`, preloaded via `/usr/lib/flatpak-hybris/flatpak-hybris.sh`):
    - `eglChooseConfig`: maps `EGL_OPENGL_BIT` to `EGL_OPENGL_ES2_BIT`;
    - `eglBindAPI`: falls back from `EGL_OPENGL_API` to `EGL_OPENGL_ES_API`;
    - `eglCreateContext`: strips desktop-GL attributes and clamps context version to GLES 3.2;
    - `eglGetProcAddress`: intercepts `glGetGraphicsResetStatus*` and returns `0`.
  - Removed the temporary software override at `/var/lib/flatpak/overrides/io.github.kukuruzka165.materialgram`.
- **Verification:**
  - `flatpak run io.github.kukuruzka165.materialgram` with no extra env vars runs cleanly (`EXIT=124` under `timeout 10`), logging `Renderer: [QRhi] (Window)` and `QRhi: SurfaceRhi created` on `Qualcomm Adreno (TM) 642L OpenGL ES 3.2`, with zero `EGL error`, `3009`, or `Context is lost` messages.
  - Phosh registers the window (`Got title materialgram`, `Requesting a 450x942 thumbnail for toplevel`).
- **Open note:**
  - Re-check whether the right/top wallpaper gaps still occur on hardware `QRhi`. `sm.puri.phoc scale-to-fit` is currently `false` (`auto-maximize` is `true`), and `/usr/bin/scale-to-fit` is not installed.
