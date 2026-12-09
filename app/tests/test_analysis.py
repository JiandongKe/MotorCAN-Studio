import unittest
from unittest.mock import patch

import numpy as np

from motorcan.analysis import WINDOWS, measure


class SignalAnalysisTests(unittest.TestCase):
    def test_time_domain_remains_available_without_fft(self):
        t = np.arange(4000) / 2000
        values = 200 + 1500 * np.sin(2 * np.pi * 50 * t)
        with patch("motorcan.analysis.np.fft.rfft") as fft:
            result = measure(t, values, 5)
        fft.assert_not_called()
        self.assertAlmostEqual(result.frequency, 50)
        self.assertAlmostEqual(result.period, 0.02)
        self.assertAlmostEqual(result.rms, np.hypot(200, 1500 / np.sqrt(2)))
        self.assertAlmostEqual(result.cycle_rms, result.rms)
        self.assertAlmostEqual(result.maximum, 1700)
        self.assertAlmostEqual(result.minimum, -1300)
        self.assertIsNone(result.spectrum)

    def test_fft_windows_frequency_amplitude_and_harmonics(self):
        base = 50.123
        t = np.arange(8000) / 2000
        phase = 2 * np.pi * base * t
        values = 200 + 1500 * np.sin(phase) + 300 * np.cos(2 * phase) + 150 * np.sin(3 * phase)
        for window in WINDOWS:
            with self.subTest(window=window):
                result = measure(t, values, 5, window, 8192)
                fft = result.spectrum
                self.assertEqual((fft.samples, fft.points), (8000, 8192))
                self.assertAlmostEqual(fft.frequency[-1], 1000)
                self.assertAlmostEqual(fft.amplitude[0], 200, delta=3)
                self.assertAlmostEqual(fft.harmonics[0].frequency, base, delta=0.005)
                for line, expected in zip(fft.harmonics[:3], (1500, 300, 150)):
                    self.assertAlmostEqual(line.amplitude, expected, delta=6)
                    self.assertAlmostEqual(line.frequency, base * line.order, delta=0.015)
                self.assertAlmostEqual(fft.thd, np.hypot(20, 10), delta=0.45)

    def test_nonuniform_times_drop_duplicates_and_split_gaps(self):
        t = np.arange(1500, dtype=float) * 0.001
        t += np.sin(0.6 * np.arange(len(t))) * 0.00007
        t[300:] += 2
        values = np.sin(2 * np.pi * 30 * t)
        t, values = np.r_[t[::-1], t[-1]], np.r_[values[::-1], values[-1]]
        result = measure(t + 1_700_000_000, values, 5, "hann")
        self.assertEqual(result.samples, 1500)
        self.assertEqual(result.contiguous, 1200)
        self.assertTrue(result.duplicate_times)
        self.assertAlmostEqual(result.frequency, 30, delta=0.02)
        self.assertAlmostEqual(result.spectrum.sample_rate, 1000, delta=0.2)
        self.assertAlmostEqual(result.spectrum.harmonics[0].amplitude, 1, delta=0.01)

    def test_fft_uses_latest_sufficient_segment_after_gap(self):
        first = np.arange(1000) / 1000
        tail = 2 + np.arange(12) / 1000
        t = np.r_[first, tail]
        values = 2 * np.sin(2 * np.pi * 25 * t)
        result = measure(t, values, 3, "hann")
        self.assertEqual(result.contiguous, 12)
        self.assertEqual(result.spectrum.samples, 1000)
        self.assertAlmostEqual(result.spectrum.end_offset, tail[-1] - first[-1])
        self.assertAlmostEqual(result.spectrum.harmonics[0].frequency, 25, delta=0.02)

    def test_dominant_second_harmonic_keeps_base_frequency(self):
        t = np.arange(4000) / 2000
        phase = 2 * np.pi * 40 * t
        result = measure(t, 20 * np.sin(phase) + 100 * np.cos(phase * 2), 3, "hann")
        self.assertAlmostEqual(result.frequency, 40, delta=0.02)
        self.assertAlmostEqual(result.spectrum.harmonics[0].frequency, 40, delta=0.01)
        self.assertAlmostEqual(result.spectrum.harmonics[1].frequency, 80, delta=0.02)
        self.assertAlmostEqual(result.spectrum.harmonics[1].percent, 500, delta=1)

    def test_automatic_fft_covers_all_buffered_window_samples(self):
        t = np.arange(20000) / 1000
        fft = measure(t, np.ones(len(t)), None, "hann").spectrum
        self.assertEqual(fft.samples, 20000)
        self.assertEqual(fft.points, 32768)

    def test_short_dc_and_nyquist_signals(self):
        t = np.arange(1024) / 1024
        short = measure(t[:5], np.ones(5), 1, "hann")
        self.assertIsNone(short.frequency)
        self.assertIsNone(short.spectrum)
        dc = measure(t, np.full(1024, -25.0), 1, "hann")
        self.assertEqual(dc.rms, 25)
        self.assertIsNone(dc.cycle_rms)
        self.assertEqual(dc.spectrum.harmonics, ())
        self.assertEqual(dc.spectrum.amplitude[0], 25)
        self.assertFalse(dc.spectrum.amplitude[1:].any())
        y = 12.0 * (-1) ** np.arange(1024)
        nyquist = measure(t, y, 1, "rect").spectrum
        self.assertAlmostEqual(nyquist.frequency[-1], 512)
        self.assertAlmostEqual(nyquist.amplitude[-1], 12)

    def test_cycle_rms_uses_recent_complete_period_not_partial_window(self):
        t = np.arange(255) / 1000
        values = 4 + 3 * np.sin(2 * np.pi * 10 * t)
        result = measure(t, values)
        self.assertAlmostEqual(result.rms, np.sqrt(np.mean(values**2)))
        self.assertAlmostEqual(result.cycle_rms, np.hypot(4, 3 / np.sqrt(2)), delta=0.002)
        self.assertGreater(abs(result.rms - result.cycle_rms), 0.1)
        short = measure(t[:98], values[:98])
        self.assertIsNone(short.frequency)
        self.assertIsNone(short.cycle_rms)

    def test_weighted_rms_and_invalid_inputs(self):
        result = measure([0, 1, 3, np.nan], [0, 0, 4, 99])
        self.assertEqual(result.samples, 3)
        self.assertAlmostEqual(result.rms, np.sqrt(32 / 6))
        self.assertEqual(result.maximum, 4)
        self.assertIsNone(measure([0, 1], [np.nan, np.inf]).rms)

    def test_segment_break_and_fixed_fft_point_limit(self):
        t = np.arange(1100) / 1000
        y = 2 * np.sin(2 * np.pi * 25 * t)
        segments = np.r_[np.zeros(600), np.ones(500)]
        y[-1] = np.nan
        result = measure(t, y, window="hann", fft_points=256, segments=segments)
        self.assertEqual(result.contiguous, 499)
        self.assertEqual((result.spectrum.segment_samples, result.spectrum.samples), (499, 256))
        self.assertAlmostEqual(result.spectrum.harmonics[0].frequency, 25, delta=0.02)

    def test_square_wave_period_and_rms_include_its_dc_component(self):
        t = np.arange(2345) / 2000
        values = np.where(np.arange(len(t)) % 100 < 30, 3.0, -1.0)
        result = measure(t, values)
        self.assertAlmostEqual(result.frequency, 20)
        self.assertAlmostEqual(result.cycle_rms, np.sqrt(3.4), delta=0.003)
        self.assertIsNone(measure(t, t**2).frequency)

