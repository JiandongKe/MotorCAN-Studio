"""Waveform cursor selection, overlays and readout."""
from dataclasses import dataclass
from math import floor, log10, ulp

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QPushButton,
    QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

PICK_RADIUS = 10
CURSOR_COLORS = {
    "light": ("#1168A4", "#A95911", "#FFF2DC", "#422402"),
    "dark": ("#65BEFB", "#FFAD59", "#44301E", "#FFE4C1"),
    "black": ("#65BEFB", "#FFAD59", "#44301E", "#FFE4C1"),
}
CURSOR_HINT = "双击曲线选择 A、B 点"
RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter


@dataclass(frozen=True)
class SamplePoint:
    signal: str
    time: float
    value: float
    identity: tuple


def _time_digits(times, unit, maximum):
    # 主机时戳保守显示到微秒，纪元时戳还受浮点量化限制。
    precision = max(1e-6, *(ulp(stamp) for stamp in times))
    return max(0, min(maximum, floor(-log10(precision / unit))))


def delta_time(first, second):
    value = second - first
    absolute = abs(value)
    if absolute >= 0.1:
        unit, label, digits = 1, "s", 4
    elif absolute >= 0.001:
        unit, label, digits = 0.001, "ms", 3
    else:
        unit, label, digits = 0.000001, "μs", 0
    digits = _time_digits((first, second), unit, digits)
    return f"{value / unit:+.{digits}f} {label}"


def delta_value(first, second, unit):
    return f"{second - first:+.6g} {unit}".rstrip()


def nearest_trace_sample(curves, view_box, scene_position):
    """从绘图区的原始数据中判断鼠标命中的曲线和样点。"""
    click = view_box.mapSceneToView(scene_position)
    pixel_x, pixel_y = view_box.viewPixelSize()
    x_range, y_range = view_box.viewRange()
    if not (pixel_x > 0 and pixel_y > 0):
        return None
    best, best_distance = None, PICK_RADIUS**2
    for key, (x, y) in curves:
        if not len(x):
            continue
        cut = int(np.searchsorted(x, click.x()))
        if 0 < cut < len(x) and x[cut] != click.x() and not np.isfinite(y[cut-1:cut+1]).all():
            continue
        width = PICK_RADIUS * pixel_x
        left, right = np.searchsorted(x, (click.x() - width, click.x() + width))
        lo, hi = max(0, left - 1), min(len(x), right + 1)
        x, y = x[lo:hi], y[lo:hi]
        inside = ((x >= x_range[0]) & (x <= x_range[1]) &
                  (y >= y_range[0]) & (y <= y_range[1]))
        screen = np.column_stack(((x - click.x()) / pixel_x, (y - click.y()) / pixel_y))
        distances = np.where(inside, np.sum(screen**2, axis=1), np.inf)
        slot = int(np.argmin(distances))
        distance = distances[slot]
        if len(screen) > 1:
            starts, edges = screen[:-1], np.diff(screen, axis=0)
            length = np.sum(edges**2, axis=1)
            fraction = np.clip(-np.sum(starts * edges, axis=1) / np.where(length > 0, length, 1), 0, 1)
            near = np.sum((starts + fraction[:, None] * edges)**2, axis=1)
            near[~(inside[:-1] | inside[1:]) | ~np.isfinite(near)] = np.inf
            distance = min(distance, float(near.min()))
        if distance < best_distance:
            # 线段用于识别命中曲线，最终坐标只能来自实际样点。
            best = key, float(x[slot]), float(y[slot])
            best_distance = distance
    return best


