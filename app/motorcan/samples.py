"""Thread-safe bounded waveform history."""
from math import isfinite
from threading import Lock

import numpy as np

SAMPLE_DTYPE = [("time", "f8"), ("raw", "i2"), ("value", "f8"),
                ("received", "f8"), ("wall", "f8"), ("sequence", "i8"),
                ("segment", "i4"), ("missing", "?")]
DISPLAY_DTYPE = [("time", "f8"), ("value", "f8")]


class Ring:
    def __init__(self, capacity):
        self.data = np.empty(capacity, dtype=SAMPLE_DTYPE)
        self.cursor = self.count = 0
        self.minimum = self.maximum = self.latest = None
        self.last_time = self.last_received = None
        self.valid_time = self.valid_index = None
        self.time_ordered = True
        self.identity = object()
        self.appended = 0

    def append(self, timestamp, raw, value, received=None, wall=None, sequence=-1, segment=0, missing=False):
        if not isfinite(timestamp) or (self.last_time is not None and timestamp < self.last_time):
            self.time_ordered = False
        self.last_time = timestamp
        received = timestamp if received is None else received
        if (not missing and isfinite(timestamp) and isfinite(value)
                and (self.valid_time is None or timestamp >= self.valid_time)):
            self.valid_time, self.valid_index = timestamp, self.cursor
        elif self.valid_index == self.cursor:
            self.valid_index = None
        self.data[self.cursor] = (timestamp, raw, value, received, float("nan") if wall is None else wall,
                                  sequence, segment, missing)
        self.cursor = (self.cursor + 1) % len(self.data)
        self.count = min(self.count + 1, len(self.data))
        self.appended += 1
        if missing:
            return
        self.last_received = received
        self.latest = value
        self.minimum = value if self.minimum is None else min(value, self.minimum)
        self.maximum = value if self.maximum is None else max(value, self.maximum)

    def _spans(self):
        if self.count < len(self.data):
            return (self.data[:self.cursor],)
        return self.data[self.cursor:], self.data[:self.cursor]

    def copy(self, cutoff, stop=None, *, display=False):
        spans = self._spans()
        if cutoff is not None or stop is not None:
            if self.time_ordered:
                spans = tuple(span[0 if cutoff is None else np.searchsorted(span["time"], cutoff):
                                   len(span) if stop is None else np.searchsorted(span["time"], stop, side="right")]
                              for span in spans)
            else:
                low = float("-inf") if cutoff is None else cutoff
                high = float("inf") if stop is None else stop
                spans = tuple(span[(span["time"] >= low) & (span["time"] <= high)] for span in spans)
        if not display:
            return np.concatenate(spans)
        view = np.empty(sum(map(len, spans)), dtype=DISPLAY_DTYPE)
        index = 0
        for span in spans:
            out = view[index:index + len(span)]
            out["time"] = span["time"]
            out["value"] = np.where(span["missing"], np.nan, span["value"])
            index += len(span)
        return view

    def nearest(self, timestamp, left, right, preferred=None):
        best = None
        distance = (float("inf"), float("inf"))
        ordinal = self.appended - self.count
        for span in self._spans():
            times = span["time"]
            if self.time_ordered:
                lo = int(np.searchsorted(times, left))
                hi = int(np.searchsorted(times, right, side="right"))
                at = min(hi, max(lo, int(np.searchsorted(times, timestamp))))
                candidates = []
                for index, step in ((at - 1, -1), (at, 1)):
                    while lo <= index < hi and (span[index]["missing"] or not isfinite(span[index]["value"]) or
                                                 not isfinite(times[index])):
                        index += step
                    if lo <= index < hi:
                        candidates.append(index)
                if preferred is not None and at < hi and times[at] == timestamp:
                    end = min(hi, int(np.searchsorted(times, timestamp, side="right")))
                    candidates.extend(index for index in range(at + 1, end)
                                      if not span[index]["missing"] and isfinite(span[index]["value"]))
            else:
                # 离线或乱序数据仍按实际时戳取最近有效样点。
                valid = ((times >= left) & (times <= right) & np.isfinite(times) &
                         np.isfinite(span["value"]) & ~span["missing"])
                if valid.any():
                    delta = np.where(valid, np.abs(times - timestamp), np.inf)
                    candidates = np.flatnonzero(delta == delta.min())
                else:
                    candidates = ()
            for index in candidates:
                stamp, value = float(times[index]), float(span[index]["value"])
                score = abs(stamp - timestamp), abs(value - preferred) if preferred is not None else 0.0
                if score < distance:
                    best = stamp, value, (self.identity, ordinal + int(index))
                    distance = score
            ordinal += len(span)
        return best

    def stats(self):
        return self.latest, self.minimum, self.maximum

    def valid_end_time(self):
        if self.valid_index is None and self.valid_time is not None:
            # The cached sample was overwritten. Recompute from the remaining slots.
            rows = self.data[:self.count]
            times = rows["time"]
            valid = ~rows["missing"] & np.isfinite(times) & np.isfinite(rows["value"])
            self.valid_time = None
            if valid.any():
                self.valid_index = int(np.argmax(np.where(valid, times, -np.inf)))
                self.valid_time = float(times[self.valid_index])
        return self.valid_time


