"""Controlled cache copy and lock-hold microbenchmark, with no CAN or GUI."""
import argparse
import inspect
import json
from statistics import median
from threading import Lock
from time import perf_counter_ns
from types import SimpleNamespace

import numpy as np

from motorcan.samples import SampleStore


class TimedLock:
    def __init__(self):
        self.lock = Lock()
        self.samples = []

    def __enter__(self):
        self.lock.acquire()
        self.start = perf_counter_ns()

    def __exit__(self, *args):
        self.samples.append((perf_counter_ns() - self.start) / 1e6)
        self.lock.release()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    keys = [f"ch{i+1:02}" for i in range(32)]
    store = SampleStore(tuple(SimpleNamespace(id=key) for key in keys))
    seconds = np.arange(store.capacity, dtype=float) * 0.002
    for ring in store.rings.values():
        ring.data["time"] = seconds
        ring.data["value"] = np.sin(seconds)
        ring.count = store.capacity
    options = {"display": True} if not args.full and "display" in inspect.signature(store.snapshot).parameters else {}
    store.lock = TimedLock()
    for _ in range(25):
        snapshot = store.snapshot(cutoff=seconds[-1] - 60, **options)
    print(json.dumps(dict(output_bytes=sum(v.nbytes for v in snapshot.values()),
                          lock_median_ms=median(store.lock.samples[5:]),
                          lock_peak_ms=max(store.lock.samples[5:]),
                          display_projection=bool(options))))


if __name__ == "__main__":
    main()
