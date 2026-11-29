"""Render a fixed gap fixture in native Qt without opening a CAN adapter."""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import numpy as np
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication

from motorcan.config import fixed_protocol, fixed_signals
from motorcan.protocol import Frame
from motorcan.session import Session
from motorcan.window import MainWindow
from motorcan.wire import WAVE_ENDIAN, WAVE_IDS


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("png", type=Path)
    args = parser.parse_args()
    app = QApplication([])
    app.setStyle("Fusion")
    with TemporaryDirectory() as folder:
        window = MainWindow(QSettings(str(Path(folder) / "demo.ini"), QSettings.Format.IniFormat))
        window.wave.channel_count.setValue(4)
        signals = fixed_signals("sim", 4)
        session = Session("sim", "", 500000, signals, (), fixed_protocol())
        session.transport = type("Period", (), {"sample_period": 0.01})()
        start = monotonic()
        for sequence in range(601):
            timestamp = start + 0.01 * sequence
            for group, identifier in enumerate(WAVE_IDS[:2]):
                if 380 <= sequence < 440 or (group == 1 and 195 <= sequence < 255):
                    continue
                raw = round(12000 * np.sin(sequence * 0.042 + group))
                payload = sequence.to_bytes(2, WAVE_ENDIAN) + raw.to_bytes(2, WAVE_ENDIAN, signed=True) * 3
                session._recv(Frame(1_700_000_000 + timestamp - start, identifier, False, 8, payload,
                                    received=timestamp, source_time=timestamp))
        session._publish_wave(session.wave_sequence.flush(force=True))
        wave = window.wave
        wave.apply(signals, session.samples, origin=start)
        wave.layout_choice.setCurrentIndex(2)
        wave.link_x.setChecked(True)
        assert wave.open_groups == {1, 2}
        wave.plot_choices["ch04"].setCurrentIndex(1)
        for key in ("ch02", "ch03"):
            wave.items[key].setCheckState(0, Qt.CheckState.Unchecked)
        window.show()
        app.processEvents()
        wave._fit()
        app.processEvents()
        expected = dict(valid=1022, missing_samples=180, missing_frames=180, missing_points=300)
        for key, value in expected.items():
            assert session.wave_sequence.stats[key] == value, session.wave_sequence.stats
        assert np.isnan(wave.curves["ch01"].yData).sum() == 1
        assert np.isnan(wave.curves["ch04"].yData).sum() == 2
        window.statusBar().showMessage("模拟数据 · CH4 局部缺帧 1.95–2.54 s · 整组缺失 3.80–4.39 s")
        app.processEvents()
        assert window.grab().save(str(args.png))
        print(dict(session.wave_sequence.stats))
        window.close()


if __name__ == "__main__":
    main()
