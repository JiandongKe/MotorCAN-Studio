"""Owns the transport, CAN worker, monitor summaries, and protocol dispatch."""
import math
from collections import OrderedDict, deque
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from time import monotonic, time
from zlib import crc32

from can_flash import (
    BOOT_BITRATE, BOOT_WAIT_SECONDS, BootloaderDiscoveryError, BootRestartError, FlashProgress, flash_image, load_hex_image,
)

from .eeprom import EepromQueue
from .protocol import EepromCodec, Frame, STEADY_IDS, STEADY_OFFSETS, WaveDecoder, validate_monitor_frame
from .samples import SampleStore
from .recording import CsvRecorder, TRACE_HEADER, WAVE_HEADER, trace_values, wave_values
from .transport import PcanTransport, Simulator
from .boot_simulator import BootSimulator
from .wave_sequence import WaveSequences
from .wire import DLC, WAVE_ENDIAN, WAVE_IDS


MAX_MONITOR_IDS = 4096
EVENT_SOFT_LIMIT = 512


@dataclass(frozen=True, slots=True)
class MonitorRow:
    key: tuple
    frame: Frame
    count: int
    period_ms: float | None
    changed: tuple = ()


class Session(Thread):
    def __init__(self, mode, channel, bitrate, signals, parameters, spec,
                 simulated_rate=200, *, capture=True):
        super().__init__(name="CAN I/O")
        self.mode, self.channel, self.bitrate = mode, channel, bitrate
        self.signals, self.parameters = signals, parameters
        self.decoder, self.codec = WaveDecoder(signals), EepromCodec(spec)
        self.samples = SampleStore(signals)
        self.commands, self.events = Queue(maxsize=256), Queue(maxsize=1024)
        self.flash_pending = Event()
        self.wave_sequence = WaveSequences(self.decoder.frames)
        self.capture_segment = {}
        self.last_wave_time = {}
        self.open_gaps = set()
        self.recording_signals = {}
        self.stop_requested = Event()
        self.raw = deque(maxlen=2000)
        self.steady = {}
        self.lock = Lock()
        self.monitor_rows = OrderedDict()
        self.monitor_revision = self.rx = self.tx = self.errors = 0
        self.monitor_start = 0
        self.last_error = ""
        self.driver_message = ""
        self.raw_cycles = {}
        self.raw_counts = {}
        self.motor_request = None
        self.motor_clear_high = False
        self.simulated_rate = simulated_rate
        self.capturing = capture
        self.recorders = {}
        self.draining = []

    def emit(self, *event):
        self.events.put(event)

    def enqueue(self, command, data):
        if self.flash_pending.is_set():
            raise RuntimeError("固件烧录已排队或正在执行，其他操作已拒绝")
        if command == "motor":
            if self.mode != "pcan" or self.stop_requested.is_set():
                raise RuntimeError("电机控制需要可用的真实 PCAN 连接")
            with self.lock:
                if self.motor_request is not None and not data[2]:
                    raise RuntimeError("已有待发送的电机指令")
                # 停机覆盖尚未发送的电机指令，防止停机后又发出旧的运行请求。
                self.motor_request = data
            return
        if command == "flash":
            self.flash_pending.set()
        try:
            self.commands.put_nowait((command, data))
        except Full as error:
            if command == "flash":
                self.flash_pending.clear()
            raise RuntimeError("CAN 命令队列已满，操作未提交") from error

    def snapshot(self, monitor_revision=None):
        with self.lock:
            rows = None
            if monitor_revision is not None and monitor_revision != self.monitor_revision:
                rows = tuple(self.monitor_rows.values())
            return self.rx, self.tx, self.errors, self.last_error, self.monitor_revision, rows

    def steady_snapshot(self):
        with self.lock:
            return self.steady.copy()

    def recent_frames(self):
        with self.lock:
            return tuple(row.frame for row in self.raw)

    def monitor_history(self):
        with self.lock:
            start = max(0, len(self.raw) - (self.rx + self.tx - self.monitor_start))
            return tuple(islice(self.raw, start, None))

    def clear_monitor(self):
        # 只重置监控统计和可见历史，保留总线计数、记录和波形数据。
        with self.lock:
            self.monitor_start = self.rx + self.tx
            self.monitor_rows.clear()
            self.monitor_revision += 1

    def transmit_snapshot(self):
        with self.lock:
            return self.raw_counts.copy(), set(self.raw_cycles)

    def _check_raw(self, frame):
        validate_monitor_frame(frame)
        if self.flash_pending.is_set() or self.eeprom.current is not None or self.eeprom.queue:
            raise ValueError("EEPROM 或烧录事务进行中，普通报文发送已停止")

    def _send_raw(self, token, frame):
        try:
            self._check_raw(frame)
            self._send(frame, raw=True)
        except Exception as error:
            message = f"0x{frame.can_id:X} 发送失败：{error}"
            self._error(message)
            self.emit("error", message)
            return False
        with self.lock:
            self.raw_counts[token] = self.raw_counts.get(token, 0) + 1
        return True

    def _poll_raw(self):
        for token, (frame, period, due) in tuple(self.raw_cycles.items()):
            if self.stop_requested.is_set() or self.motor_request is not None:
                break
            now = monotonic()
            if now >= due:
                sent = self._send_raw(token, frame)
                with self.lock:
                    if sent:
                        self.raw_cycles[token] = frame, period, max(due + period, now)
                    else:
                        self.raw_cycles.pop(token, None)
        now = monotonic()
        return min(0.005, min((max(0, due - now) for _, _, due in self.raw_cycles.values()), default=0.005))

    def _monitor(self, frame):
        trace = self.recorders.get("trace")
        if trace is not None:
            trace.append((trace_values(frame),))
        with self.lock:
            key = (*frame.key, frame.direction, frame.kind)
            previous = self.monitor_rows.pop(key, None)
            period = None
            if previous is not None:
                elapsed = ((frame.received - previous.frame.received) if
                           frame.received is not None and previous.frame.received is not None
                           else (frame.timestamp - previous.frame.timestamp)) * 1000
                if math.isfinite(elapsed) and elapsed >= 0:
                    period = elapsed
            count = 1 if previous is None else previous.count + 1
            changed = () if previous is None else tuple(
                index for index, value in enumerate(frame.data)
                if index >= len(previous.frame.data) or previous.frame.data[index] != value)
            row = MonitorRow(key, frame, count, period, changed)
            self.monitor_rows[key] = row
            self.raw.append(row)
            if len(self.monitor_rows) > MAX_MONITOR_IDS:
                self.monitor_rows.popitem(last=False)
            self.monitor_revision += 1
            if frame.direction == "RX":
                self.rx += 1
            else:
                self.tx += 1

    def _error(self, message):
        with self.lock:
            self.errors += 1
            self.last_error = message

    def _send(self, frame, *, raw=False):
        if raw and self.mode == "pcan":
            self.transport.send_raw(frame)
        else:
            self.transport.send(frame)
        self._monitor(replace(frame, timestamp=time(), received=monotonic()))

    def _poll_motor(self):
        with self.lock:
            pending, self.motor_request = self.motor_request, None
        if pending is None:
            return
        token, command, immediate = pending
        success = False
        try:
            if self.stop_requested.is_set():
                raise RuntimeError("PCAN 正在断开")
            if not immediate and (self.flash_pending.is_set() or self.eeprom.current is not None or self.eeprom.queue):
                raise RuntimeError("EEPROM 或烧录事务进行中，电机指令未发送")
            if immediate:
                command = replace(command, request=0, speed=0, clear_fault=False)
            frames = command.frames()
            if len(frames) == 2:
                pulse, reset = frames
                # 上次复位帧失败时，先补发低电平以重新建立上升沿。
                if self.motor_clear_high:
                    self._send(reset)
                self.motor_clear_high = True
                try:
                    self._send(pulse)
                finally:
                    self._send(reset)
                    self.motor_clear_high = False
            else:
                self._send(frames[0])
                self.motor_clear_high = False
            success = True
        except Exception as error:
            message = f"电机指令发送失败：{error}"
            self._error(message)
            self.emit("error", message)
        finally:
            self.emit("motor_finished", token, success)

    def _recv(self, frame):
        if not math.isfinite(frame.timestamp) or frame.timestamp <= 0:
            frame = replace(frame, timestamp=time())
        if frame.received is None:
            frame = replace(frame, received=monotonic())
        self._monitor(frame)
        if frame.direction != "RX":
            return
        if frame.kind == "错误":
            self._error("收到 CAN 错误帧")
            return
        if frame.kind == "远程":
            return
        if frame.key == self.codec.response_key:
            if self.eeprom.current is None:
                return
            try:
                reply = self.codec.unpack(frame)
                if not self.eeprom.accept(reply):
                    self._error("收到与当前请求不匹配的 EEPROM 应答")
            except ValueError as error:
                self._error(str(error))
            return
        if not frame.extended and frame.can_id in STEADY_IDS:
            values = tuple(int.from_bytes(frame.data[offset:offset + 2], WAVE_ENDIAN, signed=True)
                           for offset in STEADY_OFFSETS) if frame.valid_data and frame.dlc == 8 else None
            with self.lock:
                self.steady[frame.can_id] = frame.received, values
            if values is None:
                self._error(f"0x{frame.can_id:X} 稳态上传帧无效，需要 DLC 8")
            return
        if not self.capturing or frame.key not in self.decoder.frames:
            return
        if not frame.valid_data or frame.dlc != DLC:
            self._error(f"0x{frame.can_id:X} 波形帧无效，需要 DLC 8")
            if len(frame.data) < 2:
                return  # no trustworthy sequence; a subsequent group may prove the gap
        sequence = int.from_bytes(frame.data[:2], WAVE_ENDIAN)
        self._publish_wave(self.wave_sequence.feed(sequence, frame))

    def _publish_wave(self, batches):
        rows = []
        for key, segment, sequence, group, reference in batches:
            anchor = min((item.received for item in group.values()), default=None)
            if anchor is None and reference is not None:
                anchor = reference.received
            item = group.get(key)
            valid = item is not None and item.valid_data and item.dlc == DLC
            for signal in self.decoder.frames[key]:
                previous = self.last_wave_time.get(signal.id)
                if valid:
                    stamp = item.source_time if item.source_time is not None else item.received
                    if previous is not None and stamp < previous:
                        stamp = previous  # real receive timestamps need not follow sequence order
                    if segment != self.capture_segment.get(key) and previous is not None and signal.id not in self.open_gaps:
                        rows.append((signal.id, (previous + stamp) / 2, 0, float("nan"),
                                     item.received, item.timestamp, sequence, segment, True))
                    raw = int.from_bytes(item.data[signal.offset:signal.offset+2],
                                         signal.byte_order, signed=True)
                    rows.append((signal.id, stamp, raw, raw * signal.scale, item.received,
                                 item.timestamp, sequence, segment, False))
                    self.last_wave_time[signal.id] = stamp
                    self.open_gaps.discard(signal.id)
                elif signal.id not in self.open_gaps:
                    stamp = anchor if anchor is not None else monotonic()
                    known = item or reference or next(iter(group.values()), None)
                    if known is not None and known.source_time is not None:
                        stamp = known.source_time
                        if not group:
                            # Marker represents the leading edge of the missing run.
                            later = int.from_bytes(known.data[:2], WAVE_ENDIAN)
                            stamp -= ((later - sequence) % 65536) * self.transport.sample_period
                    if previous is not None and stamp <= previous:
                        stamp = math.nextafter(previous, math.inf)
                    rows.append((signal.id, stamp, 0, float("nan"),
                                 known.received if known else None, known.timestamp if known else None,
                                 sequence, segment, True))
                    self.last_wave_time[signal.id] = stamp
                    self.open_gaps.add(signal.id)
            self.capture_segment[key] = segment
        if rows:
            self.samples.append(rows)
            if "wave" in self.recorders:
                self._record("wave", tuple(wave_values(row, self.recording_signals) for row in rows))

    def _record(self, kind, rows):
        recorder = self.recorders.get(kind)
        if recorder is not None:
            recorder.append(rows)

    def _set_recorder(self, kind, path, signals=None):
        if kind == "wave":
            self.recording_signals = {item.id: item for item in (signals or self.signals)}
        previous = self.recorders.pop(kind, None)
        if previous is not None:
            previous.stopped.set()
            # Retain the worker until closed without blocking normal CAN receive.
            self.draining.append(previous)
        if path is not None:
            if len(self.draining) >= 4:
                self.emit("recording", kind, path, "已有 4 个文件等待写入完成，请稍后重试")
                return
            header = WAVE_HEADER if kind == "wave" else TRACE_HEADER
            recorder = CsvRecorder(path, header,
                                   lambda path, error: self.emit("recording", kind, path, error))
            self.recorders[kind] = recorder
            recorder.start()

    def _commands(self):
        for _ in range(32):
            if self.stop_requested.is_set():
                return
            self._poll_motor()
            if self.events.qsize() >= EVENT_SOFT_LIMIT:
                return
            try:
                command, data = self.commands.get_nowait()
            except Empty:
                return
            if command == "batch":
                if self.flash_pending.is_set():
                    self.emit("aborted", 0, len(data), tuple(job.index for job in data),
                              "固件烧录已排队，EEPROM 请求未发送", None)
                else:
                    with self.lock:
                        self.raw_cycles.clear()
                    self.eeprom.start(data)
            elif command == "cancel":
                self.eeprom.cancel()
            elif command == "capture":
                if data != self.capturing:
                    self._publish_wave(self.wave_sequence.flush(force=True))
                    self.wave_sequence.reset()
                self.capturing = data
                self.emit("capture", data)
            elif command == "clear_wave":
                self._publish_wave(self.wave_sequence.flush(force=True))
                self.wave_sequence.reset()
                self.last_wave_time.clear()
                self.open_gaps.clear()
                self.capture_segment.clear()
                self.samples.clear()
                self.emit("wave_cleared")
            elif command == "record":
                self._set_recorder(*data)
            elif command == "flash":
                try:
                    self._poll_motor()
                    self._flash(data)
                finally:
                    self.flash_pending.clear()
            elif command == "raw_send":
                self._send_raw(*data)
            elif command == "raw_cycle":
                token, frame, period_ms = data
                try:
                    self._check_raw(frame)
                    if not 5 <= period_ms <= 60000 or len(self.raw_cycles) >= 64:
                        raise ValueError("周期须为 5～60000 ms，且最多 64 个周期发送")
                except ValueError as error:
                    self.emit("error", str(error))
                else:
                    with self.lock:
                        self.raw_cycles[token] = frame, period_ms / 1000, monotonic()
            elif command in ("raw_stop", "raw_forget"):
                with self.lock:
                    self.raw_cycles.pop(data, None)
                    if command == "raw_forget":
                        self.raw_counts.pop(data, None)
            elif command == "set_parameters" and self.mode == "sim":
                self.transport.set_parameters(data)
            elif command == "fault" and self.mode == "sim":
                self.transport.fault = data
            elif command == "malformed" and self.mode == "sim" and self.signals:
                signal = self.signals[0]
                self.transport.injected.append(Frame(time(), signal.can_id, signal.extended, 8, b"\x00"))

    def _wait_for_application(self):
        deadline = monotonic() + 5.0
        while not self.stop_requested.is_set() and (remaining := deadline - monotonic()) > 0:
            frame = self.transport.recv(min(remaining, 0.1))
            if (frame is not None and frame.direction == "RX" and frame.valid_data
                    and frame.dlc == DLC and not frame.extended
                    and (frame.can_id in WAVE_IDS or frame.can_id in STEADY_IDS)):
                self._recv(frame)
                return True
        return False

    def _flash(self, filename):
        simulated = self.mode == "sim"
        if not simulated and self.bitrate != BOOT_BITRATE:
            self.emit("flash_finished", False, f"Bootloader 波特率为 {BOOT_BITRATE // 1000} kbit/s。")
            return
        if self.eeprom.current is not None or self.eeprom.queue:
            self.emit("flash_finished", False, "EEPROM 参数操作正在进行，请等待结束后再烧录。")
            return

        with self.lock:
            self.raw_cycles.clear()
        self._publish_wave(self.wave_sequence.flush(force=True))
        self.wave_sequence.reset()
        self.emit("flash_progress", FlashProgress("正在校验 HEX 文件。", stage=0))
        try:
            if simulated:
                image = load_hex_image(Path(filename))
                checksum = crc32(image)
            else:
                if not isinstance(filename, tuple):
                    raise ValueError("真实烧录缺少单节点及停机确认")
                _, image, checksum = filename
            self.emit("flash_progress", FlashProgress("HEX 校验通过。", stage=1, total=len(image), tone="success"))
            self.emit("flash_progress", FlashProgress("目标确认：本地模拟。" if simulated else "目标确认完成。",
                                                      tone="success"))
            transport = BootSimulator() if simulated else self.transport
            try:
                flash_image(transport, image, checksum, BOOT_WAIT_SECONDS,
                            report=None, update=lambda progress: self.emit("flash_progress", progress))
            except BootRestartError:
                if simulated:
                    raise
                self.emit("flash_progress", FlashProgress("未收到重启应答，继续确认应用通讯。", tone="warning"))
            if not simulated:
                self.emit("flash_progress", FlashProgress("镜像已校验，等待芯片重启并恢复应用通讯。", stage=7))
                if not self._wait_for_application():
                    raise RuntimeError("镜像已校验并提交，但重启后未收到应用帧。请检查 Flash 启动和 CAN 连接。")
        except BootloaderDiscoveryError as error:
            message = str(error)
            if not simulated:
                try:
                    _, driver_message = self.transport.driver_status()
                except Exception:
                    driver_message = "PCAN 状态不可读。"
                if driver_message:
                    message = f"{message} {driver_message}"
            self.emit("flash_finished", False, message)
        except Exception as error:
            self.emit("flash_finished", False, str(error))
        else:
            result = "模拟烧录完成，模拟 Bootloader 已确认重启" if simulated else "烧录完成，已收到重启后的应用帧"
            self.emit("flash_finished", True, f"{result} · CRC32 0x{checksum:08X}", simulated)

    def run(self):
        transport = None
        self.eeprom = EepromQueue(self.codec, self._send, self.emit)
        try:
            if self.mode == "sim":
                transport = Simulator(self.signals, self.parameters, self.codec, self.simulated_rate)
            elif self.mode == "pcan":
                transport = PcanTransport(self.channel, self.bitrate)
            else:
                raise ValueError(f"不支持的通信模式 {self.mode}")
            self.transport = transport
            self.emit("connected")
            driver_status = getattr(transport, "driver_status", None)
            next_status = monotonic()
            while not self.stop_requested.is_set():
                self._commands()
                self.draining[:] = [worker for worker in self.draining if worker.is_alive()]
                if self.stop_requested.is_set():
                    break
                self.eeprom.poll(start_next=self.events.qsize() < EVENT_SOFT_LIMIT)
                now = monotonic()
                if driver_status is not None and now >= next_status:
                    next_status = now + 0.25
                    fatal, message = driver_status()
                    if fatal:
                        raise OSError(f"{message}，会话已终止，请检查后手动重连")
                    if message != self.driver_message:
                        self.driver_message = message
                        if message:
                            self._error(message)
                        self.emit("driver", message)
                try:
                    frame = transport.recv(self._poll_raw())
                except Exception as error:
                    if driver_status is not None:
                        try:
                            _, message = driver_status()
                        except Exception:
                            message = "PCAN 状态不可读，可能已拔出或驱动异常"
                        if message:
                            raise OSError(f"{error} · {message}") from error
                    raise
                if frame is not None:
                    self._recv(frame)
                if self.capturing and self.wave_sequence.pending:
                    self._publish_wave(self.wave_sequence.flush(monotonic()))
        except Exception as error:
            self._error(str(error))
            self.emit("error", str(error))
        finally:
            self._publish_wave(self.wave_sequence.flush(force=True))
            for kind in tuple(self.recorders):
                self._set_recorder(kind, None)
            for worker in self.draining:
                worker.join()
            with self.lock:
                self.raw_cycles.clear()
            self.eeprom.fail("连接已断开，已发出的写入结果未知")
            if transport is not None:
                try:
                    transport.close()
                except Exception as error:
                    self._error(str(error))
                    self.emit("error", str(error))
            self.emit("disconnected")

