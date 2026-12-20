#!/usr/bin/python3 -I
"""Keybloom helper: drives a Keychron (QMK/VIA) keyboard's RGB matrix for the Omarchy bar widget.

`keybloom.py serve` runs for as long as the widget is loaded. It reads one JSON command per line on
stdin and answers every command with one JSON status line on stdout. It touches the keyboard only
after the first command, init.

Omarchy runs one bar per monitor, so there is one `serve` per monitor. Only one of them, the leader, drives
the keyboard: it holds $XDG_RUNTIME_DIR/keybloom.lock and listens on keybloom.sock. The others follow it: they
pass their bar's commands on and hand back its status, which goes to every bar alike. When the leader's bar
goes away (a monitor unplugged), a follower takes the lead with the settings as they stood.

Commands:

  {"init": {"settings": {...}, "boards": {...}}}
                               your settings and keyboards from Keybloom's shell.json entry (again whenever
                               that entry changes); an empty entry: take over what the keyboard shows
  {"set": {"effect": 4, "speed": 128, "brightness": 255, "hue": 25, "sat": 240,
           "colorMode": "own"|"theme"|"rainbow", "music": false, "musicTyping": true, "idleSec": 120,
           "cycle": "off"|"order"|"random", "cycleSec": 30}}
                               any subset; picking a hue switches colorMode to "own"
  {"step": 1} / {"step": -1}   next / previous effect (skips "off")
  {"theme": true}              the Omarchy theme changed: re-read keyboard.rgb if colorMode is "theme"
  {"idle": true|false}         dim to 0 while idle (idleSec > 0; the shell measures it), restore on resume
  {"read": true}               adopt what the keyboard shows now (the Fn lighting keys change it too)
  {"store": true}              save to the keyboard's onboard memory; no-op when nothing changed
  "preview": true              on any command: apply, but do not rewrite state.json (slider drags)

Flash wear: every change is sent with VIA's custom_set_value, which QMK applies with the
*_noeeprom functions (RAM only). The one command that writes flash, custom_save, is sent only on
{"store": true}, i.e. only when you press "Store on keyboard". After a replug the helper re-applies
your settings to RAM, so storing is never needed for normal use. Rainbow and music animate by
sending set commands ~30 times a second: RAM only as well.

Music: `pw-record` captures what your speakers play (8 kHz mono, in memory only, never stored) and
the loudness drives the brightness.

Your settings live inline on Keybloom's entry in ~/.config/omarchy/shell.json, as Omarchy's storage rules
ask. The popup writes them there (status "settings"); this helper writes no files.
"""
import colorsys
import fcntl
import glob
import json
import os
import pwd
import random
import re
import select
import socket
import stat
import subprocess
import sys
import time
from array import array

# Effect names per keyboard: effects.json (tools/gen_effects.py) lists, by USB product id, the animations
# each Keychron's firmware enables, in the order the firmware numbers them (0 is "off"). Used only when the
# keyboard reports the same number of effects; otherwise they show as "Effect N".
EFFECTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "effects.json")
# Keychron's own effects, after QMK's in Keychron's builds (KEYCHRON_RGB_ENABLE)
KEYCHRON_KEYS = ["per_key_rgb", "mixed_rgb"]
# effects that light up on keypresses: the "while typing" ones
TYPING_KEYS = {"typing_heatmap", "solid_reactive_simple", "solid_reactive", "solid_reactive_wide",
               "solid_reactive_multiwide", "solid_reactive_cross", "solid_reactive_multicross",
               "solid_reactive_nexus", "solid_reactive_multinexus", "splash", "multisplash", "solid_splash",
               "solid_multisplash"}
# effects drawn in the chosen color; the others bring their own (rainbows, random, heatmap)
COLOR_KEYS = {"solid_color", "alphas_mods", "breathing", "band_sat", "band_val", "band_pinwheel_sat",
              "band_pinwheel_val", "band_spiral_sat", "band_spiral_val", "hue_breathing", "starlight",
              "starlight_smooth", "starlight_dual_sat", "solid_reactive_simple", "solid_reactive",
              "solid_reactive_wide", "solid_reactive_multiwide", "solid_reactive_cross",
              "solid_reactive_multicross", "solid_reactive_nexus", "solid_reactive_multinexus", "solid_splash",
              "solid_multisplash"}
COLOR_MODES = ("own", "theme", "rainbow")
CYCLE_MODES = ("off", "order", "random")  # auto cycle through the effects: no, one after another, at random
FRAME = 1 / 30  # rainbow/music update interval, seconds
SWITCH_SETTLE = 0.05  # seconds a Keychron V5 takes to reload speed/color after an effect switch
WIPE_FRAME = 0.08     # seconds of black solid color after the effect probe: several firmware frames

CMD_PROTOCOL = 0x01
MIN_PROTOCOL = 0x000B  # VIA protocol 11 (QMK 0.19, late 2022): the channel commands below; 10 used 0x07 differently
CMD_UNHANDLED = 0xFF   # the firmware's answer to a command it does not have

# what the popup says when a keyboard cannot be driven
NOT_FOUND = "No Keychron or Lemokey keyboard found. Plug it in with the USB cable."
NO_ACCESS = ("A Keychron or Lemokey is connected, but Keybloom may not open it: add the udev rule from the README, then "
             "replug the keyboard.")
NO_ANSWER = ("A Keychron or Lemokey is connected but does not answer. Lighting control needs the USB cable: the 2.4 GHz "
             "Link dongle and Bluetooth do not pass it on.")
OLD_FIRMWARE = ("This keyboard's firmware is too old (VIA protocol {}; Keybloom needs 11 or newer, QMK from late "
                "2022 on). Update it with Keychron Launcher. Until then Keybloom sends it nothing.")
NO_RGB = ("This keyboard's firmware has no RGB lighting control over VIA (white-only backlight, or RGB not "
          "built in), so Keybloom cannot change its lighting.")
