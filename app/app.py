"""Entry point for Windows and the packaged application."""
import argparse
import os
import sys
from pathlib import Path
from time import monotonic

os.environ.setdefault("PYQTGRAPH_QT_LIB", "PySide6")

from PySide6.QtCore import QPointF, QSettings, QTimer, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from motorcan.protocol import STEADY_IDS
from motorcan.theme import CHART_THEMES
from motorcan.window import MainWindow


def smoke_test(window, report):
    """在隔离设置和模拟控制器上检查打包后的实际界面。"""
    wave = window.wave
    deadline = monotonic() + 30
    timer = QTimer(window, interval=50, singleShot=True)

    def steps():
        window.mode_box.setCurrentIndex(window.mode_box.findData("sim"))
        window.tabs.setCurrentWidget(wave)
        window.toggle_connection()
        yield "模拟连接", lambda: window.online
        for choice in wave.plot_choices.values():
            choice.setCurrentIndex(0)
        wave.select_all.click()
        wave.window.setCurrentIndex(wave.window.findData(5))
        wave.capture.click()
        key = next(iter(wave.curves))
        plot = wave.plots[wave.signal_by_id[key].plot]
        yield "采集并滚动", lambda: wave.capturing and plot.viewRange()[0][1] > 5.05 and all(
            curve.xData is not None and len(curve.xData) for curve in wave.curves.values())
        steady = window.session.steady_snapshot()
        if not all(identifier in steady and steady[identifier][1] is not None for identifier in STEADY_IDS):
            raise RuntimeError("稳态 CAN 信号未收到")
        wave.capture.click()
        yield "停止采集", lambda: not wave.capturing and not window.capture_pending
        if any(choice.count() != 3 for choice in wave.plot_choices.values()):
            raise RuntimeError("绘图区选项不是 1、2、3")
        other = list(wave.curves)[1:3]
        for channel, group in zip(other, (2, 3)):
            wave.plot_choices[channel].setCurrentIndex(group - 1)
        if wave.open_groups != {1, 2, 3}:
            raise RuntimeError("未显示三个启用的绘图区")
        right = plot.viewRange()[0][1]
        wave.deselect_all.click()
        wave.items[key].setCheckState(0, Qt.CheckState.Checked)
        if wave.open_groups != {1} or plot.titleLabel.isVisible():
            raise RuntimeError("空绘图区或单图标题未隐藏")
        plot.setXRange(right - 4.25, right, padding=0)
        wave._redraw()
        from PySide6.QtTest import QTest

        x, y = wave.cursor_cache[key]
        viewport = wave.chart.viewport()
        for index in (len(x) // 3, len(x) * 2 // 3):
            pos = wave.chart.mapFromScene(plot.vb.mapViewToScene(QPointF(x[index], y[index])))
            QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, pos=pos)
            QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=pos)
        if len(wave.measurement_points) != 2 or wave.measurement_panel.differences[0].text() == "—":
            raise RuntimeError("A/B 曲线选点或差值未显示")
        before = plot.viewRange()
        second = wave.measurement_points[1]
        start = wave.chart.mapFromScene(plot.vb.mapViewToScene(QPointF(second.time - wave.origin, second.value)))
        target = len(x) // 2
        stop = wave.chart.mapFromScene(plot.vb.mapViewToScene(QPointF(x[target], y[target])))
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.qWait(50)
        QTest.mouseMove(viewport, stop, delay=20)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=stop)
        if wave.measurement_points[1] == second or plot.viewRange() != before:
            raise RuntimeError("拖动 B 点未吸附到新样点，或误改变了绘图范围")
        wave.measurement_panel.clear.click()
        if wave.measurement_points or not wave.store.valid_end_time() or plot.viewRange() != before:
            raise RuntimeError("清除选点影响了波形或绘图范围")
        panel = wave.analysis
        panel.select(key)
        panel.fft.setChecked(True)
        if not all(label.text() != "—" for label in panel.values.values()):
            raise RuntimeError(f"基本分析缺少有效结果：{panel.status.text()}")
        for column in (list(panel.values.values())[::2], list(panel.values.values())[1::2]):
            if len({field.x() for field in column}) != 1 or any(
                    not field.alignment() & Qt.AlignmentFlag.AlignLeft for field in column):
                raise RuntimeError("分析数值未按列左对齐")
        panel.calculate.click()
        yield "FFT 和谐波", lambda: panel.spectrum is not None and panel.harmonic_table.rowCount() > 0
        popup = panel.spectrum_window
        if not popup.isVisible() or popup.spectrum is not panel.spectrum:
            raise RuntimeError("FFT 未自动打开共用结果的频谱窗口")
        first = panel.spectrum
        marker_x, marker_y = popup.markers.getData()
        bins = first.frequency.searchsorted(marker_x)
        if len(bins) != panel.harmonic_table.rowCount() or not (
                (first.frequency[bins] == marker_x).all() and (first.amplitude[bins] == marker_y).all()):
            raise RuntimeError("基波或谐波标记未吸附到实际 FFT 频点")
        fft_layout = panel.fft_panel.layout()
        if fft_layout.itemAt(fft_layout.count() - 1).widget() is not panel.harmonic_table:
            raise RuntimeError("谐波表格下方仍有 FFT 说明区域")
        view = popup.chart.getViewBox()
        full = popup.chart.viewRange()
        before = plot.viewRange()
        rect = view.sceneBoundingRect()
        corner = popup.chart.mapFromScene(QPointF(rect.left() + 0.2 * rect.width(),
                                                 rect.top() + 0.2 * rect.height()))
        center = popup.chart.mapFromScene(rect.center())
        viewport = popup.chart.viewport()
        popup.zoom.click()
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=corner)
        QTest.mouseMove(viewport, center, delay=30)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=center)
        zoomed = popup.chart.viewRange()
        if any(axis[1] - axis[0] >= original[1] - original[0] for axis, original in zip(zoomed, full)):
            raise RuntimeError("频谱框选未缩小 X/Y 范围")
        popup.restore.click()
        pan_end = popup.chart.mapFromScene(QPointF(rect.left() + 0.8 * rect.width(),
                                                   rect.top() + 0.2 * rect.height()))
        QTest.mouseMove(viewport, center, delay=40)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=center)
        QTest.mouseMove(viewport, (center + pan_end) / 2, delay=30)
        QTest.mouseMove(viewport, pan_end, delay=30)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=pan_end)
        if not all(axis[0] < 0 < axis[1] for axis in popup.chart.viewRange()):
            raise RuntimeError("频谱平移未进入 X/Y 负数区域")
        for side in ("bottom", "left"):
            if popup.chart.getAxis(side).tickStrings([-10, 0, 10], 1, 10) != ["", "0", "10"]:
                raise RuntimeError("频谱负刻度或零点刻度文字未正确显示")
        popup.restore.click()
        if popup.chart.viewRange() != full or popup.zoom.isChecked() or plot.viewRange() != before:
            raise RuntimeError("恢复频谱视图未还原完整范围或影响了主绘图区")
        popup.close()
        panel.view_spectrum.click()
        if not popup.isVisible() or popup.spectrum is not first:
            raise RuntimeError("未能从已保存结果重新打开频谱")
        panel.calculate.click()
        yield "复用频谱窗口", lambda: panel.spectrum is not first
        if panel.spectrum_window is not popup or popup.spectrum is not panel.spectrum:
            raise RuntimeError("重复计算未复用频谱窗口")
        for theme in ("light", "dark"):
            window.theme_box.setCurrentIndex(window.theme_box.findData(theme))
            popup.resize(740, 420)
            QApplication.processEvents()
            if popup.chart.backgroundBrush().color().name() != CHART_THEMES[theme]["background"].lower():
                raise RuntimeError(f"FFT 图未应用 {theme} 主题")
            if popup.detail.height() < popup.detail.heightForWidth(popup.detail.width()):
                raise RuntimeError("频谱窗口底部说明显示不全")
        popup.close()

        def save_motor_options():
            dialog = QApplication.activeModalWidget()
            if dialog is not None:
                dialog.accept()

        QTimer.singleShot(0, save_motor_options)
        wave.motor.settings_button.click()
        if not wave.motor.config_path.is_file():
            raise RuntimeError("电机控制选项未保存")

        window.tabs.setCurrentWidget(window.parameters)
        window.parameters.read_button.click()
        yield "EEPROM 模拟读取", lambda: not window.parameters.model.busy and bool(window.parameters.model.rows) and all(
            row.device is not None for row in window.parameters.model.rows)
        window.tabs.setCurrentWidget(window.monitor)
        yield "CAN 报文监控", lambda: window.monitor.model.rowCount() > 0
        window.tabs.setCurrentWidget(window.flash)
        firmware = report.with_suffix(".hex")
        firmware.write_text(":020000040012E8\n:0400000049000800AB\n:020010001F5679\n:00000001FF\n", encoding="ascii")
        if not window.flash.select_file(firmware):
            raise RuntimeError("固件文件无法加载")
        window.flash.flash_button.click()
        yield "HEX 校验和模拟烧录", lambda: not window.flash.busy and window.flash.progress.property("phase") == "success"
        window.settings.sync()
        if (window.settings.status() != QSettings.Status.NoError or not Path(window.settings.fileName()).is_file()
                or QSettings(window.settings.fileName(), QSettings.Format.IniFormat).value("appearance/theme") != "dark"):
            raise RuntimeError("用户设置未持久化")
        if window.windowIcon().isNull():
            raise RuntimeError("应用图标缺失")
        samples = panel.spectrum.samples
        wave.clear.click()
        yield "清空波形", lambda: panel.spectrum is None
        if popup.spectrum is not None or panel.harmonic_table.rowCount() or panel.view_spectrum.isEnabled():
            raise RuntimeError("清空波形后仍保留 FFT 结果")
        return f"rx={window.session.rx} plots=3 cursor=AB-drag-clear FFT={samples} samples EEPROM={len(window.parameters.model.rows)}"

    operations = steps()
    pending = None

    def advance():
        nonlocal pending
        try:
            if pending is None or pending[1]():
                pending = next(operations)
            elif monotonic() >= deadline:
                raise RuntimeError(f"{pending[0]}超时")
            timer.start()
            return
        except StopIteration as complete:
            result = f"PASS {complete.value}"
        except Exception as error:
            result = f"FAIL {error}"
        timer.stop()
        report.write_text(result + "\n", encoding="utf-8")
        window.close()

    timer.timeout.connect(advance)
    timer.start()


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
        smoke_test(window, options.smoke_test)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