class PlotMeasurement:
    def __init__(self, plot):
        self.plot = plot
        self.dots = [pg.ScatterPlotItem(size=11, pxMode=True, brush=pg.mkBrush(None)) for _ in range(2)]
        self.guides = [pg.PlotDataItem() for _ in range(2)]
        self.rule = pg.PlotDataItem()
        self.labels = [pg.TextItem(text=text, anchor=(0, 0)) for text in ("A", "B", "", "")]
        self.items = (*self.guides, self.rule, *self.dots, *self.labels)
        self.coordinates = ()
        self.guide_bottom = None
        for order, item in enumerate(self.items, 30):
            plot.addItem(item, ignoreBounds=True)
            item.setZValue(order)
            item.hide()

    def set_theme(self, key):
        *colors, fill, text = CURSOR_COLORS[key]
        for dot, guide, label, color in zip(self.dots, self.guides, self.labels, colors):
            dot.setPen(pg.mkPen(color, width=2))
            guide.setPen(pg.mkPen(color, width=1, style=Qt.PenStyle.DashLine))
            label.setColor("#101820" if key != "light" else "white")
            label.fill = pg.mkBrush(color)
        self.rule.setPen(pg.mkPen(colors[1], width=1, style=Qt.PenStyle.DashLine))
        for label in self.labels[2:]:
            label.setColor(text)
            label.fill = pg.mkBrush(fill)
            label.border = pg.mkPen(colors[1])

    def hide(self):
        for item in self.items:
            item.hide()

    def marker_at(self, scene_position):
        box = self.plot.vb
        hit, radius = None, PICK_RADIUS**2
        for index, (dot, point) in enumerate(zip(self.dots, self.coordinates)):
            if dot.isVisible():
                location = box.mapViewToScene(QPointF(*point))
                distance = (location.x() - scene_position.x())**2 + (location.y() - scene_position.y())**2
                if distance <= radius:
                    hit, radius = index, distance
        return hit

    def update(self, coordinates, valid, times, unit):
        if not coordinates:
            self.hide()
            return
        box = self.plot.vb
        (left, right), (bottom, top) = box.viewRange()
        dirty = coordinates != self.coordinates
        occupied = []
        visible = [False, False]
        for index, (dot, guide, label) in enumerate(zip(self.dots, self.guides, self.labels)):
            if index < len(coordinates):
                x, y = coordinates[index]
                visible[index] = valid[index] and left <= x <= right and bottom <= y <= top
                if dirty:
                    dot.setData([x], [y])
                if dirty or bottom != self.guide_bottom:
                    guide.setData([x, x], [bottom, y])
                if visible[index]:
                    pixel = box.mapViewToScene(QPointF(x, y))
                    occupied.append(QRectF(pixel.x() - 8, pixel.y() - 8, 16, 16))
            dot.setVisible(visible[index])
            guide.setVisible(visible[index])
            if not visible[index]:
                label.hide()
        if dirty and len(coordinates) == 2:
            (a, ya), (b, yb) = coordinates
            self.rule.setData([a, b, b], [ya, ya, yb])
            self.labels[2].setText(f"Δt = {delta_time(*times)}")
            self.labels[3].setText(f"ΔY = {delta_value(ya, yb, unit)}")
        elif len(coordinates) == 2:
            # 单位可在保持选点的情况下修改。
            dy = f"ΔY = {delta_value(coordinates[0][1], coordinates[1][1], unit)}"
            if self.labels[3].toPlainText() != dy:
                self.labels[3].setText(dy)
        self.coordinates, self.guide_bottom = coordinates, bottom
        joined = all(visible)
        self.rule.setVisible(joined)
        if not joined:
            for label in self.labels[2:]:
                label.hide()
        rect = box.sceneBoundingRect().adjusted(3, 3, -3, -3)
        for index, label in enumerate(self.labels[:2]):
            if visible[index]:
                scene = box.mapViewToScene(QPointF(*coordinates[index]))
                width, height = self._label_size(label)
                left_side = [(-width - 10, -height - 4), (-width - 10, 4)]
                right_side = [(10, -height - 4), (10, 4)]
                offsets = left_side + right_side if index == 0 else right_side + left_side
                self._place(label, scene, offsets, rect, occupied)
        if joined:
            (a, ya), (b, yb) = coordinates
            label = self.labels[2]
            width, height = self._label_size(label)
            scene = box.mapViewToScene(QPointF((a + b) / 2, ya))
            self._place(label, scene, [(-width / 2, -height - 8), (-width / 2, 8),
                                       (-width - 12, -height - 8), (12, -height - 8)], rect, occupied)
            label = self.labels[3]
            width, height = self._label_size(label)
            scene = box.mapViewToScene(QPointF(b, (ya + yb) / 2))
            self._place(label, scene, [(10, -height / 2), (-width - 10, -height / 2),
                                       (10, -height - 10), (10, 10)], rect, occupied)

    @staticmethod
    def _label_size(label):
        size = label.textItem.boundingRect()
        return size.width(), size.height()

    def _place(self, label, scene, offsets, bounds, occupied):
        width, height = self._label_size(label)
        if bounds.width() < width or bounds.height() < height:
            label.hide()
            return
        for dx, dy in offsets:
            x = min(max(bounds.left(), scene.x() + dx), bounds.right() - width)
            y = min(max(bounds.top(), scene.y() + dy), bounds.bottom() - height)
            rect = QRectF(x, y, width, height)
            if not any(rect.adjusted(-2, -2, 2, 2).intersects(other) for other in occupied):
                label.setPos(self.plot.vb.mapSceneToView(rect.topLeft()))
                label.show()
                occupied.append(rect)
                return
        label.hide()


