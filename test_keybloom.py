"""python3 -I test_keybloom.py: the helper's logic against a fake keyboard (no hardware, no real state)."""
import importlib.util
import os
import json
import tempfile

spec = importlib.util.spec_from_file_location("keybloom", os.path.join(os.path.dirname(os.path.abspath(__file__)), "keybloom.py"))
kg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kg)


class FakeKeyboard(kg.Keyboard):
    def __init__(self):
        super().__init__()
        self.ram = {"effect": 6, "speed": 127, "brightness": 255, "hue": 25, "sat": 241}
        self.saves = 0
        self.protocol = 0x000B
        self.count = 23   # Q1 v1 ISO: 22 effects + off
        self.keeps = True
        self.rgb = True
        self.decor = None   # the light bar's effect; None: this board has none
        self.decor_saves = 0

    def connect(self):
        self.fd, self.dev, self.vid, self.pid = -1, "/dev/fake", "3434", "0102"
        return True

    def read(self):
        if not self.rgb:
            raise kg.Unsupported("no rgb matrix")
        return dict(self.ram)

    def count_effects(self, look):
        return self.count, look["effect"] if self.keeps else look["effect"] + 1

    def set(self, look, have):
        self.ram = dict(look)
        return dict(look)

    def save(self, channel=kg.CHANNEL_RGB_MATRIX):
        if channel == kg.CHANNEL_DECOR:
            self.decor_saves += 1
        else:
            self.saves += 1

    def decor_effect(self):
        return self.decor

    def set_decor(self, effect):
        assert self.decor is not None, "never sent to a board without a light bar"
        self.decor = effect


def helper(tmp, entry=None, **fake):
    """A helper on a fake keyboard, started with Keybloom's shell.json entry."""
    h = kg.Helper()
    h.kb = FakeKeyboard()
    h.music.start = lambda: None  # never a real pw-record: the tests would capture what the speakers play
    for k, v in fake.items():
        setattr(h.kb, k, v)
    h.handle({"init": entry or {}})
    return h


with tempfile.TemporaryDirectory() as tmp:
    h = helper(tmp)
    assert h.state["effect"] == 6 and h.state["colorMode"] == "own", "first run adopts the keyboard's look"

    h.handle({"step": 1}); assert h.kb.ram["effect"] == 7
    h.handle({"set": {"effect": 22}}); h.handle({"step": 1}); assert h.state["effect"] == 1, "wraps, skips off"
    h.handle({"step": -1}); assert h.state["effect"] == 22

    h.handle({"set": {"brightness": 300, "speed": -1, "hue": True, "effect": 99}})
    assert h.state["brightness"] == 255 and h.state["speed"] == 127 and h.state["effect"] == 22, "bad values ignored/clamped"

    h.handle({"idle": True}); assert h.kb.ram["brightness"] == 0 and h.state["brightness"] == 255
    h.handle({"idle": False}); assert h.kb.ram["brightness"] == 255

    h.handle({"store": True}); h.handle({"store": True}); assert h.kb.saves == 1, "store twice = one flash write"
    for _ in range(50):
        h.handle({"step": 1})
    assert h.kb.saves == 1, "live changes never write flash"
    assert os.listdir(tmp) == [] and h.status()["settings"]["effect"] == h.state["effect"], "no files: settings go to shell.json"

    h.handle({"set": {"colorMode": "rainbow", "speed": 255}})
    a, b = h.look(0.0)["hue"], h.look(1.5)["hue"]
    assert a != b and h.state["hue"] == 25, "rainbow moves the hue, keeps your color"
    h.handle({"set": {"brightness": 200}}); h.handle({"store": True})
    assert h.kb.saves == 2 and h.kb.ram["hue"] == h.state["hue"], "store saves the still look, not a rainbow frame"
    h.handle({"set": {"hue": 100}}); assert h.state["colorMode"] == "own", "picking a color leaves rainbow"
    h.handle({"set": {"colorMode": "bogus"}}); assert h.state["colorMode"] == "own"

    h.music.proc, h.music.level, h.music.sound_at = object(), 0.0, 0.0  # fake capture: nothing played yet
    assert h.look(100)["brightness"] == 200, "music on, nothing playing: your brightness exactly"
    h.music.sound_at = 99.5
    assert h.look(100)["brightness"] == 60, "music: quiet part = 30% of your brightness, not darker"
    h.music.level = 1.0
    assert h.look(100)["brightness"] == 200, "music: loud = your brightness"
    assert h.look(102)["brightness"] == 200, "2 s of silence: back to your brightness"
    h.idle, h.music.sound_at = True, 98
    assert h.look(100)["brightness"] == 200, "music playing keeps the lights on while idle"
    assert h.look(110)["brightness"] == 0, "silence + idle = off"
    h.idle = False
    h.state["idleSec"], h.idle = 0, True
    assert h.look(110)["brightness"] == 200, "idleSec 0: never off"
    h.state["idleSec"] = 60
    assert h.look(110)["brightness"] == 0
    h.idle = False
    h.state["effect"] = 18  # Reactive: a typing effect
    h.music.sound_at = 99.5
    h.music.level = 0.0; quiet = h.look(100)
    h.music.level = 1.0; loud = h.look(100)
    assert quiet["brightness"] == loud["brightness"] == 200 and quiet["hue"] != loud["hue"], "typing effects: music shifts color, never dims"
    h.state["musicTyping"] = False
    assert h.look(100) == h.lights(), "switch off: music leaves typing effects alone"
    h.music.proc = None

    h.handle({"set": {"colorMode": "rainbow", "effect": 4}})  # Cycle all ignores the color
    assert not h.animated(), "rainbow pauses on effects that bring their own colors"
    h.handle({"set": {"effect": 1}}); assert h.animated()
    h.handle({"set": {"colorMode": "own"}})

    before = dict(h.saved)
    h.handle({"set": {"speed": 7}, "preview": True})
    assert h.kb.ram["speed"] == 7 and h.saved == before, "preview: applied, not saved"
    h.handle({"set": {"speed": 7}}); assert h.status()["settings"]["speed"] == 7

    h.handle({"set": {"colorMode": "theme"}})
    assert "hue" not in h.saved and "sat" not in h.saved, "theme mode: the color is the theme's, not saved"
    before = dict(h.saved)
    h.state["hue"] = 99; h.handle({"theme": True})
    assert h.saved == before, "a theme switch does not rewrite shell.json"
    h.handle({"set": {"colorMode": "own"}})

    h.handle({"set": {"idleSec": 0}}); assert h.state["idleSec"] == 0
    h.handle({"set": {"idleSec": 3601}}); h.handle({"set": {"idleSec": True}}); assert h.state["idleSec"] == 0, "bad idleSec ignored"
    h.handle({"set": {"idleSec": 300}}); assert h.status()["settings"]["idleSec"] == 300

    entry = json.loads(json.dumps(h.status()["settings"]))  # as the popup writes it to shell.json and reads it back
    h2 = helper(tmp, {"settings": entry})
    assert h2.state["stored"] is not None and h2.kb.saves == 0 and not h2.adopt, "settings survive a restart, re-applied to RAM only"
    assert h2.lights() == h.lights() and h2.saved == h.saved

