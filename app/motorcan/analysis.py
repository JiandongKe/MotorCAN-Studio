"""Time-domain statistics and optional real FFT for one timestamped signal."""
from dataclasses import dataclass

import numpy as np

WINDOWS = {"rect": np.ones, "hann": np.hanning, "hamming": np.hamming, "blackman": np.blackman}
FFT_POINTS = (256, 512, 1024, 2048, 4096, 8192, 16384)
MIN_FFT_SAMPLES = 32


@dataclass(frozen=True)
class Harmonic:
    order: int
    frequency: float
    amplitude: float
    percent: float


@dataclass(frozen=True)
class Spectrum:
    frequency: np.ndarray
    amplitude: np.ndarray
    sample_rate: float
    samples: int
    points: int
    end_offset: float
    harmonics: tuple[Harmonic, ...]
    thd: float | None
    segment_samples: int
    resampled: bool


@dataclass(frozen=True)
class Measurement:
    samples: int = 0
    frequency: float | None = None
    period: float | None = None
    rms: float | None = None
    cycle_rms: float | None = None
    maximum: float | None = None
    minimum: float | None = None
    sample_rate: float | None = None
    contiguous: int = 0
    spectrum: Spectrum | None = None
    duplicate_times: bool = False
    irregular: bool = False
    fft_issue: str = ""


def measure(timestamps, values, seconds=None, window=None, fft_points=0, *, trusted=True, segments=None):
    """分析已截取的一个信号时间窗。基本统计与频率估算无需执行 FFT。"""
    timestamps, values = np.asarray(timestamps, dtype=float), np.asarray(values, dtype=float)
    valid = np.isfinite(timestamps) & np.isfinite(values)
    marker_times = timestamps[np.isfinite(timestamps) & ~np.isfinite(values)]
    t, y = timestamps[valid], values[valid]
    segments = np.asarray(segments)[valid] if segments is not None else None
    if not len(t):
        return Measurement()
    origin = t.max()
    t = t - origin
    marker_times = marker_times - origin
    if seconds is not None:
        recent = t >= -seconds
        t, y = t[recent], y[recent]
        if segments is not None:
            segments = segments[recent]
    if np.any(np.diff(t) < 0):
        order = np.argsort(t, kind="stable")
        t, y = t[order], y[order]
        if segments is not None:
            segments = segments[order]
    distinct = np.r_[np.diff(t) > 0, True]
    duplicates = not distinct.all()
    t, y = t[distinct], y[distinct]
    if segments is not None:
        segments = segments[distinct]

    minimum, maximum = float(y.min()), float(y.max())
    scale = max(abs(minimum), abs(maximum))
    y = y / scale if scale else y
    t_period = cycle_rms = sample_rate = spectrum = None
    irregular = False
    breaks = np.empty(0, dtype=int)
    squares = y**2
    mean_square = float(squares.mean())
    if len(t) > 1:
        intervals = np.diff(t)
        typical = float(np.median(intervals))
        breaks = np.flatnonzero(intervals > 1.8 * typical)
        boundaries = np.searchsorted(t, marker_times, side="left") - 1
        breaks = np.union1d(breaks, boundaries[(boundaries >= 0) & (boundaries < len(t) - 1)])
        if segments is not None:
            breaks = np.union1d(breaks, np.flatnonzero(segments[1:] != segments[:-1]))
        connected = np.ones(len(intervals), dtype=bool)
        connected[breaks] = False
        # 非等间隔数据按采样时间加权。间断两边的样本参与统计，间断本身不计权。
        local = intervals[connected]
        if len(local) and np.max(np.abs(local - typical)) > 0.05 * typical:
            interval_weights = np.where(connected, intervals, 0.0)
            weights = np.r_[0, interval_weights] + np.r_[interval_weights, 0]
            weights[weights == 0] = 2 * typical
            mean_square = float(np.average(squares, weights=weights))

    edges = np.r_[0, breaks + 1, len(t)]
    lengths = np.diff(edges)
    for part in np.flatnonzero(lengths >= 2)[::-1]:
        start, stop = edges[part:part + 2]
        span_t = t[start:stop]
        dt = float((span_t[-1] - span_t[0]) / (len(span_t) - 1))
        jitter = np.abs(np.diff(span_t) / dt - 1)
        unstable = bool(np.max(jitter) > 0.35 or np.mean(jitter > 0.15) > 0.15)
        if sample_rate is None:
            sample_rate = 1 / dt
        irregular |= unstable
        if unstable or (not trusted and (len(span_t) < MIN_FFT_SAMPLES or np.max(jitter) > 0.18)):
            continue
        span_y = y[start:stop]
        t_period = _period(span_t, span_y, dt)
        if t_period is not None:
            begin = span_t[-1] - t_period
            if begin >= span_t[0]:
                first = span_t.searchsorted(begin, side="right")
                cycle_t = np.r_[begin, span_t[first:]]
                cycle = np.r_[np.interp(begin, span_t, span_y), span_y[first:]]
                cycle_rms = float(np.sqrt(np.trapezoid(cycle**2, cycle_t) / t_period)) * scale
            break

    fft_issue = ""
    if window is not None:
        eligible = np.flatnonzero(lengths >= MIN_FFT_SAMPLES)
        fft_issue = ("采样时戳抖动过大，无法可靠计算 FFT" if len(eligible) else
                     f"需要至少 {MIN_FFT_SAMPLES} 个连续有效采样点")
        for part in eligible[::-1]:
            start, stop = edges[part:part + 2]
            spectrum = _spectrum(t[start:stop], y[start:stop], scale, window, fft_points, trusted)
            if spectrum is not None:
                fft_issue = ""
                break
    return Measurement(
        samples=len(t), frequency=1 / t_period if t_period else None, period=t_period,
        rms=float(np.sqrt(mean_square)) * scale, cycle_rms=cycle_rms, maximum=maximum, minimum=minimum,
        sample_rate=sample_rate, contiguous=int(lengths[-1]), spectrum=spectrum,
        duplicate_times=duplicates, irregular=irregular, fft_issue=fft_issue,
    )


