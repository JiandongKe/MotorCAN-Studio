"""Real-time PySide6 waveform page."""
from collections import Counter
from dataclasses import replace
import json
from math import isfinite, ulp
from pathlib import Path
from time import monotonic

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, QPointF, QSettings, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QColorDialog, QComboBox, QFrame, QGroupBox, QHBoxLayout, QHeaderView,
    QInputDialog, QLabel, QLineEdit, QMenu, QPushButton, QScrollArea, QSizePolicy, QSplitter, QStackedLayout,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget, QDialog, QDialogButtonBox, QFormLayout, QSpinBox, QStyle,
)

from .analysis_panel import AnalysisPanel
from .config import MAX_PLOT_GROUPS, load_signals, write_json
from .motor_control import MotorControlPanel
from .protocol import STEADY_IDS, STEADY_OFFSETS, STEADY_PERIOD
from .theme import CHART_THEMES, chart_curve_color, style_chart_axes
from .wave_measure import MeasurementPanel, PlotMeasurement, SamplePoint, nearest_trace_sample


class ScopeViewBox(pg.ViewBox):
    def __init__(self):
        super().__init__()
        self.drag_axes = (False, False)
        self.y_wheel_until = 0.0
        self.measure_hit = self.measure_move = None
        self.measure_marker = None

    def mouseDragEvent(self, event, axis=None):
        if axis is None and event.button() == Qt.MouseButton.LeftButton and self.measure_hit is not None:
            if event.isStart():
                self.measure_marker = self.measure_hit(event.buttonDownScenePos())
            if self.measure_marker is not None:
                self.measure_move(self.measure_marker, event.scenePos())
                event.accept()
                if event.isFinish():
                    self.measure_marker = None
                return
        x, y = self.mouseEnabled()
        self.drag_axes = (x and axis != 1, y and axis != 0)
        try:
            super().mouseDragEvent(event, axis)
        finally:
            if event.isFinish():
                self.drag_axes = (False, False)

    def wheelEvent(self, event, axis=None):
        if self.mouseEnabled()[1] and axis != 0:
            # Consecutive wheel events form one gesture even on a mouse without scroll phases.
            self.y_wheel_until = monotonic() + 0.15
        super().wheelEvent(event, axis)

    def updateScaleBox(self, start, end):
        x, y = self.mouseEnabled()
        start = QPointF(start.x() if x else 0, start.y() if y else 0)
        end = QPointF(end.x() if x else self.width(), end.y() if y else self.height())
        super().updateScaleBox(start, end)

    def showAxRect(self, rect, **kwargs):
        x, y = self.mouseEnabled()
        if x and y:
            super().showAxRect(rect, **kwargs)
            return
        rect = rect.normalized()
        self.setRange(xRange=(rect.left(), rect.right()) if x else None,
                      yRange=(rect.top(), rect.bottom()) if y else None, **kwargs)
        self.sigRangeChangedManually.emit([x, y])


