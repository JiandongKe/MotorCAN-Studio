"""Standalone .xlsx interchange for EEPROM parameter definitions and setpoints."""
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from .config import INT16_MAX, INT16_MIN, Parameter, integer

SHEET = "EEPROM参数"
READ_VALUE = "读取值"
LEGACY_VALUE = "设定值"
HEADERS = ("索引", "参数名称", "分组", READ_VALUE, "最小值", "最大值", "默认值", "说明", "单位", "存储")


class InputRangeError(ValueError):
    pass


def input_integer(value, minimum, maximum, label, *, signed=False):
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"-?[0-9]{1,5}", value):
            value = int(value, 10)
        elif re.fullmatch(r"0[xX][0-9a-fA-F]{1,8}", value):
            signed_word = signed and len(value) <= 6
            value = int(value, 16)
            if signed_word and value > INT16_MAX:
                value -= 65536
    if type(value) is int and not minimum <= value <= maximum:
        raise InputRangeError(f"{label} 必须为 {minimum}～{maximum} 的整数")
    return integer(value, minimum, maximum, label)


def save_workbook(path, rows):
    workbook = Workbook()
    try:
        sheet = workbook.active
        sheet.title = SHEET
        sheet.append(HEADERS)
        sheet.freeze_panes = "D2"
        for cell, width in zip(sheet[1], (12, 25, 17, 15, 12, 12, 12, 40, 12, 10)):
            sheet.column_dimensions[get_column_letter(cell.column)].width = width
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="233546")
            cell.alignment = Alignment(horizontal="center")
        sheet.row_dimensions[1].height = 23
        for number, row in enumerate(rows, 2):
            spec = row.parameter
            sheet.append((spec.index, spec.name, spec.group, row.device, spec.minimum,
                          spec.maximum, spec.default, spec.description, spec.unit,
                          "是" if spec.stored else "否"))
            for column in (2, 3, 8, 9):
                # Names and descriptions are literal text even if they begin with '='.
                sheet.cell(number, column).data_type = "s"
            sheet.cell(number, 4).fill = PatternFill("solid", fgColor="E5F4FF")
        sheet.auto_filter.ref = sheet.dimensions
        with NamedTemporaryFile(dir=Path(path).parent, suffix=".xlsx", delete=False) as handle:
            temporary = Path(handle.name)
        try:
            workbook.save(temporary)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    finally:
        workbook.close()


def load_entries(path):
    try:
        workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        try:
            sheet = workbook[SHEET] if SHEET in workbook.sheetnames else workbook.active
            if sheet is None:
                raise ValueError("Excel 中没有工作表")
            return _read_rows(sheet.values)
        finally:
            workbook.close()
    except (InvalidFileException, BadZipFile, ParseError, KeyError, TypeError) as error:
        raise ValueError(f"无法读取 .xlsx 工作簿：{error}") from error


def _read_rows(rows):
    header = [str(value).strip() if value is not None else "" for value in next(rows, ())]
    supported = (*HEADERS, LEGACY_VALUE)
    active = [name for name in header if name in supported]
    if len(active) != len(set(active)):
        raise ValueError("Excel 表头含有重复列名")
    value_column = READ_VALUE if READ_VALUE in active else LEGACY_VALUE
    if "索引" not in active or value_column not in active:
        raise ValueError("Excel 第一行需要包含「索引」和「读取值」或旧表的「设定值」")
    entries, seen = [], set()
    for line, cells in enumerate(rows, 2):
        fields = dict(zip(header, cells))
        if all(fields.get(name) in (None, "") for name in supported):
            continue
        try:
            index = input_integer(fields.get("索引"), 0, 65535, "索引")
            if index in seen:
                raise ValueError(f"索引 {index} 重复")
            raw = fields.get(value_column)
            low = input_integer(fields.get("最小值") if fields.get("最小值") is not None else INT16_MIN,
                                INT16_MIN, INT16_MAX, "最小值", signed=True)
            high = input_integer(fields.get("最大值") if fields.get("最大值") is not None else INT16_MAX,
                                 low, INT16_MAX, "最大值", signed=True)
            target = None
            if raw is not None and not (isinstance(raw, str) and not raw.strip()):
                target = input_integer(raw, low, high, value_column, signed=True)
            default = fields.get("默认值")
            if default is None:
                default = target if target is not None else min(high, max(low, 0))
            default = input_integer(default, low, high, "默认值", signed=True)
            stored = fields.get("存储")
            if isinstance(stored, str):
                stored = stored.strip()
            if stored not in (None, "", "是", "否"):
                raise ValueError("「存储」必须填是或否")
            spec = Parameter.parse({
                "index": index, "name": fields.get("参数名称") or f"参数 {index}",
                "group": fields.get("分组") or "自定义", "type": "int16",
                "minimum": low, "maximum": high, "default": default,
                "description": fields.get("说明") or "", "unit": fields.get("单位") or "",
                "stored": stored != "否",
            })
        except ValueError as error:
            raise ValueError(f"Excel 第 {line} 行：{error}") from error
        seen.add(index)
        entries.append((spec, target))
    return entries

