"""Numeric analysis controls and an optional FFT results pane."""
from html import escape
import math
from threading import Thread

import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QGridLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QPushButton, QTabWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from .analysis import FFT_POINTS, MIN_FFT_SAMPLES, Measurement, measure
from .theme import CHART_THEMES, chart_curve_color, style_chart_axes


def number(value, unit=""):
    if value is None or not math.isfinite(value):
        return "—"
    return f"{value:.5g} {unit}".rstrip()


class AnalysisPanel(QGroupBox):
    changed = Signal()
    fft_requested = Signal(float, float)
    fft_completed = Signal(object)

    def __init__(self):
        super().__init__(objectName="signalAnalysis")
        self.trusted_time = True
        self.fft_revision = 0
        self.fft_worker = None
        self.fft_completed.connect(self._finish_fft)
        self.result = Measurement()
        self.spectrum = None
        self.spectrum_signal = None
        self.chart_theme = "dark"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(4)
        layout.addWidget(QLabel("信号分析", objectName="waveHeading"))
        self.channel = QComboBox()
        self.channel.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.channel.setMinimumContentsLength(7)
        self.channel.setToolTip("选择一个信号进行分析，也可单击左侧信号行")
        selection = QHBoxLayout()
        selection.addWidget(self.channel, 1)
        self.fft = QCheckBox("启用 FFT")
        selection.addWidget(self.fft)
        layout.addLayout(selection)
        bounds = QHBoxLayout()
        self.fft_start = QLineEdit(placeholderText="例如 0.2")
        self.fft_stop = QLineEdit(placeholderText="例如 1.5")
        self.fft_start.setMinimumWidth(48)
        self.fft_stop.setMinimumWidth(48)
        for label, field in (("起始 (s)", self.fft_start), ("结束 (s)", self.fft_stop)):
            bounds.addWidget(QLabel(label))
            field.setToolTip("时域图横轴上的秒数，以本次连接起点为零点")
            bounds.addWidget(field, 1)
        layout.addLayout(bounds)

        fft_options = QHBoxLayout()
        self.window = QComboBox()
        for label, key in (("Hann 窗", "hann"), ("矩形窗", "rect"),
                           ("Hamming 窗", "hamming"), ("Blackman 窗", "blackman")):
            self.window.addItem(label, key)
        self.window.setToolTip("FFT 窗函数")
        fft_options.addWidget(self.window, 1)
        self.points = QComboBox()
        self.points.addItem("自动点数", 0)
        for points in FFT_POINTS:
            self.points.addItem(f"{points} 点", points)
        self.points.setToolTip("自动使用连续段全部采样。固定点数会取末尾样本或补零。")
        fft_options.addWidget(self.points, 1)
        self.calculate = QPushButton("计算 FFT", toolTip="计算输入时间范围内的信号频谱")
        self.calculate.clicked.connect(self._request_fft)
        fft_options.addWidget(self.calculate)
        layout.addLayout(fft_options)

        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(2)
        self.values = {}
        for index, (key, label) in enumerate((
            ("frequency", "频率"), ("period", "周期"), ("rms", "RMS"),
            ("ac_rms", "交流 RMS"), ("mean", "平均值"), ("peak_to_peak", "峰峰值"),
        )):
            row, column = divmod(index, 2)
            grid.addWidget(QLabel(label), row, column * 2)
            field = QLabel("—")
            field.setTextFormat(Qt.TextFormat.PlainText)
            field.setMinimumWidth(40)
            grid.addWidget(field, row, column * 2 + 1)
            self.values[key] = field
        self.values["frequency"].setToolTip("连续采样段的同向过零频率估计")
        self.values["period"].setToolTip("同向过零间隔的周期估计")
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        layout.addLayout(grid)
        self.status = QLabel("请选择一个信号", objectName="muted", wordWrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        layout.addStretch()

        self.results = QTabWidget()
        self.results.setMinimumHeight(148)
        spectrum_page = QWidget()
        chart_layout = QVBoxLayout(spectrum_page)
        chart_layout.setContentsMargins(0, 0, 0, 0)
        chart_layout.setSpacing(3)
        self.spectrum_chart = pg.PlotWidget(background="#101821")
        self.spectrum_chart.showGrid(x=True, y=True, alpha=0.21)
        self.spectrum_chart.setLabel("bottom", "频率", units="Hz")
        self.spectrum_chart.setLabel("left", "峰值")
        self.spectrum_chart.getAxis("left").enableAutoSIPrefix(False)
        self.spectrum_chart.setLimits(xMin=0, yMin=0)
        self.spectrum_line = self.spectrum_chart.plot(pen=pg.mkPen("#4DD8FF", width=1),
                                                      autoDownsample=True, clipToView=True)
        self.spectrum_markers = pg.ScatterPlotItem(size=8, symbol="o", pen=pg.mkPen("#FFB454"),
                                                  brush=pg.mkBrush("#FFB454"))
        self.spectrum_chart.addItem(self.spectrum_markers, ignoreBounds=True)
        chart_layout.addWidget(self.spectrum_chart, 1)
        self.spectrum_info = QLabel(objectName="muted", wordWrap=True)
        self.spectrum_info.setTextFormat(Qt.TextFormat.PlainText)
        chart_layout.addWidget(self.spectrum_info)
        self.results.addTab(spectrum_page, "FFT 频谱")

        harmonic_page = QWidget()
        harmonic_layout = QVBoxLayout(harmonic_page)
        harmonic_layout.setContentsMargins(0, 0, 0, 0)
        harmonic_layout.setSpacing(3)
        self.harmonic_info = QLabel(objectName="muted", wordWrap=True)
        self.harmonic_info.setTextFormat(Qt.TextFormat.PlainText)
        harmonic_layout.addWidget(self.harmonic_info)
        self.harmonic_table = QTableWidget(0, 4)
        self.harmonic_table.setHorizontalHeaderLabels(["阶次", "频率 (Hz)", "幅值（峰值）", "基波占比"])
        self.harmonic_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.harmonic_table.verticalHeader().hide()
        self.harmonic_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.harmonic_table.setAlternatingRowColors(True)
        harmonic_layout.addWidget(self.harmonic_table, 1)
        self.results.addTab(harmonic_page, "谐波")
        self.results.hide()

        self.channel.currentIndexChanged.connect(self._channel_changed)
        for field in (self.window, self.points):
            field.currentIndexChanged.connect(self.reset_fft)
        for field in (self.fft_start, self.fft_stop):
            field.textChanged.connect(self.reset_fft)
            field.returnPressed.connect(self._request_fft)
        self.fft.toggled.connect(self._fft_toggled)
        self._fft_toggled(False)

    def set_signals(self, signals):
        current = self.channel.currentData()
        self.channel.blockSignals(True)
        self.channel.clear()
        self.channel.addItem("选择分析信号", None)
        for signal in signals:
            name = f"{signal.name} · {signal.unit}" if signal.unit else signal.name
            self.channel.addItem(name, signal.id)
        self.channel.setCurrentIndex(max(0, self.channel.findData(current)))
        self.channel.blockSignals(False)
        self.reset_fft()

    def select(self, key):
        index = self.channel.findData(key)
        if index >= 0:
            self.channel.setCurrentIndex(index)

    def _channel_changed(self, *_):
        self.reset_fft()
        self.changed.emit()

    def _fft_toggled(self, enabled):
        self.results.setVisible(enabled)
        for field in (self.window, self.points, self.fft_start, self.fft_stop):
            field.setEnabled(enabled)
        self.reset_fft()

    def reset_fft(self, *_):
        self.fft_revision += 1
        selected = self.channel.currentData() is not None
        self.calculate.setEnabled(self.fft.isChecked() and selected)
        message = "输入起始和结束时间，再点击「计算 FFT」" if selected else "请选择一个信号"
        self._show_spectrum(None, None, message)

    def _request_fft(self):
        if not self.calculate.isEnabled():
            return
        try:
            start = float(self.fft_start.text())
            stop = float(self.fft_stop.text())
        except ValueError:
            self._show_spectrum(None, None, "请输入起始和结束时间（秒）")
            return
        if not (math.isfinite(start) and math.isfinite(stop) and start < stop):
            self._show_spectrum(None, None, "起始和结束时间必须为有限数字，且起始小于结束")
            return
        self.fft_requested.emit(start, stop)

    def calculate_fft(self, signal, data, bounds, origin):
        start, stop = bounds
        requested = f"输入区间 {start:.6f}～{stop:.6f} s"
        if data is None or not len(data):
            self._show_spectrum(signal, None, f"{requested} · 无采样数据")
            return
        if not self.trusted_time:
            self._show_spectrum(signal, None, f"{requested} · 真机仅有主机接收时间，源端时基未验证")
            return
        if self.fft_worker is not None and self.fft_worker.is_alive():
            self.spectrum_info.setText("已有 FFT 任务在运行，请稍后重试。")
            return
        self.fft_revision += 1
        revision = self.fft_revision
        window, points = self.window.currentData(), self.points.currentData()
        self.calculate.setEnabled(False)
        self._show_spectrum(signal, None, f"{requested} · 正在分析")
        def process():
            try:
                result = measure(data["time"], data["value"] * signal.scale, None, window, points)
                spectrum = result.spectrum
                if spectrum is None:
                    detail = f"需要至少 {MIN_FFT_SAMPLES} 个连续、时基稳定的采样点"
                else:
                    end = data["time"].max() - origin - spectrum.end_offset
                    begin = end - (spectrum.samples - 1) / spectrum.sample_rate
                    detail = f"实际用点 {begin:.6f}～{end:.6f} s"
                output = revision, signal, spectrum, f"{requested} · {detail}"
            except Exception as error:
                output = revision, signal, None, f"{requested} · FFT 失败：{error}"
            self.fft_completed.emit(output)
        self.fft_worker = Thread(target=process, name="Wave FFT")
        self.fft_worker.start()

    def _finish_fft(self, output):
        revision, signal, spectrum, message = output
        if revision == self.fft_revision:
            self._show_spectrum(signal, spectrum, message)
        self.calculate.setEnabled(self.fft.isChecked() and self.channel.currentData() is not None)

    def refresh(self, signal, data, seconds):
        self.result = Measurement()
        unit = signal.unit if signal is not None else ""
        if data is not None and len(data):
            self.result = measure(data["time"], data["value"] * signal.scale, seconds, trusted=self.trusted_time)
        result = self.result
        labels = {"frequency": "Hz", "period": "s"}
        for key, field in self.values.items():
            field.setText(number(getattr(result, key), labels.get(key, unit)))

        if signal is None:
            detail = "请选择一个信号"
        elif not result.samples:
            detail = "等待该信号的采样"
        else:
            notices = [f"{result.samples:,} 点"]
            if not self.trusted_time:
                notices.append("主机接收时间，频率与 FFT 不可定量")
            if result.sample_rate is not None:
                notices.append(f"采样约 {result.sample_rate:.6g} Hz")
            if result.contiguous < result.samples:
                notices.append(f"有间断，频率使用末段 {result.contiguous:,} 点")
            if result.duplicate_times:
                notices.append("已合并重复时戳")
            if result.irregular:
                notices.append("时戳抖动较大")
            detail = " · ".join(notices)
        self.status.setText(detail)

    def set_chart_theme(self, key):
        self.chart_theme = key
        theme = CHART_THEMES[key]
        self.spectrum_chart.setBackground(theme["background"])
        style_chart_axes(self.spectrum_chart.getPlotItem(), theme)
        self.spectrum_chart.setLabel("bottom", "频率", units="Hz", color=theme["text"])
        self.spectrum_markers.setPen(pg.mkPen(theme["marker"]))
        self.spectrum_markers.setBrush(pg.mkBrush(theme["marker"]))
        self._style_spectrum_signal()

    def _style_spectrum_signal(self):
        signal = self.spectrum_signal
        color = chart_curve_color(signal.color if signal else "#4DD8FF", self.chart_theme)
        self.spectrum_line.setPen(pg.mkPen(color, width=1))
        unit = signal.unit if signal else ""
        self.spectrum_chart.setLabel("left", "峰值", units=escape(unit) or None,
                                     color=CHART_THEMES[self.chart_theme]["text"])

    def _show_spectrum(self, signal, spectrum, context):
        self.spectrum = spectrum
        points = () if spectrum is None else spectrum.harmonics
        unit = signal.unit if signal else ""
        if signal != self.spectrum_signal:
            self.spectrum_signal = signal
            self._style_spectrum_signal()
            self.spectrum_chart.enableAutoRange()
        if spectrum is None:
            self.spectrum_line.clear()
            self.spectrum_markers.clear()
            self.spectrum_info.setText(context)
            self.harmonic_info.setText(context)
        else:
            self.spectrum_line.setData(spectrum.frequency, spectrum.amplitude)
            finite = [item for item in points if math.isfinite(item.amplitude)]
            self.spectrum_markers.setData([item.frequency for item in finite],
                                          [item.amplitude for item in finite])
            self.spectrum_info.setText(
                f"{context}\n有效点 {spectrum.samples:,} · FFT {spectrum.points:,} 点 · "
                f"采样约 {spectrum.sample_rate:.6g} Hz · "
                f"实际分辨率约 {spectrum.sample_rate / spectrum.samples:.5g} Hz · 去直流"
            )
            summary = "暂未识别到可分辨的基波"
            if points:
                summary = f"基波 {points[0].frequency:.6g} Hz"
                if spectrum.thd is not None:
                    summary += f" · THD（2–{points[-1].order} 次）{spectrum.thd:.4g}%"
            self.harmonic_info.setText(f"{context}\n{summary}")
        self.harmonic_table.setRowCount(len(points))
        for row, item in enumerate(points):
            for column, text in enumerate((str(item.order), number(item.frequency),
                                           number(item.amplitude, unit), f"{item.percent:.4g}%")):
                self.harmonic_table.setItem(row, column, QTableWidgetItem(text))

