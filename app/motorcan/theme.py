"""Application palettes, shared Qt styling, and matching chart colors."""
from string import Template

from PySide6.QtCore import QPointF
from PySide6.QtGui import QColor, QPainter, QPalette, QPen, QPolygonF
from PySide6.QtWidgets import QApplication, QCheckBox, QStyle, QStyleOptionButton

CHART_THEMES = {
    "dark": {"name": "深色", "background": "#101821", "axis": "#87A0B5",
             "text": "#C0D2DF", "marker": "#FFB454"},
    "light": {"name": "浅色", "background": "#F5F8FC", "axis": "#8294A8",
              "text": "#273B50", "marker": "#A65100"},
    "black": {"name": "纯黑", "background": "#000000", "axis": "#8294A8",
              "text": "#E5EDF4", "marker": "#FFBA63"},
}

UI_THEMES = {
    "dark": dict(
        window="#151D26", text="#DFE9F1", title="#F6FAFE", muted="#A6BDD0",
        panel="#1B2733", border="#304354", tab="#1A2530", active="#233546",
        control="#233140", control_border="#3C5165", hover="#31475A",
        pressed="#194B62", focus="#52CBF5", primary="#126689", primary_hover="#1781A5",
        disabled="#728698", disabled_bg="#1D2934", base="#111A23",
        alternate="#16212C", grid="#273746", selection="#24536C",
        header="#233241", scroll_track="#263646", scroll="#7894A9",
        scroll_hover="#96B3C9", scroll_pressed="#B4CCDE",
        eeprom_selection="#295670", eeprom_group="#244A65", eeprom_progress="#265C79",
        error_bg="#522D37", success="#82E6A0", warning="#F9BD70",
        warning_bg="#47361C", error="#FF8E98", stop_disabled="#432831", danger="#B42332", danger_hover="#8F1C29",
    ),
    "light": dict(
        window="#EDF2F7", text="#203449", title="#142538", muted="#50657B",
        panel="#E0E9F2", border="#A9B9CB", tab="#DCE6F0", active="#CBDFF0",
        control="#FAFCFE", control_border="#A0B3C7", hover="#DFECF7", button="#E7EEF5",
        pressed="#D0E8F7", focus="#206CA1", primary="#176B9E", primary_hover="#0B527B",
        disabled="#607284", disabled_bg="#E4EBF2", base="#FCFDFE",
        alternate="#EDF3F8", grid="#CFD9E4", selection="#CAE2F4",
        header="#E1EBF5", scroll_track="#DCE4EC", scroll="#8499AD",
        scroll_hover="#607D99", scroll_pressed="#426582",
        eeprom_selection="#AFD2EC", eeprom_group="#C7E0F3", eeprom_progress="#86B4D5",
        error_bg="#F9DFE2", success="#25804F", warning="#865100",
        warning_bg="#FFF0D4", error="#AD2836", stop_disabled="#F2DADD", danger="#C43D3D", danger_hover="#A23232",
    ),
    "black": dict(
        window="#000000", text="#E6EEF5", title="#FFFFFF", muted="#ACBAC8",
        panel="#101317", border="#3C434B", tab="#111419", active="#1D2A34",
        control="#171C22", control_border="#4A5865", hover="#273746",
        pressed="#153E50", focus="#60CEF6", primary="#116486", primary_hover="#14799E",
        disabled="#82909D", disabled_bg="#101316", base="#030405",
        alternate="#101316", grid="#252C33", selection="#20445C",
        header="#1B2229", scroll_track="#242B32", scroll="#778D9F",
        scroll_hover="#96ADBE", scroll_pressed="#B4C7D6",
        eeprom_selection="#244C67", eeprom_group="#203D54", eeprom_progress="#225574",
        error_bg="#49262F", success="#90E9A7", warning="#FFC17D",
        warning_bg="#463219", error="#FF9AA5", stop_disabled="#3B252B", danger="#B42332", danger_hover="#8F1C29",
    ),
}
for _colors in UI_THEMES.values():
    _colors.setdefault("button", _colors["control"])