# nothing reaches the keyboard before init
h = kg.Helper()
h.kb = FakeKeyboard()
h.handle({"set": {"effect": 3}}); h.handle({"step": 1}); h.handle({"store": True})
assert h.kb.fd is None and h.kb.ram["effect"] == 6 and h.kb.saves == 0, "no init: hands off"

# malformed entries: ignored, never fatal
with tempfile.TemporaryDirectory() as tmp:
    for bad in ({"settings": [1, 2], "boards": [3]}, {"settings": "x", "boards": {"0102": "x"}}, [1], "x"):
        h = helper(tmp, bad)
        assert h.adopt is False and h.state["effect"] == 6 and h.user_boards == {}, bad

# keyboards that cannot (fully) be driven: say so, and send blocked ones nothing
with tempfile.TemporaryDirectory() as tmp:
    h = helper(tmp, protocol=0x000A)
    before = dict(h.kb.ram)
    h.handle({"set": {"effect": 3}}); h.handle({"step": 1}); h.handle({"store": True})
    st = h.status()
    assert st["blocked"] and "protocol 10" in st["warning"] and h.kb.ram == before and h.kb.saves == 0, "old firmware: hands off"
    h = helper(tmp, rgb=False)
    assert h.status()["blocked"] and "no RGB" in h.status()["warning"], "no rgb matrix channel"
    h = helper(tmp, keeps=False)
    assert not h.blocked and "did not keep" in h.status()["warning"], "change not kept: warn, keep going"
    h = helper(tmp, count=300)
    assert not h.blocked and "looks wrong" in h.status()["warning"] and len(h.effects) >= h.kb.ram["effect"] + 1
    h = helper(tmp)
    assert h.status()["warning"] == "" and not h.blocked

# why connect() found nothing: no access (no udev rule), or no answer (dongle/Bluetooth)
kb = kg.Keyboard()
real_candidates = kg.via_hidraw_candidates
with tempfile.TemporaryDirectory() as tmp:
    locked = os.path.join(tmp, "hidraw-locked")
    open(locked, "w").close(); os.chmod(locked, 0)
    kg.via_hidraw_candidates = lambda: iter([locked])
    if os.geteuid() != 0:  # root opens anything
        assert not kb.connect() and kb.why == kg.NO_ACCESS
    kg.via_hidraw_candidates = lambda: iter(["/dev/null"])  # a char device that never answers
    assert not kb.connect() and kb.why == kg.NO_ANSWER
    kg.via_hidraw_candidates = lambda: iter([])
    assert not kb.connect() and kb.why == kg.NOT_FOUND
