"""Editable EEPROM settings, explicit writes, and Excel interchange."""
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel, QEvent, QModelIndex, QRegularExpression, QSortFilterProxyModel, QSignalBlocker, Qt, Signal,
)
from PySide6.QtGui import QColor, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QAbstractItemDelegate, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton, QSpinBox,
    QStyledItemDelegate, QTableView, QVBoxLayout, QWidget, QSplitter, QGroupBox, QPlainTextEdit, QListWidget,
)

from .config import INT16_MAX, INT16_MIN, Parameter
from .eeprom import Job, OUT_OF_RANGE_STATUS
from .parameter_excel import InputRangeError, input_integer, load_entries, save_workbook
from .theme import current_colors

WRITE_COLUMN = 3
READ_COLUMN = 4
STATUS_COLUMN = 6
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
        if orientation == Qt.Orientation.Horizontal and section == 0 and role == Qt.ItemDataRole.ToolTipRole:
            return INDEX_HELP
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        spec = row.parameter
        column = index.column()
        if role == Qt.ItemDataRole.ToolTipRole:
            parts = [spec.description, f"范围 {spec.minimum}～{spec.maximum}，默认 {spec.default}"]
            if column == 0:
                parts.insert(0, INDEX_HELP)
            if column == WRITE_COLUMN:
                parts.append("回车写入设备，离开单元格保留待写值")
            parts.extend((row.range_error, row.error))
            return "\n".join(part for part in parts if part)
        different = row.value is not None and row.device is not None and row.device != row.value
        pending = row.edited
        if role == Qt.ItemDataRole.BackgroundRole and column in (WRITE_COLUMN, READ_COLUMN):
            if different or (pending and column == WRITE_COLUMN):
                return QColor(current_colors()["warning_bg"])
        out_of_range = bool(row.range_error) or row.device_status == OUT_OF_RANGE_STATUS
        if role == Qt.ItemDataRole.ForegroundRole:
            if (column == STATUS_COLUMN and out_of_range) or (column == READ_COLUMN and row.error):
                return QColor(current_colors()["error"])
        if out_of_range:
            state = "超范围"
        else:
            state = row.error or ("待写入" if different or pending else "一致" if row.device is not None else "未读取")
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
        actions = QHBoxLayout()
        self.read_button = QPushButton("读取全部")
        self.download_button = QPushButton("写入全部")
        self.read_button.clicked.connect(self.read_all)
        self.download_button.clicked.connect(self.write_all)
        actions.addStretch()
        self.modified_button = QPushButton("仅写修改项")
        self.modified_button.clicked.connect(self.write_modified)
        for button in (self.read_button, self.modified_button, self.download_button):
            actions.addWidget(button)
        self.file_buttons = []
        for name, action in (("新增参数", self.add_parameter), ("导入 Excel", self.import_excel),
                             ("导出 / 备份 Excel", self.export_excel), ("比较备份", self.compare_files)):
            button = QPushButton(name)
            button.clicked.connect(action)
            self.file_buttons.append(button)
            actions.addWidget(button)
        layout.addLayout(actions)
        filters = QHBoxLayout()
        self.search = QLineEdit(placeholderText="搜索参数、索引或说明")
        self.group = QComboBox()
        self.format = QComboBox()
        self.format.addItems(["十进制", "十六进制"])
        filters.addWidget(self.search, 1)
        self.difference_count = QLabel(objectName="muted")
        filters.addWidget(self.difference_count)
        filters.addWidget(self.format)
        layout.addLayout(filters)
        self.table = QTableView()
        self.table.verticalHeader().hide()
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(True)
        self.table.setTabKeyNavigation(True)
        self.table.setItemDelegate(ParameterDelegate(self))
        self.table.installEventFilter(self)
        self.splitter = QSplitter()
        groups = QGroupBox("参数分组")
        groups_layout = QVBoxLayout(groups)
        self.group.setParent(groups)
        self.group.hide()
        self.group_list = QListWidget()
        self.group_list.currentRowChanged.connect(self.group.setCurrentIndex)
        groups_layout.addWidget(self.group_list)
        self.splitter.addWidget(groups)
        self.splitter.addWidget(self.table)
        self.splitter.setCollapsible(1, False)
        detail = QGroupBox("参数详情")
        detail_layout = QVBoxLayout(detail)
        self.detail = QLabel(wordWrap=True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        detail_layout.addWidget(self.detail)
        self.read_selected = QPushButton("读取选中参数")
        self.read_selected.clicked.connect(lambda: self._submit([Job(self._selected().parameter.index)]))
        detail_layout.addWidget(self.read_selected)
        self.single = QPushButton("写入选中参数")
        self.single.clicked.connect(lambda: self.write_one(self._selected().parameter.index))
        detail_layout.addWidget(self.single)
        self.restore = QPushButton("恢复为读取值")
        self.restore.clicked.connect(self.restore_value)
        detail_layout.addWidget(self.restore)
        detail_layout.addStretch()
        self.splitter.addWidget(detail)
        self.splitter.setSizes([150, 870, 240])
        self.splitter.setStretchFactor(1, 1)
        layout.addWidget(self.splitter, 1)

        footer = QHBoxLayout()
        self.status = QLabel("等待连接")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setObjectName("muted")
        footer.addWidget(self.status, 1)
        self.progress = QProgressBar()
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
        if watched is self.table and event.type() == QEvent.Type.KeyPress and event.key() in ENTER_KEYS:
            index = self.table.currentIndex()
            if index.isValid() and index.column() == WRITE_COLUMN:
                if not event.isAutoRepeat():
                    row = self.model.rows[self.proxy.mapToSource(index).row()]
                    self.write_one(row.parameter.index)
                return True
        return super().eventFilter(watched, event)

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
        for col, width in enumerate((65, 195, 100, 90, 85, 65, 80, 60)):
            self.table.setColumnWidth(col, width)
        self.table.horizontalHeader().setStretchLastSection(True)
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
        self.group.blockSignals(True)
        self.group.clear()
        self.group.addItem("全部分组", "")
        for group in dict.fromkeys(row.parameter.group for row in self.model.rows):
            self.group.addItem(group, group)
        self.group.setCurrentIndex(max(0, self.group.findData(selected)))
        self.group.blockSignals(False)
        with QSignalBlocker(self.group_list):
            self.group_list.clear()
            self.group_list.addItems([self.group.itemText(index) for index in range(self.group.count())])
            self.group_list.setCurrentRow(self.group.currentIndex())
        self.filter()

    def connection(self, connected):
        self.model.connected = connected
        if not connected:
            for row in self.model.rows:
                row.device = None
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
                self.group_list.setCurrentRow(self.group.currentIndex())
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
        self.progress.setRange(0, len(jobs))
        self.progress.setValue(0)
        self.status.setText("准备逐项写入并读回" if self.writing else "准备逐项读取")
        for job in jobs:
            row = self.model.rows[self.model.indices[job.index]]
            row.error = "等待发送"
            row.device_status = None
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
            self.detail.setText("选择参数查看范围和说明")
            return
        spec = row.parameter
        self.detail.setText(f"{spec.name}\n索引 {spec.index} / INT16\n范围 {spec.minimum}–{spec.maximum} {spec.unit}\n"
                            f"默认 {spec.default}\n{spec.description}\n{row.range_error or row.error}")

    def restore_value(self):
        row = self._selected()
        if self.restore.isEnabled() and row is not None:
            row.value, row.edited, row.error = row.device, False, ""
            row.range_error = ""
            row.device_status = None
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
            self.model.rows[self.model.indices[key]].error = "等待应答"
            self.model.notify(key)
            action = "写入并读回" if self.writing else "读取"
            self.status.setText(f"正在{action}索引 {key}（0x{key:04X}）")
        elif kind == "result":
            key, value, written, done, _, warning = data
            row = self.model.rows[self.model.indices[key]]
            row.device = value
            within_range = row.parameter.minimum <= value <= row.parameter.maximum
            if not warning:
                if written or (not row.edited and within_range):
                    row.value = value
                row.edited = row.edited and row.value != value
            row.error = warning or ("" if within_range else "读取值超出配置范围")
            self.model.notify(key)
            self.progress.setValue(done)
        elif kind == "failed":
            key, reason, written, actual, device_status = data
            row = self.model.rows[self.model.indices[key]]
            row.error = reason
            row.device_status = device_status
            if actual is not None or written:
                row.device = actual
            if written:
                row.edited = True
            self.model.notify(key)
        elif kind in ("finished", "aborted"):
            done, total, *rest = data
            if rest:
                pending, reason, failed = rest
                for key in pending:
                    self.model.rows[self.model.indices[key]].error = "未执行"
                index = f"索引 {failed}：" if failed is not None else ""
                self.status.setText(f"完成 {done}/{total} 项，操作停止。{index}{reason}")
            else:
                result = "写入并读回一致" if self.writing else "读取"
                self.status.setText(f"完成 {done}/{total} 项{result}")
            self.model.busy = False
            self._controls()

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

