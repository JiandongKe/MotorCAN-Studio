"""Real-time PySide6 waveform page."""
from collections import Counter
from dataclasses import replace
import json
from math import isfinite
from pathlib import Path
from time import monotonic

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, QPointF, QSettings, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QColorDialog, QComboBox, QFrame, QGroupBox, QHBoxLayout, QHeaderView,
    QInputDialog, QLabel, QLineEdit, QMenu, QPushButton, QScrollArea, QSizePolicy, QSplitter, QStackedLayout,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget, QDialog, QDialogButtonBox, QFormLayout, QSpinBox,
)

from .analysis_panel import AnalysisPanel
from .config import load_signals, write_json
from .motor_control import MotorControlPanel
from .protocol import STEADY_IDS, STEADY_OFFSETS, STEADY_PERIOD
from .theme import CHART_THEMES, FramedCheckBox, chart_curve_color, style_chart_axes
from .wave_measure import PlotMeasurement, nearest_sample


class ScopeViewBox(pg.ViewBox):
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
        self.started = True
        self.origin = monotonic()
        self.frozen = {}
        self.count = 0
        self.plots, self.curves, self.cursor_lines, self.measurements = {}, {}, {}, {}
        self.following = {}
        self.open_groups = set()

        layout = QVBoxLayout(self)
        self.view_tools = QWidget()
        toolbar = QVBoxLayout(self.view_tools)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(4)
        capture_tools = QHBoxLayout()
        capture_tools.setSpacing(4)
        for name, title, action in (
            ("start", "开始采集", lambda: self.capture_requested.emit(True)),
            ("stop", "停止采集", lambda: self.capture_requested.emit(False)),
            ("pause", "暂停显示", self._toggle_display),
            ("clear", "清空", self._clear),
        ):
            button = QPushButton(title)
            setattr(self, name, button)
            button.clicked.connect(action)
            capture_tools.addWidget(button)
        self.auto = QCheckBox("自动滚动", checked=True)
        self.auto.setToolTip("勾选后让所有绘图区恢复自动滚动")
        self.auto.toggled.connect(self._set_follow)
        self.window = QComboBox()
        self.window.addItems(["1 s", "5 s", "10 s", "30 s", "60 s"])
        self.window.setCurrentIndex(2)
        self.window.currentIndexChanged.connect(self._window_changed)
        capture_tools.addStretch()
        capture_tools.addWidget(self.auto)
        capture_tools.addWidget(self.window)
        toolbar.addLayout(capture_tools)

        view_tools = QHBoxLayout()
        view_tools.setSpacing(4)
        self.mouse_modes = QButtonGroup(self)
        self.mouse_modes.setExclusive(False)
        for mode, label, hint in (
            (1, "框选缩放", "拖出矩形以放大该范围"),
            (2, "缩放 X", "框选或滚轮缩放，只调整时间轴"),
            (3, "缩放 Y", "框选或滚轮缩放，只调整纵轴"),
        ):
            button = QPushButton(label, checkable=True, objectName="plotMode", toolTip=hint)
            self.mouse_modes.addButton(button, mode)
            view_tools.addWidget(button)
        self.mouse_modes.idClicked.connect(self._select_zoom)
        self.fit_x = QPushButton("适应 X 轴", toolTip="显示已勾选曲线的缓存时间范围，保持纵轴不变")
        self.fit_x.clicked.connect(lambda: self._fit(horizontal_only=True))
        view_tools.addWidget(self.fit_x)
        self.fit_y = QPushButton("适应 Y 轴", toolTip="按当前横轴范围内的曲线幅值调整纵轴")
        self.fit_y.clicked.connect(self._fit_y)
        view_tools.addWidget(self.fit_y)
        self.fit = QPushButton("全部数据", toolTip="缩放每个打开的绘图区以显示已勾选通道的全部缓存")
        self.fit.clicked.connect(lambda: self._fit())
        view_tools.addWidget(self.fit)
        self.cursor_button = QPushButton("十字游标", checkable=True, checked=True, objectName="plotCursor")
        self.cursor_button.toggled.connect(self._clear_cursor)
        view_tools.addWidget(self.cursor_button)
        view_tools.addStretch()
        toolbar.addLayout(view_tools)
        # 窗口过窄时仅在绘图区内横向滚动，工具栏的最小宽度不传给分栏。
        self.tools_scroll = QScrollArea(objectName="waveTools")
        self.tools_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.tools_scroll.setWidgetResizable(True)
        self.tools_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tools_scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.tools_scroll.setWidget(self.view_tools)
        self.tools_scroll.horizontalScrollBar().rangeChanged.connect(self._size_toolbar)
        self._size_toolbar()
        self.cursor_hint = "双击曲线标记 A/B，双击空白恢复视图。"
        self.cursor = QLabel(self.cursor_hint)
        self.cursor.setTextFormat(Qt.TextFormat.PlainText)
        self.cursor.setWordWrap(True)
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
        self.analysis.changed.connect(self._refresh_analysis)
        self.analysis.fft_requested.connect(self._calculate_fft)
        self.tree.currentItemChanged.connect(self._select_analysis)
        signal_box = QGroupBox("信号")
        signal_layout = QVBoxLayout(signal_box)
        bulk_actions = QHBoxLayout()
        self.select_all = QPushButton("全选")
        self.deselect_all = QPushButton("取消全选")
        self.select_all.clicked.connect(lambda: self._check_signals(True))
        self.deselect_all.clicked.connect(lambda: self._check_signals(False))
        bulk_actions.addWidget(self.select_all)
        bulk_actions.addWidget(self.deselect_all)
        bulk_actions.addStretch()
        self.search = QLineEdit(placeholderText="搜索信号、单位或 CAN ID")
        self.group_filter = QComboBox()
        self.search.textChanged.connect(self._filter_signals)
        self.group_filter.currentIndexChanged.connect(self._filter_signals)
        signal_layout.addWidget(self.search)
        signal_layout.addWidget(self.group_filter)
        settings_row = QHBoxLayout()
        self.fps = QComboBox(toolTip="每秒刷新波形画面的目标次数。60 FPS 更流畅，绘图开销也更高。")
        self.fps.addItem("30 FPS", 30)
        self.fps.addItem("60 FPS", 60)
        refresh_label = QLabel("刷新率")
        refresh_label.setBuddy(self.fps)
        settings_row.addWidget(refresh_label)
        settings_row.addWidget(self.fps)
        signal_layout.addLayout(settings_row)
        signal_layout.addLayout(bulk_actions)
        signal_layout.addWidget(self.tree, 1)
        signal_group = QWidget()
        signal_group_layout = QVBoxLayout(signal_group)
        signal_group_layout.setContentsMargins(0, 0, 0, 0)
        signal_group_layout.addWidget(signal_box, 1)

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
        self.layout_choice = QComboBox()
        self.layout_choice.addItems(["自定义布局", "单图", "双图", "三图", "四图"])
        self.layout_choice.currentIndexChanged.connect(self._set_layout)
        self.link_x = QCheckBox("X 轴联动")
        self.link_x.toggled.connect(self._link_plots)
        layout_controls = QHBoxLayout()
        layout_controls.addWidget(self.layout_choice, 1)
        layout_controls.addWidget(self.link_x)
        signal_layout.insertLayout(0, layout_controls)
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
        export = QPushButton("导出缓存")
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
        self.plot_splitter = QSplitter(Qt.Orientation.Vertical)
        self.plot_splitter.addWidget(plot_container)
        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        self.motor = MotorControlPanel()
        self.motor.status_message.connect(self.status_message)
        side_layout.addWidget(self.motor)
        analysis_section = QWidget()
        analysis_layout = QVBoxLayout(analysis_section)
        analysis_layout.setContentsMargins(0, 0, 0, 0)
        self.cursor_summary = QLabel(self.cursor_hint, objectName="muted", wordWrap=True)
        self.cursor_summary.setTextFormat(Qt.TextFormat.PlainText)
        analysis_layout.addWidget(self.cursor_summary)
        analysis_layout.addWidget(self.analysis)
        self.analysis.results.setMaximumHeight(260)
        analysis_layout.addWidget(self.analysis.results, 1)
        analysis_layout.addStretch(1)
        analysis_scroll = QScrollArea()
        analysis_scroll.setFrameShape(QFrame.Shape.NoFrame)
        analysis_scroll.setWidgetResizable(True)
        analysis_scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        analysis_scroll.setWidget(analysis_section)
        analysis_scroll.setMinimumHeight(analysis_section.minimumSizeHint().height()
                                         + analysis_scroll.horizontalScrollBar().sizeHint().height())
        side_layout.addWidget(analysis_scroll, 1)
        self.plot_splitter.setCollapsible(0, False)
        self.plot_splitter.setStretchFactor(0, 2)
        self.plot_splitter.setStretchFactor(1, 1)
        chart_panel = QWidget()
        chart_layout = QVBoxLayout(chart_panel)
        chart_layout.setContentsMargins(0, 0, 0, 0)
        chart_layout.setSpacing(4)
        chart_layout.addWidget(self.tools_scroll)
        chart_layout.addWidget(self.plot_splitter, 1)
        splitter.addWidget(signal_group)
        splitter.addWidget(chart_panel)
        side_scroll = QScrollArea()
        side_scroll.setFrameShape(QFrame.Shape.NoFrame)
        side_scroll.setWidgetResizable(True)
        side_scroll.setMinimumWidth(self.motor.minimumSizeHint().width()
                                    + side_scroll.verticalScrollBar().sizeHint().width())
        side_scroll.setWidget(side)
        splitter.addWidget(side_scroll)
        splitter.setCollapsible(1, False)
        splitter.setSizes([310, 790, 325])
        splitter.setStretchFactor(1, 1)
        self.splitter = splitter
        for button, panel in zip(self.panel_buttons, (signal_group, side_scroll)):
            button.toggled.connect(panel.setVisible)
        layout.addLayout(metrics)
        layout.addWidget(splitter, 1)
        layout.addWidget(self.cursor)
        self.capturing = False
        self.capture_available = False
        self.apply((), None)
        self.update_steady({}, False)

    def signal_snapshot(self):
        return tuple(replace(signal, visible=self.items[key].checkState(0) == Qt.CheckState.Checked)
                     for key, signal in self.signal_by_id.items())

    def capture_state(self, available, active):
        self.capture_available, self.capturing = available, active
        self._buttons()
        self._update_signal_values()

    def _filter_signals(self, *_):
        needle = self.search.text().strip().casefold()
        group = self.group_filter.currentData()
        for key, signal in self.signal_by_id.items():
            text = f"{key} {signal.name} {signal.unit} 0x{signal.can_id:X}".casefold()
            self.items[key].setHidden(needle not in text or
                                      (group is not None and group != (signal.can_id, signal.extended)))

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

    def _set_layout(self, count):
        if not self.signals:
            return
        missing = set(range(1, count + 1)) - self.plots.keys()
        for group in sorted(missing):
            self._create_plot(group)
        if missing:
            self._style_background()
            self._apply_mouse_mode()
        self._sync_plot_groups()
        self._redraw()

    def _link_plots(self, *_):
        if self.link_x.isChecked() and self.open_groups:
            master = min(self.open_groups)
            for group in self.open_groups:
                self.following[group] = self.following[master]
            self._sync_x(master)
        self._update_follow_checkbox()

    def _sync_x(self, source):
        bounds = self.plots[source].vb.targetRange()[0]
        for group in self.open_groups - {source}:
            self.plots[group].setXRange(*bounds, padding=0)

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
        config = {"layout": self.layout_choice.currentIndex(), "linked": self.link_x.isChecked(),
                  "signals": channels}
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
        if (not isinstance(config, dict) or type(config.get("layout")) is not int
                or not 0 <= config["layout"] < self.layout_choice.count()
                or type(config.get("linked")) is not bool or not isinstance(config.get("signals"), dict)):
            raise ValueError("布局或信号字段结构无效")
        for key, pair in config["signals"].items():
            if (not key or not isinstance(pair, list) or len(pair) != 2 or type(pair[0]) is not int
                    or not 1 <= pair[0] <= 4 or type(pair[1]) is not bool):
                raise ValueError(f"信号 {key} 的布局或可见性无效")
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
            self.layout_choice.setCurrentIndex(0)
            self.link_x.setChecked(False)
            return
        self.layout_choice.setCurrentIndex(config["layout"])
        self.link_x.setChecked(config["linked"])
        for key, (plot, visible) in config["signals"].items():
            if key in self.items:
                self.plot_choices[key].setCurrentIndex(plot - 1)
                self.items[key].setCheckState(0, Qt.CheckState.Checked if visible else Qt.CheckState.Unchecked)

    def close_charts(self):
        self.mouse_proxy.disconnect()
        self.chart.scene().sigMouseClicked.disconnect(self._measure_click)
        for plot in self.plots.values():
            plot.vb.sigRangeChangedManually.disconnect()
            plot.vb.close()
            if plot.scene() is not None:
                plot.close()
        self.chart.clear()
        self.chart.close()
        self.analysis.spectrum_chart.getViewBox().close()
        self.analysis.spectrum_chart.close()

    def _size_toolbar(self, *_):
        bar = self.tools_scroll.horizontalScrollBar()
        height = self.view_tools.sizeHint().height()
        if bar.maximum() > bar.minimum():
            height += bar.sizeHint().height()
        self.tools_scroll.setFixedHeight(height)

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
            plot.setTitle(f"绘图区 {group}", color=theme["text"])
            plot.setLabel("bottom", "主机接收时间（相对）" if self.appearance_mode == "pcan" else "采集起点后时间",
                          units="s", color=theme["text"])
            for line in self.cursor_lines[group]:
                line.setPen(pg.mkPen(theme["axis"], style=Qt.PenStyle.DashLine))
            self.measurements[group].set_theme(theme)
        for signal in self.signal_by_id.values():
            self._style_signal(signal)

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

    def _receive_visibility(self, *_):
        available = tuple(self.signal_by_id.values())
        for signal in available:
            self.curves[signal.id].setVisible(self.items[signal.id].checkState(0) == Qt.CheckState.Checked)
        self.select_all.setEnabled(bool(available))
        self.deselect_all.setEnabled(bool(available))
        self._filter_signals()
        self.analysis.set_signals(available)
        self._sync_plot_groups()
        for group in self.plots:
            self._show_measurement(group)
        self._clear_cursor()
        self._redraw()

    def apply(self, signals, store, *, origin=None, offline=False):
        self.offline = offline
        if signals and signals == self.signals and origin is None:
            self.store = store
            self.analysis.reset_fft()
            self.origin = monotonic()
            self.frozen.clear()
            self.cursor_cache.clear()
            self.paused_end = None
            for group in self.plots:
                self.following[group] = True
            self._update_follow_checkbox()
            for curve in self.curves.values():
                curve.setData([], [])
            for group, measurement in self.measurements.items():
                measurement.points.clear()
                self._show_measurement(group)
            self._clear_cursor()
            self._resume()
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
            self.measurements[group].points.clear()
            self.following[group] = True
        self.tree.blockSignals(True)
        self.tree.clear()
        self.items, self.curves = {}, {}
        self.cursor_cache, self.frozen = {}, {}
        self.paused_end = None
        self.follow_ranges, self.plot_choices, self.color_buttons = {}, {}, {}
        if signals and 1 not in self.plots:
            self._create_plot(1)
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
            for group in range(1, 5):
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
        self._receive_visibility()
        self._set_layout(self.layout_choice.currentIndex())
        self._resume()

    def _create_plot(self, group):
        plot = pg.PlotItem(title=f"绘图区 {group}", viewBox=ScopeViewBox())
        plot.showGrid(x=True, y=True, alpha=0.21)
        plot.disableAutoRange(pg.ViewBox.XAxis)
        plot.vb.sigRangeChangedManually.connect(lambda changed: self._manual_range(group, changed))
        self.plots[group] = plot
        self.following[group] = True
        self.measurements[group] = PlotMeasurement(plot)
        lines = (pg.InfiniteLine(angle=90), pg.InfiniteLine(angle=0))
        for line in lines:
            plot.addItem(line, ignoreBounds=True)
            line.hide()
        self.cursor_lines[group] = lines

    def _move_signal(self, key, group):
        signal = self.signal_by_id[key]
        if signal.plot == group:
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
        points = self.measurements[signal.plot].points
        points[:] = [point for point in points if point.signal != key]
        self._sync_plot_groups()
        self._show_measurement(signal.plot)
        self._redraw()

    def _sync_plot_groups(self):
        groups = {1} if self.signals else set()
        groups.update(signal.plot for key, signal in self.signal_by_id.items())
        count = self.layout_choice.currentIndex()
        if count and self.signals:
            groups = set(range(1, count + 1))
        if groups != self.open_groups:
            self.open_groups = groups
            self._arrange_plots()
        elif not groups:
            self._arrange_plots()
        self._update_follow_checkbox()

    def _arrange_plots(self):
        self.chart.clear()
        for row, group in enumerate(sorted(self.open_groups)):
            self.chart.addItem(self.plots[group], row=row, col=0)
        self._link_plots()
        self.empty_plot.setText("尚未配置波形信号")
        self.plot_panel.setCurrentWidget(self.chart if self.open_groups else self.empty_plot)
        self.fit_x.setEnabled(bool(self.open_groups))
        self.fit_y.setEnabled(bool(self.open_groups))
        self.fit.setEnabled(bool(self.open_groups))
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

    def _set_follow(self, enabled):
        if enabled:
            self._reset_view()
            return
        for group in self.open_groups:
            self.following[group] = False
        self._redraw()

    def _update_follow_checkbox(self):
        self.auto.blockSignals(True)
        self.auto.setChecked(all(self.following[group] for group in self.open_groups))
        self.auto.blockSignals(False)

    def _manual_range(self, group, changed):
        if group in self.open_groups:
            x_range = tuple(self.plots[group].vb.targetRange()[0])
            x_changed = changed[0] and x_range != self.follow_ranges.get(group)
            if x_changed or changed[1]:
                linked = self.link_x.isChecked()
                for affected in self.open_groups if linked else (group,):
                    self.following[affected] = False
                if linked and x_changed:
                    self._sync_x(group)
                self._update_follow_checkbox()
        if not self.started:
            self._redraw()

    def _fit(self, *, horizontal_only=False):
        self._select_zoom(-1)
        keys = self._visible()
        if self.store is None or not keys:
            return
        samples = self.store.snapshot(keys=keys) if self.started else self.frozen
        by_group = {group: [] for group in self.open_groups}
        for key in keys:
            data = samples.get(key)
            if data is not None and len(data):
                by_group[self.signal_by_id[key].plot].append((data, self.signal_by_id[key].scale))
        linked = self.link_x.isChecked()
        if linked:
            series = [data for series in by_group.values() for data in series]
            if series:
                left = min(data["time"].min() for data, _ in series) - self.origin
                right = max(data["time"].max() for data, _ in series) - self.origin
                for group in self.open_groups:
                    self.following[group] = False
                    self.plots[group].setXRange(left, max(left + 0.02, right), padding=0)
        for group, series in by_group.items():
            if not series:
                continue
            left = min(data["time"].min() for data, _ in series) - self.origin
            right = max(data["time"].max() for data, _ in series) - self.origin
            plot = self.plots[group]
            x_range = (left, max(left + 0.02, right))
            self.following[group] = False
            if horizontal_only:
                if not linked:
                    plot.setRange(xRange=x_range, yRange=plot.viewRange()[1], padding=0)
            else:
                values = [data["value"][~data["missing"]] * scale for data, scale in series]
                values = [data for data in values if len(data)]
                if not values:
                    continue
                low = min(data.min() for data in values)
                high = max(data.max() for data in values)
                if linked:
                    plot.setYRange(low, high, padding=0.03)
                else:
                    plot.setRange(xRange=x_range, yRange=(low, high), padding=0.03)
        self._update_follow_checkbox()
        self._redraw()

    def _fit_y(self):
        self._select_zoom(-1)
        keys = self._visible()
        if self.store is None or not keys:
            return
        samples = self.store.snapshot(keys=keys) if self.started else self.frozen
        for group in self.open_groups:
            plot = self.plots[group]
            left, right = (value + self.origin for value in plot.viewRange()[0])
            values = [self._values_in_view(samples[key], left, right) * self.signal_by_id[key].scale for key in keys
                      if self.signal_by_id[key].plot == group and key in samples and len(samples[key])]
            ranges = [(float(data.min()), float(data.max())) for data in values if len(data)]
            if ranges:
                low = min(bounds[0] for bounds in ranges)
                high = max(bounds[1] for bounds in ranges)
                if low == high:
                    margin = max(0.001, abs(low) * 0.01)
                    low, high = low - margin, high + margin
                plot.setYRange(low, high, padding=0)
                self.following[group] = False
        if self.link_x.isChecked() and any(not self.following[group] for group in self.open_groups):
            for group in self.open_groups:
                self.following[group] = False
        self._update_follow_checkbox()
        self._redraw()

    @staticmethod
    def _values_in_view(data, left, right):
        t, y = data["time"], data["value"]
        if np.any(t[1:] < t[:-1]):
            order = np.argsort(t, kind="stable")
            t, y = t[order], y[order]
        first = int(np.searchsorted(t, left))
        stop = int(np.searchsorted(t, right, side="right"))
        # Include intersections of a line segment and the view borders.
        edges = [float(np.interp(at, t[index - 1:index + 1], y[index - 1:index + 1]))
                 for at, index in ((left, first), (right, stop))
                 if 0 < index < len(t) and t[index - 1] < at < t[index]]
        values = np.concatenate((y[first:stop], edges))
        return values[np.isfinite(values)]

    def _reset_view(self):
        self._select_zoom(-1)
        for group in self.open_groups:
            self.following[group] = True
            self.plots[group].enableAutoRange(axis=pg.ViewBox.YAxis)
        self._update_follow_checkbox()
        self._redraw()

    def _clear_cursor(self, *_):
        for lines in self.cursor_lines.values():
            for line in lines:
                line.hide()
        self.cursor.setText(self.cursor_hint if self.cursor_button.isChecked() else "")

    def _visibility(self, item, column):
        if column == 0:
            key = item.data(0, Qt.ItemDataRole.UserRole)
            if key in self.curves:
                self.curves[key].setVisible(
                                            item.checkState(0) == Qt.CheckState.Checked)
                self._show_measurement(self.signal_by_id[key].plot)
                if not self.started:
                    self._redraw()

    def _check_signals(self, checked):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        with QSignalBlocker(self.tree):
            for key, item in self.items.items():
                if item.isHidden():
                    continue
                item.setCheckState(0, state)
                self.curves[key].setVisible(checked)
        for group in self.plots:
            self._show_measurement(group)
        self._clear_cursor()
        self._redraw()

    def _show_measurement(self, group):
        measurement = self.measurements[group]
        signal = self.signal_by_id[measurement.points[0].signal] if measurement.points else None
        visible = signal is not None and group in self.open_groups and self.curves[signal.id].isVisible()
        measurement.update(visible, signal.unit if signal else "", self.plots[group].vb)
        if visible:
            first = measurement.points[0]
            text = f"{signal.name}  ·  A  {first.time:.6g} s / {first.value:.6g} {signal.unit}"
            if len(measurement.points) == 2:
                second = measurement.points[1]
                text += (f"\nB  {second.time:.6g} s / {second.value:.6g} {signal.unit}"
                         f"\nΔt  {second.time - first.time:+.6g} s  ·  ΔY  {second.value - first.value:+.6g} {signal.unit}")
            self.cursor_summary.setText(text)
        elif not any(item.dots.isVisible() for item in self.measurements.values()):
            self.cursor_summary.setText(self.cursor_hint)

    def _measure_click(self, event):
        if not event.double() or event.button() != Qt.MouseButton.LeftButton:
            return
        position = event.scenePos()
        for group in self.open_groups:
            box = self.plots[group].vb
            if not box.sceneBoundingRect().contains(position):
                continue
            measurement = self.measurements[group]
            if not measurement.toggle_at(position, box):
                curves = [(key, self.curves[key]) for key in self._visible()
                          if self.signal_by_id[key].plot == group]
                point = nearest_sample(curves, box, position)
                if point is None:
                    self._reset_view()
                    event.accept()
                    return
                measurement.append(point)
                affected = self.open_groups if self.link_x.isChecked() else (group,)
                for linked_group in affected:
                    self.following[linked_group] = False
                self._update_follow_checkbox()
            self._show_measurement(group)
            event.accept()
            return

    def _select_analysis(self, current, _previous):
        key = current.data(0, Qt.ItemDataRole.UserRole) if current is not None else None
        self.analysis.select(key)

    def _calculate_fft(self, start, stop):
        signal = self.signal_by_id.get(self.analysis.channel.currentData())
        if signal is None:
            return
        data = self._analysis_samples(signal.id, self.origin + start)
        if data is not None and len(data):
            times = data["time"] - self.origin
            # Epoch-based timestamps lose up to half an ULP when stored. Keep
            # samples recorded exactly at either manually entered boundary.
            tolerance = np.spacing(self.origin) / 2
            data = data[(times >= start - tolerance) & (times <= stop + tolerance)]
        self.analysis.calculate_fft(signal, data, (start, stop), self.origin)

    def _analysis_samples(self, key, cutoff=None):
        if key is None or self.store is None:
            return None
        if self.started:
            return self.store.snapshot(cutoff=cutoff, keys=[key], display=True)[key]
        return self.frozen.get(key)

    def _refresh_analysis(self):
        key = self.analysis.channel.currentData()
        item = self.items.get(key)
        if self.tree.currentItem() is not item:
            self.tree.blockSignals(True)
            self.tree.setCurrentItem(item)
            self.tree.blockSignals(False)
        end = self.store.end_time() if self.store is not None else None
        cutoff = end - self._window() if end is not None else None
        self.analysis.refresh(self.signal_by_id.get(key), self._analysis_samples(key, cutoff), self._window())

    def _window_changed(self, *_):
        self._redraw()
        self._refresh_analysis()

    def _resume(self):
        if not self.started:
            self.analysis.fft_revision += 1
        self.started = True
        self.paused_end = None
        self.frozen.clear()
        self._buttons()
        self._update_signal_values()
        self._refresh_analysis()

    def start_live_view(self):
        self._resume()
        self._reset_view()

    def _toggle_display(self):
        if self.started:
            self._pause()
        else:
            self._resume()
            self._redraw()

    def _pause(self):
        self.analysis.fft_revision += 1
        if not self.started or self.store is None:
            return
        self.paused_end = self.store.end_time()
        self.frozen = self.store.snapshot()
        self.started = False
        self._buttons()
        self._update_signal_values()
        self._redraw()
        self._refresh_analysis()

    def _buttons(self):
        self.start.setEnabled(self.capture_available)
        self.stop.setEnabled(self.capture_available and self.capturing)
        self.record.setEnabled(self.capture_available)
        self.pause.setEnabled(self.store is not None)
        self.pause.setText("暂停显示" if self.started else "恢复显示")

    def _clear(self):
        if self.store is not None:
            self.store.clear()
        self.frozen.clear()
        self.cursor_cache.clear()
        self.paused_end = None
        for curve in self.curves.values():
            curve.setData([], [])
        for group, measurement in self.measurements.items():
            measurement.points.clear()
            self._show_measurement(group)
        self._clear_cursor()
        self.analysis.reset_fft()
        self._refresh_analysis()

    def _visible(self):
        return [key for key, curve in self.curves.items()
                if self.signal_by_id[key].plot in self.open_groups and curve.isVisible()]

    def _window(self):
        return (1, 5, 10, 30, 60)[self.window.currentIndex()]

    def _redraw(self, *_):
        if self.started:
            self.refresh()
        else:
            self._draw(self.paused_end, self.frozen, self._visible())

    def refresh(self):
        if self.store is None or not self.started:
            return
        self.count += 1
        end = self.store.end_time()
        if self.count % 12 == 1:
            self._update_signal_values()
            if self.analysis.channel.currentData() is not None:
                self._refresh_analysis()
        if end is None:
            return
        keys = self._visible()
        rolling, manual = [], []
        for key in keys:
            bucket = rolling if self.following[self.signal_by_id[key].plot] else manual
            bucket.append(key)
        samples = self.store.snapshot(end - self._window(), rolling, display=True)
        for key in manual:
            left, right = self.plots[self.signal_by_id[key].plot].viewRange()[0]
            samples.update(self.store.snapshot(self.origin + left - 0.01, [key],
                                               self.origin + right + 0.01, display=True))
        self._draw(end, samples, keys)

    def _draw(self, end, samples, keys):
        views = {}
        trace_count = Counter(self.signal_by_id[key].plot for key in keys)
        for group in self.open_groups:
            plot = self.plots[group]
            if end is not None and self.following[group]:
                right = max(0.02, end - self.origin)
                plot.setXRange(right - self._window(), right, padding=0)
                self.follow_ranges[group] = tuple(plot.vb.targetRange()[0])
            # Limit total painted vertices per plot. Each bucket retains its extrema.
            density = max(2, trace_count[group])
            buckets = max(48, min(500, int(plot.vb.width()) // density))
            views[group] = plot.viewRange()[0], buckets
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
            drawn_x, drawn_y = self._display_data(x, y, view, buckets)
            contiguous = np.isfinite(drawn_y).all()
            self.curves[key].setData(drawn_x, drawn_y, connect="all" if contiguous else "finite",
                                     skipFiniteCheck=bool(contiguous))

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
        label = self.cursor_hint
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

