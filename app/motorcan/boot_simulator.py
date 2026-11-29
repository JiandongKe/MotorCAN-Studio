"""Deterministic in-memory counterpart of the F280039C Bootloader."""
from collections import deque
from time import monotonic
from zlib import crc32

from can_flash import (
    APP_END, APP_START, BEGIN, BOOT, DATA, DATA_BYTES, FINISH, INFO, PROGRAM_GRANULE,
    PROTOCOL_MAGIC, REQUEST_ID, RESPONSE_ID,
)
from .protocol import Frame
from .wire import DLC


class BootSimulator:
    def __init__(self, faults=None, clock=monotonic):
        self.clock = clock
        self.faults = dict(faults or {})
        self.replies = deque()
        self.previous = None
        self.expected = 0
        self.image = bytearray()
        self.receiving = self.verified = False
        self.online = True
        self.last_activity = self.clock()

    def _handle(self, opcode, sequence, value, data, fault):
        if opcode in (INFO, BOOT) and (sequence or value):
            return 1, 0
        if opcode == INFO:
            return 0, PROTOCOL_MAGIC
        if opcode == BEGIN:
            if self.receiving or sequence:
                return 2, 0
            if not 0 < value <= APP_END - APP_START or value % PROGRAM_GRANULE:
                return 3, 0
            self.verified = False
            if fault == "program":
                return 4, 0
            self.expected = value
            self.image.clear()
            self.receiving = True
            return 0, 0
        if opcode == DATA:
            if not self.receiving or sequence * DATA_BYTES != len(self.image) or len(self.image) >= self.expected:
                return 2, 0
            self.image.extend(data)
            if fault == "program":
                self.receiving = False
                return 4, 0
            return 0, len(self.image)
        if opcode == FINISH:
            if not self.receiving or sequence * DATA_BYTES != self.expected or len(self.image) != self.expected:
                return 2, 0
            self.receiving = False
            detail = crc32(self.image)
            if detail != value or fault == "crc":
                return 5, detail
            self.verified = True
            return 0, detail
        if opcode == BOOT:
            return (0 if self.verified and not self.receiving else 6), 0
        return 1, 0

    def send(self, frame):
        if frame.key != (REQUEST_ID, False) or not frame.valid_data or frame.dlc != DLC:
            return
        opcode = frame.data[0]
        fault = self.faults.pop(opcode, "")
        if fault == "disconnect" or not self.online:
            self.online = False
            raise OSError("模拟 Bootloader 已断开")
        now = self.clock()
        if self.receiving and now - self.last_activity >= 10:
            self.receiving = False
            self.previous = None
        if self.previous is not None and frame.data == self.previous[0]:
            reply = self.previous[1]
        else:
            sequence = int.from_bytes(frame.data[1:3], "little")
            value = int.from_bytes(frame.data[4:], "little")
            status, detail = (1, 0) if frame.data[3] else self._handle(opcode, sequence, value, frame.data[4:], fault)
            payload = frame.data[:3] + bytes((status,)) + detail.to_bytes(4, "little")
            reply = Frame(0, RESPONSE_ID, False, DLC, payload)
            if status == 0 and opcode != INFO:
                self.previous = frame.data, reply
        if reply.data[3] == 0:
            self.last_activity = now
        if fault not in ("drop", "reset"):
            self.replies.append((now + (0.05 if fault == "delay" else 0), reply))
            if fault == "duplicate":
                self.replies.append((now, reply))
        if fault == "reset":
            self.faults[opcode] = "reset"

    def recv(self, timeout):
        from time import sleep
        if not self.online:
            raise OSError("模拟 Bootloader 已断开")
        if not self.replies:
            return None
        due, reply = self.replies[0]
        delay = due - self.clock()
        if delay > timeout:
            return None
        if delay > 0:
            sleep(delay)
        self.replies.popleft()
        return reply
