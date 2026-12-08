#!/bin/bash

# The dedicated display contains only the manual browser. Ask its window
# manager to close the windows so Chromium can flush pending profile writes.
close_manual_browser() {
  local pid=$1
  kill -0 "$pid" 2>/dev/null || return 0
  /usr/bin/python3 -I - <<'CAGE_CLOSE_WINDOWS' || return 1
from Xlib import X, Xatom, display, protocol

connection = display.Display()
root = connection.screen().root
windows = root.get_full_property(connection.intern_atom('_NET_CLIENT_LIST'), Xatom.WINDOW)
close_window = connection.intern_atom('_NET_CLOSE_WINDOW')
if windows is not None:
    for window in windows.value:
        request = protocol.event.ClientMessage(
            window=int(window), client_type=close_window,
            data=(32, [X.CurrentTime, 2, 0, 0, 0]))
        root.send_event(request, event_mask=X.SubstructureNotifyMask | X.SubstructureRedirectMask)
connection.sync()
connection.close()
CAGE_CLOSE_WINDOWS
  for _ in $(seq 1 80); do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep .1
  done
  return 1
}
