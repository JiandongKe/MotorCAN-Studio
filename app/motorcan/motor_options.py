"""电机控制下拉选项的默认值和 JSON 配置。"""
from dataclasses import asdict, dataclass

from .config import boolean, integer, read_json, records, string, write_json


CATEGORIES = {"request": "控制请求", "angle_source": "角度观测器", "sensor": "位置传感器"}


@dataclass(frozen=True)
class MotorOption:
    value: int
    name: str
    enabled: bool = True

    @classmethod
    def parse(cls, item):
        return cls(integer(item["value"], 0, 255, "枚举数值"), string(item["name"], "显示名称"),
                   boolean(item["enabled"], "启用状态"))


DEFAULT_OPTIONS = {
    "request": tuple(MotorOption(value, name) for value, name in enumerate((
        "STOP · 停机", "CAL_OFFSET · 零漂采样", "VF_RUN · VF运行", "IF_RUN · IF运行",
        "HALL_STUDY · 霍尔自学习", "Encoder_STUDY · 编码器自学习", "SPEED_RUN · 转速闭环",
    ))),
    "angle_source": tuple(MotorOption(value, name) for value, name in enumerate((
        "NONE", "VEBO", "HSMO", "ENCODER", "HALL",
    ))),
    "sensor": tuple(MotorOption(value, name) for value, name in enumerate(("Non", "Hall", "RS485", "ABZ"))),
}


def parse_options(document):
    result = {}
    for key, label in CATEGORIES.items():
        try:
            result[key] = records(document, key, MotorOption.parse, lambda option: option.value)
        except ValueError as error:
            raise ValueError(f"{label}：{error}") from error
    if not any(option.value == 0 and option.enabled for option in result["request"]):
        raise ValueError("控制请求必须保留并启用 STOP（0）")
    return result


def load_options(path):
    try:
        return parse_options(read_json(path))
    except FileNotFoundError:
        return DEFAULT_OPTIONS


def save_options(path, document):
    options = parse_options(document)
    write_json(path, {"schema_version": 1, **{key: [asdict(item) for item in rows] for key, rows in options.items()}})
    return options