kg.via_hidraw_candidates = real_candidates

# the real Keyboard class against a fake device: a socket pair passes whole 32/33-byte packets like hidraw
import socket
host, dev = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
kb = kg.Keyboard()
kb.fd = host.fileno()
dev.send(bytes([0x08, 3, 2, 99]) + bytes(28))          # a stale reply nobody asked for
dev.send(bytes([0x42]) + bytes(31))                    # and a stray report
import threading
def answer():
    req = dev.recv(64)
    dev.send(bytes([0x42]) + bytes(31))                # stray report first, then the real reply
    dev.send(req[1:4] + bytes([6]) + bytes(28))
threading.Thread(target=answer).start()
assert kb.get(kg.VAL_EFFECT)[0] == 6, "stale and stray packets are skipped"
def unhandled():
    req = dev.recv(64)
    dev.send(bytes([kg.CMD_UNHANDLED]) + req[2:33])         # QMK: first byte 0xFF, the rest of the request kept
threading.Thread(target=unhandled).start()
try:
    kb.get(kg.VAL_EFFECT)
    raise AssertionError("an unhandled command must raise Unsupported")
except kg.Unsupported:
    pass
dev.close()
try:
    kb.drain()
    raise AssertionError("an unplugged keyboard must raise")
except OSError:
    pass
host.close()

names, typing, color, model, note = kg.effect_list("0102", 23)
assert names[18] == "Reactive" and typing == [16, 18, 19, 20, 21, 22] and color == [1, 2, 3, 18, 19, 20, 22], "Q1 table"
names, typing, color, model, note = kg.effect_list("0102", 30)
assert names[18] == "Effect 18" and typing == [] and model == "" and "has 29" in note, "other firmware: numbers only"
assert kg.effect_list("ffff", 5)[0] == ["Off", "Effect 1", "Effect 2", "Effect 3", "Effect 4"], "unknown model"
# Keychron's builds add per-key and mixed RGB last; upstream builds of the same board do not
names, typing, color, model, note = kg.effect_list("0102", 25)
assert names[-2:] == ["Per-key RGB", "Mixed RGB"] and names[18] == "Reactive" and 24 not in color, "Q1, Keychron build"
names = kg.effect_list("0e21", 25)[0]
assert names[-1] == "Mixed RGB" and kg.effect_list("0e21", 23)[0][-1] == "Solid splash", "K2 HE, either build"
assert kg.effect_list("0102", 24)[3] == "", "one extra effect is other firmware, not Keychron's"
names = kg.effect_list("0551", 25, vid="362d")[0]
assert names[1] == "Solid color" and names[-1] == "Mixed RGB" and len(names) == 25, names
assert kg.effect_list("0551", 23, vid="362d")[0][-1] == "Solid splash", "Lemokey without Keychron's own effects"
assert kg.effect_list("0551", 40, vid="362d")[0][1] == "Effect 1", "a Lemokey whose count does not fit gets numbers"
assert kg.effect_list("0102", 25, vid="362d")[3] == "", "a Lemokey never takes a Keychron board's model name"
assert kg.effect_list("0551", 3, {"0551": {"model": "L5 HE", "effects": ["solid_color", "breathing"]}}, "362d")[3] == "L5 HE", \
    "a Lemokey from the boards setting"
assert kg.VENDOR_IDS.get("362d") == "Lemokey"

# your own keyboards (the "boards" setting): QMK names get labels, anything else shows as written
mine = kg.parse_boards({"FFFF": {"model": "My board", "effects": ["solid_color", "solid_splash", "Fireworks"]},
                        "0001": {"effects": ["x\u0007"]}, "nope": {"effects": ["solid_color"]}, "0002": [1]})
assert mine.keys() == {"ffff"}, "bad entries dropped"
names, typing, color, model, note = kg.effect_list("ffff", 4, mine)
assert names == ["Off", "Solid color", "Solid splash", "Fireworks"] and typing == [2] and color == [1, 2], names
assert model == "My board" and note == ""
assert "Your boards setting lists 3" in kg.effect_list("ffff", 9, mine)[4]
assert kg.parse_boards([1]) == {} and kg.parse_boards("x") == {} and kg.effect_list("0102", 23, {})[3] == "Q1V1 ISO"

