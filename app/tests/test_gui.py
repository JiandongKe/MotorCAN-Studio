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

import pyqtgraph as pg
from PySide6.QtCore import QEvent, QMimeData, QPoint, QPointF, QRectF, QSettings, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QFontMetrics, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QHeaderView, QLineEdit, QMessageBox, QPlainTextEdit, QSpinBox
from openpyxl import Workbook, load_workbook

from motorcan.config import CONFIG_DIR, load_parameters, write_json
from motorcan.samples import SampleStore
from motorcan.parameter_page import READ_COLUMN, STATUS_COLUMN, WRITE_COLUMN
from motorcan.parameter_excel import HEADERS, SHEET
from motorcan.monitor import TransmitDialog, TransmitMessage
from motorcan.motor_control import MotorOptionsDialog
from motorcan.protocol import Frame, Reply
from motorcan.waveform import WavePage
from motorcan.theme import FramedCheckBox, STYLESHEET, UI_THEMES
from motorcan.window import MainWindow
from can_flash import FlashProgress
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

    def connect(self, *, capture=True):
        self.window.toggle_connection()
        self.wait(lambda: self.window.online)
        if capture:
            self.window.wave.capture.click()
            self.wait(lambda: self.window.wave.capturing)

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
                         ["保存当前", "信号", "分析", "记录 CSV", "导出波形", "离线波形"])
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

            motor.reverse.setChecked(True)
            motor.stop_button.click()
            self.wait(lambda: motor.pending is None)
            self.assertEqual(bytes(bus.send.call_args.args[0].data), bytes.fromhex("00 00 00 01 04 01 00 00"))
            self.assertEqual((request.currentData(), motor.speed.value()), (147, 1000))
            self.assertEqual((motor.choices["angle_source"].currentData(), motor.choices["sensor"].currentData()), (4, 1))
            self.assertTrue(motor.reverse.isChecked())
            QTest.qWait(60)
            self.assertEqual(bus.send.call_count, 3)
            motor.send_button.click()
            self.wait(lambda: motor.pending is None)
            self.assertEqual(bytes(bus.send.call_args.args[0].data), bytes.fromhex("93 E8 03 01 04 01 00 00"))

            editor = motor.speed.lineEdit()
            editor.setFocus()
            editor.clear()
            self.assertFalse(motor.speed.hasAcceptableInput())
            QTest.mouseClick(motor.stop_button, Qt.MouseButton.LeftButton)
            self.wait(lambda: motor.pending is None)
            self.assertEqual(bus.send.call_count, 5)
            self.assertEqual(bytes(bus.send.call_args.args[0].data), bytes.fromhex("00 00 00 01 04 01 00 00"))
            self.assertEqual(request.currentData(), 147)
            self.assertFalse(motor.speed.hasAcceptableInput())

            request.setCurrentIndex(request.findData(0))
            motor.speed.setValue(1000)
            motor.clear_fault.setChecked(True)
            motor.stop_button.click()
            self.wait(lambda: motor.pending is None)
            self.assertEqual(bus.send.call_count, 6)
            self.assertTrue(motor.clear_fault.isChecked())
            self.assertEqual((motor.speed.value(), bus.send.call_args.args[0].data[7]), (1000, 0))

            for _ in range(2):
                motor.clear_fault.setChecked(True)
                motor.send_button.click()
                self.wait(lambda: motor.pending is None)
                self.assertFalse(motor.clear_fault.isChecked())
            sent = [call.args[0] for call in bus.send.call_args_list]
            self.assertEqual([message.data[7] for message in sent], [0, 0, 0, 0, 0, 0, 1, 0, 1, 0])
            self.assertTrue(all(sent[index].data[0] == 0 for index in (2, 4, 5, 6, 7, 8, 9)))
            self.assertTrue(all(message.data[6] == 0 for message in sent))
            self.assertTrue(all(message.arbitration_id == 0x200 and message.dlc == 8
                                and not message.is_extended_id and not message.is_remote_frame for message in sent))
            QTest.qWait(60)
            self.assertEqual(window.session.tx, 10)
            self.assertEqual([frame.data[7] for frame in window.session.recent_frames() if frame.direction == "TX"],
                             [0, 0, 0, 0, 0, 0, 1, 0, 1, 0])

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
        self.wait(lambda: wave.metric_cards[0][2].text() == "482")
        self.assertEqual(wave.metric_cards[4][2].text(), "-8")
        wave.capture.click()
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
        wave.plot_choices["ch08"].setCurrentIndex(2)
        wave.link_x.setChecked(True)
        self.wait(lambda: wave.curves["ch08"].xData is not None)
        self.assertEqual(wave.open_groups, {1, 3})
        wave.plots[3].setXRange(0.1, 0.5, padding=0)
        wave._manual_range(3, [True, False])
        for plot in wave.plots.values():
            self.assertTrue(np.allclose(plot.viewRange()[0], (0.1, 0.5)))
        before_y = wave.plots[1].viewRange()[1]
        wave.plots[3].setYRange(-20, 80, padding=0)
        self.assertEqual(wave.plots[1].viewRange()[1], before_y)
        wave.group_filter.setCurrentIndex(3)
        self.assertTrue(wave.items["ch01"].isHidden())
        self.assertTrue(wave.curves["ch01"].isVisible())
        wave.save_workspace()
        self.assertEqual(self.window.timer.interval(), 17)
        self.disconnect()
        self.window.close()
        self.window.settings.setValue("sim/last_layout", '{"linked":true,"signals":{"ch08":[4,true]}}')
        restored = MainWindow(self.window.settings)
        self.assertTrue(restored.wave.link_x.isChecked())
        self.assertEqual(restored.wave.signal_by_id["ch08"].plot, 3)
        self.assertNotIn(4, restored.wave.plots)
        restored.wave.save_workspace()
        self.assertIn('"ch08": [3, true]', self.window.settings.value("sim/last_layout"))
        self.assertEqual(restored.timer.interval(), 17)
        restored.close()

    def test_v2_capture_record_and_offline_replay(self):
        self.connect()
        window, session = self.window, self.window.session
        wave, monitor = window.wave, window.monitor
        wave.record.click()
        monitor.trace_record.click()
        self.wait(lambda: {"wave", "trace"} <= session.recorders.keys())
        recording_start = session.rx
        self.wait(lambda: session.rx >= recording_start + 80)
        wave.capture.click()
        self.wait(lambda: not wave.capturing)
        end = session.samples.end_time()
        before = session.rx
        self.wait(lambda: session.rx >= before + 15)
        self.assertEqual(session.samples.end_time(), end)
        wave.capture.click()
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
        flash = self.window.flash
        self.window.tabs.setCurrentWidget(flash)
        requested = []
        flash.flash_requested.connect(requested.append)
        with patch("motorcan.session.PcanTransport") as hardware:
            self.connect()
            self.window.submit_raw("raw_cycle", (91, Frame(0, 0x7E0, False, 0, b"", "TX"), 5))
            self.wait(lambda: 91 in self.window.session.transmit_snapshot()[1])
            with patch("motorcan.flash_page.QFileDialog.getOpenFileName", return_value=(str(file), "")) as browse:
                flash.browse_button.click()
            browse.assert_called_once()
            self.assertEqual(flash.path.text(), file.name)
            self.assertEqual(flash.path.toolTip(), str(file))
            flash.flash_button.click()
            self.assertTrue(flash.busy)
            self.assertFalse(flash.browse_button.isEnabled() or flash.flash_button.isEnabled())
            flash.flash_button.click()
            self.wait(lambda: not flash.busy)
            hardware.assert_not_called()
        self.assertEqual(requested, [str(file)])
        self.assertTrue(flash.browse_button.isEnabled() and flash.flash_button.isEnabled())
        self.assertIn("模拟烧录完成", self.window.flash.status.text())
        self.assertIn("CRC32", self.window.flash.log.toPlainText())
        self.assertEqual(list(self.directory.rglob("flash-*.log")), [])
        self.assertIn("模拟重启已确认", self.window.flash.application.text())
        self.assertEqual(self.window.flash.progress.property("phase"), "success")
        self.assertEqual(self.window.flash.percent.text(), "100%")
        self.assertFalse(self.window.session.transmit_snapshot()[1])
        bad = self.directory / "bad.hex"
        bad.write_text("invalid", encoding="ascii")
        self.window.start_flash(bad)
        self.wait(lambda: not self.window.flash.busy)
        self.assertIn("起始符", self.window.flash.status.text())
        self.assertTrue(self.window.connect_button.isEnabled())

    def test_flash_transfer_at_100_percent_stays_running_and_failure_keeps_progress(self):
        flash = self.window.flash
        self.window.tabs.setCurrentWidget(flash)
        flash.begin()
        flash.progress_update(FlashProgress("传输中", stage=4, sent=32, total=32, log=False))
        flash.progress_update(FlashProgress("正在校验 Flash CRC32 并提交镜像。", stage=5))
        self.assertEqual(flash.progress.value(), 100)
        self.assertEqual(flash.progress.property("phase"), "running")
        self.assertEqual(flash.steps[5][2].text(), "正在执行")
        self.assertFalse(flash.summary.isVisible())
        self.assertFalse(flash.browse_button.isEnabled() or flash.flash_button.isEnabled())
        for _ in range(60):
            flash._append_log("测试日志", "warning")
        APPLICATION.processEvents()
        scrollbar = flash.log.verticalScrollBar()
        self.assertGreater(scrollbar.maximum(), 0)
        self.assertEqual(scrollbar.value(), scrollbar.maximum())
        scrollbar.setValue(0)
        flash._append_log("继续检查 CRC32", "success")
        self.assertEqual(scrollbar.value(), 0)
        flash.copy_log.click()
        self.assertEqual(APPLICATION.clipboard().text(), flash.log.toPlainText())
        flash.clear_log.click()
        self.assertEqual(flash.log.toPlainText(), "")
        self.assertTrue(flash.busy)
        flash.finish(False, "FINISH 校验失败")
        self.assertEqual(flash.progress.value(), 100)
        self.assertEqual(flash.progress.property("phase"), "failed")
        self.assertEqual(flash.steps[5][0].text(), "×")
        self.assertIn("FINISH 校验失败", flash.steps[5][2].text())
        self.assertIn("烧录耗时", flash.log.toPlainText())

    def test_flash_file_drop_and_small_window_keep_steps_and_configuration_accessible(self):
        window = self.window
        flash = window.flash
        window.tabs.setCurrentWidget(flash)
        window.resize(900, 560)
        APPLICATION.processEvents()
        self.assertEqual(flash.splitter.sizes()[1], 280)
        self.assertLessEqual(flash.minimumSizeHint().height(), flash.height())
        sidebar = flash.splitter.widget(1).widget()
        self.assertEqual(flash.browse_button.parentWidget().title(), "操作按钮")
        self.assertTrue(sidebar.isAncestorOf(flash.browse_button) and sidebar.isAncestorOf(flash.flash_button))
        self.assertEqual(flash.browse_button.width(), flash.flash_button.width())
        self.assertEqual(flash.browse_button.height(), flash.flash_button.height())
        self.assertLess(flash.flash_button.mapTo(sidebar, QPoint()).y(), flash.steps[0][1].mapTo(sidebar, QPoint()).y())
        file = self.directory / "drop.hex"
        payload = hex_record(1, 0)
        file.write_text(payload, encoding="ascii")
        urls = QMimeData()
        urls.setUrls([QUrl.fromLocalFile(str(file))])
        drag = QDragEnterEvent(QPoint(25, 25), Qt.DropAction.CopyAction, urls, Qt.MouseButton.LeftButton,
                               Qt.KeyboardModifier.NoModifier)
        flash.dragEnterEvent(drag)
        self.assertTrue(drag.isAccepted())
        drop = QDropEvent(QPointF(25, 25), Qt.DropAction.CopyAction, urls, Qt.MouseButton.LeftButton,
                          Qt.KeyboardModifier.NoModifier)
        flash.dropEvent(drop)
        self.assertTrue(drop.isAccepted())
        self.assertEqual(flash.selected_path, file)
        self.assertIn(f"{len(payload)} 字节", flash.file_info.text())
        flash.begin(preflight=True)
        window.controls()
        self.assertFalse(flash.browse_button.isEnabled() or flash.flash_button.isEnabled() or window.mode_box.isEnabled())
        flash.dragEnterEvent(drag)
        self.assertFalse(drag.isAccepted())
        flash.dismiss_preflight()
        window.controls()
        self.assertTrue(flash.browse_button.isEnabled() and window.mode_box.isEnabled())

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
        self.assertFalse(wave.plots[1].titleLabel.isVisible())
        self.assertEqual(wave.tree.columnCount(), 4)
        self.assertEqual(wave.tree.headerItem().text(2), "绘图区")
        self.assertTrue(all(choice.count() == 3 and choice.currentData() == 1
                            for choice in wave.plot_choices.values()))
        height = wave.plots[1].vb.height()
        start_count = len(wave.store.snapshot(keys=["ch05"])["ch05"])
        wave.plot_choices["ch05"].setCurrentIndex(1)
        self.assertEqual(wave.open_groups, {1, 2})
        self.assertTrue(wave.plots[1].titleLabel.isVisible())
        self.assertEqual(wave.plots[2].titleLabel.text, "绘图区 2")
        self.assertIn(wave.curves["ch05"], wave.plots[2].items)
        self.wait(lambda: wave.plots[1].vb.height() < height)
        wave.plot_choices["ch06"].setCurrentIndex(2)
        self.assertEqual(wave.open_groups, {1, 2, 3})
        self.assertIn(wave.curves["ch06"], wave.plots[3].items)
        wave.plot_choices["ch05"].setCurrentIndex(0)
        self.assertEqual(wave.open_groups, {1, 3})
        self.assertIsNone(wave.plots[2].scene())
        wave.items["ch06"].setCheckState(0, Qt.CheckState.Unchecked)
        self.assertEqual(wave.open_groups, {1})
        self.assertIsNone(wave.plots[3].scene())
        self.assertFalse(wave.plots[1].titleLabel.isVisible())
        wave.items["ch06"].setCheckState(0, Qt.CheckState.Checked)
        self.wait(lambda: len(wave.store.snapshot(keys=["ch05"])["ch05"]) > start_count)
        self.disconnect()
        self.connect()
        self.assertEqual(wave.open_groups, {1, 3})

    def test_scope_zoom_axes_fit_reset_and_cursor(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals, capacity=32)
        wave.apply(self.window.signals, store, origin=0.0)
        store.append([("ch01", 1, 2, 2.0), ("ch05", 1, -2, -2.0)])
        wave.capture_state(True, True)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        wave.link_x.setChecked(False)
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
        self.assertTrue(wave.following[1])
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
        before_y = one.viewRange()[1]
        wave.window.setCurrentIndex(wave.window.findData(30))
        self.assertTrue(all(wave.following.values()))
        self.assertEqual(one.viewRange()[0], [0, 30])
        self.assertEqual(one.viewRange()[1], before_y)
        self.assertFalse(one.autoRangeEnabled()[1])
        wave._point((one.sceneBoundingRect().center(),))
        self.assertTrue(wave.cursor_lines[1][0].isVisible())
        wave.cursor_button.click()
        self.assertFalse(wave.cursor_lines[1][0].isVisible())
        self.assertEqual(wave.cursor.text(), "")
        wave.cursor_button.click()
        self.assertEqual(wave.cursor.text(), "")

    def test_pan_reaches_edge_and_resumes_with_zoomed_width(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals, capacity=32)
        wave.apply(self.window.signals, store, origin=0.0)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        store.append([("ch01", 1, 2, 2.0), ("ch05", 1, -2, -2.0)])
        wave.capture_state(True, True)
        one, two = wave.plots[1].vb, wave.plots[2].vb
        wave.mouse_modes.button(2).click()
        one.showAxRect(QRectF(0, -1, 4, 2), padding=0)
        wave.mouse_modes.button(2).click()

        QTest.qWait(25)
        viewport = wave.chart.viewport()
        start = wave.chart.mapFromScene(one.sceneBoundingRect().center())
        finish = start - start.__class__(40, 0)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(viewport, finish, delay=20)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=finish)
        bounds = one.viewRange()[0]
        self.assertGreater(bounds[0], 0)
        self.assertAlmostEqual(bounds[1] - bounds[0], 4)
        self.assertEqual(two.viewRange()[0], bounds)
        self.assertEqual(wave.following, {1: False, 2: False})

        store.append([("ch01", bounds[1] - 0.25, 3, 3.0)])
        wave.refresh()
        self.assertEqual(one.viewRange()[0], bounds)
        self.assertAlmostEqual(wave.curves["ch01"].xData[-1], bounds[1] - 0.25)
        store.append([("ch01", bounds[1], 4, 4.0)])
        wave.refresh()
        self.assertTrue(all(wave.following.values()))
        store.append([("ch01", bounds[1] + 2, 5, 5.0)])
        wave.refresh()
        np.testing.assert_allclose(one.viewRange()[0], np.array(bounds) + 2)
        self.assertEqual(two.viewRange()[0], one.viewRange()[0])

        wave.link_x.setChecked(False)
        one.setXRange(0, 1, padding=0)
        wave._manual_range(1, [True, False])
        store.append([("ch01", bounds[1] + 3, 2, 2.0)])
        wave.refresh()
        self.assertEqual(one.viewRange()[0], [0, 1])
        np.testing.assert_allclose(two.viewRange()[0], np.array(bounds) + 3)
        self.assertEqual(wave.following, {1: False, 2: True})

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
                     (wave.select_all, wave.deselect_all, wave.capture)]
        self.assertLess(positions[0].x(), positions[1].x())
        self.assertEqual(positions[0].y(), positions[1].y())
        self.assertGreater(positions[0].y(), positions[2].y())
        self.assertIs(wave.select_all.parentWidget(), wave.tree.parentWidget())
        self.assertTrue(wave.record.isCheckable())
        self.assertFalse(hasattr(wave, "export"))
        self.assertEqual(wave.fit.text(), "全部数据")
        self.assertLess(wave.fit_y.x(), wave.fit.x())
        self.assertLess(wave.fit.x(), wave.live_view.x())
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
        self.assertEqual(self.window.settings.value("appearance/theme"), "light")
        restored = MainWindow(self.window.settings)
        self.assertEqual(restored.theme_box.currentData(), "light")
        restored.close()
        theme.setCurrentIndex(theme.findData("black"))
        self.assertEqual(APPLICATION.palette().color(QPalette.ColorRole.Window).name(), "#000000")
        self.assertEqual(wave.chart.backgroundBrush().color().name(), "#000000")

    def test_six_wave_toolbar_rows_in_left_panel(self):
        window = self.window
        wave = window.wave
        left, center, right = (wave.splitter.widget(i) for i in range(3))
        rows = (
            (wave.capture, wave.clear),
            wave.mouse_modes.buttons(),
            (wave.fit_y, wave.fit, wave.live_view),
            (wave.cursor_button, wave.link_x),
            (wave.group_filter, wave.window),
            (wave.select_all, wave.deselect_all),
        )
        for theme in ("dark", "light"):
            window.theme_box.setCurrentIndex(window.theme_box.findData(theme))
            for width in (1330, window.minimumWidth()):
                window.resize(width, 810)
                APPLICATION.processEvents()
                self.assertEqual(left.y(), center.y())
                self.assertEqual(right.y(), center.y())
                self.assertEqual(wave.chart.size(), center.size())
                self.assertEqual(len({control.height() for row in rows for control in row}), 1)
                toolbar = wave.tree.parentWidget()
                self.assertTrue(left.isAncestorOf(wave.measurement_panel))
                self.assertGreater(wave.measurement_panel.mapTo(left, QPoint()).y(), wave.tree.mapTo(left, QPoint()).y())
                previous_y = -1
                for row in rows:
                    self.assertTrue(all(control.parentWidget() is toolbar for control in row))
                    self.assertTrue(all(toolbar.rect().contains(control.geometry()) for control in row))
                    positions = [control.geometry().center() for control in row]
                    self.assertEqual([point.x() for point in positions], sorted(point.x() for point in positions))
                    self.assertEqual(len({point.y() for point in positions}), 1)
                    self.assertGreater(positions[0].y(), previous_y)
                    previous_y = positions[0].y()
                self.assertGreater(wave.tree.y(), previous_y)
        self.assertEqual(wave.window.currentText(), "显示时间 10s")
        self.assertEqual([button.text() for button in rows[2]], ["适应 Y 轴", "全部数据", "实时视图"])
        self.assertFalse(wave.live_view.isCheckable())
        self.assertTrue(wave.link_x.isChecked())

    def test_show_all_data_keeps_y_and_covers_the_cache(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals)
        wave.apply(self.window.signals, store)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        samples = [(key, wave.origin + time, 100, 100.0)
                   for key, time in (("ch02", 1), ("ch01", 4), ("ch05", 2), ("ch05", 5), ("ch01", 8))]
        store.append(samples)
        wave.items["ch02"].setCheckState(0, Qt.CheckState.Unchecked)
        wave.link_x.setChecked(False)
        for group, plot in wave.plots.items():
            plot.setRange(xRange=(2, 3), yRange=(-10 * group, 10 * group), padding=0)
        y_ranges = {group: plot.viewRange()[1] for group, plot in wave.plots.items()}
        wave.mouse_modes.button(3).click()
        wave.fit.click()
        self.assertEqual(wave.mouse_modes.checkedId(), -1)
        self.assertEqual({group: plot.viewRange()[1] for group, plot in wave.plots.items()}, y_ranges)
        self.assertFalse(any(wave.following.values()))
        self.assertTrue(all(plot.viewRange()[0] == [1.0, 8.0] for plot in wave.plots.values()))

    def test_live_view_resumes_capture_with_selected_span_and_no_new_capture_request(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals, capacity=32)
        wave.apply(self.window.signals, store, origin=0.0)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        store.append([("ch01", 1, 2, 2.0), ("ch01", 60, 4, 4.0), ("ch05", 60, 50, 50.0),
                      ("ch01", 65, 0, float("nan"), 65, None, 1, 0, True)])
        wave.capture_state(True, True)
        wave.window.setCurrentIndex(wave.window.findData(5))
        wave.fit.click()
        self.assertEqual(wave.plots[1].viewRange()[0], [1, 65])
        wave.mouse_modes.button(2).click()
        requests = []
        wave.capture_requested.connect(requests.append)
        timer_id = self.window.timer.timerId()

        wave.live_view.click()
        self.assertEqual(wave.mouse_modes.checkedId(), -1)
        self.assertEqual(wave.plots[1].viewRange(), [[55, 60], [-10, 10]])
        self.assertEqual(wave.plots[2].viewRange(), [[55, 60], [-10, 56]])
        self.assertTrue(wave.capturing and all(wave.following.values()))
        wave.refresh()
        self.assertEqual(wave.plots[1].viewRange()[0], [55, 60])
        store.append([("ch01", 62, 5, 5.0)])
        wave.refresh()
        self.assertTrue(all(plot.viewRange()[0] == [57, 62] for plot in wave.plots.values()))

        wave.link_x.setChecked(False)
        wave.plots[1].setXRange(1, 3, padding=0)
        wave._manual_range(1, [True, False])
        self.assertFalse(wave.following[1])
        wave.live_view.click()
        self.assertTrue(all(plot.viewRange()[0] == [57, 62] for plot in wave.plots.values()))
        self.assertTrue(all(wave.following.values()))
        self.assertFalse(requests)
        self.assertEqual(self.window.timer.timerId(), timer_id)
        self.assertEqual(list(store.snapshot(keys=["ch01"])["ch01"]["time"]), [1, 60, 65, 62])

    def test_live_view_while_stopped_expands_only_the_visible_limits_once(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals, capacity=32)
        wave.apply(self.window.signals, store, origin=0.0)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        wave.link_x.setChecked(False)
        wave.plots[1].setXRange(20, 25, padding=0)
        wave.live_view.click()
        self.assertEqual(wave.plots[1].viewRange(), [[20, 25], [-10, 10]])

        store.append([("ch01", 2, 3, 3.0)])
        wave.live_view.click()
        self.assertTrue(all(plot.viewRange()[0] == [0, 10] for plot in wave.plots.values()))
        store.append([("ch01", 20, 1000, 1000.0), ("ch01", 58, 0, 1000.0, 58, None, 1, 0, True),
                      ("ch01", 60, -30, -30.0), ("ch05", 59, 1, 1.0),
                      ("ch05", 65, 0, float("inf"))])
        wave.plots[2].setYRange(-100, 100, padding=0)
        wave.mouse_modes.button(3).click()
        count = wave.count
        wave.live_view.click()
        self.assertEqual(wave.mouse_modes.checkedId(), -1)
        self.assertEqual(wave.plots[1].viewRange(), [[50, 60], [-34, 10]])
        self.assertEqual(wave.plots[2].viewRange(), [[50, 60], [-100, 100]])
        self.assertEqual(wave.curves["ch01"].xData[-1], 60)
        self.assertFalse(wave.capturing or any(wave.following.values()))
        wave.refresh()
        self.assertEqual(wave.count, count)
        self.assertEqual(wave.plots[1].viewRange()[0], [50, 60])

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
        wave.capture_state(True, True)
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
        self.assertAlmostEqual(low, 11.35, places=4)
        self.assertAlmostEqual(high, 25.65, places=4)
        low, high = wave.plots[2].viewRange()[1]
        self.assertLess(low, 100)
        self.assertGreater(high, 100)
        y_ranges = {group: plot.viewRange()[1] for group, plot in wave.plots.items()}
        before = wave.plots[1].viewRange()[0]
        store.append([("ch01", wave.origin + 21, 20000, 20000.0)])
        wave.refresh()
        self.assertEqual(wave.plots[1].viewRange()[0], [11.0, 21.0])
        self.assertNotEqual(wave.plots[1].viewRange()[0], before)
        self.assertEqual(wave.plots[1].viewRange()[1][0], y_ranges[1][0])
        self.assertGreater(wave.plots[1].viewRange()[1][1], 20000)
        self.assertEqual(wave.plots[2].viewRange()[1], y_ranges[2])
        self.assertTrue(all(wave.following.values()))
        wave.fit_y.click()
        self.assertEqual(wave.plots[2].viewRange()[1], y_ranges[2])

    def test_y_expansion_uses_visible_finite_samples_and_keeps_independent_ranges(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals, capacity=32)
        wave.apply(self.window.signals, store, origin=0.0)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        wave.items["ch02"].setCheckState(0, Qt.CheckState.Unchecked)
        wave.capture_state(True, True)
        one, two = wave.plots[1], wave.plots[2]
        store.append([("ch01", 0.999, 999, 999.0), ("ch01", 1, 4, 4.0), ("ch01", 3, 0, np.nan),
                      ("ch01", 4, 0, np.inf), ("ch02", 5, 1000, 1000.0), ("ch05", 11, -4, -4.0)])
        wave.refresh()
        self.assertEqual(one.viewRange(), [[1, 11], [-10, 10]])
        self.assertEqual(two.viewRange(), one.viewRange())

        store.append([("ch01", 12, 20, 20.0), ("ch03", 12, 30, 30.0), ("ch05", 12, -20, -20.0)])
        with patch.object(one, "setYRange", wraps=one.setYRange) as set_range:
            wave.refresh()
            set_range.assert_called_once_with(-10, 34.0, padding=0)
        self.assertEqual(two.viewRange()[1], [-23, 10])
        store.append([("ch01", 13, -30, -30.0), ("ch01", 14, 40, 40.0)])
        wave.refresh()
        self.assertEqual(one.viewRange()[1], [-37, 47])

        store.append([("ch01", 14.5, 2, 2.0), ("ch01", 25, 2, 2.0)])
        wave.refresh()
        self.assertEqual(one.viewRange()[1], [-37, 47])
        x_range = one.viewRange()[0]
        wave.fit_y.click()
        self.assertEqual(one.viewRange(), [x_range, [1.98, 2.02]])
        self.assertEqual(two.viewRange()[1], [-23, 10])
        self.assertTrue(wave.capturing and all(wave.following.values()))

    def test_y_drag_defers_expansion_while_live_x_keeps_rolling(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals, capacity=32)
        wave.apply(self.window.signals, store, origin=0.0)
        wave.capture_state(True, True)
        plot = wave.plots[1]
        wave.mouse_modes.button(3).click()
        QTest.qWait(25)
        viewport = wave.chart.viewport()
        box = plot.vb.sceneBoundingRect()
        start = wave.chart.mapFromScene(box.center())
        finish = wave.chart.mapFromScene(box.bottomRight() * 0.8 + box.center() * 0.2)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(viewport, finish, delay=20)
        self.assertEqual(plot.vb.drag_axes, (False, True))
        store.append([("ch01", 12, 40, 40.0)])
        wave.refresh()
        self.assertEqual(plot.viewRange(), [[2, 12], [-10, 10]])
        self.assertEqual(wave.curves["ch01"].xData[-1], 12)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=finish)
        self.assertEqual(plot.vb.drag_axes, (False, False))
        bottom, top = plot.viewRange()[1]
        self.assertLess(top, 10)
        wave.refresh()
        self.assertEqual(plot.viewRange()[0], [2, 12])
        self.assertEqual(plot.viewRange()[1][0], bottom)
        self.assertGreater(plot.viewRange()[1][1], 40)
        self.assertTrue(wave.capturing and wave.following[1])

    def test_wave_measurement_selection_drag_visibility_and_clear(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals, capacity=128)
        wave.apply(self.window.signals, store)
        wave.plot_choices["ch05"].setCurrentIndex(1)
        wave.window.setCurrentIndex(0)
        wave.link_x.setChecked(False)
        wave.capture_state(True, True)
        t = np.arange(101) / 100
        values = 80 - 100 * t
        store.append([("ch01", wave.origin + at, int(value), value) for at, value in zip(t, values)])
        store.append([("ch02", wave.origin + at, 90, 90) for at in t])
        self.wait(lambda: wave.curves["ch01"].xData is not None)
        plot = wave.plots[1]
        plot.setYRange(-40, 110, padding=0)
        measurement = wave.measurements[1]
        panel = wave.measurement_panel

        def screen(at, value):
            return wave.chart.mapFromScene(plot.vb.mapViewToScene(QPointF(at, value)))

        def double_click(at, value):
            position = screen(at, value)
            QTest.mouseDClick(wave.chart.viewport(), Qt.MouseButton.LeftButton, pos=position)
            QTest.mouseRelease(wave.chart.viewport(), Qt.MouseButton.LeftButton, pos=position)

        double_click(0.25, 55)
        self.assertEqual(len(wave.measurement_points), 1)
        self.assertTrue(measurement.dots[0].isVisible())
        self.assertFalse(wave.following[1])
        self.assertTrue(wave.following[2])
        double_click(0.4, 90)
        self.assertEqual(len(wave.measurement_points), 1)
        double_click(0.75, 5)
        self.assertEqual(len(wave.measurement_points), 2)
        self.assertEqual([label.text() for label in panel.differences], ["+0.5000 s", "-50"])
        self.assertEqual(panel.signal_name.text(), "CH1")
        self.assertTrue(measurement.rule.isVisible())
        self.assertTrue(all(item not in plot.vb.addedItems for item in measurement.items))

        viewport = wave.chart.viewport()
        before = plot.viewRange()
        start, end = screen(0.75, 5), screen(0.12, 68)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(viewport, (start + end) / 2, delay=20)
        QTest.qWait(50)
        QTest.mouseMove(viewport, end, delay=20)
        self.wait(lambda: wave.measurement_points[1].time < wave.measurement_points[0].time)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=end)
        self.assertEqual(plot.viewRange(), before)
        self.assertTrue(panel.differences[0].text().startswith("-"))
        self.assertTrue(panel.differences[1].text().startswith("+"))

        selected = tuple(wave.measurement_points)
        wave.analysis.select("ch02")
        wave.cursor_button.click()
        self.assertEqual(tuple(wave.measurement_points), selected)
        plot.setXRange(0.22, 0.4, padding=0)
        self.assertTrue(measurement.dots[0].isVisible())
        self.assertFalse(measurement.dots[1].isVisible())
        self.assertTrue(panel.differences[0].text().startswith("-"))
        plot.setXRange(0, 1, padding=0)
        self.assertTrue(measurement.dots[1].isVisible())
        wave.deselect_all.click()
        self.assertFalse(any(dot.isVisible() for dot in measurement.dots))
        wave.select_all.click()
        self.assertTrue(all(dot.isVisible() for dot in measurement.dots))
        double_click(0.6, 20)
        self.assertEqual(len(wave.measurement_points), 1)
        self.assertAlmostEqual(wave.measurement_points[0].time - wave.origin, 0.6, places=2)
        before = plot.viewRange()
        panel.clear.click()
        self.assertFalse(wave.measurement_points)
        self.assertEqual(plot.viewRange(), before)
        self.assertTrue(wave.capturing)
        self.assertEqual(len(store.snapshot(keys=["ch01"])["ch01"]), 101)

        double_click(0.25, 55)
        store.append([("ch01", wave.origin + at + 2, 10, 10) for at in t])
        self.wait(lambda: panel.table.item(0, 1).text() == "已失效")
        self.assertFalse(measurement.dots[0].isVisible())
        self.assertEqual(panel.differences[0].text(), "—")
        wave.clear.click()
        self.assertFalse(wave.measurement_points)

    def test_analysis_selection_toggle_fft_and_clear(self):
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
        self.assertFalse(panel.harmonic_table.isVisible())
        self.assertAlmostEqual(panel.result.frequency, 40, delta=0.01)
        self.assertAlmostEqual(panel.result.cycle_rms, panel.result.rms, delta=0.2)
        order = ("frequency", "period", "maximum", "minimum", "rms", "cycle_rms")
        self.assertEqual(tuple(panel.values), order)
        for column in (order[::2], order[1::2]):
            fields = [panel.values[key] for key in column]
            self.assertEqual(len({field.geometry().left() for field in fields}), 1)
            self.assertTrue(all(field.alignment() & Qt.AlignmentFlag.AlignLeft for field in fields))
        starts = [field.mapToGlobal(QPoint()).x() for field in panel.values.values()]
        for field, text in zip(panel.values.values(), ("—", "-1.234e+99 s", "1", "-25000", "17659", "17678")):
            field.setText(text)
        APPLICATION.processEvents()
        self.assertEqual(starts, [field.mapToGlobal(QPoint()).x() for field in panel.values.values()])
        panel.fft.click()
        self.assertTrue(panel.harmonic_table.isVisible())
        fft_layout = panel.fft_panel.layout()
        self.assertIs(fft_layout.itemAt(fft_layout.count() - 1).widget(), panel.harmonic_table)
        self.assertIsNone(panel.spectrum)
        self.assertFalse(panel.view_spectrum.isEnabled())
        with patch("motorcan.analysis.np.fft.rfft", wraps=np.fft.rfft) as fft:
            panel.calculate.click()
            self.wait(lambda: panel.spectrum is not None)
        fft.assert_called_once()
        popup = panel.spectrum_window
        self.assertTrue(popup.isVisible())
        self.assertEqual(popup.windowModality(), Qt.WindowModality.NonModal)
        self.assertEqual(popup.windowTitle(), "FFT 频谱分析 — CH1")
        self.assertIs(popup.spectrum, panel.spectrum)
        np.testing.assert_array_equal(popup.line.xData, panel.spectrum.frequency)
        self.assertGreaterEqual(panel.harmonic_table.rowCount(), 2)
        self.assertAlmostEqual(panel.spectrum.thd, 10, delta=0.2)
        initial = panel.spectrum
        bins = [np.argmin(np.abs(initial.frequency - item.frequency)) for item in initial.harmonics]
        markers_x, markers_y = popup.markers.getData()
        self.assertNotEqual(initial.harmonics[0].frequency, markers_x[0])
        np.testing.assert_array_equal(markers_x, initial.frequency[bins])
        np.testing.assert_array_equal(markers_y, initial.amplitude[bins])
        full_range = popup.chart.viewRange()
        plot_range = wave.plots[1].viewRange()
        self.assertEqual(full_range[0], [0, initial.frequency[-1]])
        view = popup.chart.getViewBox()
        rect = view.sceneBoundingRect()
        start_pos = popup.chart.mapFromScene(QPointF(rect.left() + 0.2 * rect.width(),
                                                     rect.top() + 0.2 * rect.height()))
        end_pos = popup.chart.mapFromScene(rect.center())
        with patch("motorcan.analysis.np.fft.rfft") as fft:
            popup.zoom.click()
            self.assertEqual(view.state["mouseMode"], pg.ViewBox.RectMode)
            QTest.mousePress(popup.chart.viewport(), Qt.MouseButton.LeftButton, pos=start_pos)
            QTest.mouseMove(popup.chart.viewport(), end_pos, delay=20)
            QTest.mouseRelease(popup.chart.viewport(), Qt.MouseButton.LeftButton, pos=end_pos)
            zoomed = popup.chart.viewRange()
            for zoom_axis, full_axis in zip(zoomed, full_range):
                self.assertLess(zoom_axis[1] - zoom_axis[0], full_axis[1] - full_axis[0])
            popup.restore.click()
            self.assertEqual(view.state["mouseMode"], pg.ViewBox.PanMode)
            pan_end = popup.chart.mapFromScene(QPointF(rect.left() + 0.8 * rect.width(),
                                                       rect.top() + 0.2 * rect.height()))
            QTest.mouseMove(popup.chart.viewport(), end_pos, delay=30)
            QTest.mousePress(popup.chart.viewport(), Qt.MouseButton.LeftButton, pos=end_pos)
            QTest.mouseMove(popup.chart.viewport(), (end_pos + pan_end) / 2, delay=30)
            QTest.mouseMove(popup.chart.viewport(), pan_end, delay=30)
            QTest.mouseRelease(popup.chart.viewport(), Qt.MouseButton.LeftButton, pos=pan_end)
            self.assertTrue(all(axis[0] < 0 < axis[1] for axis in popup.chart.viewRange()))
            for side in ("bottom", "left"):
                axis = popup.chart.getAxis(side)
                self.assertEqual(axis.tickStrings([-10, -0.01, -0.0, 10], 1, 10), ["", "", "0", "10"])
            popup.chart.setRange(xRange=(35, 45), yRange=(-10, 350), padding=0)
            x_display, y_display = popup.line.getData()
            index = np.flatnonzero(x_display == markers_x[0])[0]
            self.assertEqual(y_display[index], markers_y[0])
            np.testing.assert_array_equal(popup.markers.getData(), (markers_x, markers_y))
            popup.zoom.click()
            popup.restore.click()
            self.assertEqual(popup.chart.viewRange(), full_range)
            self.assertFalse(popup.zoom.isChecked())
            self.assertEqual(wave.plots[1].viewRange(), plot_range)
            popup.close()
            self.assertFalse(popup.isVisible())
            panel.view_spectrum.click()
            self.assertTrue(popup.isVisible())
            self.assertIs(panel.spectrum_window, popup)
            self.assertIs(popup.spectrum, initial)
        fft.assert_not_called()
        x0, x1 = initial.frequency[163:165]
        y0, y1 = initial.amplitude[163:165]
        with patch("motorcan.spectrum_window.QToolTip.showText") as tooltip:
            popup._show_sample(view.mapViewToScene(QPointF(0.75 * x0 + 0.25 * x1, 0.75 * y0 + 0.25 * y1)))
        self.assertIn(f"FFT 频点 {x0:.7g} Hz\n峰值 {y0:.7g}", tooltip.call_args.args[1])
        self.assertTrue(popup.hover_marker.isVisible())
        np.testing.assert_array_equal(popup.hover_marker.getData(), ([x0], [y0]))
        popup.chart.setXRange(-40, 60, padding=0)
        self.assertFalse(popup.hover_marker.isVisible())
        panel.points.setCurrentIndex(panel.points.findData(512))
        panel.window.setCurrentIndex(panel.window.findData("blackman"))
        self.assertIs(panel.spectrum, initial)
        self.assertTrue(panel.fft_history.isVisible())
        self.assertIn("历史结果，请重新计算。", popup.detail.text())
        popup.zoom.click()
        panel.calculate.click()
        self.wait(lambda: panel.spectrum is not initial)
        self.assertEqual(panel.spectrum.points, 512)
        self.assertIs(panel.spectrum_window, popup)
        self.assertIs(popup.spectrum, panel.spectrum)
        self.assertFalse(popup.zoom.isChecked())
        self.assertIn("频点间隔", popup.detail.text())
        self.assertIn("分辨能力", popup.detail.text())
        self.assertIn("固定点数限制", popup.detail.text())
        store.append([("ch01", start + 5, 900, 900)])
        wave._refresh_analysis()
        self.assertEqual(panel.result.samples, len(t) + 1)
        self.assertTrue(panel.fft_history.isVisible())
        previous = panel.spectrum
        panel.calculate.click()
        self.wait(lambda: panel.spectrum is not previous)
        self.assertGreater(panel.spectrum.end_offset, 0)
        self.assertIn("实际分析", popup.detail.text())
        panel.select("ch02")
        self.assertIs(wave.tree.currentItem(), wave.items["ch02"])
        self.assertEqual(panel.result.rms, 500)
        panel.fft.click()
        self.assertFalse(panel.harmonic_table.isVisible())
        self.assertIsNotNone(panel.spectrum)
        self.assertEqual(panel.result.rms, 500)
        wave.clear.click()
        self.assertIsNone(panel.spectrum)
        self.assertIsNone(panel.result.rms)
        self.assertIsNone(popup.spectrum)
        self.assertFalse(popup.isVisible())
        self.assertFalse(panel.view_spectrum.isEnabled())
        self.assertEqual(panel.harmonic_table.rowCount(), 0)

    def test_analysis_and_fft_use_selected_plot_x_range_while_stopped(self):
        wave = self.window.wave
        store = SampleStore(self.window.signals)
        wave.apply(self.window.signals, store)
        wave.link_x.setChecked(False)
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
        self.assertEqual(wave.following, {1: False, 2: False})
        wave.plots[2].setXRange(0.1, 1.9, padding=0)
        self.wait(lambda: panel.result.samples == 1801)
        self.assertAlmostEqual(panel.result.frequency, 20, delta=0.02)
        original = panel.result
        wave.plots[2].setYRange(-5, 5, padding=0)
        self.assertFalse(wave.analysis_timer.isActive())
        self.assertIs(panel.result, original)
        panel.calculate.click()
        self.wait(lambda: panel.spectrum is not None)
        first = panel.spectrum
        self.assertEqual(first.samples, 1801)
        self.assertAlmostEqual(first.harmonics[0].frequency, 20, delta=0.02)
        popup = panel.spectrum_window
        self.assertIn("实际分析 0.100000 ～ 1.900000", popup.detail.text())
        wave.plots[1].setXRange(0.1, 0.5, padding=0)
        self.assertFalse(panel.fft_history.isVisible())
        wave.plots[2].setXRange(2.1, 3.9, padding=0)
        self.wait(lambda: panel.result.frequency is not None and abs(panel.result.frequency - 50) < 0.02)
        self.assertIs(panel.spectrum, first)
        self.assertTrue(panel.fft_history.isVisible())
        panel.calculate.click()
        self.wait(lambda: panel.spectrum is not first)
        self.assertAlmostEqual(panel.spectrum.harmonics[0].frequency, 50, delta=0.02)
        self.assertEqual(panel.spectrum.samples, 1801)
        last_valid = panel.spectrum
        wave.plots[2].setXRange(2.0015, 2.0075, padding=0)
        self.wait(lambda: panel.result.samples == 6)
        self.assertIsNone(panel.result.cycle_rms)
        panel.calculate.click()
        self.wait(lambda: "至少 32" in popup.detail.text())
        self.assertIs(panel.spectrum, last_valid)
        self.assertIs(panel.spectrum_window.spectrum, last_valid)
        self.assertIn("FFT 失败", popup.detail.text())
        self.assertIn("历史结果，请重新计算。", popup.detail.text())
        popup.resize(620, 380)
        APPLICATION.processEvents()
        self.assertGreaterEqual(popup.detail.height(), popup.detail.heightForWidth(popup.detail.width()))

        wave.clear.click()
        panel.calculate.click()
        self.assertTrue(popup.isVisible())
        self.assertIn("无采样数据", popup.detail.text())
        self.assertFalse(panel.fft_history.isVisible())
        self.assertFalse(panel.view_spectrum.isEnabled())

    def test_damaged_workspace_loads_last_valid_layout(self):
        self.window.settings.setValue("sim/last_layout", '{"layout":0,"linked":true,"signals":null}')
        self.window.settings.setValue("sim/last_layout_backup", '{"layout":1,"linked":true,"signals":{"ch01":[2,false]}}')
        self.window.settings.sync()
        restored = MainWindow(QSettings(str(self.directory / "profiles.ini"), QSettings.Format.IniFormat))
        try:
            self.assertTrue(restored.wave.workspace_error)
            self.assertEqual(restored.wave.signal_by_id["ch01"].plot, 2)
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
            ui.file_buttons[2].click()
        backup = self.directory / "原始.xlsx"
        backup.write_bytes(workbook_path.read_bytes())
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

        def read_comparison(dialog):
            differences = dialog.findChild(QPlainTextEdit).toPlainText()
            self.assertIn("0x0010   32767 → —", differences)
            self.assertIn("0x003D   — → 812", differences)

        with (patch("motorcan.parameter_page.QFileDialog.getOpenFileNames",
                    return_value=([str(backup), str(workbook_path)], "")) as select,
              patch.object(QDialog, "exec", new=read_comparison)):
            ui.file_buttons[3].click()
        select.assert_called_once()
        with patch("motorcan.parameter_page.QFileDialog.getOpenFileName", return_value=(str(workbook_path), "")):
            ui.file_buttons[1].click()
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
        ui.file_buttons[0].click()
        self.assertEqual(ui.model.rows[-1].parameter.index, 62)
        self.assertEqual(self.window.session.tx, tx)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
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

        with (patch.object(ui, "_submit") as submit,
              patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes)):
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

    def test_capture_clear_preserves_state_and_other_can_traffic(self):
        self.connect(capture=False)
        window, wave, session = self.window, self.window.wave, self.window.session
        self.wait(lambda: session.rx >= 40)
        self.assertIsNone(wave.store.end_time())
        self.assertEqual(wave.capture.text(), "开始")
        play_icon = wave.capture.icon().cacheKey()
        self.assertTrue(wave.capture.isEnabled())
        wave.capture.click()
        self.wait(lambda: wave.capturing and len(wave.cursor_cache) == 8)
        self.assertEqual(wave.capture.text(), "停止")
        self.assertNotEqual(wave.capture.icon().cacheKey(), play_icon)
        key = window.signals[0].id
        before = wave.store.end_time()
        wave.clear.click()
        self.wait(lambda: wave.store.snapshot(keys=[key])[key].size > 1
                  and wave.store.snapshot(keys=[key])[key]["time"][0] > before)
        self.assertTrue(wave.capturing and all(wave.following.values()))

        wave.capture.click()
        self.wait(lambda: not wave.capturing)
        end, frames, refreshes = wave.store.end_time(), session.rx, wave.count
        self.wait(lambda: session.rx >= frames + 40)
        self.assertEqual(wave.count, refreshes)
        self.assertEqual(wave.store.end_time(), end)
        self.assertTrue(session.is_alive())
        self.assertEqual(session.tx, 0)
        window.parameters.table.selectRow(0)
        window.parameters.read_selected.click()
        self.wait(lambda: window.parameters.model.rows[0].device is not None)
        wave.clear.click()
        self.wait(lambda: wave.store.end_time() is None and not wave.cursor_cache)
        self.assertFalse(wave.capturing or any(wave.following.values()))
        self.assertTrue(all(curve.xData is None for curve in wave.curves.values()))

    def test_start_resumes_live_view_without_duplicate_capture_or_losing_buffer(self):
        self.connect()
        window, wave = self.window, self.window.wave
        session, store = window.session, wave.store
        key = window.signals[0].id
        self.wait(lambda: len(store.snapshot(keys=[key])[key]) >= 2)
        first_sample = store.snapshot(keys=[key])[key][0]["time"]
        plot = wave.plots[1]
        plot.setRange(xRange=(3, 4), yRange=(-35000, 35000), padding=0)
        wave._manual_range(1, [True, False])
        before = plot.viewRange()
        with patch.object(session, "enqueue", wraps=session.enqueue) as enqueue:
            wave.capture.click()
            wave.capture.click()
            self.wait(lambda: not wave.capturing)
            self.assertEqual(plot.viewRange(), before)
            wave.window.setCurrentIndex(wave.window.findData(5))
            wave.mouse_modes.button(2).click()
            self.assertEqual(plot.viewRange(), before)
            wave.capture.click()
            wave.capture.click()
            self.wait(lambda: wave.capturing)
            self.assertEqual([call.args for call in enqueue.call_args_list], [("capture", False), ("capture", True)])
        self.assertEqual(wave.mouse_modes.checkedId(), -1)
        self.assertEqual(plot.viewRange(), [[0, 5], before[1]])
        self.assertTrue(wave.following[1])
        self.assertIs(window.session, session)
        self.assertIs(wave.store, store)
        self.assertEqual(store.snapshot(keys=[key])[key][0]["time"], first_sample)

    def test_eeprom_layout_group_counts_and_status_colors_in_both_themes(self):
        window = self.window
        ui = window.parameters
        window.tabs.setCurrentWidget(ui)
        self.connect(capture=False)
        self.assertEqual(ui.splitter.sizes()[0], 170)
        self.assertGreaterEqual(ui.splitter.sizes()[2], 360)
        self.assertTrue(ui.splitter.widget(1).isAncestorOf(ui.search))
        self.assertTrue(ui.splitter.widget(1).isAncestorOf(ui.table))
        self.assertEqual(ui.search.geometry().top(), ui.format.geometry().top())
        self.assertLess(ui.search.geometry().bottom(), ui.table.geometry().top())
        header = ui.table.horizontalHeader()
        self.assertEqual(header.sectionResizeMode(1), QHeaderView.ResizeMode.Interactive)
        self.assertEqual(header.sectionResizeMode(8), QHeaderView.ResizeMode.Interactive)
        width = header.sectionSize(1)
        edge = QPoint(header.sectionViewportPosition(2) - 1, header.height() // 2)
        QTest.mousePress(header.viewport(), Qt.MouseButton.LeftButton, pos=edge)
        QTest.mouseMove(header.viewport(), edge + QPoint(18, 0), delay=20)
        QTest.mouseRelease(header.viewport(), Qt.MouseButton.LeftButton, pos=edge + QPoint(18, 0))
        self.assertGreater(header.sectionSize(1), width)
        self.assertEqual([(ui.group_list.topLevelItem(i).text(0), ui.group_list.topLevelItem(i).text(1))
                          for i in range(3)], [("全部分组", "3"), ("边界测试", "2"), ("范围测试", "1")])
        self.assertIn(ui.group_list.visualItemRect(ui.group_list.topLevelItem(0)).height(), range(26, 31))
        handle = ui.splitter.handle(1)
        start = handle.rect().center()
        QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(handle, start + type(start)(20, 0), delay=20)
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=start)
        self.assertGreater(ui.splitter.sizes()[0], 170)
        ui.group_list.setCurrentItem(ui.group_list.topLevelItem(2))
        self.assertEqual(ui.proxy.rowCount(), 1)
        ui.table.setCurrentIndex(ui.proxy.index(0, 1))
        self.assertEqual(ui.detail_fields[0].text(), ui.model.rows[2].parameter.name)
        self.assertEqual(ui.detail_fields[3].text(), "范围测试")
        self.assertEqual(ui.detail_fields[9].text(), "否")
        self.assertEqual([label.text() for label in ui.detail_values], ["—", "500"])
        self.assertEqual(ui.read_selected.geometry().top(), ui.single.geometry().top())
        self.assertTrue(ui.read_selected.isEnabled() and ui.single.isEnabled())
        self.assertFalse(ui.restore.isEnabled())

        write = ui.model.index(2, WRITE_COLUMN)
        read = ui.model.index(2, READ_COLUMN)
        status = ui.model.index(2, STATUS_COLUMN)
        alignment = Qt.ItemDataRole.TextAlignmentRole
        self.assertEqual(ui.model.data(status, alignment), Qt.AlignmentFlag.AlignCenter)
        self.assertTrue(ui.model.data(read, alignment) & Qt.AlignmentFlag.AlignRight)
        self.assertTrue(ui.model.data(ui.model.index(2, 1), alignment) & Qt.AlignmentFlag.AlignLeft)
        foreground, background = Qt.ItemDataRole.ForegroundRole, Qt.ItemDataRole.BackgroundRole
        for theme, target in (("light", 510), ("dark", 520)):
            window.theme_box.setCurrentIndex(window.theme_box.findData(theme))
            colors = UI_THEMES[theme]
            self.assertEqual(ui.table.verticalScrollBar().sizeHint().width(), 14)
            self.assertEqual(ui.table.horizontalScrollBar().sizeHint().height(), 14)
            self.assertTrue(ui.model.setData(write, str(target)))
            self.assertEqual(ui.model.data(write, background), QColor(colors["warning_bg"]))
            self.assertIsNone(ui.model.data(read, background))
            with patch.object(window, "_enqueue", return_value=True):
                ui.single.click()
            ui.event_update(("pending", 48))
            self.assertEqual(ui.model.data(status), "正在写入")
            self.assertEqual(ui.model.data(status, foreground), QColor(colors["focus"]))
            ui.event_update(("result", 48, target, True, 1, 1, ""))
            ui.event_update(("finished", 1, 1, 0, None))
            self.assertEqual(ui.model.data(status), "写入成功")
            self.assertEqual(ui.model.data(status, foreground), QColor(colors["success"]))
            self.assertFalse(ui.model.setData(write, "1001"))
            self.assertEqual(ui.model.data(status, background), QColor(colors["error_bg"]))
            self.assertTrue(ui.model.setData(write, "500"))
            with patch.object(window, "_enqueue", return_value=True):
                ui.read_selected.click()
            ui.event_update(("pending", 48))
            self.assertEqual(ui.model.data(status), "正在读取")
            ui.event_update(("failed", 48, "等待设备应答超时", False, None, None, 1))
            ui.event_update(("finished", 1, 1, 1, (48, "等待设备应答超时")))
            self.assertEqual(ui.model.data(status), "读取失败")
            self.assertEqual(ui.model.data(status, foreground), QColor(colors["error"]))

    def test_eeprom_ui_boundary_order_and_faults(self):
        self.connect()
        ui = self.window.parameters
        self.window.tabs.setCurrentWidget(ui)
        rows = ui.model.rows
        self.assertEqual([row.parameter.index for row in rows], [32, 16, 48])
        self.assertEqual([ui.proxy.data(ui.proxy.index(i, 0)) for i in range(3)], ["32", "16", "48"])
        self.assertEqual(ui.model.HEADERS[WRITE_COLUMN:], ("待写入值", "读取值", "单位", "状态", "存储", "参数说明"))
        self.assertEqual([ui.model.data(ui.model.index(i, 7)) for i in range(3)], ["是", "是", "否"])
        top = (ui.read_button, ui.modified_button, ui.download_button)
        files = ui.file_buttons[:3]
        compare = ui.file_buttons[3]
        actions = ui.read_button.parentWidget()
        self.assertEqual(actions.title(), "操作按钮")
        self.assertTrue(ui.splitter.widget(2).isAncestorOf(actions))
        for row in (top, files):
            self.assertEqual({button.geometry().top() for button in row}, {row[0].geometry().top()})
            self.assertTrue(all(left.geometry().right() < right.geometry().left() for left, right in zip(row, row[1:])))
        self.assertLess(top[0].geometry().bottom(), files[0].geometry().top())
        self.assertLess(files[0].geometry().bottom(), compare.geometry().top())
        self.assertEqual(compare.geometry().left(), top[0].geometry().left())
        self.assertEqual(compare.geometry().right(), top[2].geometry().right())
        self.assertEqual({button.height() for button in (*top, *files, compare)}, {top[0].height()})
        self.assertTrue(all(button.width() >= button.minimumSizeHint().width() for button in (*top, *files, compare)))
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
        before = len(commands())
        ui.modified_button.click()
        self.wait(lambda: not ui.model.busy)
        self.assertEqual(commands()[before:], [(2, 16)])
        ui.search.setText("范围测试")
        self.assertEqual(ui.proxy.rowCount(), 1)
        ui.search.clear()
        ui.group.setCurrentIndex(ui.group.findData("边界测试"))
        self.assertEqual(ui.proxy.rowCount(), 2)
        tx = self.window.session.tx
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            ui.download_button.click()
        self.assertFalse(ui.model.busy)
        self.assertEqual(self.window.session.tx, tx)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            ui.download_button.click()
        self.wait(lambda: not ui.model.busy)
        self.assertEqual(ui.progress.value(), 3)
        self.assertEqual(rows[1].device, 0)
        self.assertEqual(commands()[-3:], [(2, 32), (2, 16), (2, 48)])
        self.window.inject("timeout")
        ui.read_all()
        self.wait(lambda: not ui.model.busy)
        self.assertIn("超时", rows[0].error)
        self.assertEqual(commands()[-3:], [(1, 32), (1, 16), (1, 48)])
        self.assertEqual(ui.progress.value(), 3)
        self.assertIn("成功 2 项，失败 1 项", ui.status.text())
        self.assertIn("索引 32", ui.status.text())
        self.window.inject("error")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            ui.download_button.click()
        self.wait(lambda: not ui.model.busy)
        self.assertEqual(commands()[-3:], [(2, 32), (2, 16), (2, 48)])
        self.assertIn("设备状态 5", rows[0].error)
        self.assertEqual(ui.progress.value(), 3)
        self.assertIn("成功 2 项，失败 1 项", ui.status.text())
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
        with (patch.object(ui, "_submit") as submit,
              patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes)):
            ui.write_all()
            self.assertNotIn(key, [job.index for job in submit.call_args.args[0]])
        ui.write_one(key)
        self.assertEqual(self.window.session.tx, tx)

        editor.setText("500")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        self.wait(lambda: self.window.session.tx == tx + 1 and not ui.model.busy)
        self.assertEqual(ui.model.data(status), "写入成功")
        self.wait(lambda: ui.model.data(status) == "一致")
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
        self.assertEqual(ui.model.data(status), "写入成功")
        self.assertEqual(row.device, 550)

    def test_eeprom_initialization_keeps_written_setpoints_after_reading_reset_values(self):
        ui = self.window.parameters
        flag = load_parameters(CONFIG_DIR / "firmware-parameters.json")[0]
        observer = replace(ui.model.rows[0].parameter, index=2, name="g_ObserverSel", minimum=0, maximum=10)
        ui.apply((flag, observer))
        self.connect(capture=False)
        transport = self.window.session.transport
        original_send = transport.send
        flag_target = ui.model.index(0, WRITE_COLUMN)
        flag_status = ui.model.index(0, STATUS_COLUMN)
        observer_target = ui.model.index(1, WRITE_COLUMN)
        self.assertTrue(ui.model.setData(observer_target, "3"))
        ui.write_one(observer.index)
        self.wait(lambda: not ui.model.busy)
        self.assertIn("读回一致", ui.status.text())
        self.assertFalse(ui.model.rows[1].edited)

        def complete_initialization(frame):
            original_send(frame)
            if frame.data[:6] == bytes.fromhex("020000000b35"):
                due, _ = transport.replies.pop()
                transport.values.update({flag.index: 12345, observer.index: 0})
                reply = Reply(2, flag.index, 12345, 12345, 0)
                transport.replies.append((due, transport.codec.response_payload(reply)))

        self.assertTrue(ui.model.setData(flag_target, "13579"))
        with patch.object(transport, "send", side_effect=complete_initialization):
            ui.write_one(flag.index)
            self.wait(lambda: not ui.model.busy)
        self.assertEqual(ui.status.text(), "初始化成功")
        self.assertEqual(ui.model.data(flag_status), "初始化成功")
        self.assertEqual(ui.model.data(flag_target), "12345")
        ui.read_all()
        self.wait(lambda: not ui.model.busy)
        self.assertEqual(ui.model.data(observer_target), "3")
        self.assertEqual(ui.model.data(ui.model.index(1, READ_COLUMN)), "0")
        self.assertEqual(ui.model.data(ui.model.index(1, STATUS_COLUMN)), "待写入")

        clock = [0.0]
        engine = self.window.session.eeprom
        with patch.object(engine, "clock", new=lambda: clock[0]):
            self.assertTrue(ui.model.setData(flag_target, "13579"))
            self.window.inject("timeout")
            ui.write_one(flag.index)
            self.wait(lambda: ui.model.data(flag_status) == "正在写入")
            clock[0] = 60.0
            self.wait(lambda: not ui.model.busy)
        self.assertEqual(ui.model.data(flag_status), "EEP 初始化超时")
        self.assertEqual(ui.status.text(), "EEP 初始化超时")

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
        for column in (0, 2, 3, 8):
            self.assertEqual(model.data(model.index(0, column), Qt.ItemDataRole.TextAlignmentRole),
                             Qt.AlignmentFlag.AlignCenter)
        self.assertTrue(model.data(model.index(0, 4), Qt.ItemDataRole.TextAlignmentRole) & Qt.AlignmentFlag.AlignLeft)
        self.assertTrue(model.data(model.index(0, 5), Qt.ItemDataRole.TextAlignmentRole) & Qt.AlignmentFlag.AlignRight)
        monitor.table.selectRow(0)
        before = model.rows[0].count
        self.wait(lambda: model.rows[0].count > before)
        self.assertEqual(model.rowCount(), 6)
        self.assertTrue(monitor.table.selectionModel().isRowSelected(0, model.index(-1, -1)))
        self.assertGreater(model.rows[0].period_ms, 0)

    def test_monitor_pause_and_clear_leave_receive_recording_and_eeprom_running(self):
        self.connect()
        monitor = self.window.monitor
        self.window.tabs.setCurrentWidget(monitor)
        self.wait(lambda: monitor.model.rowCount() >= 5)
        self.wait(lambda: self.window.wave.store.end_time() is not None)
        monitor.table.selectRow(0)
        monitor.trace_record.click()
        self.wait(lambda: "trace" in self.window.session.recorders)
        monitor.monitor_toggle.click()
        preview, frozen = monitor.preview_value.text(), monitor.model.rows
        rx = self.window.session.rx
        before = self.window.wave.store.end_time()
        self.window.parameters.read_all()
        self.wait(lambda: not self.window.parameters.model.busy and self.window.session.rx > rx + 40)
        self.assertGreater(self.window.wave.store.end_time(), before)
        self.assertEqual(self.window.parameters.model.rows[0].device, 0)
        self.assertIs(monitor.model.rows, frozen)
        self.assertEqual(monitor.preview_value.text(), preview)
        monitor.clear_button.click()
        self.assertEqual(monitor.model.rowCount(), 0)
        self.assertGreater(self.window.session.rx, rx)
        self.assertTrue(monitor.trace_record.isChecked())
        monitor.monitor_toggle.click()
        self.wait(lambda: monitor.model.rowCount() >= 5)
        monitor.trace_record.click()
        self.wait(lambda: not self.window.session.draining and "trace" not in self.window.session.recorders)
        with self.window.recording_paths["trace"].open(encoding="utf-8-sig") as recording:
            self.assertGreater(sum(1 for _ in csv.reader(recording)), 40)

    def test_monitor_byte_changes_and_selected_history_frame(self):
        monitor = self.window.monitor
        self.window.tabs.setCurrentWidget(monitor)
        frames = (Frame(1, 0x123, False, 3, bytes.fromhex("6D 37 F4")),
                  Frame(2, 0x123, False, 4, bytes.fromhex("6E 37 F5 01")),
                  Frame(3, 0x123, False, 2, bytes.fromhex("6E 37")),
                  Frame(4, 0x124, False, 2, bytes.fromhex("6E 37")))
        rows = tuple(monitor.sequence_rows(frames))
        self.assertEqual([row.changed for row in rows], [(), (0, 2, 3), (), ()])
        monitor.view_mode.setCurrentIndex(1)
        monitor.apply((), rows[:2])
        monitor.table.selectRow(1)
        data = monitor.model.index(1, 4)
        self.assertIsNone(monitor.model.data(data, Qt.ItemDataRole.BackgroundRole))
        self.assertIn("0, 2, 3", monitor.model.data(data, Qt.ItemDataRole.ToolTipRole))
        self.assertIn("6E 37 F5 01", monitor.preview_bytes.text())
        self.assertIn(str(int.from_bytes(frames[1].data[:2], "big", signed=True)), monitor.preview_pairs[0].text())
        monitor.preview_mode.setCurrentIndex(2)
        self.assertIn(str(int.from_bytes(frames[1].data[:2], "little", signed=True)), monitor.preview_pairs[0].text())
        monitor.apply((), rows[1:])
        self.assertIs(monitor.model.rows[monitor.table.currentIndex().row()].frame, frames[1])
        monitor.id_filter.setText("124")
        self.assertEqual(monitor.model.rowCount(), 1)
        self.assertIs(monitor.model.rows[0].frame, frames[3])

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
        payload_width = QFontMetrics(table.item(0, 3).font()).horizontalAdvance(table.item(0, 3).text())
        self.assertTrue(payload_width <= data_width < payload_width + 65)
        for column in (0, 1, 2):
            self.assertEqual(table.item(0, column).textAlignment(), Qt.AlignmentFlag.AlignCenter)
        self.assertTrue(table.item(0, 3).textAlignment() & Qt.AlignmentFlag.AlignLeft)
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

