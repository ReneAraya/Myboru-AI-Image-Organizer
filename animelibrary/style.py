import re


DARK = """
QWidget { color: #e7edf7; font-family: "Segoe UI"; font-size: 10pt; }
QMainWindow, QDialog, QWidget#workspace { background: #101420; }
QLabel[muted="true"] { color: #a5b1c8; }
QFrame#processBanner { background: #181e2d; border: 1px solid #39445b; border-radius: 6px; }
QFrame#errorBanner { background: #751f34; border: 1px solid #ed8292; border-radius: 6px; }
QFrame#errorBanner QLabel { color: #fff2f3; }
QLabel#errorTitle { font-weight: 700; }
QGroupBox[locationHeading="true"] { font-weight: 700; }
QLineEdit[highlightedDestination="true"] { border: 2px solid #ed8292; }
QLabel#analysisStep { padding: 5px; border: 1px solid #39445b; border-radius: 5px; }
QLabel#analysisStep[phaseState="active"] { color: #f0ebff; background: #2a2340; border-color: #b59af9; }
QLabel#analysisStep[phaseState="done"] { color: #9de0c4; }
QLabel#analysisStep[phaseState="skipped"] { color: #a5b1c8; border-style: dashed; }
QLabel#analysisStep[phaseState="paused"] { color: #f3dc9b; }
QLabel#analysisStep[phaseState="error"], QLabel#analysisStep[phaseState="cancelled"] { color: #ffaabb; }
QLabel#statusText { color: #c3b4fa; font-weight: 600; }
QLabel#imageTypeBadge { color: #37270f; background: #f3dc9b; font-weight: 600; padding: 3px 6px; border-radius: 4px; }
QToolButton#personPortrait { border: none; padding: 3px; background: transparent; }
QLabel#removeGroupDrop { border: 1px dashed #a5b1c8; border-radius: 6px; padding: 5px; }
QToolButton#personPortrait:hover, QToolButton#personPortrait:checked, QToolButton#personPortrait:focus { color: #c9b7ff; text-decoration: underline; }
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
QWidget#organizationActions QPushButton, QPushButton[compact="true"] { padding: 4px 8px; }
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
QPushButton#tagButton[pendingProposal="true"] { border-style: dashed; border-color: #a88aea; }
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
QScrollArea#searchChips, QScrollArea#imageLabelBar { border: none; background: #101420; }
QWidget#chipContainer, QWidget#imageLabelContent { background: #101420; }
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
QCheckBox#filterSelectAll::indicator:indeterminate { background: #3c2d5f; border: 2px solid #e1d3ff; }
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
QProgressBar#fileBannerProgress { background: transparent; border: none; }
QProgressBar#fileBannerProgress::chunk { background: #3c2d5f; border-radius: 5px; }
QScrollArea#imageLabelBar QScrollBar:horizontal { height: 10px; background: #141924; margin: 0px; }
QScrollArea#imageLabelBar QScrollBar::handle:horizontal { background: #4a5570; border-radius: 4px; min-width: 24px; }
QScrollArea#imageLabelBar QScrollBar::add-line:horizontal, QScrollArea#imageLabelBar QScrollBar::sub-line:horizontal { width: 0px; }
QScrollBar:vertical { width: 12px; background: #141924; margin: 1px; }
QScrollBar::handle:vertical { border-radius: 4px; min-height: 28px; background: #4a5570; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
QToolTip { background: #222a3c; color: #f3eeff; border: 1px solid #4a5570; }
"""


# Each row maps the original Arte color to Vida real and Ambos.
COLOR_VARIANTS = (
    ("#101420", "#151515", "#111920"),
    ("#111623", "#121212", "#10181d"),
    ("#141924", "#191919", "#162127"),
    ("#161b28", "#1b1b1b", "#19242a"),
    ("#171e2d", "#1e1e1e", "#1b282f"),
    ("#181e2d", "#202020", "#1e292f"),
    ("#1a2030", "#232323", "#1f2b30"),
    ("#1b2130", "#242424", "#202b31"),
    ("#201734", "#232323", "#161c2b"),
    ("#20283a", "#292929", "#27343b"),
    ("#222a3c", "#2b2b2b", "#26363d"),
    ("#232b40", "#2e2e2e", "#273943"),
    ("#293243", "#373737", "#33434a"),
    ("#2a3244", "#383838", "#354249"),
    ("#2c3548", "#3b3b3b", "#374950"),
    ("#2e3850", "#3e3e3e", "#304650"),
    ("#39445b", "#484848", "#445660"),
    ("#3c2d5f", "#414141", "#2d3851"),
    ("#443965", "#494949", "#34475b"),
    ("#4a5570", "#616161", "#506778"),
    ("#54617a", "#707070", "#5b7280"),
    ("#6544b8", "#484848", "#414b85"),
    ("#747f96", "#888888", "#899aa1"),
    ("#7659b5", "#666666", "#5a658a"),
    ("#7a58cc", "#525252", "#475784"),
    ("#846fbc", "#777777", "#647491"),
    ("#9e7ff0", "#9c9c9c", "#8494c0"),
    ("#a5b1c8", "#b8b8b8", "#aab8c0"),
    ("#a88aea", "#a3a3a3", "#8898c2"),
    ("#aa95ef", "#ababab", "#97a5cf"),
    ("#b59af9", "#bcbcbc", "#a6b1d7"),
    ("#c3b4fa", "#cccccc", "#bec9df"),
    ("#c9b7ff", "#d7d7d7", "#c0cbe8"),
    ("#d8e1f3", "#dddddd", "#d5e0e7"),
    ("#e1d3ff", "#dddddd", "#d2dbed"),
    ("#e7edf7", "#ebebeb", "#e4edf0"),
    ("#f0ebff", "#eeeeee", "#e9eff6"),
    ("#f1ebff", "#efefef", "#ecf0f7"),
    ("#f3eeff", "#f1f1f1", "#eef2f7"),
    ("#f4eaff", "#f4f4f4", "#edf2fa"),
    ("#f5edff", "#f5f5f5", "#f0f3fb"),
    ("#f5f1ff", "#f5f5f5", "#f1f4fb"),
    ("#344057", "#444444", "#41545f"),
    ("#2a2340", "#383838", "#29394d"),
    ("#20283b", "#2a2a2a", "#243740"),
    ("#9c9dab", "#b7b7b7", "#adbbc2"),
    ("#e9dcff", "#ebebeb", "#edf0fb"),
    ("#6645b1", "#555555", "#495781"),
    ("#7784a3", "#888888", "#7f91a3"),
)
THEME_COLORS = {
    "art": {},
    "real": {art: real for art, real, both in COLOR_VARIANTS},
    "both": {art: both for art, real, both in COLOR_VARIANTS},
}


def apply_theme(app, theme):
    if app.property("myboruTheme") == theme:
        return
    colors = THEME_COLORS[theme]
    stylesheet = re.sub(r"#[0-9a-f]{6}\b", lambda match: colors.get(match[0], match[0]), DARK)
    app.setProperty("myboruTheme", theme)
    app.setStyleSheet(stylesheet)
    for window in app.topLevelWidgets():
        window.update()