# auto cycle: in order or at random, typing effects left out, steps not saved, your pick restarts the wait
with tempfile.TemporaryDirectory() as tmp:
    h = helper(tmp, {"settings": {"effect": 1, "cycle": "order", "cycleSec": 10}})
    assert h.state["cycle"] == "order" and h.saved["cycle"] == "order" and h.saved["cycleSec"] == 10
    assert not h.cycle_tick(100.0) and h.next_cycle == 110.0, "first tick only starts the wait"
    assert not h.cycle_tick(109.9) and h.wait(109.0) == 1.0 and h.wait(100.0) == 2.0, "sleeps until the step is due (max 2 s)"
    seen = []
    for t in range(110, 400, 10):
        assert h.cycle_tick(float(t)); seen.append(h.kb.ram["effect"])
    typing = set(h.typing_effects)
    assert seen[:3] == [2, 3, 4] and not typing & set(seen) and set(seen) == set(range(1, 23)) - typing, seen
    assert h.saved["effect"] == 1 and h.state["effect"] == seen[-1], "steps show on the keyboard, shell.json keeps your pick"
    h.handle({"set": {"effect": 5}})
    assert h.saved["effect"] == 5 and h.next_cycle is None, "your pick is saved and restarts the wait"
    h.handle({"set": {"cycle": "random"}})
    h.cycle_tick(1000.0)
    picks = []
    for t in range(1, 60):
        before = h.state["effect"]
        assert h.cycle_tick(1000.0 + 10 * t) and h.state["effect"] != before and h.state["effect"] not in typing
        picks.append(h.state["effect"])
    assert len(set(picks)) > 5, "random really varies"
    h.idle = True
    assert not h.cycle_tick(5000.0) and h.next_cycle is None, "no cycling while the lights are off for idle"
    h.idle = False
    h.handle({"set": {"cycle": "sideways", "cycleSec": 2}}); h.handle({"set": {"cycleSec": 4000}})
    assert h.state["cycle"] == "random" and h.state["cycleSec"] == 10, "bad cycle values ignored"
    h.handle({"set": {"cycle": "off"}})
    assert not h.cycle_tick(9000.0) and not h.cycle_tick(9999.0) and h.wait(9999.0) == 2.0

# edited by hand: `omarchy bar set ... speed 200` stores "200"; a value that makes no sense keeps the current one
with tempfile.TemporaryDirectory() as tmp:
    h = helper(tmp, {"settings": {"effect": 5, "speed": 113, "music": False}})
    h.handle({"init": {"settings": dict(h.saved, speed="200", music="true")}})
    assert h.state["speed"] == 200 and h.state["music"] is True and h.saved["speed"] == 200, "text numbers/booleans taken"
    h.handle({"init": {"settings": dict(h.saved, speed="fast", effect=999, idleSec=-1)}})
    assert h.state["speed"] == 200 and h.state["effect"] == 5 and h.state["idleSec"] == 120, "unusable values keep the current ones"

# resume: the keyboard reloaded its own look (V5: speed 178 for your 127); everything is written again
with tempfile.TemporaryDirectory() as tmp:
    h = helper(tmp, {"settings": {"effect": 20, "speed": 127}})
    h.kb.ram["speed"] = 178
    h.resumed()
    assert h.kb.ram["speed"] == 127 and h.state["speed"] == 127, "your speed back on the keyboard"
    h.handle({"read": True})
    assert h.state["speed"] == 127, "and not taken over as a Fn key change afterwards"
assert -1 < kg.suspended_for() < 10 ** 7, "seconds suspended since boot"
with tempfile.TemporaryDirectory() as tmp:
    h = kg.Helper(); h.kb = FakeKeyboard(); h.kb.ram["speed"] = 178
    h.resumed()
    assert h.kb.fd is None and h.kb.ram["speed"] == 178, "before init: the keyboard is not touched"
    h = helper(tmp, {"settings": {"speed": 127}})
    h.kb.ram["speed"], h.blocked = 178, True
    h.resumed()
    assert h.kb.ram["speed"] == 178, "blocked: Keybloom sends this keyboard nothing"
    h.blocked = False; h.kb.close = lambda: setattr(h.kb, "fd", None); h.kb.close()
    h.kb.connect = lambda: False
    h.resumed()
    assert h.kb.ram["speed"] == 178 and h.have == {}, "unplugged: nothing sent, and nothing assumed about it"

# {"read": true} (popup opened) takes over Fn key changes, but not the brightness the firmware rounds down
class Rounding(FakeKeyboard):
    def set(self, look, have):
        self.ram = dict(look, brightness=max(0, look["brightness"] - 1))  # Q1 v1: 143 reads back 142
        return dict(look)
