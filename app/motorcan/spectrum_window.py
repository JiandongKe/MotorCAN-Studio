"""Independent view of the latest completed FFT."""
from html import escape
from math import isfinite

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QToolTip, QVBoxLayout, QWidget,
)

from .theme import CHART_THEMES, chart_curve_color, style_chart_axes


class SpectrumAxis(pg.AxisItem):
    def tickStrings(self, values, scale, spacing):
        labels = super().tickStrings([0.0 if value == 0 else value for value in values], scale, spacing)
        return [label if value >= 0 else "" for value, label in zip(values, labels)]


def nearest_bin(frequencies, frequency):
    right = min(max(1, frequencies.searchsorted(frequency)), len(frequencies) - 1)
    left = right - 1
    return left if frequency - frequencies[left] <= frequencies[right] - frequency else right


class SpectrumWindow(QWidget):
    def __init__(self, parent, theme):
        super().__init__(parent, Qt.WindowType.Window | Qt.WindowType.WindowMinMaxButtonsHint
                         | Qt.WindowType.WindowCloseButtonHint)
        self.resize(1100, 650)
        self.signal = self.spectrum = None
        layout = QVBoxLayout(self)
        self.summary = QLabel(objectName="analysisContext", wordWrap=True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.hide()
        layout.addWidget(self.summary)
        controls = QHBoxLayout()
        self.zoom = QPushButton("框选放大", objectName="plotMode", checkable=True)
        self.zoom.toggled.connect(self._set_zoom)
        controls.addWidget(self.zoom)
        self.restore = QPushButton("恢复视图")
        self.restore.clicked.connect(self.restore_view)
        controls.addWidget(self.restore)
        controls.addStretch()
        layout.addLayout(controls)
        self.chart = pg.PlotWidget(enableMenu=False, axisItems={
            side: SpectrumAxis(side) for side in ("left", "bottom")
        })
        self.chart.showGrid(x=True, y=True, alpha=0.21)
        self.chart.hideButtons()
        self.chart.getAxis("left").enableAutoSIPrefix(False)
        self.chart.getAxis("bottom").enableAutoSIPrefix(False)
        # Keep the displayed polyline on the original bins at every zoom level.
        self.line = self.chart.plot(clipToView=True, connect="finite")
        self.markers = pg.ScatterPlotItem(size=7)
        self.chart.addItem(self.markers, ignoreBounds=True)
        self.hover_marker = pg.ScatterPlotItem(size=10, brush=None)
        self.chart.addItem(self.hover_marker, ignoreBounds=True)
        self.hover_marker.hide()
        self.chart.scene().sigMouseMoved.connect(self._show_sample)
        self.chart.getViewBox().sigRangeChanged.connect(self._clear_hover)
        self.chart.viewport().installEventFilter(self)
        layout.addWidget(self.chart, 1)
        self.detail = QLabel(objectName="analysisContext", wordWrap=True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        policy = self.detail.sizePolicy()
        policy.setVerticalPolicy(QSizePolicy.Policy.Minimum)
        self.detail.setSizePolicy(policy)
        layout.addWidget(self.detail)
        self.set_theme(theme)

    def set_result(self, signal, spectrum, window_name):
        self.signal, self.spectrum = signal, spectrum
        self.setWindowTitle(f"FFT 频谱分析 — {signal.name}")
        base = f"{spectrum.harmonics[0].frequency:.6g} Hz" if spectrum.harmonics else "—"
        self.summary.setText(f"基波频率（估算）{base}    ·    实际采样频率 {spectrum.sample_rate:.6g} Hz"
                             f"    ·    FFT {spectrum.points:,} 点    ·    {window_name}")
        self.summary.show()
        frequencies, amplitudes = spectrum.frequency, spectrum.amplitude
        self.line.setData(frequencies, amplitudes)
        bins = [nearest_bin(frequencies, item.frequency) for item in spectrum.harmonics]
        self.markers.setData(frequencies[bins], amplitudes[bins])
        peak = float(np.max(amplitudes, where=np.isfinite(amplitudes), initial=0.0))
        self.y_top = 1.06 * peak or 1.0
        if not isfinite(self.y_top):
            self.y_top = peak
        self.set_theme(self.theme)
        self.restore_view()

    def clear_result(self):
        self.close()
        self.signal = self.spectrum = None
        self.line.clear()
        self.markers.clear()
        self.summary.clear()
        self.summary.hide()
        self.detail.clear()

    def set_theme(self, key):
        self.theme = key
        theme = CHART_THEMES[key]
        self.chart.setBackground(theme["background"])
        style_chart_axes(self.chart.getPlotItem(), theme)
        self.chart.setLabel("bottom", "频率", units="Hz", color=theme["text"])
        unit = self.signal.unit if self.signal else ""
        self.chart.setLabel("left", "幅值（峰值）", units=escape(unit) or None, color=theme["text"])
        color = chart_curve_color(self.signal.color if self.signal else "#4DD8FF", key)
        self.line.setPen(pg.mkPen(color, width=1))
        self.markers.setPen(pg.mkPen(theme["marker"]))
        self.markers.setBrush(pg.mkBrush(theme["marker"]))
        self.hover_marker.setPen(pg.mkPen(theme["text"], width=1.5))

    def _set_zoom(self, enabled):
        view = self.chart.getViewBox()
        view.setMouseMode(pg.ViewBox.RectMode if enabled else pg.ViewBox.PanMode)
        if not enabled:
            view.rbScaleBox.hide()

    def restore_view(self):
        self.zoom.setChecked(False)
        self._set_zoom(False)
        self._clear_hover()
        spectrum = self.spectrum
        if spectrum is not None:
            view = self.chart.getViewBox()
            view.axHistory.clear()
            view.axHistoryPointer = -1
            self.chart.setRange(xRange=(0, float(spectrum.frequency[-1])), yRange=(0, self.y_top), padding=0)

    def _show_sample(self, position):
        spectrum = self.spectrum
        view = self.chart.getViewBox()
        if spectrum is None or QApplication.mouseButtons() or not view.sceneBoundingRect().contains(position):
            self._clear_hover()
            return
        pos = view.mapSceneToView(position)
        frequencies, amplitudes = spectrum.frequency, spectrum.amplitude
        if not frequencies[0] <= pos.x() <= frequencies[-1]:
            self._clear_hover()
            return
        curve_y = np.interp(pos.x(), frequencies, amplitudes)
        if not isfinite(curve_y) or abs(view.mapViewToScene(QPointF(pos.x(), curve_y)).y() - position.y()) > 8:
            self._clear_hover()
            return
        index = nearest_bin(frequencies, pos.x())
        frequency, amplitude = frequencies[index], amplitudes[index]
        if not isfinite(amplitude):
            self._clear_hover()
            return
        self.hover_marker.setData([frequency], [amplitude])
        self.hover_marker.show()
        unit = f" {self.signal.unit}" if self.signal.unit else ""
        QToolTip.showText(QCursor.pos(), f"FFT 频点 {frequency:.7g} Hz\n峰值 {amplitude:.7g}{unit}",
                          self.chart)

    def _clear_hover(self):
        if self.hover_marker.isVisible():
            self.hover_marker.hide()
            QToolTip.hideText()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Leave:
            self._clear_hover()
        return super().eventFilter(watched, event)

    def closeEvent(self, event):
        self._clear_hover()
        super().closeEvent(event)
