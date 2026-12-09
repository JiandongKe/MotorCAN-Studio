"""Editable EEPROM settings, explicit writes, and Excel interchange."""
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel, QEvent, QModelIndex, QRegularExpression, QSortFilterProxyModel, QSignalBlocker, Qt, QTimer, Signal,
)
from PySide6.QtGui import QColor, QPalette, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QAbstractItemDelegate, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QFrame, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QScrollArea, QSpinBox, QSplitter, QStyle, QStyledItemDelegate, QTableView, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from .config import INT16_MAX, INT16_MIN, Parameter
from .eeprom import EEPROM_INIT_TIMEOUT, Job, OUT_OF_RANGE_STATUS, is_eeprom_initialization
from .parameter_excel import InputRangeError, input_integer, load_entries, save_workbook
from .theme import current_colors

WRITE_COLUMN = 3
READ_COLUMN = 4
STATUS_COLUMN = 6
CENTER = Qt.AlignmentFlag.AlignCenter
LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
COLUMN_ALIGNMENTS = (CENTER, LEFT, LEFT, RIGHT, RIGHT, CENTER, CENTER, CENTER, LEFT)
COLUMN_WIDTHS = (50, 130, 66, 80, 76, 47, 94, 45, 127)
FLEX_COLUMNS = (1, 8)
ENTER_KEYS = (Qt.Key.Key_Return, Qt.Key.Key_Enter)
INDEX_HELP = "控制器协议分配的参数编号。导入后按 Excel 中的索引发送读写请求。"


@dataclass
class Row:
    parameter: Parameter
    value: int | None
    device: int | None = None
    edited: bool = False
    error: str = ""
    range_error: str = ""
    device_status: int | None = None
    initialized: bool = False
    activity: str = ""
    write_confirmation: object | None = None

    @property
    def can_write(self):
        return self.value is not None and not self.range_error

    @property
    def needs_write(self):
        return self.can_write and (self.edited or (self.device is not None and self.device != self.value))


