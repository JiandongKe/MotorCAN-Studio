from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from motorcan.config import (CONFIG_DIR, Signal, check_routing, fixed_protocol, fixed_signals,
                             load_parameters, load_signals, records, save_signals, write_json)
from motorcan.eeprom import EepromQueue, Job
from motorcan.protocol import EepromCodec, Frame, Reply, WaveDecoder
from motorcan.samples import SampleStore
from motorcan.session import Session
from motorcan.transport import PcanTransport
from unittest.mock import Mock


def profile(name="firmware"):
    return (
        fixed_signals("sim" if name == "simulator" else "pcan", 8 if name == "simulator" else 4),
        load_parameters(CONFIG_DIR / f"{name}-parameters.json"),
        fixed_protocol(),
    )


def generated_config(count):
    colors = [f"#{round(0x9E3779 * i) & 0xFFFFFF:06X}" for i in range(1, count + 1)]
    return {"signals": [
        {"id": f"s{i}", "name": f"测试信号 {i + 1:02}", "can_id": 0x701 + i // 4,
         "offset": (i % 4) * 2, "type": "int16", "byte_order": "big" if i % 2 == 0 else "little",
         "unit": "count", "visible": True, "color": colors[i], "plot": i // 8 + 1,
         "dlc": min(8, 2 * (count - (i // 4) * 4))}
        for i in range(count)
    ]}


class CoreTests(unittest.TestCase):
    def test_firmware_source_profile(self):
        signals, parameters, spec = profile()
        check_routing(signals, spec)
        self.assertEqual([(s.id, s.can_id, s.offset) for s in signals], [
            ("ch01", 0x100, 2), ("ch02", 0x100, 4), ("ch03", 0x100, 6), ("ch04", 0x101, 2),
        ])
        self.assertEqual([p.index for p in parameters], list(range(8)))
        self.assertTrue(all((p.minimum, p.maximum, p.default) == (1, 32767, 1) for p in parameters))
        codec = EepromCodec(spec)
        request = codec.request(True, 5, 0x1ABC)
        self.assertEqual(request.data.hex(), "02000500bc1a0000")
        self.assertEqual(request.key, (0x600, False))
        self.assertEqual(codec.response_key, (0x580, False))
        self.assertTrue(all(p.stored for p in parameters))
        reply = codec.unpack(Frame(0, 0x580, False, 8, bytes.fromhex("010600009CFFFF7F")))
        self.assertEqual(reply, Reply(1, 0, -100, 32767, 6))

    def test_config_validation(self):
        for count in (4, 8, 16, 32):
            config = generated_config(count)
            definitions = records(config, "signals", Signal.parse, lambda s: s.id)
            self.assertEqual(len(definitions), count)
            self.assertEqual(definitions[0].scale, 1)
        config = generated_config(4)
        config["signals"][0]["offset"] = 7
        with self.assertRaisesRegex(ValueError, "第 1 项.*offset"):
            records(config, "signals", Signal.parse, lambda s: s.id)
        config["signals"][0]["offset"] = 0
        config["signals"][1]["id"] = config["signals"][0]["id"]
        with self.assertRaisesRegex(ValueError, "第 2 项.*重复"):
            records(config, "signals", Signal.parse, lambda s: s.id)
        config["signals"][0]["can_id"] = "0x580"
        with self.assertRaisesRegex(ValueError, "冲突"):
            check_routing((Signal.parse(config["signals"][0]),), profile()[2])

    def test_legacy_plot_four_is_normalized_on_load_and_save(self):
        self.assertEqual({signal.plot for signal in fixed_signals("sim", 32)}, {1, 2, 3})
        with TemporaryDirectory() as directory:
            path = Path(directory) / "signals.json"
            write_json(path, generated_config(32))
            signals = load_signals(path)
            self.assertEqual([signal.plot for signal in signals], [1] * 8 + [2] * 8 + [3] * 16)
            save_signals(path, signals)
            self.assertNotIn('"plot": 4', path.read_text(encoding="utf-8"))

    def test_signed_int16_and_independent_timestamps(self):
        defs = generated_config(5)
        defs["signals"][4].update(extended=True, can_id=0x701, scale=0.25)
        signals = records(defs, "signals", Signal.parse, lambda s: s.id)
        decoder = WaveDecoder(signals)
        raw = (-32768, -213, 0, 32767, 420)
        first = b"".join(v.to_bytes(2, signals[i].byte_order, signed=True) for i, v in enumerate(raw[:4]))
        second = raw[4].to_bytes(2, "big", signed=True)
        samples, errors = decoder.decode(Frame(100, 0x701, False, 8, first))
        self.assertEqual(errors, [])
        self.assertEqual([(sample[1], sample[2]) for sample in samples], [(100, v) for v in raw[:4]])
        samples, errors = decoder.decode(Frame(101.671, 0x701, True, 2, second))
        self.assertEqual(samples, [("s4", 101.671, 420, 105)])
        self.assertEqual(errors, [])
        defs["signals"][4].update(can_id=0x702, extended=False)
        signals = records(defs, "signals", Signal.parse, lambda s: s.id)
        decoder = WaveDecoder(signals)
        samples, _ = decoder.decode(Frame(105.671, 0x702, False, 2, second))
        self.assertEqual(samples, [("s4", 105.671, 420, 105)])
        for frame in (Frame(100, 0x701, False, 8, first[:1]),
                      Frame(100, 0x701, False, 7, first[:7]),
                      Frame(100, 0x701, False, 8, first, kind="远程")):
            samples, errors = decoder.decode(frame)
            self.assertEqual(samples, [])
            self.assertEqual(errors, ["s0", "s1", "s2", "s3"])

    def test_sequential_matching_and_late_reply(self):
        codec = EepromCodec(profile("simulator")[2])
        sent, events = [], []
        clock = [1.0]
        engine = EepromQueue(codec, sent.append, lambda *event: events.append(event), clock=lambda: clock[0])
        engine.start([Job(32, -32768), Job(16, 0), Job(48)])
        engine.poll()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[-1].data.hex(), "0200200000800000")
        self.assertFalse(engine.accept(Reply(2, 16, -32768, -32768, 0)))
        engine.poll()
        self.assertEqual(len(sent), 1)
        self.assertTrue(engine.accept(Reply(2, 32, -32768, -32768, 0)))
        self.assertEqual(len(sent), 1)
        engine.poll()
        self.assertEqual(sent[-1].data.hex(), "0200100000000000")
        clock[0] += 1
        self.assertFalse(engine.accept(Reply(2, 16, 0, 0, 0)))
        self.assertEqual([e[0] for e in events], ["pending", "result", "pending", "failed"])
        self.assertEqual(events[-1][1], 16)
        self.assertIn("写入结果未知", events[-1][2])
        engine.poll()
        self.assertFalse(engine.accept(Reply(2, 16, 0, 0, 0)))
        self.assertTrue(engine.accept(Reply(1, 48, 42, 42, 0)))
        self.assertEqual(events[-1][:4], ("finished", 3, 3, 1))

    def test_read_mismatch_continues_to_next_parameter(self):
        codec = EepromCodec(profile("simulator")[2])
        sent, events = [], []
        engine = EepromQueue(codec, sent.append, lambda *event: events.append(event))
        engine.start([Job(32), Job(16)])
        engine.poll()
        self.assertTrue(engine.accept(Reply(1, 32, -100, 8, 6)))
        self.assertEqual(events[-1][0:6], ("result", 32, 8, False, 1, 2))
        self.assertIn("EEPROM -100 / RAM 8", events[-1][-1])
        engine.poll()
        self.assertEqual(sent[-1].data, bytes.fromhex("0100100000000000"))
        self.assertTrue(engine.accept(Reply(1, 16, 5, 5, 0)))
        self.assertEqual(events[-1], ("finished", 2, 2, 0, None))

    def test_eeprom_initialization_waits_for_completion_and_preserves_normal_writes(self):
        codec = EepromCodec(profile()[2])
        sent, events = [], []
        clock = [0.0]
        engine = EepromQueue(codec, sent.append, lambda *event: events.append(event), clock=lambda: clock[0])
        engine.start([Job(0, 13579), Job(0, 42), Job(1, 13579)])
        engine.poll()
        self.assertEqual(sent[-1].data.hex(), "020000000b350000")
        self.assertTrue(engine.accept(Reply(2, 0, 13579, 13579, 0)))
        self.assertTrue(engine.accept(Reply(2, 0, 0, 12345, 5)))
        clock[0] = 59.999
        engine.poll()
        self.assertEqual(events, [("pending", 0)])
        self.assertEqual(len(sent), 1)
        self.assertTrue(engine.accept(Reply(2, 0, 12345, 12345, 0)))
        self.assertEqual(events[-1], ("result", 0, 12345, True, 1, 3, ""))
        engine.poll()
        self.assertTrue(engine.accept(Reply(2, 0, 42, 42, 0)))
        engine.poll()
        self.assertTrue(engine.accept(Reply(2, 1, 13579, 13579, 0)))
        self.assertEqual(events[-1], ("finished", 3, 3, 0, None))

    def test_eeprom_initialization_times_out_at_60_seconds(self):
        codec = EepromCodec(profile()[2])
        events = []
        clock = [0.0]
        engine = EepromQueue(codec, lambda frame: None, lambda *event: events.append(event), clock=lambda: clock[0])
        engine.start([Job(0, 13579)])
        engine.poll()
        clock[0] = 60.0
        self.assertFalse(engine.accept(Reply(2, 0, 12345, 12345, 0)))
        self.assertEqual(events[-2], ("failed", 0, "EEP 初始化超时", True, None, None, 1))
        self.assertEqual(events[-1][:4], ("finished", 1, 1, 1))

    def test_readback_mismatch_continues_batch(self):
        codec = EepromCodec(profile("simulator")[2])
        sent, events = [], []
        engine = EepromQueue(codec, sent.append, lambda *event: events.append(event))
        engine.start([Job(32, -32768), Job(16, 0)])
        engine.poll()
        engine.accept(Reply(2, 32, -32768, 1, 7))
        engine.poll()
        self.assertEqual(len(sent), 2)
        self.assertIn("不一致", events[-2][2])
        self.assertEqual(events[-2][4:], (1, 7, 1))
        self.assertEqual(events[-1], ("pending", 16))
        self.assertTrue(engine.accept(Reply(2, 16, 0, 0, 0)))
        self.assertEqual(events[-1][:4], ("finished", 2, 2, 1))

    def test_can_monitor_aggregates_latest_frames_beyond_raw_history(self):
        signals, parameters, spec = profile("simulator")
        session = Session("sim", "", 500000, signals, parameters, spec)
        session._monitor(Frame(3, 0x7FF, False, 0, b""))
        session._monitor(Frame(4, 0x080, True, 1, b"\x02"))
        session._monitor(Frame(5, 0x080, False, 1, b"\x03", "TX"))
        session._monitor(Frame(6, 0x080, False, 0, b"", kind="错误"))
        session._monitor(Frame(7, 0x080, False, 4, b"", kind="远程"))
        for i in range(2200):
            session._monitor(Frame(10 + i * 0.002, 0x080, False, 1, bytes((i % 256,))))
        rx, tx, _, _, revision, rows = session.snapshot(-1)
        summaries = {row.key: row for row in rows}
        self.assertEqual((rx, tx, len(rows), len(session.recent_frames())), (2204, 1, 6, 2000))
        standard_rx = summaries[0x080, False, "RX", "数据"]
        self.assertEqual(standard_rx.count, 2200)
        self.assertEqual(standard_rx.frame.data, bytes((2199 % 256,)))
        self.assertAlmostEqual(standard_rx.period_ms, 2)
        self.assertEqual(summaries[0x7FF, False, "RX", "数据"].count, 1)
        self.assertIsNone(summaries[0x080, True, "RX", "数据"].period_ms)
        self.assertIsNone(session.snapshot(revision)[-1])
        self.assertIsNone(session.snapshot()[-1])

    def test_pcan_transport_rejects_non_business_frames(self):
        transport = PcanTransport.__new__(PcanTransport)
        transport.bus = Mock()
        for frame in (Frame(0, 0x12345, True, 4, b"", "TX", "远程"),
                      Frame(0, 0x7E0, False, 0, b"", "TX")):
            with self.assertRaises(ValueError):
                transport.send(frame)
        transport.bus.send.assert_not_called()
        for payload in ("0101050000000000", "0100050001000000"):
            with self.assertRaises(ValueError):
                transport.send(Frame(0, 0x600, False, 8, bytes.fromhex(payload), "TX"))
        transport.send(EepromCodec(profile()[2]).request(False, 5, None))
        message, = transport.bus.send.call_args.args
        self.assertEqual((message.arbitration_id, message.dlc), (0x600, 8))

    def test_pcan_monitor_transport_sends_classical_frames(self):
        transport = PcanTransport.__new__(PcanTransport)
        transport.bus = Mock()
        for frame in (Frame(0, 0x800, False, 0, b"", "TX"),
                      Frame(0, 0x600, False, 0, b"", "TX"),
                      Frame(0, 0x222, False, 1, b"", "TX"),
                      Frame(0, 0x222, False, 0, b"", "TX", "FD")):
            with self.assertRaises(ValueError):
                transport.send_raw(frame)
        transport.bus.send.assert_not_called()
        transport.send_raw(Frame(0, 0x222, False, 1, b"\x01", "TX"))
        transport.send_raw(Frame(0, 0x12345, True, 4, b"", "TX", "远程"))
        standard, extended = (call.args[0] for call in transport.bus.send.call_args_list)
        self.assertEqual((standard.arbitration_id, bytes(standard.data)), (0x222, b"\x01"))
        self.assertFalse(standard.is_extended_id)
        self.assertEqual((extended.arbitration_id, extended.dlc), (0x12345, 4))
        self.assertTrue(extended.is_extended_id and extended.is_remote_frame)

    def test_bounded_history(self):
        store = SampleStore(profile()[0], capacity=3)
        for i in range(9):
            store.append([("ch01", float(i), i, float(i))])
        self.assertEqual(list(store.snapshot()["ch01"]["raw"]), [6, 7, 8])
        self.assertEqual(list(store.snapshot(cutoff=7)["ch01"]["raw"]), [7, 8])
        self.assertEqual(store.time_and_stats()[1]["ch01"], (8, 0, 8))
        store.clear()
        self.assertIsNone(store.time_and_stats()[0])

    def test_cursor_sample_identity_survives_duplicate_timestamps_and_expires_on_wrap(self):
        store = SampleStore(profile()[0], capacity=3)
        key = "ch01"
        store.append([(key, 1.0, 2, 2.0), (key, 1.0, 4, 4.0),
                      (key, 2.0, 0, float("nan"), 2.0, None, 2, 0, True)])
        first = store.nearest_sample(key, 1.0, 1.0, 2.0, 2.0)
        second = store.nearest_sample(key, 1.0, 1.0, 2.0, 4.0)
        self.assertEqual((first[:2], second[:2]), ((1.0, 2.0), (1.0, 4.0)))
        self.assertIsNone(store.nearest_sample(key, 2.0, 2.0, 2.0))
        store.append([(key, 1.0, 2, 2.0)])
        self.assertEqual(store.samples_retained(key, [first[2], second[2]]), (False, True))
        self.assertEqual(store.nearest_sample(key, 1.0, 0.0, 3.0, 2.0)[:2], first[:2])
        store.clear()
        self.assertEqual(store.samples_retained(key, [second[2]]), (False,))

    def test_valid_end_time_ignores_gaps_nonfinite_values_and_overwritten_samples(self):
        store = SampleStore(profile()[0], capacity=3)
        store.append([("ch01", 10, 1, 1.0), ("ch01", 8, 2, 2.0), ("ch01", 6, 3, 3.0),
                      ("ch02", 7, 4, 4.0)])
        self.assertEqual(store.valid_end_time(), 10)
        store.append([("ch01", 11, 0, 500.0, 11, None, 1, 0, True)])
        self.assertEqual(store.end_time(), 11)
        self.assertEqual(store.valid_end_time(), 8)
        store.append([("ch01", 12, 0, float("inf")), ("ch01", 13, 0, float("nan"))])
        self.assertEqual(store.valid_end_time(), 7)
        store.clear()
        self.assertIsNone(store.valid_end_time())


if __name__ == "__main__":
    unittest.main()

