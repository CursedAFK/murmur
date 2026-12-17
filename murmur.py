#!/usr/bin/env python3
"""murmur — local dictation for KDE Wayland.

toggle: press hotkey, speak, press again; the text is pasted into whatever
window has focus (Ctrl+V, or Ctrl+Shift+V when the focused window is a
terminal).

Pipeline: ffmpeg records the default PipeWire source to a wav,
whisper-cli (whisper.cpp, Vulkan) transcribes it, wl-copy puts it on the
clipboard, ydotool sends the paste chord through /dev/uinput.
"""

import argparse
import array
import json
import math
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path.home()
STATE = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "murmur"
CONFIG_PATH = Path(os.environ.get("MURMUR_CONFIG", HOME / ".config/murmur/config.toml"))
HISTORY = HOME / ".local/state/murmur/history.jsonl"

DEFAULTS = {
    "model": str(HERE / "models" / "ggml-large-v3-turbo.bin"),
    "whisper_cli": str(HERE / "build" / "whisper" / "bin" / "whisper-cli"),
    "vocabulary_file": str(HOME / ".config" / "murmur" / "vocabulary.txt"),
    "prompt_tail": "",
    "keep_audio": False,
    "audio_dir": str(HOME / ".local" / "state" / "murmur" / "audio"),
    "language": "en",
    "threads": 4,
    "beam_size": 0,          # 0 = whisper-cli default (5); 8 won one negation flip in testing
    "paste_key": "ctrl+v",
    "terminal_paste_key": "ctrl+shift+v",
    "terminal_classes": [
        "ghostty",
        "com.mitchellh.ghostty",
        "org.kde.konsole",
        "konsole",
        "Alacritty",
        "kitty",
        "org.wezfurlong.wezterm",
        "foot",
        "org.gnome.Terminal",
    ],
    "source": "default",
    "clipboard_settle_ms": 120,
    "use_vad": True,
    "vad_model": str(HERE / "models" / "ggml-silero-v6.2.0.bin"),
    "hold_threshold_ms": 350,
    "silence_dbfs": -32,
    "substitutions": [],
}

# Linux input key codes (used by ydotool key).
KEYCODES = {
    "ctrl": 29,
    "shift": 42,
    "alt": 56,
    "super": 125,
    "a": 30,
    "b": 48,
    "c": 46,
    "d": 32,
    "e": 18,
    "f": 33,
    "g": 34,
    "h": 35,
    "i": 23,
    "j": 36,
    "k": 37,
    "l": 38,
    "m": 50,
    "n": 49,
    "o": 24,
    "p": 25,
    "q": 16,
    "r": 19,
    "s": 31,
    "t": 20,
    "u": 22,
    "v": 47,
    "w": 17,
    "x": 45,
    "y": 21,
    "z": 44,
}


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "rb") as f:
            cfg.update(tomllib.load(f))
    return cfg


def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state != "Z"      # a zombie child is already done
    except (OSError, IndexError):
        return False


def kwin_call(*args):
    r = subprocess.run(
        ["busctl", "--user", "call", "org.kde.KWin", "/Scripting",
         "org.kde.kwin.Scripting", *args],
        capture_output=True, text=True,
    )
    return (r.stdout or r.stderr).strip()


def active_class():
    try:
        return (STATE / "active-class").read_text().strip()
    except FileNotFoundError:
        return ""


def write_active_class(cls):
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATE / "active-class.tmp"
    tmp.write_text(cls)
    os.replace(tmp, STATE / "active-class")


NOTIFY_ID = 4201  # always replaced, never stacked


