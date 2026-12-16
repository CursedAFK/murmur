# murmur

Local dictation for KDE Plasma on Wayland. Press **Ctrl+Alt+Space**, speak,
press it again — the text is pasted into whatever window has focus.

## How it works

- **record** — `ffmpeg` captures the default PipeWire source to a 16 kHz mono wav.
- **transcribe** — `whisper-cli` from whisper.cpp, built with Vulkan, running
  `ggml-large-v3-turbo-q5_0`. The initial prompt carries project vocabulary so
  names like *Pius*, *Utibe*, *screening* come out spelled right.
- **paste** — `wl-copy` puts the text on the clipboard, then `ydotool` sends
  Ctrl+V through `/dev/uinput`. Terminal windows (herdr, konsole, ghostty, …)
  get Ctrl+Shift+V instead.
- **watch** — a resident daemon that does two things:
  - loads `kwin-active.js` as a KWin script and listens for the focused window's
    `resourceClass` (via a D-Bus probe, captured with `dbus-monitor`);
  - registers the `murmur` component with KWin's `org.kde.kglobalaccel` and
    listens for `globalShortcutPressed` on `/component/murmur`.

Started at login by `~/.config/autostart/murmur-watch.desktop`.

## Layout

```
murmur.py        CLI + daemon (python3, stdlib only)
kwin-active.js   KWin script: reports the active window class
third_party/     whisper.cpp + SPIRV-Headers (not committed)
build/           whisper.cpp Vulkan build (not committed)
models/          ggml-large-v3-turbo-q5_0.bin (not committed)
```

Config: `~/.config/murmur/config.toml`. Runtime state: `$XDG_RUNTIME_DIR/murmur/`.
Transcript history: `~/.local/state/murmur/history.jsonl`.

## Commands

```
murmur.py toggle      press-again-to-stop dictation (what the shortcut calls)
murmur.py start|stop  record / transcribe-and-paste explicitly
murmur.py cancel      drop the current recording
murmur.py watch       the resident daemon (autostart)
murmur.py status      recording / watch / active window class
murmur.py transcribe FILE   transcribe a wav and print it
murmur.py paste TEXT   clipboard + paste chord into the focused window
```

Change the shortcut in System Settings → Shortcuts → Murmur → Toggle dictation
(it is stored in `~/.config/kglobalshortcutsrc` under `[murmur]`).

## Build notes

whisper.cpp is built with `-DGGML_VULKAN=ON`; on Arch the Vulkan build needs
`cmake` and `vulkan-headers` (the distro `whisper-cpp` package is CPU-only).
SPIRV-Headers was installed into `~/.local/share/cmake/SPIRV-Headers` so the
Vulkan build could configure without root.

`ydotool` must be running: `systemctl --user enable --now ydotool.service`.

## Tested

- `whisper-cli` on the 4060: **0.78 s** for 11 s of audio (encode 185 ms).
- Hotkey chord → record → transcribe → paste: verified end to end into a
  zenity entry window.
- Terminal detection: `herdr-app` uses Ctrl+Shift+V for `terminal.paste`
  (Ctrl+V is `terminal.paste_image` there).