def _period(t, y, dt):
    centered = y - y.mean()
    level = 0.25 * float(np.sqrt(np.mean(centered**2)))
    if level <= 1e-12:
        return None
    extremes = np.flatnonzero(np.abs(centered) >= level)
    transitions = np.flatnonzero((centered[extremes[:-1]] < 0) & (centered[extremes[1:]] > 0))
    if len(transitions) < 2:
        return None
    crossing = np.flatnonzero((centered[:-1] <= 0) & (centered[1:] > 0))
    low, high = extremes[transitions], extremes[transitions + 1]
    index = np.searchsorted(crossing, high) - 1
    k = crossing[np.maximum(index, 0)]
    k = k[(index >= 0) & (k >= low)]
    if len(k) < 2:
        return None
    crossing_times = t[k] - centered[k] * (t[k+1] - t[k]) / (centered[k+1] - centered[k])
    # 非正弦波一个周期内可能多次过零。验证候选周期能否使整段波形重合。
    for count in range(1, min(8, len(k) - 1) + 1):
        periods = crossing_times[count:] - crossing_times[:-count]
        period = float(np.median(periods))
        if period < 4 * dt or t[-1] - t[0] < 1.75 * period:
            continue
        if np.mean(np.abs(periods - period) <= 0.08 * period) < 0.8:
            continue
        probes = np.linspace(t[0], t[-1] - period, min(1024, len(t)))
        difference = np.interp(probes + period, t, centered) - np.interp(probes, t, centered)
        if float(np.mean(difference**2)) <= (0.48 * level)**2:
            return period
    return None