def style_chart_axes(plot, theme):
    for side in ("left", "bottom", "right", "top"):
        axis = plot.getAxis(side)
        axis.setPen(theme["axis"])
        axis.setTextPen(theme["text"])


def chart_curve_color(color, theme):
    result = QColor(color)
    if theme == "light" and result.lightnessF() > 0.36:
        hue, saturation, _, alpha = result.getHslF()
        result.setHslF(hue, saturation, 0.36, alpha)
    return result


_STYLE = Template("""
QWidget {
    background: $window;
    color: $text;
    font-family: "Segoe UI", "Microsoft YaHei UI";
    font-size: 10pt;
}
QWidget#connectionBar {
    background: $panel;
    border: 1px solid $border;
    border-radius: 8px;
}
QWidget#connectionBar QLabel, QGroupBox QLabel, QCheckBox, QGroupBox, QStatusBar QLabel {
    background: transparent;
}
QLabel#appTitle { color: $title; font-size: 16pt; font-weight: 700; }
QLabel#muted { color: $muted; }
QFrame#metric { background: $panel; border: 1px solid $border; border-radius: 6px; }
QFrame#metric QLabel { background: transparent; }
QLabel#metricValue { color: $title; font-size: 15pt; font-weight: 600; }
QLabel#state { font-weight: 700; }
QTabWidget::pane { border: 1px solid $border; border-radius: 6px; }
QTabBar::tab {
    background: $tab;
    color: $muted;
    border-bottom: 2px solid transparent;
    padding: 8px 16px;
}
QTabBar::tab:selected { background: $active; color: $title; border-bottom-color: $focus; }
QPushButton, QLineEdit, QComboBox, QSpinBox {
    background: $control;
    border: 1px solid $control_border;
    border-radius: 4px;
    padding: 4px 8px;
    min-height: 20px;
}
QPushButton { background: $button; }
QPushButton:hover { background: $hover; }
QPushButton#plotMode:checked, QPushButton#plotCursor:checked, QPushButton#plotLink:checked {
    background: $pressed; border-color: $focus;
}
QPushButton#primary:enabled { background: $primary; border-color: $primary_hover; color: white; font-weight: 600; }
QPushButton#primary:enabled:hover { background: $primary_hover; }
QPushButton#waveCapture:enabled, QPushButton#motorSend:enabled {
    background: $primary; border-color: $primary_hover; color: white; font-weight: 600;
}
QPushButton#waveCapture:enabled:hover, QPushButton#motorSend:enabled:hover { background: $primary_hover; }
QPushButton#eepromAction:enabled {
    background: $primary; border-color: $primary_hover; color: white; font-weight: 600;
}
QPushButton#eepromAction:enabled:hover { background: $primary_hover; }
QPushButton#eepromWriteAll:enabled { background: #9A5417; border-color: #9A5417; color: white; font-weight: 600; }
QPushButton#eepromWriteAll:enabled:hover { background: #7D4210; }
QPushButton#motorStop:enabled { background: $danger; border-color: $danger; color: white; font-weight: 600; }
QPushButton#motorStop:enabled:hover { background: $danger_hover; }
QPushButton:disabled, QComboBox:disabled, QLineEdit:disabled { color: $disabled; border-color: $border; background: $disabled_bg; }
QPushButton#motorSend:disabled { background: $pressed; }
QPushButton#motorStop:disabled { background: $stop_disabled; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus { border-color: $focus; }
QComboBox QAbstractItemView { background: $control; selection-background-color: $selection; }
QGroupBox { border: 1px solid $border; border-radius: 6px; margin-top: 12px; padding: 10px 8px 6px; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 5px; }
QGroupBox#waveSignals, QGroupBox#signalAnalysis, QGroupBox#fftAnalysis,
QGroupBox#motorControl, QGroupBox#cursorMeasure { margin-top: 0; padding: 0; }
QLabel#motorHeading, QLabel#waveHeading { color: $title; font-size: 11pt; font-weight: 700; }
QGroupBox#motorControl QPushButton, QGroupBox#motorControl QComboBox, QGroupBox#motorControl QSpinBox {
    min-height: 16px; padding: 2px 6px;
}
QTableView, QTreeView {
    background: $base;
    alternate-background-color: $alternate;
    border: 1px solid $border;
    gridline-color: $grid;
    selection-background-color: $selection;
    selection-color: $text;
}
QHeaderView::section {
    background: $header;
    border: 0;
    border-right: 1px solid $border;
    padding: 6px;
    color: $text;
}
QGroupBox#compactModule { padding: 4px; }
QGroupBox#compactModule::title { font-weight: 600; }
QWidget#compactPanel { border: 1px solid $border; border-radius: 6px; }
QLabel#moduleHeading { font-weight: 600; }
QTabWidget#canTransmitTabs QTabBar::tab { padding: 5px 12px; }
QTableView#canMonitorTable { selection-background-color: $eeprom_selection; }
QTableView#canMonitorTable QHeaderView::section { padding: 4px 6px; font-weight: 600; }
QWidget#monitorDecode, QWidget#flashMetric { background: $panel; border-radius: 4px; }
QWidget#monitorDecode QLabel, QWidget#flashMetric QLabel { background: transparent; }
QLabel#monitorWord { background: $control; border-radius: 4px; padding: 3px 6px; font-weight: 600; }
QPlainTextEdit#flashLog { background: $base; border: 1px solid $border; border-radius: 4px; }
QLabel#flashPercent { font-size: 16pt; font-weight: 700; color: $focus; }
QLabel#flashStepName, QLabel#flashStepIcon { font-weight: 600; }
QLabel[tone="muted"] { color: $muted; }
QLabel[tone="focus"] { color: $focus; }
QLabel[tone="success"] { color: $success; }
QLabel[tone="warning"] { color: $warning; }
QLabel[tone="error"] { color: $error; }
QTableView#eepromTable { selection-background-color: $eeprom_selection; }
QTableView#eepromTable QHeaderView::section { font-weight: 600; padding: 5px 4px; }
QTreeWidget#eepromGroups { selection-background-color: $eeprom_group; }
QTreeWidget#eepromGroups::item { height: 28px; padding: 0 6px; }
QLabel#eepromValue { color: $title; font-size: 14pt; font-weight: 600; }
QLabel#analysisLabel { font-size: 9pt; }
QLabel#analysisValue { color: $title; font-weight: 600; }
QLabel#analysisNumber { color: $title; font-family: "Consolas", "Segoe UI", "Microsoft YaHei UI"; font-size: 9pt; font-weight: 600; }
QLabel#analysisContext { background: $active; border-radius: 4px; padding: 3px 6px; }
QGroupBox#fftAnalysis QLabel#analysisContext { font-size: 9pt; }
QTableWidget#harmonicTable, QTableWidget#harmonicTable QHeaderView::section { font-size: 9pt; }
QTableWidget#harmonicTable QHeaderView::section { padding: 3px 4px; }
QFrame#cursorDelta { background: $active; border-radius: 4px; }
QFrame#cursorDelta QLabel { background: transparent; }
QLabel#cursorDeltaValue { color: $focus; font-weight: 700; }
QTableView#cursorTable QHeaderView::section { padding: 2px 4px; }
QGroupBox#cursorMeasure QPushButton { min-height: 16px; padding: 2px 6px; }
QMenu { background: $control; border: 1px solid $border; }
QMenu::item { background: transparent; }
QMenu::item:selected { background: $selection; color: $text; }
QProgressBar { border: 1px solid $control_border; border-radius: 4px; text-align: center; min-width: 110px; }
QProgressBar::chunk { background: $focus; }
QProgressBar#eepromProgress { background: $base; color: $title; font-weight: 600; min-width: 140px; }
QProgressBar#eepromProgress::chunk { background: $eeprom_progress; border-radius: 3px; }
QProgressBar#flashProgress { background: $alternate; border-color: $control_border; }
QProgressBar#flashProgress::chunk { background: $disabled; border-radius: 3px; }
QProgressBar#flashProgress[phase="running"]::chunk { background: $primary; }
QProgressBar#flashProgress[phase="success"]::chunk { background: $success; }
QProgressBar#flashProgress[phase="failed"] { border-color: $error; }
QProgressBar#flashProgress[phase="failed"]::chunk { background: $error; }
QScrollBar { background: $scroll_track; border: 0; margin: 0; }
QScrollBar:vertical { width: 14px; }
QScrollBar:horizontal { height: 14px; }
QScrollBar::handle { background: $scroll; border-radius: 4px; }
QScrollBar::handle:vertical { min-height: 30px; }
QScrollBar::handle:horizontal { min-width: 30px; }
QScrollBar::handle:hover { background: $scroll_hover; }
QScrollBar::handle:pressed { background: $scroll_pressed; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; border: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QSplitter::handle { background: $border; }
QGroupBox#waveSignals QPushButton, QGroupBox#waveSignals QComboBox,
QGroupBox#signalAnalysis QComboBox, QGroupBox#fftAnalysis QComboBox, QGroupBox#fftAnalysis QPushButton {
    min-height: 18px; padding: 3px 6px;
}
QToolTip { background: $header; color: $text; border: 1px solid $control_border; }
""")

