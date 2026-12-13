# SPDX-License-Identifier: GPL-3.0-only
"""Replay compressed PETG arrival through the single-gate load driver."""

from struct import pack
from types import SimpleNamespace
import unittest

from klippy.extras.cfs_happy_hare.driver import Command, Feed
from klippy.extras.cfs_happy_hare.load_operator import AttendedLoad, PROFILE, _LoadDriver
from klippy.extras.cfs_happy_hare.native import _NativeMove
from klippy.extras.cfs_happy_hare.protocol import CfsError, Frame, ReplyTimeout, Session
from klippy.extras.cfs_happy_hare.unit import Path, Selection
from sim import SimClock, SimSwitch, SimTransport, UID, VERSION_SERIAL


# Rounded K1 Max readings at seconds from the recorded PC14 rising edge.
RECORDED = (
    (.089, -744.690369), (.196, -744.423767), (.304, -744.414307), (.412, -744.410400),
    (.520, -744.408020), (.626, -744.405640), (.733, -744.404053), (.841, -744.403259),
    (.956, -744.401733), (1.063, -744.400940), (1.170, -744.400146), (1.278, -744.399353),
    (1.386, -744.399353), (1.494, -744.398560), (1.602, -744.397766), (1.709, -744.396973),
    (1.817, -744.396973), (1.924, -744.396179), (2.032, -744.396179), (2.140, -744.396179),
    (2.248, -744.395386), (2.356, -744.395386), (2.464, -744.394592),
)
# No wheel observations beyond 2.464 seconds were available. The tail,
# earlier feed samples and individual hub/buffer reply delays are synthetic.
STILL = tuple((2.464 + .108*i, RECORDED[-1][1]) for i in range(1, 17))

# Measured settling after a later load. Every hub reply was slot 3 and
# every buffer reply was compression. No early reverse step was present.
SMALL_REBOUND = ((.09079, -743.930114746), (.19888, -744.330749512), (.30674, -744.328369141)) + tuple(
    (at, -744.327575684) for at in (.41975, .52728, .63530, .74174, .84866, .95630, 1.06377, 1.17204, 1.27960, 1.38748)
)
# The next measured load reached compression, relaxed to neutral, and
# settled there. The matching inlet, hub, and present PC14 were unchanged.
NEUTRAL_ARRIVAL = (
    (.0945, -743.226624), (.2035, -744.366211), (.3107, -744.363098), (.4187, -744.360718),
    (.5257, -744.359131), (.6330, -744.353577), (.7408, -744.352844), (.8482, -744.352051),
    (.9606, -744.352051), (1.0699, -744.351257), (1.1768, -744.351257), (1.2847, -744.351257),
    (1.3916, -744.351257), (1.4989, -744.351257), (1.6064, -744.350464), (1.7148, -744.350464),
    (1.8226, -744.350464),
)