class SampleStore:
    def __init__(self, signals, capacity=65536):
        self.lock = Lock()
        self.capacity = capacity
        self.rings = {signal.id: Ring(capacity) for signal in signals}
        self.latest_time = None
        self.invalid = set()

    def reconfigure(self, signals, previous):
        unchanged = set(previous)
        with self.lock:
            self.rings = {signal.id: self.rings[signal.id] if signal in unchanged else Ring(self.capacity)
                          for signal in signals}
            self.invalid.intersection_update(self.rings)
            self.latest_time = max((ring.last_time for ring in self.rings.values() if ring.last_time is not None),
                                   default=None)

    def append(self, samples, invalid=()):
        with self.lock:
            self.invalid.update(invalid)
            for key, timestamp, raw, value, *metadata in samples:
                if metadata and metadata[-1]:
                    self.invalid.add(key)
                else:
                    self.invalid.discard(key)
                self.rings[key].append(timestamp, raw, value, *metadata)
                self.latest_time = timestamp if self.latest_time is None else max(self.latest_time, timestamp)

    def latest(self):
        with self.lock:
            return {key: (ring.last_received, ring.latest, key not in self.invalid)
                    for key, ring in self.rings.items() if ring.count or key in self.invalid}

    def clear(self):
        with self.lock:
            for ring in self.rings.values():
                ring.cursor = ring.count = 0
                ring.latest = ring.minimum = ring.maximum = None
                ring.last_time = ring.last_received = None
                ring.valid_time = ring.valid_index = None
                ring.time_ordered = True
            self.latest_time = None
            self.invalid.clear()

    def snapshot(self, cutoff=None, keys=None, stop=None, *, display=False):
        with self.lock:
            keys = self.rings if keys is None else keys
            return {key: self.rings[key].copy(cutoff, stop, display=display) for key in keys}

    def nearest_sample(self, key, timestamp, left, right, preferred=None):
        with self.lock:
            ring = self.rings.get(key)
            return ring.nearest(timestamp, left, right, preferred) if ring is not None else None

    def samples_retained(self, key, identities):
        with self.lock:
            ring = self.rings.get(key)
            return tuple(ring is not None and identity is ring.identity and
                         ring.appended - ring.count <= ordinal < ring.appended for identity, ordinal in identities)

    def start_time(self):
        return self.time_bounds()[0]

    def time_bounds(self):
        with self.lock:
            start = min((ring.data[(ring.cursor - ring.count) % len(ring.data)]["time"]
                         for ring in self.rings.values() if ring.count), default=0)
            return start, self.latest_time

    def end_time(self):
        with self.lock:
            return self.latest_time

    def valid_end_time(self):
        with self.lock:
            times = (ring.valid_end_time() for ring in self.rings.values())
            return max((timestamp for timestamp in times if timestamp is not None), default=None)

    def time_and_stats(self):
        with self.lock:
            return self.latest_time, {key: ring.stats() for key, ring in self.rings.items()}
