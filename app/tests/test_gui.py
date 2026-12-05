import csv
from dataclasses import replace
import os
import tempfile
import unittest
from pathlib import Path
from queue import Empty, Queue
from time import monotonic, time
from unittest.mock import patch

import numpy as np

os.environ.setdefault("PYQTGRAPH_QT_LIB", "PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPointF, QRectF, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QSpinBox
from openpyxl import Workbook, load_workbook

from motorcan.config import write_json
from motorcan.samples import SampleStore
from motorcan.parameter_page import READ_COLUMN, STATUS_COLUMN, WRITE_COLUMN
from motorcan.parameter_excel import HEADERS, SHEET
from motorcan.monitor import TransmitDialog, TransmitMessage
from motorcan.motor_control import MotorOptionsDialog
from motorcan.protocol import Frame
from motorcan.waveform import WavePage
from motorcan.theme import FramedCheckBox, STYLESHEET
from motorcan.window import MainWindow
from test_can_flash import hex_record

APPLICATION = QApplication([])
APPLICATION.setStyle("Fusion")
APPLICATION.setStyleSheet(STYLESHEET)


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.files = tempfile.TemporaryDirectory()
        self.directory = Path(self.files.name)
        self.window = MainWindow(QSettings(str(self.directory / "profiles.ini"), QSettings.Format.IniFormat))
        self.window.show()

    def tearDown(self):
        self.window.close()
        self.wait(lambda: not self.window.isVisible())
        self.window.deleteLater()
        APPLICATION.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.files.cleanup()

    def wait(self, condition, seconds=4):
        end = monotonic() + seconds
        while not condition() and monotonic() < end:
            QTest.qWait(15)
        self.assertTrue(condition())

    def connect(self):
        self.window.toggle_connection()
        self.wait(lambda: self.window.online)

    def disconnect(self):
        self.window.toggle_connection()
        self.wait(lambda: self.window.session_finished and not self.window.online)

    def test_firmware_flash_is_last_and_saved_monitor_page_is_restored(self):
        ini = self.directory / "profiles.ini"
        settings = QSettings(str(ini), QSettings.Format.IniFormat)
        settings.setValue("window/page", 3)  # CAN monitor's existing saved ID
        settings.sync()
        restored = MainWindow(settings)
        try:
            self.assertEqual([restored.tabs.tabText(i) for i in range(restored.tabs.count())],
                             ["实时波形监控", "EEPROM 参数管理", "CAN 报文监控", "固件烧录"])
            self.assertIs(restored.tabs.currentWidget(), restored.monitor)
            restored.tabs.setCurrentWidget(restored.flash)
        finally:
            restored.close()
        self.assertEqual(settings.value("window/page", type=int), 2)

    def test_wave_actions_share_tab_row_and_hide_on_other_pages(self):
        window = self.window
        tabs, wave = window.tabs, window.wave
        actions = tabs.cornerWidget(Qt.Corner.TopRightCorner)
        self.assertIs(actions, wave.workspace_actions)
        for width in (1330, window.minimumWidth()):
            window.resize(width, 810)
            APPLICATION.processEvents()
            self.assertTrue(actions.isVisible())
            self.assertFalse(tabs.tabBar().geometry().intersects(actions.geometry()))
            self.assertLessEqual(actions.geometry().right(), tabs.rect().right())
            self.assertTrue(actions.geometry().top() <= tabs.tabBar().geometry().bottom())
            self.assertLess(actions.mapToGlobal(QPointF(0, 0).toPoint()).y(),
                            wave.metric_cards[0][0].mapToGlobal(QPointF(0, 0).toPoint()).y())
        self.assertEqual([actions.layout().itemAt(i).widget().text() for i in range(6)],
                         ["保存当前", "信号", "分析", "记录 CSV", "导出缓存", "离线波形"])
        wave.panel_buttons[0].click()
        self.assertFalse(wave.tree.isVisible())
        tabs.setCurrentWidget(window.parameters)
        APPLICATION.processEvents()
        self.assertFalse(actions.isVisible())
        tabs.setCurrentWidget(wave)
        APPLICATION.processEvents()
        self.assertTrue(actions.isVisible())
        wave.panel_buttons[0].click()
        self.assertTrue(wave.tree.isVisible())

    def test_motor_panel_fits_at_minimum_size_in_light_and_dark_themes(self):
        window = self.window
        wave, motor = window.wave, window.wave.motor
        window.tabs.setCurrentWidget(wave)
        scroll = wave.splitter.widget(2)
        for theme in ("dark", "light"):
            window.theme_box.setCurrentIndex(window.theme_box.findData(theme))
            for width, height in ((1330, 810), (window.minimumWidth(), window.minimumHeight())):
                window.resize(width, height)
                APPLICATION.processEvents()
                viewport = scroll.viewport()
                self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
                for button in (motor.settings_button, motor.send_button, motor.stop_button):
                    top_left = button.mapTo(viewport, button.rect().topLeft())
                    bottom_right = button.mapTo(viewport, button.rect().bottomRight())
                    self.assertTrue(viewport.rect().contains(top_left) and viewport.rect().contains(bottom_right))
                    self.assertGreaterEqual(button.width(), button.sizeHint().width())
                self.assertEqual(motor.send_button.y(), motor.stop_button.y())
                self.assertLess(motor.send_button.geometry().right(), motor.stop_button.x())
        self.assertEqual(motor.layout().count(), 4)
        self.assertEqual(motor.stop_button.objectName(), "motorStop")
        self.assertGreater(wave.analysis.mapTo(wave, wave.analysis.rect().topLeft()).y(),
                           motor.mapTo(wave, motor.rect().bottomLeft()).y())

    def test_motor_settings_refresh_and_persist_without_sending(self):
        window = self.window
        motor = window.wave.motor
        self.assertFalse(motor.send_button.isEnabled())
        self.assertFalse(motor.stop_button.isEnabled())

        def edit_options(dialog):
            request = dialog.tables["request"]
            for tab in dialog.tables.values():
                self.assertTrue(tab.table.verticalHeader().isHidden())
                self.assertEqual([tab.table.horizontalHeaderItem(i).text() for i in range(tab.table.columnCount())],
                                 ["枚举数值", "显示名称", "启用"])
            self.assertFalse(request.remove.isEnabled())
            self.assertFalse(request.table.item(0, 0).flags() & Qt.ItemFlag.ItemIsEditable)
            self.assertFalse(request.table.item(0, 2).flags() & Qt.ItemFlag.ItemIsUserCheckable)
            request.add.click()
            row = request.table.rowCount() - 1
            request.table.setCurrentCell(row, 0)
            request.table.item(row, 0).setText("147")
            request.table.item(row, 1).setText("新请求")
            request.up.click()
            self.assertEqual(request.entries()[-2]["value"], 147)
            request.down.click()
            self.assertEqual(request.entries()[-1]["value"], 147)
            sensor = dialog.tables["sensor"]
            sensor.remove.click()
            self.assertEqual(sensor.table.rowCount(), 3)
            sensor.restore.click()
            self.assertEqual(sensor.table.rowCount(), 4)
            sensor.table.item(1, 2).setCheckState(Qt.CheckState.Unchecked)
            dialog.accept()
            return dialog.result()

        with patch.object(MotorOptionsDialog, "exec", new=edit_options), patch.object(window, "_enqueue") as enqueue:
            motor.settings_button.click()
        enqueue.assert_not_called()
        self.assertTrue((self.directory / "motor-control-options.json").is_file())
        self.assertEqual(motor.choices["request"].currentData(), 0)
        self.assertEqual(motor.choices["request"].itemText(motor.choices["request"].findData(147)), "新请求")
        self.assertEqual(motor.choices["sensor"].findData(1), -1)
        restored = MainWindow(window.settings)
        try:
            self.assertEqual(restored.wave.motor.choices["request"].findData(147), 7)
            self.assertEqual(restored.wave.motor.choices["sensor"].findData(1), -1)
        finally:
            restored.close()

    def test_motor_buttons_send_only_on_click_and_fault_can_be_cleared_twice(self):
        window = self.window
        motor = window.wave.motor
        self.assertEqual(motor.choices["request"].currentData(), 0)
        self.assertEqual(motor.speed.value(), 0)
        self.assertTrue(motor.forward.isChecked())
        self.assertFalse(motor.clear_fault.isChecked())
        self.connect()
        self.assertFalse(motor.send_button.isEnabled() or motor.stop_button.isEnabled())
        self.disconnect()

        window.mode_box.setCurrentIndex(window.mode_box.findData("pcan"))
        rx = Queue()

        def receive(timeout):
            try:
                return rx.get(timeout=timeout)
            except Empty:
                return None

        with patch("motorcan.transport.can.Bus") as create_bus:
            bus = create_bus.return_value
            bus.recv.side_effect = receive
            bus.status.return_value = 0
            self.connect()
            request = motor.choices["request"]
            request.setCurrentIndex(request.findData(6))
            motor.choices["angle_source"].setCurrentIndex(motor.choices["angle_source"].findData(4))
            motor.choices["sensor"].setCurrentIndex(motor.choices["sensor"].findData(1))
            motor.speed.setValue(1000)
            self.assertFalse(motor.clear_fault.isEnabled())
            QTest.qWait(60)
            bus.send.assert_not_called()
            motor.send_button.click()
            motor.send_button.click()
            self.wait(lambda: motor.pending is None)
            self.assertEqual(bus.send.call_count, 1)
            message, = bus.send.call_args.args
            self.assertEqual((message.arbitration_id, message.dlc, bytes(message.data)),
                             (0x200, 8, bytes.fromhex("06 E8 03 00 04 01 00 00")))

            def change_running_enum(dialog):
                dialog.tables["request"].table.item(6, 0).setText("147")
                dialog.accept()
                return dialog.result()

            with patch.object(MotorOptionsDialog, "exec", new=change_running_enum):
                motor.settings_button.click()
            self.assertEqual(request.currentData(), 0)
            request.setCurrentIndex(request.findData(147))
            QTest.qWait(60)
            self.assertEqual(bus.send.call_count, 1)
            motor.send_button.click()
            self.wait(lambda: motor.pending is None)
            self.assertEqual(bus.send.call_args.args[0].data[0], 147)

            motor.speed.lineEdit().clear()
            motor.reverse.setChecked(True)
            self.assertFalse(motor.speed.hasAcceptableInput())
            motor.stop_button.click()
            self.wait(lambda: motor.pending is None)
            self.assertEqual(bytes(bus.send.call_args.args[0].data), bytes(8))
            self.assertEqual((request.currentData(), motor.speed.value()), (0, 0))
            self.assertFalse(motor.clear_fault.isChecked())

            for _ in range(2):
                motor.clear_fault.setChecked(True)
                motor.send_button.click()
                self.wait(lambda: motor.pending is None)
                self.assertFalse(motor.clear_fault.isChecked())
            sent = [call.args[0] for call in bus.send.call_args_list]
            self.assertEqual([message.data[7] for message in sent], [0, 0, 0, 1, 0, 1, 0])
            self.assertTrue(all(message.data[0] == 0 and message.data[6] == 0 for message in sent[2:]))
            self.assertTrue(all(message.arbitration_id == 0x200 and message.dlc == 8
                                and not message.is_extended_id and not message.is_remote_frame for message in sent))
            QTest.qWait(60)
            self.assertEqual(window.session.tx, 7)
            self.assertEqual([frame.data[7] for frame in window.session.recent_frames() if frame.direction == "TX"],
                             [0, 0, 0, 1, 0, 1, 0])

            bus.send.side_effect = OSError("测试发送错误")
            motor.stop_button.click()
            self.wait(lambda: motor.pending is None)
            self.assertIn("电机指令发送失败", window.statusBar().currentMessage())
            self.disconnect()
        self.assertFalse(motor.send_button.isEnabled() or motor.stop_button.isEnabled())

    def test_wave_csv_snapshots_current_visibility_when_recording_and_exporting(self):
        self.connect()
        wave = self.window.wave
        self.wait(lambda: wave.store.end_time() is not None)
        wave.items["ch01"].setCheckState(0, Qt.CheckState.Unchecked)
        wave.record.click()
        recording = self.window.recording_paths["wave"]
        self.wait(lambda: recording.exists())
        wave.items["ch01"].setCheckState(0, Qt.CheckState.Checked)
        self.wait(lambda: "wave" in self.window.session.recorders)
        QTest.qWait(100)
        wave.record.click()
        self.wait(lambda: "已保存记录" in self.window.statusBar().currentMessage())
        with recording.open(encoding="utf-8", newline="") as source:
            flags = {row["visible"] for row in csv.DictReader(source) if row["signal"] == "ch01"}
        self.assertEqual(flags, {"0"})

        wave.deselect_all.click()
        self.window._export_wave()
        self.wait(lambda: "已导出波形" in self.window.statusBar().currentMessage())
        exported, = self.directory.glob("records/wave-cache-*.csv")
        with exported.open(encoding="utf-8", newline="") as source:
            flags = {row["visible"] for row in csv.DictReader(source)}
        self.assertEqual(flags, {"0"})

    def test_steady_values_continue_with_wave_capture_stopped_and_save_card(self):
        self.connect()
        wave = self.window.wave
        self.assertEqual(len(wave.metric_cards), 6)
        self.assertFalse(hasattr(wave, "template"))
        self.assertLess(wave.save_current.x(), wave.panel_buttons[0].x())
        self.assertIs(wave.layout_choice.parentWidget(), wave.tree.parentWidget())
        self.wait(lambda: wave.metric_cards[0][2].text() == "482")
        self.assertEqual(wave.metric_cards[4][2].text(), "-8")
        wave.stop.click()
        self.wait(lambda: not wave.capturing)
        end = wave.store.end_time()
        frames = self.window.session.steady_snapshot()
        self.wait(lambda: all(stamp > frames[key][0]
                              for key, (stamp, _) in self.window.session.steady_snapshot().items()))
        self.assertEqual(wave.store.end_time(), end)

        def fill_card():
            dialog = QApplication.activeModalWidget()
            name, unit = dialog.findChildren(QLineEdit, options=Qt.FindChildOption.FindDirectChildrenOnly)
            name.setText("母线电压")
            dialog.findChild(QSpinBox).setValue(100)
            unit.setText("V")
            dialog.accept()

        QTimer.singleShot(0, fill_card)
        QTest.mouseDClick(wave.metric_cards[0][0], Qt.MouseButton.LeftButton)
        self.assertEqual(wave.metric_cards[0][2].text(), "4.82 V")
        restored = MainWindow(QSettings(str(self.directory / "profiles.ini"), QSettings.Format.IniFormat))
        self.assertEqual(restored.wave.metric_settings[0], ("母线电压", 100, "V"))
        self.assertEqual(restored.wave.metric_cards[0][1].text(), "母线电压")
        restored.close()

    def test_v2_linked_layout_and_restart(self):
        self.connect()
        wave = self.window.wave
        wave.layout_choice.setCurrentIndex(4)
        wave.plot_choices["ch08"].setCurrentIndex(3)
        wave.link_x.setChecked(True)
        self.wait(lambda: wave.curves["ch08"].xData is not None)
        self.assertEqual(wave.open_groups, {1, 2, 3, 4})
        wave.plots[4].setXRange(0.1, 0.5, padding=0)
        wave._manual_range(4, [True, False])
        for plot in wave.plots.values():
            self.assertTrue(np.allclose(plot.viewRange()[0], (0.1, 0.5)))
        before_y = wave.plots[1].viewRange()[1]
        wave.plots[4].setYRange(-20, 80, padding=0)
        self.assertEqual(wave.plots[1].viewRange()[1], before_y)
        wave.search.setText("ch08")
        self.assertTrue(wave.items["ch01"].isHidden())
        self.assertTrue(wave.curves["ch01"].isVisible())
        wave.save_workspace()
        self.window.wave.fps.setCurrentIndex(1)
        self.assertEqual(self.window.timer.interval(), 17)
        self.disconnect()
        self.window.close()
        restored = MainWindow(self.window.settings)
        self.assertTrue(restored.wave.link_x.isChecked())
        self.assertEqual(restored.wave.layout_choice.currentIndex(), 4)
        self.assertEqual(restored.wave.signal_by_id["ch08"].plot, 4)
        self.assertEqual(restored.timer.interval(), 17)
        restored.close()

    def test_v2_capture_record_and_offline_replay(self):
        self.connect()
        window, session = self.window, self.window.session
        wave, monitor = window.wave, window.monitor
        wave.record.click()
        monitor.trace_record.click()
        self.wait(lambda: session.rx >= 80)
        wave.pause.click()
        before = len(session.samples.snapshot(keys=["ch01"])["ch01"])
        self.wait(lambda: len(session.samples.snapshot(keys=["ch01"])["ch01"]) > before)
        wave.stop.click()
        self.wait(lambda: not wave.capturing)
        end = session.samples.end_time()
        before = session.rx
        self.wait(lambda: session.rx >= before + 15)
        self.assertEqual(session.samples.end_time(), end)
        wave.start.click()
        self.wait(lambda: wave.capturing and session.samples.end_time() > end)
        wave.record.click()
        monitor.trace_record.click()
        wave.export_requested.emit()
        self.wait(lambda: window.export_thread is not None and not window.export_thread.is_alive())
        self.disconnect()
        with window.recording_paths["wave"].open(encoding="utf-8", newline="") as source:
            recorded = list(csv.DictReader(source))
        self.assertGreater(len(recorded), 40)
        self.assertTrue(all((-32768 <= int(row["raw_int16"]) <= 32767) if row["missing"] == "0" else row["raw_int16"] == "" for row in recorded))
        self.assertEqual(len(list((self.directory / "records").glob("wave-cache-*.csv"))), 1)
        tx_before = session.tx
        self.assertTrue(monitor.start_replay(window.recording_paths["trace"]))
        self.wait(lambda: len(monitor.replay_buffer) > 10)
        self.assertEqual(session.tx, tx_before)
        self.assertTrue(all(row.frame.direction == "RX" for row in monitor.model.rows))
        monitor._end_replay()

    def test_v2_flash_uses_simulator_and_suspends_periodic_tx(self):
        file = self.directory / "test.hex"
        file.write_text("\n".join((hex_record(4, 0, bytes.fromhex("0012")),
                                      hex_record(0, 0, bytes.fromhex("49000800")),
                                      hex_record(0, 0x10, bytes.fromhex("1F56")),
                                      hex_record(1, 0))), encoding="ascii")
        with patch("motorcan.session.PcanTransport") as hardware:
            self.connect()
            self.window.submit_raw("raw_cycle", (91, Frame(0, 0x7E0, False, 0, b"", "TX"), 5))
            self.wait(lambda: 91 in self.window.session.transmit_snapshot()[1])
            self.assertTrue(self.window.flash.select_file(file))
            self.window.start_flash(file)
            self.wait(lambda: not self.window.flash.busy)
            hardware.assert_not_called()
        self.assertIn("模拟烧录完成", self.window.flash.status.text())
        self.assertIn("CRC32", self.window.flash.log.toPlainText())
        self.assertEqual(len(list((self.directory / "logs").glob("flash-*.log"))), 1)
        self.assertFalse(self.window.session.transmit_snapshot()[1])
        bad = self.directory / "bad.hex"
        bad.write_text("invalid", encoding="ascii")
        self.window.start_flash(bad)
        self.wait(lambda: not self.window.flash.busy)
        self.assertIn("起始符", self.window.flash.status.text())
        self.assertTrue(self.window.connect_button.isEnabled())

    def test_peak_preserving_display_reduction(self):
        x = np.linspace(0, 10, num=10000, endpoint=False)
        y = np.zeros_like(x)
        y[4847] = -32768
        y[4849] = 32767
        shown_x, shown_y = WavePage._display_data(x, y, [4, 5], 30)
        self.assertLessEqual(len(shown_y), 62)
        self.assertEqual((min(shown_y), max(shown_y)), (-32768, 32767))
        self.assertEqual(shown_x[np.argmin(shown_y)], x[4847])
        self.assertEqual(shown_x[np.argmax(shown_y)], x[4849])

    def test_plot_assignment_opens_regions_and_keeps_collecting(self):
        self.connect()
        wave = self.window.wave
        self.wait(lambda: len(wave.cursor_cache) == 8)
        self.assertEqual(wave.open_groups, {1})
        self.assertEqual(wave.tree.columnCount(), 4)
        self.assertEqual(wave.tree.headerItem().text(2), "绘图区")
        self.assertTrue(all(choice.count() == 4 and choice.currentData() == 1
                            for choice in wave.plot_choices.values()))
        height = wave.plots[1].vb.height()
        start_count = len(wave.store.snapshot(keys=["ch05"])["ch05"])
        wave.plot_choices["ch05"].setCurrentIndex(1)
        self.assertEqual(wave.open_groups, {1, 2})
        self.assertIn(wave.curves["ch05"], wave.plots[2].items)
        self.wait(lambda: wave.plots[1].vb.height() < height)
        wave.plot_choices["ch06"].setCurrentIndex(2)
        self.assertEqual(wave.open_groups, {1, 2, 3})
        self.assertIn(wave.curves["ch06"], wave.plots[3].items)
        wave.plot_choices["ch05"].setCurrentIndex(0)
        self.assertEqual(wave.open_groups, {1, 3})
        self.assertIsNone(wave.plots[2].scene())
        self.wait(lambda: len(wave.store.snapshot(keys=["ch05"])["ch05"]) > start_count)
        self.disconnect()
        self.connect()
        self.assertEqual(wave.open_groups, {1, 3})

    def test_scope_zoom_axes_fit_reset_and_cursor(self):
        self.connect()
        wave = self.window.wave
        self.wait(lambda: len(wave.cursor_cache) == 8)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        wave.pause.click()
        one, two = wave.plots[1].vb, wave.plots[2].vb
        QTest.qWait(25)
        x1, y1 = one.viewRange()
        x2, y2 = two.viewRange()
        rect = QRectF(x1[0] + 2, -1000, 0.5, 2000)
        QTest.mouseClick(wave.mouse_modes.button(3), Qt.MouseButton.LeftButton)
        self.assertEqual(one.mouseEnabled(), [False, True])
        one.showAxRect(rect)
        self.assertEqual(one.viewRange()[0], x1)
        self.assertNotEqual(one.viewRange()[1], y1)
        self.assertFalse(wave.following[1])
        self.assertFalse(wave.auto.isChecked())
        new_y = one.viewRange()[1]
        QTest.mouseClick(wave.mouse_modes.button(3), Qt.MouseButton.LeftButton)
        self.assertEqual(wave.mouse_modes.checkedId(), -1)
        self.assertEqual(one.state["mouseMode"], one.PanMode)
        QTest.mouseClick(wave.mouse_modes.button(2), Qt.MouseButton.LeftButton)
        self.assertEqual(one.mouseEnabled(), [True, False])
        wave.cursor_button.click()
        self.assertEqual(wave.mouse_modes.checkedId(), 2)
        wave.cursor_button.click()
        one.showAxRect(rect)
        self.assertNotEqual(one.viewRange()[0], x1)
        self.assertEqual(one.viewRange()[1], new_y)
        self.assertEqual(two.viewRange(), [x2, y2])
        self.assertFalse(wave.following[1])
        self.assertTrue(wave.following[2])
        self.assertFalse(wave.auto.isChecked())
        QTest.mouseClick(wave.mouse_modes.button(1), Qt.MouseButton.LeftButton)
        self.assertEqual(one.mouseEnabled(), [True, True])
        bounds = one.sceneBoundingRect()
        start = wave.chart.mapFromScene(bounds.center())
        end = wave.chart.mapFromScene(bounds.bottomRight() * 0.8 + bounds.center() * 0.2)
        previous = one.viewRange()
        QTest.mousePress(wave.chart.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(wave.chart.viewport(), end, delay=20)
        QTest.mouseRelease(wave.chart.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.assertNotEqual(one.viewRange()[0], previous[0])
        self.assertNotEqual(one.viewRange()[1], previous[1])
        QTest.mouseClick(wave.fit, Qt.MouseButton.LeftButton)
        self.assertEqual(wave.following, {1: False, 2: False})
        self.assertEqual(wave.mouse_modes.checkedId(), -1)
        self.assertEqual(one.state["mouseMode"], one.PanMode)
        before_pan = one.viewRange()
        QTest.mousePress(wave.chart.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(wave.chart.viewport(), end, delay=20)
        QTest.mouseRelease(wave.chart.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.assertNotEqual(one.viewRange()[0], before_pan[0])
        self.assertAlmostEqual(np.ptp(one.viewRange()[0]), np.ptp(before_pan[0]))
        wave.auto.setChecked(True)
        self.assertTrue(wave.auto.isChecked())
        self.assertEqual(one.viewRange()[0], x1)
        self.assertTrue(one.autoRangeEnabled()[1])
        wave._point((one.sceneBoundingRect().center(),))
        self.assertTrue(wave.cursor_lines[1][0].isVisible())
        wave.cursor_button.click()
        self.assertFalse(wave.cursor_lines[1][0].isVisible())
        self.assertEqual(wave.cursor.text(), "")
        wave.cursor_button.click()
        self.assertEqual(wave.cursor.text(), wave.cursor_hint)

    def test_pcan_curve_appearance_survives_restart(self):
        self.window.mode_box.setCurrentIndex(self.window.mode_box.findData("pcan"))
        wave = self.window.wave
        self.assertEqual([item.text(0) for item in wave.items.values()], [f"CH{i}" for i in range(1, 10)])
        key = next(iter(wave.items))
        with patch("motorcan.waveform.QInputDialog.getText", return_value=("相电流测试", True)):
            wave.tree.itemDoubleClicked.emit(wave.items[key], 0)
        with patch("motorcan.waveform.QColorDialog.getColor", return_value=QColor("#f1b234")):
            wave.color_buttons[key].click()
        self.assertEqual(wave.items[key].text(0), "相电流测试")
        self.assertEqual(wave.curves[key].opts["pen"].color().name(), "#f1b234")
        self.assertIn("#f1b234", wave.color_buttons[key].styleSheet())
        self.window.close()
        self.window = MainWindow(QSettings(str(self.directory / "profiles.ini"), QSettings.Format.IniFormat))
        self.window.show()
        self.window.mode_box.setCurrentIndex(self.window.mode_box.findData("pcan"))
        self.assertEqual(self.window.wave.items[key].text(0), "相电流测试")
        self.assertEqual(self.window.wave.curves[key].opts["pen"].color().name(), "#f1b234")

    def test_legacy_route_does_not_override_fixed_wire(self):
        legacy = self.directory / "old-signals.json"
        write_json(legacy, {"signals": [{
            "id": "vbus", "name": "旧改名", "can_id": 0x523, "offset": 2,
            "type": "int16", "byte_order": "little", "unit": "A", "scale": 0.01,
            "visible": True, "color": "#123456",
        }]})
        self.window.settings.setValue("pcan/signals", str(legacy))
        self.window.settings.setValue("pcan/protocol", str(legacy))
        self.window.mode_box.setCurrentIndex(self.window.mode_box.findData("pcan"))
        wave = self.window.wave
        self.assertFalse(hasattr(wave, "receive_inputs"))
        self.assertEqual([s.can_id for s in self.window.signals], [0x100] * 3 + [0x101] * 3 + [0x102] * 3)
        self.assertEqual((self.window.spec.request_id, self.window.spec.response_id), (0x600, 0x580))
        first = wave.signal_by_id["ch01"]
        self.assertEqual((first.name, first.unit, first.scale, first.byte_order), ("旧改名", "A", 0.01, "little"))

    def test_pcan_receives_fixed_wire_and_sends_edited_monitor_frames(self):
        frames = Queue()

        class MockPcan:
            sent = []
            def __init__(self, channel, bitrate):
                pass

            def recv(self, timeout):
                try:
                    return frames.get(timeout=timeout)
                except Empty:
                    return None

            def send_raw(self, frame):
                self.sent.append(frame)

            def close(self):
                pass

        self.window.mode_box.setCurrentIndex(self.window.mode_box.findData("pcan"))
        with patch("motorcan.session.PcanTransport", MockPcan):
            self.connect()
        session = self.window.session
        payload = bytes.fromhex("CF 2A 8C 05 FC 07 FE 07")
        for identifier in (0x523, 0x100, 0x101):
            frames.put(Frame(time(), identifier, False, 8, payload))
        self.wait(lambda: session.samples.time_and_stats()[1]["ch02"][0] == 2044)
        self.assertEqual(session.samples.time_and_stats()[1]["ch04"][0], 1420)
        self.window.submit_raw("raw_send", (91, Frame(0, 0x600, False, 8, payload, "TX")))
        self.wait(lambda: session.errors > 0)
        self.assertEqual(MockPcan.sent, [])

        monitor = self.window.monitor
        self.window.tabs.setCurrentWidget(monitor)

        def enter_standard(dialog):
            self.assertFalse(dialog.identifier.isReadOnly())
            dialog.identifier.setText("234")
            dialog.length.setCurrentIndex(1)
            dialog.byte_fields[0].setText("5A")
            dialog.accept()
            return dialog.result()

        with patch.object(TransmitDialog, "exec", new=enter_standard):
            monitor.new.click()
        self.assertEqual(monitor.tx_table.item(0, 0).text(), "0x234")
        self.assertTrue(monitor.once.isEnabled())
        monitor.once.click()
        self.wait(lambda: len(MockPcan.sent) == 1)
        self.assertEqual(MockPcan.sent[0], Frame(0, 0x234, False, 1, b"\x5a", "TX"))

        def enter_extended(dialog):
            self.assertFalse(dialog.identifier.isReadOnly())
            self.assertTrue(dialog.extended.isEnabled())
            self.assertTrue(dialog.remote.isEnabled())
            dialog.identifier.setText("12345")
            dialog.extended.setChecked(True)
            dialog.remote.setChecked(True)
            dialog.period.setValue(25)
            dialog.accept()
            return dialog.result()

        with patch.object(TransmitDialog, "exec", new=enter_extended):
            monitor.edit.click()
        self.assertEqual(monitor.tx_table.item(0, 0).text(), "0x00012345")
        cycle = monitor.tx_table.cellWidget(0, 4).findChild(FramedCheckBox)
        self.assertTrue(cycle.isEnabled())
        self.assertFalse(cycle.isChecked())
        cycle.click()
        token = monitor.entries[0][0]
        self.wait(lambda: monitor.counts.get(token, 0) >= 2 and cycle.isChecked())
        self.assertEqual(MockPcan.sent[-1], Frame(0, 0x12345, True, 1, b"", "TX", "远程"))
        cycle.click()
        self.wait(lambda: token not in session.transmit_snapshot()[1])
        sent = len(MockPcan.sent)
        QTest.qWait(80)
        self.assertEqual(len(MockPcan.sent), sent)
        self.disconnect()
        self.assertFalse(cycle.isEnabled())

    def test_pcan_wave_id_filter_lists_complete_groups_with_individual_checkboxes(self):
        window = self.window
        window.settings.setValue("pcan/channel_count", 4)
        window.settings.setValue("pcan/last_layout", '{"layout":0,"linked":false,"signals":'
                                 '{"ch04":[1,true],"ch05":[1,false]}}')
        window.mode_box.setCurrentIndex(window.mode_box.findData("pcan"))
        wave = window.wave
        window.tabs.setCurrentWidget(wave)
        self.wait(wave.group_filter.isVisible)
        panel = wave.tree.parentWidget()
        self.assertFalse(panel.findChildren(QSpinBox))
        self.assertEqual([label.text() for label in panel.findChildren(QLabel) if label.buddy() is wave.fps],
                         ["刷新率"])
        self.assertEqual([wave.fps.itemText(index) for index in range(wave.fps.count())], ["30 FPS", "60 FPS"])
        self.assertEqual(wave.group_filter.itemText(0), "全部 CAN ID")

        all_channels = [f"ch{i:02}" for i in range(1, 10)]
        plotted = [key for key in all_channels if key != "ch05"]
        for group, identifier in enumerate((0x100, 0x101, 0x102)):
            wave.group_filter.setCurrentIndex(group + 1)
            self.assertEqual(wave.group_filter.currentData(), (identifier, False))
            self.assertEqual([key for key, item in wave.items.items() if not item.isHidden()],
                             all_channels[group * 3:group * 3 + 3])
            self.assertEqual(wave._visible(), plotted)
        wave.group_filter.setCurrentIndex(0)
        self.assertEqual([key for key, item in wave.items.items() if not item.isHidden()], all_channels)
        wave.items["ch05"].setCheckState(0, Qt.CheckState.Checked)
        self.assertEqual(wave._visible(), all_channels)

    def test_wave_toolbar_bulk_selection_and_application_theme(self):
        wave = self.window.wave
        wave.deselect_all.click()
        self.assertTrue(all(item.checkState(0) == Qt.CheckState.Unchecked for item in wave.items.values()))
        self.assertFalse(wave._visible())
        wave.select_all.click()
        self.assertTrue(all(item.checkState(0) == Qt.CheckState.Checked for item in wave.items.values()))
        self.assertEqual(len(wave._visible()), 8)
        positions = [item.mapTo(wave, item.rect().center()) for item in
                     (wave.select_all, wave.deselect_all, wave.start)]
        self.assertLess(positions[0].x(), positions[1].x())
        self.assertEqual(positions[0].y(), positions[1].y())
        self.assertGreater(positions[0].y(), positions[2].y())
        self.assertIs(wave.select_all.parentWidget(), wave.tree.parentWidget())
        controls = (wave.start, wave.stop, wave.pause, wave.clear)
        self.assertEqual([button.mapTo(wave, button.rect().center()).x() for button in controls],
                         sorted(button.mapTo(wave, button.rect().center()).x() for button in controls))
        self.assertTrue(wave.record.isCheckable())
        self.assertFalse(hasattr(wave, "export"))
        self.assertEqual(wave.fit.text(), "全部数据")
        self.assertLess(wave.mouse_modes.button(3).x(), wave.fit_x.x())
        self.assertLess(wave.fit_x.x(), wave.fit_y.x())
        self.assertLess(wave.fit_y.x(), wave.fit.x())
        self.assertFalse(hasattr(wave, "region_button"))
        self.window.tabs.setCurrentWidget(self.window.parameters)
        theme = self.window.theme_box
        self.assertTrue(theme.isVisible())
        model = self.window.parameters.model
        staged = model.index(0, WRITE_COLUMN)
        self.assertTrue(model.setData(staged, "100"))
        theme.setCurrentIndex(theme.findData("light"))
        self.assertEqual(APPLICATION.palette().color(QPalette.ColorRole.Window).name(), "#edf2f7")
        self.assertEqual(self.window.parameters.table.palette().color(QPalette.ColorRole.Base).name(), "#fcfdfe")
        self.assertEqual(self.window.monitor.table.palette().color(QPalette.ColorRole.Base).name(), "#fcfdfe")
        self.assertEqual(model.data(staged, Qt.ItemDataRole.BackgroundRole).name(), "#fff0d4")
        self.assertEqual(wave.chart.backgroundBrush().color().name(), "#f5f8fc")
        self.assertEqual(wave.analysis.spectrum_chart.backgroundBrush().color().name(), "#f5f8fc")
        self.assertEqual(self.window.settings.value("appearance/theme"), "light")
        restored = MainWindow(self.window.settings)
        self.assertEqual(restored.theme_box.currentData(), "light")
        restored.close()
        theme.setCurrentIndex(theme.findData("black"))
        self.assertEqual(APPLICATION.palette().color(QPalette.ColorRole.Window).name(), "#000000")
        self.assertEqual(wave.chart.backgroundBrush().color().name(), "#000000")

    def test_two_wave_toolbar_rows_stay_in_the_middle_module(self):
        window = self.window
        wave = window.wave
        window.tabs.setCurrentWidget(wave)
        left, center, right = (wave.splitter.widget(i) for i in range(3))
        first = (wave.start, wave.stop, wave.pause, wave.clear, wave.auto, wave.window)
        second = (*wave.mouse_modes.buttons(), wave.fit_x, wave.fit_y, wave.fit, wave.cursor_button)
        buttons = first[:4] + second
        for theme in ("dark", "light"):
            window.theme_box.setCurrentIndex(window.theme_box.findData(theme))
            for width in (1330, window.minimumWidth()):
                window.resize(width, 810)
                APPLICATION.processEvents()
                self.assertEqual(left.y(), center.y())
                self.assertEqual(right.y(), center.y())
                self.assertIs(wave.tools_scroll.parentWidget(), center)
                self.assertTrue(center.rect().contains(wave.tools_scroll.geometry()))
                self.assertLess(wave.tools_scroll.geometry().bottom(), wave.plot_splitter.y())
                self.assertEqual(len({button.height() for button in buttons}), 1)
                for row in (first, second):
                    positions = [item.mapTo(wave.view_tools, item.rect().center()) for item in row]
                    self.assertEqual([point.x() for point in positions], sorted(point.x() for point in positions))
                    self.assertLessEqual(max(point.y() for point in positions) - min(point.y() for point in positions), 1)
                self.assertLess(wave.start.mapTo(wave.view_tools, wave.start.rect().center()).y(),
                                wave.fit.mapTo(wave.view_tools, wave.fit.rect().center()).y())
                if width == 1330:
                    self.assertEqual(wave.tools_scroll.horizontalScrollBar().maximum(), 0)

    def test_fit_x_keeps_y_and_fits_visible_buffered_times(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals)
        wave.apply(self.window.signals, store)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        samples = [(key, wave.origin + time, 100, 100.0)
                   for key, time in (("ch01", 1), ("ch01", 4), ("ch02", 6), ("ch05", 2), ("ch05", 5))]
        store.append(samples)
        wave.items["ch02"].setCheckState(0, Qt.CheckState.Unchecked)
        wave.pause.click()
        for group, plot in wave.plots.items():
            plot.setRange(xRange=(2, 3), yRange=(-10 * group, 10 * group), padding=0)
        y_ranges = {group: plot.viewRange()[1] for group, plot in wave.plots.items()}
        store.append([("ch01", wave.origin + 8, 220, 220.0)])
        wave.mouse_modes.button(3).click()
        wave.fit_x.click()
        self.assertEqual(wave.mouse_modes.checkedId(), -1)
        self.assertEqual({group: plot.viewRange()[1] for group, plot in wave.plots.items()}, y_ranges)
        self.assertEqual(wave.plots[1].viewRange()[0], [1.0, 4.0])
        self.assertEqual(wave.plots[2].viewRange()[0], [2.0, 5.0])
        self.assertFalse(any(wave.following.values()))
        self.assertFalse(wave.auto.isChecked())

    def test_fit_y_keeps_x_and_uses_only_the_visible_curves_in_time_range(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals)
        wave.apply(self.window.signals, store)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        for index, value in enumerate((-1000, 10, 20, 30, 1000)):
            store.append([
                ("ch01", wave.origin + index, value, float(value)),
                ("ch02", wave.origin + index, -5000, -5000.0),
                ("ch05", wave.origin + index, 100, 100.0),
            ])
        wave.items["ch02"].setCheckState(0, Qt.CheckState.Unchecked)
        wave.auto.setChecked(False)
        for plot in wave.plots.values():
            plot.setXRange(1.2, 2.5, padding=0)
        x_ranges = {group: plot.viewRange()[0] for group, plot in wave.plots.items()}
        follow = wave.following.copy()
        wave.mouse_modes.button(2).click()
        wave.fit_y.click()
        self.assertEqual(wave.mouse_modes.checkedId(), -1)
        self.assertEqual({group: plot.viewRange()[0] for group, plot in wave.plots.items()}, x_ranges)
        self.assertEqual(wave.following, follow)
        low, high = wave.plots[1].viewRange()[1]
        self.assertAlmostEqual(low, 12, places=4)
        self.assertAlmostEqual(high, 25, places=4)
        low, high = wave.plots[2].viewRange()[1]
        self.assertLess(low, 100)
        self.assertGreater(high, 100)

    def test_double_click_wave_measurement_and_toggle(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals)
        wave.apply(self.window.signals, store)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        wave.window.setCurrentIndex(0)
        t = np.arange(101) / 100
        values = 80 - 100 * t
        store.append([("ch01", wave.origin + at, int(value), value) for at, value in zip(t, values)])
        self.wait(lambda: wave.curves["ch01"].xData is not None)
        plot = wave.plots[1]
        plot.setYRange(-40, 110, padding=0)
        measurement = wave.measurements[1]

        def double_click(at, value):
            screen = wave.chart.mapFromScene(plot.vb.mapViewToScene(QPointF(at, value)))
            QTest.mouseDClick(wave.chart.viewport(), Qt.MouseButton.LeftButton, pos=screen)
            QTest.mouseRelease(wave.chart.viewport(), Qt.MouseButton.LeftButton, pos=screen)

        double_click(0.25, 55)
        self.assertEqual(len(measurement.points), 1)
        self.assertTrue(measurement.dots.isVisible())
        self.assertFalse(wave.following[1])
        self.assertTrue(wave.following[2])
        double_click(0.75, 5)
        self.assertEqual(len(measurement.points), 2)
        self.assertIn("Δt +0.5 s", measurement.label.toPlainText())
        self.assertIn("ΔY -50", measurement.label.toPlainText())
        self.assertTrue(measurement.rule.isVisible())
        wave.deselect_all.click()
        self.assertFalse(measurement.dots.isVisible())
        wave.select_all.click()
        self.assertTrue(measurement.dots.isVisible())
        double_click(0.75, 5)
        self.assertEqual(len(measurement.points), 1)
        double_click(0.25, 55)
        self.assertFalse(measurement.points)
        self.assertFalse(measurement.dots.isVisible())
        double_click(0.5, 90)
        self.assertFalse(measurement.points)
        double_click(0.25, 55)
        wave.clear.click()
        self.assertFalse(measurement.points)

    def test_analysis_selection_toggle_fft_and_pause(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals)
        wave.apply(self.window.signals, store)
        t = np.arange(4000) / 1000
        phase = 2 * np.pi * 40 * t
        values = 100 + 300 * np.sin(phase) + 30 * np.sin(2 * phase)
        start = wave.origin
        store.append([("ch01", start + at, int(value), value) for at, value in zip(t, values)])
        store.append([("ch02", start + at, 500, 500) for at in t])
        wave.items["ch01"].setCheckState(0, Qt.CheckState.Unchecked)
        with patch("motorcan.analysis.np.fft.rfft") as fft:
            wave.tree.setCurrentItem(wave.items["ch01"])
            wave._refresh_analysis()
        fft.assert_not_called()
        panel = wave.analysis
        self.assertEqual(panel.channel.currentData(), "ch01")
        self.assertFalse(panel.results.isVisible())
        self.assertAlmostEqual(panel.result.frequency, 40, delta=0.01)
        self.assertAlmostEqual(panel.result.mean, 100)
        panel.fft.click()
        self.assertTrue(panel.results.isVisible())
        self.assertIsNone(panel.spectrum)
        panel.calculate.click()
        self.assertIn("请输入起始和结束时间", panel.spectrum_info.text())
        start_x = start - wave.origin
        panel.fft_start.setText(str(start_x - 0.001))
        panel.fft_stop.setText(str(start_x + 5.001))
        panel.calculate.click()
        self.wait(lambda: panel.spectrum is not None)
        self.assertGreater(len(panel.spectrum_line.xData), 100)
        self.assertGreaterEqual(panel.harmonic_table.rowCount(), 2)
        self.assertAlmostEqual(panel.spectrum.thd, 10, delta=0.2)
        panel.points.setCurrentIndex(panel.points.findData(512))
        panel.window.setCurrentIndex(panel.window.findData("blackman"))
        self.assertIsNone(panel.spectrum)
        panel.calculate.click()
        self.wait(lambda: panel.spectrum is not None)
        self.assertEqual(panel.spectrum.points, 512)
        wave.pause.click()
        store.append([("ch01", start + 5, 900, 900)])
        wave._refresh_analysis()
        self.assertEqual(panel.result.samples, len(t))
        panel.calculate.click()
        self.wait(lambda: panel.spectrum is not None)
        self.assertEqual(panel.spectrum.end_offset, 0)
        wave.pause.click()
        self.assertEqual(panel.result.samples, len(t) + 1)
        panel.calculate.click()
        self.wait(lambda: panel.spectrum is not None)
        self.assertGreater(panel.spectrum.end_offset, 0)
        self.assertIn("实际用点", panel.spectrum_info.text())
        panel.select("ch02")
        self.assertIs(wave.tree.currentItem(), wave.items["ch02"])
        self.assertEqual(panel.result.rms, 500)
        panel.fft.click()
        self.assertFalse(panel.results.isVisible())
        self.assertIsNone(panel.spectrum)
        self.assertEqual(panel.result.rms, 500)
        wave.clear.click()
        self.assertIsNone(panel.result.rms)

    def test_fft_uses_entered_bounds_independent_of_view(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals)
        wave.apply(self.window.signals, store)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        t = np.arange(4000) / 1000
        values = 300 * np.sin(2 * np.pi * np.where(t < 2, 20, 50) * t)
        store.append([("ch05", wave.origin + at, int(value), value) for at, value in zip(t, values)])
        wave.refresh()
        panel = wave.analysis
        panel.select("ch05")
        with patch("motorcan.analysis.np.fft.rfft") as fft:
            panel.fft.click()
            wave.refresh()
        fft.assert_not_called()
        self.assertEqual(wave.following, {1: True, 2: True})
        wave.auto.setChecked(False)
        wave.plots[2].setXRange(2.1, 3.9, padding=0)
        wave.plots[2].setYRange(-5, 5, padding=0)
        panel.fft_start.setText("0.1")
        panel.fft_stop.setText("1.9")
        panel.calculate.click()
        self.wait(lambda: panel.spectrum is not None)
        first = panel.spectrum
        self.assertEqual(first.samples, 1801)
        self.assertAlmostEqual(first.harmonics[0].frequency, 20, delta=0.02)
        self.assertIn("输入区间 0.100000～1.900000", panel.spectrum_info.text())
        wave.plots[2].setXRange(0.1, 0.5, padding=0)
        wave.refresh()
        self.assertIs(panel.spectrum, first)
        panel.fft_start.setText("2.1")
        panel.fft_stop.setText("3.9")
        wave.plot_choices["ch05"].setCurrentIndex(0)
        panel.calculate.click()
        self.wait(lambda: panel.spectrum is not None)
        self.assertAlmostEqual(panel.spectrum.harmonics[0].frequency, 50, delta=0.02)
        self.assertEqual(panel.spectrum.samples, 1801)
        panel.fft_start.setText("3.5")
        panel.fft_stop.setText("3.4")
        panel.calculate.click()
        self.assertIn("起始小于结束", panel.spectrum_info.text())
        panel.fft_start.setText("2.0015")
        panel.fft_stop.setText("2.0075")
        panel.calculate.click()
        self.wait(lambda: "至少 32" in panel.spectrum_info.text())
        self.assertIsNone(panel.spectrum)
        self.assertIn("至少 32", panel.spectrum_info.text())

    def test_damaged_workspace_loads_last_valid_layout(self):
        self.window.settings.setValue("sim/last_layout", '{"layout":0,"linked":true,"signals":null}')
        self.window.settings.setValue("sim/last_layout_backup", '{"layout":1,"linked":true,"signals":{"ch01":[2,false]}}')
        self.window.settings.sync()
        restored = MainWindow(QSettings(str(self.directory / "profiles.ini"), QSettings.Format.IniFormat))
        try:
            self.assertTrue(restored.wave.workspace_error)
            self.assertEqual(restored.wave.layout_choice.currentIndex(), 1)
            self.assertTrue(restored.wave.link_x.isChecked())
            self.assertFalse(restored.wave.curves["ch01"].isVisible())
            self.assertTrue((self.directory / "sim-workspace-damaged.json").exists())
        finally:
            restored.close()

    def test_parameter_excel_round_trip_and_additions_in_both_editors(self):
        self.connect()
        ui = self.window.parameters
        self.window.tabs.setCurrentWidget(ui)
        ui.read_button.click()
        self.wait(lambda: not ui.model.busy)
        workbook_path = self.directory / "参数.xlsx"
        staged = ui.model.index(0, WRITE_COLUMN)
        ui.model.setData(staged, "500")
        with patch("motorcan.parameter_page.QFileDialog.getSaveFileName", return_value=(str(workbook_path), "")):
            ui.export_excel()
        workbook = load_workbook(workbook_path)
        sheet = workbook[SHEET]
        self.assertEqual(tuple(cell.value for cell in sheet[1]), HEADERS)
        self.assertNotIn("设定值", HEADERS)
        storage = HEADERS.index("存储") + 1
        self.assertEqual([sheet.cell(i, storage).value for i in (2, 3, 4)], ["是", "是", "否"])
        sheet.cell(2, storage, "否")
        self.assertEqual((sheet["A2"].value, sheet["D2"].value), (32, 0))
        sheet["B2"] = "Excel 参数名称"
        sheet["H2"] = "Excel 参数说明"
        sheet["I2"] = "A"
        sheet.delete_rows(3)
        sheet.append([61, "从 Excel 新增", "自定义", 812, 0, 1000, 100])
        workbook.save(workbook_path)
        workbook.close()
        ui.model.setData(staged, "7")
        tx = self.window.session.tx
        with patch("motorcan.parameter_page.QFileDialog.getOpenFileName", return_value=(str(workbook_path), "")):
            ui.import_excel()
        self.assertEqual(self.window.session.tx, tx)
        self.assertEqual([row.parameter.index for row in ui.model.rows], [32, 48, 61])
        first = ui.model.rows[0]
        self.assertEqual((first.parameter.name, first.parameter.description, first.parameter.unit),
                         ("Excel 参数名称", "Excel 参数说明", "A"))
        self.assertFalse(first.parameter.stored)
        self.assertEqual(ui.model.rows[0].value, 0)
        self.assertIsNone(ui.model.rows[0].device)
        self.assertEqual(ui.model.rows[-1].parameter.index, 61)
        self.assertEqual(ui.model.rows[-1].value, 812)

        def fill_dialog():
            dialog = QApplication.activeModalWidget()
            dialog.fields["index"].setValue(62)
            dialog.fields["name"].setText("从上位机新增")
            dialog.fields["default"].setValue(100)
            dialog.validate()

        QTimer.singleShot(0, fill_dialog)
        ui.add_parameter()
        self.assertEqual(ui.model.rows[-1].parameter.index, 62)
        self.assertEqual(self.window.session.tx, tx)
        ui.download_button.click()
        self.wait(lambda: not ui.model.busy)
        self.assertEqual(ui.model.rows[-2].device, 812)
        self.assertEqual(ui.model.rows[-1].device, 100)
        self.assertIn("读回一致", ui.status.text())
        ui.model.setData(ui.model.index(0, WRITE_COLUMN), "501")
        self.window.close()
        self.wait(lambda: not self.window.isVisible())
        restored = MainWindow(self.window.settings)
        rows = restored.parameters.model.rows
        self.assertEqual([row.parameter.index for row in rows], [32, 48, 61, 62])
        self.assertEqual([row.value for row in rows], [501, 500, 812, 100])
        self.assertTrue(rows[0].edited)
        self.assertIsNone(rows[0].device)
        restored.close()

    def test_parameter_table_restored_without_excel_and_configuration_tab_hidden(self):
        ui = self.window.parameters
        ui.model.setData(ui.model.index(0, WRITE_COLUMN), "-123")
        self.window.tabs.setCurrentWidget(ui)
        self.window.close()
        restored = MainWindow(self.window.settings)
        self.assertEqual(restored.tabs.count(), 4)
        self.assertEqual(restored.tabs.count(), 4)
        self.assertIs(restored.tabs.currentWidget(), restored.parameters)
        self.assertEqual(restored.parameters.model.rows[0].value, -123)
        self.assertTrue(restored.parameters.model.rows[0].edited)
        path = self.directory / "空清单.xlsx"
        workbook = Workbook()
        workbook.active.append(["索引", "设定值"])
        workbook.save(path)
        workbook.close()
        with patch("motorcan.parameter_page.QFileDialog.getOpenFileName", return_value=(str(path), "")):
            restored.parameters.import_excel()
        self.assertEqual(restored.parameters.model.rows, [])
        restored.close()
        empty = MainWindow(self.window.settings)
        self.assertEqual(empty.parameters.model.rows, [])
        empty.close()

    def test_pcan_excel_replaces_builtin_definitions_and_preserves_empty_values(self):
        self.window.mode_box.setCurrentIndex(self.window.mode_box.findData("pcan"))
        ui = self.window.parameters
        ui.connection(True)
        previous = {row.parameter.index: row for row in ui.model.rows}
        previous[0].device = 12345
        previous[1].device = 10
        path = self.directory / "新版.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(HEADERS)
        sheet.append([50, "新参数", "新分组", "  ", 5, 80])
        sheet.append([1, "g_BSP_PWM_Freq_kHz", "新分组", 100, 0, 200, 10, "新版 PWM", "kHz", "否"])
        sheet.append([0, previous[0].parameter.name, "启动参数", None, 0, 32767, 12345])
        workbook.save(path)
        workbook.close()

        with patch("motorcan.parameter_page.QFileDialog.getOpenFileName", return_value=(str(path), "")), \
             patch("motorcan.parameter_page.QMessageBox.warning") as warning:
            ui.import_excel()
        warning.assert_not_called()
        self.assertTrue(ui.model.connected)
        self.assertEqual([ui.proxy.data(ui.proxy.index(i, 0)) for i in range(3)], ["50", "1", "0"])
        renamed = ui.model.rows[1]
        self.assertEqual(renamed.parameter.name, "g_BSP_PWM_Freq_kHz")
        self.assertEqual((renamed.parameter.maximum, renamed.parameter.unit, renamed.parameter.stored), (200, "kHz", False))
        self.assertEqual([row.value for row in ui.model.rows], [None, 100, None])
        self.assertTrue(all(row.device is None for row in ui.model.rows))
        for position in (0, 2):
            for column in (READ_COLUMN, WRITE_COLUMN):
                self.assertEqual(ui.model.data(ui.model.index(position, column)), "")

        with patch.object(ui, "_submit") as submit:
            ui.write_one(0)
            submit.assert_not_called()
            for action in (ui.write_all, ui.write_modified):
                action()
                self.assertEqual([(job.index, job.value) for job in submit.call_args.args[0]], [(1, 100)])
            ui.read_all()
            self.assertEqual([job.index for job in submit.call_args.args[0]], [50, 1, 0])

        path.unlink()
        self.window.close()
        restored = MainWindow(self.window.settings)
        try:
            rows = restored.parameters.model.rows
            self.assertEqual([row.parameter.index for row in rows], [50, 1, 0])
            self.assertEqual([row.value for row in rows], [None, 100, None])
        finally:
            restored.close()

    def test_parameter_excel_validation_is_atomic(self):
        ui = self.window.parameters
        path = self.directory / "错误.xlsx"
        with patch("motorcan.parameter_page.QFileDialog.getSaveFileName", return_value=(str(path), "")):
            ui.export_excel()
        workbook = load_workbook(path)
        sheet = workbook[SHEET]
        self.assertIsNone(sheet["D2"].value)
        sheet["J1"] = "设定值"
        sheet["J4"] = 500
        sheet["D2"] = 20
        sheet["D3"] = "=1+2"
        workbook.save(path)
        workbook.close()
        with patch("motorcan.parameter_page.QFileDialog.getOpenFileName", return_value=(str(path), "")), \
             patch("motorcan.parameter_page.QMessageBox.warning") as warning:
            ui.import_excel()
        self.assertIn("第 3 行", warning.call_args.args[2])
        self.assertEqual(ui.model.rows[0].value, 0)
        workbook = load_workbook(path)
        workbook[SHEET]["D3"] = 22
        workbook[SHEET]["A4"] = workbook[SHEET]["A2"].value
        workbook.save(path)
        workbook.close()
        with patch("motorcan.parameter_page.QFileDialog.getOpenFileName", return_value=(str(path), "")), \
             patch("motorcan.parameter_page.QMessageBox.warning") as warning:
            ui.import_excel()
        self.assertIn("第 4 行", warning.call_args.args[2])
        self.assertIn("重复", warning.call_args.args[2])
        self.assertEqual(ui.model.rows[0].value, 0)
        workbook = load_workbook(path)
        workbook[SHEET]["A4"] = ui.model.rows[2].parameter.index
        workbook[SHEET]["D4"] = 510
        workbook.save(path)
        workbook.close()
        with patch("motorcan.parameter_page.QFileDialog.getOpenFileName", return_value=(str(path), "")):
            ui.import_excel()
        self.assertEqual([row.value for row in ui.model.rows], [20, 22, 510])

    def test_configured_wave_counts(self):
        for count in (4, 8, 16, 32):
            self.window.settings.setValue("sim/channel_count", count)
            self.window.load_profile()
            self.connect()
            page = self.window.wave
            self.assertEqual(page.tree.topLevelItemCount(), count)
            self.assertEqual(len(page.curves), count)
            self.wait(lambda: all(c.xData is not None and len(c.xData) >= 2 for c in page.curves.values()))
            self.disconnect()

    def test_hide_pause_collect_and_resume(self):
        self.connect()
        wave = self.window.wave
        self.wait(lambda: len(wave.cursor_cache) == 8)
        key = self.window.signals[0].id
        other = self.window.signals[1].id
        wave.items[key].setCheckState(0, Qt.CheckState.Unchecked)
        self.assertFalse(wave.curves[key].isVisible())
        self.assertTrue(wave.curves[other].isVisible())
        QTest.mouseClick(wave.pause, Qt.MouseButton.LeftButton)
        self.assertEqual(wave.pause.text(), "恢复显示")
        before = float(wave.curves[other].xData[-1])
        first = self.window.session.rx
        self.wait(lambda: self.window.session.rx >= first + 40)
        self.assertEqual(float(wave.curves[other].xData[-1]), before)
        wave.items[key].setCheckState(0, Qt.CheckState.Checked)
        self.assertTrue(wave.curves[key].isVisible())
        QTest.mouseClick(wave.pause, Qt.MouseButton.LeftButton)
        self.assertEqual(wave.pause.text(), "暂停显示")
        self.wait(lambda: wave.curves[other].xData[-1] > before)
        self.disconnect()
        wave.clear.click()
        self.assertTrue(all(len(data) == 0 for data in self.window.session.samples.snapshot().values()))

    def test_start_resumes_live_view_without_duplicate_capture_or_losing_buffer(self):
        self.connect()
        window, wave = self.window, self.window.wave
        session = window.session
        store = wave.store
        key = window.signals[0].id
        self.wait(lambda: len(store.snapshot(keys=[key])[key]) >= 2)
        first_sample = store.snapshot(keys=[key])[key][0]["time"]
        wave.window.setCurrentIndex(1)
        wave.pause.click()
        wave.mouse_modes.button(2).click()
        wave.auto.setChecked(False)
        self.assertTrue(wave.start.isEnabled())
        with patch.object(session, "enqueue", wraps=session.enqueue) as enqueue:
            wave.start.click()
            wave.start.click()
            enqueue.assert_not_called()
            self.assertTrue(wave.started and wave.auto.isChecked())
            self.assertEqual(wave.pause.text(), "暂停显示")
            self.assertEqual(wave.mouse_modes.checkedId(), -1)
            self.assertAlmostEqual(np.ptp(wave.plots[1].viewRange()[0]), 5)
            wave.stop.click()
            self.wait(lambda: not wave.capturing)
            wave.pause.click()
            wave.start.click()
            wave.start.click()
            self.wait(lambda: wave.capturing)
            self.assertEqual([call.args for call in enqueue.call_args_list], [("capture", False), ("capture", True)])
        self.assertIs(window.session, session)
        self.assertIs(wave.store, store)
        self.assertEqual(store.snapshot(keys=[key])[key][0]["time"], first_sample)

    def test_eeprom_ui_boundary_order_and_faults(self):
        self.connect()
        ui = self.window.parameters
        self.window.tabs.setCurrentWidget(ui)
        rows = ui.model.rows
        self.assertEqual([row.parameter.index for row in rows], [32, 16, 48])
        self.assertEqual([ui.proxy.data(ui.proxy.index(i, 0)) for i in range(3)], ["32", "16", "48"])
        self.assertEqual(ui.model.HEADERS[WRITE_COLUMN:], ("待写入值", "读取值", "单位", "状态", "存储", "参数说明"))
        self.assertEqual([ui.model.data(ui.model.index(i, 7)) for i in range(3)], ["是", "是", "否"])
        add = ui.file_buttons[0]
        self.assertEqual(ui.read_button.geometry().top(), add.geometry().top())
        self.assertLess(ui.read_button.geometry().right(), ui.download_button.geometry().left())
        self.assertLess(add.geometry().left() - ui.download_button.geometry().right(), 12)
        self.assertIn("控制器协议", ui.model.headerData(0, Qt.Orientation.Horizontal, Qt.ItemDataRole.ToolTipRole))
        ui.read_button.click()
        self.wait(lambda: not ui.model.busy)
        self.assertEqual([row.device for row in rows], [0, 32767, 500])

        def commands():
            frames = self.window.session.recent_frames()
            return [(f.data[0], int.from_bytes(f.data[2:4], "little")) for f in frames if f.direction == "TX"]

        self.assertEqual(commands(), [(1, 32), (1, 16), (1, 48)])
        ui.format.setCurrentIndex(1)
        self.assertEqual(ui.model.data(ui.model.index(1, READ_COLUMN)), "0x7FFF")
        source = ui.model.index(0, WRITE_COLUMN)
        self.assertFalse(ui.model.setData(source, "-32769"))
        self.assertFalse(ui.model.setData(source, "32768"))

        def edit():
            index = ui.proxy.mapFromSource(source)
            ui.table.setCurrentIndex(index)
            ui.table.edit(index)
            self.wait(lambda: isinstance(QApplication.focusWidget(), QLineEdit)
                      and QApplication.focusWidget() is not ui.search)
            return QApplication.focusWidget()

        editor = edit()
        editor.setText("0x8000")
        QTest.mouseClick(ui.search, Qt.MouseButton.LeftButton)
        self.wait(lambda: rows[0].value == -32768)
        self.assertEqual(commands(), [(1, 32), (1, 16), (1, 48)])
        self.assertEqual(rows[0].device, 0)
        editor = edit()
        QTest.keyClick(editor, Qt.Key.Key_Return)
        self.wait(lambda: rows[0].device == -32768 and not ui.model.busy)
        self.assertEqual(commands()[-1:], [(2, 32)])
        self.assertIn("读回一致", ui.status.text())
        self.assertTrue(ui.model.setData(ui.model.index(1, WRITE_COLUMN), "0"))
        ui.search.setText("范围测试")
        self.assertEqual(ui.proxy.rowCount(), 1)
        ui.search.clear()
        ui.group.setCurrentIndex(ui.group.findData("边界测试"))
        self.assertEqual(ui.proxy.rowCount(), 2)
        ui.download_button.click()
        self.wait(lambda: not ui.model.busy)
        self.assertEqual(ui.progress.value(), 3)
        self.assertEqual(rows[1].device, 0)
        self.assertEqual(commands()[-3:], [(2, 32), (2, 16), (2, 48)])
        self.window.inject("timeout")
        ui.read_all()
        self.wait(lambda: not ui.model.busy)
        self.assertIn("超时", rows[0].error)
        self.assertIn("索引 32", ui.status.text())
        self.window.inject("error")
        ui.write_one(16)
        self.wait(lambda: not ui.model.busy)
        self.assertIn("设备状态 5", rows[1].error)
        self.assertEqual(rows[1].device, 0)
        self.assertIn("索引 16", ui.status.text())

    def test_eeprom_range_error_is_visible_until_a_valid_write_is_confirmed(self):
        self.connect()
        ui = self.window.parameters
        self.window.tabs.setCurrentWidget(ui)
        ui.read_all()
        self.wait(lambda: not ui.model.busy)
        self.assertTrue(ui.table.verticalHeader().isHidden())

        key = 48
        row_number = ui.model.indices[key]
        row = ui.model.rows[row_number]
        status = ui.model.index(row_number, STATUS_COLUMN)
        target = ui.proxy.mapFromSource(ui.model.index(row_number, WRITE_COLUMN))
        self.assertEqual(ui.model.data(status), "一致")
        ui.table.setCurrentIndex(target)
        ui.table.edit(target)
        self.wait(lambda: isinstance(QApplication.focusWidget(), QLineEdit)
                  and QApplication.focusWidget() is not ui.search)
        editor = QApplication.focusWidget()
        tx = self.window.session.tx
        editor.setText("1001")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        self.assertEqual(ui.model.data(status), "超范围")
        self.assertEqual(editor.text(), "1001")
        self.assertEqual((row.value, row.device, self.window.session.tx), (500, 500, tx))
        self.assertFalse(ui.single.isEnabled())
        with patch.object(ui, "_submit") as submit:
            ui.write_all()
            self.assertNotIn(key, [job.index for job in submit.call_args.args[0]])
        ui.write_one(key)
        self.assertEqual(self.window.session.tx, tx)

        editor.setText("500")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        self.wait(lambda: self.window.session.tx == tx + 1 and not ui.model.busy)
        self.assertEqual(ui.model.data(status), "一致")
        self.assertEqual(row.device, 500)

        transport = self.window.session.transport
        transport.parameters[key] = replace(transport.parameters[key], maximum=600)
        source = ui.model.index(row_number, WRITE_COLUMN)
        self.assertTrue(ui.model.setData(source, "750"))
        ui.write_one(key)
        self.wait(lambda: not ui.model.busy)
        self.assertEqual(ui.model.data(status), "超范围")
        self.assertIn("设备状态 3", row.error)
        self.assertTrue(ui.model.setData(source, "550"))
        ui.write_one(key)
        self.wait(lambda: not ui.model.busy)
        self.assertEqual(ui.model.data(status), "一致")
        self.assertEqual(row.device, 550)

    def test_read_all_continues_after_eeprom_mismatch(self):
        self.connect()
        ui = self.window.parameters
        transport = self.window.session.transport
        original_send = transport.send

        def send_with_mismatch(frame):
            original_send(frame)
            if frame.data[:4] == bytes.fromhex("01002000"):
                due, _ = transport.replies.pop()
                transport.replies.append((due, bytes.fromhex("010620009CFF0800")))

        with patch.object(transport, "send", side_effect=send_with_mismatch):
            ui.read_all()
            self.wait(lambda: not ui.model.busy)
        rows = ui.model.rows
        self.assertEqual([row.device for row in rows], [8, 32767, 500])
        self.assertEqual(rows[0].value, 0)
        self.assertIn("设备状态 6", rows[0].error)
        self.assertIn("EEPROM -100 / RAM 8", rows[0].error)
        self.assertEqual(ui.progress.value(), 3)
        self.assertIn("完成 3/3", ui.status.text())

    def test_can_monitor_rows_stay_sorted_and_counts_update(self):
        self.connect()
        ui = self.window.parameters
        ui.read_all()
        self.wait(lambda: not ui.model.busy)
        monitor = self.window.monitor
        self.window.tabs.setCurrentWidget(monitor)
        self.wait(lambda: monitor.model.rowCount() == 6 and monitor.history_model.rowCount() == 1)
        model = monitor.model
        ids = [model.data(model.index(row, 0)) for row in range(model.rowCount())]
        self.assertEqual(ids, ["0x100", "0x101", "0x102", "0x103", "0x104", "0x580"])
        self.assertEqual(model.data(model.index(2, 1)), "RX")
        history = monitor.history_model
        self.assertEqual(history.data(history.index(0, 0)), "0x600")
        self.assertEqual(history.data(history.index(0, 1)), "TX")
        self.assertEqual(history.data(history.index(0, 6)), "3")
        self.assertIn("时间戳", model.headers)
        self.assertIn("频率 (Hz)", model.headers)
        for column in (0, 2, 4):
            self.assertEqual(model.data(model.index(0, column), Qt.ItemDataRole.TextAlignmentRole),
                             Qt.AlignmentFlag.AlignCenter)
        monitor.table.selectRow(0)
        before = model.rows[0].count
        self.wait(lambda: model.rows[0].count > before)
        self.assertEqual(model.rowCount(), 6)
        self.assertTrue(monitor.table.selectionModel().isRowSelected(0, model.index(-1, -1)))
        self.assertGreater(model.rows[0].period_ms, 0)

    def test_monitor_resize_gives_extra_transmit_width_to_comment(self):
        monitor = self.window.monitor
        self.window.tabs.setCurrentWidget(monitor)
        payload = bytes.fromhex("FF FF FF FF FF FF FF FF")
        monitor.add_message(TransmitMessage(Frame(0, 0x1FFFFFFF, True, 8, payload, "TX"), 5, "周期测试"))
        self.window.resize(940, 620)
        APPLICATION.processEvents()
        table = monitor.tx_table
        data_width = table.columnWidth(3)
        comment_width = table.columnWidth(6)
        receive_and_send_heights = monitor.split.sizes()
        self.assertGreaterEqual(data_width, table.fontMetrics().horizontalAdvance("FF FF FF FF FF FF FF FF"))
        self.assertLess(data_width, table.fontMetrics().horizontalAdvance(table.item(0, 3).text()) + 65)
        for column in (0, 1, 3):
            self.assertEqual(table.item(0, column).textAlignment(), Qt.AlignmentFlag.AlignCenter)
        self.assertTrue(table.item(0, 6).textAlignment() & Qt.AlignmentFlag.AlignLeft)
        self.window.resize(1300, 820)
        APPLICATION.processEvents()
        self.assertEqual(table.columnWidth(3), data_width)
        self.assertGreater(table.columnWidth(6), comment_width + 100)
        self.assertEqual(sum(table.columnWidth(column) for column in range(table.columnCount())),
                         table.viewport().width())
        self.assertTrue(all(after > before for after, before in zip(monitor.split.sizes(), receive_and_send_heights)))

    def test_monitor_headers_both_widen_to_the_left_when_dragged_left(self):
        monitor = self.window.monitor
        self.window.tabs.setCurrentWidget(monitor)
        APPLICATION.processEvents()
        for table in (monitor.table, monitor.tx_table):
            header = table.horizontalHeader()
            table.setColumnWidth(2, max(table.columnWidth(2), header.minimumSectionSize() + 12))
            left, right = table.columnWidth(2), table.columnWidth(3)
            x = header.sectionViewportPosition(3)
            start = QPointF(x, header.height() / 2).toPoint()
            end = QPointF(x - 12, header.height() / 2).toPoint()
            QTest.mousePress(header.viewport(), Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(header.viewport(), end)
            QTest.mouseRelease(header.viewport(), Qt.MouseButton.LeftButton, pos=end)
            self.assertEqual(table.columnWidth(2), left - 12)
            self.assertEqual(table.columnWidth(3), right + 12)
            self.assertEqual(header.sectionViewportPosition(3), x - 12)

    def test_monitor_send_once_and_periodic_stop(self):
        monitor = self.window.monitor
        self.window.tabs.setCurrentWidget(monitor)
        dialog = TransmitDialog(None, monitor)
        dialog.identifier.setText("1234")
        dialog.accept()
        self.assertTrue(dialog.error.text())
        dialog.identifier.setText("7E0")
        with patch("motorcan.monitor.QInputDialog.getText", return_value=("001122334455667788", True)):
            dialog._paste_data()
        self.assertIn("最多 8", dialog.error.text())
        with patch("motorcan.monitor.QInputDialog.getText", return_value=("01 7F FE", True)):
            dialog._paste_data()
        self.assertEqual(dialog.length.currentIndex(), 3)
        self.assertFalse(dialog.byte_fields[3].isEnabled())
        dialog.byte_fields[1].setText("GG")
        dialog.accept()
        self.assertIn("字节 1", dialog.error.text())
        dialog.byte_fields[1].setText("7F")
        dialog.period.setValue(25)
        dialog.accept()
        self.assertEqual(dialog.message.frame, Frame(0, 0x7E0, False, 3, b"\x01\x7f\xfe", "TX"))
        monitor.add_message(TransmitMessage(dialog.message.frame, 0, ""))
        monitor.add_message(dialog.message)
        monitor.tx_table.selectRow(0)
        self.assertFalse(monitor.once.isEnabled())
        self.connect()
        token = monitor.entries[0][0]
        monitor.once.click()
        self.wait(lambda: monitor.counts.get(token) == 1)
        self.wait(lambda: monitor.history_model.rowCount() == 1)
        self.assertTrue(all(row.frame.direction == "RX" for row in monitor.model.rows))
        monitor.tx_table.selectRow(1)
        token = monitor.entries[1][0]
        cycle = monitor.tx_table.cellWidget(1, 4).findChild(FramedCheckBox)
        self.assertFalse(cycle.isChecked())
        self.assertFalse(monitor.once.isEnabled())
        self.assertNotIn(token, self.window.session.transmit_snapshot()[0])
        cycle.click()
        self.wait(lambda: monitor.counts.get(token, 0) >= 3 and token in monitor.active)
        cycle.click()
        self.wait(lambda: token not in self.window.session.transmit_snapshot()[1])
        total = self.window.session.transmit_snapshot()[0][token]
        QTest.qWait(100)
        self.assertEqual(self.window.session.transmit_snapshot()[0][token], total)
        self.disconnect()
        self.assertFalse(monitor.once.isEnabled())
        self.connect()
        self.assertFalse(monitor.active)

    def test_transmit_dialog_preserves_rtr_length_and_period(self):
        dialog = TransmitDialog(None, self.window.monitor)
        self.assertEqual(dialog.length.currentIndex(), 8)
        self.assertEqual([field.text() for field in dialog.byte_fields], ["00"] * 8)
        dialog.identifier.setText("100h")
        dialog.length.setCurrentIndex(6)
        dialog.remote.setChecked(True)
        self.assertFalse(any(field.isEnabled() for field in dialog.byte_fields))
        dialog.period.setValue(20)
        dialog.comment.setText("请求测试")
        dialog.accept()
        self.assertEqual(dialog.message, TransmitMessage(Frame(0, 0x100, False, 6, b"", "TX", "远程"),
                                                         20, "请求测试"))
        editing = TransmitDialog(dialog.message, self.window.monitor)
        self.assertEqual(editing.length.currentIndex(), 6)
        self.assertTrue(editing.remote.isChecked())
        self.assertEqual(editing.period.value(), 20)

    def test_offline_trace_errors_name_the_line(self):
        path = self.directory / "bad-trace.csv"
        path.write_text("timestamp_s,can_id,extended,dlc,data,direction,kind\n"
                        "1,0x103,0,8,01,RX,数据\n", encoding="utf-8")
        self.assertFalse(self.window.monitor.start_replay(path))
        self.assertIn("第 2 行", self.window.monitor.preview_value.text())
        self.assertIsNone(self.window.session)
        path.write_text("timestamp_s,can_id,extended,dlc,data,direction,kind\n"
                        "1,0x103,0,1,01,RX,数据\n"
                        "1,0x103,0,8,01,RX,数据\n", encoding="utf-8")
        self.assertFalse(self.window.monitor.start_replay(path))
        self.assertIn("第 3 行", self.window.monitor.preview_value.text())
        self.assertFalse(self.window.monitor.replay_timer.isActive())

    def test_single_read_cancel_and_reconnect_gap(self):
        self.connect()
        wave, params = self.window.wave, self.window.parameters
        params.table.selectRow(0)
        params.read_selected.click()
        self.wait(lambda: not params.model.busy)
        self.assertIsNotNone(params.model.rows[0].device)
        self.assertTrue(all(row.device is None for row in params.model.rows[1:]))
        params.read_all()
        params.cancel.click()
        self.wait(lambda: not params.model.busy)
        self.assertIn("取消", params.status.text())
        self.wait(lambda: len(wave.store.snapshot(keys=["ch01"])["ch01"]) > 3)
        previous = wave.store
        self.disconnect()
        self.connect()
        self.assertIs(wave.store, previous)
        self.wait(lambda: wave.store.snapshot(keys=["ch01"])["ch01"]["missing"].any())

    def test_write_error_is_reported(self):
        class FailingSettings:
            def sync(self):
                pass
            def status(self):
                return QSettings.Status.AccessError
        messages = []
        wave = self.window.wave
        wave.status_message.connect(messages.append)
        original, wave.settings = wave.settings, FailingSettings()
        try:
            wave._sync_settings("已保存")
        finally:
            wave.settings = original
        self.assertIn("保存失败", messages[-1])

    def test_reconnect_and_malformed_frame(self):
        self.connect()
        self.window.inject("malformed")
        self.wait(lambda: self.window.session.errors >= 1)
        self.window.tabs.setCurrentWidget(self.window.monitor)
        self.wait(lambda: self.window.monitor.model.rowCount() > 0)
        self.window.inject("timeout")
        self.window.parameters.read_all()
        self.disconnect()
        self.assertFalse(self.window.parameters.model.busy)
        self.connect()
        self.window.parameters.read_all()
        self.wait(lambda: not self.window.parameters.model.busy)
        self.assertEqual(self.window.parameters.model.rows[0].device, 0)


if __name__ == "__main__":
    unittest.main()

