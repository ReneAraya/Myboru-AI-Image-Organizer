DARK = """
QWidget { color: #e7edf7; font-family: "Segoe UI"; font-size: 10pt; }
QMainWindow, QDialog, QWidget#workspace { background: #101420; }
QLabel[muted="true"] { color: #a5b1c8; }
QLabel#statusText { color: #c3b4fa; font-weight: 600; }
QLabel#sectionTitle { color: #e7edf7; font-weight: 600; font-size: 12pt; }
QFrame#panel, QFrame#metric {
    background: #181e2d; border: 1px solid #293243; border-radius: 10px;
}
QFrame#metric QLabel { background: transparent; border: none; }
QLabel#metricValue { color: #f0ebff; font-size: 19pt; font-weight: 700; }
QPushButton {
    background: #222a3c; border: 1px solid #39445b; border-radius: 7px;
    padding: 8px 13px; font-weight: 600;
}
QPushButton:hover { background: #2e3850; border-color: #846fbc; }
QPushButton:pressed { background: #1a2030; }
QPushButton:focus { border-color: #aa95ef; }
QPushButton:disabled { color: #747f96; background: #1b2130; border-color: #2a3244; }
QPushButton#primary:enabled { background: #b59af9; color: #201734; border-color: #b59af9; }
QPushButton#primary:hover { background: #c9b7ff; }
QPushButton#primary:focus { border-color: #f4eaff; }
QPushButton:checked { background: #3c2d5f; border-color: #a88aea; color: #f5edff; }
QPushButton#tagButton, QPushButton#searchChip {
    text-align: left; padding: 4px 8px; font-weight: 400;
}
QPushButton#searchChip { background: #3c2d5f; border-color: #7659b5; color: #f5edff; }
QFrame#thumbnailSize {
    background: #222a3c; border: 1px solid #39445b; border-radius: 7px;
}
QFrame#thumbnailSize QLabel { background: transparent; }
QFrame#thumbnailSize QPushButton {
    background: transparent; border: 1px solid transparent; border-radius: 4px; padding: 2px 7px;
}
QFrame#thumbnailSize QPushButton:hover:enabled { background: #2e3850; }
QFrame#thumbnailSize QPushButton:pressed:enabled { background: #1a2030; }
QFrame#thumbnailSize QPushButton:focus { border-color: #aa95ef; }
QToolButton { border: 1px solid #39445b; border-radius: 5px; padding: 4px; background: #222a3c; }
QToolButton:hover { border-color: #a88aea; }
QScrollArea#searchChips { border: none; }
QWidget#chipContainer { background: #101420; }
QMenu { background: #181e2d; border: 1px solid #39445b; padding: 4px; }
QMenu::item { padding: 6px 20px; }
QMenu::item:selected { background: #443965; }
QMenu::item:disabled { color: #747f96; }
QMenu::separator { height: 1px; background: #39445b; margin: 4px 7px; }
QTabWidget::pane { border: 1px solid #293243; border-radius: 9px; top: -1px; }
QTabBar::tab {
    background: #161b28; color: #a5b1c8; padding: 9px 21px;
    border: 1px solid #293243; border-top-left-radius: 7px; border-top-right-radius: 7px;
}
QTabBar::tab:selected { background: #232b40; color: #f1ebff; border-bottom: 2px solid #b59af9; }
QLineEdit, QComboBox, QDoubleSpinBox, QListView, QPlainTextEdit, QTableView, QTreeView {
    background: #111623; alternate-background-color: #171e2d; border: 1px solid #2c3548;
    border-radius: 6px; selection-background-color: #443965; selection-color: #f3eeff;
}
QLineEdit, QComboBox, QDoubleSpinBox { min-height: 24px; padding: 4px 7px; }
QLineEdit:focus, QComboBox:focus, QDoubleSpinBox:focus { border-color: #aa95ef; }
QScrollArea { background: #101420; border: 1px solid #293243; border-radius: 7px; }
QCheckBox::indicator { width: 13px; height: 13px; border: 1px solid #54617a; border-radius: 3px; background: #111623; }
QCheckBox::indicator:checked { background: #9e7ff0; border: 2px solid #e1d3ff; }
QListWidget {
    background: #111623; alternate-background-color: #171e2d; border: 1px solid #2c3548;
    border-radius: 6px; selection-background-color: #443965; selection-color: #f3eeff;
}
QListWidget::item { padding: 4px 7px; }
QPlainTextEdit { font-family: "Consolas"; font-size: 9pt; padding: 4px; }
QHeaderView::section {
    background: #20283a; color: #d8e1f3; border: 0; padding: 6px 8px;
}
QProgressBar {
    background: #222a3c; border: 1px solid #39445b; border-radius: 5px;
    text-align: center; color: #f5f1ff; font-weight: 600;
}
QProgressBar::chunk { background: #7a58cc; border-radius: 4px; }
QProgressBar#taggingProgress::chunk { background: #6544b8; }
QScrollBar:vertical { width: 12px; background: #141924; margin: 1px; }
QScrollBar::handle:vertical { border-radius: 4px; min-height: 28px; background: #4a5570; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
QToolTip { background: #222a3c; color: #f3eeff; border: 1px solid #4a5570; }
"""