NOT_KEPT = ("The keyboard did not keep a test change (effect {} read back as {}). Its firmware may not fully "
            "support lighting control over VIA; changes may not show.")
ODD_COUNT = "The keyboard reported {} effects, which looks wrong: effects are numbered, some may be missing."


class Unsupported(Exception):
    """The firmware answered "unhandled": it has no such command. Not a lost keyboard, so not an OSError."""
CMD_SET, CMD_GET, CMD_SAVE = 0x07, 0x08, 0x09
CHANNEL_RGB_MATRIX = 0x03
# the "decorate light": a light bar apart from the keys (Lemokey L5 HE: the bar on the back), found by watching
# Keychron Launcher. Same value ids as the matrix; Launcher's effects there are 0 off, 1 solid, 2 breathing,
# 3 cycle hue, 4 horse race. Boards without one answer "unhandled", or (Keychron Q1 v1) echo the request with zeros:
# a real light bar always has some brightness, effect, speed or color, even while it is off.
CHANNEL_DECOR = 0x06
DECOR_MODES = ("on", "off")  # what Keybloom does with the light bar; not set: leaves it alone
VAL_BRIGHTNESS, VAL_EFFECT, VAL_SPEED, VAL_COLOR = 0x01, 0x02, 0x03, 0x04
LIGHT_KEYS = ("effect", "speed", "brightness", "hue", "sat")
# QMK scales the brightness to RGB_MATRIX_MAXIMUM_BRIGHTNESS and back, so it reads back a little lower than
# written (143 reads 142 on a Q1 v1). Adopting that as a Fn key change lost a step per idle cycle; a real Fn
# key step is 16 or more.
BRIGHTNESS_ROUNDING = 4
DEFAULT_STATE = {"effect": 1, "speed": 128, "brightness": 255, "hue": 0, "sat": 255,
                 "colorMode": "theme", "music": False, "musicTyping": True, "idleSec": 120,
                 "cycle": "off", "cycleSec": 30, "stored": None,
                 "decor": None, "decorEffect": 1, "storedDecor": None}


def parse_settings(data, base=None):
    """(state, found): settings from Keybloom's shell.json entry laid over `base`
    (defaults), every value checked: one that is not usable keeps base's. `found` is False when nothing
    usable was there (first run)."""
    state, found = dict(base or DEFAULT_STATE), False
    if not isinstance(data, dict):
        return state, False
    # `omarchy bar set <id> speed 200` without --json stores "200": take it as the number it means
    data = {k: (int(v) if isinstance(v, str) and re.fullmatch(r"[0-9]{1,4}", v)
                else v == "true" if v in ("true", "false") else v) for k, v in data.items()}
    for k in LIGHT_KEYS:
        if byte(data.get(k)) is not None:
            state[k], found = data[k], True
    for k in ("music", "musicTyping"):
        if isinstance(data.get(k), bool):
            state[k], found = data[k], True
    if idle_seconds(data.get("idleSec")) is not None:
        state["idleSec"], found = data["idleSec"], True
    if data.get("colorMode") in COLOR_MODES:
        state["colorMode"], found = data["colorMode"], True
    if data.get("cycle") in CYCLE_MODES:
        state["cycle"], found = data["cycle"], True
    if cycle_seconds(data.get("cycleSec")) is not None:
        state["cycleSec"], found = data["cycleSec"], True
    if data.get("lightBar") in DECOR_MODES:
        state["decor"], found = data["lightBar"], True
    if byte(data.get("lightBarEffect")) not in (None, 0):
        state["decorEffect"], found = data["lightBarEffect"], True
    if byte(data.get("lightBarStored")) is not None:
        state["storedDecor"] = data["lightBarStored"]
    stored = data.get("storedOnKeyboard")
    if isinstance(stored, dict) and all(byte(stored.get(k)) is not None for k in LIGHT_KEYS):
        state["stored"] = {k: stored[k] for k in LIGHT_KEYS}
    return state, found


def read_json(path):
    """A small JSON file (size-limited); raises OSError/ValueError."""
    with open(path, "rb") as f:
        raw = f.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("bigger than 4 MB")
    try:
        return json.loads(raw)
    except RecursionError:
        raise ValueError("nested too deeply")


def idle_seconds(v):
    """Seconds until the lights go out when idle (0 = never), 0..3600, from untrusted JSON; or None."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 3600 else None


def cycle_seconds(v):
    """Seconds between auto-cycle steps, 5..3600, from untrusted JSON; or None."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 5 <= v <= 3600 else None


def byte(v):
    """A 0..255 int from untrusted JSON, or None."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 255 else None


# --- Portions from omakeychron (bin/omakeychron-apply.py at f9a1204), https://github.com/paulsp94/omakeychron
# Copyright (c) 2026 paulsp94, MIT License: see LICENSE, which carries this copyright line and the notice.
#
# Taken: read_theme_color, vivid, via_hidraw_candidates, _read_sysfs (lightly adapted: no exits,
# returns instead of raising where the long-running helper needs to keep going).

# Keychron, and Lemokey (Keychron's gaming brand: same QMK/VIA firmware, same Launcher)
VENDOR_IDS = {"3434": "Keychron", "362d": "Lemokey"}
KEYCHRON_VID = "3434"
MAX_RGB_BYTES = 64


def read_theme_color():
    """Bounded, descriptor-validated read of the theme's keyboard.rgb: "rrggbb", or None if absent."""
    home = pwd.getpwuid(os.geteuid()).pw_dir
    path = os.path.join(home, ".local/state/omarchy/current/theme/keyboard.rgb")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_size > MAX_RGB_BYTES:
            raise PermissionError("refusing keyboard.rgb (not a small regular file owned by us)")
        os.set_blocking(fd, True)
        data = os.read(fd, MAX_RGB_BYTES + 1)
        if len(data) > MAX_RGB_BYTES:
            raise PermissionError("keyboard.rgb grew past the limit")
    finally:
        os.close(fd)
    text = data.decode("ascii", "strict").strip().lstrip("#")
    if not re.fullmatch(r"[0-9A-Fa-f]{6}", text):
        raise ValueError("keyboard.rgb does not hold one RRGGBB color")
    return text.lower()


