"""Offline protocol, gap, recovery and boundary checks for the host release."""
import csv
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from queue import Queue
from unittest.mock import Mock, patch
from zlib import crc32

import numpy as np

from can_flash import (
    BEGIN, BOOT, DATA, FINISH, INFO, BootloaderDiscoveryError, BootRestartError, exchange, flash_image, load_hex_image,
)
from motorcan.analysis import measure
from motorcan.boot_simulator import BootSimulator
from motorcan.config import fixed_protocol, fixed_signals
from motorcan.eeprom import EepromQueue, Job
from motorcan.protocol import EepromCodec, Frame, Reply, WaveDecoder
from motorcan.recording import CsvRecorder, WAVE_HEADER, export_wave, load_wave
from motorcan.session import Session
from motorcan.transport import PcanTransport
from motorcan.waveform import WavePage
from motorcan.wire import (
    APP_ENTER_ID, BOOT_REQUEST, BOOT_RESPONSE, EEPROM_REQUEST, EEPROM_RESPONSE,
    SIM_DIAGNOSTIC, STEADY_IDS, WAVE_ENDIAN, WAVE_IDS,
)
from test_can_flash import hex_record


class ReleaseTests(unittest.TestCase):
    @staticmethod
    def waveform(sequence, identifier, t, value=0, received=None):
        data = sequence.to_bytes(2, WAVE_ENDIAN) + value.to_bytes(2, WAVE_ENDIAN, signed=True) * 3
        return Frame(1_700_000_000 - t, identifier, False, 8, data, received=t if received is None else received, source_time=t)

    def session(self, count=7):
        session = Session("sim", "", 500000, fixed_signals("sim", count), (), fixed_protocol())
        session.transport = Mock(sample_period=0.01)
        session.eeprom = EepromQueue(session.codec, session._send, session.emit)
        return session

    def test_normalized_signed_values_across_two_endians(self):
        values = (-32768, -32767, -1, 0, 1, 32766, 32767)
        for order in ("big", "little"):
            codec = EepromCodec(replace(fixed_protocol(), byte_order=order))
            signal = replace(fixed_signals("pcan", 1)[0], byte_order=order)
            decoder = WaveDecoder((signal,))
            for value in values:
                frame = codec.request(True, 65535, value)
                self.assertEqual(frame.data[4:6], value.to_bytes(2, order, signed=True))
                reply = Reply(2, 65535, value, value, 0)
                self.assertEqual(codec.unpack(Frame(0, *codec.response_key, 8,
                                                    codec.response_payload(reply))), reply)
                wire = b"\xff\xfe" + value.to_bytes(2, order, signed=True) + b"\x00" * 4
                rows, errors = decoder.decode(Frame(7, WAVE_IDS[0], False, 8, wire))
                self.assertEqual((rows[0][2], errors), (value, []))
            for value in (-32769, 32768):
                with self.assertRaises(OverflowError):
                    codec.request(True, 0, value)

    def test_firmware_wire_reference(self):
        root = Path("D:/Git/MotorControlFOC-TMS32F280039C")
        if not root.is_dir():
            self.skipTest("local firmware reference is unavailable")
        bsp = (root / "280039C_MotorControl/MC_BSP/bsp_can.c").read_text(encoding="utf-8")
        boot = (root / "280039C_CAN_Bootloader/boot_main.c").read_text(encoding="utf-8")
        eeprom = (root / "280039C_MotorControl/MC_COM/com_eep.c").read_text(encoding="utf-8")
        for source, name, expected in (
            (bsp, "BSP_CAN_PARAM_REQUEST_ID", EEPROM_REQUEST), (bsp, "BSP_CAN_PARAM_RESPONSE_ID", EEPROM_RESPONSE),
            (bsp, "BSP_CAN_BOOT_REQUEST_ID", APP_ENTER_ID), (boot, "BOOT_CAN_REQUEST", BOOT_REQUEST),
            (boot, "BOOT_CAN_RESPONSE", BOOT_RESPONSE), (boot, "BOOT_PROTOCOL_SIGNATURE", 0x314C424D),
            (boot, "BOOT_CAN_FRAME_BYTES", 8),
            *((bsp, f"BSP_CAN_CHANNEL_{group}_ID", identifier)
              for group, identifier in zip(("1_3", "4_6", "7_9"), WAVE_IDS)),
            *((bsp, f"BSP_CAN_STEADY_{group}_ID", identifier)
              for group, identifier in zip(("1_3", "4_6"), STEADY_IDS)),
            (eeprom, "COM_EEP_CMD_READ", 1), (eeprom, "COM_EEP_CMD_WRITE", 2),
        ):
            value = re.search(rf"#define\s+{name}\s+(0x[\da-fA-F]+|\d+)", source)
            self.assertEqual(int(value[1], 0), expected, name)
        self.assertIn("BSP_CAN_FRAME_BYTES = 8U", bsp)
        self.assertIn("data[0] = *sequence & 0x00FFU", bsp)
        self.assertIn("data[1] = *sequence >> 8U", bsp)
        self.assertIn("data[2] = (uint16_t)ch1 & 0x00FFU", bsp)
        response = re.search(r"\b((?:eep_)?response)\[1\]\s*=\s*status;", eeprom)
        self.assertIsNotNone(response, "EEPROM 应答字节 1 应为状态码")
        self.assertIn(f"{response[1]}[7] = ram_bits >> 8U", eeprom)
        self.assertIn("request[1] | (request[2] << 8U)", boot)
        self.assertFalse(set(WAVE_IDS) & set(STEADY_IDS))

    def test_holes_wrap_ooo_duplicate_and_per_channel_continuity(self):
        session = self.session()
        for n, sequence in enumerate((65534, 65535, 0, 1, 2, 5, 6, 7)):
            t = 12 + ((sequence - 65534) % 65536) * 0.01
            groups = WAVE_IDS if sequence not in (65535, 2) else (WAVE_IDS[:1] if sequence == 2 else WAVE_IDS[::2])
            for identifier in groups:
                frame = self.waveform(sequence, identifier, t, 0 if identifier == 0x100 else -32768, 20 + n * 0.01)
                if sequence == 65534 and identifier == 0x100:
                    session._recv(frame)
                session._recv(frame)
            if sequence == 0:
                session._recv(self.waveform(65535, WAVE_IDS[0], t-0.01, received=20.021))
        session._publish_wave(session.wave_sequence.flush(force=True))
        first, fourth, seventh = (session.samples.snapshot()[key] for key in ("ch01", "ch04", "ch07"))
        self.assertEqual(list(first["sequence"][first["missing"]]), [65539])
        self.assertEqual(list(fourth["sequence"][fourth["missing"]]), [65535, 65538])
        self.assertEqual(list(seventh["sequence"][seventh["missing"]]), [65538])
        self.assertEqual(list(first["raw"][~first["missing"]]), [0]*8)
        self.assertEqual(list(fourth["raw"][~fourth["missing"]]), [-32768]*6)
        self.assertAlmostEqual(first["time"][0], fourth["time"][0])
        stats = session.wave_sequence.stats
        self.assertEqual((stats["missing_samples"], stats["missing_frames"]), (9, 9))
        self.assertGreaterEqual(stats["duplicate"], 2)
        self.assertGreaterEqual(stats["reordered"], 1)

    def test_malformed_wave_frame_does_not_replace_valid_copy_within_window(self):
        session = self.session(4)
        good = self.waveform(7, WAVE_IDS[0], 0.1, -32768)
        bad = replace(good, dlc=2, data=good.data[:2])
        session._recv(bad)
        session._recv(self.waveform(7, WAVE_IDS[1], 0.1))
        session._recv(good)
        series = session.samples.snapshot()["ch01"]
        self.assertEqual(series["raw"].tolist(), [-32768])
        self.assertEqual(series["missing"].tolist(), [False])
        self.assertEqual(session.wave_sequence.stats["missing_frames"], 0)
        self.assertEqual(session.errors, 1)

        # A second malformed frame without a valid copy is still reported after the window.
        session._recv(replace(bad, data=bytes.fromhex("0800"), received=0.11, source_time=0.11))
        session._recv(self.waveform(8, WAVE_IDS[1], 0.11))
        session._publish_wave(session.wave_sequence.flush(force=True))
        self.assertEqual(session.samples.snapshot()["ch01"]["missing"].tolist(), [False, True])
        self.assertEqual(session.wave_sequence.stats["missing_frames"], 1)

    def test_reordered_fragment_within_window_keeps_valid_points_and_reset_breaks(self):
        session = self.session(4)
        for seq, group, t, receipt in (
            (4000, 0, 10., 20.), (4001, 0, 10.01, 20.01),
            (4000, 1, 10., 20.02), (4001, 1, 10.01, 20.03),
            (0, 0, 10.03, 21.1), (0, 1, 10.03, 21.11),
        ):
            session._recv(self.waveform(seq, WAVE_IDS[group], t, received=receipt))
        series = session.samples.snapshot()["ch04"]
        self.assertEqual(series["missing"].tolist(), [False, False, True, False])
        self.assertEqual(session.wave_sequence.stats["missing_frames"], 0)
        self.assertEqual(session.wave_sequence.stats["sequence_anomalies"], 2)

    def test_independent_wave_ids_and_little_endian_steady_values(self):
        session = self.session(4)
        session._recv(self.waveform(0x1234, WAVE_IDS[0], 1.0, -1234))
        session._recv(self.waveform(0x0042, WAVE_IDS[1], 1.1, 0x1234))
        snapshot = session.samples.snapshot()
        self.assertEqual(snapshot["ch01"]["sequence"].tolist(), [0x1234])
        self.assertEqual(snapshot["ch01"]["raw"].tolist(), [-1234])
        self.assertEqual(snapshot["ch04"]["sequence"].tolist(), [0x0042])
        self.assertEqual(snapshot["ch04"]["raw"].tolist(), [0x1234])
        self.assertEqual(session.wave_sequence.stats["sequence_anomalies"], 0)

        for identifier, payload, expected in (
            (STEADY_IDS[0], "34 12 23 01 FE FF 00 80", (0x0123, -2, -32768)),
            (STEADY_IDS[1], "42 00 FF 7F 00 00 FF FF", (32767, 0, -1)),
        ):
            session._recv(Frame(2.0, identifier, False, 8, bytes.fromhex(payload)))
            self.assertEqual(session.steady_snapshot()[identifier][1], expected)

    def test_gap_decimation_fft_and_recording_roundtrip_with_duplicate_names(self):
        session = self.session(4)
        frame_count = 400
        for seq in range(frame_count):
            stamp = 10.0 + seq * 0.01
            for identifier in WAVE_IDS[:2]:
                if identifier == WAVE_IDS[1] and seq in (95, 96, 200):
                    continue
                val = round(1200 * np.sin(2 * np.pi * 10 * (stamp - 10) + 0.3))
                session._recv(self.waveform(seq, identifier, stamp, val))
        signals = tuple(replace(signal, name="同名", unit="A", scale=0.01) for signal in session.signals)
        snapshot = session.samples.snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wave.csv"
            export_wave(path, snapshot, signals)
            with path.open(encoding="utf-8", newline="") as stream:
                reader = csv.DictReader(stream)
                self.assertEqual(tuple(reader.fieldnames), WAVE_HEADER)
                rows = list(reader)
            self.assertTrue(all(not row["raw_int16"] for row in rows if row["missing"] == "1"))
            self.assertTrue(all(row["plot"] == "1" for row in rows))
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=WAVE_HEADER)
                writer.writeheader()
                for row in rows:
                    row["plot"] = "4"
                    writer.writerow(row)
            replay_signals, replay = load_wave(path)
            self.assertTrue(all(signal.plot == 3 for signal in replay_signals))
            self.assertEqual([(s.id, s.name, s.scale) for s in replay_signals], [(s.id, s.name, s.scale) for s in signals])
            np.testing.assert_array_equal(replay.snapshot()["ch04"]["missing"], snapshot["ch04"]["missing"])
        data = snapshot["ch04"]
        x, y = WavePage._display_data(data["time"], data["value"], (10, 14), 9)
        self.assertEqual(np.count_nonzero(~np.isfinite(y)), 2)
        self.assertEqual(len(x), len(y))
        result = measure(data["time"], data["value"] * 0.01, None, "hann")
        self.assertAlmostEqual(result.spectrum.harmonics[0].frequency, 10, delta=0.025)
        self.assertAlmostEqual(result.spectrum.harmonics[0].amplitude, 12, delta=0.04)

    def test_receiver_timestamps_only_support_estimates_if_intervals_are_stable(self):
        normal = np.arange(1024) / 4000
        times = normal + np.sin(np.arange(1024) * 0.8) * 0.00011
        values = np.sin(2 * np.pi * 1200 * times)
        self.assertIsNone(measure(times, values, None, "hann").spectrum)
        rejected = measure(times, values, None, "hann", trusted=False)
        self.assertIsNone(rejected.spectrum)
        self.assertIsNone(rejected.frequency)
        self.assertIsNotNone(rejected.rms)
        result = measure(normal, np.sin(2 * np.pi * 100 * normal), window="hann", trusted=False)
        self.assertAlmostEqual(result.frequency, 100, delta=0.1)
        self.assertIsNotNone(result.spectrum)

    def test_reserved_tx_only_and_eeprom_cancellation(self):
        session = self.session()
        diagnostic = Frame(0, SIM_DIAGNOSTIC, False, 1, b"\x00", "TX")
        self.assertTrue(session._send_raw(1, diagnostic))
        self.assertFalse(session._send_raw(1, session.codec.request(False, 0, None)))
        session.eeprom.start([Job(1, -1), Job(2)])
        session.eeprom.poll()
        self.assertFalse(session._send_raw(1, diagnostic))
        session.eeprom.cancel()
        session.eeprom.accept(Reply(2, 1, -1, -1, 0))
        self.assertEqual(session.events.queue[-1][0:4], ("aborted", 1, 2, (2,)))
        session.flash_pending.set()
        self.assertFalse(session._send_raw(1, diagnostic))
        with self.assertRaisesRegex(RuntimeError, "烧录"):
            session.enqueue("raw_send", (1, diagnostic))

    def test_command_queue_backpressure(self):
        session = self.session()
        for _ in range(256):
            session.enqueue("capture", True)
        with self.assertRaisesRegex(RuntimeError, "队列已满"):
            session.enqueue("flash", "something.hex")
        self.assertFalse(session.flash_pending.is_set())

    def test_recorder_overflow_and_io_failure_are_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "record.csv"
            done = []
            writer = CsvRecorder(path, ("raw",), lambda p, error: done.append((p, error)))
            writer.queue = Queue(maxsize=2)
            for value in (10, 11, 12):
                writer.append(((value,),))
            writer.start()
            writer.join(2)
            self.assertFalse(writer.is_alive())
            self.assertIn("队列已满", done[-1][1])
            self.assertEqual(path.read_text(encoding="utf-8").splitlines(), ["raw", "10", "11"])
            # An existing destination and a failed create must be surfaced, not reported as success.
            another = CsvRecorder(path, ("raw",), lambda p, error: done.append((p, error)))
            another.start()
            another.join(2)
            self.assertFalse(another.is_alive())
            self.assertTrue(done[-1][1])

    def test_boot_commit_reset_progress_and_no_duplicate_program(self):
        image = bytes(range(32))
        target = BootSimulator({BEGIN: "drop", DATA: "duplicate", FINISH: "delay"})
        progress = []
        flash_image(target, image, crc32(image), 1.0, report=lambda message, percent: progress.append((message, percent)))
        self.assertTrue(target.verified)
        self.assertEqual(target.image, image)
        self.assertLess(max(value for _, value in progress if value is not None), 100)
        with self.assertRaisesRegex(RuntimeError, "重启应答"):
            flash_image(BootSimulator({BOOT: "reset"}), image, crc32(image), 1.0)
        for op, fault in ((DATA, "program"), (FINISH, "crc"), (BEGIN, "disconnect")):
            with self.assertRaises((RuntimeError, OSError)):
                flash_image(BootSimulator({op: fault}), image, crc32(image), 1.0)

    def test_boot_discovery_timeout_never_sends_begin(self):
        target = Mock()
        target.recv.return_value = None
        now = [0.0]

        def recv(timeout):
            now[0] += timeout
            return None

        target.recv.side_effect = recv
        with patch("can_flash.monotonic", side_effect=lambda: now[0]):
            with self.assertRaisesRegex(BootloaderDiscoveryError, "未发送应用区擦除命令"):
                flash_image(target, bytes(16), 0, 2, report=lambda *_: None)
        requests = [call.args[0] for call in target.send.call_args_list]
        self.assertTrue(any(frame.can_id == APP_ENTER_ID for frame in requests))
        self.assertTrue(any(frame.can_id == BOOT_REQUEST for frame in requests))
        self.assertTrue(all(frame.can_id == APP_ENTER_ID or frame.data[0] == INFO for frame in requests))

    def test_flash_ignores_application_frames_until_restart(self):
        for restart_ack_lost in (False, True):
            with self.subTest(restart_ack_lost=restart_ack_lost):
                session = self.session()
                session.mode = "pcan"
                before = self.waveform(0, STEADY_IDS[0], 1, 123)
                after = self.waveform(1, STEADY_IDS[0], 2, 456)
                session.transport.recv.side_effect = [before, after]

                def program(transport, *_args, **_kwargs):
                    self.assertIs(transport.recv(0.1), before)
                    self.assertEqual(session.steady_snapshot(), {})
                    if restart_ack_lost:
                        raise BootRestartError("未收到重启应答")

                with patch("motorcan.session.flash_image", side_effect=program):
                    session._flash(("app.hex", bytes(16), 0))
                self.assertEqual(session.events.queue[-1][:2], ("flash_finished", True))
                self.assertEqual(session.steady_snapshot()[STEADY_IDS[0]][1], (456, 456, 456))

    def test_flash_reports_when_application_does_not_restart(self):
        session = self.session()
        session.mode = "pcan"
        session.transport.recv.return_value = None
        with patch("motorcan.session.flash_image"), patch("motorcan.session.monotonic", side_effect=(0.0, 6.0)):
            session._flash(("app.hex", bytes(16), 0))
        result = session.events.queue[-1]
        self.assertEqual(result[:2], ("flash_finished", False))
        self.assertIn("镜像已校验并提交，但重启后未收到应用帧", result[2])

    def test_flash_preserves_queued_eeprom_abort_event(self):
        session = self.session()
        session.commands.put(("batch", [Job(3), Job(5)]))
        session.flash_pending.set()
        session._commands()
        self.assertEqual(session.events.queue[-1][:4], ("aborted", 0, 2, (3, 5)))

    def test_boot_transfer_timeout_allows_new_begin(self):
        now = [0.0]
        target = BootSimulator(clock=lambda: now[0])
        exchange(target, BEGIN, 0, 16)
        exchange(target, DATA, 0, b"\0" * 4)
        now[0] = 11.0
        exchange(target, BEGIN, 0, 16)
        self.assertEqual(len(target.image), 0)

    def test_little_endian_partial_word_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "partial.hex"
            path.write_text("\n".join((hex_record(4, 0, bytes.fromhex("0012")),
                            hex_record(0, 0, bytes.fromhex("49000800")),
                            hex_record(0, 0x10, bytes.fromhex("561F")),
                            hex_record(0, 0x21, b"\xAA"), hex_record(1, 0, b""))))
            with self.assertRaisesRegex(ValueError, "不完整"):
                load_hex_image(path)

    def test_pcan_status_decode_without_hardware(self):
        transport = PcanTransport.__new__(PcanTransport)
        transport.bus = Mock()
        for code, fatal, word in ((0x10, True, "BUS-OFF"), (0x40, False, "溢出"), (0x1400, True, "句柄")):
            transport.bus.status.return_value = code
            result, text = transport.driver_status()
            self.assertEqual(result, fatal)
            self.assertIn(word, text)
            self.assertIn("未知", text)


if __name__ == "__main__":
    unittest.main()