class ParameterModel(QAbstractTableModel):
    HEADERS = ("索引", "参数名称", "分组", "待写入值", "读取值", "单位", "状态", "存储", "参数说明")
    SortRole = Qt.ItemDataRole.UserRole
    invalid = Signal(str)

    def __init__(self, parameters):
        super().__init__()
        self.rows = [Row(spec, spec.default) for spec in parameters]
        self.indices = {row.parameter.index: i for i, row in enumerate(self.rows)}
        self.hex = False
        self.busy = False
        self.connected = False

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.TextAlignmentRole:
            return COLUMN_ALIGNMENTS[section]
        if orientation == Qt.Orientation.Horizontal and section == 0 and role == Qt.ItemDataRole.ToolTipRole:
            return INDEX_HELP
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        spec = row.parameter
        column = index.column()
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return COLUMN_ALIGNMENTS[column]
        if role == Qt.ItemDataRole.ToolTipRole:
            parts = [spec.description, f"范围 {spec.minimum}～{spec.maximum}，默认 {spec.default}"]
            if column == 0:
                parts.insert(0, INDEX_HELP)
            text = self.data(index)
            if text and text not in parts:
                parts.insert(0, text)
            if column == WRITE_COLUMN:
                parts.append("回车写入设备，离开单元格保留待写值")
            parts.extend((row.range_error, row.error))
            return "\n".join(part for part in parts if part)
        different = row.value is not None and row.device is not None and row.device != row.value
        pending = row.edited
        out_of_range = bool(row.range_error) or row.device_status == OUT_OF_RANGE_STATUS
        if role == Qt.ItemDataRole.BackgroundRole:
            if out_of_range and column in (WRITE_COLUMN, STATUS_COLUMN):
                return QColor(current_colors()["error_bg"])
            if column == WRITE_COLUMN and (different or pending):
                return QColor(current_colors()["warning_bg"])
        if role == Qt.ItemDataRole.ForegroundRole:
            if (column == STATUS_COLUMN and (out_of_range or row.error)) or (column == READ_COLUMN and row.error):
                return QColor(current_colors()["error"])
            if column == STATUS_COLUMN:
                if row.initialized or row.write_confirmation is not None:
                    return QColor(current_colors()["success"])
                if row.activity:
                    return QColor(current_colors()["focus"])
        if out_of_range:
            state = "超范围"
        elif row.initialized:
            state = "初始化成功"
        elif row.write_confirmation is not None:
            state = "写入成功"
        else:
            state = row.activity or row.error or ("待写入" if different or pending else
                                                 "一致" if row.device is not None else "未读取")
        raw = (spec.index, spec.name, spec.group, row.value, row.device, spec.unit or "—", state,
               "是" if spec.stored else "否", spec.description)[column]
        if role == self.SortRole:
            return -1 if raw is None else raw
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            if raw is None:
                return ""
            if self.hex and column in (0, WRITE_COLUMN, READ_COLUMN):
                return f"0x{raw & 0xFFFF:04X}"
            return str(raw)

    def flags(self, index):
        flags = super().flags(index)
        if index.isValid() and index.column() == WRITE_COLUMN and not self.busy:
            flags |= Qt.ItemFlag.ItemIsEditable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if not index.isValid() or index.column() != WRITE_COLUMN or self.busy or role != Qt.ItemDataRole.EditRole:
            return False
        row = self.rows[index.row()]
        try:
            value = input_integer(value, row.parameter.minimum, row.parameter.maximum, "写入参数", signed=True)
        except InputRangeError as error:
            row.range_error = str(error)
            # 只刷新状态单元格，保留尚未改正的编辑框内容。
            status = self.index(index.row(), STATUS_COLUMN)
            self.dataChanged.emit(status, status)
            self.invalid.emit(row.range_error)
            return False
        except ValueError as error:
            self.invalid.emit(str(error))
            return False
        if value != row.value or row.range_error:
            self.stage(row, value)
        return True

    def stage(self, row, value):
        row.value = value
        row.edited = bool(row.range_error) or value != row.device
        row.range_error = ""
        row.error = ""
        row.device_status = None
        row.initialized = False
        row.activity = ""
        row.write_confirmation = None
        self.notify(row.parameter.index)

    def add(self, parameters):
        if not parameters:
            return
        first = len(self.rows)
        self.beginInsertRows(QModelIndex(), first, first + len(parameters) - 1)
        for spec in parameters:
            self.indices[spec.index] = len(self.rows)
            self.rows.append(Row(spec, spec.default))
        self.endInsertRows()

    def notify(self, key):
        i = self.indices[key]
        self.dataChanged.emit(self.index(i, 0), self.index(i, len(self.HEADERS) - 1))

    def refresh(self):
        if self.rows:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, len(self.HEADERS) - 1))


class ParameterFilter(QSortFilterProxyModel):
    def __init__(self):
        super().__init__()
        self.needle = ""
        self.group = ""
        self.setSortRole(ParameterModel.SortRole)

    def filterAcceptsRow(self, row, parent):
        spec = self.sourceModel().rows[row].parameter
        return ((not self.group or self.group == spec.group)
                and self.needle in f"{spec.index} 0x{spec.index:04x} {spec.name} {spec.group} {spec.description}".lower())


