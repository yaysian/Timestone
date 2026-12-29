#!/usr/bin/env python3
"""Prints what a .tsr file says about its recorder's controller and about what
both characters were doing (doc/replays.md, "For looking into eaten inputs").

    python3 tools/replay_details.py game.tsr [first frame] [last frame]
"""
from pathlib import Path
import re
import struct
import sys

HEADER = 384
SENT, STATE, SETUP = 9, 10, 11
DIRECTIONS = {0: "5", 1: "6", 2: "4", 4: "8", 5: "9", 6: "7", 8: "2", 9: "3", 10: "1"}
BUTTONS = ((0x10, "L"), (0x20, "M"), (0x40, "H"), (0x80, "S"), (0x100, "A1"), (0x200, "A2"))
APIS = ("unknown API", "XInput", "DirectInput")
CONNECTIONS = ("connection unknown", "USB", "Bluetooth", "wireless")


def character_names():
    """The launcher's list, which a replay's team numbers go by."""
    source = Path(__file__).resolve().parents[1] / "UMVC3Hook/code/LaunchMenu.cpp"
    try:
        table = re.search(r"kCharNames\[\] = \{(.*?)\n\};", source.read_text(), re.S).group(1)
    except (OSError, AttributeError):
        return []
    return re.findall(r'"([^"]*)"', table)


class Reader:
    def __init__(self, data, packed):
        self.data, self.packed, self.at = data, packed, 0

    def byte(self):
        self.at += 1
        return self.data[self.at - 1]

    def num(self):
        if not self.packed:
            self.at += 4
            return struct.unpack_from("<I", self.data, self.at - 4)[0]
        value = shift = 0
        while True:
            byte = self.byte()
            value |= (byte & 0x7F) << shift
            shift += 7
            if byte < 0x80:
                return value & 0xFFFFFFFF

    def more(self):
        return self.at < len(self.data)


def input_text(value):
    """An input as numpad notation (from the left side's view of the stick)."""
    direction = value & 0xF
    text = DIRECTIONS.get(direction, "")
    if not text:  # opposite directions together
        text = "[" + "+".join(n for b, n in ((4, "up"), (8, "down"), (2, "left"), (1, "right"))
                              if direction & b) + "]"
    buttons = [name for bit, name in BUTTONS if value & bit]
    rest = value & 0xFFFFFF & ~0x3FF
    if rest:
        buttons.append(f"0x{rest:X}")
    return " ".join([text] + buttons)


def read(data):
    if data[:4] != b"TSRP" or len(data) < HEADER:
        raise ValueError("not a Timestone replay")
    header_size, flags = struct.unpack_from("<HI", data, 6)
    packed = bool(flags & 1)
    replay = {"names": [data[182 + i * 48:230 + i * 48].split(b"\0")[0].decode("utf8", "replace")
                        for i in range(2)],
              "build": data[12:36].split(b"\0")[0].decode("latin1"), "side": data[84],
              "teams": [struct.unpack_from("<3i", data, 90 + i * 12) for i in range(2)],
              "inputs": [], "sent": [], "states": [], "setups": [], "bytes": {}}
    sent_frame = state_frame = 0
    state = {"member": [-1, -1], "action": [-1, -1], "status": [0, 0], "p1_left": True}
    at = header_size
    while len(data) - at >= 5:
        kind, size = data[at], struct.unpack_from("<I", data, at + 1)[0]
        if size > len(data) - at - 5:
            break  # cut off mid-chunk
        chunk = Reader(data[at + 5:at + 5 + size], packed)
        replay["bytes"][kind] = replay["bytes"].get(kind, 0) + 5 + size
        at += 5 + size
        if kind == 1:
            chunk.num()
            count = chunk.num()
            while count > 0:
                run = chunk.num()
                replay["inputs"] += [(chunk.num(), chunk.num())] * run
                count -= run
        elif kind == SENT:
            while chunk.more():
                sent_frame += chunk.num()
                replay["sent"].append((sent_frame, chunk.num()))
        elif kind == STATE:
            while chunk.more():
                state_frame += chunk.num()
                changed = chunk.byte()
                state = {k: list(v) if isinstance(v, list) else v for k, v in state.items()}
                for i in range(2):
                    if changed & 1 << i * 3:
                        state["member"][i] = chunk.num() - 1
                    if changed & 2 << i * 3:
                        state["action"][i] = chunk.num() - 1
                    if changed & 4 << i * 3:
                        state["status"][i] = chunk.num()
                if changed & 0x40:
                    state["p1_left"] = not state["p1_left"]
                replay["states"].append((state_frame, state))
        elif kind == SETUP:
            setup = {"frame": chunk.num(), "delay": chunk.byte(), "pads": []}
            flags_ = chunk.byte()
            setup["slice"], setup["simple"] = bool(flags_ & 1), bool(flags_ & 2)
            setup["late_ms"] = chunk.byte()
            for _ in range(chunk.byte()):
                pad = dict(zip(("slot", "api", "connection", "ignored"),
                               (chunk.byte() for _ in range(4))))
                pad["id"] = f"{chunk.num():04X}:{chunk.num():04X}"
                pad["trigger"], pad["stick"] = chunk.byte(), chunk.num()
                length = chunk.byte()
                pad["name"] = bytes(chunk.byte() for _ in range(length)).decode("utf8", "replace")
                setup["pads"].append(pad)
            setup["pad_bindings"] = [chunk.num() for _ in range(chunk.byte())]
            setup["keys"] = [(chunk.byte(), chunk.num()) for _ in range(chunk.byte())]
            replay["setups"].append(setup)
    return replay


