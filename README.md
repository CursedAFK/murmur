# murmur

Local dictation for KDE Plasma on Wayland. **Hold** Alt+Space, speak, let go —
push-to-talk. Or tap it to start and tap again to stop. Either way the text is
pasted into whatever window has focus, and Plasma's OSD (the volume-style
popup) says what state it's in: ● Murmur — listening 3s → transcribing… →
pasted. The OSD is re-shown every 0.9 s while the mic is hot so it never fades
mid-take.

## How it works

- **record** — `ffmpeg` captures the default PipeWire source to a 16 kHz mono wav.
- **transcribe** — `whisper-cli` from whisper.cpp, built with Vulkan, running
  `ggml-large-v3-turbo-q5_0`. Silero VAD trims silence, a peak-level gate drops
  noise-only takes (no hallucinated "Thank you."), and the initial prompt
  carries project vocabulary so names like *Pius*, *Utibe*, *screening* come
  out spelled right. `substitutions` in the config is the last resort for
  words the prompt can't fix.
- **paste** — `wl-copy` puts the text on the clipboard, then `ydotool` sends
  Ctrl+V through `/dev/uinput`. Terminal windows (herdr, konsole, ghostty, …)
  get Ctrl+Shift+V instead.
- **watch** — a resident daemon that does two things:
  - loads `kwin-active.js` as a KWin script and listens for the focused window's
    `resourceClass` (via a D-Bus probe, captured with `dbus-monitor`);
  - registers the `murmur` component with KWin's `org.kde.kglobalaccel` and
    listens for `globalShortcutPressed` / `globalShortcutReleased` on
    `/component/murmur`, doing hold-to-talk or tap-toggle depending on how
    long the chord was held (`hold_threshold_ms`, 350 ms);
  - keeps the Plasma OSD refreshed while recording.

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

Alt+Space used to be KRunner's. KRunner was moved to Ctrl+Alt+Space (the old
murmur chord) via `org.kde.kglobalaccel` setShortcut; move it back in System
Settings → Shortcuts → KRunner if you miss it.

## Engines

`engine = "whisper"` (default) or `"parakeet"`.

- whisper — whisper.cpp, prompt-conditioned, VAD, the vocabulary prompt does real
  work here: the decoder is conditioned on that text, so names come out spelled
  as written in it.
- parakeet — NVIDIA Parakeet TDT 0.6B v3 via whisper.cpp's own `parakeet-cli`
  (25 languages, model `models/ggml-parakeet-tdt-0.6b-v3-q8_0.bin`). Around 2x
  faster per dictation and much faster compute (encode 71 ms vs 159 ms on
  11 s), no prompt conditioning and no VAD.
- `murmur.py compare FILE` runs both engines on the same wav and prints timing
  + text. `keep_audio = true` keeps every dictation wav in
  `~/.local/state/murmur/audio/` so two engines can be compared on real speech.

## Accuracy levers

- `model` — `ggml-large-v3-turbo-q5_0` is the fast one. The f16 build
  (`ggml-large-v3-turbo.bin`) is the same model with no quantization loss.
- `prompt` — whisper's initial prompt is conditioning, not instruction: names
  and spellings you put there come out right more often. Keep it under
  ~200 tokens.
- `use_vad` + `vad_model` — Silero VAD in whisper.cpp trims silence.
- `silence_dbfs` — peak level below which a take is dropped outright.
- `substitutions` — `[["wrong", "Right"], ...]`, case-insensitive word swaps.

## OSD placement

Plasma puts on-screen-display popups dead center by default (KDE bug 501654),
which is exactly where you are looking while you dictate. A window rule in
`~/.config/kwinrulesrc` (`[murmur-osd]`, window types `65536` =
OnScreenDisplay) forces OSD windows to the top-left at 20,20. It applies to
all Plasma OSDs (volume, brightness…). Delete the rule to revert.

Verified from KWin's own window list: the OSD window during a take reports
`plasmashell @20,20 278x40` instead of centered.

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