class ParameterDelegate(QStyledItemDelegate):
    def __init__(self, page):
        super().__init__(page)
        self.page = page

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if option.state & QStyle.StateFlag.State_Selected:
            if index.data(Qt.ItemDataRole.BackgroundRole) is not None:
                option.state &= ~QStyle.StateFlag.State_Selected
            color = index.data(Qt.ItemDataRole.ForegroundRole)
            if color is not None:
                option.palette.setColor(QPalette.ColorRole.HighlightedText, color)

    def createEditor(self, parent, option, index):
        if index.column() != WRITE_COLUMN:
            return super().createEditor(parent, option, index)
        editor = QLineEdit(parent)
        editor.setValidator(QRegularExpressionValidator(QRegularExpression(r"-?[0-9]{1,5}|0[xX][0-9a-fA-F]{1,4}"), editor))
        source = self.page.proxy.mapToSource(index)
        editor.parameter_index = self.page.model.rows[source.row()].parameter.index
        return editor

    def eventFilter(self, editor, event):
        key = getattr(editor, "parameter_index", None)
        if key is not None and event.type() == QEvent.Type.KeyPress and event.key() in ENTER_KEYS:
            if event.isAutoRepeat():
                return True
            source = self.page.model.index(self.page.model.indices[key], WRITE_COLUMN)
            if self.page.model.setData(source, editor.text()):
                self.closeEditor.emit(editor, QAbstractItemDelegate.EndEditHint.NoHint)
                self.page.write_one(key)
            return True
        # The stock delegate commits locally on focus loss or Tab.
        return super().eventFilter(editor, event)


class ParameterDialog(QDialog):
    def __init__(self, parent, indices):
        super().__init__(parent)
        self.setWindowTitle("新增 EEPROM 参数")
        self.indices = indices
        layout = QFormLayout(self)
        self.fields = {"name": QLineEdit(), "group": QLineEdit("自定义"), "description": QLineEdit()}
        for field, default in (("index", 0), ("default", 0), ("minimum", INT16_MIN), ("maximum", INT16_MAX)):
            spin = QSpinBox()
            limits = (0, 65535) if field == "index" else (INT16_MIN, INT16_MAX)
            spin.setRange(*limits)
            spin.setValue(default)
            self.fields[field] = spin
        self.fields["index"].setToolTip(INDEX_HELP)
        for field, caption in (("index", "索引"), ("name", "参数名称"), ("group", "分组"),
                               ("default", "初始设定值"), ("minimum", "最小值"),
                               ("maximum", "最大值"), ("description", "说明")):
            layout.addRow(caption, self.fields[field])
        self.stored = QCheckBox("写入 EEPROM", checked=True)
        layout.addRow("存储", self.stored)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.validate)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def validate(self):
        record = {key: field.value() if isinstance(field, QSpinBox) else field.text()
                  for key, field in self.fields.items()}
        try:
            self.parameter = Parameter.parse({**record, "type": "int16", "stored": self.stored.isChecked()})
            if self.parameter.index in self.indices:
                raise ValueError(f"索引 {self.parameter.index} 已存在")
        except ValueError as error:
            QMessageBox.warning(self, "参数无效", str(error))
            return
        self.accept()


