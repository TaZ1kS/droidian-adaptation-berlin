#!/bin/sh
set -eu

# Relaunch autostart GTK4 session apps inside user@32011.service (app.slice)
# so polkitd resolves them to the active local session and Phosh's Polkit agent.
# Never launch session apps directly from a root console with sessionid=4294967295.

TARGET_USER="${TARGET_USER:-droidian}"
TARGET_UID="$(id -u "$TARGET_USER")"
USER_ENV="XDG_RUNTIME_DIR=/run/user/$TARGET_UID DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$TARGET_UID/bus"

run_user() {
    su -s /bin/sh "$TARGET_USER" -c "$USER_ENV $*"
}

for proc in gnome-software gnome-clocks chatty gnome-calls; do
    pkill -x "$proc" 2>/dev/null || true
done
sleep 1

run_user "systemd-run --user --collect --unit=berlin-relaunch-gs /usr/bin/gnome-software --gapplication-service"
run_user "systemd-run --user --collect --unit=berlin-relaunch-clocks /usr/bin/gnome-clocks --hidden"
run_user "systemd-run --user --collect --unit=berlin-relaunch-chatty /usr/bin/chatty --gapplication-service"
run_user "systemd-run --user --collect --unit=berlin-relaunch-calls /usr/bin/gnome-calls --daemon"
