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


@dataclass(frozen=True)
class Measurement:
    samples: int = 0
    frequency: float | None = None
    period: float | None = None
    mean: float | None = None
    rms: float | None = None
    ac_rms: float | None = None
    peak_to_peak: float | None = None
    sample_rate: float | None = None
    contiguous: int = 0
    spectrum: Spectrum | None = None
    duplicate_times: bool = False
    irregular: bool = False


def measure(timestamps, values, seconds, window=None, fft_points=0, *, trusted=True):
    """Analyze the latest window of one channel. Frequency uses no FFT by default."""
    if not len(values):
        return Measurement()
    valid = np.isfinite(timestamps) & np.isfinite(values)
    marker_times = timestamps[np.isfinite(timestamps) & ~np.isfinite(values)]
    t, y = timestamps[valid], values[valid]
    if not len(t):
        return Measurement()
    origin = t.max()
    t = t - origin
    marker_times = marker_times - origin
    if seconds is not None:
        recent = t >= -seconds
        t, y = t[recent], y[recent]
    if np.any(np.diff(t) < 0):
        order = np.argsort(t, kind="stable")
        t, y = t[order], y[order]
    distinct = np.r_[np.diff(t) > 0, True]
    duplicates = not distinct.all()
    t, y = t[distinct], y[distinct]

    scale = float(np.max(np.abs(y)))
    y = y / scale if scale else y
    average = float(y.mean())
    centered = y - average
    mean = average * scale
    rms = float(np.sqrt(np.mean(y**2))) * scale
    ac_rms = float(np.sqrt(np.mean(centered**2))) * scale
    peak_to_peak = float(y.max() - y.min()) * scale
    t_period, sample_rate, spectrum = None, None, None
    irregular = False
    breaks = np.empty(0, dtype=int)
    continuous_t, continuous_y = t, y
    if len(t) > 1:
        intervals = np.diff(t)
        typical = float(np.median(intervals))
        breaks = np.flatnonzero(intervals > 4 * typical)
        boundaries = np.searchsorted(t, marker_times, side="left") - 1
        breaks = np.union1d(breaks, boundaries[(boundaries >= 0) & (boundaries < len(t) - 1)])
        if len(breaks):
            start = breaks[-1] + 1
            continuous_t, continuous_y = t[start:], y[start:]
    if trusted and len(continuous_t) > 1:
        dt = float((continuous_t[-1] - continuous_t[0]) / (len(continuous_t) - 1))
        sample_rate = 1 / dt
        irregular = bool(np.mean(np.abs(np.diff(continuous_t) - dt) > 0.3 * dt) > 0.15)
        t_period = _period(continuous_t, continuous_y, dt)
    if window is not None and trusted:
        # A short tail after a gap cannot support FFT. Use the newest eligible
        # segment in the window and preserve its age for the result display.
        edges = np.r_[0, breaks + 1, len(t)]
        eligible = np.flatnonzero(np.diff(edges) >= MIN_FFT_SAMPLES)
        if len(eligible):
            segment = eligible[-1]
            start, stop = edges[segment:segment + 2]
            spectrum = _spectrum(t[start:stop], y[start:stop], scale, window, fft_points)
    return Measurement(
        samples=len(t), frequency=1 / t_period if t_period else None, period=t_period,
        mean=mean, rms=rms, ac_rms=ac_rms, peak_to_peak=peak_to_peak,
        sample_rate=sample_rate, contiguous=len(continuous_t), spectrum=spectrum,
        duplicate_times=duplicates, irregular=irregular,
    )


def _period(t, y, dt):
    centered = y - y.mean()
    level = 0.25 * float(np.sqrt(np.mean(centered**2)))
    if level <= 1e-12:
        return None
    extremes = np.flatnonzero(np.abs(centered) >= level)
    transitions = np.flatnonzero((centered[extremes[:-1]] < 0) & (centered[extremes[1:]] > 0))
    if len(transitions) < 3:
        return None
    crossing = np.flatnonzero((centered[:-1] <= 0) & (centered[1:] > 0))
    low, high = extremes[transitions], extremes[transitions + 1]
    index = np.searchsorted(crossing, high) - 1
    k = crossing[np.maximum(index, 0)]
    k = k[(index >= 0) & (k >= low)]
    if len(k) < 3:
        return None
    crossing_times = t[k] - centered[k] * (t[k+1] - t[k]) / (centered[k+1] - centered[k])
    periods = np.diff(crossing_times)
    period = float(np.median(periods))
    if period < 4 * dt or np.mean(np.abs(periods - period) <= 0.1 * period) < 0.8:
        return None
    return period


def _spectrum(t, y, scale, window, points):
    count = min(len(t), points) if points else len(t)
    t, y = t[-count:], y[-count:]
    points = points or (1 << (count - 1).bit_length())
    dt = float((t[-1] - t[0]) / (count - 1))
    t_uniform = np.linspace(t[0], t[-1], count)
    # Bound phase deviation at Nyquist; never synthesize replacements for missing samples.
    if np.max(np.abs(t - t_uniform)) > 0.20 * dt:
        return None
    weights = WINDOWS[window](count)
    gain = weights.sum()
    windowed = weights * (y - np.sum(y * weights) / gain)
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
        amplitude *= scale
    return Spectrum(frequencies, amplitude, 1 / dt, count, points, float(-t[-1]), harmonics, thd)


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