class Capture:
    def __init__(self, samples=RECORDED + STILL, *, gate=2, profile=("PETG", 260), fault=None,
                 baseline=299.078827, pre=-727.57446, last=-733.494812, buffers=None, encoder_slop=None,
                 feed_limits=None):
        self.clock = clock = SimClock()
        clock.wait_until = lambda at: clock.sleep(max(0., at-clock.now()))
        head = SimpleNamespace(check_busy=lambda now: (0., now, True), get_position=lambda: (188., 303.5, 40., 0.))
        host = SimpleNamespace(hardware=SimpleNamespace(clock=clock, toolhead_adapter=SimpleNamespace(toolhead=head)),
                               ttg_map=range(4), flowguard=None, cfs_inputs={"toolhead_runout_pin": SimSwitch(clock)})
        if profile:
            host.gate_maps = SimpleNamespace(gate_material={gate: profile[0]}, gate_temperature={gate: profile[1]})
            native = SimpleNamespace(host=host, gates=(gate,), profiles={gate: profile}, feed_limits=feed_limits or {})
            self.owner = _NativeMove(native, "load", Selection(Path.EMPTY), gate, gate)
        else:
            self.owner = AttendedLoad(host)
            self.owner.filament = host.cfs_inputs["toolhead_runout_pin"]
        if encoder_slop is not None:
            self.owner.encoder_slop_mm = encoder_slop
        self.source = SimTransport(clock, self.reply)
        self.mask = 1 << gate
        self.samples, self.fault = iter(samples), fault
        self.buffers = iter(buffers) if buffers is not None else None
        self.baseline, self.edge = baseline, None
        self.polls = iter(((pre, None), (last, .010 if fault == "late" else .005)))
        self.captured = False

    def reply(self, frame):
        fn, data = frame.function, frame.data
        self.source.delay = .003
        if fn == Session.ONLINE_CHECK:
            result = UID
        elif fn == Session.VERSION:
            result = VERSION_SERIAL
        elif fn == Command.MEASURING_WHEEL:
            position = self.baseline
            if self.captured:
                sample = next(self.samples, None)
                if sample is None:
                    return None
                at, position = sample
                self.source.delay = self.edge + at - self.clock.now()
                assert self.source.delay >= 0.
                if self.fault == "pc14" and at > 2.5:
                    self.owner.filament.observe(False)
                    self.owner.filament.observe(True)
            result = pack(">f", position)
        elif fn == Command.FILAMENT_SENSORS:
            if data == b"\0":
                result = bytes((0 if self.captured and self.fault == "inlet" else self.mask,))
            else:
                result = bytes((self.mask if self.captured and self.fault != "hub" else 0,))
        elif fn == Command.BUFFER_STATE:
            state = next(self.buffers) if self.captured and self.buffers is not None else int(
                self.captured and self.fault != "compression")
            result = bytes((state,))
        elif fn == Command.FEED and data[0] == self.mask:
            stage = Feed(data[1])
            if stage == Feed.ADVANCE:
                position, delay = next(self.polls)
                result = pack(">f", position)
                if delay is not None:
                    self.source.delay = .010
                    self.edge = self.clock.now() + delay
                    self.clock.schedule(delay, lambda: self.owner.filament.observe(True))
            elif stage == Feed.CAPTURE:
                self.captured = True
                self.source.delay = self.edge + .082 - self.clock.now()
                result = b"bad" if self.fault == "reply" else b""
            else:
                result = b"\0" if stage == Feed.START else b""
        else:
            raise AssertionError("Unexpected command")
        return Frame(1, 0, fn, result)

    def run(self):
        session = Session(self.clock, 1, UID, VERSION_SERIAL, strict=True)
        session.reconcile(self.source, PROFILE.reply_timeout)
        self.owner._arrival(_LoadDriver(session, PROFILE, self.owner.trace))
        return self.owner.result

    def stages(self):
        return [f.data[1] for f in self.source.sent if f.function == Command.FEED]