with tempfile.TemporaryDirectory() as tmp:
    h = kg.Helper(); h.kb = Rounding()
    h.handle({"init": {"settings": {"effect": 20, "brightness": 143, "idleSec": 15}}})
    for _ in range(4):
        h.handle({"idle": True}); h.handle({"idle": False}); h.handle({"read": True})
    assert h.state["brightness"] == 143 and h.saved["brightness"] == 143, "no step lost per idle cycle"
    h.kb.ram["effect"] = 5; h.handle({"read": True})
    assert h.state["effect"] == 5 and h.state["brightness"] == 143, "Fn effect change taken, your brightness kept"
    h.kb.ram["brightness"] = 126; h.handle({"read": True})
    assert h.state["brightness"] == 126, "a Fn brightness step is taken over"
    h.kb.ram["brightness"] = 126 - kg.BRIGHTNESS_ROUNDING; h.handle({"read": True})
    assert h.state["brightness"] == 126, "up to BRIGHTNESS_ROUNDING lower is rounding"
    h.kb.ram["brightness"] = 126 - kg.BRIGHTNESS_ROUNDING - 1; h.handle({"read": True})
    assert h.state["brightness"] == 126 - kg.BRIGHTNESS_ROUNDING - 1, "one more is a change of yours"

# re-init while connected (boards edited in shell.json): names follow at once
with tempfile.TemporaryDirectory() as tmp:
    h = helper(tmp)
    h.handle({"init": {"settings": h.saved, "boards": {"0102": {"model": "Renamed", "effects": ["x"] * 22}}}})
    assert h.status()["model"] == "Renamed" and h.effects[1] == "x"

# every bar hands shell.json's settings over again after each write: the same settings change nothing,
# so auto cycle keeps the effect it shows and its wait
with tempfile.TemporaryDirectory() as tmp:
    h = helper(tmp, {"settings": {"effect": 1, "cycle": "order", "cycleSec": 10}})
    h.cycle_tick(100.0); h.cycle_tick(110.0)
    assert h.state["effect"] == 2 and h.saved["effect"] == 1
    h.handle({"init": {"settings": json.loads(json.dumps(h.saved))}})
    assert h.state["effect"] == 2 and h.kb.ram["effect"] == 2 and h.next_cycle == 120.0, "same settings: no reset"
    h.handle({"init": {"settings": dict(h.saved, speed=50)}})
    assert h.state["speed"] == 50 and h.state["effect"] == 1, "changed settings still apply"

# xfer: hidraw gives every open handle every reply; only the one echoing our request is ours
import socket
import threading


def answer(kb_end, replies):
    """The keyboard's side: read one request, then send `replies` (each a function of the request)."""
    req = kb_end.recv(64)[1:]
    for r in replies:
        kb_end.send(bytes(r(req)).ljust(32, b"\0"))


ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
kb = kg.Keyboard()
kb.fd = ours.fileno()
crossed = lambda req: [kg.CMD_GET, kg.CHANNEL_RGB_MATRIX, kg.VAL_EFFECT, 199, 0]  # another helper's get
right = lambda req: list(req[:3]) + [42, 7]
t = threading.Thread(target=answer, args=(theirs, [crossed, right])); t.start()
assert kb.get(kg.VAL_BRIGHTNESS) == bytes([42, 7]), "a reply to someone else's get is not ours"
t.join()
t = threading.Thread(target=answer, args=(theirs, [lambda req: [kg.CMD_SET, kg.CHANNEL_RGB_MATRIX, kg.VAL_SPEED, 1],
                                                    lambda req: list(req[:4])]))
t.start()
assert kb.xfer([kg.CMD_SET, kg.CHANNEL_RGB_MATRIX, kg.VAL_EFFECT, 5])[:4] == bytes([7, 3, 2, 5])
t.join()
t = threading.Thread(target=answer, args=(theirs, [lambda req: [kg.CMD_PROTOCOL, 0, 12]])); t.start()
assert kb.xfer([kg.CMD_PROTOCOL])[2] == 12, "the protocol reply echoes only the command id"
t.join()

# effect switches on a board that reloads its own speed and color a frame later (Keychron V5, 3434:0351)
class V5(kg.Keyboard):
    """The RGB matrix in RAM, at the wire: CMD_SET/CMD_GET on channel 3, the V5's reload included."""
    def __init__(self):
        super().__init__()
        self.ram = {kg.VAL_BRIGHTNESS: [200], kg.VAL_EFFECT: [20], kg.VAL_SPEED: [127], kg.VAL_COLOR: [0, 255]}
        self.sent, self.reload_due = [], None
    def xfer(self, payload):
        now = time.monotonic()
        if self.reload_due and now >= self.reload_due:
            self.ram[kg.VAL_SPEED], self.ram[kg.VAL_COLOR], self.reload_due = [178], [234, 255], None
        cmd, _, vid, *val = payload
        if cmd == kg.CMD_SET:
            self.sent.append((vid, *val))
            self.ram[vid] = [min(val[0], 22)] if vid == kg.VAL_EFFECT else list(val)
            if vid == kg.VAL_EFFECT:
                self.reload_due = now + 0.02
        return bytes(payload[:3] + self.ram[vid] + [0]) if cmd == kg.CMD_GET else bytes(payload)

