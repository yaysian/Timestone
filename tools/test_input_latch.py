"""Sub-frame input latching keeps every press and release between two reads."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HARNESS = r'''
#include <cassert>
#include <cstdint>
#include <initializer_list>
#include <cstring>
#include "input_latch_logic.h"
using namespace InputLatchLogic;

// One XInput frame: the poller's samples (1 ms apart), then the game's read.
struct XPad {
    uint64_t window = EmptyWindow;
    DpadRuns runs;
    uint16_t tapped = 0;
    uint16_t shown = 0;
    bool first = true;
    uint16_t Read(std::initializer_list<uint16_t> between, uint16_t now) {
        for (uint16_t b : between) {
            window = Merge(window, b, 0, 0);
            tapped |= runs.Sample(b);
        }
        uint64_t sampled = window;
        window = Sample(now, 0, 0);
        const uint16_t taps = tapped;
        tapped = 0;
        if (first) { first = false; return shown = now; }
        XWindow w = Unpack(Merge(sampled, now, 0, 0));
        return shown = ResolveOpposites(ReportXButtons(shown, w.anyDown, taps, now), now);
    }
};

int main() {
    // Identity and packing.
    static_assert(Unpack(EmptyWindow).allDown == 0xFFFF && Unpack(EmptyWindow).minLeft == 0xFF);
    static_assert(Merge(EmptyWindow, 0x1234, 7, 9) == Sample(0x1234, 7, 9));

    // Near-cutoff hitches observed in the bucket. Coarse wall-clock ticks
    // could round either interval up to 200 ms, losing the entire window.
    // On the precise clock both keep their window; 200 ms without a read does not.
    static_assert(ContinueWindow(1000, 1194.9) && ContinueWindow(1000, 1199.8));
    static_assert(!ContinueWindow(1000, 1200) && !ContinueWindow(1000, 1600) && !ContinueWindow(1000, 900));
    {
        XPad dash;
        dash.Read({}, 0);
        assert(dash.Read({4, 0}, 8) == 8);
        assert(dash.Read({}, 8) == 8);
        dash.Read({}, 0);
        assert(dash.Read({8, 0}, 6) == 6);
        dash.Read({}, 0);
        assert(dash.Read({4, 0x1000, 0}, 10) == 0x100A);
        assert(dash.Read({}, 12) == 12); // both genuinely held
        dash.Read({}, 0);
        // Left and right both blipped, neutral at the read: the D-pad is one
        // lever, so neither is shown (and a one-sample blip is not a tap).
        assert(dash.Read({4, 0, 8}, 0) == 0);
        dash.Read({}, 0);
        assert(dash.Read({1, 0}, 2) == 2); // an up blip against held down: down
        dash.Read({}, 0);
        assert(dash.Read({2, 0}, 1) == 1);
        dash.Read({}, 0);
        assert(dash.Read({1, 0, 4, 0}, 10) == 10); // both axes at once
        dash.Read({}, 0);
        // Up passed through on the way to Right: not a tap (one sample), and a
        // tap on the other axis than the one held at the read is dropped.
        assert(dash.Read({1, 0}, 8) == 8);
        dash.Read({}, 0);
        assert(dash.Read({1, 1, 1, 1, 0}, 2) == 2);  // a 4 ms Up tap against held Down: Down
        dash.Read({}, 0);
        assert(dash.Read({2, 2, 2, 2, 0}, 1) == 2);  // a 4 ms Down tap before Up held: super jump
        assert(dash.Read({}, 1) == 1);
    }
    {   // DirectInput: buttons 0..3 are up, right, down, left; 4 is an attack.
        const auto maskOf = [](uint32_t b) {
            return (b & 1 ? 0x10u : 0) | (b & 2 ? 0x20u : 0) | (b & 4 ? 0x40u : 0) | (b & 8 ? 0x80u : 0) |
                   (b & 16 ? 0x1000u : 0);
        };
        assert(DropOpposedTaps(8 | 2, 2, maskOf) == 2);            // left tap, right held
        assert(DropOpposedTaps(1 | 4, 4, maskOf) == 4);            // up tap, down held
        assert(DropOpposedTaps(8 | 16 | 2, 2, maskOf) == (16 | 2)); // the attack tapped with it stays
        assert(DropOpposedTaps(8 | 2, 0, maskOf) == (8 | 2));      // neither held: untouched
        assert(DropOpposedTaps(8 | 2, 8 | 2, maskOf) == (8 | 2));  // both held: untouched
        assert(DropOpposedTaps(1 | 2, 2, maskOf) == (1 | 2));      // up tap, right held: a diagonal
    }
    {   // DirectInput hat and axes: D-pad up 0x10, right 0x20, down 0x40, left 0x80.
        assert(KeepDirections(0, 0x10, 0) == 0x10);          // an up tap between two reads
        assert(KeepDirections(0x10, 0x10, 0) == 0);          // shown before: it is let go
        assert(KeepDirections(0, 0x10, 0x10) == 0);          // still held: the read has it
        assert(KeepDirections(0, 0x80, 0x20) == 0);          // left tap, right held: dropped
        assert(KeepDirections(0, 0x10, 0x40) == 0);          // up tap, down held: dropped
        assert(KeepDirections(0, 0x10, 0x20) == 0x10);       // up tap, right held: a diagonal
        assert(KeepDirections(0, 0x20 | 0x80, 0) == 0xA0);   // both tapped, neither held
        assert(KeepDirections(0x20, 0x20 | 0x40, 0x20) == 0x40); // down tapped while right stays
        assert(KeepDirections(0, 0x10000 | 0x20000, 0) == 0); // the left stick is not latched
        assert(KeepDirections(0, 0x1000 | 0x10, 0) == 0x10);  // nor anything but the D-pad
        // DirectInput D-pad by the XInput rule (ReportDiDpad): `tapped` holds
        // only taps of DpadTapSamples ms or longer, so a shorter blip is absent.
        static_assert(DiDpadToX(0x10) == 0x1 && DiDpadToX(0x40) == 0x2 &&
                      DiDpadToX(0x80) == 0x4 && DiDpadToX(0x20) == 0x8);
        static_assert(XDpadToDi(DiDpadToX(0xF0)) == 0xF0);
        static_assert(ReportDiDpad(0x20, 0, 0x20) == 0x20);        // Right held, short Up blip: Right
        static_assert(ReportDiDpad(0x80, 0, 0x80) == 0x80);        // Left held, short Up blip: Left
        static_assert(ReportDiDpad(0, 0x10, 0x20) == 0x20);        // lever through Up to Right: Right
        static_assert(ReportDiDpad(0x80, 0x10, 0x80) == 0x90);     // Left, Up tap, Left: back jump
        static_assert(ReportDiDpad(0, 0x40, 0x10) == 0x40);        // Down tap, Up held: Down first
        static_assert(ReportDiDpad(0x40, 0, 0x10) == 0x10);        // ... then Up: a super jump
        static_assert(ReportDiDpad(0, 0x10, 0x40) == 0x40);        // Up tap, Down held: Down wins
        static_assert(ReportDiDpad(0, 0x10, 0) == 0x10);           // Up tap at neutral: shown
        static_assert(ReportDiDpad(0, 0x10, 0x1000) == 0x1010);    // other bits kept as decoded
        static_assert(ReportDiDpad(0, 0, 0x10000) == 0x10000);     // the left stick is not touched
    }
    {   // The left stick, counted only: up 0x10000, right 0x20000, down 0x40000, left 0x80000.
        const auto taps = [](uint32_t before, uint32_t previous, uint32_t any, uint32_t current) {
            const StickTaps t = MissedStick(before, previous, any, current);
            return t.missed | uint64_t(t.afterOpposite) << 32;
        };
        assert(taps(0, 0, 0x10000, 0) == 0x10000);                 // a flick from rest
        assert(taps(0, 0, 0x10000, 0x10000) == 0);                 // still held: the read has it
        assert(taps(0, 0x10000, 0x10000, 0) == 0);                 // shown before
        assert(taps(0, 0x20000, 0x20000 | 0x80000, 0) == (0x80000 | uint64_t(0x80000) << 32)); // right let go, left
        assert(taps(0x20000, 0, 0x80000, 0) == (0x80000 | uint64_t(0x80000) << 32)); // ...a window later
        assert(taps(0x20000, 0, 0x10000, 0) == 0x10000);           // up after right is no swing
        assert(taps(0, 0, 0x80, 0) == 0);                          // only the stick
    }
    {   // Keyboard: W S A D.
        const DirectionKeys wasd{{'W', 'S', 'A', 'D'}};
        const Keys a = Keys::Bit('A'), d = Keys::Bit('D'), w = Keys::Bit('W'), s = Keys::Bit('S'), j = Keys::Bit('J');
        const auto same = [](const Keys& x, const Keys& y) { return !memcmp(x.w, y.w, sizeof(x.w)); };
        assert(same(ResolveOpposites(a | d | j, d, wasd), d | j));  // left tap, right held
        assert(same(ResolveOpposites(w | s, s, wasd), s));          // up tap, down held
        assert(same(ResolveOpposites(a | d, a | d, wasd), a | d));  // both held
        assert(same(ResolveOpposites(a | d, Keys{}, wasd), a | d)); // neither held
        assert(same(ResolveOpposites(a | d, d, DirectionKeys{}), a | d)); // bindings not known yet
    }

    XPad pad;
    assert(pad.Read({}, 0) == 0);
    // A tap that starts and ends between two reads is shown for one frame.
    assert(pad.Read({0x1000, 0x1000, 0}, 0) == 0x1000);
    assert(pad.Read({}, 0) == 0);
    // A held button is untouched.
    assert(pad.Read({0x2000}, 0x2000) == 0x2000);
    assert(pad.Read({0x2000}, 0x2000) == 0x2000);
    // Released and pressed again between reads: stays down (switch bounce).
    assert(pad.Read({0x2000, 0, 0x2000}, 0x2000) == 0x2000);
    assert(pad.Read({}, 0x2000) == 0x2000);
    static_assert(Merged<uint16_t>(0x2000, 0, 0x2000) == 0x2000 && Merged<uint16_t>(0x2000, 0x2000, 0x2000) == 0);
    {   // A bounce (down, up, down) with a read at any point of it is one press.
        XPad a; a.Read({}, 0);
        assert(a.Read({0x1000}, 0x1000) == 0x1000);         // read in the first contact
        assert(a.Read({0, 0x1000}, 0x1000) == 0x1000);
        XPad b; b.Read({}, 0);
        assert(b.Read({0x1000, 0}, 0) == 0x1000);           // read in the gap
        assert(b.Read({0x1000}, 0x1000) == 0x1000);
    }
    // A release that is still released is shown immediately.
    assert(pad.Read({0}, 0) == 0);
    // Two taps in different buttons inside one window arrive together.
    assert(pad.Read({0x0100, 0, 0x0200, 0}, 0) == 0x0300);
    assert(pad.Read({}, 0) == 0);
    // Without any pulse the read state is reported unchanged.
    assert(pad.Read({0x4000}, 0x4000) == 0x4000);
    assert(pad.Read({0x4000, 0x4000}, 0) == 0);

    // D-pad (Up 1, Down 2, Left 4, Right 8): never a direction that wasn't held,
    // and a tap counts only after DpadTapSamples (3) samples.
    {
        XPad d; d.Read({}, 0);
        // Lever through Up into Right before the read: Right, not Up+Right (8 -> 9).
        assert(d.Read({0x1, 0x1, 0x1, 0x1, 0x9, 0x8, 0x8}, 0x8) == 0x8);
        assert(d.Read({0x8}, 0) == 0);
        // Up held, spring overshoot into Down for 1 ms, back to Up: still Up.
        assert(d.Read({0x1}, 0x1) == 0x1);
        assert(d.Read({0x1, 0, 0x2, 0x1, 0x1}, 0x1) == 0x1);
        // Up let go, overshoot into Down for 2 ms, settles at neutral: no Down
        // frame, so the next Up is not a super jump.
        assert(d.Read({0, 0x2, 0x2, 0, 0}, 0) == 0);
        // Down held, Up for 4 ms released before the read, Down again at the
        // read: the held direction wins over the opposite tap (no jump). Up
        // still held at a read after Down is a super jump as usual.
        assert(d.Read({0x2, 0x2}, 0x2) == 0x2);
        assert(d.Read({0x2, 0, 0x1, 0x1, 0x1, 0x1, 0, 0x2}, 0x2) == 0x2);
        assert(d.Read({0x2}, 0x2) == 0x2);
        // From Down-Left (crouch block), Up for 8 ms then back: Down held at
        // the read beats the Up tap, so the crouch block stays.
        assert(d.Read({0x6}, 0x6) == 0x6);
        assert(d.Read({0x6, 0x4, 0x1, 0x1, 0x1, 0x1, 0x1, 0x1, 0x1, 0x1, 0x4}, 0x6) == 0x6);
        assert(d.Read({0x6}, 0x6) == 0x6);
        assert(d.Read({0}, 0) == 0);
        // Single-direction tap at neutral: kept if held 3 ms, dropped if 1-2 ms.
        assert(d.Read({0x4, 0x4, 0x4, 0}, 0) == 0x4);
        assert(d.Read({}, 0) == 0);
        assert(d.Read({0x4, 0x4, 0}, 0) == 0);
        // Up and Right tapped at neutral (a quick forward jump): both.
        assert(d.Read({0x9, 0x9, 0x9, 0x9, 0}, 0) == 0x9);
        assert(d.Read({}, 0) == 0);
        // Super jump from neutral: Down for 4 ms, Up at the read. Down is
        // shown this frame and Up the next, so the game reads 2 then 8.
        assert(d.Read({0x2, 0x2, 0x2, 0x2, 0, 0x1}, 0x1) == 0x2);
        assert(d.Read({0x1}, 0x1) == 0x1);
        assert(d.Read({0}, 0) == 0);
        // Down-Left first, Up-Right at the read: Down is shown first (super
        // jump); the Left tap against Right held is dropped, so Down-Right.
        assert(d.Read({0x6, 0x6, 0x6, 0x6, 0x9}, 0x9) == 0xA);
        assert(d.Read({0x9}, 0x9) == 0x9);
        assert(d.Read({0}, 0) == 0);
        // Left held, Up for 8 ms, back to Left (frame 3960 of a test log): Up+Left.
        assert(d.Read({0x4}, 0x4) == 0x4);
        assert(d.Read({0x4, 0x1, 0x1, 0x1, 0x1, 0x1, 0x1, 0x1, 0x1, 0x4}, 0x4) == 0x5);
        assert(d.Read({0x4}, 0x4) == 0x4);
        assert(d.Read({0}, 0) == 0);
        // Up for only 2 ms before the read lands on Right: Right.
        assert(d.Read({0x1, 0x1, 0x8}, 0x8) == 0x8);
        assert(d.Read({0}, 0) == 0);
        // Right held, Left for 4 ms, back to Right: the held direction wins.
        assert(d.Read({0x8}, 0x8) == 0x8);
        assert(d.Read({0x4, 0x4, 0x4, 0x4, 0x8}, 0x8) == 0x8);
        // Down held, Up for 4 ms, back to Down: Down (no jump).
        assert(d.Read({0x2}, 0x2) == 0x2);
        assert(d.Read({0x1, 0x1, 0x1, 0x1, 0x2}, 0x2) == 0x2);
        assert(d.Read({0}, 0) == 0);
        assert(d.Read({0x8}, 0x8) == 0x8);
        // A real diagonal held at the read is shown as read.
        assert(d.Read({0x8, 0x9}, 0x9) == 0x9);
        // Buttons still latch next to a held direction.
        assert(d.Read({0x1009, 0x0008}, 0x0008) == 0x1008);
    }
    static_assert(ReportDpad(0, 0x1, 0x8) == 0x8 && ReportDpad(0, 0x5, 0) == 0x5 &&
                  ReportDpad(0, 0x3, 0) == 0 && ReportDpad(0, 0x2, 0x1) == 0x2 &&
                  ReportDpad(0, 0x2, 0) == 0x2 && ReportDpad(0x2, 0x1, 0x2) == 0x2 &&
                  ReportDpad(0x1, 0x2, 0x1) == 0x2 && ReportDpad(0x1, 0, 0x1) == 0x1);

    // Triggers are digital above the slot threshold.
    assert(ReportTrigger(0, 0, 200, 30) == 200);     // pulled and let go
    assert(ReportTrigger(255, 255, 255, 30) == 255); // let go and pulled: still pulled
    assert(ReportTrigger(255, 10, 255, 30) == 10);   // let go
    assert(ReportTrigger(0, 20, 25, 30) == 20);      // never crossed
    assert(ReportTrigger(40, 50, 60, 30) == 50);

    // Event-buffered device (DirectInput): a tap between reads.
    uint32_t shown = 0, end = 0;
    {
        EventWindow<uint32_t> w; w.Begin(end);
        w.Event(1, true); w.Event(1, false);
        end = w.Finish(0);
        shown = Report<uint32_t>(shown, w.anyDown, 0);
        assert(shown == 1 && end == 0);
    }
    {
        EventWindow<uint32_t> w; w.Begin(end);
        end = w.Finish(0);
        shown = Report<uint32_t>(shown, w.anyDown, 0);
        assert(shown == 0);
    }
    // A press that lands after GetDeviceState but before the drain: shown now,
    // and the next window starts from it (no false release frame).
    {
        EventWindow<uint32_t> w; w.Begin(end);
        w.Event(2, true);
        end = w.Finish(0);
        shown = Report<uint32_t>(shown, w.anyDown, 0);
        assert(shown == 2 && end == 2);
    }
    {
        EventWindow<uint32_t> w; w.Begin(end);
        end = w.Finish(2);
        shown = Report<uint32_t>(shown, w.anyDown, 2);
        assert(shown == 2 && end == 2);
    }
    // Keyboard keys by virtual-key code.
    {
        Keys previous{}, start{};
        EventWindow<Keys> w; w.Begin(start);
        w.Event(Keys::Bit('L'), true); w.Event(Keys::Bit('L'), false);
        Keys current{};
        Keys ended = w.Finish(current);
        Keys out = Report(previous, w.anyDown, current);
        assert(out.w['L' >> 5] == Keys::Bit('L').w['L' >> 5]);
        assert(ended.w['L' >> 5] == 0);
    }
}
'''


class InputLatchTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("g++"), "native g++ required")
    def test_window_arithmetic(self):
        with tempfile.TemporaryDirectory(prefix="input-latch-") as temporary:
            cpp = Path(temporary) / "test.cpp"
            executable = Path(temporary) / "test"
            cpp.write_text(HARNESS)
            subprocess.run(["g++", "-std=c++20", "-Wall", "-Wextra", "-Werror",
                            "-I", str(ROOT / "UMVC3Hook/code"),
                            str(cpp), "-o", str(executable)], check=True)
            subprocess.run([str(executable)], check=True)

    def test_hooks_are_wired(self):
        code = ROOT / "UMVC3Hook/code"
        controller = (code / "controller.cpp").read_text()
        self.assertIn("InputLatch_XInput(slotBase, &latched);", controller)
        hooks = (code / "rollback_hooks.cpp").read_text()
        self.assertIn("InputLatch_Init();", hooks)
        # sKeyboard::updateState is owned by the latch, which keeps its timing.
        self.assertNotIn("0x1406aa1b0", hooks)
        latch = (code / "input_latch.cpp").read_text()
        self.assertIn("LagMetric::KeyboardState", latch)
        for stop in (code / "rollback.cpp", ROOT / "UMVC3Hook/dllmain.cpp"):
            self.assertIn("InputLatch_Stop();", stop.read_text())


if __name__ == "__main__":
    unittest.main()
