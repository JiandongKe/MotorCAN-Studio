"""Classical CAN waveform and EEPROM codecs."""
from dataclasses import dataclass
from collections import defaultdict


from .config import can_id
from .wire import REAL_REQUESTS, STEADY_IDS, STEADY_PERIOD, WORD_OFFSETS

STEADY_OFFSETS = WORD_OFFSETS


@dataclass(frozen=True, slots=True)
class Frame:
    timestamp: float
    can_id: int
    extended: bool
    dlc: int
    data: bytes
    direction: str = "RX"
    kind: str = "数据"
    received: float | None = None  # monotonic host receive time
    source_time: float | None = None  # simulator only; real firmware has no timestamp

    @property
    def key(self):
        return self.can_id, self.extended

    @property
    def valid_data(self):
        return self.kind == "数据" and 0 <= self.dlc <= 8 and self.dlc == len(self.data)


def validate_monitor_frame(frame):
    can_id(frame.can_id, frame.extended, "CAN ID")
    if not frame.extended and frame.can_id in REAL_REQUESTS:
        raise ValueError(f"CAN ID 0x{frame.can_id:03X} 为专用控制请求，请使用对应功能页面")
    remote = frame.kind == "远程" and 0 <= frame.dlc <= 8 and not frame.data
    if frame.direction != "TX" or not (frame.valid_data or remote):
        raise ValueError("请使用合法的经典 CAN 数据帧或远程帧")


class WaveDecoder:
    def __init__(self, signals):
        self.frames = defaultdict(list)
        for signal in signals:
            self.frames[signal.can_id, signal.extended].append(signal)

    def decode(self, frame):
        samples, invalid = [], []
        for signal in self.frames.get(frame.key, ()):
            if (not frame.valid_data or signal.offset + 2 > frame.dlc
                    or (signal.dlc is not None and signal.dlc != frame.dlc)):
                invalid.append(signal.id)
                continue
            raw = int.from_bytes(frame.data[signal.offset:signal.offset + 2],
                                 signal.byte_order, signed=True)
            samples.append((signal.id, frame.timestamp, raw, raw * signal.scale))
        return samples, invalid


@dataclass(frozen=True)
class Reply:
    opcode: int
    index: int
    eeprom_value: int
    ram_value: int
    status: int


class EepromCodec:
    def __init__(self, spec):
        self.spec = spec
        self.request_key = spec.request_id, spec.request_extended
        self.response_key = spec.response_id, spec.response_extended

    def request(self, write, index, value):
        opcode = self.spec.write_opcode if write else self.spec.read_opcode
        order = self.spec.byte_order
        data = (bytes((opcode, 0)) + index.to_bytes(2, order)
                + (value if write else 0).to_bytes(2, order, signed=True) + bytes(2))
        return Frame(0, *self.request_key, 8, data, "TX")

    def response_payload(self, reply):
        order = self.spec.byte_order
        return (bytes((reply.opcode, reply.status)) + reply.index.to_bytes(2, order)
                + reply.eeprom_value.to_bytes(2, order, signed=True)
                + reply.ram_value.to_bytes(2, order, signed=True))

    def unpack(self, frame):
        if frame.key != self.response_key or not frame.valid_data or frame.dlc != 8:
            raise ValueError("EEPROM 应答必须是匹配 CAN ID 的 8 字节数据帧")
        data, order = frame.data, self.spec.byte_order
        return Reply(data[0], int.from_bytes(data[2:4], order),
                     int.from_bytes(data[4:6], order, signed=True),
                     int.from_bytes(data[6:8], order, signed=True), data[1])