def vivid(hexcolor):
    """Boost saturation and value so theme palette colors read true on LEDs.

    Near-grays pass through untouched. LEDs render the green-cyan band bluer than screens, so hues
    between 120 and 180 degrees are pulled most of the way back to green.
    """
    r, g, b = (int(hexcolor[i:i + 2], 16) / 255 for i in (0, 2, 4))
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    if s >= 0.15:
        s = max(s, 0.9)
        v = 1.0
        deg = h * 360
        if 120 < deg < 180:
            h = (120 + (deg - 120) * 0.2) / 360
    return "%02x%02x%02x" % tuple(int(x * 255) for x in colorsys.hsv_to_rgb(h, s, v))


def via_hidraw_candidates():
    """Yield /dev/hidraw nodes of Keychron (or Lemokey) devices whose descriptor declares the VIA usage page."""
    for uevent in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
        try:
            info = _read_sysfs(uevent)
        except OSError:
            continue
        if not any(f"HID_ID=0003:0000{vid.upper()}:".encode() in info.upper() for vid in VENDOR_IDS):
            continue
        desc_path = os.path.join(os.path.dirname(uevent), "report_descriptor")
        try:
            desc = _read_sysfs(desc_path)
        except OSError:
            continue
        if desc.startswith(b"\x06\x60\xff\x09\x61"):  # usage page 0xFF60, usage 0x61
            yield "/dev/" + uevent.split("/")[4]


def _read_sysfs(path, cap=4096):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0:
            raise OSError("not a root-owned sysfs file")
        return os.read(fd, cap)
    finally:
        os.close(fd)

# --- end of omakeychron portions


def text(v):
    return isinstance(v, str) and 0 < len(v) <= 64 and v.isprintable()


def parse_boards(data):
    """{pid: {"model", "effects"}} from untrusted data; malformed entries are dropped, never fatal."""
    boards = {}
    for pid, b in (data.items() if isinstance(data, dict) else ()):
        effects = b.get("effects") if isinstance(b, dict) else None
        if (isinstance(pid, str) and re.fullmatch(r"[0-9A-Fa-f]{4}", pid) and isinstance(effects, list)
                and 0 < len(effects) < 255 and all(text(e) for e in effects)):
            boards[pid.lower()] = {"model": b["model"] if text(b.get("model")) else "", "effects": effects}
    return boards


def shipped_table():
    """({name key: label}, boards) from effects.json next to this file."""
    try:
        data = read_json(EFFECTS_FILE)
    except (OSError, ValueError):
        return {}, {}
    names = data.get("names") if isinstance(data, dict) else None
    names = {k: v for k, v in names.items() if text(k) and text(v)} if isinstance(names, dict) else {}
    return names, parse_boards(data.get("boards") if isinstance(data, dict) else None)


def effect_list(pid, count, user_boards=None, vid=KEYCHRON_VID):
    """(names, typing ids, color ids, model, note) for a keyboard with effects 0..count-1.

    Your own keyboards (the "boards" setting) win over the shipped table. An entry is used only when it
    lists as many effects as the keyboard reports; `note` says why not otherwise."""
    note = ""
    names, boards = shipped_table()
    if vid != KEYCHRON_VID:
        # the shipped table holds Keychron product ids, which another brand's could collide with; a Lemokey
        # runs Keychron's firmware, so it gets the list most Keychron boards share (checked against its count below)
        common = [e["effects"] for e in boards.values()]
        boards = {pid: {"model": "", "effects": max(common, key=common.count)}} if common else {}
    source = "The shipped table"
    if pid in (user_boards or {}):
        boards[pid], source = user_boards[pid], "Your boards setting"
    board = boards.get(pid)
    fits = []
    if board:
        # Keychron's own effects come last and only in Keychron's builds: the same board has them or not
        # depending on which firmware is flashed, so the list fits either way
        base = board["effects"]
        if base[-len(KEYCHRON_KEYS):] == KEYCHRON_KEYS:
            base = base[:-len(KEYCHRON_KEYS)]
        fits = [e for e in (board["effects"], base, base + KEYCHRON_KEYS) if len(e) + 1 == count]
    if fits:
        keys = [None] + fits[0]
        # QMK effect names get a label and count as typing/color effects; anything else shows as written
        return (["Off"] + [names.get(k, k) for k in fits[0]],
                [i for i, k in enumerate(keys) if k in TYPING_KEYS],
                [i for i, k in enumerate(keys) if k in COLOR_KEYS], board["model"], note)
    if board:
        note = (f"{source} lists {len(board['effects'])} effects for {pid}, "
                f"the keyboard has {count - 1}")
    # unknown model or other firmware: numbers only; nothing counts as "typing", nothing gets the
    # "brings its own colors" hint
    return ["Off"] + [f"Effect {i}" for i in range(1, count)], [], list(range(1, count)), "", note


def theme_hue_sat():
    """The theme's keyboard color as VIA hue/sat (0..255 each), or None."""
    color = read_theme_color()
    if color is None:
        return None
    r, g, b = (int(vivid(color)[i:i + 2], 16) / 255 for i in (0, 2, 4))
    h, s, _ = colorsys.rgb_to_hsv(r, g, b)
    return round(h * 255) % 256, round(s * 255)


