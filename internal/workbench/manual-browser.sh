#!/bin/bash
set -euo pipefail
umask 077

runtime=${RUNTIME_DIRECTORY:?}
profile="$HOME/.local/share/claude-cage/manual-browser"
mkdir -p "$profile"
chmod 0700 "$profile"
export DISPLAY=:80 XAUTHORITY="$runtime/Xauthority" XDG_RUNTIME_DIR="$runtime"
touch "$XAUTHORITY"
xauth -f "$XAUTHORITY" add "$DISPLAY" . "$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
od -An -N4 -tx1 /dev/urandom | tr -d ' \n' > "$runtime/password"
{ cat "$runtime/password"; printf '\n'; } | tigervncpasswd -f > "$runtime/vnc-password"

browser_pid=
display_pid=
cleanup() {
  if [ -n "$browser_pid" ]; then
    if ! close_manual_browser "$browser_pid"; then
      kill "$browser_pid" 2>/dev/null || true
    fi
    wait "$browser_pid" 2>/dev/null || true
  fi
  if [ -n "$display_pid" ]; then
    kill "$display_pid" 2>/dev/null || true
    wait "$display_pid" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 0' TERM INT

Xtigervnc "$DISPLAY" -geometry 1440x900 -depth 24 -nolisten tcp \
  -rfbport -1 -rfbunixpath "$runtime/vnc.sock" -rfbunixmode 0600 \
  -auth "$XAUTHORITY" -SecurityTypes VncAuth -PasswordFile "$runtime/vnc-password" \
  -AlwaysShared -SendPrimary=0 -SetPrimary=0 &
display_pid=$!
for _ in $(seq 1 100); do
  if [ -S "$runtime/vnc.sock" ] && xdpyinfo >/dev/null 2>&1; then break; fi
  kill -0 "$display_pid"
  sleep .1
done
test -S "$runtime/vnc.sock"
xdpyinfo >/dev/null
openbox --sm-disable &
vncconfig -nowin &

chromium --ozone-platform=x11 --no-first-run --start-maximized \
  --restore-last-session --user-data-dir="$profile" &
browser_pid=$!
for _ in $(seq 1 100); do
  kill -0 "$browser_pid"
  if xprop -root _NET_CLIENT_LIST 2>/dev/null | grep -q '0x[1-9a-f]'; then
    systemd-notify --ready
    wait "$browser_pid"
    exit 0
  fi
  sleep .1
done
exit 1
