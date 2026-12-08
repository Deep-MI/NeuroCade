"""Linux status icon for NeuroCade launches from a terminal.

This replaces the Electron icon (client/electron/tray.mjs) on Linux with a
small process that speaks the StatusNotifierItem and DBusMenu protocols
directly over the D-Bus session bus. It needs no GTK, no AppIndicator library
and no Electron download: only the pure-Python ``jeepney`` package that is
installed into the bridge environment. scripts/lib/tray.sh decides which
implementation to start and owns its PID file.
"""
