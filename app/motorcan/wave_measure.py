"""Point selection and delta annotations for one waveform plot."""
from dataclasses import dataclass

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QPointF, Qt

PICK_RADIUS = 10


@dataclass(frozen=True)
class SamplePoint:
    signal: str
    time: float
    value: float


def nearest_sample(curves, view_box, scene_position):
    """Return a displayed sample snapped to the closest visible line segment."""
    click = view_box.mapSceneToView(scene_position)
    pixel_x, pixel_y = view_box.viewPixelSize()
    x_range, y_range = view_box.viewRange()
    if not (pixel_x > 0 and pixel_y > 0):
        return None
    best, best_distance = None, PICK_RADIUS**2
    for key, curve in curves:
        x, y = curve.getData()
        if x is None or not len(x):
            continue
        cut = int(np.searchsorted(x, click.x()))
        if 0 < cut < len(x) and x[cut] != click.x() and not np.isfinite(y[cut-1:cut+1]).all():
            continue
        width = PICK_RADIUS * pixel_x
        left, right = np.searchsorted(x, (click.x() - width, click.x() + width))
        lo, hi = max(0, left - 1), min(len(x), right + 1)
        x, y = x[lo:hi], y[lo:hi]
        points = np.column_stack(((x - click.x()) / pixel_x, (y - click.y()) / pixel_y))
        inside = ((x >= x_range[0]) & (x <= x_range[1])
                  & (y >= y_range[0]) & (y <= y_range[1]))
        distances = np.sum(points**2, axis=1)
        distances[~inside | ~np.isfinite(distances)] = np.inf
        slot = int(np.argmin(distances))
        distance = distances[slot]
        if len(points) > 1:
            start, end = points[:-1], points[1:]
            edges = end - start
            length = np.sum(edges**2, axis=1)
            fraction = np.clip(-np.sum(start * edges, axis=1) /
                               np.where(length > 0, length, 1), 0, 1)
            near = start + fraction[:, None] * edges
            segment_distance = np.sum(near**2, axis=1)
            segment_distance[~(inside[:-1] | inside[1:]) | ~np.isfinite(segment_distance)] = np.inf
            hit = int(np.argmin(segment_distance))
            if segment_distance[hit] < distance:
                slot = hit + int(inside[hit + 1] and (fraction[hit] > 0.5 or not inside[hit]))
                distance = segment_distance[hit]
        if distance < best_distance:
            best = SamplePoint(key, float(x[slot]), float(y[slot]))
            best_distance = distance
    return best


class PlotMeasurement:
    def __init__(self, plot):
        self.points = []
        self.dots = pg.ScatterPlotItem(size=11)
        self.rule = pg.PlotDataItem()
        self.label = pg.TextItem(anchor=(0.5, 1.15))
        for order, item in enumerate((self.rule, self.dots, self.label), 30):
            plot.addItem(item, ignoreBounds=True)
            item.setZValue(order)
            item.hide()

    def set_theme(self, theme):
        self.dots.setPen(pg.mkPen(theme["marker"], width=2))
        self.dots.setBrush(pg.mkBrush(theme["background"]))
        self.rule.setPen(pg.mkPen(theme["marker"], width=1, style=Qt.PenStyle.DashLine))
        self.label.setColor(theme["text"])
        self.label.fill = pg.mkBrush(theme["background"])

    def toggle_at(self, position, view_box):
        if not self.dots.isVisible():
            return False
        distances = []
        for point in self.points:
            location = view_box.mapViewToScene(QPointF(point.time, point.value))
            distances.append((location.x() - position.x())**2 + (location.y() - position.y())**2)
        closest = min(range(len(distances)), key=distances.__getitem__)
        if distances[closest] > PICK_RADIUS**2:
            return False
        self.points.pop(closest)
        return True

    def append(self, point):
        if self.points and self.points[0].signal != point.signal:
            self.points.clear()
        self.points.append(point)
        self.points = self.points[-2:]

    def update(self, visible, unit, view_box):
        show = bool(self.points) and visible
        self.dots.setVisible(show)
        self.label.setVisible(show)
        self.rule.setVisible(show and len(self.points) == 2)
        if not show:
            return
        self.dots.setData([item.time for item in self.points], [item.value for item in self.points])
        unit = f" {unit}" if unit else ""
        first = self.points[0]
        label_x = first.time
        if len(self.points) == 1:
            text = f"t {first.time:.6g} s   Y {first.value:.6g}{unit}"
        else:
            second = self.points[1]
            self.rule.setData([first.time, second.time, second.time],
                              [first.value, first.value, second.value])
            label_x = (first.time + second.time) / 2
            text = (f"Δt {second.time - first.time:+.6g} s   "
                    f"ΔY {second.value - first.value:+.6g}{unit}")
        self.label.setText(text)
        scene = view_box.sceneBoundingRect()
        position = view_box.mapViewToScene(QPointF(label_x, first.value))
        size = self.label.textItem.boundingRect()
        if position.x() - scene.left() < size.width() / 2:
            anchor_x = 0
        elif scene.right() - position.x() < size.width() / 2:
            anchor_x = 1
        else:
            anchor_x = 0.5
        anchor_y = -0.15 if position.y() - scene.top() < size.height() * 1.2 else 1.15
        self.label.setAnchor((anchor_x, anchor_y))
        self.label.setPos(label_x, first.value)