class CaptureReboundTests(unittest.TestCase):
    def test_recorded_recoil_needs_a_fresh_quiet_tail(self):
        stopped = Capture(RECORDED, encoder_slop=0.)
        with self.assertRaises(ReplyTimeout):
            stopped.run()
        self.assertFalse(stopped.owner.result)
        capture = Capture(encoder_slop=0.)
        result = capture.run()
        self.assertEqual(capture.stages(), [0, 4, 5, 5, 6])
        self.assertFalse(result["hub_idle_confirmed"])
        self.assertAlmostEqual(result["forward_mm"], 1043.473419, places=3)
        self.assertAlmostEqual(result["max_reverse_excursion_mm"], .295777, places=4)
        self.assertAlmostEqual(result["max_forward_mm_from_last_pre_edge_sample"], 17.115909, places=4)
        self.assertGreater(result["rebound_seconds"], 0.)
        self.assertLess(capture.clock.now()-capture.edge, 4.)
        self.assertGreaterEqual(result["wheel_settled_seconds"], 1.)
        self.assertLessEqual(result["settled_span_mm"], .003)

    def test_no_extension_for_another_route_or_unverified_recoil(self):
        late = ((.089, -744.690369),) + tuple((t+.09, p) for t, p in RECORDED[1:])
        advance = RECORDED[:6] + ((.733, -744.412),) + RECORDED[7:]
        for options in (dict(gate=0), dict(gate=1), dict(gate=3), dict(profile=None),
                        dict(profile=("PLA", 240)), dict(profile=("PETG", 245)),
                        dict(samples=late), dict(samples=advance),
                        dict(samples=((.089, -744.70),) + RECORDED[1:]),
                        dict(samples=RECORDED[:6] + ((.733, -744.389),) + RECORDED[7:])):
            with self.subTest(options=options):
                capture = Capture(encoder_slop=0., **options)
                with self.assertRaises(CfsError):
                    capture.run()
                self.assertFalse(any(e["event"] == "passive_rebound" for e in capture.owner.trace.events))

    def test_reply_route_presence_and_drift_remain_mandatory(self):
        for fault in ("pc14", "hub", "compression", "reply", "inlet", "advance", "reverse", "gap"):
            with self.subTest(fault=fault):
                tail = {"advance": (2.572, -744.4), "reverse": (2.572, -744.393),
                        "gap": (2.82, -744.394592)}.get(fault, STILL[0])
                capture = Capture(RECORDED + (tail,) + STILL[1:], fault=fault, encoder_slop=0.)
                with self.assertRaises(CfsError):
                    capture.run()
                self.assertEqual(capture.stages(), [0, 4, 5, 5, 6])
                self.assertFalse(capture.owner.result)

    def test_native_capture_tolerates_prompt_spring_back_before_quiet_tail(self):
        samples = ((.089, -744.736),) + RECORDED[1:]
        capture = Capture(samples)
        result = capture.run()
        self.assertEqual(capture.stages(), [0, 4, 5, 5, 6])
        self.assertAlmostEqual(result["capture_recoil_mm"], .312, places=3)
        self.assertAlmostEqual(result["stable_since_seconds_from_pc14"], .196, places=3)
        self.assertGreaterEqual(result["wheel_settled_seconds"], 1.)
        self.assertFalse(result["hub_idle_confirmed"])
        self.assertNotIn("rebound_seconds", result)
        for position, message in ((-744.42, "Renewed advance"), (-744.36, "Excessive recoil")):
            with self.subTest(position=position):
                drift = samples[:5] + ((.626, position),) + samples[6:]
                with self.assertRaisesRegex(CfsError, message):
                    Capture(drift).run()

    def test_reject_late_edge_and_excessive_peak_or_post_edge_travel(self):
        for options, message in ((dict(baseline=302.4), "peak travel"),
                                 (dict(pre=-717.), "arrival travel cap"),
                                 (dict(fault="late", last=-747.), "PC14 edge too late")):
            with self.subTest(options=options):
                capture = Capture(**options)
                with self.assertRaisesRegex(CfsError, message):
                    capture.run()
                self.assertEqual(capture.stages()[-1], Feed.CAPTURE)
                self.assertFalse(capture.owner.result)

    def test_pre_edge_cap_still_applies_without_arrival(self):
        no_arrival = Capture(pre=-747.)
        with self.assertRaisesRegex(CfsError, "No PC14 edge"):
            no_arrival.run()
        self.assertEqual(no_arrival.stages(), [0, 4, 5])

    def test_slot_three_settles_within_capture_limit_without_early_recoil(self):
        capture = Capture(SMALL_REBOUND, baseline=298.988128662, pre=-726.129699707, last=-735.20300293)
        result = capture.run()
        self.assertEqual(capture.stages(), [0, 4, 5, 5, 6])
        self.assertAlmostEqual(result["forward_mm"], 1043.315704, places=4)
        self.assertGreaterEqual(result["wheel_settled_seconds"], 1.)
        self.assertNotIn("capture_recoil_mm", result)
        self.assertNotIn("rebound_seconds", result)

    def test_pinned_slot_three_peak_and_historical_total_limits(self):
        spike = ((SMALL_REBOUND[0][0], -748.05),) + SMALL_REBOUND[1:]
        for options, message in ((dict(samples=spike), "peak travel"),
                                 (dict(profile=None, baseline=301.988128662), "settled travel"),
                                 (dict(fault="inlet"), "inlet changed"),
                                 (dict(fault="compression"), "compression")):
            with self.subTest(options=options):
                source = dict(samples=SMALL_REBOUND, baseline=298.988128662, pre=-726.129699707,
                              last=-735.20300293) | options
                capture = Capture(**source)
                with self.assertRaisesRegex(CfsError, message):
                    capture.run()
                self.assertEqual(capture.stages(), [0, 4, 5, 5, 6])
                self.assertFalse(capture.owner.result)

    def test_slot_two_allows_bounded_settling_after_arrival(self):
        # Rounded encoder positions from a slot 2 load. Reproduce its final
        # distance with a synthetic, continuously compressed stationary tail.
        samples = ((.090, -1317.5168457),) + tuple(
            (.198 + .108*i, -1317.1374512) for i in range(13))
        settings = dict(samples=samples, gate=1, baseline=-266.120697,
                        pre=-1303.347290, last=-1304.)
        capture = Capture(**settings)
        self.assertAlmostEqual(capture.run()["forward_mm"], 1051.02, places=2)
        self.assertEqual(capture.stages(), [0, 4, 5, 5, 6])
        for changes, message in (
                (dict(pre=-1314.), "No PC14 edge"),
                (dict(samples=((.090, -1332.),) + samples[1:]), "arrival travel cap"),
                (dict(fault="hub"), "hub presence")):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(CfsError, message):
                    Capture(**(settings | changes)).run()

    def test_configured_gate_limit_allows_a_later_arrival_but_bounds_capture(self):
        times = (.09,) + tuple(.198 + .108*i for i in range(13))
        samples = tuple((t, -1317.1374512) for t in times)
        settings = dict(samples=samples, baseline=-266.120697, pre=-1313.62, last=-1314.5)
        with self.assertRaisesRegex(CfsError, "No PC14 edge"):
            Capture(**settings, feed_limits={1: 1051.}).run()
        capture = Capture(**settings, feed_limits={2: 1051.})
        self.assertAlmostEqual(capture.run()["forward_mm"], 1051.02, places=2)
        self.assertEqual(capture.stages(), [0, 4, 5, 5, 6])
        with self.assertRaisesRegex(CfsError, "No PC14 edge"):
            Capture(**(settings | dict(pre=-1318.)), feed_limits={2: 1051.}).run()
        with self.assertRaisesRegex(CfsError, "peak travel"):
            Capture(**(settings | dict(samples=((.09, -1319.),) + samples[1:])),
                    feed_limits={2: 1051.}).run()

    def test_neutral_arrival_requires_a_single_transition_and_still_correct_route(self):
        compressed_then_neutral = [1] * 5 + [0] * 12
        for overrides, message in (
                ({}, None),
                (dict(gate=1), "compression"), (dict(profile=("PLA", 240)), "compression"),
                (dict(buffers=[0] * 17), "compression"),
                (dict(buffers=[1] * 5 + [0, 1] + [0] * 10), "compression"),
                (dict(buffers=[1] * 5 + [2] + [0] * 11), "compression"),
                (dict(fault="inlet"), "inlet changed"), (dict(fault="hub"), "hub presence")):
            with self.subTest(overrides=overrides):
                settings = dict(samples=NEUTRAL_ARRIVAL, baseline=298.746795654,
                                buffers=compressed_then_neutral) | overrides
                trial = Capture(**settings)
                if message:
                    with self.assertRaisesRegex(CfsError, message):
                        trial.run()
                    self.assertFalse(trial.owner.result)
                else:
                    result = trial.run()
                    self.assertEqual(result["buffer_state"], 0)
                    self.assertGreaterEqual(result["wheel_settled_seconds"], 1.)
                    self.assertAlmostEqual(result["forward_mm"], 1043.09726, places=3)
                    self.assertNotIn("rebound_seconds", result)
                self.assertEqual(trial.stages(), [0, 4, 5, 5, 6])
