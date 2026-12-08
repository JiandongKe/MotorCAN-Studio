"""Entry point for Windows and the packaged application."""
import argparse
import os
import sys
from pathlib import Path

os.environ.setdefault("PYQTGRAPH_QT_LIB", "PySide6")

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from motorcan.protocol import STEADY_IDS
from motorcan.window import MainWindow


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke-test", type=Path, help=argparse.SUPPRESS)
    options = parser.parse_args()
    app = QApplication(sys.argv[:1])
    app.setOrganizationName("MotorControl")
    app.setApplicationName("MotorCan")
    app.setStyle("Fusion")
    app.setWindowIcon(QIcon(str(Path(__file__).resolve().parent / "installer" / "MotorCAN-Studio.ico")))
    settings = None
    if options.smoke_test:
        settings = QSettings(str(options.smoke_test.with_suffix(".ini")), QSettings.Format.IniFormat)
    window = MainWindow(settings)
    window.show()
    if options.smoke_test:
        window.mode_box.setCurrentIndex(window.mode_box.findData("sim"))
        window.tabs.setCurrentWidget(window.wave)
        window.toggle_connection()

        def start_capture():
            if window.online:
                window.wave.capture.click()
            elif not window.session_finished:
                QTimer.singleShot(20, start_capture)

        def finish():
            steady = window.session.steady_snapshot()
            curves = window.wave.curves
            drawn = bool(curves) and all(curve.xData is not None and len(curve.xData) > 0
                                         for curve in curves.values())
            steady_ok = all(identifier in steady and steady[identifier][1] is not None
                            for identifier in STEADY_IDS)
            passed = window.online and window.session.rx > 0 and drawn and steady_ok
            options.smoke_test.write_text(
                f"{'PASS' if passed else 'FAIL'} rx={window.session.rx} signals={len(curves)} "
                f"steady_frames={len(steady)}\n",
                encoding="utf-8",
            )
            window.close()

        QTimer.singleShot(0, start_capture)
        QTimer.singleShot(1800, finish)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