def notify(body, summary="Murmur", icon="audio-input-microphone", timeout_ms=0):
    """One indicator, reused for every dictation: 0 ms means it stays until replaced."""
    try:
        subprocess.run(
            ["notify-send", "-a", "murmur", "-i", icon, "-r", str(NOTIFY_ID),
             "-t", str(timeout_ms), summary, body],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


def indicator(text, icon="audio-input-microphone", fallback_timeout_ms=0):
    """Plasma OSD (the volume-style popup) first, notification if there is no OSD."""
    try:
        r = subprocess.run(
            ["qdbus6", "org.kde.plasmashell", "/org/kde/osdService",
             "org.kde.osdService.showText", icon, text],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
        if r.returncode == 0:
            return
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    notify(text, icon=icon, timeout_ms=fallback_timeout_ms)


# ---------------------------------------------------------------- watch ----

def ensure_kwin_script():
    # Reload every watch start: the script's own cold-start report() gives us
    # the current active window without waiting for the next focus change.
    kwin_call("unloadScript", "s", "murmur-active")
    kwin_call("loadScript", "ss", str(HERE / "kwin-active.js"), "murmur-active")
    kwin_call("start")


KG_ACTION = ["murmur", "toggle", "Murmur", "Toggle dictation"]
HOTKEY_QT = 201326624  # Ctrl+Alt+Space, Qt key sequence


def kga_call(method, signature, *args):
    """Talk to KWin's org.kde.kglobalaccel service through busctl."""
    r = subprocess.run(
        ["busctl", "--user", "call", "org.kde.kglobalaccel", "/kglobalaccel",
         "org.kde.KGlobalAccel", method, signature, *[str(a) for a in args]],
        capture_output=True, text=True,
    )
    return (r.stdout or r.stderr).strip()


def ensure_hotkey():
    """Register the murmur component and make its shortcut active."""
    kga_call("doRegister", "as", 4, *KG_ACTION)
    # SetPresent | Autoloading (2): first run assigns our key, later runs
    # keep whatever kglobalshortcutsrc says (e.g. a change from System Settings).
    kga_call("setShortcut", "asaiu", 4, *KG_ACTION, 1, HOTKEY_QT, 2)


def cmd_watch():
    """Stay resident: KWin active-window class + global shortcut presses."""
    STATE.mkdir(parents=True, exist_ok=True)
    pidfile = STATE / "watch.pid"
    if pidfile.exists():
        try:
            old = int(pidfile.read_text().strip())
            if old != os.getpid() and pid_alive(old):
                return 0
        except ValueError:
            pass
    pidfile.write_text(str(os.getpid()))

    active_mon = subprocess.Popen(
        ["dbus-monitor", "--session",
         "eavesdrop=true,type='method_call',interface='org.murmur.Active'"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    hotkey_mon = subprocess.Popen(
        ["dbus-monitor", "--session",
         "type='signal',interface='org.kde.kglobalaccel.Component',path='/component/murmur'"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    ensure_kwin_script()
    try:
        ensure_hotkey()
    except FileNotFoundError:
        pass  # no busctl: still watch the window class

    sel = selectors.DefaultSelector()
    sel.register(active_mon.stdout, selectors.EVENT_READ, "active")
    sel.register(hotkey_mon.stdout, selectors.EVENT_READ, "hotkey")
    bufs = {"active": "", "hotkey": ""}
    want_class = False

    hold_s = load_config().get("hold_threshold_ms", 350) / 1000.0
    hot = {"press_t": 0.0, "stop_on_release": False}

    def on_press():
        if recording_active():
            hot["stop_on_release"] = True
        else:
            hot["press_t"] = time.monotonic()
            hot["stop_on_release"] = False
            start_recording()

    def on_release():
        if hot["stop_on_release"]:
            hot["stop_on_release"] = False
            threading.Thread(target=finish_dictation, daemon=True).start()
        elif recording_active() and time.monotonic() - hot["press_t"] >= hold_s:
            # held past the threshold: push-to-talk, release ends it
            threading.Thread(target=finish_dictation, daemon=True).start()
        # a short tap leaves the recording running (toggle on)

    def handle(src, line):
        nonlocal want_class
        if src == "active":
            if "member=Set" in line:
                want_class = True
            elif want_class and 'string "' in line:
                cls = line.split('string "', 1)[1].rsplit('"', 1)[0]
                write_active_class(cls)
                want_class = False
            elif not line.strip():
                want_class = False
        elif "member=globalShortcutPressed" in line:
            on_press()
        elif "member=globalShortcutReleased" in line:
            on_release()

    next_osd = 0.0
    while True:
        for key, _ in sel.select(timeout=0.25):
            chunk = os.read(key.fileobj.fileno(), 4096)
            if not chunk:
                sel.unregister(key.fileobj)
                continue
            bufs[key.data] += chunk.decode("utf-8", "replace")
            while "\n" in bufs[key.data]:
                line, bufs[key.data] = bufs[key.data].split("\n", 1)
                handle(key.data, line)
        # plasma's OSD fades after a second; refresh it while the mic is hot
        rec = recording_active()
        if rec and time.time() >= next_osd:
            elapsed = int(time.time() - rec.get("started", time.time()))
            indicator(f"● Murmur — listening  {elapsed}s", "audio-input-microphone")
            next_osd = time.time() + 0.9
    return 0


def ensure_watch():
    STATE.mkdir(parents=True, exist_ok=True)
    pidfile = STATE / "watch.pid"
    if pidfile.exists():
        try:
            if pid_alive(int(pidfile.read_text().strip())):
                return
        except ValueError:
            pass
    logf = open(STATE / "watch.log", "ab")
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "watch"],
        stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, start_new_session=True,
    )
    deadline = time.time() + 2.0
    while time.time() < deadline and not (STATE / "active-class").exists():
        time.sleep(0.05)


# ------------------------------------------------------------- recording ----

def rec_path():
    return STATE / "rec.json"


def recording_active():
    p = rec_path()
    if not p.exists():
        return None
    try:
        info = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if pid_alive(info.get("pid", 0)):
        return info
    p.unlink(missing_ok=True)
    return None


def start_recording():
    STATE.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    wav = STATE / f"rec-{int(time.time() * 1000)}.wav"
    logf = open(STATE / "rec.log", "ab")
    proc = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
         "-f", "pulse", "-i", cfg["source"], "-ar", "16000", "-ac", "1",
         "-c:a", "pcm_s16le", "-y", str(wav)],
        stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, start_new_session=True,
    )
    rec_path().write_text(json.dumps(
        {"pid": proc.pid, "wav": str(wav), "started": time.time()}))
    indicator("● Murmur — listening", "audio-input-microphone")


def stop_recording():
    p = rec_path()
    if not p.exists():
        return None
    try:
        info = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        p.unlink(missing_ok=True)
        return None
    p.unlink(missing_ok=True)
    pid = info.get("pid", 0)
    if pid_alive(pid):
        try:
            os.kill(pid, signal.SIGINT)
        except ProcessLookupError:
            pass
        deadline = time.time() + 3.0
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.02)
    wav = Path(info.get("wav", ""))
    if not wav.exists() or wav.stat().st_size <= 44:
        return None
    return wav


def cancel_recording():
    p = rec_path()
    if not p.exists():
        return False
    try:
        info = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        info = {}
    p.unlink(missing_ok=True)
    pid = info.get("pid", 0)
    if pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        return True
    wav = Path(info.get("wav", ""))
    if wav.name.startswith("rec-"):
        wav.unlink(missing_ok=True)
    return False


def peak_dbfs(wav):
    """Peak sample level of a 16-bit wav, in dBFS."""
    try:
        with wave.open(str(wav), "rb") as w:
            frames = w.readframes(w.getnframes())
        if not frames:
            return -91.0
        samples = array.array("h")
        samples.frombytes(frames[: len(frames) // 2 * 2])
        return 20 * math.log10(max(max(samples), -min(samples), 1) / 32768.0)
    except (OSError, wave.Error, ValueError):
        return -91.0


# ----------------------------------------------------------- transcribing ----

def vocab_file(cfg):
    return Path(cfg.get("vocabulary_file", DEFAULTS["vocabulary_file"]))


def load_vocabulary(cfg):
    p = vocab_file(cfg)
    if not p.exists():
        return []
    words = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            words.append(line)
    return words


def save_vocabulary(cfg, words):
    p = vocab_file(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(words) + ("\n" if words else ""))


def build_prompt(cfg):
    """Whisper's initial prompt: the vocabulary list, then the conditioning phrase."""
    parts = []
    vocab = load_vocabulary(cfg)
    if vocab:
        parts.append(", ".join(vocab))
    tail = (cfg.get("prompt_tail") or "").strip()
    if tail:
        parts.append(tail)
    return ". ".join(parts)


def transcribe(wav, cfg=None):
    if cfg is None:
        cfg = load_config()
    extra = []
    prompt = build_prompt(cfg)
    if prompt:
        extra += ["--prompt", prompt]
    if cfg.get("use_vad") and Path(cfg.get("vad_model", "")).exists():
        extra += ["--vad", "-vm", str(cfg["vad_model"])]
    if int(cfg.get("beam_size", 0) or 0) > 0:
        extra += ["-bs", str(cfg["beam_size"])]
    base = [cfg["whisper_cli"], "-m", str(cfg["model"]), "-f", str(wav),
            "-nt", "-np", "-l", cfg["language"]]
    r = subprocess.run(base + ["-t", str(cfg["threads"])] + extra,
                       capture_output=True, text=True)
    if r.returncode != 0:
        # A game or Blender can be sitting on the VRAM: fall back to the CPU.
        r = subprocess.run(base + ["-ng", "-t", str(os.cpu_count() or 4)] + extra,
                           capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[-600:] or f"whisper-cli exited {r.returncode}")
    lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    text = " ".join(lines)
    text = re.sub(r"\[[^\]]*\]", " ", text)      # [_BLANK_AUDIO], [SILENCE], ...
    text = re.sub(r"\s+", " ", text).strip()
    for src, dst in cfg.get("substitutions", []):
        text = re.sub(r"(?i)\b" + re.escape(src) + r"\b", dst, text)
    return text


# ---------------------------------------------------------------- pasting ----

def chord_keys(chord):
    parts = [p for p in chord.lower().replace(" ", "").split("+") if p]
    codes = []
    for p in parts:
        if p not in KEYCODES:
            raise SystemExit(f"murmur: unknown key '{p}' in chord '{chord}'")
        codes.append(KEYCODES[p])
    events = [f"{c}:1" for c in codes] + [f"{c}:0" for c in reversed(codes)]
    return events


def send_chord(chord):
    r = subprocess.run(["ydotool", "key", *chord_keys(chord)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"ydotool exited {r.returncode}")


def paste(text):
    cfg = load_config()
    subprocess.run(["wl-copy"], input=text.encode(), check=True)
    time.sleep(cfg["clipboard_settle_ms"] / 1000)
    cls = active_class()
    terminal = cls in set(cfg["terminal_classes"])
    chord = cfg["terminal_paste_key"] if terminal else cfg["paste_key"]
    send_chord(chord)
    return cls, terminal, chord


def log_history(text, cls, pasted):
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    with open(HISTORY, "a") as f:
        f.write(json.dumps({
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "text": text, "class": cls, "pasted": pasted,
        }) + "\n")


# --------------------------------------------------------------- commands ----

def cmd_start():
    if recording_active():
        print("already recording")
        return 0
    ensure_watch()
    start_recording()
    print("● recording")
    return 0


def finish_dictation():
    cfg = load_config()
    wav = stop_recording()
    if not wav:
        indicator("Murmur — nothing recorded", "dialog-warning", 2000)
        print("murmur: nothing recorded", file=sys.stderr)
        return 1
    try:
        level = peak_dbfs(wav)
        if level < cfg.get("silence_dbfs", -32):
            indicator("Murmur — silence, nothing pasted", "dialog-information", 2000)
            print(f"murmur: silence ({level:.1f} dBFS), nothing pasted", file=sys.stderr)
            return 0
        indicator("Murmur — transcribing…", "view-refresh")
        text = transcribe(wav, cfg)
    finally:
        if cfg.get("keep_audio"):
            adir = Path(cfg["audio_dir"])
            adir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(wav), str(adir / (time.strftime("%Y%m%d-%H%M%S") + "-" + wav.name)))
        else:
            wav.unlink(missing_ok=True)
    if not text:
        indicator("Murmur — silence, nothing pasted", "dialog-information", 2000)
        print("murmur: silence, nothing pasted", file=sys.stderr)
        return 0
    cls, terminal, chord = paste(text)
    log_history(text, cls, pasted=True)
    indicator("Murmur — pasted", "dialog-ok-apply", 1200)
    print(f"{text}  [-> {cls or '?'} via {chord}]")
    return 0


def cmd_stop():
    return finish_dictation()


def cmd_toggle():
    return cmd_stop() if recording_active() else cmd_start()


def cmd_cancel():
    if cancel_recording():
        print("cancelled")
        return 0
    print("nothing recording")
    return 1


def cmd_vocab(action, words):
    cfg = load_config()
    vocab = load_vocabulary(cfg)
    if action == "list":
        for w in vocab:
            print(w)
        return 0
    if action == "add":
        if not words:
            print("usage: murmur.py vocab add WORD [WORD ...]", file=sys.stderr)
            return 1
        have = {w.lower() for w in vocab}
        for w in words:
            w = w.strip()
            if w and w.lower() not in have:
                vocab.append(w)
                have.add(w.lower())
        save_vocabulary(cfg, vocab)
        print("; ".join(vocab))
        return 0
    if action == "remove":
        drop = {w.lower() for w in words}
        vocab = [w for w in vocab if w.lower() not in drop]
        save_vocabulary(cfg, vocab)
        print("; ".join(vocab))
        return 0
    return 1


def cmd_status():
    rec = recording_active()
    pidfile = STATE / "watch.pid"
    watch_pid = int(pidfile.read_text().strip()) if pidfile.exists() else 0
    print(f"recording: {'yes pid=' + str(rec['pid']) if rec else 'no'}")
    print(f"watch: {'yes pid=' + str(watch_pid) if pid_alive(watch_pid) else 'no'}")
    print(f"active-class: {active_class() or '(none)'}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="murmur")
    sp = p.add_subparsers(dest="cmd", required=True)
    for name in ("toggle", "start", "stop", "cancel", "watch", "status"):
        sp.add_parser(name)
    t = sp.add_parser("transcribe")
    t.add_argument("file")
    v = sp.add_parser("vocab")
    v.add_argument("action", nargs="?", default="list", choices=["list", "add", "remove"])
    v.add_argument("words", nargs="*")
    ps = sp.add_parser("paste")
    ps.add_argument("text", nargs="+")

    args = p.parse_args(argv)
    if args.cmd == "toggle":
        return cmd_toggle()
    if args.cmd == "start":
        return cmd_start()
    if args.cmd == "stop":
        return cmd_stop()
    if args.cmd == "cancel":
        return cmd_cancel()
    if args.cmd == "watch":
        return cmd_watch()
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "transcribe":
        text = transcribe(Path(args.file))
        print(text)
        return 0
    if args.cmd == "vocab":
        return cmd_vocab(args.action, args.words)
    if args.cmd == "paste":
        cls, terminal, chord = paste(" ".join(args.text))
        print(f"pasted -> {cls or '?'} via {chord}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