class ParameterPage(QWidget):
    batch = Signal(object)
    cancel_requested = Signal()
    parameters_changed = Signal()

    def __init__(self):
        super().__init__()
        self.model = None
        self.file_directory = ""
        layout = QVBoxLayout(self)
        actions = QGroupBox("操作按钮", objectName="compactModule")
        action_layout = QVBoxLayout(actions)
        action_layout.setContentsMargins(8, 6, 8, 8)
        action_layout.setSpacing(5)
        transactions = QHBoxLayout()
        transactions.setSpacing(5)
        self.read_button = QPushButton("读取全部", objectName="eepromAction")
        self.download_button = QPushButton("写入全部", objectName="eepromWriteAll")
        self.read_button.clicked.connect(self.read_all)
        self.download_button.clicked.connect(self.write_all)
        self.modified_button = QPushButton("仅写修改项", objectName="eepromAction")
        self.modified_button.clicked.connect(self.write_modified)
        for button in (self.read_button, self.modified_button, self.download_button):
            button.setFixedHeight(32)
            transactions.addWidget(button, 1)
        action_layout.addLayout(transactions)

        files = QHBoxLayout()
        files.setSpacing(5)
        self.file_buttons = []
        for name, action in (("新增参数", self.add_parameter), ("导入 Excel", self.import_excel),
                             ("导出 / 备份 Excel", self.export_excel)):
            button = QPushButton(name)
            button.setFixedHeight(32)
            button.clicked.connect(action)
            self.file_buttons.append(button)
            files.addWidget(button, 1)
        action_layout.addLayout(files)
        compare = QPushButton("比较备份")
        compare.setFixedHeight(32)
        compare.clicked.connect(self.compare_files)
        self.file_buttons.append(compare)
        action_layout.addWidget(compare)

        center = QWidget()
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(6)
        filters = QHBoxLayout()
        filters.setSpacing(5)
        self.search = QLineEdit(placeholderText="搜索参数、索引或说明")
        self.group = QComboBox()
        self.format = QComboBox()
        self.format.addItems(["十进制", "十六进制"])
        self.search.setFixedHeight(32)
        self.format.setFixedHeight(32)
        filters.addWidget(self.search, 1)
        self.difference_count = QLabel(objectName="muted")
        filters.addWidget(self.difference_count)
        filters.addWidget(self.format)
        center_layout.addLayout(filters)
        self.table = QTableView(objectName="eepromTable")
        self.table.verticalHeader().hide()
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setHorizontalScrollMode(QTableView.ScrollMode.ScrollPerPixel)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSortingEnabled(True)
        self.table.setTabKeyNavigation(True)
        self.table.setItemDelegate(ParameterDelegate(self))
        self.table.installEventFilter(self)
        self._auto_widths = tuple(COLUMN_WIDTHS[column] for column in FLEX_COLUMNS)
        self.table.viewport().installEventFilter(self)
        center_layout.addWidget(self.table, 1)
        self.splitter = QSplitter()
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(5)
        groups = QGroupBox("参数分组")
        groups.setMinimumWidth(126)
        groups_layout = QVBoxLayout(groups)
        groups_layout.setContentsMargins(4, 4, 4, 4)
        self.group.setParent(groups)
        self.group.hide()
        self.group_list = QTreeWidget(objectName="eepromGroups")
        self.group_list.setColumnCount(2)
        self.group_list.setHeaderHidden(True)
        self.group_list.setRootIsDecorated(False)
        self.group_list.setUniformRowHeights(True)
        group_header = self.group_list.header()
        group_header.setStretchLastSection(False)
        group_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        group_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.group_list.currentItemChanged.connect(
            lambda item, _: self.group.setCurrentIndex(self.group_list.indexOfTopLevelItem(item)) if item else None)
        groups_layout.addWidget(self.group_list)
        self.splitter.addWidget(groups)
        self.splitter.addWidget(center)
        detail = QGroupBox("参数详情", objectName="compactModule")
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(8, 6, 8, 8)
        detail_layout.setSpacing(6)
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(3)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.detail_fields = []
        for name in ("参数名称", "参数说明", "参数索引", "参数分组", "数据类型", "物理单位",
                     "最小值", "最大值", "默认值", "是否存储"):
            field = QLabel("—", wordWrap=True, textFormat=Qt.TextFormat.PlainText)
            form.addRow(name, field)
            self.detail_fields.append(field)
        detail_layout.addLayout(form)
        values = QFormLayout()
        values.setHorizontalSpacing(10)
        values.setVerticalSpacing(3)
        self.detail_values = []
        for name in ("当前读取值", "待写入值"):
            value = QLabel("—", objectName="eepromValue", wordWrap=True, textFormat=Qt.TextFormat.PlainText)
            self.detail_values.append(value)
            values.addRow(QLabel(name, objectName="muted"), value)
        detail_layout.addLayout(values)
        detail_actions = QHBoxLayout()
        detail_actions.setSpacing(5)
        self.read_selected = QPushButton("读取选中参数", objectName="eepromAction")
        self.read_selected.setFixedHeight(32)
        self.read_selected.clicked.connect(lambda: self._submit([Job(self._selected().parameter.index)]))
        detail_actions.addWidget(self.read_selected, 1)
        self.single = QPushButton("写入选中参数")
        self.single.setFixedHeight(32)
        self.single.clicked.connect(lambda: self.write_one(self._selected().parameter.index))
        detail_actions.addWidget(self.single, 1)
        detail_layout.addLayout(detail_actions)
        self.restore = QPushButton("恢复为读取值")
        self.restore.setFixedHeight(32)
        self.restore.clicked.connect(self.restore_value)
        detail_layout.addWidget(self.restore)
        self.detail_note = QLabel(wordWrap=True, objectName="muted", textFormat=Qt.TextFormat.PlainText)
        detail_layout.addWidget(self.detail_note)
        detail_layout.addStretch()
        detail_scroll = QScrollArea()
        detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        detail_scroll.setWidgetResizable(True)
        detail_scroll.setMinimumWidth(260)
        detail_scroll.setWidget(detail)
        sidebar = QWidget()
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(6)
        sidebar_layout.addWidget(actions)
        sidebar_layout.addWidget(detail_scroll, 1)
        self.splitter.addWidget(sidebar)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([170, 800, 360])
        layout.addWidget(self.splitter, 1)

        footer = QHBoxLayout()
        self.status = QLabel("等待连接")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setObjectName("muted")
        footer.addWidget(self.status, 1)
        self.progress = QProgressBar(objectName="eepromProgress", format="%p% · %v/%m")
        footer.addWidget(self.progress)
        self.cancel = QPushButton("取消剩余项", toolTip="等待已发送的事务结束，已执行写入不会撤销")
        self.cancel.clicked.connect(self.cancel_requested)
        footer.addWidget(self.cancel)
        layout.addLayout(footer)
        self.search.textChanged.connect(self.filter)
        self.group.currentIndexChanged.connect(self.filter)
        self.format.currentIndexChanged.connect(self.change_format)
        self.apply(())

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize and watched is self.table.viewport():
            self._fit_columns(event.size().width())
        if watched is self.table and event.type() == QEvent.Type.KeyPress and event.key() in ENTER_KEYS:
            index = self.table.currentIndex()
            if index.isValid() and index.column() == WRITE_COLUMN:
                if not event.isAutoRepeat():
                    row = self.model.rows[self.proxy.mapToSource(index).row()]
                    self.write_one(row.parameter.index)
                return True
        return super().eventFilter(watched, event)

    def _fit_columns(self, available):
        header = self.table.horizontalHeader()
        # 仅扩展仍使用自动宽度的列，尊重用户手动调整的宽度。
        if tuple(header.sectionSize(column) for column in FLEX_COLUMNS) != self._auto_widths:
            return
        fixed = header.length() - sum(self._auto_widths)
        extra = max(0, available - fixed - sum(COLUMN_WIDTHS[column] for column in FLEX_COLUMNS))
        name_extra = extra * 55 // 100
        self._auto_widths = COLUMN_WIDTHS[1] + name_extra, COLUMN_WIDTHS[8] + extra - name_extra
        for column, width in zip(FLEX_COLUMNS, self._auto_widths):
            header.resizeSection(column, width)

    def apply(self, parameters, *, targets=None, pending=None):
        old_model = self.model
        old_proxy = getattr(self, "proxy", None)
        self.model = ParameterModel(parameters)
        connected = targets is not None and old_model is not None and old_model.connected
        if targets is not None:
            for row in self.model.rows:
                index = row.parameter.index
                row.value = targets[index]
                if connected and row.value is not None and index in old_model.indices:
                    previous = old_model.rows[old_model.indices[index]]
                    if previous.parameter.name == row.parameter.name:
                        row.device = previous.device
                row.edited = row.value is not None and (row.device != row.value if pending is None else index in pending)
        self.model.invalid.connect(self.status.setText)
        self.proxy = ParameterFilter()
        self.proxy.setSourceModel(self.model)
        self.table.setModel(self.proxy)
        self.table.selectionModel().currentChanged.connect(self._show_detail)
        self.model.dataChanged.connect(self._show_detail)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for column, width in enumerate(COLUMN_WIDTHS):
            header.resizeSection(column, width)
        self._auto_widths = tuple(COLUMN_WIDTHS[column] for column in FLEX_COLUMNS)
        self._fit_columns(self.table.viewport().width())
        self.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
        self._groups()
        self.change_format()
        self.connection(connected)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        if old_proxy is not None:
            old_proxy.deleteLater()
            old_model.deleteLater()

    def _groups(self):
        selected = self.group.currentData()
        counts = Counter(row.parameter.group for row in self.model.rows)
        self.group.blockSignals(True)
        self.group.clear()
        self.group.addItem("全部分组", "")
        for group in counts:
            self.group.addItem(group, group)
        self.group.setCurrentIndex(max(0, self.group.findData(selected)))
        self.group.blockSignals(False)
        with QSignalBlocker(self.group_list):
            self.group_list.clear()
            for name, count in (("全部分组", len(self.model.rows)), *counts.items()):
                item = QTreeWidgetItem((name, str(count)))
                item.setTextAlignment(1, RIGHT)
                self.group_list.addTopLevelItem(item)
        self.filter()

    def connection(self, connected):
        self.model.connected = connected
        if not connected:
            for row in self.model.rows:
                row.device = None
                row.initialized = False
                row.write_confirmation = None
            if not self.status.text().startswith("完成"):
                self.status.setText("等待连接 · 双击编辑写入参数，回车提交")
        else:
            self.status.setText("已连接 · 双击编辑写入参数，回车提交")
        self._controls()

    def _controls(self):
        ready = self.model.connected and not self.model.busy and bool(self.model.rows)
        for button in (self.read_button, self.download_button, self.modified_button):
            button.setEnabled(ready)
        for button in self.file_buttons:
            button.setEnabled(not self.model.busy)
        self.cancel.setEnabled(self.model.connected and self.model.busy)
        self.model.refresh()
        self._show_detail()

    def filter(self, *_):
        if self.model is not None:
            with QSignalBlocker(self.group_list):
                self.group_list.setCurrentItem(self.group_list.topLevelItem(self.group.currentIndex()))
            self.proxy.needle = self.search.text().strip().lower()
            self.proxy.group = self.group.currentData()
            self.proxy.invalidate()

    def change_format(self, *_):
        self.model.hex = self.format.currentIndex() == 1
        self.model.refresh()

    def _submit(self, jobs):
        if not self.model.connected:
            self.status.setText("请先连接设备 · 待写值已保留")
            return
        if self.model.busy or not jobs:
            return
        self.model.busy = True
        self.writing = jobs[0].value is not None
        self.initialization_result = ""
        self.failure_count = 0
        self.progress.setRange(0, len(jobs))
        self.progress.setValue(0)
        self.status.setText("准备逐项写入并读回" if self.writing else "准备逐项读取")
        for job in jobs:
            row = self.model.rows[self.model.indices[job.index]]
            row.error = ""
            row.device_status = None
            row.initialized = False
            row.activity = "等待发送"
            row.write_confirmation = None
        self._controls()
        self.batch.emit(jobs)

    def _selected(self):
        index = self.proxy.mapToSource(self.table.currentIndex())
        return self.model.rows[index.row()] if index.isValid() else None

    def _show_detail(self, *_):
        pending = sum(row.needs_write for row in self.model.rows)
        self.difference_count.setText(f"{pending} 项待写入")
        row = self._selected()
        ready = row is not None and not self.model.busy
        self.single.setEnabled(ready and self.model.connected and row.can_write)
        self.read_selected.setEnabled(ready and self.model.connected)
        self.restore.setEnabled(ready and row.device is not None and
                                row.parameter.minimum <= row.device <= row.parameter.maximum)
        if row is None:
            fields = ("—",) * len(self.detail_fields)
            values = ("—", "—")
            note = "选择参数查看详情"
        else:
            spec = row.parameter
            index = self.model.indices[spec.index]
            fields = (spec.name, spec.description, self.model.data(self.model.index(index, 0)), spec.group,
                      spec.type.upper(), spec.unit, spec.minimum, spec.maximum, spec.default, "是" if spec.stored else "否")
            values = []
            for column in (READ_COLUMN, WRITE_COLUMN):
                value = self.model.data(self.model.index(index, column))
                values.append(f"{value} {spec.unit}".rstrip() if value else "—")
            note = row.range_error or row.error or ("初始化成功" if row.initialized else row.activity)
        for label, value in zip(self.detail_fields, fields):
            label.setText(str(value) if value != "" else "—")
        for label, value in zip(self.detail_values, values):
            label.setText(value)
        self.detail_note.setText(note)
        self.detail_note.setVisible(bool(note))

    def restore_value(self):
        row = self._selected()
        if self.restore.isEnabled() and row is not None:
            row.value, row.edited, row.error = row.device, False, ""
            row.range_error = ""
            row.device_status = None
            row.activity = ""
            row.write_confirmation = None
            self.model.notify(row.parameter.index)

    def write_modified(self):
        jobs = [Job(row.parameter.index, row.value) for row in self.model.rows
                if row.needs_write]
        if not jobs:
            self.status.setText("没有待写入的修改项")
        self._submit(jobs)

    def compare_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "选择两个参数备份", self.file_directory, "Excel (*.xlsx)")
        if not paths:
            return
        if len(paths) != 2:
            self.status.setText("请选择两个参数备份")
            return
        try:
            old, new = ({spec.index: "空白" if value is None else value for spec, value in load_entries(path)}
                        for path in paths)
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "比较失败", str(error))
            return
        lines = [f"0x{key:04X}   {old.get(key, '—')} → {new.get(key, '—')}"
                 for key in sorted(old.keys() | new.keys()) if old.get(key) != new.get(key)]
        dialog = QDialog(self)
        dialog.setWindowTitle("参数备份差异")
        dialog.resize(520, 430)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QPlainTextEdit("\n".join(lines) if lines else "两个备份的参数值一致", readOnly=True))
        dialog.exec()

    def read_all(self):
        self._submit([Job(row.parameter.index) for row in self.model.rows])

    def write_all(self):
        jobs = [Job(row.parameter.index, row.value) for row in self.model.rows if row.can_write]
        if not jobs:
            self.status.setText("没有待写入的参数值")
            return
        if not self.model.connected or self.model.busy:
            return
        question = f"将向设备逐项写入 {len(jobs)} 个参数，包括未修改项。是否继续？"
        if any(is_eeprom_initialization(job.index, job.value) for job in jobs):
            question = f"本次写入包含 EEPROM 初始化指令，会将设备参数恢复为默认值。\n\n{question}"
        if QMessageBox.question(self, "确认写入全部", question, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self._submit(jobs)

    def write_one(self, key):
        row = self.model.rows[self.model.indices[key]]
        if row.range_error:
            self.status.setText(row.range_error)
            return
        if row.value is None:
            self.status.setText("请先填写待写入值")
            return
        self._submit([Job(key, row.value)])

    def event_update(self, event):
        kind, *data = event
        if kind == "cancelling":
            self.cancel.setEnabled(False)
            self.status.setText("将于当前事务结束后取消，已执行写入不能撤销。")
        elif kind == "pending":
            key, = data
            self.model.rows[self.model.indices[key]].activity = "正在写入" if self.writing else "正在读取"
            action = "写入并读回" if self.writing else "读取"
            self.status.setText(f"正在{action}索引 {key}（0x{key:04X}）")
            self.model.notify(key)
        elif kind == "result":
            key, value, written, done, _, warning = data
            row = self.model.rows[self.model.indices[key]]
            row.device = value
            row.activity = ""
            within_range = row.parameter.minimum <= value <= row.parameter.maximum
            if not warning:
                if written and is_eeprom_initialization(key, row.value):
                    row.initialized = True
                    self.initialization_result = "初始化成功"
                    # Clear the completed command so a later batch cannot submit it again.
                    row.value = value
                row.edited = row.edited and row.value != value
            row.error = warning or ("" if within_range else "读取值超出配置范围")
            if written and not row.error and not row.initialized:
                model = self.model
                confirmation = row.write_confirmation = object()
                QTimer.singleShot(1200, self, lambda: self._clear_write_confirmation(model, key, confirmation))
            self.model.notify(key)
            self.progress.setValue(done)
        elif kind == "failed":
            key, reason, written, actual, device_status, done = data
            row = self.model.rows[self.model.indices[key]]
            row.error = reason
            row.device_status = device_status
            if reason == EEPROM_INIT_TIMEOUT:
                self.initialization_result = reason
                row.activity = ""
            else:
                row.activity = "写入失败" if written else "读取失败"
            if done > self.progress.value():
                self.failure_count += 1
            if actual is not None or written:
                row.device = actual
            if written:
                row.edited = True
            self.model.notify(key)
            self.progress.setValue(done)
        elif kind in ("finished", "aborted"):
            done, total, *rest = data
            if kind == "aborted":
                pending, reason, failed = rest
                for key in pending:
                    row = self.model.rows[self.model.indices[key]]
                    row.error, row.activity = "未执行", ""
                index = f"索引 {failed}：" if failed is not None else ""
                counts = f"，成功 {done - self.failure_count} 项，失败 {self.failure_count} 项" if self.failure_count else ""
                self.status.setText(f"完成 {done}/{total} 项{counts}，操作停止。{index}{reason}")
            else:
                failures, last_failure = rest
                if self.initialization_result and total == 1:
                    status = self.initialization_result
                elif failures:
                    index, reason = last_failure
                    status = (f"已处理 {done}/{total} 项，成功 {done - failures} 项，失败 {failures} 项。"
                              f"索引 {index}：{reason}")
                elif self.initialization_result:
                    status = f"完成 {done}/{total} 项"
                else:
                    result = "写入并读回一致" if self.writing else "读取"
                    status = f"完成 {done}/{total} 项{result}"
                if self.initialization_result and self.initialization_result not in status:
                    status = f"{status}。{self.initialization_result}"
                self.status.setText(status)
            self.model.busy = False
            self._controls()

    def _clear_write_confirmation(self, model, key, confirmation):
        if self.model is model:
            row = model.rows[model.indices[key]]
            if row.write_confirmation is confirmation:
                row.write_confirmation = None
                model.notify(key)

    def _add_parameters(self, parameters):
        if parameters:
            self.model.add(parameters)
            self._groups()
            self.parameters_changed.emit()
            self._controls()

    def add_parameter(self):
        if self.model.busy:
            return
        dialog = ParameterDialog(self, self.model.indices)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._add_parameters((dialog.parameter,))
            self.status.setText(f"已新增参数索引 {dialog.parameter.index}")

    def import_excel(self):
        if self.model.busy:
            return
        path, _ = QFileDialog.getOpenFileName(self, "导入参数 Excel", self.file_directory, "Excel 工作簿 (*.xlsx)")
        if not path:
            return
        try:
            entries = load_entries(path)
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "导入失败", str(error))
            return
        if self.model.busy:
            return
        self.search.clear()
        self.group.setCurrentIndex(0)
        self.apply((spec for spec, _ in entries), targets={spec.index: value for spec, value in entries})
        self.parameter_source = str(Path(path).resolve())
        self.parameters_changed.emit()
        self.table.setToolTip(f"参数表来源：{self.parameter_source}。写入前请确认适用控制器及固件版本。")
        self.status.setText(f"已按 Excel 替换 {len(entries)} 项 · {Path(path).name} · 请核对适用板卡和版本")

    def export_excel(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出参数 Excel", str(Path(self.file_directory) / "EEPROM参数.xlsx"), "Excel 工作簿 (*.xlsx)")
        if not path:
            return
        path = Path(path)
        if path.suffix.lower() != ".xlsx":
            path = Path(str(path) + ".xlsx")
        try:
            save_workbook(path, self.model.rows)
            unread = sum(row.device is None for row in self.model.rows)
            message = f"已导出 {len(self.model.rows)} 项参数"
            if unread:
                message += f" · {unread} 项读取值留空"
            self.status.setText(message)
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "导出失败", str(error))

