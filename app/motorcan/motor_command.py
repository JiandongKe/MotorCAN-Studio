"""CAN 电机控制指令编码。"""
from dataclasses import dataclass, replace

from .config import boolean, integer
from .protocol import Frame
from .wire import DLC, MOTOR_CONTROL_ID


@dataclass(frozen=True)
class MotorCommand:
    request: int = 0
    speed: int = 0
    direction: int = 0
    angle_source: int = 0
    sensor: int = 0
    clear_fault: bool = False

    def frames(self):
        request = integer(self.request, 0, 255, "控制请求")
        speed = integer(self.speed, 0, 65535, "给定转速")
        direction = integer(self.direction, 0, 1, "旋转方向")
        angle_source = integer(self.angle_source, 0, 255, "角度观测器")
        sensor = integer(self.sensor, 0, 255, "位置传感器")
        clear_fault = boolean(self.clear_fault, "清除故障")
        if clear_fault and request != 0:
            raise ValueError("仅 STOP 请求允许清除故障")
        payload = bytes((request,)) + speed.to_bytes(2, "little")
        payload += bytes((direction, angle_source, sensor, 0, clear_fault))
        frame = Frame(0, MOTOR_CONTROL_ID, False, DLC, payload, "TX")
        # 清故障使用上升沿，同一个会话按顺序发送置位帧和复位帧。
        return (frame, replace(frame, data=payload[:-1] + b"\x00")) if clear_fault else (frame,)


def valid_motor_payload(data):
    return data[3] in (0, 1) and data[6] == 0 and (data[7] == 0 or (data[7] == 1 and data[0] == 0))
