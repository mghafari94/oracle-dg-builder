"""Complete Fusion palettes: never mix Windows dark text with light surfaces."""
import sys

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QPalette


COLORS = {
    "light": dict(bg="#F3F4F9", card="#FFFFFF", text="#1B1B21", muted="#5C5F6B",
                  line="#D5D8E4", field="#767A8E", button="#E6E8F4", hover="#D9DDF0", accent="#4355B9",
                  accent_hover="#34449E", on_accent="#FFFFFF", rail="#FFFFFF", rail_sel="#DDE1FF",
                  rail_text="#2C3040", log="#14161F", log_text="#E3E5F0", danger="#B3261E",
                  ok="#1B6B3A", warn="#8A5100", fail="#B3261E",
                  t1="#4355B9", t2="#00696E", t3="#7B4E9E", t4="#B3541E", t5="#2F6B3C", t6="#8E3B5A"),
    "dark": dict(bg="#121317", card="#1C1E26", text="#E4E5EE", muted="#A9ACBB",
                 line="#3A3D4A", field="#8E92A8", button="#2A2D3A", hover="#363A4B", accent="#B8C3FF",
                 accent_hover="#CBD2FF", on_accent="#0A1456", rail="#181A21", rail_sel="#2F3552",
                 rail_text="#DDE0F0", log="#0C0D12", log_text="#DDE0F0", danger="#FFB4AB",
                 ok="#8FDCA3", warn="#FFC878", fail="#FFB4AB",
                 t1="#3A4A9E", t2="#00595D", t3="#69408A", t4="#8F3F12", t5="#245A31", t6="#7A2F4B"),
}


def _controls(c):
    """Rules for the standard controls.  Skipped in native mode, where the Windows 11 style draws them."""
    return """
    QGroupBox { background: %(card)s; border: 1px solid %(line)s; border-radius: 8px;
                margin-top: 16px; padding: 14px 10px 8px; font-weight: 600; color: %(text)s; }
    QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 6px; color: %(accent)s; }
    QLineEdit, QComboBox, QSpinBox, QPlainTextEdit {
        background: %(card)s; color: %(text)s; border: 1px solid %(field)s; border-radius: 4px;
        padding: 5px 9px; min-height: 22px; selection-background-color: %(accent)s; selection-color: %(on_accent)s; }
    QComboBox QAbstractItemView { background: %(card)s; color: %(text)s; border: 1px solid %(line)s; border-radius: 6px;
        selection-background-color: %(rail_sel)s; selection-color: %(text)s; outline: none; padding: 4px; }
    QLineEdit:hover, QComboBox:hover, QSpinBox:hover { background: %(bg)s; }
    QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QPlainTextEdit:focus {
        border: 1px solid %(field)s; border-bottom: 2px solid %(accent)s; padding-bottom: 4px; }
    QPushButton { background: %(button)s; color: %(text)s; border: 1px solid %(line)s;
        border-radius: 4px; padding: 5px 16px; min-height: 22px; }
    QPushButton:hover { background: %(hover)s; }
    QPushButton:pressed { background: %(line)s; }
    QPushButton:focus { border: 2px solid %(accent)s; padding: 4px 15px; }
    QPushButton#primary { background: %(accent)s; color: %(on_accent)s; border: 1px solid %(accent)s; font-weight: 600; }
    QPushButton#primary:hover { background: %(accent_hover)s; border-color: %(accent_hover)s; }
    QPushButton#run { background: %(rail_sel)s; color: %(text)s; padding: 4px 14px; }
    QPushButton#run:hover { background: %(accent)s; color: %(on_accent)s; }
    QPushButton#danger { background: %(danger)s; color: %(card)s; border: 1px solid %(danger)s; font-weight: 600; }
    QPushButton:disabled, QPushButton#primary:disabled, QPushButton#danger:disabled,
    QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QPlainTextEdit:disabled {
        background: %(bg)s; color: %(muted)s; border: 1px solid %(line)s; }
    QCheckBox::indicator { width: 18px; height: 18px; border-radius: 4px; border: 1px solid %(field)s; background: %(card)s; }
    QCheckBox::indicator:checked { background: %(accent)s; border-color: %(accent)s; }
    QTableWidget { background: %(card)s; color: %(text)s; alternate-background-color: %(bg)s;
        gridline-color: %(line)s; border: 1px solid %(line)s; border-radius: 8px;
        selection-background-color: %(rail_sel)s; selection-color: %(text)s; }
    QHeaderView::section { background: %(card)s; color: %(muted)s; padding: 8px; border: none;
        border-bottom: 1px solid %(line)s; font-weight: 600; }
    QSpinBox::up-button, QSpinBox::down-button { width: 0; border: none; }
    QScrollBar:vertical { background: transparent; width: 12px; margin: 2px; }
    QScrollBar::handle:vertical { background: %(line)s; border-radius: 4px; min-height: 30px; }
    QScrollBar::handle:vertical:hover { background: %(muted)s; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
    QStatusBar { background: %(card)s; color: %(muted)s; border-top: 1px solid %(line)s; }
    QToolTip { background: %(card)s; color: %(text)s; border: 1px solid %(line)s; padding: 4px; }
    """ % c


