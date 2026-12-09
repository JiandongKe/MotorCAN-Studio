"""One outstanding EEPROM request with ordered batches and firmware verification."""
from collections import deque
from dataclasses import dataclass
from time import monotonic


OUT_OF_RANGE_STATUS = 3
EEPROM_INIT_FLAG_INDEX = 0
EEPROM_INIT_REQUEST = 13579
EEPROM_INIT_COMPLETE = 12345
EEPROM_INIT_TIMEOUT = "EEP 初始化超时"


def is_eeprom_initialization(index, value):
    return index == EEPROM_INIT_FLAG_INDEX and value == EEPROM_INIT_REQUEST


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
        self.failures = 0
        self.last_failure = None
        self.cancelled = False

    def cancel(self):
        if self.current is not None:
            self.cancelled = True
            self.emit("cancelling")
        elif self.queue:
            self.fail("已取消，剩余请求未发送")

    def poll(self, *, start_next=True):
        if self.current is not None and self.clock() >= self.deadline:
            if is_eeprom_initialization(self.current.index, self.current.value):
                self._fail_current(EEPROM_INIT_TIMEOUT)
            else:
                suffix = "，写入结果未知" if self.current.value is not None else ""
                self._fail_current(f"等待设备应答超时{suffix}")
        if start_next and self.current is None and self.queue:
            self.current = self.queue.popleft()
            self.emit("pending", self.current.index)
            self._send()

    def _send(self):
        job = self.current
        write = job.value is not None
        try:
            frame = self.codec.request(write, job.index, job.value)
        except (OverflowError, ValueError) as error:
            self._fail_current(f"请求参数无效：{error}")
            return
        self.expected = frame.data[0], job.index
        timeout_ms = self.codec.spec.timeout_ms
        if is_eeprom_initialization(job.index, job.value):
            timeout_ms = 60_000
        self.deadline = self.clock() + timeout_ms / 1000
        try:
            self.send(frame)
        except Exception as error:
            suffix = "，写入结果未知" if write else ""
            self._fail_current(f"发送失败：{error}{suffix}")

    def accept(self, reply):
        if self.current is None or (reply.opcode, reply.index) != self.expected:
            return False
        if self.clock() >= self.deadline:
            self.poll(start_next=False)
            return False
        job = self.current
        warning = ""
        if is_eeprom_initialization(job.index, job.value):
            # Firmware replies after restoring the table and verifying the flag in EEPROM.
            if (reply.status != self.codec.spec.success_status
                    or reply.eeprom_value != EEPROM_INIT_COMPLETE or reply.ram_value != EEPROM_INIT_COMPLETE):
                return True
        elif reply.status != self.codec.spec.success_status:
            reason = self.codec.spec.statuses.get(str(reply.status), "未知状态")
            if reply.status in (6, 7):
                reason += f" · EEPROM {reply.eeprom_value} / RAM {reply.ram_value}"
            message = f"设备状态 {reply.status}（{reason}）"
            if reply.status == 6 and job.value is None:
                warning = message
            else:
                actual = reply.ram_value if reply.status in (3, 4, 5, 6, 7) else None
                self._fail_current(message, actual, device_status=reply.status)
                return True
        elif (reply.eeprom_value != reply.ram_value
              or job.value is not None and reply.ram_value != job.value):
            self._fail_current(f"应答值不一致 · EEPROM {reply.eeprom_value} / RAM {reply.ram_value}",
                               reply.ram_value)
            return True

        self.done += 1
        self.emit("result", job.index, reply.ram_value, job.value is not None,
                  self.done, self.total, warning)
        self._advance()
        return True

    def _fail_current(self, reason, actual=None, *, device_status=None):
        job = self.current
        self.done += 1
        self.failures += 1
        self.last_failure = job.index, reason
        self.emit("failed", job.index, reason, job.value is not None, actual, device_status, self.done)
        self._advance()

    def _advance(self):
        self.current = None
        if self.cancelled and self.queue:
            self.fail("已在事务边界取消，剩余请求未发送")
        elif not self.queue:
            self.emit("finished", self.done, self.total, self.failures, self.last_failure)

    def fail(self, reason):
        if self.current is None and not self.queue:
            return
        failed = self.current.index if self.current is not None else None
        if failed is not None:
            self.emit("failed", failed, reason, self.current.value is not None, None, None, self.done)
        indices = tuple(job.index for job in self.queue)
        self.current = None
        self.queue.clear()
        self.emit("aborted", self.done, self.total, indices, reason, failed)