def _spectrum(t, y, scale, window, points, trusted):
    segment_samples = len(t)
    span_dt = (t[-1] - t[0]) / (segment_samples - 1)
    # 允许小幅抖动的连续段重采样，拒绝时基明显异常的片段。
    if np.max(np.abs(np.diff(t) / span_dt - 1)) > (0.35 if trusted else 0.18):
        return None
    count = min(len(t), points) if points else len(t)
    t, y = t[-count:], y[-count:]
    points = points or (1 << (count - 1).bit_length())
    dt = float((t[-1] - t[0]) / (count - 1))
    t_uniform = np.linspace(t[0], t[-1], count)
    deviation = float(np.max(np.abs(t - t_uniform)) / dt)
    if deviation > (0.20 if trusted else 0.15):
        return None
    resampled = deviation > 0.005
    if resampled:
        y = np.interp(t_uniform, t, y)
    weights = WINDOWS[window](count)
    gain = weights.sum()
    dc = float(np.sum(y * weights) / gain)
    windowed = weights * (y - dc)
    amplitude = 2 * np.abs(np.fft.rfft(windowed, n=points)) / gain
    amplitude[0] = 0
    if points % 2 == 0:
        amplitude[-1] /= 2
    frequencies = np.fft.rfftfreq(points, d=dt)
    fundamental = _fundamental(amplitude, frequencies[1], 1 / (count * dt))
    harmonics, thd = (), None
    if fundamental is not None:
        fundamental = _refine_peak(windowed, dt, fundamental, float(frequencies[1]))
        harmonics, thd = _harmonics(windowed, gain, dt, fundamental, scale)
    with np.errstate(over="ignore"):
        amplitude[0] = abs(dc)
        amplitude *= scale
    return Spectrum(frequencies, amplitude, 1 / dt, count, points, float(-t[-1]), harmonics, thd,
                    segment_samples, resampled)


def _fundamental(amplitude, step, resolution):
    peaks = np.flatnonzero((amplitude[1:-1] >= amplitude[:-2])
                           & (amplitude[1:-1] > amplitude[2:])) + 1
    peaks = peaks[peaks * step >= 2.5 * resolution]
    if not len(peaks):
        return None
    strongest = peaks[np.argmax(amplitude[peaks])]
    peak_height = amplitude[strongest]
    noise = float(np.median(amplitude[1:]))
    if peak_height < max(1e-10, 8 * noise) or peak_height < 0.2 * amplitude.max():
        return None

    def frequency(k):
        before, height, after = np.log(np.maximum(amplitude[k-1:k+2], np.finfo(float).tiny))
        curvature = before - 2 * height + after
        offset = 0.5 * (before - after) / curvature if curvature else 0
        return (k + float(np.clip(offset, -0.5, 0.5))) * step

    main = frequency(strongest)
    for k in peaks[(peaks < strongest) & (amplitude[peaks] >= 0.08 * peak_height)]:
        candidate = frequency(k)
        order = round(main / candidate)
        if 2 <= order <= 10 and abs(main - order * candidate) <= 0.5 * resolution:
            return candidate
    return main


def _refine_peak(windowed, dt, frequency, step):
    # Search between FFT bins to reduce off-bin error in higher-order measurements.
    phase = -2j * np.pi * dt * np.arange(len(windowed))

    def height(candidate):
        return abs(np.sum(windowed * np.exp(candidate * phase)))

    left, right = frequency - 0.6 * step, min(0.5 / dt, frequency + 0.6 * step)
    for _ in range(12):
        low = left + (right - left) / 3
        high = right - (right - left) / 3
        if height(low) < height(high):
            left = low
        else:
            right = high
    return (left + right) / 2


def _harmonics(windowed, gain, dt, fundamental, scale):
    # Evaluate the windowed DFT at integer multiples of the estimated base frequency.
    phase = -2j * np.pi * fundamental * dt * np.arange(len(windowed))
    limit = min(10, int((0.5 / dt - 0.5 / (len(windowed) * dt)) / fundamental))
    amplitudes = [float(2 * abs(np.sum(windowed * np.exp(order * phase))) / gain)
                  for order in range(1, limit + 1)]
    if not amplitudes or amplitudes[0] <= 1e-12:
        return (), None
    ratios = np.asarray(amplitudes) / amplitudes[0]
    harmonics = tuple(Harmonic(order, order * fundamental, amplitude * scale, 100 * float(ratio))
                      for order, (amplitude, ratio) in enumerate(zip(amplitudes, ratios), 1))
    thd = 100 * float(np.linalg.norm(ratios[1:])) if len(ratios) > 1 else None
    return harmonics, thd