import time
v5 = V5()
look = v5.read()
assert v5.count_effects(look) == (23, 20), "count and the effect put back"
assert v5.sent[0] == (kg.VAL_BRIGHTNESS, 0) and (kg.VAL_EFFECT, 1) in v5.sent, "probe in the dark, then one black frame"
assert v5.sent[-1] == (kg.VAL_BRIGHTNESS, 200), "brightness comes back last"
time.sleep(0.03); v5.xfer([kg.CMD_GET, 3, 1])
assert v5.read() == look, "speed and color survive the probe's reload"
have = v5.set(dict(look, effect=5), look)
time.sleep(0.03)
assert v5.read() == dict(look, effect=5), "and a plain switch: the unchanged speed and color are written after it"
v5.sent = []
v5.set(dict(have, speed=10), have)
assert v5.sent == [(kg.VAL_SPEED, 10)], "no switch: only what differs"
class Gone(V5):
    def get(self, value_id):
        raise OSError("keyboard gone")
g = Gone()
try:
    g.count_effects(look)
except OSError:
    pass
assert g.ram[kg.VAL_BRIGHTNESS] == [200] and g.ram[kg.VAL_EFFECT] == [20], "an error mid-probe never leaves it dark"
class Storing(V5):
    """Store on keyboard: CMD_SAVE writes whatever RAM holds at that moment."""
    def xfer(self, payload):
        if payload[0] == kg.CMD_SAVE:
            super().xfer([kg.CMD_GET, kg.CHANNEL_RGB_MATRIX, kg.VAL_EFFECT])  # a frame on: a due reload lands
            self.flash = {vid: list(v) for vid, v in self.ram.items()}
            return bytes(payload)
        return super().xfer(payload)
st = Storing()
look = st.read()
st.set(dict(look, effect=5), look)
time.sleep(0.03)
st.save()
assert st.flash[kg.VAL_SPEED] == [127] and st.flash[kg.VAL_COLOR] == [0, 255] and st.flash[kg.VAL_EFFECT] == [5], \
    "Store right after a switch saves your speed and color, not the firmware's"

# the light bar is found by its values: a board without one answers "unhandled", or echoes channel 6 with zeros
def channel6(values):
    """Replies to one GET on channel 6: the value id echoed, then `values[id]` (two bytes), as the firmware does."""
    return lambda req: list(req[:3]) + list(values.get(req[2], (0, 0)))
q1 = {}                                                       # Keychron Q1 v1: every value zero, echoed
l5 = {kg.VAL_BRIGHTNESS: (200, 0), kg.VAL_EFFECT: (0, 0)}     # a light bar switched off still has a brightness
l5_on = {kg.VAL_BRIGHTNESS: (200, 0), kg.VAL_EFFECT: (3, 0), kg.VAL_SPEED: (128, 0), kg.VAL_COLOR: (10, 255)}
for values, expect in ((q1, None), (l5, 0), (l5_on, 3)):
    def board(values=values):
        for _ in range(4):
            answer(theirs, [channel6(values)])
    t = threading.Thread(target=board); t.start()
    assert kb.decor_effect() == expect, (values, expect)
    t.join()
t = threading.Thread(target=answer, args=(theirs, [lambda req: [kg.CMD_UNHANDLED] + list(req[1:])])); t.start()
assert kb.decor_effect() is None, "no channel 6 at all"
t.join()
kb.fd = None
ours.close(); theirs.close()

# one helper per bar (one bar per monitor): one leads and drives the keyboard, the others follow it, and a
# follower takes the lead when the leader's bar goes away
import select
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
NO_KEYBOARD = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('kb', sys.argv[1]); "
               "kb = importlib.util.module_from_spec(spec); spec.loader.exec_module(kb); "
               "kb.Keyboard.connect = lambda self: setattr(self, 'why', kb.NOT_FOUND) or False; kb.serve()")


def start(run):
    p = subprocess.Popen([sys.executable, "-I", "-c", NO_KEYBOARD, os.path.join(HERE, "keybloom.py")],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=dict(os.environ, XDG_RUNTIME_DIR=run))
    p.buf = b""
    return p


def tell(p, cmd):
    p.stdin.write((json.dumps(cmd) + "\n").encode()); p.stdin.flush()


def hear(p, want, timeout=5.0):
    """Status lines from `p` until one passes `want`."""
    deadline = time.monotonic() + timeout
    while True:
        while b"\n" in p.buf:
            line, p.buf = p.buf.split(b"\n", 1)
            st = json.loads(line)
            if want(st):
                return st
        left = deadline - time.monotonic()
        assert left > 0 and select.select([p.stdout], [], [], left)[0], "no such status"
        chunk = os.read(p.stdout.fileno(), 65536)  # not readline: what it buffers, select would not see
        assert chunk, "helper exited"
        p.buf += chunk


