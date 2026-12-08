"""Timed software-only burn-in for 32 active traces and bounded sample buffers."""
import argparse
import os
import tempfile
from pathlib import Path
from time import monotonic, sleep

os.environ.setdefault("PYQTGRAPH_QT_LIB", "PySide6")

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QApplication

from motorcan.theme import STYLESHEET
from motorcan.window import MainWindow


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=90)
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument("--fft", action="store_true")
    args = parser.parse_args()
    app = QApplication([])
    app.setStyle("Fusion")
    app.setStyleSheet(STYLESHEET)
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)
        settings = QSettings(str(directory / "test.ini"), QSettings.Format.IniFormat)
        settings.setValue("sim/channel_count", 32)
        window = MainWindow(settings)
        window.show()
        window.wave.window.setCurrentIndex(4)
        window.simulated_rate = 350
        window.toggle_connection()
        maximum_gap = 0
        start = previous = monotonic()
        results = []

        def heartbeat():
            nonlocal previous, maximum_gap
            if not window.wave.capturing and window.wave.capture.isEnabled():
                window.wave.capture.click()
            now = monotonic()
            maximum_gap = max(maximum_gap, now - previous)
            previous = now
            if now - start >= args.seconds:
                timer.stop()
                elapsed = now - start
                rx = window.session.rx
                frames_per_second = rx / elapsed
                plotted = sum(curve.xData is not None and len(curve.xData) > 0
                              for curve in window.wave.curves.values())
                renders = window.wave.count
                maximum_gap_ms = maximum_gap * 1000
                print(f"elapsed={elapsed:.2f}s rx={rx} rx_rate={frames_per_second:.1f}/s "
                      f"gui_refreshes={renders} mean_gui_fps={renders/elapsed:.2f} "
                      f"max_heartbeat_gap={maximum_gap_ms:.1f}ms curves={plotted}", flush=True)
                screenshot_ok = args.screenshot is None or window.grab().save(str(args.screenshot))
                fft_ok = True
                if args.fft:
                    wave = window.wave
                    signal = window.signals[0]
                    wave.analysis.select(signal.id)
                    wave.analysis.fft.setChecked(True)
                    right = wave.store.time_and_stats()[0] - wave.origin
                    wave.analysis.fft_start.setText(f"{right - 10:.6f}")
                    wave.analysis.fft_stop.setText(f"{right:.6f}")
                    wave.analysis.calculate.click()
                    deadline = monotonic() + 5
                    while not wave.analysis.calculate.isEnabled() and monotonic() < deadline:
                        app.processEvents()
                        sleep(0.01)
                    spectrum = wave.analysis.spectrum
                    fft_ok = spectrum is not None and spectrum.samples >= 32
                    print(f"fft_samples={spectrum.samples if spectrum is not None else 0} "
                          f"offset={spectrum.end_offset if spectrum is not None else 'n/a'}", flush=True)
                results.extend((plotted == 32, window.session.errors == 0, renders / elapsed >= 21,
                                maximum_gap_ms < 550, frames_per_second > 1200, screenshot_ok, fft_ok))
                QTimer.singleShot(0, window.close)

        timer = QTimer()
        timer.timeout.connect(heartbeat)
        timer.start(50)
        app.exec()
        assert results and all(results), results


if __name__ == "__main__":
    main()