STYLESHEET = _STYLE.substitute(UI_THEMES["dark"])


def apply_application_theme(key):
    app = QApplication.instance()
    colors = UI_THEMES[key]
    palette = QPalette()
    role = QPalette.ColorRole
    for target, color in (
        (role.Window, "window"), (role.WindowText, "text"), (role.Base, "base"),
        (role.AlternateBase, "alternate"), (role.Text, "text"), (role.Button, "control"),
        (role.ButtonText, "text"), (role.Highlight, "selection"), (role.HighlightedText, "text"),
        (role.ToolTipBase, "header"), (role.ToolTipText, "text"), (role.Mid, "border"),
        (role.Light, "hover"), (role.Dark, "control_border"), (role.Shadow, "grid"),
        (role.Link, "focus"), (role.PlaceholderText, "muted"),
    ):
        palette.setColor(target, QColor(colors[color]))
    for target in (role.WindowText, role.Text, role.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, target, QColor(colors["disabled"]))
    app.setProperty("motorcanTheme", key)
    app.setPalette(palette)
    app.setStyleSheet(_STYLE.substitute(colors))


def current_colors():
    app = QApplication.instance()
    key = app.property("motorcanTheme") if app is not None else None
    return UI_THEMES.get(key, UI_THEMES["dark"])


