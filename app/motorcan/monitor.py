"""Receive and transmit panes for classical CAN."""
from collections import deque
import csv
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
import math
from itertools import count
import re

from PySide6.QtCore import QAbstractTableModel, QEvent, QItemSelectionModel, QModelIndex, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QPalette, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QPushButton, QSpinBox, QSplitter, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
    QTableView, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from .config import can_id
from .protocol import Frame, validate_monitor_frame
from .wire import SIM_DIAGNOSTIC
from .theme import FramedCheckBox, current_colors
from .recording import LEGACY_TRACE_HEADER, TRACE_HEADER
from .session import MonitorRow

LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
CENTER = Qt.AlignmentFlag.AlignCenter
RECEIVE_ALIGNMENT = (CENTER, CENTER, CENTER, CENTER, LEFT, RIGHT, RIGHT, RIGHT, CENTER)
TRANSMIT_ALIGNMENT = (CENTER, CENTER, CENTER, LEFT, RIGHT, RIGHT, LEFT)


class FrameModel(QAbstractTableModel):
    headers = ("CAN ID", "方向", "帧类型", "DLC", "Data", "间隔 (ms)", "计数", "频率 (Hz)", "时间戳")
    rows = ()
    chronological = False

    def __init__(self, table):
        super().__init__(table)
        table.ensurePolished()
        self.byte_font = QFont(table.font())
        self.byte_font.setFamilies(["Consolas", "Courier New"])
        self.byte_font.setStyleHint(QFont.StyleHint.Monospace)
        self.byte_font.setFixedPitch(True)

    def rowCount(self, parent=QModelIndex()):
        return len(self.rows) if not parent.isValid() else 0

    def columnCount(self, parent=QModelIndex()):
        return len(self.headers) if not parent.isValid() else 0

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation != Qt.Orientation.Horizontal or not 0 <= section < len(self.headers):
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return RECEIVE_ALIGNMENT[section]
        if section == 5 and role == Qt.ItemDataRole.ToolTipRole:
            return "同组最近两帧的到达间隔"

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return RECEIVE_ALIGNMENT[index.column()]
        row = self.rows[index.row()]
        frame = row.frame
        if index.column() == 4:
            if role == Qt.ItemDataRole.FontRole:
                return self.byte_font
            if role == Qt.ItemDataRole.ToolTipRole and row.changed:
                return "变化字节（从 0 开始） " + ", ".join(map(str, row.changed))
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        match index.column():
            case 0:
                return f"0x{frame.can_id:0{8 if frame.extended else 3}X}"
            case 1:
                return frame.direction
            case 2:
                return f"{'扩展' if frame.extended else '标准'} · {frame.kind}"
            case 3:
                return frame.dlc
            case 4:
                return frame.data.hex(" ").upper()
            case 5:
                return "—" if row.period_ms is None else f"{row.period_ms:.3f}"
            case 6:
                return f"{row.count:,}"
            case 7:
                return f"{1000 / row.period_ms:.2f}" if row.period_ms else "—"
            case 8:
                return datetime.fromtimestamp(frame.timestamp).strftime("%H:%M:%S.%f")[:-3] if frame.timestamp else "—"

    def apply(self, rows, chronological=False):
        ordered = tuple(rows) if chronological else tuple(sorted(rows, key=lambda row: row.key))
        if not chronological and not self.chronological and len(ordered) == len(self.rows) and all(
                a.key == b.key for a, b in zip(ordered, self.rows)):
            previous = self.rows
            self.rows = ordered
            start = end = -1
            column = 8
            for index, (old, new) in enumerate(zip(previous, ordered)):
                if old is new:
                    continue
                if end >= 0 and end + 1 != index:
                    self.dataChanged.emit(self.index(start, column), self.index(end, 8))
                    start, column = -1, 8
                first = 3 if old.frame.dlc != new.frame.dlc else 4 if (
                    old.frame.data != new.frame.data or old.changed != new.changed) else 5
                if start < 0:
                    start = index
                end, column = index, min(column, first)
            if end >= 0:
                self.dataChanged.emit(self.index(start, column), self.index(end, 8))
            return
        if chronological and self.chronological and self.rows and ordered:
            # 保留流水模式中仍在缓存里的行与选择，只移除滚出的历史并追加新帧。
            overlap = next((index + 1 for index, row in enumerate(ordered) if row.frame is self.rows[-1].frame), 0)
            expired = len(self.rows) - overlap
            if overlap and expired >= 0 and all(a.frame is b.frame for a, b in zip(self.rows[expired:], ordered)):
                if expired:
                    self.beginRemoveRows(QModelIndex(), 0, expired - 1)
                    self.rows = self.rows[expired:]
                    self.endRemoveRows()
                if len(ordered) > overlap:
                    self.beginInsertRows(QModelIndex(), overlap, len(ordered) - 1)
                    self.rows = ordered
                    self.endInsertRows()
                return

        table = self.parent()
        current = table.currentIndex()
        selected = self.rows[current.row()] if current.isValid() else None
        vertical = table.verticalScrollBar().value()
        horizontal = table.horizontalScrollBar().value()
        self.beginResetModel()
        self.rows = ordered
        self.chronological = chronological
        self.endResetModel()
        if selected is not None:
            for index, row in enumerate(ordered):
                if row.frame is selected.frame or (not chronological and row.key == selected.key):
                    table.selectionModel().setCurrentIndex(self.index(index, current.column()),
                                                           QItemSelectionModel.SelectionFlag.ClearAndSelect |
                                                           QItemSelectionModel.SelectionFlag.Rows)
                    break
        table.verticalScrollBar().setValue(vertical)
        table.horizontalScrollBar().setValue(horizontal)


class FrameDataDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        row = index.model().rows[index.row()]
        if not row.changed:
            super().paint(painter, option, index)
            return
        cell = QStyleOptionViewItem(option)
        self.initStyleOption(cell, index)
        cell.text = ""
        cell.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, cell, painter, cell.widget)
        fields = [f"{byte:02X}" for byte in row.frame.data]
        metrics = cell.fontMetrics
        left = cell.rect.x() + 4
        baseline = cell.rect.y() + (cell.rect.height() - metrics.height()) // 2 + metrics.ascent()
        painter.save()
        painter.setClipRect(cell.rect)
        painter.setFont(cell.font)
        selected = bool(cell.state & QStyle.StateFlag.State_Selected)
        foreground = cell.palette.color(QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text)
        for offset, field in enumerate(fields):
            painter.setPen(QColor(current_colors()["warning"]) if offset in row.changed else foreground)
            painter.drawText(left, baseline, field)
            left += metrics.horizontalAdvance(field + " ")
        painter.restore()


@dataclass(frozen=True)
class TransmitMessage:
    frame: Frame
    period_ms: int
    comment: str


class TransmitDialog(QDialog):
    def __init__(self, message, parent):
        super().__init__(parent)
        self.setWindowTitle("编辑发送报文" if message else "新增发送报文")
        self.setMinimumWidth(490)
        layout = QVBoxLayout(self)
        frame = message.frame if message else None
        form = QFormLayout()
        layout.addLayout(form)
        config = QHBoxLayout()
        self.identifier = QLineEdit(f"{frame.can_id:X}" if frame else f"{SIM_DIAGNOSTIC:03X}")
        self.identifier.setMaximumWidth(124)
        config.addWidget(self.identifier)
        config.addWidget(QLabel("长度 DLC"))
        self.length = QComboBox()
        self.length.addItems([str(i) for i in range(9)])
        self.length.setCurrentIndex(frame.dlc if frame else 8)
        config.addWidget(self.length)
        config.addStretch()
        form.addRow("CAN ID（十六进制）", config)

        self.extended = FramedCheckBox("扩展帧（29 位）", checked=bool(frame and frame.extended))
        self.remote = FramedCheckBox("远程请求（RTR）", checked=bool(frame and frame.kind == "远程"))
        types = QHBoxLayout()
        types.addWidget(self.extended)
        types.addWidget(self.remote)
        types.addStretch()
        form.addRow("经典 CAN", types)

        data_box = QGroupBox("数据字节（十六进制）")
        self.data_box = data_box
        data_row = QHBoxLayout(data_box)
        data_row.setSpacing(4)
        self.byte_fields = []
        payload = frame.data if frame else b""
        for index in range(8):
            pair = QVBoxLayout()
            pair.setSpacing(2)
            field = QLineEdit(f"{payload[index]:02X}" if index < len(payload) else "00")
            field.setMaxLength(2)
            field.setMinimumWidth(30)
            field.setAlignment(Qt.AlignmentFlag.AlignCenter)
            field.setAccessibleName(f"数据字节 {index}")
            pair.addWidget(field)
            pair.addWidget(QLabel(str(index), alignment=Qt.AlignmentFlag.AlignCenter))
            data_row.addLayout(pair, 1)
            self.byte_fields.append(field)
        paste = QPushButton("批量输入…")
        paste.clicked.connect(self._paste_data)
        data_row.addWidget(paste, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addWidget(data_box)

        controls = QFormLayout()
        layout.addLayout(controls)
        self.period = QSpinBox()
        self.period.setRange(0, 60000)
        self.period.setSuffix(" ms")
        self.period.setValue(message.period_ms if message else 0)
        self.period.setToolTip("0 ms 为手动发送，5～60000 ms 可勾选周期发送")
        controls.addRow("发送周期", self.period)
        self.comment = QLineEdit(message.comment if message else "")
        controls.addRow("备注", self.comment)
        self.error = QLabel(wordWrap=True)
        self.error.hide()
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.length.currentIndexChanged.connect(self._update_data_fields)
        self.remote.toggled.connect(self._update_data_fields)
        self._update_data_fields()
        self.identifier.setFocus()
        self.identifier.selectAll()

    def _update_data_fields(self, *_):
        self.data_box.setEnabled(not self.remote.isChecked())
        for index, field in enumerate(self.byte_fields):
            field.setEnabled(index < self.length.currentIndex())

    def _show_error(self, message):
        self.error.setText(message)
        self.error.show()

    def _paste_data(self):
        text, accepted = QInputDialog.getText(self, "批量输入数据", "十六进制字节（例如 01 02 03）")
        if not accepted:
            return
        try:
            payload = bytes.fromhex(text)
        except ValueError:
            self._show_error("请输入完整的十六进制字节")
            return
        if len(payload) > len(self.byte_fields):
            self._show_error("经典 CAN 数据帧最多 8 字节")
            return
        for index, value in enumerate(payload):
            self.byte_fields[index].setText(f"{value:02X}")
        self.length.setCurrentIndex(len(payload))
        self.error.hide()

    def accept(self):
        text = self.identifier.text().strip().removesuffix("h").removesuffix("H")
        extended = self.extended.isChecked()
        dlc = self.length.currentIndex()
        remote = self.remote.isChecked()
        period = self.period.value()
        try:
            identifier = can_id(text if text.lower().startswith("0x") else f"0x{text}", extended, "CAN ID")
            payload = bytearray()
            if not remote:
                for index, field in enumerate(self.byte_fields[:dlc]):
                    value = field.text().strip()
                    if not re.fullmatch(r"[0-9a-fA-F]{2}", value):
                        raise ValueError(f"数据字节 {index} 需要填写两位十六进制数")
                    payload.append(int(value, 16))
            frame = Frame(0, identifier, extended, dlc, bytes(payload), "TX", "远程" if remote else "数据")
            validate_monitor_frame(frame)
            if 0 < period < 5:
                raise ValueError("发送周期须为 5～60000 ms，手动发送请填 0")
        except ValueError as error:
            self._show_error(str(error))
            return
        self.message = TransmitMessage(frame, period, self.comment.text().strip())
        super().accept()


class MonitorHeader(QHeaderView):
    def __init__(self, parent):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.drag = None

    def mousePressEvent(self, event):
        x = event.position().x()
        if event.button() == Qt.MouseButton.LeftButton:
            for right in range(1, self.count()):
                if abs(x - self.sectionViewportPosition(right)) <= 5:
                    self.drag = x, right - 1, right, self.sectionSize(right - 1), self.sectionSize(right)
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.drag is None:
            super().mouseMoveEvent(event)
            return
        start, left, right, left_width, right_width = self.drag
        minimum = self.minimumSectionSize()
        delta = max(minimum - left_width, min(right_width - minimum, round(event.position().x() - start)))
        self.resizeSection(left, left_width + delta)
        self.resizeSection(right, right_width - delta)
        event.accept()

    def mouseReleaseEvent(self, event):
        if self.drag is not None and event.button() == Qt.MouseButton.LeftButton:
            self.drag = None
            event.accept()
            return
        super().mouseReleaseEvent(event)


class MonitorPage(QWidget):
    transmit = Signal(str, object)
    recording = Signal(bool)
    view_changed = Signal()
    clear_requested = Signal()

    @staticmethod
    def sequence_rows(frames):
        recent = {}
        for frame in frames:
            key = (*frame.key, frame.direction, frame.kind)
            previous = recent.get(key)
            period = None if previous is None else (frame.timestamp - previous.frame.timestamp) * 1000
            changed = () if previous is None else tuple(
                index for index, value in enumerate(frame.data)
                if index >= len(previous.frame.data) or previous.frame.data[index] != value)
            row = MonitorRow(key, frame, 1 if previous is None else previous.count + 1,
                             period if period is not None and period >= 0 else None, changed)
            recent[key] = row
            yield row

    def __init__(self):
        super().__init__()
        self.entries = []
        self.tokens = count(1)
        self.counts, self.active = {}, set()
        self.online = False
        self.flex_columns = {}
        self.file_directory = ""
        self.live_rows, self.live_trace = (), ()
        self.replay_file = None
        self.replay_frames = None
        self.replay_timer = QTimer(self, interval=20)
        self.replay_timer.timeout.connect(self._replay_tick)
        self.replay_buffer = deque(maxlen=2000)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(5)
        self.monitor_toggle = QPushButton(checkable=True, checked=True, objectName="primary")
        self.monitor_toggle.toggled.connect(self._toggle_monitor)
        self._toggle_monitor(True)
        toolbar.addWidget(self.monitor_toggle)
        self.clear_button = QPushButton("清空")
        self.clear_button.clicked.connect(self._clear_display)
        toolbar.addWidget(self.clear_button)
        self.view_mode = QComboBox()
        self.view_mode.addItems(["ID 聚合", "时间流水"])
        self.view_mode.currentIndexChanged.connect(self.view_changed)
        toolbar.addWidget(self.view_mode)
        self.id_filter = QLineEdit(placeholderText="CAN ID（十六进制）")
        self.id_filter.setMinimumWidth(76)
        self.id_filter.setMaximumWidth(200)
        self.id_filter.textChanged.connect(self._render)
        toolbar.addWidget(self.id_filter, 1)
        self.trace_record = QPushButton("记录报文", checkable=True)
        self.trace_record.toggled.connect(self.recording)
        toolbar.addWidget(self.trace_record)
        self.replay = QPushButton("离线回放…")
        self.replay.clicked.connect(self._choose_replay)
        toolbar.addWidget(self.replay)
        self.end_replay = QPushButton("返回实时", enabled=False)
        self.end_replay.clicked.connect(self._end_replay)
        toolbar.addWidget(self.end_replay)
        layout.addLayout(toolbar)
        self.preview_mode = QComboBox()
        for endian, label in (("big", "大端"), ("little", "小端")):
            for signed, dtype in ((True, "INT16"), (False, "UINT16")):
                self.preview_mode.addItem(f"{dtype} · {label}", (endian, signed))
        self.preview_mode.currentIndexChanged.connect(self._preview)
        toolbar.addWidget(self.preview_mode)
        for control in (self.monitor_toggle, self.clear_button, self.view_mode, self.id_filter,
                        self.trace_record, self.replay, self.end_replay, self.preview_mode):
            control.setFixedHeight(32)
        toolbar.addStretch()
        self.split = QSplitter(Qt.Orientation.Vertical)
        self.split.setHandleWidth(6)
        self.split.setChildrenCollapsible(False)
        layout.addWidget(self.split, 1)
        self.table, self.model = self._history_table()
        self.table.selectionModel().currentChanged.connect(self._preview)
        receive = QGroupBox("接收报文", objectName="compactModule")
        receive_layout = QVBoxLayout(receive)
        receive_layout.setContentsMargins(6, 5, 6, 6)
        receive_layout.setSpacing(4)
        receive_layout.addWidget(self.table, 1)
        preview = QWidget(objectName="monitorDecode")
        preview_layout = QVBoxLayout(preview)
        preview_layout.setContentsMargins(6, 4, 6, 4)
        preview_layout.setSpacing(3)
        metadata = QHBoxLayout()
        self.preview_value = QLabel("选择报文查看解析", wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        self.preview_bytes = QLabel(objectName="muted", textFormat=Qt.TextFormat.PlainText)
        self.preview_bytes.setFont(self.model.byte_font)
        metadata.addWidget(self.preview_value, 1)
        metadata.addWidget(self.preview_bytes)
        preview_layout.addLayout(metadata)
        decoded = QHBoxLayout()
        decoded.setSpacing(5)
        self.preview_pairs = [QLabel(objectName="monitorWord") for _ in range(4)]
        for pair in self.preview_pairs:
            decoded.addWidget(pair, 1)
            pair.hide()
        preview_layout.addLayout(decoded)
        receive_layout.addWidget(preview)
        self.split.addWidget(receive)

        panes = QTabWidget(objectName="canTransmitTabs")
        command_page = QWidget()
        command_layout = QVBoxLayout(command_page)
        command_layout.setContentsMargins(6, 5, 6, 6)
        command_layout.setSpacing(5)
        bar = QHBoxLayout()
        bar.setSpacing(5)
        for name, title, action in (("new", "新增", lambda: self._edit(None)),
                                    ("edit", "编辑", self._edit_selected),
                                    ("delete", "删除", self._delete),
                                    ("once", "发送一次", self._send_once)):
            button = QPushButton(title, objectName="primary" if name == "once" else "")
            button.setFixedHeight(32)
            button.clicked.connect(action)
            setattr(self, name, button)
            bar.addWidget(button)
        bar.addStretch()
        command_layout.addLayout(bar)
        self.tx_table = QTableWidget(0, 7)
        self.tx_table.setHorizontalHeaderLabels(("CAN ID", "帧类型", "DLC", "Data", "周期 (ms)", "计数", "备注"))
        self._set_table_options(self.tx_table)
        for column, alignment in enumerate(TRANSMIT_ALIGNMENT):
            self.tx_table.horizontalHeaderItem(column).setTextAlignment(alignment)
        self.tx_table.currentCellChanged.connect(self._controls)
        self.tx_table.cellDoubleClicked.connect(lambda row, _column: self._edit_selected())
        shortcut = QShortcut(QKeySequence("Space"), self.tx_table)
        shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        shortcut.activated.connect(self._send_once)
        command_layout.addWidget(self.tx_table)
        panes.addTab(command_page, "发送列表")
        self.history_table, self.history_model = self._history_table()
        panes.addTab(self.history_table, "发送记录")
        self.split.addWidget(panes)
        self.split.setStretchFactor(0, 1)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([650, 350])
        self._controls()

    def showEvent(self, event):
        super().showEvent(event)
        for table in (self.table, self.history_table):
            if table.viewport() in self.flex_columns:
                continue
            self._size_columns(table, ("0x1FFFFFFF", "RX", "扩展 · 远程", "8", "FF FF FF FF FF FF FF FF",
                                       "1000.000", "999,999", "2000.00", "20:00:00.000"), stretch=4, data_column=4)
        if self.tx_table.viewport() not in self.flex_columns:
            self._size_columns(self.tx_table, ("0x1FFFFFFF", "扩展 · 远程", "8", "FF FF FF FF FF FF FF FF",
                                               "  60000", "999,999", "备注"), stretch=6, data_column=3)

    @staticmethod
    def _set_table_options(table):
        table.setObjectName("canMonitorTable")
        table.setHorizontalHeader(MonitorHeader(table))
        table.setWordWrap(False)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(27)
        table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        table.setAlternatingRowColors(True)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)

    def _size_columns(self, table, samples, *, stretch, data_column):
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        table_metrics, header_metrics = table.fontMetrics(), header.fontMetrics()
        widths = []
        for column, sample in enumerate(samples):
            title = table.model().headerData(column, Qt.Orientation.Horizontal)
            metrics = QFontMetrics(self.model.byte_font) if column == data_column else table_metrics
            width = max(metrics.horizontalAdvance(sample), header_metrics.horizontalAdvance(title)) + 16
            if table is not self.tx_table:
                width = max(width, (85, 48, 88, 48, 0, 90, 88, 90, 120)[column])
            widths.append(width)
            if column != stretch:
                table.setColumnWidth(column, width)
        viewport = table.viewport()
        if viewport not in self.flex_columns:
            viewport.installEventFilter(self)
        self.flex_columns[viewport] = table, stretch, widths[stretch]
        self._fit_column(viewport, viewport.width())

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Type.Resize and watched in self.flex_columns
                and event.size().width() != event.oldSize().width()):
            self._fit_column(watched, event.size().width())
        return super().eventFilter(watched, event)

    def _fit_column(self, viewport, available):
        table, flexible, minimum = self.flex_columns[viewport]
        reserved = sum(table.columnWidth(i) for i in range(table.model().columnCount()) if i != flexible)
        width = max(minimum, available - reserved)
        if flexible == 4:
            width = max(minimum, min(width, 280))
        if table.columnWidth(flexible) != width:
            table.setColumnWidth(flexible, width)

    def _history_table(self):
        table = QTableView()
        self._set_table_options(table)
        model = FrameModel(table)
        table.setModel(model)
        table.setItemDelegateForColumn(4, FrameDataDelegate(table))
        return table, model

    def apply(self, rows, history=()):
        self.live_rows, self.live_trace = tuple(rows), history
        if self.replay_frames is None:
            self._render()

    @property
    def live_updates(self):
        return self.monitor_toggle.isChecked() and self.replay_frames is None

    def _toggle_monitor(self, enabled):
        self.monitor_toggle.setText("停止监控" if enabled else "开始监控")
        icon = QStyle.StandardPixmap.SP_MediaStop if enabled else QStyle.StandardPixmap.SP_MediaPlay
        self.monitor_toggle.setIcon(self.style().standardIcon(icon))
        self.view_changed.emit()

    def _clear_display(self):
        if self.replay_frames is None:
            self.clear_requested.emit()
            self.apply(())
        else:
            self.replay_buffer.clear()
            self._render()

    def _render(self, *_):
        needle = self.id_filter.text().strip().lower().removeprefix("0x")
        replay = self.replay_frames is not None
        chronological = replay or self.view_mode.currentIndex() == 1
        rows = self.sequence_rows(self.replay_buffer) if replay else self.live_trace if chronological else self.live_rows
        rows = tuple(row for row in rows if not needle or
                     needle in f"{row.frame.can_id:0{8 if row.frame.extended else 3}x}")
        self.model.apply((row for row in rows if chronological or row.frame.direction == "RX"), chronological)
        self.history_model.apply((row for row in rows if row.frame.direction == "TX"), chronological)
        self._preview()

    def _preview(self, *_):
        index = self.table.currentIndex()
        if not index.isValid() or index.row() >= len(self.model.rows):
            self.preview_value.setText("选择报文查看解析")
            self.preview_bytes.clear()
            for pair in self.preview_pairs:
                pair.hide()
            return
        row = self.model.rows[index.row()]
        frame = row.frame
        order, signed = self.preview_mode.currentData() or ("big", True)
        fields = [f"Byte{index}–{index + 1}  {int.from_bytes(frame.data[index:index + 2], order, signed=signed)}"
                  for index in range(0, len(frame.data) - 1, 2)] if frame.valid_data else []
        identifier = self.model.data(self.model.index(index.row(), 0))
        changed = ", ".join(str(offset) for offset in row.changed if offset < 8)
        self.preview_value.setText(f"报文解析 · {identifier} · {self.preview_mode.currentText()} · 变化字节 {changed or '—'}")
        raw = [f"{byte:02X}" for byte in frame.data[:8]]
        self.preview_bytes.setText("Byte0–7  " + " ".join(raw + ["--"] * (8 - len(raw))))
        for offset, pair in enumerate(self.preview_pairs):
            pair.setVisible(offset < len(fields))
            if offset < len(fields):
                pair.setText(fields[offset])

    def _choose_replay(self):
        path, _ = QFileDialog.getOpenFileName(self, "离线回放报文", self.file_directory, "CSV (*.csv)")
        if path:
            self.start_replay(path)

    def start_replay(self, path):
        self._end_replay()
        try:
            self.replay_file = open(path, newline="", encoding="utf-8-sig")
            reader = csv.reader(self.replay_file, strict=True)
            header = tuple(next(reader, ()))
            if header not in (TRACE_HEADER, LEGACY_TRACE_HEADER):
                raise ValueError("报文 CSV 表头无效")
            self.replay_frames = reader
            self.replay_monotonic = header == TRACE_HEADER
            self.replay_last_timestamp = None
            self.replay_buffer.clear()
            self.replay_pending = self._next_frame()
            self.replay_start = monotonic()
            self.replay_origin = self.replay_pending.received if self.replay_pending else 0
        except (OSError, ValueError, csv.Error) as error:
            self._end_replay()
            self.preview_value.setText(f"回放失败 · {error}")
            return False
        self.end_replay.setEnabled(True)
        if not self._replay_tick():
            return False
        if self.replay_pending is not None:
            self.replay_timer.start()
        return True

    def _next_frame(self):
        try:
            fields = next(self.replay_frames, None)
            if fields is None:
                return None
            if len(fields) != (len(TRACE_HEADER) if self.replay_monotonic else len(LEGACY_TRACE_HEADER)):
                raise ValueError("列数不符")
            if self.replay_monotonic:
                receipt = float(fields[-1])
                fields = fields[:-1]
            else:
                receipt = float(fields[0])
            timestamp, identifier, extended, dlc, data, direction, kind = fields
            timestamp, dlc = float(timestamp), int(dlc)
            if (not math.isfinite(timestamp) or not 0 <= timestamp <= 253402300799
                    or extended not in ("0", "1") or not 0 <= dlc <= (64 if kind == "FD" else 8)
                    or direction not in ("RX", "TX") or kind not in ("数据", "远程", "错误", "FD")):
                raise ValueError("报文字段无效")
            if (not math.isfinite(receipt) or receipt < 0 or (self.replay_last_timestamp is not None
                    and receipt < self.replay_last_timestamp)):
                raise ValueError("时间戳倒退")
            extended = extended == "1"
            payload = bytes.fromhex(data)
            if len(payload) != (0 if kind == "远程" else dlc):
                raise ValueError("DLC 与载荷长度不符")
            self.replay_last_timestamp = receipt
            return Frame(timestamp, can_id(identifier, extended), extended, dlc, payload, direction, kind, receipt)
        except (ValueError, csv.Error) as error:
            raise ValueError(f"第 {self.replay_frames.line_num} 行：{error}") from error

    def _replay_tick(self):
        try:
            now = monotonic() - self.replay_start + self.replay_origin
            changed = False
            for _ in range(500):
                frame = self.replay_pending
                if frame is None or frame.received > now:
                    break
                self.replay_buffer.append(frame)
                self.replay_pending = self._next_frame()
                changed = True
            if changed:
                self._render()
            if self.replay_pending is None:
                self.replay_timer.stop()
                self.replay_file.close()
                self.replay_file = None
            return True
        except (OSError, ValueError, csv.Error) as error:
            self._end_replay()
            self.preview_value.setText(f"回放失败 · {error}")
            return False

    def _end_replay(self):
        self.replay_timer.stop()
        if self.replay_file is not None:
            self.replay_file.close()
        self.replay_file = self.replay_frames = self.replay_pending = None
        self.end_replay.setEnabled(False)
        self._render()
        self.view_changed.emit()

    def connection(self, online):
        self.online = online
        self.trace_record.setEnabled(online)
        self.update_transmit(self.counts, self.active if online else set())

    def update_transmit(self, counts, active):
        self.counts, self.active = counts, active if self.online else set()
        for row, (token, message) in enumerate(self.entries):
            item = self.tx_table.item(row, 5)
            count_text = f"{counts.get(token, 0):,}"
            if item.text() != count_text:
                item.setText(count_text)
            if message.period_ms:
                check = self.tx_table.cellWidget(row, 4).findChild(FramedCheckBox)
                with QSignalBlocker(check):
                    check.setChecked(token in self.active)
                check.setEnabled(self.online)
        self._controls()

    def _controls(self, *_):
        row = self.tx_table.currentRow()
        selected = 0 <= row < len(self.entries)
        running = selected and self.entries[row][0] in self.active
        self.edit.setEnabled(selected and not running)
        self.delete.setEnabled(selected and not running)
        self.once.setEnabled(selected and self.online and self.entries[row][1].period_ms == 0)

    def _write_row(self, row, token, message):
        frame = message.frame
        values = (f"0x{frame.can_id:0{8 if frame.extended else 3}X}",
                  f"{'扩展' if frame.extended else '标准'} · {frame.kind}", str(frame.dlc), frame.data.hex(" ").upper(),
                  "" if message.period_ms else "0", "0", message.comment)
        for column, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setTextAlignment(TRANSMIT_ALIGNMENT[column])
            if column == 3:
                item.setFont(self.model.byte_font)
            self.tx_table.setItem(row, column, item)
        if message.period_ms:
            cell = QWidget()
            center = QHBoxLayout(cell)
            center.setContentsMargins(0, 0, 0, 0)
            check = FramedCheckBox(str(message.period_ms), toolTip="勾选开始周期发送，取消勾选停止")
            check.setEnabled(self.online)
            check.toggled.connect(lambda enabled: self._set_cycle(token, message, enabled))
            center.addWidget(check, alignment=Qt.AlignmentFlag.AlignCenter)
            self.tx_table.setCellWidget(row, 4, cell)
        else:
            self.tx_table.removeCellWidget(row, 4)
        self.tx_table.setCurrentCell(row, 0)
        self._controls()

    def add_message(self, message):
        token = next(self.tokens)
        row = len(self.entries)
        self.entries.append((token, message))
        self.tx_table.insertRow(row)
        self._write_row(row, token, message)

    def _edit_selected(self):
        if self.edit.isEnabled():
            self._edit(self.tx_table.currentRow())

    def _edit(self, row):
        dialog = TransmitDialog(self.entries[row][1] if row is not None else None, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if row is None:
            self.add_message(dialog.message)
        else:
            token = next(self.tokens)
            self.transmit.emit("raw_forget", self.entries[row][0])
            self.entries[row] = token, dialog.message
            self._write_row(row, token, dialog.message)

    def _delete(self):
        if self.delete.isEnabled():
            row = self.tx_table.currentRow()
            token, _ = self.entries.pop(row)
            self.transmit.emit("raw_forget", token)
            self.tx_table.removeRow(row)
            self._controls()

    def _send_once(self):
        if self.once.isEnabled():
            token, message = self.entries[self.tx_table.currentRow()]
            self.transmit.emit("raw_send", (token, message.frame))

    def _set_cycle(self, token, message, enabled):
        if not self.online:
            return
        if enabled:
            self.active.add(token)
            self.transmit.emit("raw_cycle", (token, message.frame, message.period_ms))
        else:
            self.active.discard(token)
            self.transmit.emit("raw_stop", token)
        self._controls()