def _custom(c):
    """Rules for DG Builder's own elements (header, navigation, tiles, log, chips); used in both styles."""
    return """
    * { font-size: 10pt; }
    QMainWindow, QDialog, QWidget#central { background: %(bg)s; color: %(text)s; }
    QLabel, QCheckBox { color: %(text)s; background: transparent; }
    QFrame#header { background: %(card)s; border-bottom: 1px solid %(line)s; }
    QLabel#title { color: %(text)s; font-size: 16pt; font-weight: 600; }
    QLabel#subtitle { color: %(muted)s; }
    QLabel#logo { background: %(accent)s; color: %(on_accent)s; border-radius: 8px; font-size: 13pt; font-weight: 700; }
    QFrame#rail { background: %(rail)s; border-right: 1px solid %(line)s; }
    QPushButton#nav { background: transparent; color: %(rail_text)s; border: none; border-left: 3px solid transparent;
        border-radius: 4px; padding: 9px 14px; text-align: left; }
    QPushButton#nav:hover { background: %(button)s; }
    QPushButton#nav:focus { border: 2px solid %(accent)s; padding: 7px 13px; }
    QPushButton#nav:checked { background: %(rail_sel)s; color: %(text)s; font-weight: 600; border-left: 3px solid %(accent)s; }
    QLabel#railhead { color: %(muted)s; font-size: 8pt; font-weight: 600; padding: 8px 14px 2px; }
    QProgressBar#job_bar { background: %(line)s; border: none; border-radius: 4px; min-height: 8px; max-height: 8px; }
    QProgressBar#job_bar::chunk { background: %(accent)s; border-radius: 4px; }
    QFrame#creds { background: %(card)s; border: 1px solid %(line)s; border-radius: 8px; }
    QTabWidget::pane { border: none; background: transparent; }
    QPlainTextEdit#log { background: %(log)s; color: %(log_text)s; border: none; border-radius: 8px; padding: 10px; }
    QScrollArea { border: none; background: transparent; }
    QSplitter::handle { background: transparent; height: 8px; }
    QLabel#card_title { color: %(text)s; font-weight: 600; }
    QLabel#big_ok { color: %(ok)s; font-size: 14pt; font-weight: 700; }
    QLabel#big_warn { color: %(warn)s; font-size: 14pt; font-weight: 700; }
    QLabel#big_fail { color: %(fail)s; font-size: 14pt; font-weight: 700; }
    QLabel#tile_title { color: white; font-size: 14pt; font-weight: 600; background: transparent; }
    QLabel#tile_text { color: rgba(255,255,255,0.9); background: transparent; }
    QLabel#tile_status { color: white; font-weight: 600; background: rgba(255,255,255,0.2); border-radius: 4px; padding: 3px 8px; }
    QLabel#tile_glyph { color: rgba(255,255,255,0.92); font-size: 24pt; font-weight: 700; background: transparent; }
    QPushButton#tile { min-height: 150px; min-width: 240px; border-radius: 8px; border: 1px solid rgba(255,255,255,0.12); padding: 0; text-align: left; }
    QPushButton#tile:hover { border: 2px solid rgba(255,255,255,0.6); }
    QLabel#home_title { font-size: 20pt; font-weight: 600; }
    QToolButton#disclosure { background: transparent; color: %(accent)s; border: none; font-weight: 600; padding: 6px 4px; }
    QToolButton#disclosure:hover { color: %(accent_hover)s; }
    QToolButton#disclosure:focus { border: 2px solid %(accent)s; border-radius: 4px; }
    QLabel#field_label { color: %(muted)s; font-size: 9pt; }
    QFrame#card { background: %(card)s; border: 1px solid %(line)s; border-radius: 8px; }
    QLabel#warn_box { background: %(rail_sel)s; color: %(text)s; border-left: 4px solid %(warn)s; border-radius: 4px; padding: 10px 12px; }
    QLabel#section_hint { color: %(muted)s; }
    QLabel#empty_title { font-size: 14pt; font-weight: 600; }
    QLabel#empty_text { color: %(muted)s; }
    QFrame#empty { background: %(card)s; border: 1px dashed %(field)s; border-radius: 8px; }
    """ % c


def stylesheet(mode, native=False):
    c = COLORS[mode]
    return _custom(c) + ("" if native else _controls(c))