def status_text(status):
    words = [w for b, w in ((1, "airborne"), (2, "HITSTUN"), (4, "BLOCKSTUN")) if status & b]
    if status >> 3:
        words.append(f"damage state {status >> 3}")
    return ", ".join(words) or "free"


def lines(replay):
    """(frame, text) for everything there is to say, in order."""
    side = replay["side"] & 1
    inputs = replay["inputs"]
    for setup in replay["setups"]:
        yield setup["frame"], (f"setup: delay {setup['delay']}, late reads after {setup['late_ms']} ms"
                               f"{' are played back' if setup['slice'] else ''}"
                               f"{', simple mode' if setup['simple'] else ''}")
        for pad in setup["pads"] or [None]:
            yield setup["frame"], "  no controller" if pad is None else (
                f"  controller in slot {pad['slot']}: {pad['name'] or 'unnamed'} {pad['id']}, "
                f"{APIS[pad['api']] if pad['api'] < 3 else '?'}, "
                f"{CONNECTIONS[pad['connection']] if pad['connection'] < 4 else '?'}"
                f"{' (a copy, not read)' if pad['ignored'] else ''}")
    for frame, sent in replay["sent"]:
        if sent == 0:
            text = "controller: not read"
        elif sent == 1:
            text = "controller: the same as played"
        else:
            played = input_text(inputs[frame][side]) if frame < len(inputs) else "?"
            text = f"controller SENT {input_text(sent - 2)}, played {played}"
        yield frame, text
    names = character_names()

    def out(state, i):
        member = state["member"][i]
        if not 0 <= member < 3:
            return "nobody"
        number = replay["teams"][i][member]
        return names[number] if 0 <= number < len(names) else f"character {number}"

    before = None
    for frame, state in replay["states"]:
        if before is None or state["p1_left"] != before["p1_left"]:
            yield frame, f"P1 is on the {'left' if state['p1_left'] else 'right'}"
        for i in range(2):
            if before is None or any(state[k][i] != before[k][i]
                                     for k in ("member", "action", "status")):
                yield frame, (f"P{i + 1} {out(state, i)}: action "
                              f"0x{state['action'][i] & 0xFFFFFFFF:X}, {status_text(state['status'][i])}")
        before = state
    for i in range(2):
        for frame in range(len(inputs)):
            if frame == 0 or inputs[frame][i] != inputs[frame - 1][i]:
                yield frame, f"P{i + 1} input {input_text(inputs[frame][i])}"


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    with open(sys.argv[1], "rb") as file:
        replay = read(file.read())
    first = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    last = int(sys.argv[3]) if len(sys.argv) > 3 else 1 << 30
    print(f"{replay['names'][0]} vs {replay['names'][1]}, {len(replay['inputs'])} frames, "
          f"recorded by P{replay['side'] + 1} on {replay['build']}")
    print("bytes: " + ", ".join(f"{name} {replay['bytes'].get(kind, 0)}" for kind, name in
                                ((1, "inputs"), (SENT, "controller"), (STATE, "characters"),
                                 (SETUP, "setup"))))
    if not (replay["sent"] or replay["states"] or replay["setups"]):
        print("no controller or character data: recorded by a build without it")
    for frame, text in sorted(lines(replay), key=lambda line: line[0]):
        if first <= frame <= last:
            print(f"{frame:6} {frame // 60 // 60}:{frame / 60 % 60:05.2f}  {text}")


if __name__ == "__main__":
    main()
