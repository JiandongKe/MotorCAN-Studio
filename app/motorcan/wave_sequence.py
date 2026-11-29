"""Bounded reordering and loss tracking for CAN waveform sequences."""
from collections import Counter

from .wire import DLC


class WaveSequence:
    REORDER_WINDOW = 2
    IDLE_FLUSH = 0.035
    RESTART_IDLE = 1.0
    MAX_JUMP = 1024

    def __init__(self, keys):
        self.keys = frozenset(keys)
        self.channel_counts = {key: len(group) for key, group in keys.items()}
        self.stats = Counter(dict.fromkeys(("rx", "valid", "missing_samples", "missing_frames",
                                           "missing_points", "duplicate", "reordered", "sequence_anomalies", "late"), 0))
        self.segment = -1
        self.reset()

    def reset(self):
        self.segment += 1
        self.latest = self.next = None
        self.last_received = None
        self.pending = {}
        self.recent = {}

    def feed(self, sequence, frame):
        self.stats["rx"] += 1
        received = frame.received
        batches = []
        if self.latest is None:
            self.latest = self.next = sequence
        else:
            step = (sequence - self.latest + 32768) % 65536 - 32768
            idle = received - self.last_received >= self.RESTART_IDLE
            if idle or step > self.MAX_JUMP or step < -self.MAX_JUMP:
                batches.extend(self.flush(force=True))
                self.stats["sequence_anomalies"] += 1
                self.reset()
                self.latest = self.next = sequence
            else:
                sequence = self.latest + step
                if step < 0:
                    self.stats["reordered"] += 1
                if sequence < self.next:
                    counter = "duplicate" if frame.key in self.recent.get(sequence, ()) else "late"
                    self.stats[counter] += 1
                    return batches
                self.latest = max(self.latest, sequence)
        self.last_received = received
        group = self.pending.setdefault(sequence, {})
        previous = group.get(frame.key)
        if previous is not None:
            self.stats["duplicate"] += 1
        if previous is None or (
            frame.valid_data and frame.dlc == DLC and not (previous.valid_data and previous.dlc == DLC)
        ):
            group[frame.key] = frame
        batches.extend(self.flush())
        return batches

    def flush(self, now=None, force=False):
        if self.next is None or self.next > self.latest:
            return []
        batches = []
        expired = now is not None and now - self.last_received >= self.IDLE_FLUSH
        limit = self.latest if force or expired else self.latest - self.REORDER_WINDOW
        while self.next <= self.latest:
            group = self.pending.get(self.next, {})
            if self.next > limit and len(group) < len(self.keys):
                break
            if not group:
                # Summarize a consecutive whole-group gap with one marker per channel.
                following = min(self.pending, default=self.latest + 1)
                count = min(limit + 1, following) - self.next
                self.stats["missing_samples"] += count
                self.stats["missing_frames"] += count * len(self.keys)
                self.stats["missing_points"] += count * sum(self.channel_counts.values())
                reference = next(iter(self.pending.get(following, {}).values()), None)
                batches.append((self.segment, self.next, {}, reference))
                self.next += count
                continue
            valid_keys = {key for key, frame in group.items() if frame.valid_data and frame.dlc == DLC}
            if self.next > limit and len(valid_keys) < len(self.keys):
                break
            missing = self.keys - valid_keys
            self.stats["valid"] += bool(valid_keys)
            self.stats["missing_samples"] += not valid_keys
            self.stats["missing_frames"] += len(missing)
            self.stats["missing_points"] += sum(self.channel_counts[key] for key in missing)
            self.pending.pop(self.next)
            self.recent[self.next] = frozenset(group)
            self.recent.pop(self.next - 16, None)
            if len(self.recent) > 32:
                self.recent = {k: v for k, v in self.recent.items() if k >= self.next - 16}
            batches.append((self.segment, self.next, group, None))
            self.next += 1
        return batches


class WaveSequences:
    def __init__(self, groups):
        self.trackers = {key: WaveSequence({key: signals}) for key, signals in groups.items()}

    @property
    def stats(self):
        total = Counter()
        for tracker in self.trackers.values():
            total.update(tracker.stats)
        return total

    @property
    def pending(self):
        return any(tracker.pending for tracker in self.trackers.values())

    @property
    def segment(self):
        return max((tracker.segment for tracker in self.trackers.values()), default=0)

    @segment.setter
    def segment(self, value):
        for tracker in self.trackers.values():
            tracker.segment = value

    def reset(self):
        for tracker in self.trackers.values():
            tracker.reset()

    def feed(self, sequence, frame):
        return [(frame.key, *batch) for batch in self.trackers[frame.key].feed(sequence, frame)]

    def flush(self, now=None, force=False):
        return [(key, *batch) for key, tracker in self.trackers.items()
                for batch in tracker.flush(now, force)]
