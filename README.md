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

## Vocabulary

Whisper's initial prompt is built fresh on every take from:

- `~/.config/murmur/vocabulary.txt` — one word or phrase per line (names,
  project nouns, branch words), joined with `, `
- plus `prompt_tail` in the config (a conditioning phrase tried on real audio:
  "The screening table on feat/entities before staging.")

```
murmur.py vocab                    # list
murmur.py vocab add Utibe KYC      # append (deduped, case-insensitive)
murmur.py vocab remove KYC         # drop
```

Keep the list short — whisper only reads about half its text context (224
tokens) as prompt; a bloated list dilutes the names. `substitutions` in the
config is still the last resort for words whisper refuses to get right.

## Accuracy levers

- `model` — `ggml-large-v3.bin` (full 3.1 GB f16) is the default: ~3.2 s for
  a 10 s take vs ~1.7 s for `ggml-large-v3-turbo.bin`, and it heard names,
  "murmur", "modal", "repo", "Q5" and "CursedAFK" better across the kept
  wavs. Turbo stays on disk for speed when the GPU is busy.
- `beam_size` — 0 = whisper-cli default (5). 8 fixed a "now / not" flip on
  large-v3 in testing; costs nothing noticeable.
- `prompt` — whisper's initial prompt is conditioning, not instruction: names
  and spellings you put there come out right more often. Put them in a short
  *usage sentence* in `prompt_tail`, not just the comma list — a bare
  "murmur" in the vocabulary line got ignored ("the moments we created"),
  "the murmur tool pastes dictated text" came out right on the same take.
  Keep the whole prompt under ~200 tokens.
- `use_vad` + `vad_model` — Silero VAD in whisper.cpp trims silence.
- `silence_dbfs` — peak level below which a take is dropped outright.
- `substitutions` — `[["wrong", "Right"], ...]`, case-insensitive word swaps.

## OSD placement

murmur uses Plasma's shared OSD service (`org.kde.osdService.showText`), so the
indicator sits wherever Plasma puts OSD popups — centered on screen by default.
No window rule ships with murmur.

If you ever want OSDs out of the way, a KWin window rule in
`~/.config/kwinrulesrc` matching window type `65536` (OnScreenDisplay) will
move them — but it applies to all Plasma OSDs (volume, brightness…), not just
murmur. An earlier `[murmur-osd]` rule pinned OSDs to 20,20 and was removed
because it dragged every popup, volume included, to the top-left.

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