def palette(mode):
    c = COLORS[mode]
    p = QPalette()
    roles = {"Window": "bg", "WindowText": "text", "Base": "card", "AlternateBase": "bg",
             "Text": "text", "Button": "button", "ButtonText": "text", "ToolTipBase": "card",
             "ToolTipText": "text", "PlaceholderText": "muted", "Link": "accent",
             "Light": "hover", "Midlight": "button", "Mid": "line", "Dark": "bg", "Shadow": "bg"}
    for role, key in roles.items():
        p.setColor(getattr(QPalette, role), QColor(c[key]))
    p.setColor(QPalette.Highlight, QColor(c["accent"]))
    p.setColor(QPalette.HighlightedText, QColor(c["on_accent"]))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText, QPalette.PlaceholderText):
        p.setColor(QPalette.Disabled, role, QColor(c["muted"]))
    return p


def windows_build(version=None):
    """Windows build number from platform.version() ('10.0.22631' -> 22631); 0 when not Windows or unknown."""
    import platform
    v = version if version is not None else (platform.version() if sys.platform == "win32" else "")
    try:
        return int(v.split(".")[2])
    except (IndexError, ValueError):
        return 0


def native_style_for(mode, keys, platform_name=None, build=None):
    """Name of the platform's own Qt style for this system, or None when the custom Fluent style must be used.

    Windows 11 (build 22000+)  -> windows11   (Fluent: rounded controls, light and dark)
    Windows 10 / 8 / 7         -> windowsvista (the system look of that Windows; it has no dark mode, so dark uses Fluent)
    macOS                      -> macos
    Linux and anything else    -> None (Fusion with the Fluent rules)
    """
    plat = platform_name or sys.platform
    have = {k.lower() for k in keys}
    if plat == "win32":
        b = windows_build() if build is None else build
        if b >= 22000 and "windows11" in have:
            return "windows11"
        if mode == "light" and "windowsvista" in have:
            return "windowsvista"
        return None
    if plat == "darwin" and "macos" in have:
        return "macos"
    return None


class ThemeController(QObject):
    changed = Signal(str)

    def __init__(self, app, settings):
        super().__init__(app)
        self.app, self.settings = app, settings
        self.preference = settings.value("theme", "system")
        if self.preference not in ("system", "light", "dark"):
            self.preference = "system"
        self.mode = "light"
        self.native = settings.value("native_style", "true") in (True, "true", "1")
        self.style_name = "Fusion"
        app.styleHints().colorSchemeChanged.connect(self._system_changed)
        self.apply()

    def _system_changed(self, _scheme):
        # Qt updates the system palette after the signal; apply on the next event turn.
        if self.preference == "system":
            QTimer.singleShot(0, self.apply)

    def set_preference(self, preference):
        if preference not in ("system", "light", "dark"):
            raise ValueError("Unknown theme")
        self.preference = preference
        self.settings.setValue("theme", preference)
        self.apply()

    def _force_scheme(self):
        """Tell Qt which colour scheme the app uses (Qt 6.8+).  The native Windows style then draws its own text boxes,
        buttons and menus in that scheme; without this a dark app on a light Windows gets light, unreadable controls.
        'system' hands the choice back to Windows."""
        want = {"light": Qt.ColorScheme.Light, "dark": Qt.ColorScheme.Dark}.get(self.preference, Qt.ColorScheme.Unknown)
        hints = self.app.styleHints()
        if hasattr(hints, "setColorScheme") and hints.colorScheme() != want:
            hints.setColorScheme(want)

    def _mode_now(self):
        self._force_scheme()
        if self.preference == "system":
            return "dark" if self.app.styleHints().colorScheme() == Qt.ColorScheme.Dark else "light"
        return self.preference

    def native_available(self):
        """True when this system has its own Qt style that can be used in the current mode."""
        from PySide6.QtWidgets import QStyleFactory
        return native_style_for(self._mode_now(), QStyleFactory.keys()) is not None

    def set_native(self, on):
        self.native = bool(on)
        self.settings.setValue("native_style", "true" if self.native else "false")
        self.apply()

    def apply(self):
        from PySide6.QtWidgets import QStyleFactory
        self.mode = self._mode_now()
        name = native_style_for(self.mode, QStyleFactory.keys()) if self.native else None
        if name and self.preference != "system":
            # an explicit light/dark choice only works with native controls when Qt really switched its scheme;
            # otherwise (old Qt, unsupported platform) the native controls would stay in the system colours
            actual = self.app.styleHints().colorScheme() if hasattr(self.app.styleHints(), "colorScheme") else None
            want = Qt.ColorScheme.Dark if self.mode == "dark" else Qt.ColorScheme.Light
            if actual != want:
                name = None
        self.style_name = name or "Fusion"
        self.app.setStyle(self.style_name)
        self.app.setPalette(palette(self.mode))
        self.app.setStyleSheet(stylesheet(self.mode, name is not None))
        self.changed.emit(self.mode)
