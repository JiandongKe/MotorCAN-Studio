from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from motorcan.config import fixed_protocol
from motorcan.eeprom import EepromQueue, Job
from motorcan.motor_command import MotorCommand
from motorcan.motor_options import DEFAULT_OPTIONS, load_options, save_options
from motorcan.session import Session
from motorcan.transport import PcanTransport


class MotorControlTests(unittest.TestCase):
    def test_command_encoding_and_pcan_validation(self):
        frame, = MotorCommand(6, 1000, 0, 4, 1).frames()
        self.assertEqual((frame.can_id, frame.extended, frame.dlc, frame.direction, frame.kind),
                         (0x200, False, 8, "TX", "数据"))
        self.assertEqual(frame.data, bytes.fromhex("06 E8 03 00 04 01 00 00"))
        maximum, = MotorCommand(255, 65535, 1, 255, 255).frames()
        self.assertEqual(maximum.data, bytes.fromhex("FF FF FF 01 FF FF 00 00"))
        stop, = MotorCommand().frames()
        self.assertEqual(stop.data, bytes(8))
        for command in (MotorCommand(speed=-1), MotorCommand(speed=65536), MotorCommand(angle_source=256),
                        MotorCommand(direction=2), MotorCommand(request=6, clear_fault=True)):
            with self.assertRaises(ValueError):
                command.frames()

        transport = PcanTransport.__new__(PcanTransport)
        transport.bus = Mock()
        for invalid in (replace(frame, extended=True), replace(frame, dlc=7), replace(frame, kind="远程"),
                        replace(frame, data=frame.data[:6] + b"\x01\x00"),
                        replace(frame, data=frame.data[:7] + b"\x01")):
            with self.assertRaises(ValueError):
                transport.send(invalid)
        with self.assertRaises(ValueError):
            transport.send_raw(frame)
        transport.bus.send.assert_not_called()
        transport.send(frame)
        message, = transport.bus.send.call_args.args
        self.assertEqual((message.arbitration_id, message.dlc, bytes(message.data)), (0x200, 8, frame.data))
        self.assertFalse(message.is_extended_id or message.is_remote_frame)

    def test_options_are_saved_in_order_and_invalid_changes_leave_file_intact(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "motor-control-options.json"
            self.assertEqual(load_options(path), DEFAULT_OPTIONS)
            document = {key: [asdict(option) for option in rows] for key, rows in DEFAULT_OPTIONS.items()}
            document["request"].insert(0, {"value": 154, "name": "自定义运行", "enabled": True})
            document["sensor"][1].update(enabled=False)
            options = save_options(path, document)
            current = path.read_bytes()
            self.assertEqual(load_options(path), options)
            self.assertEqual([option.value for option in options["request"][:2]], [154, 0])
            self.assertFalse(options["sensor"][1].enabled)
            for invalid in ({"value": 0, "name": "停机", "enabled": False},
                            {"value": 154, "name": "重复", "enabled": True},
                            {"value": 256, "name": "超范围", "enabled": True}):
                document["request"][1] = invalid
                with self.assertRaises(ValueError):
                    save_options(path, document)
                self.assertEqual(path.read_bytes(), current)

    def session(self):
        session = Session("pcan", "test", 500000, (), (), fixed_protocol())
        session.transport = Mock()
        session.eeprom = EepromQueue(session.codec, session._send, session.emit)
        return session

    def test_stop_supersedes_unsent_run_and_can_send_during_eeprom(self):
        session = self.session()
        session.enqueue("motor", (1, MotorCommand(request=6, speed=2000), False))
        session.eeprom.start([Job(1)])
        session.enqueue("motor", (2, MotorCommand(request=6, speed=3000, direction=1, angle_source=4,
                                                 sensor=1, clear_fault=True), True))
        session._commands()
        frame, = session.transport.send.call_args.args
        self.assertEqual((frame.can_id, frame.extended, frame.dlc, frame.data),
                         (0x200, False, 8, bytes.fromhex("00 00 00 01 04 01 00 00")))
        self.assertEqual(session.transport.send.call_count, 1)
        self.assertEqual(session.events.get_nowait(), ("motor_finished", 2, True))
        session._commands()
        self.assertEqual(session.tx, 1)

    def test_clear_fault_rearms_after_reset_frame_send_failure(self):
        session = self.session()
        clear = MotorCommand(clear_fault=True)
        session.transport.send.side_effect = (None, OSError("复位帧测试失败"), None, None, None)
        session.enqueue("motor", (1, clear, False))
        session._commands()
        self.assertTrue(session.motor_clear_high)
        self.assertEqual(session.events.get_nowait()[0], "error")
        self.assertEqual(session.events.get_nowait(), ("motor_finished", 1, False))
        session.enqueue("motor", (2, clear, False))
        session._commands()
        self.assertFalse(session.motor_clear_high)
        self.assertEqual([call.args[0].data[7] for call in session.transport.send.call_args_list], [1, 0, 0, 1, 0])
        self.assertEqual(session.events.get_nowait(), ("motor_finished", 2, True))

    def test_simulator_and_flashing_session_reject_motor_commands(self):
        session = Session("sim", "", 500000, (), (), fixed_protocol())
        with self.assertRaises(RuntimeError):
            session.enqueue("motor", (1, MotorCommand(), True))
        session = self.session()
        session.flash_pending.set()
        with self.assertRaises(RuntimeError):
            session.enqueue("motor", (1, MotorCommand(), False))
        session.transport.send.assert_not_called()