def set_style_property(widget, name, value):
    if widget.property(name) != value:
        widget.setProperty(name, value)
        style = widget.style()
        style.unpolish(widget)
        style.polish(widget)
        widget.update()


class FramedCheckBox(QCheckBox):
    def __init__(self, *args, accent=False, **kwargs):
        super().__init__(*args, **kwargs)
        self._accent = accent

    def paintEvent(self, event):
        button = QStyleOptionButton()
        self.initStyleOption(button)
        box = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, button, self)
        box.adjust(0, 0, -1, -1)
        colors = current_colors()
        enabled = self.isEnabled()
        checked = self.isChecked()
        accent = self._accent and enabled
        border = "muted" if accent else "control_border"
        fill = "base" if enabled else "disabled_bg"
        check_color = colors["success"]
        if accent and checked:
            border = fill = "primary"
            check_color = "#FFFFFF"
        if self.hasFocus():
            border = "focus"
        painter = QPainter(self)
        painter.setPen(QColor(colors[border]))
        painter.setBrush(QColor(colors[fill]))
        painter.drawRect(box)
        if checked:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor(check_color), 1.6))
            left, top = box.x(), box.y()
            width, height = box.width(), box.height()
            painter.drawPolyline(QPolygonF([
                QPointF(left + width * 0.22, top + height * 0.52),
                QPointF(left + width * 0.42, top + height * 0.73),
                QPointF(left + width * 0.77, top + height * 0.26),
            ]))
        if button.text:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            button.rect = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxContents, button, self)
            self.style().drawControl(QStyle.ControlElement.CE_CheckBoxLabel, button, painter, self)
