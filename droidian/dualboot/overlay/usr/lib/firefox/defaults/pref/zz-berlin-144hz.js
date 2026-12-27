// Berlin 144Hz display optimization (overrides legacy Mali hybris-gpu.js).
// On phoc + libhybris, Firefox Wayland frame-callback vsync falls back to
// emulated 60Hz callbacks (~17ms). Disable it and pace SoftwareVsyncSource at
// the configured display rate (updated by /usr/local/bin/rate-set).
pref("layers.acceleration.disabled", false);
pref("gfx.webrender.all", true);
pref("widget.wayland.vsync.enabled", false);
pref("layout.frame_rate", 144);
