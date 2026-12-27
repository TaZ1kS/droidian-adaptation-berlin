# Use the faster new GL renderer on host GTK 4.18+ (Adreno 642L via libhybris).
# Overrides /etc/profile.d/zz-gnome-vars.sh (GSK_RENDERER=gl) without editing
# package-owned droidian-quirks-gnome files.
export GSK_RENDERER=ngl
