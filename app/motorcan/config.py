"""JSON schemas shared by the GUI, firmware profile and simulator."""
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass, asdict
from pathlib import Path

from .wire import (DLC, EEPROM_READ, EEPROM_REQUEST, EEPROM_RESPONSE, EEPROM_WRITE,
                   PARAM_ENDIAN, SIM_WAVE_IDS, STEADY_IDS, WAVE_ENDIAN, WAVE_IDS, WORD_OFFSETS)

INT16_MIN = -32768
INT16_MAX = 32767
MAX_PLOT_GROUPS = 3

CONFIG_DIR = Path(__file__).resolve().parent.parent / "configs"


def read_json(path):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"JSON 字段重复：{key}")
            result[key] = value
        return result

    try:
        with open(path, encoding="utf-8-sig") as source:
            document = json.load(source, object_pairs_hook=pairs)
            if isinstance(document, dict) and "schema_version" in document:
                integer(document["schema_version"], 1, 1, "schema_version")
            return document
    except json.JSONDecodeError as error:
        raise ValueError(f"JSON 第 {error.lineno} 行、第 {error.colno} 列：{error.msg}") from error


def write_json(path, value):
    path = Path(path).resolve()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as output:
        temporary = Path(output.name)
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2,
                                         allow_nan=False) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def integer(value, low, high, field, hexadecimal=False):
    if hexadecimal and isinstance(value, str) and re.fullmatch(r"0[xX][0-9a-fA-F]{1,8}", value):
        value = int(value, 16)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field} 必须为 {low}～{high} 的整数")
    return value