with tempfile.TemporaryDirectory() as run:
    os.chmod(run, 0o700)
    bars = [start(run) for _ in range(3)]
    mine = {"0102": {"model": "My board", "effects": ["Off", "Mine"]}}  # your boards setting
    try:
        for p in bars:
            time.sleep(0.2)
            tell(p, {"init": {"settings": {"speed": 100, "idleSec": 60, "boards": mine}, "boards": mine}})
            hear(p, lambda st: st["state"]["speed"] == 100)
        tell(bars[2], {"set": {"speed": 77}})
        for p in bars:
            hear(p, lambda st: st["state"]["speed"] == 77 and st["settings"]["speed"] == 77)  # every bar hears it
        tell(bars[1], {"set": {"idleSec": 30}})
        for p in bars:
            hear(p, lambda st: st["state"]["idleSec"] == 30 and st["state"]["speed"] == 77)  # one state, not three
        tell(bars[2], {"init": {"settings": {"speed": 77, "idleSec": 30, "boards": mine}, "boards": mine}})  # bar 3 rereads shell.json
        bars[0].stdin.close()  # the leader's bar goes away (monitor unplugged)
        bars[0].wait(5)
        time.sleep(0.5)
        tell(bars[1], {"set": {"speed": 12}})
        for p in bars[1:]:
            hear(p, lambda st: st["state"]["speed"] == 12 and st["state"]["idleSec"] == 30  # a follower took the lead
                 and st["settings"].get("boards") == mine)  # and kept your boards
        assert all(p.poll() is None for p in bars[1:])
    finally:
        for p in bars:
            if p.stdin and not p.stdin.closed:
                p.stdin.close()
        for p in bars:
            p.wait(5)
            p.stdout.close()

# the leader notices a suspend: suspended_for() jumps by 50 s at its second wake, so resumed() runs once
RESUMING = NO_KEYBOARD.replace("kb.serve()", "t = iter([0.0, 0.0, 0.0] + [50.0] * 9999); kb.suspended_for = lambda: next(t); "
                               "kb.Helper.resumed = lambda self: print('resumed', file=sys.stderr, flush=True); kb.serve()")
with tempfile.TemporaryDirectory() as run:
    os.chmod(run, 0o700)
    p = subprocess.Popen([sys.executable, "-I", "-c", RESUMING, os.path.join(HERE, "keybloom.py")], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ, XDG_RUNTIME_DIR=run))
    p.buf = b""
    try:
        tell(p, {"init": {"settings": {"speed": 100}}}); hear(p, lambda st: st["state"]["speed"] == 100)
        for speed in (101, 102, 103):
            tell(p, {"set": {"speed": speed}}); hear(p, lambda st, v=speed: st["state"]["speed"] == v)
    finally:
        p.stdin.close(); p.wait(5)
    err = p.stderr.read().decode(); p.stdout.close(); p.stderr.close()
    assert err.count("resumed") == 1, f"resumed() once after the suspend, never without one: {err!r}"

# commands from the bar and the other helpers: one JSON object per line, anything else dropped
r, w = os.pipe()
lines = kg.Lines(r)
os.write(w, b'{"a": 1}\nnot json\n[1, 2]\n{"b"')
assert lines.read() == [{"a": 1}], "bad JSON and non-objects are dropped"
os.write(w, b': 2}\n')
assert lines.read() == [{"b": 2}], "a line split across reads is joined"
for _ in range(40):
    os.write(w, b"x" * 4096); lines.read()
assert len(lines.buf) <= 65536, "a runaway line without newline is capped, not buffered forever"
os.close(w)
assert lines.read() is None, "closed: None"
os.close(r)

# the lock and socket live only in a runtime dir that is yours alone; the socket is yours alone too
with tempfile.TemporaryDirectory() as run:
    env = os.environ.get("XDG_RUNTIME_DIR")
    try:
        os.environ["XDG_RUNTIME_DIR"] = run
        os.chmod(run, 0o755); assert kg.runtime_paths() is None, "others can read the dir: run alone"
        os.environ["XDG_RUNTIME_DIR"] = ""; assert kg.runtime_paths() is None
        os.environ["XDG_RUNTIME_DIR"] = run; os.chmod(run, 0o700)
        lock_path, sock_path = kg.runtime_paths()
        open(sock_path, "w").close()  # left over from a helper that died
        first = kg.take_lead(lock_path, sock_path)
        assert first and os.stat(sock_path).st_mode & 0o777 == 0o600, "the socket is private"
        assert kg.take_lead(lock_path, sock_path) is None, "one leader at a time"
        os.close(first[0]); first[1].close()
        again = kg.take_lead(lock_path, sock_path); assert again, "the lock is free again once the leader is gone"
        os.close(again[0]); again[1].close()
    finally:
        if env is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = env

