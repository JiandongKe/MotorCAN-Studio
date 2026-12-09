"""Numeric analysis controls and an optional FFT results pane."""
import math
from threading import Thread

import numpy as np
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QGridLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from .analysis import FFT_POINTS, Measurement, measure
from .spectrum_window import SpectrumWindow
from .theme import FramedCheckBox


def number(value, unit=""):
    if value is None or not math.isfinite(value):
        return "—"
    return f"{value:.5g} {unit}".rstrip()


def interval_text(bounds):
    start, stop = bounds
    return f"{start:.6f} ～ {stop:.6f} s"


def engineering_values(signal, data):
    # 与波形绘图使用相同的工程值。报文的字节偏移在解码阶段已处理。
    return np.where(data["missing"], np.nan, data["value"] * signal.scale)


class AnalysisPanel(QGroupBox):
    changed = Signal()
    fft_requested = Signal()
    fft_completed = Signal(object)

    def __init__(self):
        super().__init__(objectName="signalAnalysis")
        self.trusted_time = True
        self.fft_revision = 0
        self.fft_worker = None
        self.fft_completed.connect(self._finish_fft)
        self.result = Measurement()
        self.spectrum = None
        self.spectrum_window = None
        self.view = (None, None)
        self.fft_context = None
        self.fft_detail = self.fft_error = ""
        self.fft_data_end = self.view_data_end = None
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
        self.fft = FramedCheckBox("启用 FFT", accent=True)
        selection.addWidget(self.fft)
        layout.addLayout(selection)
        self.status = QLabel("请选择一个信号", objectName="analysisContext", wordWrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.status)

        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(2)
        self.values = {}
        alignment = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        explanations = {
            "frequency": "在连续采样段内用同向过零和波形重复性估算基波",
            "cycle_rms": "可视范围内最近一个完整周期的均方根值，包含直流分量",
        }
        for index, (key, label) in enumerate((
            ("frequency", "频率"), ("period", "周期"), ("maximum", "最大值"),
            ("minimum", "最小值"), ("rms", "均方根值"), ("cycle_rms", "周期均方根值"),
        )):
            row, column = divmod(index, 2)
            heading = QLabel(label, objectName="analysisLabel", alignment=alignment)
            heading.setToolTip(explanations.get(key, ""))
            grid.addWidget(heading, row, column * 2)
            field = QLabel("—", objectName="analysisNumber", alignment=alignment)
            field.setTextFormat(Qt.TextFormat.PlainText)
            field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            field.setMinimumWidth(100)
            grid.addWidget(field, row, column * 2 + 1)
            self.values[key] = field
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        layout.addLayout(grid)

        self.fft_panel = QGroupBox(objectName="fftAnalysis")
        fft_layout = QVBoxLayout(self.fft_panel)
        fft_layout.setContentsMargins(8, 8, 8, 8)
        fft_layout.setSpacing(4)
        fft_layout.addWidget(QLabel("FFT 分析", objectName="waveHeading"))
        fft_options = QHBoxLayout()
        fft_options.setSpacing(5)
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
        self.points.setToolTip("自动使用连续段全部采样。固定点数不足时取末尾样本并标明范围，较多时补零。")
        fft_options.addWidget(self.points, 1)
        self.calculate = QPushButton("计算 FFT", objectName="primary", toolTip="使用信号所属绘图区的当前可视时间范围")
        self.calculate.clicked.connect(self.fft_requested)
        fft_options.addWidget(self.calculate)
        fft_layout.addLayout(fft_options)

        heading = QHBoxLayout()
        heading.addWidget(QLabel("谐波分析", objectName="waveHeading"))
        self.fft_history = QLabel("历史结果", objectName="muted", toolTip="请按当前分析范围和计算配置重新计算")
        heading.addWidget(self.fft_history)
        heading.addStretch(1)
        self.view_spectrum = QPushButton("查看频谱")
        self.view_spectrum.setEnabled(False)
        self.view_spectrum.clicked.connect(self.open_spectrum)
        heading.addWidget(self.view_spectrum)
        fft_layout.addLayout(heading)
        self.harmonic_info = QLabel("—", objectName="analysisContext", wordWrap=True)
        self.harmonic_info.setTextFormat(Qt.TextFormat.PlainText)
        fft_layout.addWidget(self.harmonic_info)
        self.harmonic_table = QTableWidget(0, 4, objectName="harmonicTable")
        self.harmonic_table.setHorizontalHeaderLabels(["阶次", "频率 (Hz)", "幅值（峰值）", "基波占比"])
        self.harmonic_table.horizontalHeaderItem(1).setToolTip("谐波频率由基波估算。频谱标记吸附到实际 FFT 频点。")
        self.harmonic_table.horizontalHeaderItem(2).setToolTip("在估算的谐波频率处计算的峰值幅值。")
        header = self.harmonic_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.harmonic_table.verticalHeader().hide()
        self.harmonic_table.verticalHeader().setDefaultSectionSize(22)
        self.harmonic_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.harmonic_table.setAlternatingRowColors(True)
        self.harmonic_table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.harmonic_table.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.harmonic_table.setMinimumSize(290, 102)
        fft_layout.addWidget(self.harmonic_table, 1)

        self.channel.currentIndexChanged.connect(self._channel_changed)
        for field in (self.window, self.points):
            field.currentIndexChanged.connect(self._update_fft_info)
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

    def select(self, key):
        index = self.channel.findData(key)
        if index >= 0:
            self.channel.setCurrentIndex(index)

    def _channel_changed(self, *_):
        self.changed.emit()

    def _fft_toggled(self, enabled):
        self.fft_panel.setVisible(enabled)
        self._update_fft_info()

    def reset_fft(self):
        self.fft_revision += 1
        self.fft_context = None
        self.fft_detail = self.fft_error = ""
        self.fft_data_end = self.view_data_end = None
        self.spectrum = None
        self._update_harmonics()
        if self.spectrum_window is not None:
            self.spectrum_window.clear_result()
        self._update_fft_info()

    def set_view(self, signal, bounds):
        view = signal, bounds
        if self.view != view:
            self.view = view
            self.view_data_end = None
            self._update_fft_info()

    def _context(self):
        return (*self.view, self.window.currentData(), self.points.currentData(), self.trusted_time)

    def _update_fft_info(self, *_):
        signal, bounds = self.view
        current = self._context()
        busy = self.fft_worker is not None
        newer = (self.fft_data_end is not None and self.view_data_end is not None
                 and self.view_data_end > self.fft_data_end)
        stale = self.spectrum is not None and (self.fft_context != current or newer or self.fft_error or busy)
        self.fft_history.setVisible(bool(stale))
        self.calculate.setEnabled(self.fft.isChecked() and signal is not None and bounds is not None and not busy)
        self.calculate.setText("计算中…" if busy else "计算 FFT")
        lines = []
        if busy:
            lines.append("正在分析本次采样快照…")
        elif self.fft_error:
            lines.append(self.fft_error)
        if self.spectrum is not None:
            if stale:
                lines.append("历史结果，请重新计算。")
            lines.append(self.fft_detail)
        text = "\n".join(lines)
        if self.spectrum_window is not None and self.spectrum_window.detail.text() != text:
            self.spectrum_window.detail.setText(text)

    def calculate_fft(self, signal, data, bounds):
        if self.fft_worker is not None:
            return
        self.set_view(signal, bounds)
        context = self._context()
        revision = self.fft_revision
        if data is None or not len(data):
            self._finish_fft((revision, context, None, "可视范围内无采样数据", None))
            return
        _, _, window, points, trusted = context

        def process():
            end = None
            try:
                values = engineering_values(signal, data)
                times = data["time"]
                valid_times = times[np.isfinite(times) & np.isfinite(values)]
                end = float(valid_times.max()) if len(valid_times) else None
                result = measure(times, values, None, window, points, trusted=trusted, segments=data["segment"])
                spectrum = result.spectrum
                if spectrum is None:
                    detail = result.fft_issue or "无有效采样数据"
                else:
                    last = end - spectrum.end_offset
                    begin = last - (spectrum.samples - 1) / spectrum.sample_rate
                    name = f"{signal.name} ({signal.unit})" if signal.unit else signal.name
                    detail = (f"{name} · 有效采样 {spectrum.samples:,} 点 · FFT {spectrum.points:,} 点\n"
                              f"实际分析 {interval_text((begin, last))}\n"
                              f"频点间隔 {spectrum.sample_rate / spectrum.points:.5g} Hz"
                              f" · 分辨能力约 {spectrum.sample_rate / spectrum.samples:.5g} Hz")
                    notices = []
                    if spectrum.samples < spectrum.segment_samples:
                        notices.append("固定点数限制，取连续段末尾")
                    if spectrum.points > spectrum.samples:
                        notices.append("补零仅缩小频点间隔")
                    if spectrum.segment_samples < result.samples:
                        notices.append("使用可用连续段")
                    if spectrum.resampled:
                        notices.append("轻微时戳抖动已重采样")
                    if not trusted:
                        notices.append("按接收或记录时戳估算")
                    if notices:
                        detail += "\n" + " · ".join(notices)
                output = revision, context, spectrum, detail, end
            except Exception as error:
                output = revision, context, None, str(error), end
            self.fft_completed.emit(output)
        self.fft_worker = Thread(target=process, name="Wave FFT")
        self.fft_worker.start()
        self._update_fft_info()

    def _finish_fft(self, output):
        revision, context, spectrum, message, end = output
        self.fft_worker = None
        if revision != self.fft_revision:
            self._update_fft_info()
            return
        if self.spectrum_window is None:
            self.spectrum_window = SpectrumWindow(self, self.chart_theme)
        if spectrum is None:
            self.fft_error = f"{context[0].name} · FFT 失败：{message}"
            if self.spectrum is None:
                self.spectrum_window.setWindowTitle(f"FFT 频谱分析 — {context[0].name}")
        else:
            self.fft_error = ""
            self.fft_context = context
            self.fft_detail = message
            self.fft_data_end = end
            self.spectrum = spectrum
            self._update_harmonics()
            self.spectrum_window.set_result(context[0], spectrum, self.window.itemText(self.window.findData(context[2])))
        self._update_fft_info()
        if self.fft.isChecked():
            self.open_spectrum()

    def refresh(self, signal, data, bounds):
        self.set_view(signal, bounds)
        self.result = Measurement()
        self.view_data_end = None
        unit = signal.unit if signal is not None else ""
        if data is not None and len(data):
            values = engineering_values(signal, data)
            times = data["time"]
            valid = times[np.isfinite(times) & np.isfinite(values)]
            if len(valid):
                self.view_data_end = float(valid.max())
            self.result = measure(times, values, trusted=self.trusted_time, segments=data["segment"])
        result = self.result
        labels = {"frequency": "Hz", "period": "s"}
        for key, field in self.values.items():
            text = number(getattr(result, key), labels.get(key, unit))
            if field.text() != text:
                field.setText(text)
                field.setToolTip(text)

        if signal is None:
            detail = "请选择一个信号"
        elif bounds is None:
            detail = "该信号所属绘图区未显示"
        else:
            notices = [f"时长 {bounds[1] - bounds[0]:.5g} s", f"有效采样 {result.samples:,} 点"]
            if not self.trusted_time:
                notices.append("接收或记录时戳估算")
            if result.sample_rate is not None:
                notices.append(f"采样约 {result.sample_rate:.6g} Hz")
            if result.contiguous < result.samples:
                notices.append("数据有间断")
            if result.duplicate_times:
                notices.append("已合并重复时戳")
            if result.irregular:
                notices.append("时戳抖动较大")
            detail = f"分析范围 {interval_text(bounds)}\n" + " · ".join(notices)
        self.status.setText(detail)
        self._update_fft_info()

    def set_chart_theme(self, key):
        self.chart_theme = key
        if self.spectrum_window is not None:
            self.spectrum_window.set_theme(key)

    def open_spectrum(self):
        window = self.spectrum_window
        if window is not None and (self.spectrum is not None or self.fft_error):
            if window.isMinimized():
                window.showNormal()
            else:
                window.show()
            window.raise_()
            window.activateWindow()

    def close_spectrum(self):
        if self.spectrum_window is not None:
            self.reset_fft()
            self.spectrum_window.chart.getViewBox().close()
            self.spectrum_window.chart.close()
            self.spectrum_window.chart.deleteLater()
            self.spectrum_window.deleteLater()
            self.spectrum_window = None

    def _update_harmonics(self):
        spectrum = self.spectrum
        points = spectrum.harmonics if spectrum is not None else ()
        summary = "—"
        if spectrum is not None:
            summary = (f"基波频率（估算）{points[0].frequency:.6g} Hz" if points else
                       "暂未识别到可分辨的基波")
            if spectrum.thd is not None:
                summary += f" · THD（2–{points[-1].order} 次）{spectrum.thd:.4g}%"
        self.harmonic_info.setText(summary)
        self.view_spectrum.setEnabled(spectrum is not None)
        self.harmonic_table.setRowCount(len(points))
        for row, item in enumerate(points):
            for column, text in enumerate((str(item.order), number(item.frequency),
                                           number(item.amplitude), f"{item.percent:.4g}%")):
                self.harmonic_table.setItem(row, column, QTableWidgetItem(text))
        self.harmonic_table.scrollToTop()