def string(value, field, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise ValueError(f"{field} 必须为{'字符串' if empty else '非空字符串'}")
    return value.strip()


def boolean(value, field):
    if type(value) is not bool:
        raise ValueError(f"{field} 必须是 true 或 false")
    return value


def byte_order(value):
    if value not in ("big", "little"):
        raise ValueError("byte_order 必须是 big 或 little")
    return value


def can_id(value, extended, field="can_id"):
    return integer(value, 0, 0x1FFFFFFF if extended else 0x7FF, field, True)


def records(document, key, parser, identity):
    if not isinstance(document, dict) or not isinstance(document.get(key), list):
        raise ValueError(f"JSON 必须包含 {key} 数组")
    result, seen = [], set()
    for position, item in enumerate(document[key], 1):
        try:
            if not isinstance(item, dict):
                raise ValueError("必须为对象")
            parsed = parser(item)
            unique = identity(parsed)
            if unique in seen:
                raise ValueError(f"标识重复：{unique}")
            seen.add(unique)
            result.append(parsed)
        except (ValueError, KeyError, OverflowError) as error:
            raise ValueError(f"{key} 第 {position} 项：{error}") from error
    return tuple(result)


@dataclass(frozen=True)
class Signal:
    id: str
    name: str
    can_id: int
    offset: int
    type: str
    byte_order: str
    unit: str
    scale: float
    visible: bool
    color: str
    extended: bool = False
    dlc: int | None = None
    plot: int = 1

    def __post_init__(self):
        plot = integer(self.plot, 1, 32, "plot")
        if plot > MAX_PLOT_GROUPS:
            object.__setattr__(self, "plot", MAX_PLOT_GROUPS)

    @classmethod
    def parse(cls, item):
        if item["type"] != "int16":
            raise ValueError("type 必须是 int16")
        extended = boolean(item.get("extended", False), "extended")
        offset = integer(item["offset"], 0, 6, "offset")
        dlc = item.get("dlc")
        if dlc is not None:
            dlc = integer(dlc, offset + 2, 8, "dlc")
        scale = item.get("scale", 1)
        if type(scale) not in (int, float) or not math.isfinite(scale * 32768.0):
            raise ValueError("scale 必须是缩放 int16 后仍为有限值的数字")
        color = item["color"]
        if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise ValueError("color 必须为 #RRGGBB")
        return cls(string(item["id"], "id"), string(item["name"], "name"),
                   can_id(item["can_id"], extended), offset, "int16",
                   byte_order(item["byte_order"]), string(item["unit"], "unit", True),
                   float(scale), boolean(item["visible"], "visible"), color, extended,
                   dlc, item.get("plot", 1))


@dataclass(frozen=True)
class Parameter:
    index: int
    name: str
    group: str
    type: str
    default: int
    minimum: int
    maximum: int
    description: str
    unit: str = ""
    stored: bool = True

    @classmethod
    def parse(cls, item):
        if item["type"] not in ("int16", "uint16"):
            raise ValueError("type 必须是 int16")
        low = integer(item["minimum"], 0 if item["type"] == "uint16" else INT16_MIN, INT16_MAX, "minimum")
        high = integer(item["maximum"], low, INT16_MAX, "maximum")
        return cls(integer(item["index"], 0, 65535, "index", True),
                   string(item["name"], "name"), string(item["group"], "group"), "int16",
                   integer(item["default"], low, high, "default"), low, high,
                   string(item["description"], "description", True),
                   string(item.get("unit", ""), "unit", True),
                   boolean(item.get("stored", True), "stored"))


@dataclass(frozen=True)
class ProtocolSpec:
    request_id: int
    response_id: int
    request_extended: bool
    response_extended: bool
    byte_order: str
    read_opcode: int
    write_opcode: int
    success_status: int
    timeout_ms: int
    statuses: dict

    @classmethod
    def parse(cls, item):
        if not isinstance(item, dict):
            raise ValueError("协议 JSON 必须为对象")
        try:
            tx = boolean(item.get("request_extended", False), "request_extended")
            rx = boolean(item.get("response_extended", False), "response_extended")
            request = can_id(item["request_id"], tx, "request_id")
            response = can_id(item["response_id"], rx, "response_id")
            read = integer(item["read_opcode"], 0, 255, "read_opcode")
            write = integer(item["write_opcode"], 0, 255, "write_opcode")
            if read == write or (request, tx) == (response, rx):
                raise ValueError("读写操作码以及请求和应答帧标识必须分别不同")
            statuses = item.get("statuses", {})
            if not isinstance(statuses, dict) or any(
                not re.fullmatch(r"0|[1-9][0-9]{0,2}", key) or int(key) > 255
                or not isinstance(value, str) or not value.strip()
                for key, value in statuses.items()
            ):
                raise ValueError("statuses 必须为 0～255 状态码到说明的对象")
            return cls(request, response, tx, rx, byte_order(item["byte_order"]), read, write,
                       integer(item["success_status"], 0, 255, "success_status"),
                       integer(item["timeout_ms"], 20, 30000, "timeout_ms"), statuses)
        except KeyError as error:
            raise ValueError(f"协议缺少字段 {error.args[0]}") from error


def fixed_protocol():
    return ProtocolSpec(EEPROM_REQUEST, EEPROM_RESPONSE, False, False, PARAM_ENDIAN,
                        EEPROM_READ, EEPROM_WRITE, 0, 100, {
                            "0": "成功", "1": "操作码无效", "2": "参数 ID 未定义",
                            "3": "参数值超出范围", "4": "EEPROM 读取失败", "5": "EEPROM 写入失败",
                            "6": "EEPROM 与 RAM 不一致", "7": "回读值与写入目标不一致",
                        })


def fixed_signals(mode, count):
    identifiers = SIM_WAVE_IDS if mode == "sim" else WAVE_IDS
    return tuple(Signal(f"ch{i+1:02}", f"CH{i+1}", identifiers[i // 3], WORD_OFFSETS[i % 3],
                        "int16", WAVE_ENDIAN, "", 1.0, True,
                        f"#{(0x237FC5 + 0x9E3779 * i) & 0xFFFFFF:06X}", dlc=DLC, plot=i // 8 + 1)
                 for i in range(count))


def load_signals(path):
    return records(read_json(path), "signals", Signal.parse, lambda item: item.id)


def load_parameters(path):
    return records(read_json(path), "parameters", Parameter.parse, lambda item: item.index)


def save_signals(path, signals):
    write_json(path, {"signals": [asdict(signal) for signal in signals]})


def check_routing(signals, spec):
    reserved = {(spec.request_id, spec.request_extended), (spec.response_id, spec.response_extended)}
    steady = {(identifier, False) for identifier in STEADY_IDS}
    if reserved & steady:
        raise ValueError("EEPROM 协议 CAN ID 与稳态上传值冲突")
    colors = {}
    for signal in signals:
        if (signal.can_id, signal.extended) in reserved:
            raise ValueError(f"波形 {signal.id} 的 CAN ID 与 EEPROM 协议冲突")
        if (signal.can_id, signal.extended) in steady:
            raise ValueError(f"波形 {signal.id} 的 CAN ID 与稳态上传值冲突")
        color = signal.color.upper()
        if color in colors:
            raise ValueError(f"波形 {signal.id} 与 {colors[color]} 的曲线颜色重复：{color}")
        colors[color] = signal.id