class MeasurementPanel(QGroupBox):
    def __init__(self):
        super().__init__(objectName="cursorMeasure")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 5, 8, 7)
        layout.setSpacing(4)
        header = QHBoxLayout()
        header.addWidget(QLabel("游标测量", objectName="waveHeading"), 1)
        self.clear = QPushButton("清除选点", enabled=False)
        self.clear.setFixedHeight(26)
        header.addWidget(self.clear)
        layout.addLayout(header)

        signal = QHBoxLayout()
        signal.setSpacing(5)
        self.swatch = QLabel()
        self.swatch.setFixedSize(10, 10)
        self.swatch_color = None
        signal.addWidget(self.swatch)
        self.signal_name = QLabel("—", objectName="analysisValue", textFormat=Qt.TextFormat.PlainText)
        self.signal_name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        signal.addWidget(self.signal_name, 1)
        layout.addLayout(signal)

        self.table = QTableWidget(2, 3, objectName="cursorTable")
        self.table.setHorizontalHeaderLabels(("游标", "时间 (s)", "数值"))
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.ensurePolished()
        row_height = max(20, self.table.fontMetrics().height() + 4)
        for row, name in enumerate(("A", "B")):
            self.table.setRowHeight(row, row_height)
            for column, text in enumerate((name, "—", "—")):
                item = QTableWidgetItem(text)
                if column:
                    item.setTextAlignment(RIGHT)
                self.table.setItem(row, column, item)
        for column in (1, 2):
            self.table.horizontalHeaderItem(column).setTextAlignment(RIGHT)
        self.table.setFixedHeight(self.table.horizontalHeader().sizeHint().height() + 2 * row_height + 2)
        layout.addWidget(self.table)

        differences = QHBoxLayout()
        differences.setSpacing(5)
        self.differences = []
        for title in ("Δt", "ΔY"):
            card = QFrame(objectName="cursorDelta")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(7, 3, 7, 4)
            card_layout.setSpacing(0)
            card_layout.addWidget(QLabel(title, objectName="muted"))
            field = QLabel("—", objectName="cursorDeltaValue", textFormat=Qt.TextFormat.PlainText)
            field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            card_layout.addWidget(field)
            differences.addWidget(card, 1)
            self.differences.append(field)
        layout.addLayout(differences)
        self.hint = QLabel(CURSOR_HINT, objectName="muted", wordWrap=True)
        layout.addWidget(self.hint)

    def set_theme(self, key):
        for row, color in enumerate(CURSOR_COLORS[key][:2]):
            self.table.item(row, 0).setForeground(QColor(color))

    def show_points(self, name, color, unit, coordinates, valid, times):
        text = name or "—"
        if self.signal_name.text() != text:
            self.signal_name.setText(text)
            self.signal_name.setToolTip(name or "")
        if self.swatch_color != color:
            self.swatch_color = color
            if color is None:
                self.swatch.clear()
            else:
                swatch = QPixmap(10, 10)
                swatch.fill(color)
                self.swatch.setPixmap(swatch)
        self.clear.setEnabled(bool(coordinates))
        for index in range(2):
            if index >= len(coordinates):
                fields = "—", "—"
            elif not valid[index]:
                fields = "已失效", "—"
            else:
                x, y = coordinates[index]
                digits = _time_digits((times[index],), 1, 4)
                fields = f"{x:.{digits}f}", f"{y:.6g} {unit}".rstrip()
            for column, value in enumerate(fields, 1):
                item = self.table.item(index, column)
                if item.text() != value:
                    item.setText(value)
                    item.setToolTip(value)
        values = "—", "—"
        if len(coordinates) == 2 and all(valid):
            values = delta_time(*times), delta_value(coordinates[0][1], coordinates[1][1], unit)
        for label, value in zip(self.differences, values):
            if label.text() != value:
                label.setText(value)
                label.setToolTip(value)
        hint = "原始样点已被缓存淘汰" if valid and not all(valid) else "" if len(coordinates) == 2 else CURSOR_HINT
        if self.hint.text() != hint:
            self.hint.setText(hint)
        self.hint.setVisible(bool(hint))
