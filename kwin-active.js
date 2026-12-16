// murmur — a KWin script that reports the focused window's class on activation.
// murmur.py's "watch" daemon loads this and listens for the D-Bus call.

function murmurReport() {
    var w = workspace.activeWindow;
    var c = "";
    if (w) {
        c = String(w.resourceClass || w.resourceName || "");
    }
    callDBus("org.murmur.Probe", "/active", "org.murmur.Active", "Set", c);
}

try {
    workspace.windowActivated.connect(murmurReport);
} catch (e) {
    workspace.clientActivated.connect(murmurReport);
}

murmurReport();
