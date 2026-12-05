"""PCAN transport and simulation of a configured classical CAN controller."""
from collections import deque
from math import sin
from time import monotonic, sleep, time

import can

from .motor_command import valid_motor_payload
from .protocol import Frame, Reply, STEADY_IDS, STEADY_PERIOD, validate_monitor_frame
from .wire import (APP_ENTER, APP_ENTER_ID, BOOT_MAGIC, BOOT_REQUEST, DLC, EEPROM_READ,
                   EEPROM_REQUEST, EEPROM_WRITE, MOTOR_CONTROL_ID, REAL_REQUESTS, SIM_WAVE_IDS, WAVE_ENDIAN)


def pcan_channels():
    return sorted({entry["channel"] for entry in can.detect_available_configs("pcan")})


class PcanTransport:
    def __init__(self, channel, bitrate):
        self.bus = can.Bus(interface="pcan", channel=channel, bitrate=bitrate, fd=False,
                           receive_own_messages=False, ignore_config=True)

    def recv(self, timeout):
        message = self.bus.recv(timeout)
        if message is None:
            return None
        kind = "数据"
        if message.is_error_frame:
            kind = "错误"
        elif message.is_remote_frame:
            kind = "远程"
        elif message.is_fd:
            kind = "FD"
        return Frame(message.timestamp or time(), message.arbitration_id, message.is_extended_id,
                     message.dlc, bytes(message.data), "RX" if message.is_rx else "TX", kind, monotonic())

    def driver_status(self):
        from can.interfaces.pcan import basic

        def numeric(code):
            return int(getattr(code, "value", code))

        code = numeric(self.bus.status())
        if not code:
            return False, ""
        flags = (
            (numeric(basic.PCAN_ERROR_BUSOFF), "BUS-OFF"),
            (numeric(basic.PCAN_ERROR_BUSPASSIVE), "BUS-PASSIVE"),
            (numeric(basic.PCAN_ERROR_BUSHEAVY), "总线警告"),
            (numeric(basic.PCAN_ERROR_QOVERRUN), "驱动接收队列溢出"),
            (numeric(basic.PCAN_ERROR_OVERRUN), "CAN 控制器接收溢出"),
            (numeric(basic.PCAN_ERROR_INITIALIZE), "通道已失去初始化状态"),
            (numeric(basic.PCAN_ERROR_ILLHW), "硬件句柄无效"),
        )
        labels = [label for mask, label in flags if (code & mask) == mask]
        fatal_mask = numeric(basic.PCAN_ERROR_BUSOFF) | numeric(basic.PCAN_ERROR_INITIALIZE)
        fatal = bool(code & fatal_mask) or (code & numeric(basic.PCAN_ERROR_ILLHW)) == numeric(basic.PCAN_ERROR_ILLHW)
        return fatal, f"PCAN 状态 0x{code:X} · {' / '.join(labels) or '驱动报告异常'} · 硬件丢帧数未知"

    def send(self, frame):
        if (frame.extended or frame.can_id not in REAL_REQUESTS
                or not frame.valid_data or frame.dlc != DLC or frame.direction != "TX"):
            raise ValueError("业务发送需要使用固定协议的标准数据帧")
        if frame.can_id == EEPROM_REQUEST:
            valid = (frame.data[0] in (EEPROM_READ, EEPROM_WRITE) and frame.data[1] == 0
                     and frame.data[6:] == bytes(2)
                     and (frame.data[0] != EEPROM_READ or frame.data[4:6] == bytes(2)))
        elif frame.can_id == BOOT_REQUEST:
            valid = 1 <= frame.data[0] <= 5 and frame.data[3] == 0
        elif frame.can_id == MOTOR_CONTROL_ID:
            valid = valid_motor_payload(frame.data)
        else:
            valid = (frame.can_id == APP_ENTER_ID and frame.data ==
                     bytes((APP_ENTER, 0, 0, 0)) + BOOT_MAGIC.to_bytes(4, "little"))
        if not valid:
            raise ValueError("固定协议请求载荷无效")
        self._send_message(frame)

    def send_raw(self, frame):
        validate_monitor_frame(frame)
        self._send_message(frame)

    def _send_message(self, frame):
        self.bus.send(can.Message(arbitration_id=frame.can_id, is_extended_id=frame.extended,
                                  dlc=frame.dlc, is_remote_frame=frame.kind == "远程",
                                  data=frame.data, check=True), timeout=0.05)

    def close(self):
        self.bus.shutdown()