class WavePage(QWidget):
    capture_requested = Signal(bool)
    clear_requested = Signal()
    record_requested = Signal(bool)
    export_requested = Signal()
    replay_requested = Signal()
    status_message = Signal(str)

    def __init__(self, theme="dark", settings=None):
        super().__init__()
        self.theme = theme
        self.settings = settings
        self.appearance_mode = "sim"
        self.appearance = {}
        self.workspace_error = ""
        self.signals = ()
        self.signal_by_id = {}
        self.store = None
        self.capturing = False
        self.origin = monotonic()
        self.count = 0
        self.plots, self.curves, self.cursor_lines, self.measurements = {}, {}, {}, {}
        self.measurement_points = []
        self.measurement_group = None
        self.measurement_overlay = self.measurement_readout = None
        self.following = {}
        self.waiting_for_edge = set()
        self.x_ranges = {}
        self.open_groups = set()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 4)
        layout.setSpacing(5)
        signal_box = QGroupBox(objectName="waveSignals")
        toolbar = QVBoxLayout(signal_box)
        toolbar.setContentsMargins(8, 8, 8, 8)
        toolbar.setSpacing(4)
        toolbar.addWidget(QLabel("信号", objectName="waveHeading"))
        self.capture = QPushButton(objectName="waveCapture")
        self.capture.clicked.connect(lambda: self.capture_requested.emit(not self.capturing))
        self.clear = QPushButton("清空")
        self.clear.clicked.connect(self.clear_requested)
        self.mouse_modes = QButtonGroup(self)
        self.mouse_modes.setExclusive(False)
        for mode, label, hint in (
            (1, "框选放大", "拖出矩形以放大该范围"),
            (2, "放大 X", "框选或滚轮缩放，只调整时间轴"),
            (3, "放大 Y", "框选或滚轮缩放，只调整纵轴"),
        ):
            button = QPushButton(label, checkable=True, objectName="plotMode", toolTip=hint)
            self.mouse_modes.addButton(button, mode)
        self.mouse_modes.idClicked.connect(self._select_zoom)
        self.fit_y = QPushButton("适应 Y 轴", toolTip="按当前横轴范围内的曲线幅值调整纵轴")
        self.fit_y.clicked.connect(self._fit_y)
        self.fit = QPushButton("全部数据", toolTip="显示全部缓存的时间范围")
        self.fit.clicked.connect(self.show_all_data)
        self.live_view = QPushButton("实时视图", toolTip="按显示时间查看最新的波形数据")
        self.live_view.clicked.connect(self._show_live_view)
        self.cursor_button = QPushButton("十字游标", checkable=True, checked=True, objectName="plotCursor")
        self.cursor_button.toggled.connect(self._clear_cursor)
        self.link_x = QPushButton("X 轴联动", checkable=True, checked=True, objectName="plotLink")
        self.link_x.toggled.connect(self._link_plots)
        self.group_filter = QComboBox()
        self.group_filter.currentIndexChanged.connect(self._filter_signals)
        self.window = QComboBox(accessibleName="显示时间")
        for seconds in (1, 5, 10, 30, 60):
            self.window.addItem(f"显示时间 {seconds}s", seconds)
        self.window.setCurrentIndex(2)
        self.window.currentIndexChanged.connect(self._window_changed)
        self.select_all = QPushButton("全选")
        self.deselect_all = QPushButton("取消全选")
        self.select_all.clicked.connect(lambda: self._check_signals(True))
        self.deselect_all.clicked.connect(lambda: self._check_signals(False))
        for controls in (
            (self.capture, self.clear),
            self.mouse_modes.buttons(),
            (self.fit_y, self.fit, self.live_view),
            (self.cursor_button, self.link_x),
            (self.group_filter, self.window),
            (self.select_all, self.deselect_all),
        ):
            row = QHBoxLayout()
            row.setSpacing(4)
            for control in controls:
                control.setFixedHeight(29)
                row.addWidget(control, 1)
            toolbar.addLayout(row)
        self.cursor = QLabel()
        self.cursor.setTextFormat(Qt.TextFormat.PlainText)
        self.cursor.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.cursor.setObjectName("muted")
        splitter = QSplitter()
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["信号", "颜色", "绘图区", "实时值"])
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.setColumnWidth(1, 42)
        self.tree.setColumnWidth(2, 57)
        self.tree.setColumnWidth(3, 88)
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setMinimumWidth(235)
        self.tree.itemChanged.connect(self._visibility)
        self.tree.itemDoubleClicked.connect(self._rename_signal)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._signal_menu)
        self.analysis = AnalysisPanel()
        self.analysis_timer = QTimer(self, interval=200, singleShot=True)
        self.analysis_timer.timeout.connect(self._refresh_analysis)
        self.analysis.changed.connect(self._refresh_analysis)
        self.analysis.fft_requested.connect(self._calculate_fft)
        self.tree.currentItemChanged.connect(self._select_analysis)
        toolbar.addWidget(self.tree, 1)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(5)
        left_layout.addWidget(signal_box, 1)
        self.measurement_panel = MeasurementPanel()
        self.measurement_panel.clear.clicked.connect(self._clear_measurement)
        left_layout.addWidget(self.measurement_panel)
        left_scroll = QScrollArea()
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        left_scroll.setWidgetResizable(True)
        left_scroll.setWidget(left)
        left_scroll.setMinimumWidth(left.minimumSizeHint().width() + left_scroll.verticalScrollBar().sizeHint().width())

        metrics = QHBoxLayout()
        self.metric_cards = []
        self.metric_settings = []
        self.steady_frames = {}
        self.steady_online = False
        for index in range(len(STEADY_IDS) * len(STEADY_OFFSETS)):
            prefix = f"steady/{index}"
            default_name = f"上传值 {index + 1}"
            name_text = settings.value(f"{prefix}/name", default_name, type=str) if settings else default_name
            factor = settings.value(f"{prefix}/factor", 1, type=int) if settings else 1
            unit = settings.value(f"{prefix}/unit", "", type=str) if settings else ""
            self.metric_settings.append((name_text, max(1, min(1_000_000_000, factor)), unit))
            card = QFrame(objectName="metric")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(12, 5, 12, 5)
            card_layout.setSpacing(1)
            card.setProperty("steadyIndex", index)
            card.installEventFilter(self)
            card.setAccessibleName(name_text)
            name = QLabel(name_text, objectName="muted")
            value = QLabel("—", objectName="metricValue")
            for label in (name, value):
                label.setTextFormat(Qt.TextFormat.PlainText)
                label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                card_layout.addWidget(label)
            metrics.addWidget(card, 1)
            self.metric_cards.append((card, name, value))
        self.workspace_actions = QWidget()
        workspace = QHBoxLayout(self.workspace_actions)
        workspace.setContentsMargins(0, 0, 4, 0)
        workspace.setSpacing(6)
        self.save_current = QPushButton("保存当前")
        self.save_current.clicked.connect(self.save_workspace)
        workspace.addWidget(self.save_current)
        self.panel_buttons = []
        for text in ("信号", "分析"):
            button = QPushButton(text, checkable=True, checked=True)
            workspace.addWidget(button)
            self.panel_buttons.append(button)
        self.record = QPushButton("记录 CSV", checkable=True)
        self.record.toggled.connect(self.record_requested)
        workspace.addWidget(self.record)
        export = QPushButton("导出波形")
        export.clicked.connect(self.export_requested)
        self.replay = QPushButton("离线波形")
        self.replay.clicked.connect(self.replay_requested)
        workspace.addWidget(export)
        workspace.addWidget(self.replay)
        self.chart = pg.GraphicsLayoutWidget()
        self.chart.scene().sigMouseClicked.connect(self._measure_click)
        self.plot_panel = QStackedLayout()
        plot_container = QWidget()
        plot_container.setLayout(self.plot_panel)
        self.plot_panel.addWidget(self.chart)
        self.empty_plot = QLabel(alignment=Qt.AlignmentFlag.AlignCenter, objectName="muted")
        self.plot_panel.addWidget(self.empty_plot)
        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(5)
        self.motor = MotorControlPanel()
        self.motor.status_message.connect(self.status_message)
        side_layout.addWidget(self.motor)
        side_layout.addWidget(self.analysis)
        side_layout.addWidget(self.analysis.fft_panel, 1)
        side_layout.addStretch()
        splitter.addWidget(left_scroll)
        splitter.addWidget(plot_container)
        side_scroll = QScrollArea()
        # Keep mouse clicks on the stop button from committing the adjacent speed editor.
        side_scroll.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        side_scroll.setFrameShape(QFrame.Shape.NoFrame)
        side_scroll.setWidgetResizable(True)
        side_scroll.setMinimumWidth(max(widget.minimumSizeHint().width() for widget in
                                        (self.motor, self.analysis, self.analysis.fft_panel))
                                    + side_scroll.verticalScrollBar().sizeHint().width())
        side_scroll.setWidget(side)
        splitter.addWidget(side_scroll)
        splitter.setChildrenCollapsible(False)
        splitter.setSizes([340, 790, 350])
        splitter.setStretchFactor(1, 1)
        self.splitter = splitter
        for button, panel in zip(self.panel_buttons, (left_scroll, side_scroll)):
            button.toggled.connect(panel.setVisible)
        layout.addLayout(metrics)
        layout.addWidget(splitter, 1)
        self.apply((), None)
        self.capture_state(False, False)
        self.update_steady({}, False)

    def signal_snapshot(self):
        return tuple(replace(signal, visible=self.items[key].checkState(0) == Qt.CheckState.Checked)
                     for key, signal in self.signal_by_id.items())

    def capture_state(self, available, active, *, pending=False):
        changed = self.capturing != active
        self.capturing = active
        self.capture.setEnabled(available and not pending)
        self.capture.setText("停止" if active else "开始")
        icon = QStyle.StandardPixmap.SP_MediaStop if active else QStyle.StandardPixmap.SP_MediaPlay
        self.capture.setIcon(self.style().standardIcon(icon))
        self.record.setEnabled(available)
        if changed:
            if active:
                self._select_zoom(-1)
                self._follow_live()
            else:
                self.waiting_for_edge.clear()
                for group in self.plots:
                    self.following[group] = False
            self._redraw()
            self._refresh_analysis()
        self._update_signal_values()

    def _filter_signals(self, *_):
        group = self.group_filter.currentData()
        for key, signal in self.signal_by_id.items():
            self.items[key].setHidden(group is not None and group != (signal.can_id, signal.extended))

    def _update_signal_values(self):
        latest = self.store.latest() if self.store is not None else {}
        with QSignalBlocker(self.tree):
            for key, signal in self.signal_by_id.items():
                sample = latest.get(key)
                if sample is None:
                    label = "等待数据" if self.capturing else "—"
                elif not sample[2]:
                    label = "无效"
                elif self.capturing and monotonic() - sample[0] > 1:
                    label = "超时"
                else:
                    label = f"{sample[1] * signal.scale:.5g} {signal.unit}".rstrip()
                self.items[key].setText(3, label)

    def update_steady(self, frames, online):
        self.steady_frames, self.steady_online = frames, online
        now = monotonic()
        for index, (card, name, value) in enumerate(self.metric_cards):
            title, factor, unit = self.metric_settings[index]
            frame_index, field = divmod(index, len(STEADY_OFFSETS))
            identifier = STEADY_IDS[frame_index]
            sample = frames.get(identifier)
            raw = None
            if not online or sample is None:
                reading = "—"
            elif now - sample[0] > 10 * STEADY_PERIOD:
                reading = "超时"
            elif sample[1] is None:
                reading = "无效"
            else:
                raw = sample[1][field]
                reading = f"{raw / factor:.9g} {unit}".rstrip()
            name.setText(title)
            value.setText(reading)
            source = f"0x{identifier:03X} · 字节 {STEADY_OFFSETS[field]} · INT16"
            card.setToolTip(f"{title} · {source}" + (f" · 原始值 {raw}" if raw is not None else "")
                            + "\n双击设置名称、扩大倍数和单位")

    def eventFilter(self, watched, event):
        index = watched.property("steadyIndex")
        if index is not None and event.type() == QEvent.Type.MouseButtonDblClick:
            if event.button() == Qt.MouseButton.LeftButton:
                self.edit_steady(index)
                return True
        return super().eventFilter(watched, event)

    def edit_steady(self, index):
        name, factor, unit = self.metric_settings[index]
        dialog = QDialog(self)
        dialog.setWindowTitle(f"设置上传值 {index + 1}")
        form = QFormLayout(dialog)
        name_field = QLineEdit(name)
        name_field.setMaxLength(40)
        factor_field = QSpinBox()
        factor_field.setRange(1, 1_000_000_000)
        factor_field.setValue(factor)
        unit_field = QLineEdit(unit, placeholderText="留空时只显示数值")
        unit_field.setMaxLength(16)
        form.addRow("名称", name_field)
        form.addRow("扩大倍数", factor_field)
        form.addRow("单位", unit_field)
        form.addRow(QLabel("显示值 = 上传的 INT16 原始值 ÷ 扩大倍数"))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        name_field.selectAll()
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        name = name_field.text().strip() or f"上传值 {index + 1}"
        factor, unit = factor_field.value(), unit_field.text().strip()
        self.metric_settings[index] = name, factor, unit
        self.metric_cards[index][0].setAccessibleName(name)
        if self.settings is not None:
            prefix = f"steady/{index}"
            self.settings.setValue(f"{prefix}/name", name)
            self.settings.setValue(f"{prefix}/factor", factor)
            self.settings.setValue(f"{prefix}/unit", unit)
            self.settings.sync()
        self.update_steady(self.steady_frames, self.steady_online)

    def _link_plots(self, *_):
        if self.link_x.isChecked() and self.open_groups:
            master = min(self.open_groups)
            self._sync_x(master)
            self._redraw()

    def _sync_x(self, source):
        bounds = tuple(self.plots[source].vb.targetRange()[0])
        for group in self.open_groups - {source}:
            self.following[group] = self.following[source]
            if source in self.waiting_for_edge:
                self.waiting_for_edge.add(group)
            else:
                self.waiting_for_edge.discard(group)
            self._set_x_range(group, bounds)

    def _set_x_range(self, group, bounds):
        plot = self.plots[group]
        if tuple(plot.vb.targetRange()[0]) != bounds:
            plot.setXRange(*bounds, padding=0)
        self.x_ranges[group] = tuple(plot.vb.targetRange()[0])

    def save_workspace(self):
        if self.settings is not None:
            self.save_last_workspace()
            self._sync_settings("已保存工作区")

    def _sync_settings(self, success=""):
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            self.status_message.emit("用户配置保存失败，请检查磁盘和目录权限。")
        elif success:
            self.status_message.emit(success)

    def _write_workspace(self, key):
        if self.settings is None:
            return
        try:
            previous = self._workspace(self.settings.value(key, "{}"))
        except (TypeError, ValueError):
            previous = None
        if previous is not None:
            self.settings.setValue(f"{key}_backup", json.dumps(previous))
        channels = previous["signals"].copy() if previous else {}
        channels.update({key: [self.signal_by_id[key].plot, item.checkState(0) == Qt.CheckState.Checked]
                         for key, item in self.items.items()})
        config = {"linked": self.link_x.isChecked(), "signals": channels}
        self.settings.setValue(key, json.dumps(config))

    def save_last_workspace(self):
        if self.settings is None or getattr(self, "offline", False):
            return
        self._write_workspace(f"{self.appearance_mode}/last_layout")
        self.settings.setValue("wave/panels", "".join("1" if button.isChecked() else "0"
                                                     for button in self.panel_buttons))

    def load_last_workspace(self):
        self.workspace_error = ""
        for button, active in zip(self.panel_buttons, self.settings.value("wave/panels", "11", type=str)):
            button.setChecked(active == "1")
        key = f"{self.appearance_mode}/last_layout"
        if not self.settings.contains(key):
            key = f"workspace/{self.appearance_mode}/0"
        self._read_workspace(key)

    def _workspace(self, raw):
        config = json.loads(raw)
        if config == {}:
            return None
        if (not isinstance(config, dict) or type(config.get("linked")) is not bool
                or not isinstance(config.get("signals"), dict)):
            raise ValueError("布局或信号字段结构无效")
        for key, pair in config["signals"].items():
            if (not key or not isinstance(pair, list) or len(pair) != 2 or type(pair[0]) is not int
                    or not 1 <= pair[0] <= 4 or type(pair[1]) is not bool):
                raise ValueError(f"信号 {key} 的布局或可见性无效")
            pair[0] = min(pair[0], MAX_PLOT_GROUPS)
        return config

    def _read_workspace(self, key):
        if self.settings is None or not self.signals:
            return
        raw = self.settings.value(key, "{}")
        try:
            config = self._workspace(raw)
        except (TypeError, ValueError) as error:
            self.workspace_error = f"工作区损坏，已尝试恢复上一次有效布局。{error}"
            # Keep the corrupt contents when the regular close path saves a valid workspace.
            try:
                archive = Path(self.settings.fileName()).with_name(f"{self.appearance_mode}-workspace-damaged.json")
                if not archive.exists():
                    write_json(archive, {"key": key, "raw": str(raw)})
                config = self._workspace(self.settings.value(f"{key}_backup", "{}"))
            except (OSError, TypeError, ValueError):
                config = None
            if config is None:
                self.workspace_error = f"工作区损坏，已恢复默认布局。{error}"
        if config is None:
            self.link_x.setChecked(True)
            return
        self.link_x.setChecked(config["linked"])
        for key, (plot, visible) in config["signals"].items():
            if key in self.items:
                self.plot_choices[key].setCurrentIndex(plot - 1)
                self.items[key].setCheckState(0, Qt.CheckState.Checked if visible else Qt.CheckState.Unchecked)

    def close_charts(self):
        self.analysis_timer.stop()
        self.mouse_proxy.disconnect()
        self.chart.scene().sigMouseClicked.disconnect(self._measure_click)
        for plot in self.plots.values():
            plot.vb.sigRangeChangedManually.disconnect()
            plot.vb.close()
            if plot.scene() is not None:
                plot.close()
        self.chart.clear()
        self.chart.close()
        self.analysis.close_spectrum()

    def set_theme(self, key):
        self.theme = key
        self._style_background()

    def _style_background(self):
        key = self.theme
        theme = CHART_THEMES[key]
        self.chart.setBackground(theme["background"])
        self.analysis.set_chart_theme(key)
        for group, plot in self.plots.items():
            style_chart_axes(plot, theme)
            plot.setTitle(f"绘图区 {group}" if len(self.open_groups) > 1 else None, color=theme["text"])
            plot.setLabel("bottom", "主机接收时间（相对）" if self.appearance_mode == "pcan" else "采集起点后时间",
                          units="s", color=theme["text"])
            for line in self.cursor_lines[group]:
                line.setPen(pg.mkPen(theme["axis"], style=Qt.PenStyle.DashLine))
            self.measurements[group].set_theme(key)
        for signal in self.signal_by_id.values():
            self._style_signal(signal)
        self.measurement_panel.set_theme(key)
        self._refresh_measurement()

    def _style_signal(self, signal):
        custom = "color" in self.appearance.get(signal.id, {})
        color = QColor(signal.color) if custom else chart_curve_color(signal.color, self.theme)
        with QSignalBlocker(self.tree):
            self.items[signal.id].setForeground(0, pg.mkBrush(color))
        self.curves[signal.id].setPen(pg.mkPen(color, width=1))
        swatch = self.color_buttons[signal.id]
        swatch.setStyleSheet(f"background: {color.name()}; border: 1px solid palette(mid); padding: 0; min-height: 0;")

    def migrate_appearance(self, builtin_file, user_file):
        scope = self.appearance_mode
        flag = f"{scope}/fixed_wire_v1"
        if self.settings.contains(flag):
            return
        try:
            builtin = load_signals(builtin_file)
        except (OSError, ValueError, TypeError):
            builtin = ()
        try:
            legacy = load_signals(user_file) if user_file and Path(user_file) != builtin_file else builtin
        except (OSError, ValueError):
            legacy = builtin
        self._load_appearance()
        defaults = {}
        known = {signal.id: signal for signal in builtin}
        aliases = {}
        for index, signal in enumerate(legacy):
            target = f"ch{index+1:02}"
            aliases[signal.id] = target
            properties = {}
            original = known.get(signal.id)
            if original != signal:
                for field in ("name", "color", "unit", "scale"):
                    value = getattr(signal, field)
                    if original is None or value != getattr(original, field):
                        properties[field] = value
            properties.update(self.appearance.get(signal.id, {}))
            if properties:
                self.appearance.setdefault(target, properties)
            if original is None or (signal.plot, signal.visible) != (original.plot, original.visible):
                defaults[target] = [signal.plot, signal.visible]
        self.settings.setValue(f"{scope}/wave_appearance", json.dumps(self.appearance, ensure_ascii=False))
        layout_keys = (f"{scope}/last_layout", f"{scope}/last_layout_backup", f"workspace/{scope}/0")
        if defaults and not any(self.settings.contains(key) for key in layout_keys):
            self.settings.setValue(layout_keys[0], json.dumps({"layout": 0, "linked": False, "signals": defaults}))
        for key in layout_keys:
            try:
                document = self._workspace(self.settings.value(key, "{}"))
            except (TypeError, ValueError):
                continue
            if document is not None:
                document["signals"] = {aliases.get(k, k): v for k, v in document["signals"].items()}
                self.settings.setValue(key, json.dumps(document))
        self.settings.setValue(flag, True)
        self._sync_settings()

    def _load_appearance(self):
        if self.settings is None:
            return
        try:
            data = json.loads(self.settings.value(f"{self.appearance_mode}/wave_appearance", "{}"))
        except (TypeError, ValueError):
            data = {}
        self.appearance = {}
        if isinstance(data, dict):
            for key, props in data.items():
                if not isinstance(props, dict):
                    continue
                name, color = props.get("name"), props.get("color")
                values = {}
                if isinstance(name, str) and name.strip():
                    values["name"] = name
                if isinstance(color, str) and len(color) == 7 and color.startswith("#") and QColor(color).isValid():
                    values["color"] = color
                unit, scale = props.get("unit"), props.get("scale")
                if isinstance(unit, str):
                    values["unit"] = unit
                if type(scale) in (float, int):
                    try:
                        if isfinite(scale * 32768.0):
                            values["scale"] = scale
                    except OverflowError:
                        pass
                self.appearance[key] = values

    def _save_appearance(self, key, **values):
        self.signal_by_id[key] = replace(self.signal_by_id[key], **values)
        if self.offline:
            return
        self.appearance.setdefault(key, {}).update(values)
        if self.settings is not None:
            self.settings.setValue(f"{self.appearance_mode}/wave_appearance", json.dumps(self.appearance, ensure_ascii=False))
            self._sync_settings()

    def _rename_signal(self, item, column):
        if column != 0:
            return
        key = item.data(0, Qt.ItemDataRole.UserRole)
        signal = self.signal_by_id[key]
        name, accepted = QInputDialog.getText(self, "修改曲线名称", "名称", text=signal.name)
        name = name.strip()
        if accepted and name and name != signal.name:
            self._save_appearance(key, name=name)
            with QSignalBlocker(self.tree):
                item.setText(0, name)
            index = self.analysis.channel.findData(key)
            if index >= 0:
                self.analysis.channel.setItemText(index, f"{name} · {signal.unit}" if signal.unit else name)
            self._refresh_measurement()

    def _signal_menu(self, at):
        item = self.tree.itemAt(at)
        if item is None:
            return
        key = item.data(0, Qt.ItemDataRole.UserRole)
        menu = QMenu(self.tree)
        appearance = menu.addAction("设置单位和缩放系数…")
        reset = menu.addAction("恢复此通道默认外观")
        chosen = menu.exec(self.tree.viewport().mapToGlobal(at))
        if chosen == appearance:
            signal = self.signal_by_id[key]
            dialog = QDialog(self)
            dialog.setWindowTitle(f"{signal.name} · 单位与缩放")
            form = QFormLayout(dialog)
            unit = QLineEdit(signal.unit)
            scale = QLineEdit(str(signal.scale))
            form.addRow("显示单位", unit)
            form.addRow("工程值 = 原始值 ×", scale)
            error = QLabel()
            form.addRow(error)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
            form.addRow(buttons)
            def accept():
                try:
                    factor = float(scale.text())
                    if not isfinite(factor * 32768):
                        raise ValueError
                except ValueError:
                    error.setText("请输入可用于 INT16 的有限缩放系数")
                    return
                self._save_appearance(key, unit=unit.text().strip(), scale=factor)
                dialog.accept()
            buttons.accepted.connect(accept)
            buttons.rejected.connect(dialog.reject)
            dialog.exec()
        elif chosen == reset:
            original = next(signal for signal in self.signals if signal.id == key)
            current = self.signal_by_id[key]
            self.signal_by_id[key] = replace(current, name=original.name, color=original.color, unit="", scale=1.0)
            if not self.offline:
                self.appearance.pop(key, None)
                self.settings.setValue(f"{self.appearance_mode}/wave_appearance",
                                       json.dumps(self.appearance, ensure_ascii=False))
                self._sync_settings()
            self.plot_choices[key].setCurrentIndex(original.plot - 1)
            item.setCheckState(0, Qt.CheckState.Checked)
            with QSignalBlocker(self.tree):
                item.setText(0, original.name)
            self._style_signal(self.signal_by_id[key])
            self.save_last_workspace()
        if chosen in (appearance, reset):
            self._receive_visibility()
            self._update_signal_values()

    def _choose_color(self, key):
        current = self.curves[key].opts["pen"].color()
        color = QColorDialog.getColor(current, self, "选择曲线颜色")
        if color.isValid():
            self._save_appearance(key, color=color.name())
            self._style_signal(self.signal_by_id[key])
            self._refresh_measurement()

    def _receive_visibility(self, *_):
        available = tuple(self.signal_by_id.values())
        for signal in available:
            self.curves[signal.id].setVisible(self.items[signal.id].checkState(0) == Qt.CheckState.Checked)
        self.select_all.setEnabled(bool(available))
        self.deselect_all.setEnabled(bool(available))
        self._filter_signals()
        self.analysis.set_signals(available)
        self._sync_plot_groups()
        self._clear_cursor()
        self._redraw()
        self._queue_analysis()

    def apply(self, signals, store, *, origin=None, offline=False):
        self.offline = offline
        self.analysis.reset_fft()
        self._clear_measurement()
        self.waiting_for_edge.clear()
        self.clear.setEnabled(store is not None)
        if signals and signals == self.signals and origin is None:
            self.store = store
            self.origin = monotonic()
            for group in self.plots:
                self.following[group] = self.capturing
            if self.capturing:
                self._follow_live()
            self.clear_view()
            return
        previous_signals = self.signal_by_id
        previous = previous_signals if origin is not None and not offline else {}
        self.signals, self.store = signals, store
        self._load_appearance()
        self.signal_by_id = {item.id: replace(item, plot=previous[item.id].plot if item.id in previous else item.plot,
                                               **({} if offline else self.appearance.get(item.id, {}))) for item in signals}
        self.origin = monotonic() if origin is None else origin
        for key, curve in self.curves.items():
            self.plots[previous_signals[key].plot].removeItem(curve)
        for group in self.plots:
            self.following[group] = self.capturing
        self.tree.blockSignals(True)
        self.tree.clear()
        self.items, self.curves = {}, {}
        self.cursor_cache, self.plot_choices, self.color_buttons = {}, {}, {}
        for signal in self.signal_by_id.values():
            item = QTreeWidgetItem([signal.name, "", ""])
            item.setData(0, Qt.ItemDataRole.UserRole, signal.id)
            item.setToolTip(0, f"{signal.id} / CAN ID 0x{signal.can_id:03X} / 字节 {signal.offset}–{signal.offset + 1}")
            self.tree.addTopLevelItem(item)
            item.setCheckState(0, Qt.CheckState.Checked if signal.visible else Qt.CheckState.Unchecked)
            self.items[signal.id] = item
            swatch = QPushButton(toolTip="点击修改曲线颜色", accessibleName="曲线颜色")
            swatch.setFixedSize(16, 16)
            swatch.clicked.connect(lambda checked=False, key=signal.id: self._choose_color(key))
            color_cell = QWidget()
            color_layout = QHBoxLayout(color_cell)
            color_layout.setContentsMargins(0, 0, 0, 0)
            color_layout.addWidget(swatch, alignment=Qt.AlignmentFlag.AlignCenter)
            self.tree.setItemWidget(item, 1, color_cell)
            self.color_buttons[signal.id] = swatch
            choice = QComboBox()
            for group in range(1, MAX_PLOT_GROUPS + 1):
                choice.addItem(str(group), group)
            choice.setCurrentIndex(signal.plot - 1)
            choice.currentIndexChanged.connect(lambda index, key=signal.id: self._move_signal(key, index + 1))
            self.tree.setItemWidget(item, 2, choice)
            self.plot_choices[signal.id] = choice
            if signal.plot not in self.plots:
                self._create_plot(signal.plot)
            curve = self.plots[signal.plot].plot(connect="finite")
            curve.setVisible(signal.visible)
            self.curves[signal.id] = curve
        self.tree.blockSignals(False)
        with QSignalBlocker(self.group_filter):
            self.group_filter.clear()
            self.group_filter.addItem("全部 CAN ID", None)
            for identifier, extended in sorted({(item.can_id, item.extended) for item in signals}):
                self.group_filter.addItem(f"0x{identifier:X} {'扩展' if extended else '标准'}", (identifier, extended))
        if not hasattr(self, "mouse_proxy"):
            self.mouse_proxy = pg.SignalProxy(self.chart.scene().sigMouseMoved,
                                               rateLimit=30, slot=self._point)
        self._style_background()
        self._apply_mouse_mode()
        if self.capturing:
            self._follow_live()
        self._receive_visibility()
        self._update_signal_values()
        self._refresh_analysis()

    def _create_plot(self, group):
        plot = pg.PlotItem(viewBox=ScopeViewBox(), enableMenu=False)
        plot.showGrid(x=True, y=True, alpha=0.21)
        plot.hideButtons()
        plot.setRange(xRange=(0, self._window()), yRange=(-10, 10), padding=0)
        plot.vb.sigRangeChangedManually.connect(lambda changed: self._manual_range(group, changed))
        plot.vb.sigXRangeChanged.connect(lambda *_: self._analysis_range_changed(group))
        self.plots[group] = plot
        self.following[group] = self.capturing
        self.x_ranges[group] = tuple(plot.vb.targetRange()[0])
        self.measurements[group] = PlotMeasurement(plot)
        plot.vb.measure_hit = self.measurements[group].marker_at
        plot.vb.measure_move = lambda index, position: self._drag_measurement(group, index, position)
        plot.vb.sigRangeChanged.connect(lambda *_: self._measurement_range_changed(group))
        plot.vb.sigResized.connect(lambda *_: self._measurement_range_changed(group))
        lines = (pg.InfiniteLine(angle=90), pg.InfiniteLine(angle=0))
        for line in lines:
            plot.addItem(line, ignoreBounds=True)
            line.hide()
        self.cursor_lines[group] = lines

    def _move_signal(self, key, group):
        signal = self.signal_by_id[key]
        if signal.plot == group or not 1 <= group <= MAX_PLOT_GROUPS:
            return
        if group not in self.plots:
            self._create_plot(group)
            self._style_background()
            self._apply_mouse_mode()
        curve = self.curves[key]
        self.plots[signal.plot].removeItem(curve)
        self.plots[group].addItem(curve)
        self.signal_by_id[key] = replace(signal, plot=group)
        self.cursor_cache.pop(key, None)
        self._sync_plot_groups()
        self._redraw()
        self._queue_analysis()

    def _sync_plot_groups(self):
        groups = {signal.plot for key, signal in self.signal_by_id.items() if self.curves[key].isVisible()}
        previous = self.open_groups
        if groups == previous and groups:
            return
        self.open_groups = groups
        self.chart.clear()
        for row, group in enumerate(sorted(groups)):
            plot = self.plots[group]
            plot.setTitle(f"绘图区 {group}" if len(groups) > 1 else None, color=CHART_THEMES[self.theme]["text"])
            self.chart.addItem(plot, row=row, col=0)
        if groups and self.link_x.isChecked():
            self._sync_x(min(groups & previous or groups))
        self.empty_plot.setText("请勾选要显示的信号" if self.signals else "尚未配置波形信号")
        self.plot_panel.setCurrentWidget(self.chart if groups else self.empty_plot)
        self.fit_y.setEnabled(bool(groups))
        self.fit.setEnabled(bool(groups))
        self.live_view.setEnabled(bool(groups))
        self._clear_cursor()

    def _select_zoom(self, mode):
        # 允许取消当前缩放按钮，同时保证最多只有一个缩放模式生效。
        for button in self.mouse_modes.buttons():
            if self.mouse_modes.id(button) != mode:
                button.setChecked(False)
        self._apply_mouse_mode()

    def _apply_mouse_mode(self):
        mode = self.mouse_modes.checkedId()
        for plot in self.plots.values():
            plot.vb.setMouseMode(pg.ViewBox.PanMode if mode == -1 else pg.ViewBox.RectMode)
            plot.vb.setMouseEnabled(x=mode != 3, y=mode != 2)

    def _manual_range(self, group, changed):
        if group in self.open_groups and changed[0]:
            bounds = tuple(self.plots[group].vb.targetRange()[0])
            if bounds != self.x_ranges[group]:
                self.x_ranges[group] = bounds
                self.following[group] = False
                latest = self.store.valid_end_time() if self.store is not None else None
                if self.capturing and (latest is None or latest - self.origin <= bounds[1]):
                    self.waiting_for_edge.add(group)
                else:
                    self.waiting_for_edge.discard(group)
                if self.link_x.isChecked():
                    self._sync_x(group)
        if not self.capturing:
            self._redraw()

    def show_all_data(self):
        self._select_zoom(-1)
        if self.store is None or not self.open_groups:
            return
        start, end = self.store.time_bounds()
        if end is not None:
            left = start - self.origin
            right = max(left + 0.02, end - self.origin)
            for group in self.open_groups:
                self.following[group] = False
                self.waiting_for_edge.discard(group)
                self._set_x_range(group, (left, right))
        self._redraw()

    def _fit_y(self):
        self._select_zoom(-1)
        keys = self._visible()
        if self.store is None or not keys:
            return
        samples = self.store.snapshot(keys=keys)
        for group in self.open_groups:
            plot = self.plots[group]
            left, right = (value + self.origin for value in plot.viewRange()[0])
            values = [self._values_in_view(samples[key], left, right) * self.signal_by_id[key].scale for key in keys
                      if self.signal_by_id[key].plot == group and key in samples and len(samples[key])]
            values = [data[np.isfinite(data)] for data in values]
            ranges = [(float(data.min()), float(data.max())) for data in values if len(data)]
            if ranges:
                low = min(bounds[0] for bounds in ranges)
                high = max(bounds[1] for bounds in ranges)
                margin = (high - low) * 0.05 if high > low else max(0.001, abs(low) * 0.01)
                if isfinite(low - margin) and isfinite(high + margin):
                    plot.setYRange(low - margin, high + margin, padding=0)

    @staticmethod
    def _values_in_view(data, left, right):
        t, y = data["time"], data["value"]
        y = np.where(data["missing"], np.nan, y)
        if np.any(t[1:] < t[:-1]):
            order = np.argsort(t, kind="stable")
            t, y = t[order], y[order]
        first = int(np.searchsorted(t, left))
        stop = int(np.searchsorted(t, right, side="right"))
        visible = y[first:stop]
        if not np.isfinite(visible).any():
            return visible[:0]
        # Include intersections of a line segment and the view borders.
        edges = [float(np.interp(at, t[index - 1:index + 1], y[index - 1:index + 1]))
                 for at, index in ((left, first), (right, stop))
                 if 0 < index < len(t) and t[index - 1] < at < t[index]]
        values = np.concatenate((visible, edges))
        return values[np.isfinite(values)]

    def _reset_view(self):
        self._select_zoom(-1)
        if self.capturing:
            self._follow_live()
        self._redraw()

    def _show_live_view(self):
        self._select_zoom(-1)
        self._follow_live()
        self._redraw(expand_y=self.open_groups)

    def _follow_live(self):
        self.waiting_for_edge.clear()
        seconds = self._window()
        end = self.store.valid_end_time() if self.store is not None else None
        if end is None and not self.capturing:
            return
        right = max(seconds, end - self.origin) if end is not None else seconds
        for group in self.plots:
            self.following[group] = self.capturing
            self._set_x_range(group, (right - seconds, right))

    def _clear_cursor(self, *_):
        for lines in self.cursor_lines.values():
            for line in lines:
                line.hide()
        self.cursor.clear()
        self.cursor.setToolTip("")

    def _visibility(self, item, column):
        if column == 0:
            key = item.data(0, Qt.ItemDataRole.UserRole)
            if key in self.curves:
                self.curves[key].setVisible(item.checkState(0) == Qt.CheckState.Checked)
                self._sync_plot_groups()
                self._redraw()

    def _check_signals(self, checked):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        with QSignalBlocker(self.tree):
            for key, item in self.items.items():
                if item.isHidden():
                    continue
                item.setCheckState(0, state)
                self.curves[key].setVisible(checked)
        self._sync_plot_groups()
        self._clear_cursor()
        self._redraw()

    def _clear_measurement(self):
        self.measurement_points.clear()
        for plot in self.plots.values():
            plot.vb.measure_marker = None
        self._refresh_measurement()

    def _refresh_measurement(self):
        points = self.measurement_points
        signal = self.signal_by_id.get(points[0].signal) if points else None
        name, color, unit, group = None, None, "", None
        coordinates, valid, times = (), (), ()
        if signal is not None:
            name, unit = signal.name, signal.unit
            curve = self.curves[signal.id]
            color = curve.opts["pen"].color()
            coordinates = tuple((point.time - self.origin, point.value * signal.scale) for point in points)
            valid = self.store.samples_retained(signal.id, [point.identity for point in points])
            times = tuple(point.time for point in points)
            if signal.plot in self.open_groups and curve.isVisible():
                group = signal.plot
        readout = name, color, unit, coordinates, valid, times
        if readout != self.measurement_readout:
            self.measurement_panel.show_points(*readout)
            self.measurement_readout = readout
        overlay = coordinates, valid, times, unit
        if group != self.measurement_group:
            if self.measurement_group is not None:
                self.measurements[self.measurement_group].hide()
            self.measurement_group = group
            self.measurement_overlay = None
        if group is not None and overlay != self.measurement_overlay:
            self.measurement_overlay = overlay
            self._measurement_range_changed(group)

    def _measurement_range_changed(self, group):
        if group == self.measurement_group and self.measurement_overlay is not None:
            self.measurements[group].update(*self.measurement_overlay)

    def _drag_measurement(self, group, index, position):
        if group != self.measurement_group or index >= len(self.measurement_points):
            return
        box = self.plots[group].vb
        left, right = (self.origin + value for value in box.viewRange()[0])
        at = self.origin + box.mapSceneToView(position).x()
        signal = self.measurement_points[index].signal
        sample = self.store.nearest_sample(signal, min(max(left, at), right), left, right)
        if sample is not None:
            self.measurement_points[index] = SamplePoint(signal, *sample)
            self._refresh_measurement()

    def _measure_click(self, event):
        if not event.double() or event.button() != Qt.MouseButton.LeftButton:
            return
        position = event.scenePos()
        for group in self.open_groups:
            box = self.plots[group].vb
            if not box.sceneBoundingRect().contains(position):
                continue
            if self.store is None:
                return
            waiting_for_b = len(self.measurement_points) == 1
            bound = self.measurement_points[0].signal if waiting_for_b else None
            curves = [(key, self.cursor_cache[key]) for key in self._visible() if key in self.cursor_cache
                      and self.signal_by_id[key].plot == group and (bound is None or bound == key)]
            picked = nearest_trace_sample(curves, box, position)
            if picked is None:
                if waiting_for_b:
                    self.status_message.emit("请在 A 点所在曲线上选择 B 点")
                else:
                    self._reset_view()
                event.accept()
                return
            key, time, value = picked
            scale = self.signal_by_id[key].scale
            at = self.origin + time
            tolerance = 2 * max(ulp(self.origin), ulp(at))
            # 光标命中的是绘图降采样前的点，再以缓存的实际样点标识绑定测量。
            sample = self.store.nearest_sample(key, at, at - tolerance, at + tolerance, value / scale if scale else None)
            if sample is not None:
                if not waiting_for_b:
                    self.measurement_points.clear()
                self.measurement_points.append(SamplePoint(key, *sample))
                affected = self.open_groups if self.link_x.isChecked() else (group,)
                for linked_group in affected:
                    self.following[linked_group] = False
                self.waiting_for_edge.difference_update(affected)
                self._refresh_measurement()
            event.accept()
            return

    def _select_analysis(self, current, _previous):
        key = current.data(0, Qt.ItemDataRole.UserRole) if current is not None else None
        self.analysis.select(key)

    def _analysis_view(self):
        signal = self.signal_by_id.get(self.analysis.channel.currentData())
        bounds = None
        if signal is not None and signal.plot in self.open_groups:
            bounds = tuple(self.plots[signal.plot].viewRange()[0])
        return signal, bounds

    def _calculate_fft(self):
        signal, bounds = self._analysis_view()
        if signal is not None and bounds is not None:
            self.analysis.calculate_fft(signal, self._analysis_samples(signal, bounds), bounds)

    def _analysis_samples(self, signal, bounds):
        if signal is None or bounds is None or self.store is None:
            return None
        # 只复制当前通道的原始采样，包括丢点与采集段标记。
        left, right = (self.origin + coordinate for coordinate in bounds)
        data = self.store.snapshot(left, [signal.id], right)[signal.id]
        data["time"] -= self.origin
        return data

    def _analysis_range_changed(self, group):
        signal = self.signal_by_id.get(self.analysis.channel.currentData())
        if signal is not None and signal.plot == group:
            self._queue_analysis()

    def _queue_analysis(self):
        signal, bounds = self._analysis_view()
        self.analysis.set_view(signal, bounds)
        if signal is not None and not self.analysis_timer.isActive():
            self.analysis_timer.start()

    def _refresh_analysis(self):
        self.analysis_timer.stop()
        signal, bounds = self._analysis_view()
        item = self.items.get(signal.id) if signal is not None else None
        if self.tree.currentItem() is not item:
            self.tree.blockSignals(True)
            self.tree.setCurrentItem(item)
            self.tree.blockSignals(False)
        self.analysis.refresh(signal, self._analysis_samples(signal, bounds), bounds)

    def _window_changed(self, *_):
        if self.capturing:
            self._follow_live()
        self._redraw()
        self._refresh_analysis()

    def clear_view(self):
        self.cursor_cache.clear()
        for curve in self.curves.values():
            curve.setData([], [])
        self._clear_measurement()
        self._clear_cursor()
        self.analysis.reset_fft()
        self._update_signal_values()
        self._refresh_analysis()

    def _visible(self):
        return [key for key, curve in self.curves.items()
                if self.signal_by_id[key].plot in self.open_groups and curve.isVisible()]

    def _window(self):
        return self.window.currentData()

    def _advance_x(self, group, latest):
        left, right = self.x_ranges[group]
        resumed = group in self.waiting_for_edge and latest >= right
        if resumed:
            self.waiting_for_edge.discard(group)
            self.following[group] = True
        if self.following[group] and latest > right:
            self._set_x_range(group, (latest - (right - left), latest))
            return True
        return resumed

    def _redraw(self, *, expand_y=()):
        if self.store is None:
            return
        end = self.store.valid_end_time() if self.capturing else None
        if self.capturing and end is not None and self.open_groups:
            latest = end - self.origin
            if self.link_x.isChecked():
                if not any(self.plots[group].vb.drag_axes[0] or self.plots[group].vb.measure_marker is not None
                           for group in self.open_groups):
                    master = min(self.open_groups)
                    if self._advance_x(master, latest):
                        self._sync_x(master)
            else:
                for group in self.open_groups:
                    if not self.plots[group].vb.drag_axes[0] and self.plots[group].vb.measure_marker is None:
                        self._advance_x(group, latest)

        keys = self._visible()
        by_range = {}
        for key in keys:
            view = self.plots[self.signal_by_id[key].plot].viewRange()[0]
            by_range.setdefault(tuple(view), []).append(key)
        samples = {}
        for (left, right), visible in by_range.items():
            samples.update(self.store.snapshot(self.origin + left - 0.01, visible,
                                               self.origin + right + 0.01, display=True))
        self._draw(samples, keys, expand_y=expand_y)
        if self.measurement_points:
            self._refresh_measurement()

    def refresh(self):
        if not self.capturing:
            return
        self.count += 1
        if self.count % 12 == 1:
            self._update_signal_values()
        now = monotonic()
        expand_y = {group for group in self.open_groups if not self.plots[group].vb.drag_axes[1]
                    and self.plots[group].vb.measure_marker is None
                    and now >= self.plots[group].vb.y_wheel_until}
        self._redraw(expand_y=expand_y)
        if self.analysis.channel.currentData() is not None:
            self._queue_analysis()

    def _draw(self, samples, keys, *, expand_y):
        views = {}
        y_extents = {}
        trace_count = Counter(self.signal_by_id[key].plot for key in keys)
        for group in self.open_groups:
            plot = self.plots[group]
            view_x, view_y = plot.viewRange()
            if group in expand_y:
                y_extents[group] = view_y
            # Limit total painted vertices per plot. Each bucket retains its extrema.
            density = max(2, trace_count[group])
            buckets = max(48, min(500, int(plot.vb.width()) // density))
            views[group] = view_x, buckets
        for key in keys:
            data = samples.get(key)
            if data is None or not len(data):
                self.curves[key].setData([], [])
                self.cursor_cache.pop(key, None)
                continue
            signal = self.signal_by_id[key]
            x, y = data["time"] - self.origin, data["value"]
            if signal.scale != 1:
                y = y * signal.scale
            if len(x) > 1 and np.any(x[1:] < x[:-1]):
                order = np.argsort(x, kind="stable")
                x, y = x[order], y[order]
            self.cursor_cache[key] = x, y
            view, buckets = views[self.signal_by_id[key].plot]
            if signal.plot in y_extents:
                first = x.searchsorted(view[0])
                stop = x.searchsorted(view[1], side="right")
                values = y[first:stop]
                valid = values[np.isfinite(values)]
                if len(valid):
                    low, high = y_extents[signal.plot]
                    y_extents[signal.plot] = (min(low, float(valid.min())), max(high, float(valid.max())))
            drawn_x, drawn_y = self._display_data(x, y, view, buckets)
            contiguous = np.isfinite(drawn_y).all()
            self.curves[key].setData(drawn_x, drawn_y, connect="all" if contiguous else "finite",
                                     skipFiniteCheck=bool(contiguous))
        for group, (low, high) in y_extents.items():
            plot = self.plots[group]
            bottom, top = plot.viewRange()[1]
            if low < bottom or high > top:
                margin = (high - low) * 0.1
                lower = low - margin if low < bottom else bottom
                upper = high + margin if high > top else top
                if isfinite(upper - lower):
                    plot.setYRange(lower, upper, padding=0)

    @staticmethod
    def _display_data(x, y, view, buckets):
        left, right = np.searchsorted(x, view)
        left, right = max(0, left - 1), min(len(x), right + 1)
        x, y = x[left:right], y[left:right]
        if len(x) <= buckets * 2:
            return x, y
        missing = ~np.isfinite(y)
        if missing.any():
            transitions = np.flatnonzero(missing[:-1] != missing[1:]) + 1
            runs = np.split(np.arange(len(x)), transitions)
            pieces = [WavePage._display_data(x[run], y[run], view,
                        max(1, buckets * len(run) // len(x))) if not missing[run[0]]
                      else (x[run[:1]], y[run[:1]]) for run in runs]
            return tuple(np.concatenate([piece[i] for piece in pieces]) for i in (0, 1))
        # Reduce only the plotted series. Keep actual peak times and leave history intact.
        width = (len(x) + buckets - 1) // buckets
        count = len(x) // width
        full = count * width
        blocks = y[:full].reshape(count, width)
        offsets = np.arange(count) * width
        low = offsets + np.argmin(blocks, axis=1)
        high = offsets + np.argmax(blocks, axis=1)
        indices = np.column_stack((np.minimum(low, high), np.maximum(low, high))).ravel()
        if full < len(x):
            tail = y[full:]
            indices = np.concatenate((indices, full + np.sort([np.argmin(tail), np.argmax(tail)])))
        indices = np.unique(np.concatenate(([0], indices, [len(x) - 1])))
        return x[indices], y[indices]

    def _point(self, event):
        if not self.cursor_button.isChecked():
            return
        point = event[0]
        label = ""
        for group in self.open_groups:
            plot = self.plots[group]
            vertical, horizontal = self.cursor_lines[group]
            inside = plot.vb.sceneBoundingRect().contains(point)
            vertical.setVisible(inside)
            horizontal.setVisible(inside)
            if not inside:
                continue
            pos = plot.vb.mapSceneToView(point)
            vertical.setPos(pos.x())
            horizontal.setPos(pos.y())
            labels = [f"光标 {pos.x():.6f} s"]
            for key in self._visible():
                signal = self.signal_by_id[key]
                if signal.plot != group or key not in self.cursor_cache:
                    continue
                x, y = self.cursor_cache[key]
                if not x[0] <= pos.x() <= x[-1]:
                    continue
                i = min(int(np.searchsorted(x, pos.x())), len(x) - 1)
                if not np.isfinite(y[i]) or (i > 0 and x[i] != pos.x() and not np.isfinite(y[i - 1])):
                    labels.append(f"{signal.name} 无有效数据")
                    continue
                if i > 0 and abs(x[i - 1] - pos.x()) < abs(x[i] - pos.x()):
                    i -= 1
                labels.append(f"{signal.name} {y[i]:.6g} {signal.unit} @ {x[i]:.6f} s")
            label = "　|　".join(labels)
        self.cursor.setText(label)
        self.cursor.setToolTip(label)

