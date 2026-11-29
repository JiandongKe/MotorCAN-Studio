"""Desktop window and GUI-thread coordination."""
from dataclasses import asdict
from datetime import datetime
from time import monotonic
from threading import Thread
from uuid import uuid4
import csv
import json
from pathlib import Path
from queue import Empty

from PySide6.QtCore import QSettings, QStandardPaths, QTimer, Qt, QSignalBlocker, Signal as QtSignal
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QMainWindow, QMessageBox,
    QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from can_flash import APP_END, APP_START, BOOT_BITRATE, load_hex_image
from zlib import crc32
from .config import (
    CONFIG_DIR, Parameter, boolean, fixed_protocol, fixed_signals, integer, load_parameters, records,
)
from .flash_page import FlashPage
from .monitor import MonitorPage
from .parameter_page import ParameterPage
from .session import Session
from .recording import export_wave, load_wave
from .theme import CHART_THEMES, UI_THEMES, apply_application_theme
from .transport import pcan_channels
from .waveform import WavePage
from .wire import WAVE_IDS


class MainWindow(QMainWindow):
    export_completed = QtSignal(str)
    preflight_completed = QtSignal(object)
    replay_loaded = QtSignal(object)
    def __init__(self, settings=None):
        super().__init__()
        self.setWindowTitle("MotorCAN Studio 2.1 · 电机控制 CAN 上位机")
        self.resize(1330, 810)
        self.setMinimumSize(900, 560)
        self.settings = settings if settings is not None else self._settings()
        self.settings.setAtomicSyncRequired(True)
        saved_theme = self.settings.value("appearance/theme", self.settings.value("wave/background", "dark"))
        self.theme = saved_theme if isinstance(saved_theme, str) and saved_theme in UI_THEMES else "dark"
        apply_application_theme(self.theme)
        self.user_dir = Path(self.settings.fileName()).parent
        for folder in ("profiles", "backups", "records"):
            try:
                (self.user_dir / folder).mkdir(parents=True, exist_ok=True)
            except OSError:
                break
        self.rate_sample = monotonic(), 0, 0
        self.recording_paths = {}
        self.export_thread = None
        self.export_completed.connect(self._export_result)
        self.preflight_completed.connect(self._confirm_flash)
        self.replay_loaded.connect(self._apply_wave_replay)
        self.replay_thread = None
        self.state_tone = "muted"
        self.session = None
        self.session_finished = True
        self.simulated_rate = 200
        self.online = False
        self.monitor_revision = -1
        self.exit_pending = False
        self.ticks = 0

        body = QWidget()
        self.setCentralWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(14, 13, 14, 10)
        layout.setSpacing(13)

        top = QWidget(objectName="connectionBar")
        bar = QHBoxLayout(top)
        title = QLabel("MotorCAN Studio")
        title.setObjectName("appTitle")
        bar.addWidget(title)
        bar.addSpacing(12)
        self.mode_box = QComboBox()
        self.mode_box.addItem("模拟控制器", "sim")
        self.mode_box.addItem("真实 PCAN", "pcan")
        bar.addWidget(self.mode_box)
        self.channel = QComboBox()
        self.channel.setEditable(True)
        self.channel.addItem("PCAN_USBBUS1")
        self.channel.setMinimumWidth(154)
        bar.addWidget(self.channel)
        self.scan = QPushButton("扫描")
        self.scan.clicked.connect(self.scan_channels)
        bar.addWidget(self.scan)
        self.bitrate = QComboBox()
        for kbps in (5, 10, 20, 33, 47, 50, 83, 95, 100, 125, 250, 500, 800, 1000):
            self.bitrate.addItem(f"{kbps} kbit/s", kbps * 1000)
        self.bitrate.setCurrentIndex(self.bitrate.findData(500000))
        bar.addWidget(self.bitrate)
        self.connect_button = QPushButton("连接")
        self.connect_button.setObjectName("primary")
        self.connect_button.clicked.connect(self.toggle_connection)
        bar.addWidget(self.connect_button)
        self.state = QLabel("未连接")
        self.state.setObjectName("state")
        bar.addWidget(self.state)
        bar.addStretch()
        self.counters = QLabel("RX 0 · TX 0 · 错误 0")
        self.counters.setObjectName("muted")
        self.statusBar().addPermanentWidget(self.counters)
        self.theme_box = QComboBox(toolTip="上位机主题")
        self.theme_box.setAccessibleName("上位机主题")
        for key, chart in CHART_THEMES.items():
            self.theme_box.addItem(chart["name"], key)
        self.theme_box.setCurrentIndex(self.theme_box.findData(self.theme))
        bar.addWidget(self.theme_box)
        layout.addWidget(top)

        self.tabs = QTabWidget()
        self.wave = WavePage(self.theme, self.settings)
        self.parameters = ParameterPage()
        self.flash = FlashPage(self.settings)
        self.monitor = MonitorPage()
        self.parameters.file_directory = str(self.user_dir / "backups")
        self.monitor.file_directory = str(self.user_dir / "records")
        self.flash.log_directory = self.user_dir / "logs"
        # Keep the saved page IDs stable when the visible tab order changes.
        self._saved_pages = (self.wave, self.parameters, self.flash, self.monitor)
        for widget, label in ((self.wave, "实时波形监控"), (self.parameters, "EEPROM 参数管理"),
                              (self.monitor, "CAN 报文监控"), (self.flash, "固件烧录")):
            self.tabs.addTab(widget, label)
        self.tabs.setCornerWidget(self.wave.workspace_actions, Qt.Corner.TopRightCorner)
        self.tabs.currentChanged.connect(self._show_wave_actions)
        layout.addWidget(self.tabs, 1)
        self.statusBar().showMessage("等待连接", 4000)

        self.monitor.transmit.connect(self.submit_raw)
        self.monitor.view_changed.connect(self._monitor_view)
        self.monitor.recording.connect(lambda enabled: self._record("trace", enabled))
        self.wave.record_requested.connect(lambda enabled: self._record("wave", enabled))
        self.wave.export_requested.connect(self._export_wave)
        self.wave.replay_requested.connect(self._open_wave_replay)
        self.wave.status_message.connect(lambda message: self.statusBar().showMessage(message, 9000))
        self.wave.capture_requested.connect(self._capture)
        self.wave.open_eeprom.clicked.connect(self._jump_to_parameter)
        self.parameters.favorite_requested.connect(self._favorite_parameter)
        self.wave.channel_count.valueChanged.connect(self._change_channel_count)
        self.wave.fps.currentIndexChanged.connect(self._set_fps)
        self.parameters.batch.connect(self.submit)
        self.parameters.cancel_requested.connect(lambda: self.online and self._enqueue("cancel", None))
        self.parameters.parameters_changed.connect(self._save_parameters)
        self.flash.flash_requested.connect(self.start_flash)
        self.theme_box.currentIndexChanged.connect(self._change_theme)
        self.mode_box.currentIndexChanged.connect(self.switch_mode)
        self.set_state("未连接", "muted")
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(33)
        self.wave.fps.setCurrentIndex(1 if self.settings.value("window/fps", 30, type=int) == 60 else 0)
        geometry = self.settings.value("window/geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        for name, splitter in self._splitters():
            state = self.settings.value(f"window/{name}")
            if state is not None:
                splitter.restoreState(state)
        page = self.settings.value("window/page", 0, type=int)
        self.tabs.setCurrentWidget(self._saved_pages[max(0, min(len(self._saved_pages) - 1, page))])
        self.channel.setCurrentText(self.settings.value("connection/channel", "PCAN_USBBUS1", type=str))
        bitrate = self.bitrate.findData(self.settings.value("connection/bitrate", 500000, type=int))
        if bitrate >= 0:
            self.bitrate.setCurrentIndex(bitrate)
        with QSignalBlocker(self.mode_box):
            self.mode_box.setCurrentIndex(max(0, self.mode_box.findData(self.settings.value("connection/mode", "sim"))))

        self.mode = self.mode_box.currentData()
        self.load_profile()
        self.wave.load_last_workspace()
        if self.wave.workspace_error:
            self.statusBar().showMessage(self.wave.workspace_error, 10000)
        self.controls()

    def _show_wave_actions(self, index):
        self.wave.workspace_actions.setVisible(self.tabs.widget(index) is self.wave)

    def _splitters(self):
        return (("wave", self.wave.splitter), ("parameters", self.parameters.splitter), ("monitor", self.monitor.split), ("flash", self.flash.splitter))

    def _set_fps(self, *_):
        fps = self.wave.fps.currentData()
        self.timer.setInterval(round(1000 / fps))
        self.settings.setValue("window/fps", fps)

    def _capture(self, enabled):
        if self.online:
            if self._enqueue("capture", enabled) and enabled:
                self.wave._resume()

    def _record(self, kind, enabled):
        if not self.online or self.flash.busy:
            self._set_record_button(kind, False)
            return
        path = self._output_path("records", kind, ".csv") if enabled else None
        if enabled:
            self.recording_paths[kind] = path
            self.statusBar().showMessage(f"正在记录 {path}")
        if not self._enqueue("record", (kind, path, self.wave.signal_snapshot())):
            self._set_record_button(kind, not enabled)

    def _set_record_button(self, kind, checked):
        button = self.wave.record if kind == "wave" else self.monitor.trace_record
        with QSignalBlocker(button):
            button.setChecked(checked)

    def _output_path(self, folder, stem, suffix):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return self.user_dir / folder / f"{stem}-{stamp}-{uuid4().hex[:8]}{suffix}"

    def _export_wave(self):
        if self.wave.store is None or (self.export_thread is not None and self.export_thread.is_alive()):
            self.statusBar().showMessage("暂无缓存，或已有导出任务正在运行", 4000)
            return
        store = self.wave.store
        frozen = None if self.wave.started else self.wave.frozen.copy()
        signals = self.wave.signal_snapshot()
        path = self._output_path("records", "wave-cache", ".csv")

        def write():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                export_wave(path, store.snapshot() if frozen is None else frozen, signals)
            except (OSError, ValueError) as error:
                self.export_completed.emit(f"波形导出失败 · {error}")
            else:
                self.export_completed.emit(f"已导出波形 · {path}")

        self.export_thread = Thread(target=write, name="Cache export")
        self.export_thread.start()

    def _open_wave_replay(self):
        if not self.session_finished or (self.replay_thread and self.replay_thread.is_alive()):
            self.statusBar().showMessage("请先断开 CAN 会话再加载离线波形。", 8000)
            return
        path, _ = QFileDialog.getOpenFileName(self, "打开离线波形", str(self.user_dir / "records"), "CSV (*.csv)")
        if not path:
            return
        def read():
            try:
                self.replay_loaded.emit(load_wave(Path(path)))
            except (OSError, csv.Error, ValueError) as error:
                self.replay_loaded.emit(str(error))
        self.replay_thread = Thread(target=read, name="Wave replay")
        self.replay_thread.start()

    def _apply_wave_replay(self, result):
        if isinstance(result, str):
            self.statusBar().showMessage(f"波形回放失败 · {result}", 10000)
        elif self.session_finished and not self.exit_pending:
            signals, store = result
            self.wave.apply(signals, store, origin=store.start_time(), offline=True)
            self.wave.analysis.trusted_time = False
            self.wave._fit()
            self.statusBar().showMessage("离线波形已打开 · 保留缺口；CSV 的源端时基未验证。", 10000)

    def _export_result(self, message):
        self.statusBar().showMessage(message, 7000)

    def _monitor_view(self):
        self.monitor_revision = -1
        self.monitor._render()

    def _favorite_parameter(self, index):
        key = f"{self.mode}/favorites"
        values = self.settings.value(key, "", type=str).split(",")
        token = str(index)
        if token not in values:
            values.append(token)
        self.settings.setValue(key, ",".join(filter(None, values)))
        self._load_favorites()
        self.wave.favorites.setCurrentIndex(self.wave.favorites.findData(index))

    def _load_favorites(self):
        values = self.settings.value(f"{self.mode}/favorites", "", type=str).split(",")
        self.wave.favorites.clear()
        self.wave.favorites.addItem("收藏参数")
        for row in self.parameters.model.rows:
            spec = row.parameter
            if str(spec.index) in values:
                self.wave.favorites.addItem(f"{spec.name} · {spec.index}", spec.index)

    def _jump_to_parameter(self):
        self.tabs.setCurrentWidget(self.parameters)
        index = self.wave.favorites.currentData()
        if index in self.parameters.model.indices:
            self.parameters.search.clear()
            self.parameters.group.setCurrentIndex(0)
            source = self.parameters.model.index(self.parameters.model.indices[index], 3)
            target = self.parameters.proxy.mapFromSource(source)
            self.parameters.table.setCurrentIndex(target)
            self.parameters.table.scrollTo(target)

    @staticmethod
    def _settings():
        folder = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppConfigLocation))
        return QSettings(str(folder / "profiles.ini"), QSettings.Format.IniFormat)

    def load_profile(self):
        profile = "simulator" if self.mode == "sim" else "firmware"
        try:
            self.definitions = load_parameters(CONFIG_DIR / f"{profile}-parameters.json")
        except (OSError, ValueError, TypeError) as error:
            self.definitions = ()
            self.statusBar().showMessage(f"默认参数表无法加载 · 可导入 Excel。{error}", 10000)
        self.spec = fixed_protocol()
        self.wave.appearance_mode = self.mode
        self.wave.migrate_appearance(CONFIG_DIR / f"{profile}-signals.json",
                                     self.settings.value(f"{self.mode}/signals", "", type=str))
        count = 8 if self.mode == "sim" else 4
        maximum = 32 if self.mode == "sim" else len(WAVE_IDS) * 3
        try:
            count = self.settings.value(f"{self.mode}/channel_count", count, type=int)
        except (ValueError, TypeError):
            count = 8 if self.mode == "sim" else 4
        with QSignalBlocker(self.wave.channel_count):
            self.wave.channel_count.setRange(1, maximum)
            self.wave.channel_count.setValue(max(1, min(maximum, count)))
        self.signals = fixed_signals(self.mode, self.wave.channel_count.value())
        self.wave.apply(self.signals, None)
        self._load_parameters()
        self._load_favorites()

    def _change_channel_count(self, count):
        if not self.session_finished:
            return
        self.wave.save_last_workspace()
        self.signals = fixed_signals(self.mode, count)
        self.wave.apply(self.signals, None)
        self.wave.load_last_workspace()
        self.settings.setValue(f"{self.mode}/channel_count", count)
        self._sync_settings()

    def _sync_settings(self):
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            self.statusBar().showMessage("用户配置保存失败，请检查用户目录的写权限和磁盘状态。", 9000)
            return False
        return True

    def _custom_parameters(self):
        key = "pcan/com_eep_custom_parameters" if self.mode == "pcan" else "sim/custom_parameters"
        try:
            data = json.loads(self.settings.value(key, "[]"))
            params = records({"parameters": data}, "parameters", Parameter.parse, lambda spec: spec.index)
        except (ValueError, TypeError) as error:
            self.statusBar().showMessage(f"无法加载新增参数：{error}")
            return ()
        original = {spec.index for spec in self.definitions}
        return tuple(spec for spec in params if spec.index not in original)

    def _parameter_table_key(self):
        return "pcan/com_eep_parameter_table" if self.mode == "pcan" else "sim/parameter_table"

    def _load_parameters(self):
        self.parameters.firmware_parameters = {spec.index: spec for spec in self.definitions} if self.mode == "pcan" else {}
        key = self._parameter_table_key()
        self.parameters.parameter_source = ""
        self.parameters.table.setToolTip("")
        if self.settings.contains(key):
            raw = self.settings.value(key)
            if not self._valid_parameter_table(raw):
                damaged = self.user_dir / f"{self.mode}-parameter-table-damaged.txt"
                try:
                    with damaged.open("x", encoding="utf-8") as stream:
                        stream.write(str(raw))
                except OSError:
                    pass
                raw = self.settings.value(f"{key}_backup")
                self.statusBar().showMessage("参数表损坏，已尝试恢复上一次有效配置。", 10000)
            try:
                data = json.loads(raw)
                parameters = records(data, "parameters", Parameter.parse, lambda spec: spec.index)
                targets = {spec.index: integer(item["value"], spec.minimum, spec.maximum, "设定值")
                           for spec, item in zip(parameters, data["parameters"])}
                pending = {spec.index for spec, item in zip(parameters, data["parameters"])
                           if boolean(item["edited"], "待写入状态")}
            except (ValueError, TypeError, KeyError) as error:
                self.statusBar().showMessage(f"无法加载 Excel 参数清单：{error}")
            else:
                self.parameters.apply(parameters, targets=targets, pending=pending)
                source = data.get("source", "")
                if isinstance(source, str) and source:
                    self.parameters.parameter_source = source
                    self.parameters.table.setToolTip(f"参数表来源：{source}。请核对适用板卡及固件版本。")
                return
        self.parameters.apply((*self.definitions, *self._custom_parameters()))

    @staticmethod
    def _valid_parameter_table(raw):
        try:
            data = json.loads(raw)
            specs = records(data, "parameters", Parameter.parse, lambda spec: spec.index)
            for spec, row in zip(specs, data["parameters"]):
                integer(row["value"], spec.minimum, spec.maximum, "设定值")
                boolean(row["edited"], "待写入状态")
        except (ValueError, TypeError, KeyError):
            return False
        return True

    def _store_parameter_table(self):
        data = {"source": getattr(self.parameters, "parameter_source", ""),
                "parameters": [{**asdict(row.parameter), "value": row.value, "edited": row.edited}
                               for row in self.parameters.model.rows]}
        key = self._parameter_table_key()
        previous = self.settings.value(key)
        if self._valid_parameter_table(previous):
            self.settings.setValue(f"{key}_backup", previous)
        self.settings.setValue(key, json.dumps(data, ensure_ascii=False))

    def _save_parameters(self):
        self._store_parameter_table()
        self._sync_settings()
        self._load_favorites()
        if self.online and self.mode == "sim":
            rows = self.parameters.model.rows
            self._enqueue("set_parameters", tuple(row.parameter for row in rows))

    def switch_mode(self, *_):
        if not self.session_finished:
            return
        self.wave.save_last_workspace()
        self._store_parameter_table()
        self.mode = self.mode_box.currentData()
        self.session = None
        self.monitor.apply(())
        self.load_profile()
        self.wave.load_last_workspace()
        self.controls()

    def scan_channels(self):
        try:
            channels = pcan_channels()
            if channels:
                previous = self.channel.currentText()
                self.channel.clear()
                self.channel.addItems(channels)
                if previous in channels:
                    self.channel.setCurrentText(previous)
            self.statusBar().showMessage(
                f"发现 {len(channels)} 个 PCAN 通道" if channels else "未发现 PCAN 通道，请检查设备、驱动和 PCAN-Basic。"
            )
        except Exception as error:
            self.statusBar().showMessage(f"枚举 PCAN 失败：{error}")

    def controls(self):
        active = not self.session_finished
        simulated = self.mode == "sim"
        flashing = self.flash.busy
        self.mode_box.setEnabled(not active)
        for widget in (self.channel, self.scan, self.bitrate):
            widget.setEnabled(not active and not simulated)
        self.wave.channel_count.setEnabled(not active)
        self.wave.replay.setEnabled(not active)
        self.monitor.connection(self.online, simulated=simulated)
        self.wave.capture_state(self.online and not flashing, self.online and self.session.capturing)
        self.wave.analysis.trusted_time = simulated
        self.monitor.setEnabled(not flashing)
        self.parameters.setEnabled(not flashing)
        self.connect_button.setEnabled(not flashing and
                                       (not active or not self.session.stop_requested.is_set()))
        self.connect_button.setText("断开" if active else "连接")
        hint = self._flash_unavailable()
        self.flash.flash_button.setText("模拟烧录" if simulated else "烧录")
        self.flash.controls(not hint, hint or ("模拟 Bootloader · 本地运行" if simulated else ""))

    def _flash_unavailable(self):
        if not self.session_finished and not self.online:
            return "请等待 PCAN 连接状态切换完成。"
        if self.mode == "pcan" and self.online and self.session.bitrate != BOOT_BITRATE:
            return f"Bootloader 使用 {BOOT_BITRATE // 1000} kbit/s。请先断开当前连接。"
        return ""

    def _change_theme(self, *_):
        self.theme = self.theme_box.currentData()
        apply_application_theme(self.theme)
        self.wave.set_theme(self.theme)
        self.parameters.model.refresh()
        self.set_state(self.state.text(), self.state_tone)
        self.settings.setValue("appearance/theme", self.theme)

    def set_state(self, label, tone):
        self.state_tone = tone
        self.state.setText(label)
        self.state.setStyleSheet(f"color: {UI_THEMES[self.theme][tone]};")

    def toggle_connection(self):
        if self.flash.busy:
            return
        if not self.session_finished:
            self.session.stop_requested.set()
            self.online = False
            self.parameters.model.connected = False
            self.parameters._controls()
            self.set_state("正在断开", "warning")
            self.controls()
            return
        channel = self.channel.currentText().strip()
        if self.mode == "pcan" and not channel:
            self.statusBar().showMessage("请选择或输入 PCAN 通道")
            return
        parameters = tuple(row.parameter for row in self.parameters.model.rows)
        previous = self.session
        self.session = Session(self.mode, channel, self.bitrate.currentData(), self.signals,
                               parameters, self.spec, self.simulated_rate)
        same_capture = (previous is not None and previous.mode == self.mode
                        and previous.signals == self.signals and self.wave.store is previous.samples)
        if same_capture:
            self.session.samples = previous.samples
            self.session.last_wave_time = previous.last_wave_time.copy()
            self.session.open_gaps = previous.open_gaps.copy()
            self.session.capture_segment = previous.capture_segment.copy()
            self.session.wave_sequence.segment = previous.wave_sequence.segment + 1
        self.monitor_revision = -1
        self.rate_sample = monotonic(), 0, 0
        self.monitor.apply(())
        self.monitor.update_transmit({}, set())
        if same_capture:
            self.wave.analysis.reset_fft()
            self.wave._resume()
        else:
            self.wave.apply(self.signals, self.session.samples)
            self.wave.load_last_workspace()
        self.set_state("正在连接", "warning")
        self.session_finished = False
        self.session.start()
        self.controls()

    def start_flash(self, path):
        # Perform preflight outside the GUI thread; confirm exactly the parsed bytes.
        if self.mode == "pcan":
            if getattr(self, "_preflight_thread", None) is not None or self.flash.busy:
                return
            self.flash.flash_button.setEnabled(False)
            self.statusBar().showMessage("正在离线校验固件文件…")
            def prepare():
                try:
                    image = load_hex_image(Path(path))
                    result = (path, image, crc32(image), "")
                except (OSError, ValueError) as error:
                    result = (path, None, None, str(error))
                self.preflight_completed.emit(result)
            self._preflight_thread = Thread(target=prepare, name="HEX preflight")
            self._preflight_thread.start()
            return
        self._start_flash(path)

    def _confirm_flash(self, result):
        self._preflight_thread = None
        path, image, checksum, error = result
        self.controls()
        if error:
            self.flash.finish(False, error)
            return
        if self.mode != "pcan" or self.exit_pending:
            return
        channel = self.channel.currentText().strip()
        if not channel:
            self.flash.finish(False, "请选择 PCAN 通道。")
            return
        bitrate = self.bitrate.currentData()
        if bitrate != BOOT_BITRATE:
            self.flash.finish(False, f"请将 PCAN 波特率设为 {BOOT_BITRATE // 1000} kbit/s。")
            return
        text = (f"PCAN 通道：{channel} · {bitrate // 1000} kbit/s\n"
                f"目标：兼容本协议的 TMS320F280039C 板卡\n文件：{path}\n"
                f"字节地址：0x{APP_START:08X}–0x{APP_START + len(image) - 1:08X}，"
                f"应用区上限 0x{APP_END - 1:08X}\n"
                f"HEX 校验通过 · 镜像 CRC32 0x{checksum:08X}\n\n"
                "无法自动验证板卡身份、应用型号或电机安全状态。确认已核对目标板卡和固件，"
                "总线仅连接这一目标，电机停机且动力输出已禁止后方可继续。")
        if QMessageBox.question(self, "确认单目标隔离烧录", text,
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                                QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes:
            self._start_flash((path, image, checksum))

    def _start_flash(self, path):
        if self.flash.busy:
            return
        unavailable = self._flash_unavailable()
        if unavailable:
            self.flash.finish(False, unavailable)
            return
        if self.parameters.model.busy:
            self.flash.finish(False, "请等待当前 EEPROM 读写完成，再开始烧录。")
            return
        if self.session_finished:
            if self.mode == "pcan" and not self.channel.currentText().strip():
                self.flash.finish(False, "请选择或输入 PCAN 通道。")
                return
            self.toggle_connection()
        self.flash.begin()
        if not self._enqueue("flash", path):
            self.flash.finish(False, "烧录命令未提交")
        self.controls()

    def _enqueue(self, command, data):
        try:
            self.session.enqueue(command, data)
        except RuntimeError as error:
            self.statusBar().showMessage(str(error), 9000)
            return False
        return True

    def submit(self, jobs):
        if not (self.online and not self.flash.busy and self._enqueue("batch", jobs)):
            self.parameters.event_update(("aborted", 0, len(jobs), tuple(job.index for job in jobs),
                                          "事务未提交", None))

    def submit_raw(self, command, data):
        if self.online and not self.flash.busy:
            self._enqueue(command, data)

    def inject(self, fault):
        if self.online and self.mode == "sim":
            command = ("malformed", None) if fault == "malformed" else ("fault", fault)
            self._enqueue(*command)
            self.statusBar().showMessage("已提交模拟故障", 4000)

    def refresh(self):
        self.ticks += 1
        if self.session is not None:
            self._events()
            if self.ticks % 6 == 1:
                showing_monitor = self.tabs.currentWidget() is self.monitor
                rx, tx, errors, last, revision, rows = self.session.snapshot(
                    self.monitor_revision if showing_monitor else None
                )
                now = monotonic()
                then, previous_rx, previous_tx = self.rate_sample
                elapsed = max(now - then, 0.001)
                rx_rate, tx_rate = (rx - previous_rx) / elapsed, (tx - previous_tx) / elapsed
                self.rate_sample = now, rx, tx
                self.counters.setText(f"{self.state.text()}   ·   RX {rx:,} ({rx_rate:.0f}/s)   ·   "
                                      f"TX {tx:,} ({tx_rate:.0f}/s)   ·   错误 {errors:,}")
                stats = self.session.wave_sequence.stats.copy()
                self.counters.setToolTip(
                    f"{last}\n波形 {stats['rx']} 帧 · 有效帧 {stats['valid']}"
                    f" · 缺帧 {stats['missing_frames']} · 缺点 {stats['missing_points']} · 重复 {stats['duplicate']} · 乱序 {stats['reordered']}"
                    f" · 序号异常 {stats['sequence_anomalies']} · 迟到 {stats['late']}"
                    "\n缺失按各 CAN ID 的序号独立统计，物理原因未知。")
                if rows is not None:
                    self.monitor_revision = revision
                    frames = self.session.recent_frames() if self.monitor.view_mode.currentIndex() else ()
                    self.monitor.apply(rows, frames)
                if showing_monitor:
                    self.monitor.update_transmit(*self.session.transmit_snapshot())
        if self.tabs.currentWidget() is self.wave:
            if self.ticks % 6 == 1:
                self.wave.update_steady(self.session.steady_snapshot() if self.online else {}, self.online)
            self.wave.refresh()
        if self.exit_pending and self.session_finished:
            self.close()

    def _events(self):
        for _ in range(128):
            try:
                event = self.session.events.get_nowait()
            except Empty:
                return
            match event[0]:
                case "connected":
                    if not self.session.stop_requested.is_set():
                        self.online = True
                        self.statusBar().clearMessage()
                        self.parameters.connection(True)
                        self.set_state("模拟已连接" if self.mode == "sim" else "PCAN 已连接", "success")
                        self.controls()
                case "error":
                    self.statusBar().showMessage(f"通信错误：{event[1]}")
                    if self.flash.busy and not self.online:
                        self.flash.finish(False, event[1])
                        self.controls()
                case "driver":
                    if event[1]:
                        self.statusBar().showMessage(event[1])
                    else:
                        self.statusBar().clearMessage()
                case "capture":
                    self.wave.analysis.reset_fft()
                    self.wave.capture_state(self.online, event[1])
                case "recording":
                    _, kind, path, error = event
                    if self.recording_paths.get(kind) == path:
                        self._set_record_button(kind, False)
                    self.statusBar().showMessage(f"记录失败 · {error}" if error else f"已保存记录 · {path}", 7000)
                case "flash_progress":
                    self.flash.progress_update(*event[1:])
                case "flash_finished":
                    self.flash.finish(*event[1:])
                    self.controls()
                case "disconnected":
                    self.session.join()
                    self.session_finished = True
                    self.online = False
                    if self.parameters.model.busy:
                        self.parameters.event_update(("aborted", self.parameters.progress.value(),
                                                      self.parameters.progress.maximum(),
                                                      (), "连接已断开", None))
                    self.parameters.connection(False)
                    if self.flash.busy:
                        self.flash.finish(False, "PCAN 已断开，烧录未完成。")
                    self.set_state("通信中断" if self.session.last_error and not
                                   self.session.stop_requested.is_set() else "未连接",
                                   "warning" if self.session.last_error and not
                                   self.session.stop_requested.is_set() else "muted")
                    self.controls()
                case _:
                    self.parameters.event_update(event)

    def closeEvent(self, event):
        if not self.timer.isActive():
            event.accept()
            return
        if self.flash.busy or getattr(self, "_preflight_thread", None) is not None:
            self.statusBar().showMessage("固件操作正在进行，请等待结果。")
            event.ignore()
            return
        if not self.session_finished:
            self.exit_pending = True
            self.session.stop_requested.set()
            event.ignore()
        else:
            if any(item is not None and item.is_alive()
                   for item in (self.export_thread, self.replay_thread, self.wave.analysis.fft_worker)):
                self.exit_pending = True
                event.ignore()
                return
            self.monitor._end_replay()
            self.settings.setValue("window/geometry", self.saveGeometry())
            self.settings.setValue("window/page", self._saved_pages.index(self.tabs.currentWidget()))
            self.settings.setValue("connection/channel", self.channel.currentText())
            self.settings.setValue("connection/bitrate", self.bitrate.currentData())
            self.settings.setValue("connection/mode", self.mode)
            self.wave.save_last_workspace()
            self._store_parameter_table()
            for name, splitter in self._splitters():
                self.settings.setValue(f"window/{name}", splitter.saveState())
            self._sync_settings()
            self.timer.stop()
            self.wave.close_charts()
            event.accept()