class Simulator:
    def __init__(self, signals, parameters, codec, rate=200):
        from .protocol import WaveDecoder

        self.codec = codec
        self.groups = list(WaveDecoder(signals).frames.items())
        self.values = {}
        self.set_parameters(parameters)
        self.replies = deque()
        self.injected = deque()
        self.sample_period = 1 / rate
        self.period = self.sample_period / max(1, len(self.groups))
        self.due = self.started = monotonic()
        self.frame_number = 0
        self.steady_due = [self.started] * len(STEADY_IDS)
        self.steady_sequence = [0] * len(STEADY_IDS)
        self.fault = ""

    def recv(self, timeout):
        deadline = monotonic() + timeout
        while True:
            now = monotonic()
            if self.injected:
                return self.injected.popleft()
            if self.replies and self.replies[0][0] <= now:
                _, payload = self.replies.popleft()
                return Frame(time(), *self.codec.response_key, 8, payload)
            for index, due in enumerate(self.steady_due):
                if due <= now:
                    self.steady_due[index] = now + STEADY_PERIOD
                    values = ((482, 1500, 0), (126, -8, 250))[index]
                    sequence = self.steady_sequence[index]
                    self.steady_sequence[index] = (sequence + 1) & 0xFFFF
                    payload = sequence.to_bytes(2, WAVE_ENDIAN) + b"".join(
                        value.to_bytes(2, WAVE_ENDIAN, signed=True) for value in values
                    )
                    return Frame(time(), STEADY_IDS[index], False, 8, payload)
            if self.groups and self.due <= now:
                self.due = max(self.due + self.period, now - self.period * len(self.groups))
                key, signals = self.groups[self.frame_number % len(self.groups)]
                sequence = self.frame_number // len(self.groups)
                self.frame_number += 1
                size = max(item.dlc or item.offset + 2 for item in signals)
                data = bytearray(size)
                source_time = self.started + sequence * self.sample_period
                phase = sequence * self.sample_period * 6
                for item in signals:
                    raw = round(25000 * sin(phase + item.offset * 0.45 + key[0] * 0.7))
                    data[item.offset:item.offset + 2] = raw.to_bytes(2, item.byte_order, signed=True)
                if key[0] in SIM_WAVE_IDS and not key[1] and min(s.offset for s in signals) >= 2:
                    data[:2] = (sequence & 65535).to_bytes(2, WAVE_ENDIAN)
                return Frame(time(), *key, size, bytes(data), received=now, source_time=source_time)
            if now >= deadline:
                return None
            due = min(deadline, *self.steady_due)
            if self.groups:
                due = min(due, self.due)
            if self.replies:
                due = min(due, self.replies[0][0])
            sleep(max(0, due - now))

    def set_parameters(self, parameters):
        self.parameters = {spec.index: spec for spec in parameters}
        for spec in self.parameters.values():
            self.values.setdefault(spec.index, spec.default)

    def send(self, frame):
        if frame.key != self.codec.request_key or not frame.valid_data or frame.dlc != DLC:
            return
        data, order = frame.data, self.codec.spec.byte_order
        opcode, index = data[0], int.from_bytes(data[2:4], order)
        target = int.from_bytes(data[4:6], order, signed=True)
        if data[1] or data[6:] != bytes(2) or (opcode == EEPROM_READ and target != 0):
            return
        fault, self.fault = self.fault, ""
        if fault == "timeout":
            return
        spec = self.codec.spec
        status, value = spec.success_status, 0
        parameter = self.parameters.get(index)
        eeprom = 0
        if opcode not in (spec.read_opcode, spec.write_opcode):
            status = 1
        elif parameter is None:
            status = 2
        else:
            value = self.values[index]
            eeprom = value
            if fault == "error":
                status = 4 if opcode == spec.read_opcode else 5
                eeprom = 0 if parameter.stored else value
            elif opcode == spec.write_opcode:
                if parameter.minimum <= target <= parameter.maximum:
                    self.values[index] = value = eeprom = target
                else:
                    status = 3
                    eeprom = 0 if parameter.stored else value
        payload = self.codec.response_payload(Reply(opcode, index, eeprom, value, status))
        delay = 0.016 if opcode == spec.write_opcode and status == 0 else 0.008
        self.replies.append((monotonic() + delay, payload))

    def close(self):
        pass

