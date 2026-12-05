"""One outstanding EEPROM request with ordered batches and firmware verification."""
from collections import deque
from dataclasses import dataclass
from time import monotonic


OUT_OF_RANGE_STATUS = 3


@dataclass(frozen=True)
class Job:
    index: int
    value: int | None = None


class EepromQueue:
    def __init__(self, codec, send, emit, clock=monotonic):
        self.codec = codec
        self.send = send
        self.emit = emit
        self.clock = clock
        self.queue = deque()
        self.current = None
        self.cancelled = False

    def start(self, jobs):
        if self.current is not None or self.queue:
            raise RuntimeError("已有 EEPROM 操作")
        self.queue.extend(jobs)
        self.total, self.done = len(jobs), 0
        self.cancelled = False

    def cancel(self):
        if self.current is not None:
            self.cancelled = True
            self.emit("cancelling")
        elif self.queue:
            self.fail("已取消，剩余请求未发送")

    def poll(self, *, start_next=True):
        if self.current is not None and self.clock() >= self.deadline:
            suffix = "，写入结果未知" if self.current.value is not None else ""
            self.fail(f"等待设备应答超时{suffix}")
        if start_next and self.current is None and self.queue:
            self.current = self.queue.popleft()
            self.emit("pending", self.current.index)
            self._send()

    def _send(self):
        job = self.current
        write = job.value is not None
        frame = self.codec.request(write, job.index, job.value)
        self.expected = frame.data[0], job.index
        self.deadline = self.clock() + self.codec.spec.timeout_ms / 1000
        try:
            self.send(frame)
        except Exception as error:
            suffix = "，写入结果未知" if write else ""
            self.fail(f"发送失败：{error}{suffix}")

    def accept(self, reply):
        if self.current is None or (reply.opcode, reply.index) != self.expected:
            return False
        if self.clock() >= self.deadline:
            self.poll(start_next=False)
            return False
        job = self.current
        warning = ""
        if reply.status != self.codec.spec.success_status:
            reason = self.codec.spec.statuses.get(str(reply.status), "未知状态")
            if reply.status in (6, 7):
                reason += f" · EEPROM {reply.eeprom_value} / RAM {reply.ram_value}"
            message = f"设备状态 {reply.status}（{reason}）"
            if reply.status == 6 and job.value is None:
                warning = message
            else:
                actual = reply.ram_value if reply.status in (3, 4, 5, 6, 7) else None
                self.fail(message, actual, device_status=reply.status)
                return True
        elif (reply.eeprom_value != reply.ram_value
              or job.value is not None and reply.ram_value != job.value):
            self.fail(f"应答值不一致 · EEPROM {reply.eeprom_value} / RAM {reply.ram_value}",
                      reply.ram_value)
            return True

        self.done += 1
        self.emit("result", job.index, reply.ram_value, job.value is not None,
                  self.done, self.total, warning)
        self.current = None
        if self.cancelled and self.queue:
            self.fail("已在事务边界取消，剩余请求未发送")
        elif not self.queue:
            self.emit("finished", self.done, self.total)
        return True

    def fail(self, reason, actual=None, *, device_status=None):
        if self.current is None and not self.queue:
            return
        failed = self.current.index if self.current is not None else None
        if failed is not None:
            self.emit("failed", failed, reason, self.current.value is not None, actual, device_status)
        indices = tuple(job.index for job in self.queue)
        self.current = None
        self.queue.clear()
        self.emit("aborted", self.done, self.total, indices, reason, failed)

