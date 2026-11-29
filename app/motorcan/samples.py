"""Thread-safe bounded waveform history."""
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
        self.time_ordered = True

    def append(self, timestamp, raw, value, received=None, wall=None, sequence=-1, segment=0, missing=False):
        if self.last_time is not None and timestamp < self.last_time:
            self.time_ordered = False
        self.last_time = timestamp
        received = timestamp if received is None else received
        self.data[self.cursor] = (timestamp, raw, value, received, float("nan") if wall is None else wall,
                                  sequence, segment, missing)
        self.cursor = (self.cursor + 1) % len(self.data)
        self.count = min(self.count + 1, len(self.data))
        if missing:
            return
        self.last_received = received
        self.latest = value
        self.minimum = value if self.minimum is None else min(value, self.minimum)
        self.maximum = value if self.maximum is None else max(value, self.maximum)

    def copy(self, cutoff, stop=None, *, display=False):
        if self.count < len(self.data):
            spans = (self.data[:self.cursor],)
        else:
            spans = (self.data[self.cursor:], self.data[:self.cursor])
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
            out["value"] = span["value"]
            index += len(span)
        return view

    def stats(self):
        return self.latest, self.minimum, self.maximum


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
                ring.time_ordered = True
            self.latest_time = None
            self.invalid.clear()

    def snapshot(self, cutoff=None, keys=None, stop=None, *, display=False):
        with self.lock:
            keys = self.rings if keys is None else keys
            return {key: self.rings[key].copy(cutoff, stop, display=display) for key in keys}

    def start_time(self):
        with self.lock:
            return min((ring.data[(ring.cursor - ring.count) % len(ring.data)]["time"]
                        for ring in self.rings.values() if ring.count), default=0)

    def end_time(self):
        with self.lock:
            return self.latest_time

    def time_and_stats(self):
        with self.lock:
            return self.latest_time, {key: ring.stats() for key, ring in self.rings.items()}