class Keyboard:
    """One open VIA interface. Every method raises OSError once the keyboard is gone."""

    def __init__(self):
        self.fd = None
        self.dev = ""
        self.vid = ""   # USB vendor id: "3434" Keychron, "362d" Lemokey
        self.pid = ""   # USB product id, e.g. "0102"
        self.protocol = 0
        self.why = ""   # why connect() found nothing: one of the messages above

    def connect(self):
        self.why = NOT_FOUND
        for dev in via_hidraw_candidates():
            try:
                fd = os.open(dev, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            except PermissionError:
                self.why = NO_ACCESS  # no udev rule
                continue
            except OSError:
                continue
            self.fd, self.dev = fd, dev
            try:
                uevent = _read_sysfs(f"/sys/class/hidraw/{os.path.basename(dev)}/device/uevent")
                m = re.search(rb"HID_ID=0003:0000([0-9A-Fa-f]{4}):0000([0-9A-Fa-f]{4})", uevent)
                self.vid, self.pid = (m.group(1).decode().lower(), m.group(2).decode().lower()) if m else ("", "")
            except OSError:
                self.vid, self.pid = "", ""
            try:
                if stat.S_ISCHR(os.fstat(fd).st_mode):
                    reply = self.xfer([CMD_PROTOCOL])
                    if len(reply) < 3:
                        raise OSError("short reply")
                    self.protocol = reply[1] << 8 | reply[2]
                    return True
            except (OSError, Unsupported):
                if self.why == NOT_FOUND:
                    self.why = NO_ANSWER  # the Link dongle's dead interface never answers
            self.close()
        return False

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
        self.fd, self.dev = None, ""

    def xfer(self, payload):
        """Send one VIA command and return its reply. hidraw hands every reply to every open handle (VIA open at
        the same time, another program), so a reply counts as ours only when it echoes our request: the command
        id, and for the channel commands the channel and value id too. A get of the brightness must never take
        the reply to someone else's get of the effect."""
        echo = bytes(payload[:3] if payload[0] in (CMD_SET, CMD_GET, CMD_SAVE) else payload[:1])
        self.drain()  # a stale reply (e.g. to VIA open at the same time) must not pass for ours
        os.write(self.fd, b"\x00" + bytes(payload) + bytes(32 - len(payload)))
        deadline = time.monotonic() + 1.0
        while True:
            ready, _, _ = select.select([self.fd], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                raise OSError("keyboard did not answer")
            reply = os.read(self.fd, 32)
            if not reply:
                raise OSError("keyboard gone")
            if reply[:len(echo)] == echo:
                return reply
            if reply[0] == CMD_UNHANDLED and reply[1:3] == bytes(payload[1:3]):  # QMK keeps the rest of the request
                raise Unsupported(f"command {payload[0]:#04x} not supported")

    def drain(self):
        """Read whatever is waiting. Raises OSError when the keyboard is gone (unplugged, suspended)."""
        while select.select([self.fd], [], [], 0)[0]:
            if not os.read(self.fd, 32):
                raise OSError("keyboard gone")

    def get(self, value_id):
        return self.xfer([CMD_GET, CHANNEL_RGB_MATRIX, value_id])[3:5]

    def read(self):
        b, e, s, c = (self.get(v) for v in (VAL_BRIGHTNESS, VAL_EFFECT, VAL_SPEED, VAL_COLOR))
        return {"brightness": b[0], "effect": e[0], "speed": s[0], "hue": c[0], "sat": c[1]}

    def set(self, look, have):
        """Send the parts of `look` that differ from `have` (what the keyboard shows). RAM only."""
        if look["effect"] != have.get("effect"):
            self.xfer([CMD_SET, CHANNEL_RGB_MATRIX, VAL_EFFECT, look["effect"]])
            # Some Keychron firmware (V5, 3434:0351) reloads its own speed and color a frame after a switch,
            # over whatever was written first: wait it out, then write the rest whether it differs or not.
            # ponytail: fixed wait, not a read-back loop; add one if a board needs longer than this
            time.sleep(SWITCH_SETTLE)
            have = {}
        if look["speed"] != have.get("speed"):
            self.xfer([CMD_SET, CHANNEL_RGB_MATRIX, VAL_SPEED, look["speed"]])
        if (look["hue"], look["sat"]) != (have.get("hue"), have.get("sat")):
            self.xfer([CMD_SET, CHANNEL_RGB_MATRIX, VAL_COLOR, look["hue"], look["sat"]])
        if look["brightness"] != have.get("brightness"):
            self.xfer([CMD_SET, CHANNEL_RGB_MATRIX, VAL_BRIGHTNESS, look["brightness"]])
        return dict(look)

    def count_effects(self, look):
        """(count, kept): how many effects the firmware has (incl. 0 = off), and whether it took the change.
        Asks for effect 255, which QMK clamps to its last effect, reads that back, puts `look` (what the
        keyboard showed) back and checks that the effect is back. RAM only, like every set.

        The probe runs at brightness 0 and ends with one frame of solid color (effect 1 on every known board),
        still at 0, which paints every LED black: a typing effect repaints only the keys you press, so
        whatever the probe painted would stay lit otherwise (three keys on a V5)."""
        self.xfer([CMD_SET, CHANNEL_RGB_MATRIX, VAL_BRIGHTNESS, 0])
        try:
            self.xfer([CMD_SET, CHANNEL_RGB_MATRIX, VAL_EFFECT, 255])
            last = self.get(VAL_EFFECT)[0]
            self.xfer([CMD_SET, CHANNEL_RGB_MATRIX, VAL_EFFECT, 1])
            time.sleep(WIPE_FRAME)
        finally:
            self.set(look, {})  # all of it, brightness last: never left dark
        return last + 1, self.get(VAL_EFFECT)[0]

    def save(self, channel=CHANNEL_RGB_MATRIX):
        """The only flash write, done only with Store on keyboard: VIA custom_save for the keys (channel 3,
        eeconfig_update_rgb_matrix()) or the light bar (channel 6)."""
        self.xfer([CMD_SAVE, channel])

    def decor_effect(self):
        """The light bar's effect, or None when the keyboard has no light bar."""
        try:
            got = [self.xfer([CMD_GET, CHANNEL_DECOR, v])[3:5] for v in (VAL_BRIGHTNESS, VAL_EFFECT, VAL_SPEED, VAL_COLOR)]
        except Unsupported:
            return None
        if not any(b for reply in got for b in reply):
            return None  # every value zero: the firmware echoed a channel it does not know
        return got[1][0]

    def set_decor(self, effect):
        """RAM only, like every set."""
        self.xfer([CMD_SET, CHANNEL_DECOR, VAL_EFFECT, effect])


class Music:
    """Loudness of what the speakers play, 0..1, from pw-record. Audio stays in memory, a few ms at a time."""

    def __init__(self):
        self.proc = None
        self.rest = b""
        self.level = 0.0
        self.peak = 500.0    # auto gain: follows the loudest recent part, so quiet and loud music both pulse
        self.sound_at = 0.0  # last time something was playing
        self.error = ""

    @property
    def fd(self):
        return self.proc.stdout.fileno() if self.proc else None

    def start(self):
        if self.proc:
            return
        try:
            self.proc = subprocess.Popen(
                ["/usr/bin/pw-record", "-P", "{ stream.capture.sink=true }", "--rate", "8000", "--channels", "1",
                 "--format", "s16", "-"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            os.set_blocking(self.proc.stdout.fileno(), False)
            self.error = ""
        except OSError as e:
            self.proc, self.error = None, f"Music needs pw-record (PipeWire): {e}"

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(1)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc.stdout.close()
        self.proc, self.rest, self.level = None, b"", 0.0

    def feed(self):
        try:
            chunk = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        if not chunk:
            self.stop()
            self.error = "pw-record stopped"
            return
        data = self.rest + chunk
        cut = len(data) - len(data) % 2
        self.rest = data[cut:]
        samples = array("h", data[:cut])
        if not samples:
            return
        rms = (sum(s * s for s in samples) / len(samples)) ** 0.5
        if rms > 200:
            self.sound_at = time.monotonic()
        # ponytail: plain RMS with fast attack / slow release; add beat detection if a pulse feels too smooth
        self.peak = max(rms, self.peak * 0.995, 500.0)
        level = min(1.0, rms / self.peak)
        self.level = level if level > self.level else self.level * 0.85


class Helper:
    def __init__(self):
        self.ready = False   # init has arrived: before it, the keyboard is left alone
        self.adopt = False   # first run: take over what the keyboard shows instead of overwriting it
        self.state = dict(DEFAULT_STATE)
        self.user_boards = {}
        self.saved = {}      # the settings as they should stand in shell.json
        self.count = 0       # effects the connected keyboard has (0: not known yet)
        self.chosen = None   # the effect you picked; auto cycle shows others but saves this one
        self.next_cycle = None  # when auto cycle takes its next step (monotonic seconds)
        self.kb = Keyboard()
        self.music = Music()
        self.have = {}   # what the keyboard shows now (RAM), as far as we know
        self.decor_have = None  # the light bar's effect now (RAM); None: no light bar, or not known yet
        self.idle = False
        self.error = ""
        self.effects, self.typing_effects, self.color_effects, self.model, self.effects_note = ["Off"], [], [], "", ""
        self.warning = ""     # something about this keyboard you should know (firmware, support)
        self.blocked = False  # ... and it means Keybloom sends it nothing

    def lights(self):
        return {k: self.state[k] for k in LIGHT_KEYS}

    def persisted(self):
        """What goes into the shell.json entry. In Theme mode the color comes from the theme: not stored, so a
        theme switch does not rewrite shell.json."""
        s = {k: self.state[k] for k in ("effect", "speed", "brightness", "colorMode", "music", "musicTyping",
                                        "idleSec", "cycle", "cycleSec")}
        if self.chosen is not None:
            s["effect"] = self.chosen  # an auto-cycle step is not a change of yours: shell.json keeps your pick
        if self.state["colorMode"] != "theme":
            s["hue"], s["sat"] = self.state["hue"], self.state["sat"]
        if self.state["stored"]:
            s["storedOnKeyboard"] = self.state["stored"]
        if self.state["decor"]:
            s["lightBar"], s["lightBarEffect"] = self.state["decor"], self.state["decorEffect"]
        if self.state["storedDecor"] is not None:
            s["lightBarStored"] = self.state["storedDecor"]
        if self.user_boards:
            s["boards"] = self.user_boards
        return s

    def init(self, data):
        """Settings and keyboards from the shell.json entry. The first time, an empty entry means: take over
        what the keyboard shows."""
        data = data if isinstance(data, dict) else {}
        if self.ready and data.get("settings") == self.saved and parse_boards(data.get("boards")) == self.user_boards:
            # what shell.json already holds: every bar (one per monitor) hands it over again after each write.
            # Nothing changed, so auto cycle keeps its step and its wait.
            return
        first = not self.ready
        state, found = parse_settings(data.get("settings"), None if first else self.state)
        if found:
            self.state = state
        elif first:
            self.adopt = True
        self.user_boards = parse_boards(data.get("boards"))
        self.chosen, self.next_cycle = self.state["effect"], None
        if self.count:  # already connected: the effect names may have changed with your boards
            self.effects, self.typing_effects, self.color_effects, self.model, self.effects_note = \
                effect_list(self.kb.pid, self.count, self.user_boards, self.kb.vid)
        self.ready = True
        self.apply_theme()
        self.saved = self.persisted()

    def animated(self):
        # rainbow only animates effects drawn in the chosen color; the others would just get useless updates
        rainbow = self.state["colorMode"] == "rainbow" and self.state["effect"] in self.color_effects
        return self.kb.fd is not None and not self.blocked and (rainbow or self.music.proc is not None)

    def look(self, now=None):
        """What the keyboard should show right now: your settings, animated, dark while idle."""
        now = time.monotonic() if now is None else now
        look = self.lights()
        if self.state["colorMode"] == "rainbow":
            period = 30 - self.state["speed"] / 255 * 27  # Speed slider: one round in 30 s .. 3 s
            look["hue"] = int(now / period % 1 * 256) % 256
        # music shapes the light only while something plays: after 2 s of silence your brightness is exactly as set
        beat = self.music.proc is not None and now - self.music.sound_at < 2
        if beat and look["effect"] in self.typing_effects:
            # dimming would dim the key flashes too: shift the color with the beat instead (up to a third of the
            # wheel), or leave typing effects alone when musicTyping is off
            if self.state["musicTyping"]:
                look["hue"] = (look["hue"] + int(self.music.level * 85)) % 256
        elif beat:
            # the Brightness slider is the peak; quiet parts dip to 30% of it, never darker
            look["brightness"] = int(look["brightness"] * (0.3 + 0.7 * self.music.level))
        if self.dark(now):
            look["brightness"] = 0
        return look

    def dark(self, now=None):
        """Lights out for being idle; music keeps the lights on while it plays."""
        now = time.monotonic() if now is None else now
        playing = self.music.proc is not None and now - self.music.sound_at < 5
        return self.idle and self.state["idleSec"] > 0 and not playing

    def decor_look(self):
        """The light bar effect Keybloom wants now, or None to leave the light bar alone: off when you
        switched it off, and dark while idle like the keys."""
        if self.state["decor"] is None or self.decor_have is None:
            return None
        if self.state["decor"] == "off" or self.dark():
            return 0
        return self.state["decorEffect"]

    def stored_matches(self):
        decor = self.state["decorEffect"] if self.state["decor"] == "on" else 0
        return self.lights() == self.state["stored"] and (
            self.state["decor"] is None or self.decor_have is None or self.state["storedDecor"] == decor)

    def apply_theme(self):
        if self.state["colorMode"] != "theme":
            return
        try:
            hs = theme_hue_sat()
        except (OSError, ValueError, UnicodeDecodeError) as e:
            self.error = f"keyboard.rgb refused: {e}"
            return
        if hs:
            self.state["hue"], self.state["sat"] = hs

    def sync(self):
        """Make the keyboard match look(); (re)connects when needed, starts/stops the music capture."""
        try:
            if self.kb.fd is None:
                if not self.kb.connect():
                    self.music.stop()
                    self.error, self.warning, self.blocked = self.kb.why, "", False
                    return
                self.setup()
            if self.blocked:
                self.music.stop()
                self.error = ""
                return
            if self.state["music"]:
                self.music.start()
            else:
                self.music.stop()
            self.have = self.kb.set(self.look(), self.have)
            decor = self.decor_look()
            if decor is not None and decor != self.decor_have:
                self.kb.set_decor(decor)
                self.decor_have = decor
            self.error = ""
        except OSError as e:
            self.kb.close()
            self.music.stop()
            self.have, self.decor_have = {}, None
            self.error = f"Keyboard lost: {e}"
        except Unsupported:
            self.block(NO_RGB)

    def block(self, warning):
        """Keep the keyboard open (so an unplug is still noticed) but send it nothing more."""
        self.warning, self.blocked = warning, True
        self.music.stop()

    def setup(self):
        """First contact after connecting: check the firmware, learn its effects, take over or re-apply."""
        self.warning, self.blocked = "", False
        if self.kb.protocol < MIN_PROTOCOL:
            return self.block(OLD_FIRMWARE.format(self.kb.protocol))
        try:
            self.have = self.kb.read()
            count, back = self.kb.count_effects(self.have)
        except Unsupported:
            return self.block(NO_RGB)
        if back != self.have["effect"]:
            self.warning = NOT_KEPT.format(self.have["effect"], back)
        if not 2 <= count <= 128:
            self.warning = ODD_COUNT.format(count - 1)
            count = max(self.have["effect"], self.state["effect"]) + 1  # at least what is in use
        self.count = count
        self.decor_have = self.kb.decor_effect()
        if self.decor_have and self.state["decor"] is None:
            self.state["decorEffect"] = self.decor_have  # what "on" brings back, until you switch it yourself
        self.effects, self.typing_effects, self.color_effects, self.model, self.effects_note = \
            effect_list(self.kb.pid, count, self.user_boards, self.kb.vid)
        self.state["effect"] = min(self.state["effect"], len(self.effects) - 1)  # another model: fewer effects
        if self.adopt:
            self.state.update(self.have)
            self.state["colorMode"] = "own"
            self.adopt = False
        self.chosen = self.state["effect"]
        self.apply_theme()
        self.saved = self.persisted()

    def handle(self, cmd):
        changed = False
        if "init" in cmd:
            self.init(cmd["init"])
        if not self.ready:
            return  # nothing touches the keyboard before init
        picked = False  # you chose an effect: it becomes the saved one, and auto cycle starts its wait anew
        if isinstance(cmd.get("set"), dict):
            new = cmd["set"]
            for k in LIGHT_KEYS:
                v = byte(new.get(k))
                if v is not None:
                    if k == "effect":
                        v, picked = min(v, len(self.effects) - 1), True
                    self.state[k] = v
                    changed = True
            if new.get("cycle") in CYCLE_MODES:
                self.state["cycle"], self.next_cycle, changed = new["cycle"], None, True
            if cycle_seconds(new.get("cycleSec")) is not None:
                self.state["cycleSec"], self.next_cycle, changed = new["cycleSec"], None, True
            if "hue" in new:
                self.state["colorMode"] = "own"  # you picked a color: neither theme nor rainbow decides
            if new.get("colorMode") in COLOR_MODES:
                self.state["colorMode"] = new["colorMode"]
                changed = True
                self.apply_theme()
            for k in ("music", "musicTyping"):
                if isinstance(new.get(k), bool):
                    self.state[k] = new[k]
                    changed = True
            if idle_seconds(new.get("idleSec")) is not None:
                self.state["idleSec"] = new["idleSec"]
                changed = True
            if new.get("lightBar") in DECOR_MODES:
                if new["lightBar"] == "off" and self.decor_have:
                    self.state["decorEffect"] = self.decor_have  # switching it back on brings this back
                self.state["decor"] = new["lightBar"]
                changed = True
        if cmd.get("step") in (1, -1) and len(self.effects) > 1:
            n = len(self.effects) - 1  # effects 1..n, 0 (off) is skipped
            self.state["effect"] = (self.state["effect"] - 1 + cmd["step"]) % n + 1
            changed = picked = True
        if cmd.get("theme") is True:
            self.apply_theme()
            changed = True
        if isinstance(cmd.get("idle"), bool):
            self.idle = cmd["idle"]
        if cmd.get("read") is True and self.kb.fd is not None and not self.blocked and not self.idle and not self.animated():
            try:
                self.have = self.kb.read()
                seen = dict(self.have)
                if abs(seen["brightness"] - self.state["brightness"]) <= BRIGHTNESS_ROUNDING:
                    seen["brightness"] = self.state["brightness"]  # rounding, not a Fn key: keep yours
                if any(seen[k] != self.state[k] for k in LIGHT_KEYS):
                    picked = seen["effect"] != self.state["effect"]
                    self.state.update(seen)  # changed with the Fn keys: take it over
                    changed = True
            except OSError:
                self.kb.close()
            except Unsupported:
                self.block(NO_RGB)
        if picked:
            self.chosen, self.next_cycle = self.state["effect"], None
        self.sync()
        if cmd.get("store") is True and self.kb.fd is not None and not self.blocked:
            decor = self.decor_look()
            if decor is not None and decor != self.state["storedDecor"] and not self.idle:
                try:
                    self.kb.save(CHANNEL_DECOR)
                    self.state["storedDecor"] = decor
                    changed = True
                except (OSError, Unsupported) as e:
                    self.error = f"Store failed: {e}"
            if self.lights() != self.state["stored"] and not self.idle:
                try:
                    # the still look, not a rainbow/music frame: save writes whatever RAM holds
                    self.have = self.kb.set(self.lights(), self.have)
                    self.kb.save()
                    self.state["stored"] = self.lights()
                    changed = True
                except (OSError, Unsupported) as e:
                    self.error = f"Store failed: {e}"
        if changed and cmd.get("preview") is not True:  # slider drags preview without rewriting shell.json
            self.saved = self.persisted()

    def cycle_tick(self, now):
        """Auto cycle: take the next step when it is due. True when the effect changed (the popup should hear).
        Typing effects are left out (they stay dark until you type), unless they are all Keybloom knows of."""
        if self.state["cycle"] == "off" or self.kb.fd is None or self.blocked or not self.ready or self.idle:
            self.next_cycle = None
            return False
        if self.next_cycle is None:
            self.next_cycle = now + self.state["cycleSec"]
            return False
        if now < self.next_cycle:
            return False
        self.next_cycle = now + self.state["cycleSec"]
        pool = [i for i in range(1, len(self.effects)) if i not in self.typing_effects] or list(range(1, len(self.effects)))
        current = self.state["effect"]
        if self.state["cycle"] == "random":
            others = [i for i in pool if i != current]
            effect = random.choice(others or pool)
        else:
            effect = next((i for i in pool if i > current), pool[0])  # the next one up, round and round
        if effect == current:
            return False
        self.state["effect"] = effect
        self.sync()
        return True

    def resumed(self):
        """The system was suspended. A keyboard can reload its look from its own memory on USB resume while its
        hidraw stays open (a V5 came back with speed 178 for your 127), so what we last wrote proves nothing: write
        all of it again, before a {"read": true} could take the keyboard's values for Fn key changes."""
        self.have = {}
        if self.ready and self.kb.fd is not None and not self.blocked:
            self.sync()

    def wait(self, now):
        """How long the main loop may sleep: a frame while animating, else until the next cycle step (max 2 s)."""
        if self.animated():
            return FRAME
        return 2.0 if self.next_cycle is None else max(0.0, min(2.0, self.next_cycle - now))

    def status(self):
        return {"connected": self.kb.fd is not None, "device": self.kb.dev, "error": self.error or self.music.error,
                "idle": self.idle, "state": {k: v for k, v in self.state.items() if k != "stored"},
                "storedMatches": self.stored_matches(),
                "lightBar": {"present": self.decor_have is not None, "effect": self.decor_have or 0},
                "effects": self.effects, "typingEffects": self.typing_effects, "colorEffects": self.color_effects,
                "model": self.model, "vid": self.kb.vid, "brand": VENDOR_IDS.get(self.kb.vid, ""), "pid": self.kb.pid, "effectsNote": self.effects_note,
                "warning": self.warning, "blocked": self.blocked,
                "settings": self.saved}


class Lines:
    """One JSON command per line from a file descriptor; a runaway line without newline is dropped, not buffered
    forever."""
    def __init__(self, fd):
        self.fd, self.buf = fd, b""

    def read(self):
        """The complete commands that have arrived; None when the other side closed."""
        chunk = os.read(self.fd, 4096)
        if not chunk:
            return None
        self.buf += chunk
        cmds = []
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            try:
                cmd = json.loads(line)
            except ValueError:
                continue
            if isinstance(cmd, dict):
                cmds.append(cmd)
        self.buf = self.buf[-65536:]
        return cmds


def runtime_paths():
    """(lock, socket) in $XDG_RUNTIME_DIR, private to you; None without one (then every helper runs alone)."""
    run = os.environ.get("XDG_RUNTIME_DIR", "")
    try:
        st = os.stat(run) if run else None
    except OSError:
        st = None
    if not st or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        return None
    return os.path.join(run, "keybloom.lock"), os.path.join(run, "keybloom.sock")


def take_lead(lock_path, sock_path):
    """Become the one helper that drives the keyboard: (lock fd, listening socket), or None when another
    helper already does. Omarchy runs one bar per monitor, and each one starts `keybloom.py serve`; were they
    all to talk to the keyboard, they would fight over it. So the first holds the lock and the keyboard, the
    others pass their bar's commands to it over the socket and hand back its status."""
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    try:
        os.unlink(sock_path)  # left over from a helper that died: the lock says nobody serves it
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    old = os.umask(0o177)
    try:
        srv.bind(sock_path)
    finally:
        os.umask(old)
    srv.listen(16)
    return fd, srv


def suspended_for():
    """Seconds this system has spent suspended since boot: CLOCK_MONOTONIC stops while suspended, BOOTTIME does not."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()


def lead(lock, srv, replay=()):
    """Drive the keyboard. Commands come from our own bar (stdin) and from the other bars' helpers (the socket);
    every status goes to all of them, so every bar shows the same keyboard and writes the same settings."""
    helper = Helper()
    peers = {}  # socket -> Lines
    stdin = Lines(sys.stdin.fileno())

    def say():
        line = (json.dumps(helper.status()) + "\n").encode()
        sys.stdout.buffer.write(line)
        sys.stdout.flush()
        for peer in list(peers):
            try:
                peer.sendall(line)
            except OSError:  # gone, or stuck for a second: it reconnects (or takes the lead) on its own
                del peers[peer]
                peer.close()

    try:
        for cmd in replay:  # we took over from a helper that went away: its bar's last settings
            helper.handle(cmd)
        if replay:
            say()
        slept = suspended_for()
        while True:
            # the keyboard's fd is watched too: an unplug wakes us at once, so a replugged keyboard gets your
            # settings back even when nothing animates
            fds = [sys.stdin] + ([srv] if srv else []) + list(peers) + [fd for fd in (helper.music.fd, helper.kb.fd) if fd is not None]
            ready, _, _ = select.select(fds, [], [], helper.wait(time.monotonic()))
            if suspended_for() - slept > 1.0:
                helper.resumed()
            slept = suspended_for()
            if helper.music.proc and helper.music.fd in ready:
                helper.music.feed()
            was = helper.kb.fd is not None
            if helper.kb.fd is not None and helper.kb.fd in ready:
                try:
                    helper.kb.drain()  # stray reports are dropped
                except OSError:
                    helper.kb.close()
                    helper.have = {}
            if helper.cycle_tick(time.monotonic()):
                say()
            if srv and srv in ready:
                try:
                    peer, _ = srv.accept()
                    peer.settimeout(1.0)
                    peers[peer] = Lines(peer.fileno())
                except OSError:
                    pass
            cmds = []
            for src in [s for s in ready if s in peers]:
                try:
                    got = peers[src].read()
                except OSError:
                    got = None
                if got is None:
                    del peers[src]
                    src.close()
                else:
                    cmds += got
            if sys.stdin in ready:
                got = stdin.read()
                if got is None:
                    return  # the shell closed us (our bar went away): another helper takes the lead
                cmds += got
            if not cmds:
                if not helper.ready:
                    continue
                if helper.kb.fd is None or helper.animated():
                    helper.sync()  # unplugged: look for it every 2 s; animated: next frame
                if (helper.kb.fd is not None) != was:
                    say()
                continue
            for cmd in cmds:
                helper.handle(cmd)
                say()
    finally:
        helper.music.stop()
        helper.kb.close()
        for peer in peers:
            peer.close()
        if srv:
            srv.close()
        if lock is not None:
            os.close(lock)  # unlocks: the next helper may take the lead


def follow(sock):
    """Pass our bar's commands to the leading helper and its status back. Returns the commands to replay when
    the leader went away (we may take the lead next), or None when our own bar closed us."""
    remember = {}  # what a new leader needs: the settings as they stand and whether you are idle
    stdin = Lines(sys.stdin.fileno())
    buf = b""
    with sock:
        while True:
            ready, _, _ = select.select([sys.stdin, sock], [], [])
            if sock in ready:
                try:
                    chunk = sock.recv(65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    return [remember[k] for k in ("init", "idle") if k in remember]
                buf += chunk
                if b"\n" in buf:
                    out, buf = buf.rsplit(b"\n", 1)
                    sys.stdout.buffer.write(out + b"\n")
                    sys.stdout.flush()
                    try:  # the leader's latest settings: newer than the init our bar sent (other bars changed them)
                        settings = json.loads(out.rsplit(b"\n", 1)[-1]).get("settings")
                        if isinstance(settings, dict) and settings:
                            remember["init"] = {"init": {"settings": settings, "boards": settings.get("boards")}}
                    except (ValueError, AttributeError):
                        pass
                buf = buf[-65536:]
            if sys.stdin in ready:
                cmds = stdin.read()
                if cmds is None:
                    return None
                for cmd in cmds:
                    for k in ("init", "idle"):
                        if k in cmd:
                            remember[k] = {k: cmd[k]}
                    try:
                        sock.sendall((json.dumps(cmd) + "\n").encode())
                    except OSError:
                        pass  # the leader is going away: the next recv says so


def serve():
    paths = runtime_paths()
    if paths is None:
        return lead(None, None)  # no private runtime dir: every helper on its own, as before Keybloom 0.1.1
    replay = []
    while True:
        try:
            led = take_lead(*paths)
        except OSError:
            return lead(None, None, replay)
        if led:
            return lead(*led, replay)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        try:
            sock.connect(paths[1])
        except OSError:
            sock.close()
            time.sleep(0.1)  # the leader is just starting (or just went away): try again
            continue
        replay = follow(sock)
        if replay is None:
            return
        time.sleep(random.uniform(0, 0.2))  # the leader went away: one of us takes the lead, the rest follow it


if __name__ == "__main__":
    if sys.argv[1:] != ["serve"]:
        sys.exit("usage: keybloom.py serve")
    serve()
