"""CSV output outside the CAN and GUI threads."""
import csv
from math import isfinite
from queue import Empty, Full, Queue
from threading import Event, Thread


WAVE_HEADER = ("signal", "timestamp_s", "raw_int16", "value", "name", "unit", "scale",
               "can_id", "offset", "byte_order", "color", "plot", "visible",
               "received_monotonic_s", "received_system_s", "sequence", "segment", "missing")
LEGACY_TRACE_HEADER = ("timestamp_s", "can_id", "extended", "dlc", "data", "direction", "kind")
TRACE_HEADER = (*LEGACY_TRACE_HEADER, "received_monotonic_s")


class CsvRecorder(Thread):
    def __init__(self, path, header, finished):
        super().__init__(name="CSV writer")
        self.path, self.header, self.finished = path, header, finished
        self.queue = Queue(maxsize=8192)
        self.stopped = Event()
        self.overflow = False

    def append(self, rows):
        if self.stopped.is_set():
            return
        try:
            self.queue.put_nowait(rows)
        except Full:
            self.overflow = True
            self.stopped.set()

    def run(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("x", encoding="utf-8", newline="") as file:
                writer = csv.writer(file)
                writer.writerow(self.header)
                while not self.stopped.is_set() or not self.queue.empty():
                    try:
                        rows = self.queue.get(timeout=0.05)
                    except Empty:
                        continue
                    writer.writerows(rows)
            error = "写入队列已满，记录提前结束" if self.overflow else ""
        except (OSError, ValueError) as exc:
            error = str(exc)
        self.stopped.set()
        self.finished(self.path, error)


def trace_values(frame):
    return (frame.timestamp, f"0x{frame.can_id:X}", int(frame.extended), frame.dlc,
            frame.data.hex(" "), frame.direction, frame.kind, frame.received)


def wave_values(row, signals):
    key, stamp, raw, _, received, wall, sequence, segment, missing = row
    signal = signals[key]
    return (key, stamp, "" if missing else raw, "" if missing else raw * signal.scale,
            signal.name, signal.unit, signal.scale, f"0x{signal.can_id:03X}", signal.offset,
            signal.byte_order, signal.color, signal.plot, int(signal.visible),
            received, wall, sequence, segment, int(missing))


def export_wave(path, snapshot, signals):
    mapping = {signal.id: signal for signal in signals}
    with path.open("x", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(WAVE_HEADER)
        for signal, samples in snapshot.items():
            writer.writerows(wave_values((signal, *sample), mapping) for sample in samples)


def load_wave(path):
    """Read a recorded native wave CSV offline into a bounded sample store."""
    from .config import Signal, integer
    from .samples import SampleStore

    channels, times = {}, {}
    store = SampleStore(())
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        if tuple(reader.fieldnames or ()) != WAVE_HEADER:
            raise ValueError("第 1 行：需要新版波形 CSV 表头")
        for row in reader:
            try:
                key = row["signal"]
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("列数不符")
                record = tuple(row[k] for k in ("name", "unit", "scale", "can_id", "offset",
                                               "byte_order", "color", "plot", "visible"))
                if key not in channels:
                    if len(channels) >= 32:
                        raise ValueError("最多支持 32 个通道")
                    name, unit, scale, identifier, offset, endian, color, plot, visible = record
                    if visible not in ("0", "1"):
                        raise ValueError("可见性标志无效")
                    signal = Signal.parse(dict(id=key, name=name, unit=unit, scale=float(scale),
                                               can_id=identifier, offset=int(offset), byte_order=endian,
                                               color=color, plot=int(plot), visible=visible == "1", type="int16"))
                    old = tuple(item[0] for item in channels.values())
                    store.reconfigure((*old, signal), old)
                    channels[key] = signal, record
                signal, definition = channels[key]
                if record != definition:
                    raise ValueError("通道配置快照在文件中发生变化")
                stamp = float(row["timestamp_s"])
                if not isfinite(stamp) or stamp < times.get(key, float("-inf")):
                    raise ValueError("通道时间无效或倒退")
                times[key] = stamp
                if row["missing"] not in ("0", "1"):
                    raise ValueError("缺失标志须为 0 或 1")
                missing = row["missing"] == "1"
                if missing and (row["raw_int16"] or row["value"]):
                    raise ValueError("缺失标志与样值冲突")
                raw = 0 if missing else integer(int(row["raw_int16"]), -32768, 32767, "raw_int16")
                if not missing and float(row["value"]) != raw * signal.scale:
                    raise ValueError("工程值与快照缩放系数不符")
                stored_time = float(row["received_monotonic_s"] or "nan")
                wall = float(row["received_system_s"] or "nan")
                sequence = int(row["sequence"])
                segment = integer(int(row["segment"]), 0, 2**31 - 1, "segment")
                store.append([(key, stamp, raw, float("nan") if missing else float(raw),
                               stored_time, wall, sequence, segment, missing)])
            except (TypeError, ValueError, OverflowError) as error:
                raise ValueError(f"第 {reader.line_num} 行：{error}") from error
    if not channels:
        raise ValueError("波形 CSV 中没有记录")
    return tuple(item[0] for item in channels.values()), store