# the theme's keyboard.rgb: one small regular file of yours holding RRGGBB, nothing else is read
import types
with tempfile.TemporaryDirectory() as home:
    real_pwd = kg.pwd
    kg.pwd = types.SimpleNamespace(getpwuid=lambda uid: types.SimpleNamespace(pw_dir=home))
    try:
        assert kg.read_theme_color() is None, "no theme file: None"
        d = os.path.join(home, ".local/state/omarchy/current/theme"); os.makedirs(d)
        path = os.path.join(d, "keyboard.rgb")
        for content, want in ((b"#A0B1C2\n", "a0b1c2"), (b"zzzzzz", ValueError), (b"a" * 65, PermissionError)):
            with open(path, "wb") as f:
                f.write(content)
            try:
                got = kg.read_theme_color()
            except (ValueError, PermissionError) as e:
                got = type(e)
            assert got == want, (content, got)
        os.unlink(path)
        with open(os.path.join(home, "other"), "w") as f:
            f.write("ffffff")
        os.symlink(os.path.join(home, "other"), path)
        try:
            kg.read_theme_color(); assert False, "a symlink is not followed"
        except OSError:
            pass
    finally:
        kg.pwd = real_pwd

# theme colors on LEDs: grays untouched, colors full, green-cyan pulled back to green
assert kg.vivid("808080") == "808080" and kg.vivid("ff0000") == "ff0000"
assert kg.vivid("4080c0")[4:] == "ff", "a color goes to full value"
import colorsys
assert colorsys.rgb_to_hsv(*(int(kg.vivid("00ffc0")[i:i + 2], 16) / 255 for i in (0, 2, 4)))[0] * 360 < 140

# music: loudness from 16-bit samples; a sample split across reads is kept, the end of pw-record stops it
import array
r, w = os.pipe(); os.set_blocking(r, False)
m = kg.Music(); m.proc = types.SimpleNamespace(stdout=types.SimpleNamespace(fileno=lambda: r))
os.write(w, array.array("h", [0] * 100).tobytes()); m.feed()
assert m.level == 0.0 and m.sound_at == 0.0, "silence: nothing playing"
os.write(w, array.array("h", [8000, -8000] * 200).tobytes() + b"\x01"); m.feed()
assert m.level > 0.5 and m.sound_at > 0 and m.rest == b"\x01", "loud: level up, odd byte kept"
os.write(w, array.array("h", [0] * 400).tobytes()); m.feed()
assert 0 < m.level < 1.0, "quiet again: the level falls off, not at once"
m.stop = lambda: setattr(m, "proc", None)
os.close(w); m.feed()
assert m.proc is None and m.error == "pw-record stopped"
os.close(r)

print("ok")


# the light bar ("decorate light", VIA channel 6)
with tempfile.TemporaryDirectory() as tmp:
    h = helper(tmp)
    assert not h.status()["lightBar"]["present"], "no light bar: the popup shows no switch"
    h.handle({"set": {"lightBar": "off"}}); assert h.kb.decor is None and h.kb.decor_saves == 0

    h = helper(tmp, decor=4)
    assert h.status()["lightBar"] == {"present": True, "effect": 4} and h.kb.decor == 4, "left alone until switched"
    h.handle({"idle": True}); assert h.kb.decor == 4, "not switched by you: idle leaves it alone too"
    h.handle({"idle": False})
    h.handle({"set": {"lightBar": "off"}}); assert h.kb.decor == 0 and h.saved["lightBar"] == "off"
    assert h.saved["lightBarEffect"] == 4 and h.kb.decor_saves == 0, "RAM only"
    h.handle({"set": {"lightBar": "on"}}); assert h.kb.decor == 4, "on brings back the effect it had"
    h.handle({"set": {"idleSec": 60}}); h.handle({"idle": True}); assert h.kb.decor == 0, "dark while idle"
    h.handle({"idle": False}); assert h.kb.decor == 4
    h.handle({"set": {"lightBar": "off"}})
    assert not h.status()["storedMatches"]
    h.handle({"store": True}); assert h.kb.decor_saves == 1 and h.saved["lightBarStored"] == 0
    assert h.status()["storedMatches"]
    h.handle({"store": True}); assert h.kb.decor_saves == 1, "stored already: no second flash write"

    h2 = helper(tmp, {"settings": h.saved}, decor=4)
    assert h2.kb.decor == 0, "a replug (or restart) puts your light bar setting back"
    h2.handle({"set": {"lightBar": "on"}}); assert h2.kb.decor == 4

    h = helper(tmp, {"settings": {"lightBar": "bogus", "lightBarEffect": 0}}, decor=2)
    assert h.state["decor"] is None and h.kb.decor == 2, "bad values are ignored"

print("light bar ok")
