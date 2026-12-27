import ctypes
import math
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import (QEasingCurve, QEvent, QPoint, QPointF, QPropertyAnimation, QRect, QRectF, QSize,
                            QStandardPaths, Qt, QTimer, QUrl, Signal)
from PySide6.QtGui import (QColor, QCursor, QDesktopServices, QFont, QFontMetricsF, QGuiApplication, QIcon, QImage,
                           QPainter, QPainterPath, QPen, QPixmap, QPolygonF, QRadialGradient, QRegion, QTextLayout)
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QToolTip,
                               QVBoxLayout, QWidget)

from . import (canary, claude_setup, colors, config, downloads, foldfx, history, hotkey, models, motion, theme, vocab,
               voice)
from .claude_usage import Usage, clock, countdown, forecast_text, reset_text
from .config import MODEL_LABELS
from .sessions import STATE_LABELS, Session
from .theme import GLYPH_KEYBOARD, GLYPH_MOUSE, LISTEN, TEXT, LevelWave, Toggle, glyph_icon, style_titlebar
from .version import VERSION

MIC_GLYPH = ""  # "Microphone" in Segoe Fluent Icons / Segoe MDL2 Assets
REFRESH_GLYPH = chr(0xE72C)  # "Refresh" in Segoe Fluent Icons / Segoe MDL2 Assets
EDIT_GLYPH = chr(0xE70F)  # "Edit" (a pencil): the dictation is an instruction for editing text
HISTORY_GLYPH = chr(0xE81C)  # "History": the session history's chip above the panel
DICTATIONS_GLYPH = chr(0xE8BD)  # "Message" (a bubble with lines): the dictation history's chip next to the notebook
ADD_GLYPH = chr(0xE710)  # "Add": the + above the panel, a new Claude Code session in a favourite folder
CHOOSE_GLYPH = chr(0xE762)  # "MultiSelect": "Vybrat složky…" in the +'s menu
LOOP_GLYPH = chr(0xE8EE)  # "RepeatAll": a session running a /loop
PHONE_GLYPH = chr(0xE717)  # "Phone": the Autopilot's chip above the panel, and a session on it
SHELL_GLYPH = chr(0xE756)  # "CommandPrompt": background shells it most likely doesn't need any more (shells.py)
SPEAKER_GLYPH = chr(0xE767)  # "Volume"
MUTE_GLYPH = chr(0xE74F)  # "Mute"
WAVE_GLYPHS = (chr(0xE993), chr(0xE994), chr(0xE995))  # "Volume1"–"Volume3": the waves grow while Orbit reads

COLORS = {  # state: (background, glyph)
    "idle": ("#2F3542", "#FFFFFF"),
    "loading": ("#5B6272", "#D7DBE3"),
    "recording": ("#E5484D", "#FFFFFF"),
    "busy": ("#F5A524", "#2A1C00"),
    "error": ("#7A1F24", "#FFB4B4"),
}


SESSION_COLORS = {  # Claude Code session state -> status dot
    "working": QColor("#5B9DFF"),
    "waiting": QColor("#F5A524"),
    "done": QColor("#3DD68C"),
    "idle": QColor("#3DD68C"),  # shown as done too
    "error": QColor("#E5484D"),
}
CHECK_GLYPH = ""  # "hotovo" in the panel; "pracuje" gets a turning screwdriver (_screwdriver)


def _screwdriver(p: QPainter, center: QPointF, angle: float) -> None:
    """A small screwdriver (tip up before turning by angle degrees) with the working colour on its handle."""
    p.save()
    p.translate(center)
    p.rotate(angle)
    metal = QColor("#C9D1DC")
    p.setPen(QPen(metal, 1.3, Qt.SolidLine, Qt.RoundCap))
    p.drawLine(QPointF(0, -6.5), QPointF(0, 0))  # shaft
    p.setPen(QPen(metal, 2.2, Qt.SolidLine, Qt.FlatCap))
    p.drawLine(QPointF(0, -6.6), QPointF(0, -5.6))  # blade
    p.setPen(Qt.NoPen)
    p.setBrush(SESSION_COLORS["working"])
    p.drawRoundedRect(QRectF(-2.2, -0.5, 4.4, 7), 1.6, 1.6)  # handle
    p.setBrush(QColor(0, 0, 0, 70))
    p.drawRect(QRectF(-0.4, 0.8, 0.8, 4.6))  # its groove
    p.restore()


def mic_colors(state: str) -> tuple[QColor, QColor]:
    """The circle's colour and its glyph's."""
    bg, fg = COLORS[state]
    return theme.tint(bg) if state in ("idle", "loading") else QColor(bg), QColor(fg)


def paint_mic(p: QPainter, rect: QRectF, state: str, editing: bool = False, look=None, pencil: float | None = None
              ) -> None:
    """editing: a pencil instead of the microphone (still red while it listens: that's the privacy signal). look:
    (circle's, glyph's) colours on their way between two states, pencil: how far the glyph has turned into the
    pencil (0-1)."""
    bg, fg = look or mic_colors(state)
    p.setPen(QPen(QColor(0, 0, 0, 60), max(1.0, rect.width() / 40)))
    p.setBrush(bg)
    p.drawEllipse(rect)
    pencil = float(editing) if pencil is None else pencil
    for glyph, size, share in ((MIC_GLYPH, 0.46, 1 - pencil), (EDIT_GLYPH, 0.42, pencil)):
        if share > 0.01:
            font = QFont(theme.icon_font())
            font.setPixelSize(int(rect.height() * size))
            p.setFont(font)
            ink = QColor(fg)
            ink.setAlphaF(ink.alphaF() * share)
            p.setPen(ink)
            p.drawText(rect, Qt.AlignCenter, glyph)


def color_icon(hex_: str, size: int = 16) -> QIcon:
    """A coloured dot for a menu item (the folder colours)."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(hex_))
    p.drawEllipse(QRectF(2, 2, size - 4, size - 4))
    p.end()
    return QIcon(pm)


def fill_color_menu(menu: QMenu, folder: str, chosen: dict, pick) -> None:
    """A folder's colour (colors.py, config folder_colors: its stripe in the panel, its dot under the +, with
    tint_sessions its terminals): the colours and Automaticky. pick(colour) when one is chosen, None = automatic."""
    name, label = colors.key(folder), Path(folder).name or folder
    current = chosen.get(name)
    menu.addAction(f"Barva složky {label}").setEnabled(False)
    for color, (czech, hex_) in colors.COLORS.items():
        action = menu.addAction(color_icon(hex_), czech)
        action.setCheckable(True)
        action.setChecked(color == current)
        action.triggered.connect(lambda _=False, c=color: pick(c))
    others = {k: v for k, v in chosen.items() if k != name}
    auto = menu.addAction(f"Automaticky ({colors.COLORS[colors.color_for(name, others)][0]})")
    auto.setCheckable(True)
    auto.setChecked(current not in colors.COLORS)
    auto.triggered.connect(lambda: pick(None))


class FolderMenu(QMenu):
    """A menu of folders (each item's data is its folder): a right click on one asks for its colour instead of
    running it, like a right click on a session in the panel."""
    right_clicked = Signal(str, QPoint)  # the item's folder, where (global)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.RightButton:
            action = self.actionAt(event.position().toPoint())
            if action is not None and action.data():
                self.right_clicked.emit(action.data(), event.globalPosition().toPoint())
                return
        super().mouseReleaseEvent(event)


class ModelPicker(QWidget):
    """Which model a new session starts with, at the top of the + menu (a QWidgetAction: a click picks one and the
    menu stays open): "Model" and Fable, Opus, Sonnet, Haiku as segments. Claude Code's default is picked to start
    with (models.default()); `chosen` is the family picked, models.launch_model turns it into --model."""
    changed = Signal(str)
    H, PAD, GAP = 34, 12, 4

    def __init__(self, parent=None, chosen: str | None = None):
        """chosen: the family picked before (the menu drawn again), None = Claude Code's default."""
        super().__init__(parent)
        self.default = models.family(models.default())
        self.chosen = chosen if chosen is not None else self.default
        self._hover = ""
        self.setMouseTracking(True)
        self.setFixedHeight(self.H)
        widest = max(QFontMetricsF(self._font(bold=True)).horizontalAdvance(models.name(f)) for f in models.FAMILIES)
        label = QFontMetricsF(self._font()).horizontalAdvance("Model")
        self.setMinimumWidth(int(self.PAD * 2 + label + 10 + (widest + 18) * len(models.FAMILIES)
                                 + self.GAP * (len(models.FAMILIES) - 1)))
        self.setCursor(Qt.PointingHandCursor)

    def _font(self, bold: bool = False) -> QFont:
        font = QFont(theme.TEXT_FONT)
        font.setPixelSize(12)
        font.setBold(bold)
        return font

    def _segments(self) -> list[tuple[str, QRectF]]:
        metrics = QFontMetricsF(self._font())
        left = self.PAD + metrics.horizontalAdvance("Model") + 10
        width = max(40.0, (self.width() - self.PAD - left - self.GAP * (len(models.FAMILIES) - 1)) / len(models.FAMILIES))
        return [(f, QRectF(left + i * (width + self.GAP), 6, width, self.H - 12))
                for i, f in enumerate(models.FAMILIES)]

    def _at(self, pos) -> str:
        return next((f for f, rect in self._segments() if rect.contains(QPointF(pos))), "")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setFont(self._font())
        p.setPen(QColor(theme.DIM))
        p.drawText(QRectF(self.PAD, 0, 60, self.H), Qt.AlignLeft | Qt.AlignVCenter, "Model")
        accent = QColor(theme.ACCENT)
        for f, rect in self._segments():
            picked, hover = f == self.chosen, f == self._hover
            fill = QColor(accent)
            fill.setAlpha(70 if picked else 28 if hover else 0)
            p.setBrush(fill)
            p.setPen(QPen(accent if picked else QColor(theme.LINE), 1))
            p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 6, 6)
            p.setFont(self._font(bold=picked))
            p.setPen(QColor(theme.TEXT) if picked or hover else QColor(theme.DIM))
            p.drawText(rect, Qt.AlignCenter, models.name(f))

    def mouseMoveEvent(self, event):
        hover = self._at(event.position())
        if hover != self._hover:
            self._hover = hover
            self.setToolTip(self.tip(hover) if hover else "")
            self.update()

    def leaveEvent(self, event):
        self._hover = ""
        self.update()

    def mousePressEvent(self, event):
        picked = self._at(event.position())
        if picked and event.button() == Qt.LeftButton and picked != self.chosen:
            self.chosen = picked
            self.update()
            self.changed.emit(picked)
        event.accept()  # never the menu's: a click here picks a model, it doesn't close the menu

    def mouseReleaseEvent(self, event):
        event.accept()

    def tip(self, f: str) -> str:
        default = f == self.default
        return (f"{models.name(f)}: {models.ABOUT[f]}\n" +
                ("Výchozí model Claude Code pro nové relace." if default else
                 "Jen pro relaci, kterou teď otevřeš (claude --model " + models.alias(f) + "). "
                 "Výchozí model se nemění."))


def mic_icon(state: str, size: int = 64, editing: bool = False) -> QIcon:
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    paint_mic(p, QRectF(1, 1, size - 2, size - 2), state, editing)
    p.end()
    return QIcon(pm)


UNTITLED = "Nová relace"  # a session's row before Claude Code names it (its folder is in the next column)


def model_tag(s: Session) -> str:
    """After a session's name in the panel: its model by its exact name when that isn't Claude Code's default
    ("Sonnet 5.5"), "→ Sonnet 5.5" while Orbit switches it, "" otherwise (most sessions run on the default: no noise
    in the rows)."""
    if s.model_switch:
        return f"→ {s.model_switch}"
    family = models.family(s.model)
    return models.label(s.model) if family and family != models.family(models.default()) else ""


def _bar_color(percent: float) -> QColor:
    return QColor("#E5484D" if percent >= 90 else "#F5A524" if percent >= 70 else theme.ACCENT)


def _no_activate(widget: QWidget) -> None:
    """WS_EX_NOACTIVATE (+ tool window, topmost): clicking the window must not steal focus from the target window."""
    user32 = ctypes.windll.user32
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    hwnd = ctypes.c_void_p(int(widget.winId()))
    ex = user32.GetWindowLongPtrW(hwnd, -20)
    user32.SetWindowLongPtrW(hwnd, -20, ex | 0x08000000 | 0x00000080 | 0x00000008)


def _wrap(text: str, font: QFont, width: float, max_lines: int) -> list[str]:
    """Word-wrapped lines (\\n starts a new one); the last one ends with … when the text doesn't fit."""
    spans = []  # (start in text, length)
    offset = 0
    for para in text.split("\n"):
        layout = QTextLayout(para, font)
        layout.beginLayout()
        while (line := layout.createLine()).isValid():
            line.setLineWidth(width)
            spans.append((offset + line.textStart(), line.textLength()))
        layout.endLayout()
        offset += len(para) + 1
    lines = [text[s:s + n].strip() for s, n in spans[:max_lines]]
    if len(spans) > max_lines:
        rest = text[spans[max_lines - 1][0]:].replace("\n", " ")
        lines[-1] = QFontMetricsF(font).elidedText(rest, Qt.ElideRight, width)
    return lines


class FloatingButton(QWidget):
    """Always-on-top round mic button that never takes keyboard focus from the window you type into.

    Optionally shows a small Claude usage panel above (or below, near the top of the screen) the button.
    A second circle of the same size left of the mic is the speaker: a click stops what's being read, otherwise it
    mutes all of Orbit's sounds (or turns them back on); its right click has the sound options. Three small colour
    dots outside the panel's far right corner switch the colour theme; next to them sits the voice agent's chip (a
    planet with a ring and a moon), and the agent's last exchange shows at the bottom of the panel.
    """

    pressed = Signal()
    released = Signal()
    cancelled = Signal()
    moved = Signal(QPoint)  # new top-left of the button area, in screen coordinates
    menu_requested = Signal(QPoint)
    folder_menu_requested = Signal(str, str, QPoint)  # a right click on a session: its folder, its id
    session_clicked = Signal(str)
    mute_toggled = Signal()
    stop_reading = Signal()  # the speaker clicked while Orbit reads: stop that, the sounds stay on
    speaker_menu_requested = Signal(QPoint)  # a right click on the speaker: its menu at this point (global)
    theme_chosen = Signal(str)
    agent_clicked = Signal()
    notes_clicked = Signal()  # the notebook above the panel's left end: the user's tasks
    dictation_history_clicked = Signal()  # the bubble next to the notebook: the dictation history
    sessions_history_clicked = Signal()  # the clock next to the agent: past Claude Code sessions to resume
    # the + next to the clock: the favourite folders' menu, opened at this point (global), upwards when True
    new_session_clicked = Signal(QPoint, bool)
    autopilot_clicked = Signal()  # the phone left of the +: the Autopilot window
    connect_clicked = Signal()  # "Připojit Clauda" in the panel
    statusline_clicked = Signal()  # "Zapnout" in the panel: the yes to Orbit's status line in Claude Code
    claude_update_clicked = Signal()  # "Aktualizovat" in the version pill under the panel
    collapse_toggled = Signal(bool)  # the user folded it into the icon (True) or unfolded it with a click (False)

    DIAMETER = 52
    MARGIN = 10
    GAP = 8  # between the speaker circle and the mic circle
    PANEL_W = 440
    PAD = 8
    HEADER_H = 16
    ROW_H = 18
    SEP_H = 9  # gap with a hairline between the limits and the sessions
    DOT = 10  # theme colour dots, in a small pill outside the panel
    DOT_STEP = 20
    PILL_H = 22
    AGENT_D = 30  # the voice agent's chip left of the pill
    STRIP_H = 40  # the chip (with its glow), the pill and the gap to the panel
    FEED_LINE = 15  # a text line of the agent's part of the panel
    VER_PILL_H = 22  # Claude Code's version, in a pill between the panel and the circles
    VER_GAP = 5  # from the panel to the pill (the mic's square has its own margin on the other side)
    ICON_D = 44  # folded: just Orbit's icon where the mic is (the mic's square, the rest of it gone)
    AGENT_STATUS = {"listening": "Poslouchám…", "transcribing": "Přepisuji…", "thinking": "Přemýšlím…",
                    "speaking": "Mluví", "confirm": "Mám? Řekni „jo“"}
    SEND_STATUS = {  # status of a message for a session: (label, colour or None = dim)
        "confirm": ("čeká na tvoje „jo“", "#F5A524"), "sending": ("posílám…", None), "sent": ("odesláno ✓", "#3DD68C"),
        "opened": ("otevřeno ✓", "#3DD68C"), "opening": ("otevírám…", None),
        "failed": ("nepovedlo se", "#E5484D"), "cancelled": ("zrušeno", None), "changed": ("upravuje", None),
        "expired": ("nepotvrzeno", None), "held": ("čeká na schválení v relaci", "#F5A524")}
    STALE_AFTER_S = 600
    ROOM, ROOM_MAX = 54, 260  # spare room in the window (three rows), and when it's too much
    IDLE_FADE_MS = 3000  # nothing happening for this long -> almost fully transparent (set_fade_after: the setting)
    FADED_OPACITY = 0.3
    LISTENS_OPACITY = 0.8  # at least this much of it the moment the microphone opens, the rest eases in
    WORK_MS = 50  # a frame of the working sessions' screwdrivers; faded, every other (they turn for hours)

    def __init__(self, level_source):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_AlwaysShowToolTips)
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)  # the speaker lights up under the mouse (mouseMoveEvent)
        self._level_source = level_source
        self._level = 0.0
        self._state = "loading"
        self._editing = False  # the dictation is an instruction for editing text: a pencil instead of the mic
        self._phase = 0.0
        # the mic between two states (motion): its colours, the red level ring, the busy arc (a whole ring that
        # gathers into the arc, and closes again when it's done), microphone or pencil
        self._disc, self._ink = motion.Fade(), motion.Fade()
        self._icon = motion.Fade()  # and the folded icon's own colour
        self._ring, self._arc = motion.Spring(0.0, 0.26), motion.Spring(1.0, 0.34)
        self._pencil = motion.Spring(0.0, motion.SOFT)
        self._arc_state = "loading"  # whose colour the arc has while it fades out
        self._letting_go = False  # the key is up, the mic still open for the last word: the ring settles already
        self._button_tip = ""
        self._press_global: QPoint | None = None
        self._press_pos = QPoint()
        self._press_on_button = False
        self._press_on_speaker = False
        self._dragging = False
        self._hovered = False
        self._muted = False  # no beeps, chimes or reading aloud
        self._reading = False  # Orbit reads something aloud right now (a session's answer, an artifact, the agent)
        self._speaker_hover = False  # the mouse is over the speaker (a lighter circle; while reading the stop sign)
        self._speaker_down = False  # pressed on the speaker, not let go yet
        self._press_reading = False  # it was reading when pressed: the click stops that
        self._wave = 0  # which of WAVE_GLYPHS while reading
        self._agent_on = False  # the voice agent is enabled: its chip sits next to the colour dots
        self._agent_key = hotkey.binding_name({"kind": "mouse", "code": hotkey.MOUSE_X1})  # its button's name
        self._agent_state = "idle"  # idle / listening / transcribing / thinking / speaking / confirm
        self._agent_feed: dict | None = None  # its last exchange, shown at the bottom of the panel
        self._feed_rect = QRectF()
        # Claude Code's version under the panel: {"installed", "latest", "state", "target", "tip"} (Dictation's
        # _claude_version_line), None = not shown
        self._version: dict | None = None
        self._version_hover = False  # the mouse is over its button
        self._collapsed = False  # folded into Orbit's icon (set_collapsed)
        self._collapse_hover = False  # the mouse is over the fold button
        self._hot = ""  # what's under the mouse (_zones), and the light on it coming and going
        self._glow: dict[str, motion.Spring] = {}
        # the panel as it's on the screen (its picture, its bands), a change of it on the way (motion.PanelMorph) and
        # the window's spare room on the far side (_relayout)
        self._layer: QImage | None = None
        self._layer_parts: dict = {}
        self._layer_y = 0  # the circles' top in it
        self._ready: QImage | None = None  # painted before the window changed its size (_relayout)
        self._layer_align = ("", False)
        self._layer_listens = False  # the agent's chip is red in it
        self._morph: motion.PanelMorph | None = None
        self._slack = 0
        self._fx: foldfx.FoldFx | None = None  # the fold animation playing over it
        self._fx_hidden = False  # meanwhile it shows nothing (the animation shows it)
        self._status = StatusChip()  # what it's busy with, in words next to the circles (set_status)
        self._status_text = ""

        self._show_usage = False
        self._claude: bool | None = None  # Claude connected (None = still finding out); not: a call to action
        self._cta_rect = QRectF()
        self._cta_kind = ""  # what the link does: "connect" (Claude) or "statusline" (the limits' status line)
        self._usage: Usage | None = None
        self._usage_error: str | None = None
        self._forecast: datetime | None = None
        self._sessions: list[Session] = []
        self._sessions_shown: tuple = ()  # _sessions_look of what the rows show now
        self._session_rows: list[tuple[QRectF, Session]] = []
        self._folder_colors: dict = {}  # config folder_colors: the user's colour per folder
        self._notes_active = 0  # tasks in Aktivní (the notebook's number)
        self._autopilots = 0  # sessions on the Autopilot (the phone's number)
        self._attention = False  # a session waits for Pepa – don't fade out
        self._held = False  # a bubble points at the button – don't fade out either
        self._align = "right"  # which circle edge the panel lines up with
        self._below = False  # panel under the button (when the button is near the top of the screen)
        self._btn_off = QPoint()
        self._panel = QRectF()
        self._relayout(keep_button_in_place=False)

        self._timer = motion.Ticker(self._tick, self._settle)  # every frame while something moves, none when idle
        # the screwdrivers of working sessions turn: only their small squares are repainted (paintEvent), the whole
        # panel would cost ~20 ms a frame
        self._work_phase = 0.0
        self._work_icons: list[QRectF] = []  # where they were painted last
        self._work_timer = QTimer(self, interval=self.WORK_MS, timerType=Qt.PreciseTimer)
        self._work_timer.timeout.connect(self._work_tick)
        # the speaker's waves while Orbit reads: only the speaker's square is repainted (paintEvent)
        self._wave_timer = QTimer(self, interval=320)
        self._wave_timer.timeout.connect(self._wave_tick)
        self._clock = QTimer(self, interval=30_000)  # keeps the reset countdown current
        self._clock.timeout.connect(self.update)
        self._clock.start()
        self._fade_off = False  # the settings say never
        self._fade_timer = QTimer(self, singleShot=True, interval=self.IDLE_FADE_MS)
        self._fade_timer.timeout.connect(self._fade_out)
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)

    # -- geometry ---------------------------------------------------------------------------

    @property
    def _side(self) -> int:
        """The mic's square (the circle and room for the level ring around it)."""
        return self.DIAMETER + 2 * self.MARGIN

    @property
    def _slot(self) -> int:
        """Room left of the mic's square for the speaker circle."""
        return self.DIAMETER * 3 // 2 + self.GAP - self._side // 2 + 4

    @property
    def _has_panel(self) -> bool:
        return not self._collapsed and (self._show_usage or bool(self._sessions) or self._show_feed)

    @property
    def _show_feed(self) -> bool:
        """The agent's part of the panel: its last exchange, or just its title row while it's busy."""
        return bool(self._agent_feed) or self._agent_state != "idle"

    def _panel_height(self) -> int:
        h = self.PAD + self.HEADER_H + self.PAD - 2
        if self._show_usage:
            h += (len(self._usage.limits) if self._usage and self._usage.limits and self._claude is not False
                  else 1) * self.ROW_H
        if self._sessions:
            h += (self.SEP_H if self._show_usage else 0) + len(self._sessions) * self.ROW_H
        if self._show_feed:
            h += self.SEP_H + self.ROW_H + len(self._feed_rows()) * self.FEED_LINE
        return h

    @property
    def _has_version(self) -> bool:
        return self._version is not None and self._has_panel

    @property
    def _version_h(self) -> int:
        """The band between the panel and the circles that holds the version pill."""
        return self.VER_PILL_H + self.VER_GAP if self._has_version else 0

    def _relayout(self, keep_button_in_place: bool = True) -> None:
        anchor = self.button_pos()
        soft = self._moves() and self._layer is not None and self._has_panel and not self._collapsed
        if self._morph:  # changed again on the way: on from what's on the screen
            self._freeze_morph()
        before, self._slack = self.height(), 0
        size = self._layout()
        if soft:
            # rows come and go inside the window's spare room: moving it would show the old picture out of place (and
            # the circles with it) until the new one is there. Clicks go through the room, it's transparent.
            spare = before - size.height()
            self._slack = min(spare if 0 <= spare <= self.ROOM_MAX else self.ROOM, self._room(anchor, size))
            size = self._layout()
        else:
            self._layer = None
        if not keep_button_in_place:
            self.setFixedSize(size)
        elif self.geometry() != (place := QRect(anchor - self._btn_off, size)):
            # one step (a resize and then a move would show the old picture shifted in between), painted at once from a
            # picture made before (its text takes ~5 ms, longer than a frame of the monitor)
            if self.isVisible() and self._has_panel and not self._collapsed:
                try:
                    self._ready = self._panel_picture(size)
                except Exception:  # (paintEvent paints it again then and says what's wrong)
                    self._ready = None
            self.setMinimumSize(0, 0)
            self.setMaximumSize(16777215, 16777215)
            self.setGeometry(place)
            self.setFixedSize(size)
            if self.isVisible():
                self.repaint()
            self._ready = None
        self.update()

    def _room(self, anchor: QPoint, size: QSize) -> int:
        """How much spare room fits between the window (of this size, without any) and the edge of the screen: most
        of it on another monitor, Windows would give it that one's scaling."""
        screen = QGuiApplication.screenAt(anchor + QPoint(self._side // 2, self._side // 2)) or \
            QGuiApplication.primaryScreen()
        geo, top = screen.geometry(), anchor.y() - self._btn_off.y()
        return max(0, geo.bottom() + 1 - top - size.height() if self._below else top - geo.top())

    def _layout(self) -> QSize:
        """Where the panel and the circles go in the window (self._panel, self._btn_off) and the window's size, for
        the state as it is; the window itself doesn't change (_relayout)."""
        side, slot = self._side, self._slot
        if self._collapsed:  # the icon in the mic's square: button_pos stays the same, so does the saved place
            self._panel = QRectF()
            self._btn_off = QPoint(0, 0)
            return QSize(side, side)
        if not self._has_panel:
            self._panel = QRectF()
            self._btn_off = QPoint(slot, 0)
            return QSize(slot + side, side)
        ph, vh = self._panel_height(), self._version_h
        if self._align == "center":  # both circles centered under the panel
            w = max(self.PANEL_W, slot + side)
            bx, px = (w - slot - side) // 2 + slot, (w - self.PANEL_W) // 2
        elif self._align == "right":  # panel's right edge = the mic circle's
            w = self.PANEL_W + self.MARGIN
            bx, px = w - side, 0
        else:  # panel's left edge = the speaker circle's
            px = 4
            w = px + self.PANEL_W
            bx = slot
        # dots on the far side (and the spare room there), the version between the panel and the circles
        slack = self._slack
        by, py = (0, side + vh) if self._below else (slack + self.STRIP_H + ph + vh, slack + self.STRIP_H)
        self._btn_off = QPoint(bx, by)
        self._panel = QRectF(px, py, self.PANEL_W, ph)
        return QSize(w, slack + self.STRIP_H + ph + vh + side)

    def button_pos(self) -> QPoint:
        return self.pos() + self._btn_off

    def button_rect(self, pos: QPoint) -> QRect:
        """Both circles' square area (speaker and mic) when the mic square's top left is at pos."""
        return QRect(pos.x() - self._slot, pos.y(), self._slot + self._side, self._side)

    def place_button(self, pos: QPoint) -> None:
        self.move(pos - self._btn_off)
        self._auto_align()

    def _auto_align(self) -> None:
        """Keep the panel on screen: line it up with the circle edge that faces the screen's middle."""
        if not self._has_panel:
            return
        wanted = self._wanted_align(self.button_pos())
        if wanted != (self._align, self._below):
            self._align, self._below = wanted
            self._relayout()

    def _wanted_align(self, pos: QPoint) -> tuple[str, bool]:
        """With the mic square's top left at pos: which circle edge the panel lines up with (the one facing the
        screen's middle), and whether it goes under the circles (no room above them)."""
        center = pos + QPoint(self._side // 2, self._side // 2)
        screen = QGuiApplication.screenAt(center) or QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        third = geo.width() / 6
        align = "right" if center.x() > geo.center().x() + third else \
            "left" if center.x() < geo.center().x() - third else "center"
        return align, pos.y() - self._panel_height() - self.STRIP_H - self._version_h < geo.top()

    def _button_center(self) -> QPointF:
        return QPointF(self._btn_off.x() + self._side / 2, self._btn_off.y() + self._side / 2)

    def _speaker_center(self) -> QPointF:
        return self._button_center() - QPointF(self.DIAMETER + self.GAP, 0)

    def _on_speaker(self, pos: QPointF) -> bool:
        if self._collapsed:
            return False
        d = pos - self._speaker_center()
        return math.hypot(d.x(), d.y()) <= self.DIAMETER / 2 + 2

    def _dots(self) -> list[tuple[str, QPointF]]:
        """Centres of the theme colour dots: in the strip just outside the panel, left of the fold chip at its right
        end."""
        if not self._has_panel:
            return []
        gap = 4 + self.AGENT_D / 2  # from the panel to the strip's middle
        y = self._panel.bottom() + gap if self._below else self._panel.top() - gap
        right = self._panel.right() - 2 - self.AGENT_D - 8  # the fold chip, then a gap like the agent's
        first = right - self.PILL_H / 2 - self.DOT_STEP * (len(theme.THEMES) - 1)
        return [(name, QPointF(first + i * self.DOT_STEP, y)) for i, name in enumerate(theme.THEMES)]

    def _fold_center(self) -> QPointF | None:
        """The fold chip (Orbit into its icon): its own chip at the strip's right end, right of the colour pill
        (Pepa, 13 Oct: "vedle barev, ale samostatná bublinka")."""
        dots = self._dots()
        return QPointF(self._panel.right() - 2 - self.AGENT_D / 2, dots[0][1].y()) if dots else None

    def _on_fold(self, pos: QPointF) -> bool:
        c = self._fold_center()
        return c is not None and math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= self.AGENT_D / 2 + 2

    def _dot_at(self, pos: QPointF) -> str | None:
        return next((name for name, c in self._dots()
                     if math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= self.DOT_STEP / 2), None)

    def _agent_center(self) -> QPointF | None:
        """The agent's chip: left of the colour pill."""
        dots = self._dots()
        if not dots or not self._agent_on:
            return None
        first = dots[0][1]
        return QPointF(first.x() - self.PILL_H / 2 - 8 - self.AGENT_D / 2, first.y())

    def _on_agent(self, pos: QPointF) -> bool:
        c = self._agent_center()
        return c is not None and math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= self.AGENT_D / 2 + 2

    def _history_center(self) -> QPointF | None:
        """The session history's chip: left of the agent's (or of the colour pill, without the agent), with Claude
        connected."""
        dots = self._dots()
        if not dots or not self._claude:
            return None
        agent = self._agent_center()
        if agent is not None:
            return QPointF(agent.x() - self.AGENT_D - 6, agent.y())
        first = dots[0][1]
        return QPointF(first.x() - self.PILL_H / 2 - 8 - self.AGENT_D / 2, first.y())

    def _on_history(self, pos: QPointF) -> bool:
        c = self._history_center()
        return c is not None and math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= self.AGENT_D / 2 + 2

    def _new_center(self) -> QPointF | None:
        """The + for a new Claude Code session: left of the history's chip (both only with Claude connected)."""
        history = self._history_center()
        return QPointF(history.x() - self.AGENT_D - 6, history.y()) if history else None

    def _on_new(self, pos: QPointF) -> bool:
        c = self._new_center()
        return c is not None and math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= self.AGENT_D / 2 + 2

    def _phone_center(self) -> QPointF | None:
        """The Autopilot's phone: left of the + (with Claude connected, like the +)."""
        new = self._new_center()
        return QPointF(new.x() - self.AGENT_D - 6, new.y()) if new else None

    def _on_phone(self, pos: QPointF) -> bool:
        c = self._phone_center()
        return c is not None and math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= self.AGENT_D / 2 + 2

    def set_autopilot_count(self, count: int) -> None:
        """How many sessions are on the Autopilot (a number on the phone)."""
        if count != self._autopilots:
            self._autopilots = count
            self.update()

    def _notes_center(self) -> QPointF | None:
        """The notebook's chip: in the same strip as the colour dots, at the panel's left end (above "Claude")."""
        dots = self._dots()
        return QPointF(self._panel.left() + 2 + self.AGENT_D / 2, dots[0][1].y()) if dots else None

    def _on_notes(self, pos: QPointF) -> bool:
        c = self._notes_center()
        return c is not None and math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= self.AGENT_D / 2 + 2

    @staticmethod
    def _version_fonts() -> tuple[QFont, QFont, QFont]:
        """The pill's text, its version numbers, its button."""
        font = QFont("Segoe UI")
        font.setPixelSize(12)
        bold = QFont(font)
        bold.setWeight(QFont.DemiBold)
        button = QFont(bold)
        button.setPixelSize(11)
        return font, bold, button

    def _version_parts(self) -> tuple[list[tuple[str, str, bool]], str]:
        """What the version pill says, [(text, colour, bold)], and its button's label ("" = none)."""
        v = self._version or {}
        dim, text = "#9AA1AD", "#E6E8EC"
        state, installed = v.get("state"), v.get("installed", "")
        name = [("Claude Code ", dim, False), (installed, text, True)]
        if state == "updating":
            target = v.get("target", "")
            return ([("Aktualizuju Claude Code na ", dim, False), (target, text, True), ("…", dim, False)]
                    if target and target != "?" else [("Aktualizuju Claude Code…", dim, False)]), ""
        if state == "new":
            return name + [("  →  ", dim, False), (v.get("latest", ""), "#F5A524", True)], "Aktualizovat"
        if state == "failed":
            return name + [("  aktualizace se nepovedla", "#F5A524", False)], "Zkusit znovu"
        if state == "current":
            return name + [("  ✓ nejnovější", "#3DD68C", False)], ""
        return name, ""

    def _version_layout(self) -> tuple[QRectF, QRectF]:
        """The pill: between the panel and the circles, lined up with the panel's edge above the circles (centred
        under a centred panel); and its button's rect (empty: no button)."""
        if not self._has_version:
            return QRectF(), QRectF()
        parts, label = self._version_parts()
        font, bold, button_font = self._version_fonts()
        text_w = sum(QFontMetricsF(bold if b else font).horizontalAdvance(t) for t, _, b in parts)
        button_w = QFontMetricsF(button_font).horizontalAdvance(label) + 18 if label else 0
        w = min(self._panel.width(), 12 + text_w + (8 + button_w + 3 if label else 12))
        h = self.VER_PILL_H
        y = self._panel.top() - self.VER_GAP - h if self._below else self._panel.bottom() + self.VER_GAP
        x = self._panel.right() - w if self._align == "right" else self._panel.left() if self._align == "left" \
            else self._panel.center().x() - w / 2
        pill = QRectF(x, y, w, h)
        button = QRectF(pill.right() - 3 - button_w, pill.top() + 3, button_w, h - 6) if label else QRectF()
        return pill, button

    def _on_version(self, pos: QPointF) -> bool:
        return self._version_layout()[0].contains(pos)

    def _on_version_button(self, pos: QPointF) -> bool:
        return self._version_layout()[1].contains(pos)

    def _set_version_hover(self, on: bool) -> None:
        if on != self._version_hover:
            self._version_hover = on
            self.update(self._version_layout()[0].toAlignedRect().adjusted(-1, -1, 1, 1))

    # -- the light under the mouse ----------------------------------------------------------

    def _chips(self) -> list[tuple[str, QPointF | None]]:
        return [("notes", self._notes_center()), ("dictations", self._dictations_center()),
                ("phone", self._phone_center()), ("new", self._new_center()), ("history", self._history_center()),
                ("agent", self._agent_center()), ("fold", self._fold_center())]

    def _at(self, pos: QPointF) -> QPointF:
        """pos of the mouse as the settled panel has it: while a change of the panel is on the way, a click, a tooltip
        and the light go by what's painted under the mouse, not by what's going to be there."""
        point = pos.toPoint()
        if not self._morph or self._collapsed or self._mic_area().contains(point) or \
                self._speaker_area().contains(point):  # (the circles never move)
            return pos
        y = self._morph.rest(pos.y())
        return QPointF(pos.x(), y) if y is not None else QPointF(-1, -1)  # (what's fading out isn't there any more)

    def _zone_at(self, pos: QPointF) -> str:
        """What a click at pos would hit, of what lights up: a chip, a colour dot, a session's row, the speaker, the
        version's button."""
        if self._collapsed:
            return ""
        if self._on_speaker(pos):
            return "speaker"
        if not self._has_panel:
            return ""
        for name, c in self._chips():
            if c is not None and math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= self.AGENT_D / 2 + 2:
                return name
        if dot := self._dot_at(pos):
            return f"dot:{dot}"
        if session := self._session_at(pos):
            return f"row:{session.id}"
        return "version" if self._on_version_button(pos) else ""

    def _zone_rect(self, zone: str) -> QRect:
        """What a repaint of its light covers."""
        kind, _, name = zone.partition(":")
        if kind == "speaker":
            return self._speaker_area()
        if kind == "version":
            return self._version_layout()[0].toAlignedRect().adjusted(-1, -1, 1, 1)
        if kind == "row":
            return next((r.toAlignedRect() for r, s in self._session_rows if s.id == name), QRect())
        if kind == "dot":
            c, r = dict(self._dots()).get(name), self.DOT_STEP / 2
        else:
            c, r = dict(self._chips()).get(kind), self.AGENT_D / 2 + 1
        return QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r).toAlignedRect() if c is not None else QRect()

    def _set_hot(self, zone: str) -> None:
        if zone == self._hot:
            return
        for name, on in ((self._hot, False), (zone, True)):
            if name:
                light = self._glow.setdefault(name, motion.Spring(0.0, motion.HOVER_IN, 0.02))
                light.to(float(on), self._moves(), motion.HOVER_IN if on else motion.HOVER_OUT)
                if not on and not light.moving:
                    del self._glow[name]
                self.update(self._zone_rect(name))
        self._hot = zone
        self._sync_timer()

    def _light(self, zone: str) -> float:
        """How lit it is, 0-1."""
        light = self._glow.get(zone)
        return light.value if light else 0.0

    def _dictations_center(self) -> QPointF | None:
        """The dictation history's chip: right of the notebook's (no Claude needed)."""
        notes = self._notes_center()
        return QPointF(notes.x() + self.AGENT_D + 6, notes.y()) if notes else None

    def _on_dictations(self, pos: QPointF) -> bool:
        c = self._dictations_center()
        return c is not None and math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= self.AGENT_D / 2 + 2

    def set_notes_count(self, active: int) -> None:
        """How many tasks are in Aktivní (a small number on the notebook)."""
        if active != self._notes_active:
            self._notes_active = active
            self.update()

    # -- state ------------------------------------------------------------------------------

    def showEvent(self, event):
        super().showEvent(event)
        _no_activate(self)
        self._place_status()
        self._sync_timer()

    def hideEvent(self, event):
        self._end_fx()
        self._status.leave()
        self._settle()
        self._sync_timer()
        super().hideEvent(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        if self._status_text:  # dragged, or the panel changed size: the words go with the circles
            self._place_status()

    def set_status(self, text: str) -> None:
        """What it's busy with after the key is let go, in words next to the circles (StatusChip); "" = nothing.
        The circle's orange alone doesn't say it to everyone."""
        if text != self._status_text:
            self._status_text = text
            self._place_status()

    def _place_status(self) -> None:
        self._status.say(self._status_text, self.bubble_anchor()[0] if self.isVisible() else None)

    def landed(self) -> None:
        """The text is in the window: the words turn into a check mark and go into the button. Nothing when they
        weren't there (a quick transcription: the text itself says it, and a green flash on the button after every
        such dictation would be noise next to the colours that mean something), when another one is still being
        transcribed, or when the next one is already being said."""
        if not self._status_text and self._state != "recording":
            self._status.tick_off()

    def status_handover(self) -> "Handover | None":
        """The words as they're on the screen, for a bubble that opens out of them."""
        return self._status.handover()

    def bubble_anchor(self) -> tuple[QRect, str | None]:
        """Both circles (speaker and mic) in screen coordinates, and where the panel is ('above', 'below' or None)."""
        c = self.mapToGlobal(self._button_center().toPoint())
        if self._collapsed:  # just the icon
            r = self.ICON_D // 2
            return QRect(c.x() - r, c.y() - r, 2 * r, 2 * r), None
        r = self.DIAMETER // 2
        panel = ("below" if self._below else "above") if self._has_panel else None
        left = c.x() - r - self.DIAMETER - self.GAP
        return QRect(left, c.y() - r, c.x() + r - left, 2 * r), panel

    def _moves(self) -> bool:
        """Changes are animated: it's on the screen and Windows' animation effects are on."""
        return self.isVisible() and foldfx.animations_on()

    def set_state(self, state: str, editing: bool = False) -> None:
        if state == "recording":
            self._end_fx()  # the mic open is seen at once (red), not after the fold animation
        if state != self._state or editing != self._editing:
            move = self._moves()
            if state != self._state:
                (disc, ink), icon = self._mic_look(), self._icon_look()
                red = state == "recording"  # privacy: red from the first frame, only its last touch is soft
                settle = motion.RED if red else motion.DONE if self._state == "busy" else motion.SOFT
                for fade, now in ((self._disc, disc), (self._ink, ink), (self._icon, icon)):
                    fade.begin(now, move, settle, motion.RED_HEAD if red else 0.0)
                self._ring.to(float(red), move)
                turns = state in ("busy", "loading")
                self._arc.to(float(turns), move, 0.34 if turns else settle)
                if turns:
                    self._arc_state = state
                if red:
                    self._listens()
            self._pencil.to(float(editing), move)
            self._state, self._editing, self._letting_go = state, editing, False
            self.update(self._mic_area())
            self._wake()
        self._sync_timer()

    def let_go(self, up: bool = True) -> None:
        """The key is up: the ring settles now, the red stays until the microphone closes (TAIL_MS later); up False:
        pressed again before that, the recording goes on."""
        self._letting_go = up and self._state == "recording"

    def _listens(self) -> None:
        """The microphone is open: that's seen at once, also on a faded button, and a check mark of the dictation
        before doesn't stay next to the red."""
        self._status.leave()
        self._fade.stop()
        self.setWindowOpacity(max(self.windowOpacity(), self.LISTENS_OPACITY))

    def _settle(self) -> None:
        """Everything that moves is where it was going (it's hidden, folded, or a frame failed)."""
        for value in (self._disc.k, self._ink.k, self._icon.k, self._ring, self._arc, self._pencil):
            value.to(value.target, move=False)
        self._glow, self._hot = {}, ""
        self._morph = self._layer = self._ready = None
        self.update()

    def _mic_look(self) -> tuple[QColor, QColor]:
        """The mic circle's colour and its glyph's, as painted now."""
        disc, ink = mic_colors(self._state)
        return self._disc.mix(disc), self._ink.mix(ink)

    def _icon_look(self) -> QColor:
        """The folded icon's colour, as painted now: red while it listens (to a dictation or for the agent)."""
        if self._state == "recording" or self._agent_state == "listening":
            return self._icon.mix(QColor(COLORS["recording"][0]))
        bg = QColor(COLORS["error"][0]) if self._state == "error" else theme.tint("#0B1020")
        return self._icon.mix(bg.lighter(150) if self._hovered else bg)

    def _mic_moving(self) -> bool:
        return any(v.moving for v in (self._disc.k, self._ink.k, self._icon.k, self._ring, self._arc,
                                      self._pencil)) or self._ring.value > 0

    def _sync_timer(self) -> None:
        animate = self.isVisible() and (
            self._state in ("recording", "busy", "loading") or self._agent_state != "idle" or self._mic_moving() or
            self._morph is not None or any(light.moving for light in self._glow.values()))
        if animate and not self._timer.isActive():
            self._timer.start()
        elif not animate and self._timer.isActive():
            self._timer.stop()
            self.update(self._mic_area())

    def set_button_tip(self, text: str) -> None:
        self._button_tip = text

    def set_usage_visible(self, visible: bool) -> None:
        if visible != self._show_usage:
            self._show_usage = visible
            self._relayout()
            self._auto_align()

    def set_usage(self, usage: Usage | None, error: str | None) -> None:
        rows_before = self._panel_height()
        self._usage, self._usage_error = usage, error
        if self._show_usage and self._panel_height() != rows_before:
            self._relayout()
            self._auto_align()
        self.update()

    def set_claude(self, connected: bool | None) -> None:
        """Without Claude the limits part of the panel invites to connect it instead of showing empty bars."""
        if connected != self._claude:
            self._resize_after(lambda: setattr(self, "_claude", connected))

    def set_claude_version(self, version: dict | None) -> None:
        """Claude Code's version in a pill between the panel and the circles (Pepa, 13 Oct: always in sight, with
        the update when there's a newer one). version: {"installed", "latest", "state" (current / new / updating /
        failed / unknown), "target" (the version being installed), "tip"}; None hides it."""
        if version == self._version:
            return
        had = self._has_version
        self._version = version
        if self._has_version != had:
            self._relayout()
            self._auto_align()
        self.update()

    def set_collapsed(self, on: bool, animate: bool = False) -> None:
        """Folded (Pepa, 13 Oct): the panel, its strip and both circles give way to Orbit's icon where the mic is; a
        click on the icon unfolds it all again. Push-to-talk still works, the icon turns red while it listens.
        animate (a click, the menu; not at start): the fold animation plays over it (foldfx, Pepa 16 Oct), while it
        already is what it turns into and shows nothing until the animation is over."""
        if on == self._collapsed:
            return
        self._end_fx()  # (clicked again in the middle of one)
        animate = animate and self.isVisible() and foldfx.animations_on()
        anchor, shown = self.button_pos(), QRect(self.pos(), self.size())
        shot = self._snapshot(shown.size()) if animate and on else None  # folding: the panel as it is now
        self._settle()
        self._slack = 0
        self._collapsed = on
        self._session_rows, self._feed_rect, self._cta_rect = [], QRectF(), QRectF()  # nothing of the panel to hit
        self._speaker_hover = self._version_hover = self._collapse_hover = False
        if not animate:
            self._relayout()
            self._auto_align()
            self._wake()
            self._place_status()
            return
        if not on and self._has_panel:  # (what _auto_align would do, before the window changes)
            self._align, self._below = self._wanted_align(anchor)
        size = self._layout()
        place = QRect(anchor - self._btn_off, size)
        if not on:  # unfolding: the panel as it's about to be (painting it also sets where its clicks go)
            shot, shown = self._snapshot(size), place
        self._fx = foldfx.FoldFx(shot, shown, QPointF(anchor) + QPointF(self._side / 2, self._side / 2), on,
                                 self._paint_icon, self.ICON_D / 2, self.windowOpacity())
        self._fx.finished.connect(self._fx_over)
        self._fx.start()  # on the screen with what's there now, then the button hides: never neither of them
        self._fx_hidden = True
        self.repaint()
        self.setFixedSize(size)
        self.move(place.topLeft())
        self.update()
        self._wake()
        self._place_status()

    def _snapshot(self, size: QSize) -> QPixmap:
        """The window painted whole at this size, as paintEvent would (the fold animation's picture of it)."""
        ratio = self.devicePixelRatioF()
        shot = QPixmap(round(size.width() * ratio), round(size.height() * ratio))
        shot.setDevicePixelRatio(ratio)
        shot.fill(Qt.transparent)
        p = QPainter(shot)
        p.setRenderHint(QPainter.Antialiasing)
        self._paint_whole(p)
        p.end()
        return shot

    def _fx_over(self) -> None:
        """The animation's last frame is what the button shows: the button shows itself again, then the animation's
        window goes (a moment both on top of each other, never neither)."""
        fx, self._fx = self._fx, None
        self._fx_hidden = False
        self.repaint()
        if fx is not None:
            fx.stop()
            fx.close()
            fx.deleteLater()

    def _end_fx(self) -> None:
        """The fold animation ends now (the mic opens, folded again, hidden)."""
        if self._fx is not None:
            self._fx_over()

    def _collapse_rect(self) -> QRectF:
        """The fold chip's square (what its repaint covers); empty without the panel."""
        c, r = self._fold_center(), self.AGENT_D / 2
        return QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r) if c else QRectF()

    def _set_collapse_hover(self, on: bool) -> None:
        if on != self._collapse_hover:
            self._collapse_hover = on
            self.update(self._collapse_rect().toAlignedRect().adjusted(-1, -1, 1, 1))

    def _fold(self, on: bool) -> None:
        """The user's click: fold or unfold, and say so (main saves it)."""
        self.set_collapsed(on, animate=True)
        self.collapse_toggled.emit(on)

    def set_forecast(self, eta: datetime | None) -> None:
        """When the 5-hour limit runs out at the current pace (None = not before it resets)."""
        self._forecast = eta
        self.update()

    @staticmethod
    def _sessions_look(sessions: list[Session]) -> tuple:
        """What the rows show (_paint_sessions): a poll every second that changes none of it repaints nothing (one
        repaint of the layered window ~19 ms, half of Orbit's idle CPU)."""
        return tuple((s.id, s.state, s.name, s.folder, bool(s.topic), s.loop.label() if s.loop else "",
                      None if s.context is None else round(s.context * 100), len(s.needless), s.autopilot,
                      model_tag(s)) for s in sessions)

    def set_sessions(self, sessions: list[Session]) -> None:
        # the tracker changes its Session objects in place: what the rows show is kept, not worked out again from
        # self._sessions (by now those already are the new states, and the panel kept "hotovo" while a session
        # worked, or the screwdriver after it finished, until something else repainted it)
        count_before, look = len(self._sessions), self._sessions_look(sessions)
        self._sessions = sessions
        if len(sessions) != count_before:
            self._relayout()
            self._auto_align()
        if look != self._sessions_shown:
            self._sessions_shown = look
            self.update()
        else:  # clicks and tooltips get the current sessions (the rows stay where they were painted)
            self._session_rows = [(rect, new) for (rect, _), new in zip(self._session_rows, sessions)]
        working = any(s.state == "working" for s in sessions)
        if working != self._work_timer.isActive():
            self._work_timer.start() if working else self._work_timer.stop()

    def _work_angle(self) -> float:
        """The screwdriver's tilt: it turns back and forth like screwing."""
        return -45 + 24 * math.sin(self._work_phase)

    def _work_tick(self) -> None:
        if self._morph:  # (while the panel changes they're part of its picture)
            return
        # as fast as it always was (0.55 every ~93 ms)
        self._work_phase = (self._work_phase + 0.00592 * self._work_timer.interval()) % (2 * math.pi)
        if self._collapsed:
            return
        for rect in self._work_icons:
            self.update(rect.toAlignedRect())

    def set_folder_colors(self, chosen: dict) -> None:
        self._folder_colors = dict(chosen)
        self.update()

    def set_attention(self, on: bool) -> None:
        if on != self._attention:
            self._attention = on
            self._wake()
            if self._collapsed:  # the icon's orange dot
                self.update()

    def set_held(self, on: bool) -> None:
        if on != self._held:
            self._held = on
            self._wake()

    def set_muted(self, on: bool) -> None:
        if on != self._muted:
            self._muted = on
            self._update_speaker()

    def set_agent(self, on: bool, key: str = "") -> None:
        """key: the name of the agent's button (for its tooltip)."""
        self._agent_key = key or self._agent_key
        if on != self._agent_on:
            self._agent_on = on
            self.update()

    def set_agent_state(self, state: str) -> None:
        if state != self._agent_state:
            icon, red = self._icon_look(), state == "listening"
            if red or self._agent_state == "listening":
                if self._morph:  # its chip is red, or not any more, at once: not after the panel's change
                    self._freeze_morph()
                self._icon.begin(icon, self._moves(), motion.RED if red else motion.SOFT,
                                 motion.RED_HEAD if red else 0.0)
            if red:
                self._end_fx()
                self._listens()
            self._resize_after(lambda: setattr(self, "_agent_state", state))
            self._wake()
            self._sync_timer()

    def set_agent_feed(self, feed: dict | None) -> None:
        """The agent's last exchange (you, reply, send = dict name, folder, message, status, session_id) or None."""
        self._resize_after(lambda: setattr(self, "_agent_feed", feed or None))

    def _resize_after(self, change) -> None:
        """Applies a change of the agent's part and resizes the window if the panel grew or shrank."""
        size = (self._has_panel, self._panel_height())
        change()
        if (self._has_panel, self._panel_height()) != size:
            self._relayout()
            self._auto_align()
        self.update()

    def set_reading(self, on: bool) -> None:
        """Orbit reads aloud (anything: a session's answer, an artifact, the agent): the speaker in the accent colour
        with growing waves, a stop sign under the mouse."""
        if on != self._reading:
            self._reading = on
            self._wave = 0
            self._wave_timer.start() if on else self._wave_timer.stop()
            self._update_speaker()
            self._wake()

    def _wave_tick(self) -> None:
        self._wave = (self._wave + 1) % len(WAVE_GLYPHS)
        if not self._speaker_hover:  # the stop sign doesn't move
            self._update_speaker()

    def _speaker_rect(self) -> QRectF:
        c, r = self._speaker_center(), self.DIAMETER / 2
        return QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)

    def _speaker_area(self) -> QRect:
        """What a repaint of the speaker alone covers: its circle and its outline (folded: nothing)."""
        if self._collapsed:
            return QRect()
        return self._speaker_rect().toAlignedRect().adjusted(-1, -1, 1, 1)

    def _update_speaker(self) -> None:
        """Repaints just the speaker (paintEvent's short way), and a tooltip that's showing says what a click does
        now."""
        self.update(self._speaker_area())
        if self._speaker_hover and QToolTip.isVisible():
            QToolTip.showText(QCursor.pos(), self._speaker_tooltip(), self)

    def _set_speaker_hover(self, on: bool) -> None:
        if on != self._speaker_hover:
            self._speaker_hover = on
            self._speaker_down = self._speaker_down and on
            self.update(self._speaker_area())

    def _stale(self) -> bool:
        if self._usage is None:
            return True
        age = (datetime.now(timezone.utc) - self._usage.fetched_at).total_seconds()
        return age > self.STALE_AFTER_S

    def _tick(self, dt: float = motion.FRAME_MS / 1000):
        """A frame: only what moves is repainted (the mic's square ~0.4 ms, the whole window ~6 ms)."""
        self._phase = (self._phase + 2.7 * min(dt, motion.MAX_DT)) % (2 * math.pi)
        listens = (self._state == "recording" and not self._letting_go) or self._agent_state == "listening"
        target, level = self._level_source() if listens else 0.0, self._level
        # up with the voice, down slowly: the ring breathes with the words and doesn't flicker with the blocks
        self._level += (target - level) * (1 - math.exp(-dt / (0.045 if target > level else 0.16)))
        moving = self._mic_moving()  # (before the step: where it ends is painted too)
        for value in (self._disc, self._ink, self._icon, self._arc, self._pencil):
            value.step(dt)
        self._ring.step(dt, math.inf)  # (red too: motion.Fade)
        if moving or self._state in ("recording", "busy", "loading"):
            # (a loud ring reaches into the speaker's square; a frame later its trace there has to go)
            self.update(self._mic_area() if self._collapsed or max(level, self._level) > 0.35 else
                        QRegion(self._mic_area()) - QRegion(self._speaker_area()))
        if self._agent_state != "idle":
            if self._collapsed:
                self.update()
            elif (c := self._agent_center()) is not None:
                self.update(QRectF(c.x() - 21, c.y() - 21, 42, 42).toAlignedRect() & self._strip_area())
        for zone, light in list(self._glow.items()):
            if light.step(dt):
                self.update(self._zone_rect(zone))
            if not light.moving and not light.value:
                del self._glow[zone]
        if self._morph:
            if not self._morph.step(dt):
                self._morph = None
            self.update(self._panel_area())
        self._sync_timer()

    def _mic_area(self) -> QRect:
        """The mic's square (what a repaint of the mic covers)."""
        return QRect(self._btn_off, QSize(self._side, self._side))

    def _strip_area(self) -> QRect:
        """The band of chips and dots outside the panel."""
        y = self._panel.bottom() if self._below else self._panel.top() - self.STRIP_H
        return QRect(0, round(y), self.width(), self.STRIP_H)

    def _panel_area(self) -> QRegion:
        """Everything but the circles."""
        return QRegion(self.rect()) - QRegion(self._mic_area()) - QRegion(self._speaker_area())

    # -- fading out when nothing happens ----------------------------------------------------

    def wake(self) -> None:
        """Something happened worth a look – full opacity for a moment."""
        self._wake()

    def set_fade_after(self, seconds: int) -> None:
        """How long idle before it fades out (the settings); 0 = never."""
        self._fade_off = seconds <= 0
        self._fade_timer.setInterval(max(1, seconds) * 1000)
        self._wake()

    def _wake(self) -> None:
        """Fully visible now; when idle, fade out again after the set time."""
        self._animate_opacity(1.0, 150)
        if self._can_fade():
            self._fade_timer.start()
        else:
            self._fade_timer.stop()

    def _can_fade(self) -> bool:
        return self._state == "idle" and self._agent_state == "idle" and not (
            self._fade_off or self._hovered or self._attention or self._held or self._reading)

    def _fade_out(self) -> None:
        if QApplication.activePopupWidget():  # our context menu is open
            self._fade_timer.start()
        elif self._can_fade() and self._press_global is None:
            self._animate_opacity(self.FADED_OPACITY, 900)

    def _animate_opacity(self, target: float, ms: int) -> None:
        if (every := self.WORK_MS if target == 1.0 else 2 * self.WORK_MS) != self._work_timer.interval():
            self._work_timer.setInterval(every)
        self._fade.stop()
        if abs(self.windowOpacity() - target) > 0.01:
            self._fade.setDuration(ms)
            self._fade.setEasingCurve(QEasingCurve.OutCubic if target == 1.0 else QEasingCurve.InOutSine)
            self._fade.setStartValue(self.windowOpacity())
            self._fade.setEndValue(target)
            self._fade.start()

    def enterEvent(self, event):
        self._hovered = True
        self._wake()
        if self._collapsed:  # the icon lights up
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        if self._collapsed:
            self.update()
        self._set_hot("")
        self._set_speaker_hover(False)
        self._set_version_hover(False)
        self._set_collapse_hover(False)
        self._wake()
        super().leaveEvent(event)

    # -- painting ---------------------------------------------------------------------------

    def paintEvent(self, event):
        if self._fx_hidden:  # the fold animation shows it (foldfx): nothing until it's over
            return
        if self._collapsed:  # (the speaker's square reaches into the icon's: the short ways below don't apply)
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            self._paint_icon(p)
            p.end()
            return
        if self._work_icons and self._has_panel and not self._morph and self._only_work_icons(event.region()):
            self._paint_work_icons()
            return
        region = event.region()
        circles = QRegion(self._mic_area()) + QRegion(self._speaker_area())
        p = QPainter(self)
        try:  # (a painter left open by an error would keep the window from being painted ever again)
            p.setRenderHint(QPainter.Antialiasing)
            if not (round_part := region & circles).isEmpty():
                # the circles alone (a frame of the ring or the arc, the speaker's waves, the mouse over it): nothing
                # else is under their squares, so they're cleared and painted without the panel (and before it:
                # whatever goes wrong in the panel, the red of an open microphone is there)
                p.save()
                p.setClipRegion(round_part)
                p.setCompositionMode(QPainter.CompositionMode_Source)
                p.fillRect(round_part.boundingRect(), Qt.transparent)
                p.setCompositionMode(QPainter.CompositionMode_SourceOver)
                if round_part.intersects(self._mic_area()):
                    self._paint_mic(p)
                if round_part.intersects(self._speaker_area()):
                    self._paint_speaker(p)
                p.restore()
            if self._has_panel and not (rest := region - circles).isEmpty():
                p.setClipRegion(rest)
                self._paint_panel_picture(p, rest)
        finally:
            p.end()

    def _paint_whole(self, p: QPainter) -> None:
        """Everything (not folded): the panel with its strip and the version, the mic, the speaker."""
        if self._morph:  # (folded in the middle of a change)
            self._morph.paint(p, self._paint_card)
        elif self._has_panel:
            self._paint_panel_parts(p)
        self._paint_mic(p)
        self._paint_speaker(p)

    def _paint_panel_parts(self, p: QPainter, region: QRegion | None = None) -> None:
        """The panel, its strip of chips and the version; region: only what's in it (None = all of it)."""
        def wanted(zone: str) -> bool:
            return region is None or region.intersects(self._zone_rect(zone))

        if region is None or region.intersects(self._panel.toAlignedRect()):
            self._paint_panel(p, region)
        if region is None or any(region.intersects(self._zone_rect(f"dot:{name}")) for name, _ in self._dots()):
            self._paint_dots(p)
        for zone, paint in (("agent", self._paint_agent_chip), ("notes", self._paint_notes_chip),
                            ("dictations", lambda p: self._paint_glyph_chip(p, self._dictations_center(),
                                                                            DICTATIONS_GLYPH, 14, "dictations")),
                            ("history", self._paint_history_chip), ("new", self._paint_new_chip),
                            ("phone", self._paint_phone_chip), ("fold", self._paint_fold_chip),
                            ("version", self._paint_version)):
            if wanted(zone):
                paint(p)

    def _paint_panel_picture(self, p: QPainter, region: QRegion) -> None:
        """The panel by way of its picture: what's repainted alone goes into the picture first, and when a repaint
        of all of it comes out different from what's on the screen (a session's state, a new row, a limit, the theme),
        the old picture turns into the new one (motion.PanelMorph) instead of jumping."""
        ratio = self.devicePixelRatioF()
        size = QSize(round(self.width() * ratio), round(self.height() * ratio))
        layer = self._layer
        if self._morph:
            self._morph.paint(p, self._paint_card)
            return
        # (moved to a monitor with another scaling: painted anew, nothing in it has changed)
        same_place = layer is not None and layer.devicePixelRatio() == ratio and \
            self._layer_align == (self._align, self._below)
        if same_place and layer.size() == size and not (self._panel_area() - region).isEmpty():  # a part of it
            self._layer = None  # (if painting it fails: then the next one paints it all)
            _paint_on(layer, lambda q: self._paint_panel_parts(q, region), region)
            self._layer = layer
            p.drawImage(0, 0, layer)
            return
        new, self._ready = self._ready, None
        if new is None or new.size() != size:
            new = self._panel_picture(self.size())
        parts, listens = self._parts(), self._agent_state == "listening"
        if same_place and self._moves() and self._press_global is None and not self._same_picture(layer, new):
            self._morph = motion.PanelMorph(layer, self._layer_parts, self._layer_y, new, parts, self._btn_off.y(),
                                            strip_now=listens or self._layer_listens)
            self._timer.start()
            self._morph.paint(p, self._paint_card)
        else:
            p.drawImage(0, 0, new)
        self._layer, self._layer_parts, self._layer_y = new, parts, self._btn_off.y()
        self._layer_align, self._layer_listens = (self._align, self._below), listens

    def _panel_picture(self, window: QSize) -> QImage:
        """Everything but the circles, as it's now, for the window of this size."""
        return _picture(self, self._paint_panel_parts, window)

    def _same_picture(self, old: QImage, new: QImage) -> bool:
        """Nothing changed but what moves by itself: the screwdrivers' turning, the agent's moon, a light under the
        mouse (a change of theirs would start a morph after every full repaint, one after another), and the countdown
        in the header (it just changes once a minute: an idle button paints that once)."""
        if old.size() != new.size():
            return False
        rects = [r.toAlignedRect() for r in self._work_icons]
        rects.append(QRectF(self._panel.left() + 1, self._panel.top() + 1, self._panel.width() - 2,
                            self.PAD + self.HEADER_H - 1).toAlignedRect())
        rects += [self._zone_rect(zone) for zone, light in self._glow.items() if light.moving]
        if self._agent_state != "idle" and (c := self._agent_center()) is not None:
            rects.append(QRectF(c.x() - 21, c.y() - 21, 42, 42).toAlignedRect() & self._strip_area() & self.rect())
        if rects:
            ratio, old = new.devicePixelRatio(), old.copy()

            def copy(p: QPainter) -> None:
                p.setCompositionMode(QPainter.CompositionMode_Source)
                for r in rects:
                    p.drawImage(QRectF(r), new,
                                QRectF(r.x() * ratio, r.y() * ratio, r.width() * ratio, r.height() * ratio))
            _paint_on(old, copy)
        return old == new

    def _freeze_morph(self) -> None:
        """A change of the panel on the way becomes a picture: the next one starts from it."""
        morph, self._morph = self._morph, None
        try:
            self._layer = _picture(self, lambda p: morph.paint(p, self._paint_card))
            self._layer_parts, self._layer_y = morph.parts_now(), morph.new_y
        except Exception:  # (without a picture the next change just comes at once)
            self._layer = None

    def _parts(self) -> dict[str, tuple[float, float]]:
        """The panel's bands, (top, bottom) measured from the circles' top: what slides when one comes or goes."""
        zero, top = self._btn_off.y(), self._panel.top()
        parts = {"card": (top - zero, self._panel.bottom() - zero)}
        strip = self._panel.bottom() if self._below else top - self.STRIP_H
        parts["strip"] = (strip - zero, strip + self.STRIP_H - zero)
        if self._has_version:
            y = self._version_layout()[0].top()
            parts["version"] = (y - 1 - zero, y + self.VER_PILL_H + 1 - zero)
        y = top - zero

        def band(key: str, height: float) -> None:
            nonlocal y
            parts[key] = (y, y + height)
            y += height

        band("head", self.PAD + self.HEADER_H)
        if self._show_usage:
            if self._usage and self._usage.limits and self._claude is not False:
                for lim in self._usage.limits:
                    band(f"limit:{lim.label}", self.ROW_H)
            else:
                band("note", self.ROW_H)
        if self._sessions:
            if self._show_usage:
                band("line", self.SEP_H)
            for s in self._sessions:
                band(f"row:{s.id}", self.ROW_H)
        if self._show_feed:
            band("feed", self.SEP_H + self.ROW_H + len(self._feed_rows()) * self.FEED_LINE)
        band("foot", self._panel.bottom() - zero - y)
        return parts

    def _paint_mic(self, p: QPainter) -> None:
        """The mic circle: red with the level ring while it listens, orange with the arc while it's busy, and
        everything between two states (set_state)."""
        c, r = self._button_center(), self.DIAMETER / 2
        if self._ring.value > 0.01:
            ring = r + (2 + self._level * (self.MARGIN - 2)) * self._ring.value
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(229, 72, 77, round(90 * min(1.0, self._ring.value))))
            p.drawEllipse(c, ring, ring)
        paint_mic(p, QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r), self._state, self._editing, self._mic_look(),
                  self._pencil.value)
        self._paint_arc(p, QRectF(c.x() - r + 4, c.y() - r + 4, 2 * r - 8, 2 * r - 8), COLORS[self._arc_state][1], 3)

    def _paint_arc(self, p: QPainter, rect: QRectF, color: str, width: float) -> None:
        """The busy arc: a faint whole ring gathers into a quarter that goes round; done, it closes and fades."""
        k = min(1.0, self._arc.value)
        if k <= 0.01:
            return
        ink = QColor(color)
        ink.setAlphaF(k)
        pen = QPen(ink, width)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawArc(rect, int(-math.degrees(self._phase) * 16 * 2), round((90 + 268 * (1 - k)) * 16))

    def _paint_speaker(self, p: QPainter) -> None:
        """The speaker circle, styled like the mic: white speaker = Orbit makes sounds, grey crossed speaker =
        muted, accent colour with growing waves = reading aloud right now (under the mouse a stop sign: that's what
        a click does then). Lighter under the mouse, darker while pressed."""
        rect = self._speaker_rect()
        if self._reading:
            dark, light = QColor(theme.ACCENT), QColor(theme.ACCENT).lighter(112)
        else:
            dark, light = theme.tint("#2F3542"), theme.tint("#3B4356")
        lit = self._glow.get("speaker")
        k = lit.value if lit and lit.moving else float(self._speaker_hover)
        bg = motion.mix(dark, light, k)
        if self._speaker_down:
            bg = bg.darker(118)
        outline = motion.mix(QColor(0, 0, 0, 60), QColor(255, 255, 255, 60), k)
        p.setPen(QPen(outline, max(1.0, rect.width() / 40)))
        p.setBrush(bg)
        p.drawEllipse(rect)
        if self._reading and self._speaker_hover:  # stop
            side = rect.width() * 0.27
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#FFFFFF"))
            stop = QRectF(0, 0, side, side)
            stop.moveCenter(rect.center())
            p.drawRoundedRect(stop, 2.5, 2.5)
            return
        font = QFont(theme.icon_font())
        font.setPixelSize(int(rect.height() * 0.46))
        p.setFont(font)
        if self._reading:
            # from where the whole speaker starts: centred, a glyph with fewer waves would move the speaker sideways
            left = rect.center().x() - QFontMetricsF(font).horizontalAdvance(SPEAKER_GLYPH) / 2
            p.setPen(QColor("#FFFFFF"))
            p.drawText(QRectF(left, rect.top(), rect.right() - left, rect.height()), Qt.AlignLeft | Qt.AlignVCenter,
                       WAVE_GLYPHS[self._wave])
        elif self._muted:
            p.setPen(QColor("#B5BED0" if self._speaker_hover else "#8B96AD"))
            p.drawText(rect, Qt.AlignCenter, MUTE_GLYPH)
        else:
            p.setPen(QColor("#FFFFFF"))
            p.drawText(rect, Qt.AlignCenter, SPEAKER_GLYPH)

    def _speaker_tooltip(self) -> str:
        more = "\nPravým tlačítkem: přečíst znovu, pípání, hlas."
        if self._reading:
            return "Čtu nahlas. Klikni a přestanu (zvuky zůstanou zapnuté)." + more
        if self._muted:
            return ("Orbit je ztlumený: nepípá, bubliny jsou bez zvuku a nic nečte nahlas.\nKlikni a zvuky zapneš."
                    + more)
        return "Zvuky jsou zapnuté: pípání, zvuky bublin a předčítání.\nKlikni a Orbit ztlumíš." + more

    def _paint_dots(self, p: QPainter) -> None:
        """Theme colour dots in a small pill of the panel's style; a ring marks the current one."""
        dots = self._dots()
        first, last = dots[0][1], dots[-1][1]
        half = self.PILL_H / 2
        pill = QRectF(first.x() - half, first.y() - half, last.x() - first.x() + self.PILL_H, self.PILL_H)
        bg = theme.tint("#181B22")
        bg.setAlpha(235)
        p.setPen(QPen(QColor(255, 255, 255, 28), 1))
        p.setBrush(bg)
        p.drawRoundedRect(pill.adjusted(0.5, 0.5, -0.5, -0.5), half, half)
        r = self.DOT / 2
        for name, c in dots:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(theme.THEMES[name][1]))
            wide = r + 1.2 * self._light(f"dot:{name}")
            p.drawEllipse(c, wide, wide)
            if name == theme.current:
                p.setPen(QPen(QColor("#E6E8EC"), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(c, r + 2.5, r + 2.5)

    def _paint_chip(self, p: QPainter, c: QPointF, zone: str) -> None:
        """A chip's disc, lighter under the mouse."""
        k, r = self._light(zone), self.AGENT_D / 2
        p.setPen(QPen(QColor(255, 255, 255, round(28 + 42 * k)), 1))
        p.setBrush(motion.mix(theme.tint("#181B22"), theme.tint("#2A3245"), k))
        p.drawEllipse(c, r - 0.5, r - 0.5)

    def _paint_fold_chip(self, p: QPainter) -> None:
        """The fold chip, a chip like the history's with a bold white dash (minimize), lighter under the mouse.
        (In 1.2.0 a thin grey dash in the panel's header: next to the limit's countdown it read as punctuation.)"""
        c = self._fold_center()
        if c is None:
            return
        self._paint_chip(p, c, "fold")
        p.setPen(QPen(QColor("#E6E8EC"), 2, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(c.x() - 5.5, c.y() + 0.5), QPointF(c.x() + 5.5, c.y() + 0.5))

    def _paint_icon(self, p: QPainter, c: QPointF | None = None, scale: float = 1.0, spin: float = 0.0,
                    moon: float | None = None) -> None:
        """Folded: Orbit's icon (the website's favicon: a planet with a tilted orbit and a moon in the accent colour)
        where the mic is. Red while it listens, with the level ring like the mic; the busy and loading arc; an orange
        dot when a session waits for the user. The fold animation (foldfx) paints it at its centre c, bigger or
        smaller (scale), turned (spin, degrees clockwise) and with the moon elsewhere on its orbit (moon: radians,
        clockwise from the orbit's right end, behind the planet on the far side; None = where it sits)."""
        c = self._button_center() if c is None else c
        r = self.ICON_D / 2 * scale
        ringed = 1.0 if self._agent_state == "listening" else self._ring.value
        if ringed > 0.01:
            ring = r + (2 + self._level * (self.MARGIN - 2)) * ringed
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(229, 72, 77, round(90 * min(1.0, ringed))))
            p.drawEllipse(c, ring, ring)
        bg = self._icon_look()
        p.setPen(QPen(QColor(255, 255, 255, 50), 1))
        p.setBrush(bg)
        p.drawEllipse(c, r - 0.5, r - 0.5)
        s = 2 * r / 32  # the favicon's 32 units
        light, back = QColor("#EEF2FA"), bg
        orbit = QRectF(-11.8 * s, -4.2 * s, 23.6 * s, 8.4 * s)
        if moon is None:
            moon_at, moon_r, behind = QPointF(9 * s, 2.7 * s), 2 * s, False
        else:  # on the orbit, a touch bigger in front and smaller behind
            moon_at = QPointF(11.8 * math.cos(moon) * s, 4.2 * math.sin(moon) * s)
            moon_r = 2 * s * (1 + 0.15 * (math.sin(moon) - math.sin(foldfx.MOON_REST)))
            behind = math.sin(moon) < 0

        def paint_moon():
            p.setPen(QPen(back, 1.2 * s))
            p.setBrush(QColor(theme.ACCENT))
            p.drawEllipse(moon_at, moon_r, moon_r)

        p.save()
        p.translate(c)
        p.rotate(-24 + spin)
        faint = QColor(light)
        faint.setAlphaF(0.55)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(faint, 1.6 * s))
        p.drawArc(orbit, 0, 180 * 16)  # behind the planet
        if behind:
            paint_moon()
        p.setPen(Qt.NoPen)
        p.setBrush(light)
        p.drawEllipse(QPointF(0, 0), 6 * s, 6 * s)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(back, 2.8 * s))
        p.drawArc(orbit, 180 * 16, 180 * 16)  # in front of it, with a gap
        p.setPen(QPen(light, 1.6 * s, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(orbit, 180 * 16, 180 * 16)
        if not behind:
            paint_moon()
        p.restore()
        self._paint_arc(p, QRectF(c.x() - r + 2, c.y() - r + 2, 2 * r - 4, 2 * r - 4),
                        COLORS["busy"][0] if self._arc_state == "busy" else COLORS["loading"][1], 2.5)
        if self._attention:  # a session waits for the user
            dot = QPointF(c.x() + r * 0.72, c.y() - r * 0.72)
            p.setPen(QPen(bg, 2))
            p.setBrush(SESSION_COLORS["waiting"])
            p.drawEllipse(dot, 5, 5)

    def _paint_version(self, p: QPainter) -> None:
        """Claude Code's version in a pill of the panel's style (readable on any wallpaper), with "Aktualizovat"
        in the accent colour when there's a newer one."""
        pill, button = self._version_layout()
        if pill.isEmpty():
            return
        parts, label = self._version_parts()
        font, bold, button_font = self._version_fonts()
        half = pill.height() / 2
        p.setPen(QPen(QColor(255, 255, 255, 28), 1))
        p.setBrush(self._panel_bg())
        p.drawRoundedRect(pill.adjusted(0.5, 0.5, -0.5, -0.5), half, half)
        x, room = pill.left() + 12, (button.left() - 8 if label else pill.right() - 12)
        for text, color, is_bold in parts:
            f = bold if is_bold else font
            p.setFont(f)
            p.setPen(QColor(color))
            shown = QFontMetricsF(f).elidedText(text, Qt.ElideRight, max(0.0, room - x))
            p.drawText(QRectF(x, pill.top(), max(0.0, room - x), pill.height()), Qt.AlignLeft | Qt.AlignVCenter,
                       shown)
            x += QFontMetricsF(f).horizontalAdvance(shown)
        if label:
            bg = QColor(theme.ACCENT)
            p.setPen(Qt.NoPen)
            lit = self._glow.get("version")
            p.setBrush(motion.mix(bg, bg.lighter(115), lit.value if lit and lit.moving else float(self._version_hover)))
            p.drawRoundedRect(button, button.height() / 2, button.height() / 2)
            p.setFont(button_font)
            p.setPen(QColor(theme.ON_ACCENT))
            p.drawText(button, Qt.AlignCenter, label)

    def _paint_notes_chip(self, p: QPainter) -> None:
        """The user's notebook (their own tasks): an empty spiral notebook in a chip like the agent's, with the
        number of active tasks."""
        c = self._notes_center()
        if c is None:
            return
        r = self.AGENT_D / 2
        self._paint_chip(p, c, "notes")
        ink = QColor("#C9D1DC")
        cover = QRectF(c.x() - 5, c.y() - 7.5, 12, 15)
        p.setPen(QPen(ink, 1.4))
        p.setBrush(theme.tint("#22304A"))
        p.drawRoundedRect(cover, 2, 2)
        p.setPen(QPen(ink, 1.2))
        p.setBrush(Qt.NoBrush)
        for i in range(4):  # the spiral binding on its left edge
            y = cover.top() + 2.5 + i * 3.3
            p.drawArc(QRectF(cover.left() - 2.2, y - 1.1, 3.4, 2.2), 30 * 16, 300 * 16)
        if self._notes_active:
            badge = QPointF(c.x() + r * 0.62, c.y() - r * 0.62)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(theme.ACCENT))
            p.drawEllipse(badge, 6.5, 6.5)
            font = QFont("Segoe UI")
            font.setPixelSize(9)
            font.setBold(True)
            p.setFont(font)
            p.setPen(QColor(theme.ON_ACCENT))
            p.drawText(QRectF(badge.x() - 6.5, badge.y() - 6.5, 13, 13), Qt.AlignCenter,
                       str(self._notes_active) if self._notes_active < 10 else "9+")

    def _paint_history_chip(self, p: QPainter) -> None:
        """The session history: a clock with an arrow going back, in a chip like the notebook's."""
        self._paint_glyph_chip(p, self._history_center(), HISTORY_GLYPH, 15, "history")

    def _paint_new_chip(self, p: QPainter) -> None:
        """The + for a new session in a favourite folder, a chip like the history's."""
        self._paint_glyph_chip(p, self._new_center(), ADD_GLYPH, 13, "new")

    def _paint_phone_chip(self, p: QPainter) -> None:
        """The Autopilot: a phone in a chip like the +'s, with how many sessions are on it (in the accent colour)."""
        c = self._phone_center()
        self._paint_glyph_chip(p, c, PHONE_GLYPH, 14, "phone")
        if c is None or not self._autopilots:
            return
        r = self.AGENT_D / 2
        badge = QPointF(c.x() + r * 0.62, c.y() - r * 0.62)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.ACCENT))
        p.drawEllipse(badge, 6.5, 6.5)
        font = QFont("Segoe UI")
        font.setPixelSize(9)
        font.setBold(True)
        p.setFont(font)
        p.setPen(QColor(theme.ON_ACCENT))
        p.drawText(QRectF(badge.x() - 6.5, badge.y() - 6.5, 13, 13), Qt.AlignCenter,
                   str(self._autopilots) if self._autopilots < 10 else "9+")

    def _paint_glyph_chip(self, p: QPainter, c: QPointF | None, glyph: str, size: int, zone: str) -> None:
        if c is None:
            return
        r = self.AGENT_D / 2
        self._paint_chip(p, c, zone)
        font = QFont(theme.icon_font())
        font.setPixelSize(size)
        p.setFont(font)
        p.setPen(motion.mix(QColor("#C9D1DC"), QColor("#FFFFFF"), self._light(zone)))
        p.drawText(QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r), Qt.AlignCenter, glyph)

    def _paint_agent_chip(self, p: QPainter) -> None:
        """The voice agent: a small planet with a ring and a moon. Red while it listens, the moon circles while it
        thinks, it glows while it speaks, orange while it waits for Pepa's yes."""
        c = self._agent_center()
        if c is None:
            return
        state, r = self._agent_state, self.AGENT_D / 2
        color = QColor(LISTEN if state == "listening" else "#F5A524" if state == "confirm" else theme.ACCENT)
        p.setPen(Qt.NoPen)
        if state in ("listening", "speaking", "confirm"):
            pulse = self._level if state == "listening" else 0.5 + 0.5 * math.sin(self._phase * 2)
            halo = QColor(color)
            halo.setAlpha(int(45 + 60 * pulse))
            p.setBrush(halo)
            p.save()  # (not over the panel's edge: a frame of the chip repaints only the strip)
            p.setClipRect(self._strip_area(), Qt.IntersectClip)
            p.drawEllipse(c, r + 1.5 + 3.5 * pulse, r + 1.5 + 3.5 * pulse)
            p.restore()
        k = self._light("agent")
        bg = QColor(LISTEN) if state == "listening" else motion.mix(theme.tint("#181B22"), theme.tint("#2A3245"), k)
        p.setPen(QPen(QColor(255, 255, 255, round(28 + 42 * k)), 1))
        p.setBrush(bg)
        p.drawEllipse(c, r - 0.5, r - 0.5)

        ink = QColor("#FFFFFF") if state == "listening" else color
        a, b, planet, moon = r * 0.8, r * 0.27, r * 0.38, r * 0.15
        t = self._phase * 1.6 if state in ("transcribing", "thinking") else math.radians(40)
        moon_at, moon_front = QPointF(a * math.cos(t), b * math.sin(t)), math.sin(t) >= 0
        ring_pen, gap_pen = QPen(ink, 1.6), QPen(bg, 4.0)  # the gap keeps the ring apart from the planet
        ring_pen.setCapStyle(Qt.RoundCap)
        p.save()
        p.translate(c)
        p.rotate(-24)
        ring = QRectF(-a, -b, 2 * a, 2 * b)

        def draw_moon():
            p.setPen(QPen(bg, 1.6))
            p.setBrush(ink)
            p.drawEllipse(moon_at, moon, moon)

        far = QColor(ink)
        far.setAlphaF(0.7)
        p.setPen(QPen(far, 1.6))
        p.setBrush(Qt.NoBrush)
        p.drawArc(ring, 0, 180 * 16)  # the far half of the ring, behind the planet
        if not moon_front:
            draw_moon()
        shade = QRadialGradient(QPointF(-planet * 0.45, -planet * 0.5), planet * 1.6)  # lit from the top left
        shade.setColorAt(0.0, ink.lighter(135))
        shade.setColorAt(1.0, ink.darker(150))
        p.setPen(Qt.NoPen)
        p.setBrush(shade)
        p.drawEllipse(QPointF(0, 0), planet, planet)
        p.setBrush(Qt.NoBrush)
        p.setPen(gap_pen)
        p.drawArc(ring, 200 * 16, 140 * 16)  # the near half, in front of it
        p.setPen(ring_pen)
        p.drawArc(ring, 180 * 16, 180 * 16)
        if moon_front:
            draw_moon()
        p.restore()

    def _agent_tooltip(self) -> str:
        return (f"Agent Orbit: podrž {hotkey.in_sentence(self._agent_key)} a mluv. Nebo klikni (tím tlačítkem nebo "
                "sem) a mluv, poslouchá, dokud se neodmlčíš.\nZeptej se, co dělají relace, nebo mu řekni, co má kam "
                "napsat. Než něco pošle, přečte ti to a počká na tvoje „jo“.")

    def _only_work_icons(self, region: QRegion) -> bool:
        """Is this repaint just the turning screwdrivers (_work_tick), nothing else?"""
        icons = QRegion()
        for rect in self._work_icons:
            icons += QRegion(rect.toAlignedRect())
        return region.subtracted(icons).isEmpty()

    def _paint_work_icons(self) -> None:
        """Only the screwdrivers: the panel's background under each (set, not blended: the square may still hold the
        last frame) and the screwdriver turned a bit further."""
        for on in (self, self._layer):  # (its picture must be what's on the screen: _paint_panel_picture)
            if on is None:
                continue
            p = QPainter(on)
            p.setRenderHint(QPainter.Antialiasing)
            for rect in self._work_icons:
                p.setCompositionMode(QPainter.CompositionMode_Source)
                p.fillRect(rect.toAlignedRect(), self._panel_bg())
                p.setCompositionMode(QPainter.CompositionMode_SourceOver)
                row = next((s.id for r, s in self._session_rows if r.contains(rect.center())), "")
                if light := self._light(f"row:{row}"):
                    p.fillRect(rect.toAlignedRect(), QColor(255, 255, 255, round(15 * light)))
                _screwdriver(p, rect.center(), self._work_angle())
            p.end()

    @staticmethod
    def _panel_bg() -> QColor:
        bg = theme.tint("#181B22")
        bg.setAlpha(235)
        return bg

    def _paint_card(self, p: QPainter, top: float, bottom: float) -> None:
        """The empty panel from top to bottom (while it grows or shrinks)."""
        rect = QRectF(self._panel.left(), top, self._panel.width(), bottom - top)
        p.setPen(QPen(QColor(255, 255, 255, 28), 1))
        p.setBrush(self._panel_bg())
        p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)

    def _paint_panel(self, p: QPainter, region: QRegion | None = None) -> None:
        """region: only sessions' rows in it are painted (a light under the mouse), None = everything."""
        rect = self._panel
        self._paint_card(p, rect.top(), rect.bottom())

        font = QFont("Segoe UI")
        font.setPixelSize(11)
        bold = QFont(font)
        bold.setWeight(QFont.DemiBold)
        text, dim = QColor("#E6E8EC"), QColor("#9AA1AD")
        x, right = rect.left() + 10, rect.right() - 10
        y = rect.top() + self.PAD
        if region is not None and self._session_rows and \
                (region - QRegion(QRectF(rect.left(), self._session_rows[0][0].top(), rect.width(),
                                         self.ROW_H * len(self._session_rows)).toAlignedRect())
                 & QRegion(rect.toAlignedRect())).isEmpty():
            self._paint_sessions(p, x, right, self._session_rows[0][0].top(), font, bold, text, dim, region)
            return

        self._work_icons = []
        header = QRectF(x, y, right - x, self.HEADER_H)
        p.setFont(bold)
        p.setPen(dim)
        p.drawText(header, Qt.AlignLeft | Qt.AlignVCenter, "Claude")
        if self._show_usage and self._claude is not False:
            self._paint_header_note(p, header, font, text, dim)
        y += self.HEADER_H
        if self._show_usage:
            y = self._paint_limits(p, x, right, y, font, bold, text, dim)
        self._session_rows = []
        if self._sessions:
            if self._show_usage:
                p.setPen(QPen(QColor(255, 255, 255, 22), 1))
                p.drawLine(QPointF(x, y + self.SEP_H / 2), QPointF(right, y + self.SEP_H / 2))
                y += self.SEP_H
            y = self._paint_sessions(p, x, right, y, font, bold, text, dim)
        self._feed_rect = QRectF()
        if self._show_feed:
            p.setPen(QPen(QColor(255, 255, 255, 22), 1))
            p.drawLine(QPointF(x, y + self.SEP_H / 2), QPointF(right, y + self.SEP_H / 2))
            self._paint_feed(p, x, right, y + self.SEP_H, font, bold, text, dim)

    def _header_note(self, room: float, metrics: QFontMetricsF) -> tuple[str, str, bool]:
        """Right side of the header, the longest wording that fits in room: (orange warning, dim rest, the refresh
        icon before it). When the 5-hour limit resets – and when it runs out first at this pace, never one without
        the other (Pepa, 10 Oct: a bare "dojde v 15:51" with the reset time gone said nothing)."""
        session = self._usage.get("session") if self._usage else None
        resets = session.resets_at if session else None
        if self._usage_error and self._stale():
            return "", "neaktuální", False
        if self._forecast:
            eta = clock(self._forecast)
            wordings = [(f"Při tomhle tempu vyčerpáš limit 5 h v {eta}", f" · obnoví se až v {clock(resets)}"),
                        (f"Limit 5 h vyčerpáš asi v {eta}", f" · obnoví se v {clock(resets)}"),
                        (f"5 h dojde v {eta}", f" · obnova {clock(resets)}")] if resets else \
                [(f"Při tomhle tempu vyčerpáš limit 5 h v {eta}", ""), (f"Limit 5 h vyčerpáš asi v {eta}", ""),
                 (f"5 h dojde v {eta}", "")]
            fits = [w for w in wordings if metrics.horizontalAdvance(w[0] + w[1]) <= room]
            return (*(fits or wordings)[0], False)
        if resets:
            left = countdown(resets)
            wordings = [f"limit 5 h se obnoví v {clock(resets)}" + (f" (za {left})" if left != "teď" else ""),
                        f"5 h: obnova v {clock(resets)}", left]
            return "", next((w for w in wordings if metrics.horizontalAdvance(w) + 18 <= room), wordings[-1]), True
        return "", "", False

    def _paint_header_note(self, p: QPainter, header: QRectF, font: QFont, text: QColor, dim: QColor) -> None:
        metrics = QFontMetricsF(font)
        room = header.width() - QFontMetricsF(p.font()).horizontalAdvance("Claude") - 16
        warning, rest, refresh_icon = self._header_note(room, metrics)
        p.setFont(font)
        rest_w = metrics.horizontalAdvance(rest)
        p.setPen(dim)
        p.drawText(header, Qt.AlignRight | Qt.AlignVCenter, rest)
        if warning:
            p.setPen(QColor("#F5A524"))
            p.drawText(header.adjusted(0, 0, -rest_w, 0), Qt.AlignRight | Qt.AlignVCenter, warning)
        if refresh_icon:
            icon_font = QFont(theme.icon_font())
            icon_font.setPixelSize(12)
            p.setFont(icon_font)
            p.setPen(text)
            p.drawText(QRectF(header.right() - rest_w - 18, header.top(), 14, header.height()),
                       Qt.AlignCenter, REFRESH_GLYPH)

    def _paint_link_row(self, p: QPainter, row: QRectF, note: str, link: str, kind: str, font: QFont, bold: QFont,
                        dim: QColor) -> None:
        """A dim note with a small call to action on the right (see _cta_kind)."""
        link_w = QFontMetricsF(bold).horizontalAdvance(link)
        p.setFont(font)
        p.setPen(dim)
        p.drawText(row.adjusted(0, 0, -link_w - 10, 0), Qt.AlignLeft | Qt.AlignVCenter,
                   QFontMetricsF(font).elidedText(note, Qt.ElideRight, row.width() - link_w - 10))
        p.setFont(bold)
        p.setPen(QColor(theme.ACCENT))
        p.drawText(row, Qt.AlignRight | Qt.AlignVCenter, link)
        self._cta_rect, self._cta_kind = row.adjusted(-6, 0, 6, 0), kind

    def _paint_limits(self, p: QPainter, x: float, right: float, y: float, font: QFont, bold: QFont, text: QColor,
                      dim: QColor) -> float:
        self._cta_rect, self._cta_kind = QRectF(), ""
        row = QRectF(x, y, right - x, self.ROW_H)
        if self._claude is False:  # not connected: a small call to action instead of empty bars
            self._paint_link_row(p, row, "Limity uvidíš, až připojíš Claude Code.", "Připojit Clauda →", "connect",
                                 font, bold, dim)
            return y + self.ROW_H
        if self._usage and not self._usage.limits and self._usage.action == "statusline":
            self._paint_link_row(p, row, self._usage.note, "Zapnout →", "statusline", font, bold, dim)
            return y + self.ROW_H
        if not self._usage or not self._usage.limits:
            p.setPen(dim)
            p.setFont(font)
            msg = self._usage.note if self._usage and self._usage.note else \
                "Načítám…" if not self._usage_error else "Nedostupné – najeď myší"
            p.drawText(row, Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetricsF(font).elidedText(msg, Qt.ElideRight, row.width()))
            return y + self.ROW_H

        if self._stale():
            p.setOpacity(0.5)
        label_w, pct_w = 44, 36
        for lim in self._usage.limits:
            row = QRectF(x, y, right - x, self.ROW_H)
            p.setFont(bold)
            p.setPen(text)
            p.drawText(QRectF(row.left(), row.top(), label_w, row.height()), Qt.AlignLeft | Qt.AlignVCenter,
                       lim.label)
            p.setFont(font)
            p.drawText(QRectF(row.right() - pct_w, row.top(), pct_w, row.height()),
                       Qt.AlignRight | Qt.AlignVCenter, f"{lim.percent:.0f} %")
            bar = QRectF(row.left() + label_w + 4, row.center().y() - 3, row.width() - label_w - pct_w - 10, 6)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 30))
            p.drawRoundedRect(bar, 3, 3)
            filled = QRectF(bar.left(), bar.top(), bar.width() * min(100.0, max(0.0, lim.percent)) / 100, bar.height())
            if filled.width() > 0:
                p.setBrush(_bar_color(lim.percent))
                p.drawRoundedRect(filled, 3, 3)
            y += self.ROW_H
        p.setOpacity(1.0)
        return y

    def _paint_sessions(self, p: QPainter, x: float, right: float, y: float, font: QFont, bold: QFont,
                        text: QColor, dim: QColor, region: QRegion | None = None) -> float:
        """One row per Claude Code session: status dot, its topic (with a /loop: a mark and until when; with
        background shells it doesn't need: an orange mark and how many), its folder, what it's doing, how full its
        context is. region: only the rows in it."""
        pct_w, state_w, gap, icon_w = 34, 70, 10, 12
        metrics, bold_metrics = QFontMetricsF(font), QFontMetricsF(bold)
        icon_font = QFont(theme.icon_font())
        icon_font.setPixelSize(10)
        check_font = QFont(icon_font)
        check_font.setPixelSize(11)
        # its folder always in its own column, in its colour: a session Claude Code hasn't named yet (nothing asked in
        # it so far) is "Nová relace" until it is, not its folder's name in the topic's place (with a model after it,
        # "orbit Sonnet 5.5", the folder looked missing)
        folder_w = min(110.0, max(metrics.horizontalAdvance(s.folder) for s in self._sessions)) \
            if self._sessions else 0.0
        for s in self._sessions:
            row = QRectF(x, y, right - x, self.ROW_H)
            wide = row.adjusted(-6, 0, 6, 0)
            if region is None:
                self._session_rows.append((wide, s))
            elif not region.intersects(wide.toAlignedRect()):
                y += self.ROW_H
                continue
            if light := self._light(f"row:{s.id}"):  # under the mouse: a click goes to its window
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, round(15 * light)))
                p.drawRoundedRect(wide.adjusted(3, 0.5, 0, -0.5), 5, 5)
            hue = QColor(colors.accent(colors.color_for(s.cwd or s.folder, self._folder_colors)))
            p.setPen(Qt.NoPen)
            p.setBrush(hue)  # its folder's colour, as its terminal's background (colors.py)
            p.drawRoundedRect(QRectF(row.left() - 6, row.top() + 6, 2.5, row.height() - 12), 1.25, 1.25)
            p.setBrush(SESSION_COLORS[s.state])
            p.drawEllipse(QPointF(row.left() + 4, row.center().y()), 3.5, 3.5)
            p.setFont(bold)
            p.setPen(text)
            name_rect = QRectF(row.left() + 13, row.top(),
                               row.width() - 13 - (folder_w + gap if folder_w else 0) - state_w - pct_w, row.height())
            loop = s.loop.label() if s.loop else ""
            loop_w = icon_w + 2 + metrics.horizontalAdvance(loop) if loop else 0.0
            pilot = s.autopilot
            pilot_w = icon_w + 2 + metrics.horizontalAdvance(pilot) if pilot else 0.0
            needless = len(s.needless)
            count = str(needless) if needless > 1 else ""
            shell_w = icon_w + (2 + metrics.horizontalAdvance(count) if count else 0) if needless else 0.0
            tag = model_tag(s)
            tag_w = metrics.horizontalAdvance(tag) if tag else 0.0
            marks_w = (loop_w + 6 if loop else 0) + (pilot_w + 6 if pilot else 0) + (shell_w + 6 if needless else 0) \
                + (tag_w + 6 if tag else 0)
            name_metrics = bold_metrics if s.topic else metrics
            if not s.topic:
                p.setFont(font)
                p.setPen(dim)
            name = name_metrics.elidedText(s.topic or UNTITLED, Qt.ElideRight, name_rect.width() - marks_w)
            p.drawText(name_rect, Qt.AlignLeft | Qt.AlignVCenter, name)
            left = name_rect.left() + name_metrics.horizontalAdvance(name) + 6
            if tag:  # another model than the default (or Orbit switching it): its name, dim; accent while switching
                p.setFont(font)
                p.setPen(QColor(theme.ACCENT) if s.model_switch else dim)
                p.drawText(QRectF(left, row.top(), tag_w, row.height()), Qt.AlignLeft | Qt.AlignVCenter, tag)
                left += tag_w + 6
            if pilot:  # on the Autopilot: a phone and its round or the next call's time, in the accent colour
                p.setPen(QColor(theme.ACCENT))
                p.setFont(icon_font)
                p.drawText(QRectF(left, row.top(), icon_w, row.height()), Qt.AlignCenter, PHONE_GLYPH)
                p.setFont(font)
                p.drawText(QRectF(left + icon_w + 2, row.top(), pilot_w, row.height()),
                           Qt.AlignLeft | Qt.AlignVCenter, pilot)
                left += pilot_w + 6
            if loop:  # right after the name, in the accent colour
                p.setPen(QColor(theme.ACCENT))
                p.setFont(icon_font)
                p.drawText(QRectF(left, row.top(), icon_w, row.height()), Qt.AlignCenter, LOOP_GLYPH)
                p.setFont(font)
                p.drawText(QRectF(left + icon_w + 2, row.top(), loop_w, row.height()), Qt.AlignLeft | Qt.AlignVCenter,
                           loop)
                left += loop_w + 6
            if needless:  # shells left running that nobody needs: the tooltip and the right click tell more
                p.setPen(QColor("#F5A524"))
                p.setFont(icon_font)
                p.drawText(QRectF(left, row.top(), icon_w, row.height()), Qt.AlignCenter, SHELL_GLYPH)
                p.setFont(font)
                if count:
                    p.drawText(QRectF(left + icon_w + 2, row.top(), shell_w, row.height()),
                               Qt.AlignLeft | Qt.AlignVCenter, count)
            p.setFont(font)
            if folder_w:
                p.setPen(hue)
                p.drawText(QRectF(name_rect.right() + gap, row.top(), folder_w, row.height()),
                           Qt.AlignLeft | Qt.AlignVCenter, metrics.elidedText(s.folder, Qt.ElideRight, folder_w))
            label = STATE_LABELS[s.state]
            p.setPen(SESSION_COLORS[s.state] if s.state in ("waiting", "error") else
                     text if s.state == "working" else dim)
            p.drawText(QRectF(row.right() - pct_w - state_w, row.top(), state_w, row.height()),
                       Qt.AlignRight | Qt.AlignVCenter, label)
            # an icon before it, to tell at a glance: a screwdriver at work (it turns, _work_tick), a check when done
            icon = QRectF(row.right() - pct_w - metrics.horizontalAdvance(label) - 19,
                          row.center().y() - 8, 16, 16)
            if s.state == "working":
                if region is None:
                    self._work_icons.append(icon)
                _screwdriver(p, icon.center(), self._work_angle())
            elif s.state in ("done", "idle"):
                p.setFont(check_font)
                p.setPen(SESSION_COLORS["done"])
                p.drawText(icon, Qt.AlignCenter, CHECK_GLYPH)
                p.setFont(font)
            if s.context is not None:
                p.setPen(QColor("#F5A524") if s.context >= 0.8 else dim)
                p.drawText(QRectF(row.right() - pct_w, row.top(), pct_w, row.height()),
                           Qt.AlignRight | Qt.AlignVCenter, f"{s.context * 100:.0f} %")
            y += self.ROW_H
        return y

    @staticmethod
    def _feed_font() -> QFont:
        font = QFont("Segoe UI")
        font.setPixelSize(11)
        return font

    def _feed_rows(self) -> list[tuple[str, str]]:
        """The agent's part of the panel below its title row, as (style, text) lines."""
        feed, font, width = self._agent_feed or {}, self._feed_font(), self.PANEL_W - 20
        rows = [("you", feed["you"])] if feed.get("you") else []
        if feed.get("reply"):
            rows += [("reply", line) for line in _wrap(feed["reply"], font, width, 3)]
        if feed.get("send"):
            rows.append(("target", ""))
            # all of it while it waits for the yes (muted, nothing is read out: this is what gets approved)
            lines = 10 if feed["send"].get("status") == "confirm" else 4
            rows += [("message", line) for line in _wrap(feed["send"]["message"], font, width - 10, lines)]
        return rows

    def _paint_feed(self, p: QPainter, x: float, right: float, y: float, font: QFont, bold: QFont, text: QColor,
                    dim: QColor) -> None:
        """The voice agent's last exchange: what Pepa said, its answer, and which session it sends what to."""
        feed, metrics, bold_metrics = self._agent_feed, QFontMetricsF(font), QFontMetricsF(bold)
        top = y
        head = QRectF(x, y, right - x, self.ROW_H)
        p.setFont(bold)
        p.setPen(QColor(theme.ACCENT))
        p.drawText(head, Qt.AlignLeft | Qt.AlignVCenter, "Agent Orbit")
        p.setFont(font)
        p.setPen(QColor(LISTEN) if self._agent_state == "listening" else
                 QColor("#F5A524") if self._agent_state == "confirm" else dim)
        p.drawText(head, Qt.AlignRight | Qt.AlignVCenter, self.AGENT_STATUS.get(self._agent_state, ""))
        y += self.ROW_H
        for style, line in self._feed_rows():
            row = QRectF(x, y, right - x, self.FEED_LINE)
            if style == "you":
                p.setPen(dim)
                p.drawText(row, Qt.AlignLeft | Qt.AlignVCenter,
                           metrics.elidedText(f"Ty: {line}", Qt.ElideRight, row.width()))
            elif style == "reply":
                p.setPen(text)
                p.drawText(row, Qt.AlignLeft | Qt.AlignVCenter, line)
            elif style == "target":  # → session topic, its folder, and how the message is doing
                send = feed["send"]
                label, color = self.SEND_STATUS.get(send.get("status"), ("", None))
                label_w = metrics.horizontalAdvance(label) + 10 if label else 0
                name = f"→ {send['name']}"
                name_w = min(bold_metrics.horizontalAdvance(name), row.width() - label_w - 70)
                p.setFont(bold)
                p.setPen(text)
                p.drawText(QRectF(row.left(), row.top(), name_w, row.height()), Qt.AlignLeft | Qt.AlignVCenter,
                           bold_metrics.elidedText(name, Qt.ElideRight, name_w))
                p.setFont(font)
                if send.get("folder"):
                    folder = QRectF(row.left() + name_w + 8, row.top(), row.width() - name_w - 8 - label_w,
                                    row.height())
                    p.setPen(dim)
                    p.drawText(folder, Qt.AlignLeft | Qt.AlignVCenter,
                               metrics.elidedText(send["folder"], Qt.ElideRight, folder.width()))
                p.setPen(QColor(color) if color else dim)
                p.drawText(row, Qt.AlignRight | Qt.AlignVCenter, label)
            else:  # the message itself, as a quote with an accent bar
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(theme.ACCENT))
                p.drawRect(QRectF(row.left() + 1, row.top(), 2, row.height()))
                p.setPen(text)
                p.drawText(row.adjusted(10, 0, 0, 0), Qt.AlignLeft | Qt.AlignVCenter, line)
            y += self.FEED_LINE
        self._feed_rect = QRectF(x - 6, top, right - x + 12, y - top)

    def _feed_tooltip(self) -> str:
        feed = self._agent_feed or {}
        lines = [f"Ty: {feed['you']}"] if feed.get("you") else []
        if feed.get("reply"):
            lines.append(f"Agent: {feed['reply']}")
        if (send := feed.get("send")) and send.get("tool") == "page":
            lines.append(f"Stránka v Chromu: {send['name']}\n{send['message']}")
        elif send and send.get("tool") == "task":
            lines.append(f"{send['name']} (složka {send['folder']}) z tvých poznámek: nová relace se zadáním, "
                         "kontextem a poznámkami úkolu. Klikni na bublinu, nebo řekni agentovi „jo“.")
        elif send:
            lines.append(f"Pro relaci {send['name']} ({send['folder']}): {send['message']}")
            if send.get("session_id"):
                lines.append("Klikni a přepneš se do ní.")
        return "\n".join(lines)

    def _session_at(self, pos: QPointF) -> Session | None:
        return next((s for rect, s in self._session_rows if rect.contains(pos)), None)

    def _usage_tooltip(self) -> str:
        if self._claude is False:
            return ("Limity předplatného Claude (5 hodin, týden) a přehled relací Claude Code uvidíš tady, až připojíš "
                    "Claude Code.\nKlikni a připojíš ho. Skrýt to jde v nastavení: Využití Clauda nad tlačítkem.")
        lines = []
        if self._usage and self._usage.source == "statusline":
            if self._usage.updated_at:
                local = self._usage.updated_at.astimezone()
                lines.append(f"Využití Clauda podle Claude Code (poslední zpráva v {local.hour}:{local.minute:02d}, "
                             "práce v prohlížeči nebo v mobilu se ukáže až s další zprávou)")
            elif self._usage.action == "statusline":
                lines.append("Limity Orbit čte ze stavového řádku Claude Code (lišta pod místem, kam píšeš). Klikni "
                             "na Zapnout a Orbit si ho do Claude Code přidá. Tvůj vlastní stavový řádek zůstane vidět.")
            elif self._usage.note:
                lines.append(self._usage.note)
        elif self._usage and self._usage.source == "combined":
            local = self._usage.fetched_at.astimezone()
            lines.append(f"Využití Clauda (aktualizováno v {local.hour}:{local.minute:02d}; 5 h a týden hlásí "
                         "relace Claude Code s každou odpovědí)")
        elif self._usage:
            local = self._usage.fetched_at.astimezone()
            lines.append(f"Využití Clauda (aktualizováno v {local.hour}:{local.minute:02d})")
        if self._usage:
            for lim in self._usage.limits:
                reset = reset_text(lim.resets_at)
                old = lim.at and (self._usage.fetched_at - lim.at).total_seconds() > self.STALE_AFTER_S
                when = f" (údaj z {lim.at.astimezone().hour}:{lim.at.astimezone().minute:02d})" if old else ""
                lines.append(f"{lim.title}: {lim.percent:.0f} %{when}" + (f" – {reset}" if reset else ""))
        if self._forecast:
            session = self._usage.get("session") if self._usage else None
            lines.append(forecast_text(self._forecast, session.resets_at if session else None))
        if self._usage_error:
            lines.append(("⚠ " if lines else "") + self._usage_error)
        return "\n".join(lines) or "Načítám využití Clauda…"

    def event(self, event):
        if event.type() == QEvent.ToolTip:
            pos = self._at(event.position() if hasattr(event, "position") else QPointF(event.pos()))
            session, dot = self._session_at(pos), self._dot_at(pos)
            if self._collapsed:
                tip = ("Orbit je zbalený. Klikni a rozbalí se celý panel.\nDiktování jede dál, ikonka při něm "
                       "zčervená. Tažením ji přesuneš, pravým klikem otevřeš menu.")
            elif self._on_fold(pos):
                tip = "Zbalit Orbit do malé ikonky na tomhle místě. Klikem na ikonku se zase rozbalí."
            elif session:
                tip = session.tooltip()
            elif self._on_version(pos):
                tip = (self._version or {}).get("tip", "")
            elif self._feed_rect.contains(pos):
                tip = self._feed_tooltip()
            elif self._has_panel and self._panel.contains(pos):
                tip = self._usage_tooltip()
            elif self._on_agent(pos):
                tip = self._agent_tooltip()
            elif self._on_history(pos):
                tip = ("Historie relací: minulé relace Claude Code, nejnovější nahoře (jako claude --resume).\n"
                       "Klikni sem, najdi relaci podle názvu nebo zadání a pokračuj v ní.")
            elif self._on_new(pos):
                tip = ("Nová relace Claude Code: klikni a vyber oblíbenou složku, relace se v ní otevře v novém "
                       "okně terminálu.\nTamtéž založíš nové repo a vybereš, které složky tu mají být.")
            elif self._on_phone(pos):
                tip = ("Autopilot: relace pracuje sama po kolech a po každém ti zavolá na telefon, co udělala a co "
                       "navrhuje.\nTvoje odpověď v hovoru je její další zadání. Klikni a vyber relaci.")
                if self._autopilots:
                    tip += f"\nNa autopilotu: {self._autopilots}."
            elif self._on_dictations(pos):
                tip = ("Historie diktátů: všechno, co se nadiktovalo, nejnovější nahoře.\nKlikni sem a diktát "
                       "zkopíruješ jedním klikem, vložíš znovu nebo opravíš.")
            elif self._on_notes(pos):
                tip = ("Poznámky: tvoje úkoly s kontextem a poznámkami.\nAktivní kontroluju každou půlhodinu a pro "
                       "první na řadě se zeptám, jestli otevřít novou relaci.")
            elif dot:
                tip = f"Barva: {theme.THEMES[dot][0]}"
            else:
                tip = self._speaker_tooltip() if self._on_speaker(pos) else self._button_tip
            QToolTip.showText(event.globalPos(), tip, self)
            return True
        return super().event(event)

    # -- mouse ------------------------------------------------------------------------------

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            self._press_pos = self.button_pos()
            self._dragging = False
            d = event.position() - self._button_center()
            self._press_on_speaker = self._on_speaker(event.position())
            # folded, the icon only unfolds (or moves): a press on it isn't push-to-talk
            self._press_on_button = not self._collapsed and not self._press_on_speaker and \
                math.hypot(d.x(), d.y()) <= self._side / 2
            if self._press_on_button:
                self.pressed.emit()
            elif self._press_on_speaker:
                self._speaker_hover = self._speaker_down = True
                self._press_reading = self._reading
                self.update(self._speaker_area())
        elif event.button() == Qt.RightButton:
            if self._on_speaker(event.position()):  # the sound options
                self.speaker_menu_requested.emit(event.globalPosition().toPoint())
            elif session := self._session_at(self._at(event.position())):  # its folder's colour (and Orbit's menu)
                self.folder_menu_requested.emit(session.cwd or session.folder, session.id,
                                                event.globalPosition().toPoint())
            else:
                self.menu_requested.emit(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event):
        if self._press_global is None:  # just moving over it (mouse tracking): the speaker lights up under it
            pos = self._at(event.position())
            self._set_hot(self._zone_at(pos))
            self._set_speaker_hover(self._on_speaker(pos))
            self._set_version_hover(self._on_version_button(pos))  # so does the version's button
            self._set_collapse_hover(self._on_fold(pos))  # and the fold chip
            return
        delta = event.globalPosition().toPoint() - self._press_global
        if not self._dragging and delta.manhattanLength() > 6:
            self._dragging = True  # it's a drag, not push-to-talk
            if self._press_on_button:
                self.cancelled.emit()
            self._set_hot("")
            self._set_speaker_hover(False)
        if self._dragging:
            self.move(self._press_pos + delta - self._btn_off)  # (by the circles: rows may come or go meanwhile)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self._press_global is None:
            return
        self._press_global = None
        pos = self._at(event.position())
        if self._speaker_down:
            self._speaker_down = False
            self.update(self._speaker_area())
        if self._dragging:
            self._auto_align()
            if self._slack:  # dropped near the screen's edge: the spare room ends there (_room)
                self._relayout()
            self.moved.emit(self.button_pos())
        elif self._collapsed:
            self._fold(False)
        elif self._on_fold(pos):
            self._fold(True)
        elif self._press_on_button:
            self.released.emit()
        elif self._press_on_speaker:
            # What it showed when pressed: waves = stop reading (not mute: then nothing would beep or read until it's
            # turned back on), otherwise mute or unmute. The tooltip then says what the next click does.
            (self.stop_reading if self._press_reading else self.mute_toggled).emit()
            if self._speaker_hover:
                QToolTip.showText(QCursor.pos(), self._speaker_tooltip(), self)
        elif self._on_version_button(pos):
            self.claude_update_clicked.emit()
        elif self._on_agent(pos):
            self.agent_clicked.emit()
        elif self._on_history(pos):
            self.sessions_history_clicked.emit()
        elif self._on_new(pos):
            c, r = self._new_center(), self.AGENT_D / 2
            # the menu opens away from the panel: up from a strip above it, down from one below it
            anchor = QPointF(c.x() - r, c.y() + (r + 4 if self._below else -r - 4))
            self.new_session_clicked.emit(self.mapToGlobal(anchor).toPoint(), not self._below)
        elif self._on_phone(pos):
            self.autopilot_clicked.emit()
        elif self._on_notes(pos):
            self.notes_clicked.emit()
        elif self._on_dictations(pos):
            self.dictation_history_clicked.emit()
        elif dot := self._dot_at(pos):
            self.theme_chosen.emit(dot)
        elif self._cta_rect.contains(pos):
            (self.statusline_clicked if self._cta_kind == "statusline" else self.connect_clicked).emit()
        elif self._feed_rect.contains(pos) and ((self._agent_feed or {}).get("send") or {}).get("session_id"):
            self.session_clicked.emit(self._agent_feed["send"]["session_id"])
        elif session := self._session_at(pos):
            self.session_clicked.emit(session.id)


class Handover:
    """What a new bubble opens out of (the words next to the circles, or the bubble before it): its card and its
    picture without the card, both on the screen, and how to take the old window away once the new one shows."""

    def __init__(self, card: QRectF, picture: QImage, at: QPoint, done, tail: bool = False):
        self.card, self.picture, self.at, self.done, self.tail = card, picture, at, done, tail


def _picture(widget: QWidget, paint, size: QSize | None = None) -> QImage:
    """What paint(painter) paints into a window of this size (None: the widget's own)."""
    ratio, size = widget.devicePixelRatioF(), size or widget.size()
    image = QImage(round(size.width() * ratio), round(size.height() * ratio), QImage.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(Qt.transparent)
    _paint_on(image, paint)
    return image


def _paint_on(image: QImage, paint, region: QRegion | None = None) -> None:
    """paint(painter) into the image (region: only that, cleared first). The painter ends whatever happens: an image
    that goes with its painter still active takes the whole of Orbit with it."""
    p = QPainter(image)
    try:
        p.setRenderHint(QPainter.Antialiasing)
        if region is not None:
            p.setClipRegion(region)
            p.setCompositionMode(QPainter.CompositionMode_Source)
            p.fillRect(region.boundingRect(), Qt.transparent)
            p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        paint(p)
    finally:
        p.end()


def _between(a: QRectF, b: QRectF, t: float) -> QRectF:
    return QRectF(a.x() + (b.x() - a.x()) * t, a.y() + (b.y() - a.y()) * t,
                  a.width() + (b.width() - a.width()) * t, a.height() + (b.height() - a.height()) * t)


class Bubble(QWidget):
    """Orbit's notification: a card in the panel's style whose tail points at the mic button.
    Never takes focus. Click = clicked + close, right click = close, hovering keeps it open."""

    clicked = Signal()
    closed = Signal()

    W = 330
    PAD = 12
    ICON = 30
    TAIL = 8
    SHADOW = 12
    GAP = 6  # between the tail tip and the circle
    KINDS = {  # kind: (color, Segoe Fluent Icons glyph, how long it stays)
        "done": ("#3DD68C", chr(0xE73E), 7000),  # CheckMark
        "waiting": ("#F5A524", chr(0xE897), 12000),  # Help
        "error": ("#E5484D", chr(0xE171), 10000),  # Important
        "info": ("#5B9DFF", chr(0xE946), 7000),  # Info
    }

    def __init__(self, kind: str, title: str, text: str, note: str = ""):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setCursor(Qt.PointingHandCursor)
        self._color, self._glyph, self._duration = self.KINDS[kind]
        self._title, self._note = title, note
        self._title_font = QFont("Segoe UI Variable Text")
        self._title_font.setPixelSize(13)
        self._title_font.setWeight(QFont.DemiBold)
        self._text_font = QFont("Segoe UI Variable Text")
        self._text_font.setPixelSize(12)
        self._lines = _wrap(text, self._text_font, self.W - 2 * self.PAD - self.ICON - 12, 4)
        line_h = QFontMetricsF(self._text_font).lineSpacing()
        self._card_h = int(self.PAD * 2 + max(self.ICON, 18 + (3 + len(self._lines) * line_h if self._lines else 0)))
        self._tail = None  # which side of the card the tail sticks out of: "left", "right" or None
        self._tail_y = 0.0
        self._closing = False
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self.dismiss)
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._slide = QPropertyAnimation(self, b"pos", self)
        self._from: Handover | None = None  # what it opens out of, and how far it is
        self._open = motion.Spring(1.0, 0.36)
        self._ticker = motion.Ticker(self._tick, self._opened)

    def handover(self) -> Handover | None:
        """For the bubble that replaces it: it opens out of this one's card."""
        if not self.isVisible() or self._closing or not foldfx.animations_on():
            return None
        return Handover(self._card_now().translated(QPointF(self.pos())), _picture(self, self._paint_content),
                        self.pos(), lambda: self.dismiss(at_once=True), bool(self._tail))

    def _card_now(self) -> QRectF:
        """The card on its way out of what it opens out of."""
        if self._from is None or not self._open.moving:
            return self._card()
        return _between(self._from.card.translated(-QPointF(self.pos())), self._card(), self._open.value)

    def _tick(self, dt: float) -> None:
        if not self._open.step(dt):
            self._opened()
        self.update()

    def _opened(self) -> None:
        self._ticker.stop()
        self._open.to(1.0, move=False)
        self._from = None
        self.update()

    def closeEvent(self, event):
        self._opened()
        super().closeEvent(event)

    def _card(self) -> QRectF:
        x = self.SHADOW + (self.TAIL if self._tail == "left" else 0)
        return QRectF(x, self.SHADOW, self.W, self._card_h)

    def show_near(self, circle: QRect | None, panel: str | None = None, out_of: Handover | None = None) -> None:
        """circle: the mic button on screen (None = the button is hidden: bottom right corner, no tail);
        panel: 'above' / 'below' / None – where the limits panel is, so the bubble stays clear of it;
        out_of: the words or the bubble it opens out of (it doesn't slide in then)."""
        screen = (QGuiApplication.screenAt(circle.center()) if circle else None) or QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        s = self.SHADOW
        if circle is None:
            self.setFixedSize(self.W + 2 * s, self._card_h + 2 * s)
            target = QPoint(geo.right() - self.W - s - 12, geo.bottom() - self._card_h - s - 12)
            start = target + QPoint(0, 10)
        else:
            self._tail = "right" if circle.center().x() > geo.center().x() else "left"
            self.setFixedSize(self.W + self.TAIL + 2 * s, self._card_h + 2 * s)
            top = (circle.top() if panel == "above" else circle.bottom() - self._card_h if panel == "below"
                   else circle.center().y() - self._card_h // 2)
            top = max(geo.top() + 8, min(top, geo.bottom() - 8 - self._card_h))
            if self._tail == "right":
                x, dx = circle.left() - self.GAP - self.TAIL - self.W - s, 10
            else:
                x, dx = circle.left() + circle.width() + self.GAP - s, -10
            target = QPoint(x, top - s)
            start = target + QPoint(dx, 0)  # slides out of the button
            self._tail_y = min(max(circle.center().y() - top, 16), self._card_h - 16) + s
        if out_of is not None:
            self.move(target)
            self._from = out_of
            self._open.to(0.0, move=False)
            self._open.to(1.0)
            self.show()
            self.repaint()  # on the screen with what's there now, then the old one goes: never neither
            out_of.done()
            self._ticker.start()
            self._timer.start(self._duration)
            return
        self.move(start)
        self.setWindowOpacity(0.0)
        self.show()
        self._fade.setDuration(180)
        self._fade.setEasingCurve(QEasingCurve.OutCubic)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.start()
        self._slide.setDuration(260)
        self._slide.setEasingCurve(QEasingCurve.OutCubic)
        self._slide.setStartValue(start)
        self._slide.setEndValue(target)
        self._slide.start()
        self._timer.start(self._duration)

    def dismiss(self, at_once: bool = False) -> None:
        """at_once: another bubble already shows where it was."""
        if self._closing:
            return
        self._closing = True
        self._timer.stop()
        self._fade.stop()
        if at_once:
            self.closed.emit()
            self.close()
            return
        self._fade.setEasingCurve(QEasingCurve.InOutSine)
        self._fade.setDuration(260)
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self.close)
        self._fade.start()
        self.closed.emit()

    def showEvent(self, event):
        super().showEvent(event)
        _no_activate(self)

    def enterEvent(self, event):
        self._timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if not self._closing:
            self._timer.start(2500)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        self.dismiss()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        card, k = self._card_now(), min(1.0, self._open.value) if self._from else 1.0
        radius = 12 if k >= 1 or self._from.tail else 12 + 2 * (1 - k)  # (the words' pill has 14)
        self._paint_card(p, card, radius, k)
        if k >= 1:
            self._paint_content(p)
            return
        clip = QPainterPath()
        clip.addRoundedRect(card.adjusted(1, 1, -1, -1), radius, radius)
        p.setClipPath(clip)
        p.setOpacity(1 - motion.smooth(0, 0.45, k))  # what was there goes, then what it says comes
        p.drawImage(self._from.at - self.pos(), self._from.picture)
        p.setOpacity(motion.smooth(0.4, 1.0, k))
        self._paint_content(p)

    def _paint_card(self, p: QPainter, card: QRectF, radius: float, k: float) -> None:
        p.setPen(Qt.NoPen)
        for i in range(1, 7):  # soft shadow
            p.setBrush(QColor(0, 0, 0, 9))
            p.drawRoundedRect(card.adjusted(-i * 1.6, -i * 1.2 + 2, i * 1.6, i * 1.6 + 2), radius + i, radius + i)

        shape = QPainterPath()
        shape.addRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
        grown = 1.0 if k >= 1 or (self._from and self._from.tail) else motion.smooth(0.35, 1, k)  # the tail comes last
        if self._tail and grown > 0.05:
            edge = card.right() - 1 if self._tail == "right" else card.left() + 1
            tip = card.right() + self.TAIL * grown if self._tail == "right" else card.left() - self.TAIL * grown
            tail = QPainterPath()
            tail.addPolygon(QPolygonF([QPointF(edge, self._tail_y - 7 * grown), QPointF(tip, self._tail_y),
                                       QPointF(edge, self._tail_y + 7 * grown)]))
            shape = shape.united(tail)
        bg = theme.tint("#181B22")
        bg.setAlpha(245)
        p.setPen(QPen(QColor(255, 255, 255, 28), 1))
        p.setBrush(bg)
        p.drawPath(shape)

    def _paint_content(self, p: QPainter) -> None:
        card, color = self._card(), QColor(self._color)
        icon = QRectF(card.left() + self.PAD, card.top() + self.PAD, self.ICON, self.ICON)
        halo = QColor(color)
        halo.setAlpha(38)
        p.setPen(Qt.NoPen)
        p.setBrush(halo)
        p.drawEllipse(icon)
        glyph_font = QFont(theme.icon_font())
        glyph_font.setPixelSize(15)
        p.setFont(glyph_font)
        p.setPen(color)
        p.drawText(icon, Qt.AlignCenter, self._glyph)

        x = icon.right() + 12
        right = card.right() - self.PAD
        title = QRectF(x, card.top() + self.PAD - 1, right - x, 18)
        note_w = 0.0
        if self._note:
            note_font = QFont(self._text_font)
            note_font.setPixelSize(11)
            note_w = QFontMetricsF(note_font).horizontalAdvance(self._note) + 10
            p.setFont(note_font)
            p.drawText(title, Qt.AlignRight | Qt.AlignVCenter, self._note)  # pen is still the kind's color
        p.setFont(self._title_font)
        p.setPen(QColor("#E6E8EC"))
        p.drawText(title.adjusted(0, 0, -note_w, 0), Qt.AlignLeft | Qt.AlignVCenter,
                   QFontMetricsF(self._title_font).elidedText(self._title, Qt.ElideRight, title.width() - note_w))

        p.setFont(self._text_font)
        p.setPen(QColor("#AEB5C2"))
        line_h = QFontMetricsF(self._text_font).lineSpacing()
        y = title.bottom() + 3
        for line in self._lines:
            p.drawText(QRectF(x, y, right - x, line_h), Qt.AlignLeft | Qt.AlignVCenter, line)
            y += line_h


class StatusChip(QWidget):
    """What Orbit is busy with once the key is let go, in words next to the circles: "Přepisuji…", "Claude kontroluje
    přepis…" (Pepa 24 Oct: the orange mic is fine, but "někomu to nemusí docvaknout"). A pill in the panel's style
    with a moon going round its orbit (the agent's "thinking"), on the side facing the screen's middle: where a
    bubble comes, and a bubble covers it. Never takes focus or the mouse; FloatingButton places it (set_status).

    One piece from the key's release to the text in the window: it opens out of the button (the orbit first, then its
    words), its words fade into each other while its width follows, and when the text is in (tick_off) the orbit
    closes into a check mark and goes back into the button; a bubble opens out of it instead (handover). The window
    is always as wide as a bubble's card and only the pill in it moves. Nothing waits for it: it says what's going on
    a moment longer than needed at most (HOLD_S), never the other way round.

    How much of it there is goes by how long it takes (most texts are in 0.8-1.8 s after the key is let go, a quarter
    in about 0.6 s): under 0.7 s none, up to a second just the orbit turning into the check mark, and words only
    when there's time to read them. Words that open and close again at once would flicker."""

    H = 28
    SHADOW = 6
    GAP = Bubble.GAP + Bubble.TAIL  # from the circles: under a bubble's card, not its tail
    DELAY_MS = 450  # a quick transcription shows nothing (counted from the closed microphone: 250 ms after the key)
    ORBIT_S = 0.3  # just the orbit before the words open next to it
    HOLD_S = 0.4  # words that came stay at least this long before other words
    TICK_S = 0.62  # the check mark, from the moment the text is in
    MOON = "#F5A524"  # the busy mic's orange
    DONE = "#3DD68C"

    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self._text = ""  # what it should say
        self._said, self._before = "", ""  # what it says, and the words fading out
        self._before_look = (1.0, 0.0)  # how visible those were and how high, when they started to
        self._said_s = 0.0  # how long already
        self._circle: QRect | None = None
        self._left = True  # it's left of the circles
        self._phase = 0.0
        self._font = QFont("Segoe UI Variable Text")
        self._font.setPixelSize(12)
        self._there = motion.Spring(0.0, 0.2, 0.01)  # on the screen (its opacity, a small step out of the button)
        self._width = motion.Spring(self.H, 0.26, 0.3)
        self._words = motion.Spring(1.0, 0.32)  # from the words before to these
        self._check = motion.Spring(0.0, 0.3)  # the orbit closing into a check mark
        self._ticked_s = -1.0  # since the text is in (-1 = it isn't)
        self._timer = motion.Ticker(self._tick, lambda: self._gone(back=False))
        self._delay = QTimer(self, singleShot=True, interval=self.DELAY_MS)
        self._delay.timeout.connect(self._appear)

    @property
    def text(self) -> str:
        return self._text

    def say(self, text: str, circle: QRect | None = None) -> None:
        """text next to circle (the circles on the screen: FloatingButton.bubble_anchor); "" or no circle hides it.
        The same text again only moves it (the button was dragged)."""
        text = text if circle is not None else ""
        if not text:
            self._text = ""
            self._delay.stop()
            if self._ticked_s < 0:
                self._go()
            return
        self._text, self._circle = text, circle
        if not self.isVisible():
            if not self._delay.isActive():
                self._delay.start()
            return
        self._place()
        moves = foldfx.animations_on()
        if self._there.target == 0.0 or self._ticked_s >= 0:  # going (or a check mark): back at once
            self._ticked_s = -1.0
            self._check.to(0.0, moves)
            self._there.to(1.0, moves)
            self._show_words(text)
        elif not moves:
            self._show_words(text)
        self._timer.start()

    def leave(self) -> None:
        """Away now, a check mark too (the next recording starts, the button is hidden)."""
        self._text = ""
        self._delay.stop()
        self._go()

    def tick_off(self) -> None:
        """The text is in the window."""
        self._delay.stop()
        if self._there.value < 0.3 or not foldfx.animations_on():  # (not there, or only just coming)
            self._go()
            return
        self._ticked_s = 0.0
        self._there.to(1.0)
        self._check.to(1.0)
        self._width.to(self.H)
        self._change_words("")
        self._timer.start()

    def handover(self) -> Handover | None:
        """For a bubble that opens out of it (then it's gone); None when it isn't on the screen."""
        if not self.isVisible() or self._there.value < 0.3 or not foldfx.animations_on():
            return None
        return Handover(self._pill().translated(QPointF(self.pos())), _picture(self, self._paint_content), self.pos(),
                        self._gone)

    def _go(self) -> None:
        """Fades out (into the button)."""
        if not foldfx.animations_on():
            self._gone()
        elif self.isVisible():
            self._there.to(0.0)
            self._timer.start()

    def _gone(self, back: bool = True) -> None:
        self._timer.stop()
        self._delay.stop()
        self._there.to(0.0, move=False)
        self._check.to(0.0, move=False)
        self._ticked_s, self._said, self._before = -1.0, "", ""
        self.hide()
        if back and self._text:  # a bubble opened out of it while it's busy: back under it, for when that goes
            self._delay.start()

    def _wanted_width(self, text: str) -> float:
        """The pill's with these words: never wider than a bubble's card, which covers it."""
        return min(Bubble.W, round(10 + 14 + 8 + QFontMetricsF(self._font).horizontalAdvance(text) + 13))

    def _show_words(self, text: str, move: bool = True) -> None:
        move = move and foldfx.animations_on()
        if text != self._said:
            self._change_words(text, move)
        self._width.to(self._wanted_width(text), move)

    def _change_words(self, text: str, move: bool = True) -> None:
        self._before_look = self._words_look()  # (words that were only just coming don't light up to go)
        self._before, self._said, self._said_s = self._said, text, 0.0
        self._words.to(0.0, move=False)
        self._words.to(1.0, move)

    def _words_look(self) -> tuple[float, float]:
        """The words it says as they're painted now: (how visible 0-1, how much below their place)."""
        return motion.smooth(0.42, 1, self._words.value), 4 * (1 - self._words.value)

    def _place(self) -> None:
        """The window: as wide as the widest pill, on the circles' side that faces the screen's middle."""
        circle, s, w = self._circle, self.SHADOW, Bubble.W
        screen = QGuiApplication.screenAt(circle.center()) or QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        self._left = circle.center().x() > geo.center().x()
        x = circle.left() - self.GAP - w if self._left else circle.right() + 1 + self.GAP
        self.setFixedSize(w + 2 * s, self.H + 2 * s)
        self.move(x - s, circle.center().y() - self.H // 2 - s)
        self.update()

    def _appear(self) -> None:
        if not self._text:
            return
        move = foldfx.animations_on()
        self._place()
        self._ticked_s = -1.0
        self._check.to(0.0, move=False)
        self._before, self._said, self._said_s = "", "", 0.0
        self._width.to(self.H, move=False)  # just the orbit, next to the circles (_tick brings the words)
        if not move:
            self._show_words(self._text)
        self._there.to(0.0, move=False)
        self._there.to(1.0, move)
        self.setWindowOpacity(self._there.value)
        self.show()
        _no_activate(self)
        # a bubble that's up stays on top of it (its card is where this goes)
        for w in QApplication.topLevelWidgets():
            if isinstance(w, Bubble) and w.isVisible():
                _put_on_top(w)
        self._timer.start()

    def _tick(self, dt: float) -> None:
        self._phase = (self._phase + 3.6 * min(dt, motion.MAX_DT)) % (2 * math.pi)
        self._said_s += dt
        if self._ticked_s >= 0:
            self._ticked_s += dt
            if self._ticked_s >= self.TICK_S:
                self._there.to(0.0)
        elif self._text and self._text != self._said and \
                self._said_s >= (self.HOLD_S if self._said else self.ORBIT_S):
            self._show_words(self._text)  # (the newest: words that would have stayed shorter than HOLD_S are skipped)
        for value in (self._there, self._width, self._words, self._check):
            value.step(dt)
        self.setWindowOpacity(min(1.0, self._there.value))
        if self._there.value == 0.0 and self._there.target == 0.0:
            self._gone()
            return
        self.update()

    def _pill(self) -> QRectF:
        """The pill in the window: its end at the circles stays, it opens away from them (and comes a little out of
        them)."""
        s, w = self.SHADOW, self._width.value
        out = 5 * (1 - min(1.0, self._there.value))
        x = self.width() - s - w + out if self._left else s - out
        return QRectF(x, s, w, self.H)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pill, half = self._pill(), self.H / 2
        p.setPen(Qt.NoPen)
        for i in range(1, 4):  # a soft shadow, like the bubble's: readable on a light window too
            p.setBrush(QColor(0, 0, 0, 14))
            p.drawRoundedRect(pill.adjusted(-i, -i + 1, i, i + 1), half + i, half + i)
        bg = theme.tint("#181B22")
        bg.setAlpha(245)
        p.setPen(QPen(QColor(255, 255, 255, 28), 1))
        p.setBrush(bg)
        p.drawRoundedRect(pill.adjusted(0.5, 0.5, -0.5, -0.5), half, half)
        self._paint_content(p)

    def _paint_content(self, p: QPainter) -> None:
        pill, k = self._pill(), min(1.0, self._check.value)
        full = max(0.0, min(1.0, (pill.width() - self.H) / 24))  # (alone, the orbit sits in the middle)
        c = QPointF(pill.left() + 14 + 3 * full, pill.center().y())
        p.setPen(QPen(motion.mix(QColor(255, 255, 255, 55), QColor(self.DONE), k), 1.4))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(c, 6 + 1.5 * k, 6 + 1.5 * k)
        if k < 0.99:
            moon = QColor(self.MOON)
            moon.setAlphaF(1 - motion.smooth(0, 0.6, k))
            p.setPen(Qt.NoPen)
            p.setBrush(moon)
            p.drawEllipse(QPointF(c.x() + 6 * math.cos(self._phase), c.y() + 6 * math.sin(self._phase)), 2.6, 2.6)
        if k > 0.15:  # the check mark draws itself
            path, drawn = QPainterPath(QPointF(c.x() - 3.2, c.y() + 0.2)), motion.smooth(0.15, 1, k) * 9.6
            first, second = min(3.3, drawn), max(0.0, drawn - 3.3)
            path.lineTo(c.x() - 3.2 + 2.3 * first / 3.3, c.y() + 0.2 + 2.4 * first / 3.3)
            if second:
                path.lineTo(c.x() - 0.9 + 4.3 * second / 6.3, c.y() + 2.6 - 4.7 * second / 6.3)
            p.setPen(QPen(QColor(self.DONE), 1.7, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(path)
        left = c.x() + 7 + 8
        room = pill.right() - 6 - left
        if room <= 0:
            return
        p.save()
        p.setClipRect(QRectF(left - 2, pill.top(), room + 2, self.H))
        p.setFont(self._font)
        t, (seen, low) = self._words.value, self._before_look
        for text, alpha, lift in ((self._before, seen * (1 - motion.smooth(0, 0.45, t)), low - (low + 4) * t),
                                  (self._said, *self._words_look())):
            if text and alpha > 0.01:
                ink = QColor("#E6E8EC")
                ink.setAlphaF(alpha)
                p.setPen(ink)
                width = self._wanted_width(text) - (10 + 14 + 8 + 13)
                p.drawText(QRectF(left, pill.top() + round(lift), width + 1, self.H), Qt.AlignLeft | Qt.AlignVCenter,
                           QFontMetricsF(self._font).elidedText(text, Qt.ElideRight, width + 1))
        p.restore()


def _put_on_top(widget: QWidget) -> None:
    """On top of the other topmost windows again, without activating it (Qt's raise_ could)."""
    # HWND_TOPMOST; SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER
    ctypes.windll.user32.SetWindowPos(ctypes.c_void_p(int(widget.winId())), ctypes.c_void_p(-1), 0, 0, 0, 0,
                                      0x0001 | 0x0002 | 0x0010 | 0x0200)


_NON_DEDICATED_VK = set(range(0x08, 0x0E)) | set(range(0x20, 0x5B)) | set(range(0x60, 0x70)) | set(range(0xBA, 0xE3))


def _repolish(widget: QWidget, **props) -> None:
    for name, value in props.items():
        widget.setProperty(name, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def _label(text: str, role: str | None = None, wrap: bool = False) -> QLabel:
    label = QLabel(text)
    if role:
        label.setProperty("role", role)
    label.setWordWrap(wrap)
    return label


FADE_CHOICES = [(3, "za 3 s (výchozí)"), (5, "za 5 s"), (10, "za 10 s"), (30, "za 30 s"), (60, "za minutu"),
                (0, "nikdy")]  # the settings' "Zprůhlednit tlačítko": seconds idle (config fade_after_s)


def _combo() -> QComboBox:
    """A combo box that doesn't make its column as wide as its longest item (long mic names, model labels)."""
    combo = QComboBox()
    combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(16)
    return combo


def _field(title: str, widget: QWidget, hint: str | None = None) -> QVBoxLayout:
    box = QVBoxLayout()
    box.setSpacing(5)
    box.addWidget(_label(title))
    box.addWidget(widget)
    if hint:
        box.addWidget(_label(hint, "dim", wrap=True))
    return box


def message_box(parent, title: str, text: str, warning: bool = False) -> None:
    box = QMessageBox(QMessageBox.Warning if warning else QMessageBox.Information, "Orbit", title, QMessageBox.Ok,
                      parent)
    box.setInformativeText(text)
    _repolish(box.button(QMessageBox.Ok), role="primary")
    style_titlebar(box)
    box.exec()


def _documents() -> str:
    return QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation) or str(Path.home())


def export_vocabulary(parent, vocabulary: str, replacements: list[list[str]]) -> str | None:
    """Asks where to save the vocabulary and the replacements and saves them there (for another PC). The file's path,
    or None when cancelled or when it failed (the user has been told)."""
    path, _ = QFileDialog.getSaveFileName(parent, "Exportovat slovník", str(Path(_documents()) / vocab.DEFAULT_NAME),
                                          "Slovník Orbitu (*.json)")
    if not path:
        return None
    try:
        vocab.export(path, vocabulary, replacements)
    except OSError as e:
        message_box(parent, "Slovník se nepodařilo uložit.", str(e.strerror or e), warning=True)
        return None
    return path


def import_vocabulary(parent, vocabulary: str, replacements: list[list[str]]) -> tuple[vocab.Merged, str] | None:
    """Asks for a file (an exported vocabulary or a plain list of words) and whether to merge it with the current
    vocabulary or replace it. The result and what to tell the user, or None (cancelled, or a bad file: told)."""
    path, _ = QFileDialog.getOpenFileName(parent, "Importovat slovník", _documents(),
                                          "Slovník Orbitu nebo seznam slov (*.json *.txt);;Všechny soubory (*)")
    if not path:
        return None
    try:
        words, fixes = vocab.read(path)
    except vocab.VocabError as e:
        message_box(parent, "Tenhle soubor nejde načíst.", str(e), warning=True)
        return None
    replace = False
    if vocab.parse_words(vocabulary) or replacements:
        found = " a ".join(part for part in (vocab.plural(len(words), "slovo", "slova", "slov") if words else "",
                                             vocab.plural(len(fixes), "opravu", "opravy", "oprav") if fixes else "")
                           if part)
        box = QMessageBox(QMessageBox.Question, "Orbit", f"Soubor obsahuje {found}.", QMessageBox.NoButton, parent)
        box.setInformativeText("Sloučit je přidá k tvému slovníku. Nahradit tvůj slovník a opravy smaže "
                               "a dá místo nich ty ze souboru.")
        merge = box.addButton("Sloučit", QMessageBox.AcceptRole)
        overwrite = box.addButton("Nahradit", QMessageBox.DestructiveRole)
        cancel = box.addButton("Zrušit", QMessageBox.RejectRole)
        _repolish(merge, role="primary")
        _repolish(overwrite, role="ghost")
        _repolish(cancel, role="ghost")
        box.setDefaultButton(merge)
        box.setEscapeButton(cancel)
        style_titlebar(box)
        box.exec()
        if box.clickedButton() not in (merge, overwrite):
            return None
        replace = box.clickedButton() is overwrite
    merged = vocab.merge(vocabulary, replacements, words, fixes, replace=replace)
    return merged, vocab.describe(merged, replaced=replace)


class _OptionRow(QWidget):
    """Title (and an optional explanation) on the left, a switch on the right; clicking the row flips it."""

    def __init__(self, title: str, sub: str | None, checked: bool):
        super().__init__()
        self.toggle = Toggle(checked)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 5, 0, 5)
        row.setSpacing(16)
        texts = QVBoxLayout()
        texts.setSpacing(1)
        texts.addWidget(_label(title))
        if sub:
            texts.addWidget(_label(sub, "dim", wrap=True))
        row.addLayout(texts, 1)
        row.addWidget(self.toggle, 0, Qt.AlignVCenter)
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.isEnabled():
            self.toggle.toggle()

    def isChecked(self) -> bool:
        return self.toggle.isChecked()

    def setChecked(self, on: bool) -> None:
        self.toggle.setChecked(on)


def scrolling(widget: QWidget) -> QScrollArea:
    """widget in a frameless, see-through scroll area (vertical only): a window taller than a laptop screen scrolls
    instead of pushing its buttons off the screen."""
    widget.setObjectName("scrollBody")
    area = QScrollArea()
    area.setObjectName("scroll")
    area.setWidget(widget)
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    area.viewport().setAutoFillBackground(False)
    return area


def fit_to_screen(window: QWidget, scroll: QScrollArea) -> None:
    """As big as its content wants (the scroll area's own size hint is capped), but no bigger than the screen."""
    screen = (window.screen() or QGuiApplication.primaryScreen()).availableGeometry()
    hint, area, body = window.sizeHint(), scroll.sizeHint(), scroll.widget().sizeHint()
    width = min(max(window.minimumWidth(), hint.width() - area.width() + body.width() + 14), screen.width() - 40)
    height = min(hint.height() - area.height() + body.height() + 4, screen.height() - 40)
    window.resize(width, height)
    frame = window.frameGeometry()
    frame.moveCenter(screen.center())
    window.move(frame.left(), max(screen.top() + 8, frame.top()))


class KeyAndMic(QWidget):
    """The key you hold to talk (click it to capture a new one) and what the microphone hears right now, with the
    choice of microphone. In the settings and in the first-run wizard; whoever shows it keeps the mic open only while
    it's on screen (Recorder.set_monitor). stacked: one column (the narrower wizard)."""

    capture_requested = Signal()
    mic_changed = Signal(object)

    def __init__(self, binding: dict, mic: str | None, mics: list[str], level_source, handsfree_mics: set,
                 title: str | None = None, stacked: bool = False):
        super().__init__()
        self._binding = dict(binding)
        hero = QVBoxLayout(self) if stacked else QHBoxLayout(self)
        hero.setContentsMargins(0, 0, 0, 0)
        hero.setSpacing(18 if stacked else 32)
        left = QVBoxLayout()
        left.setSpacing(8)
        if title:
            left.addWidget(_label(title, "hero"))
        self.keycap = QPushButton()
        self.keycap.setObjectName("keycap")
        self.keycap.setIconSize(QSize(22, 22))
        self.keycap.setCursor(Qt.PointingHandCursor)
        self.keycap.clicked.connect(self._start_capture)
        left.addWidget(self.keycap)
        self.key_hint = _label("", "dim", wrap=True)
        left.addWidget(self.key_hint)
        if not stacked:
            left.addStretch(1)
        hero.addLayout(left, 5)

        right = QVBoxLayout()
        right.setSpacing(8)
        wave = LevelWave(level_source)
        if stacked:
            wave.setFixedHeight(48)
        right.addWidget(wave)
        right.addWidget(_label("Řekni něco a sleduj, jestli tě mikrofon slyší.", "dim"))
        self.mic = _combo()
        self.mic.addItem("Výchozí mikrofon Windows", None)
        for name in mics:
            self.mic.addItem(name, name)
        if mic and mic not in mics:
            self.mic.addItem(f"{mic} (odpojeno)", mic)
        self.mic.setCurrentIndex(max(0, self.mic.findData(mic)))
        self.mic.currentIndexChanged.connect(lambda _: self.mic_changed.emit(self.mic.currentData()))
        right.addWidget(self.mic)
        bt_warning = _label("Mikrofon Bluetooth sluchátek: během diktování přepnou sluchátka do režimu hovoru "
                            "(hudba zhorší kvalitu) a nahrávají jen v telefonní kvalitě, takže přepis bude "
                            "méně přesný. Lepší je jiný mikrofon.", "warn", wrap=True)
        right.addWidget(bt_warning)
        show_warning = lambda: bt_warning.setVisible(self.mic.currentData() in handsfree_mics)
        self.mic.currentIndexChanged.connect(lambda _: show_warning())
        show_warning()
        right.addWidget(_label("Mikrofon je zapnutý jen při držení klávesy a v tomhle okně. "
                               "Mluv, až pípne nebo tlačítko zčervená.", "dim", wrap=True))
        if not stacked:
            right.addStretch(1)
        hero.addLayout(right, 6)
        self._show_binding()

    @property
    def binding(self) -> dict:
        return dict(self._binding)

    def mic_choice(self) -> str | None:
        return self.mic.currentData()

    def _start_capture(self):
        self.keycap.setText("Stiskni klávesu nebo tlačítko myši…")
        self.keycap.setIcon(glyph_icon(GLYPH_KEYBOARD, LISTEN, 22))
        self.keycap.setEnabled(False)
        _repolish(self.keycap, capturing=True)
        self.key_hint.setText("Esc zruší změnu.")
        _repolish(self.key_hint, role="dim")
        self.capture_requested.emit()

    def on_captured(self, binding, refused: str = ""):
        """binding: the new one (None = Esc); refused: why it can't be used (it's kept as it was)."""
        if binding and not refused:
            self._binding = binding
        self.keycap.setEnabled(True)
        _repolish(self.keycap, capturing=False)
        self._show_binding()
        if refused:
            self.key_hint.setText(refused)
            _repolish(self.key_hint, role="warn")

    def _show_binding(self):
        mouse = self._binding["kind"] == "mouse"
        self.keycap.setText(hotkey.binding_name(self._binding))
        self.keycap.setIcon(glyph_icon(GLYPH_MOUSE if mouse else GLYPH_KEYBOARD, TEXT, 22))
        if not mouse and self._binding["code"] in _NON_DEDICATED_VK:
            self.key_hint.setText("Tuhle klávesu pak nepůjde normálně používat. Lepší je Pravý Ctrl, F9–F12, "
                                  "Pause nebo boční tlačítko myši.")
            _repolish(self.key_hint, role="warn")
        else:
            self.key_hint.setText("Klikni a stiskni novou klávesu nebo tlačítko myši.")
            _repolish(self.key_hint, role="dim")


CLAUDE_PRIVACY = "Přihlásíš se na stránce Anthropicu v prohlížeči. Orbit tvoje heslo nikdy neuvidí."


class ClaudeBox(QWidget):
    """Is Claude Code here and logged in, and Anthropic's own install and login (onboarding.ClaudeConnection does the
    work; conn None = unknown)."""

    def __init__(self, conn):
        super().__init__()
        self._conn = conn
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(8)
        self._dot = QLabel("●")
        self._title = _label("")
        head.addWidget(self._dot, 0, Qt.AlignVCenter)
        head.addWidget(self._title, 1)
        box.addLayout(head)
        self._sub = _label("", "dim", wrap=True)
        box.addWidget(self._sub)
        self._version = _label("", "dim", wrap=True)  # "Claude Code 2.1.296 · nejnovější verze ✓"
        box.addWidget(self._version)
        self._version_note = _label("", "dim", wrap=True)  # auto-updates off, sessions on an old one, an update's end
        box.addWidget(self._version_note)
        self._message = _label("", "warn", wrap=True)
        box.addWidget(self._message)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self._install = QPushButton("Nainstalovat Claude Code")
        self._login = QPushButton("Přihlásit se")
        self._update_btn = QPushButton("Aktualizovat Claude Code")
        self._recheck = QPushButton("Zkontrolovat znovu")
        for button, role in ((self._install, "primary"), (self._login, "primary"), (self._update_btn, "primary"),
                             (self._recheck, "small")):
            button.setProperty("role", role)
            button.setCursor(Qt.PointingHandCursor)
            button.setAutoDefault(False)
            buttons.addWidget(button)
        buttons.addStretch(1)
        box.addLayout(buttons)
        self._privacy = _label(CLAUDE_PRIVACY, "dim", wrap=True)
        box.addWidget(self._privacy)
        if conn is not None:
            self._install.clicked.connect(conn.install)
            self._login.clicked.connect(conn.login)
            self._update_btn.clicked.connect(conn.update_claude)
            self._recheck.clicked.connect(self._check_again)
            conn.changed.connect(self._update)
            conn.busy_changed.connect(self._update)
            conn.release_changed.connect(self._update)
        self._update()

    def _check_again(self):
        self._conn.refresh()
        self._conn.check_release(max_age=0)

    def _update(self, *_):
        s = self._conn.status if self._conn else None
        busy = self._conn.busy if self._conn else ""
        color, title, sub, button = "#8B96AD", "", "", None
        if busy == "installing":
            title = "Instaluju Claude Code…"
            sub = "Sleduj okno PowerShellu. Až instalace doběhne, přihlásíš se."
        elif busy == "login":
            title = "Čekám na přihlášení…"
            sub = ("V prohlížeči se otevřela stránka Anthropicu. Přihlas se tam svým účtem Claude, okno přihlášení "
                   "se pak samo zavře.")
        elif s is None:
            title = "Zjišťuju, jestli tu je Claude Code…"
        elif s.error:
            color, title, sub, button = "#F5A524", "Stav Claude Code nejde zjistit", s.error, self._recheck
        elif not s.installed:
            color, title, button = "#F5A524", "Claude Code tu není", self._install
            sub = "Nainstaluje se oficiálním instalátorem od Anthropicu, bez práv správce. Uvidíš ho v okně PowerShellu."
        elif not s.logged_in:
            color, title, button = "#F5A524", "Claude Code není přihlášený", self._login
            sub = "Přihlas se svým předplatným Claude (Pro nebo Max)."
        else:
            color, title = "#3DD68C", "Claude je připojený"
            sub = s.describe()
        self._dot.setStyleSheet(f"color: {color}; font-size: 12px;")
        self._title.setText(title)
        self._sub.setText(sub)
        self._sub.setVisible(bool(sub))
        message = self._conn.message if self._conn else ""
        self._message.setText(message)
        self._message.setVisible(bool(message))
        offer_update = self._show_version(s if s is not None and s.installed and not s.error and not busy else None)
        for b in (self._install, self._login):
            b.setVisible(b is button)
        self._update_btn.setVisible(offer_update)
        self._recheck.setVisible(not busy and s is not None and not s.connected)
        self._privacy.setVisible(s is not None and not s.connected or bool(busy))

    def _show_version(self, s) -> bool:
        """The version line and its note (s None: hidden). True when the update button goes with it."""
        conn = self._conn
        self._version.setVisible(s is not None)
        if s is None:
            self._version_note.hide()
            return False
        r = conn.release
        installed = r.installed if r and r.installed else s.version
        name = f"Claude Code {installed}" if installed else "Claude Code"
        role, offer, notes = "dim", False, []
        if conn.updating:
            text = f"Aktualizuju Claude Code na {conn.updating}…" if conn.updating != "?" else \
                "Aktualizuju Claude Code…"
            notes.append("Běží to na pozadí, obvykle do minuty. Relace můžou mezitím běžet dál.")
        elif r is None:
            text = f"{name} · zjišťuju, jestli je novější…" if conn.checking_release else name
        elif r.behind:
            text, role, offer = f"{name} · je nová verze {r.latest}", "warn", True
            if not r.auto_updates:
                notes.append("Automatické aktualizace má Claude Code vypnuté, proto sama nepřišla.")
        elif r.latest:
            text, role = f"{name} · nejnovější verze ✓", "ok"
        else:
            text, offer = f"{name} · {r.error[0].lower()}{r.error[1:]}" if r.error else name, bool(installed)
        if r is not None and r.channel != "latest":
            text += f" (kanál {r.channel})"
        note, ok = conn.update_note
        if note and not conn.updating:
            notes.insert(0, note)
        if not conn.updating and (stale := claude_setup.stale_sessions_text(conn.old_sessions)):
            notes.append(stale)
        self._version.setText(text)
        _repolish(self._version, role=role)
        self._version_note.setText(" ".join(notes))
        self._version_note.setVisible(bool(notes))
        _repolish(self._version_note, role="dim" if ok or conn.updating else "warn")
        self._update_btn.setProperty("role", "primary" if r is not None and r.behind else "small")
        self._update_btn.setText("Aktualizovat Claude Code" if r is not None and r.behind else "Zkusit aktualizovat")
        self._update_btn.setToolTip("Spustí oficiální aktualizaci od Anthropicu (claude update) na pozadí. Běžící "
                                    "relace jedou dál na staré verzi, nová platí pro relace spuštěné potom.")
        _repolish(self._update_btn)
        return offer and not conn.updating


class DownloadRow(QWidget):
    """One model or voice (a downloads.ITEMS key): its size and Stáhnout, progress and Zrušit, an error and Zkusit
    znovu, or that it's here. manager: onboarding.Downloads (None: the row stays empty)."""

    changed = Signal()  # it got downloaded

    def __init__(self, manager, key: str | None = None, present: str = "Stažený ✓"):
        super().__init__()
        self._manager, self._key, self._present = manager, None, present
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self._text = _label("", "dim", wrap=True)
        self._bar = QProgressBar()
        self._bar.setRange(0, 1000)
        self._bar.setTextVisible(False)
        self._bar.setFixedWidth(120)
        self._button = QPushButton()
        self._button.setProperty("role", "small")
        self._button.setCursor(Qt.PointingHandCursor)
        self._button.setAutoDefault(False)
        self._button.clicked.connect(self._clicked)
        row.addWidget(self._text, 1)
        row.addWidget(self._bar, 0, Qt.AlignVCenter)
        row.addWidget(self._button, 0, Qt.AlignVCenter)
        if manager is not None:  # bound methods, not lambdas: Qt drops them when this row is deleted
            manager.progress.connect(self._progress)
            manager.finished.connect(self._finished)
        self.set_key(key)

    def _progress(self, key: str, *_):
        if key == self._key:
            self._update()

    def set_key(self, key: str | None) -> None:
        self._key = key if key in downloads.ITEMS else None
        self._update()

    def _clicked(self):
        if self._manager.running(self._key):
            self._manager.cancel(self._key)
        else:
            self._manager.start(self._key)

    def _finished(self, key: str, error: str):
        if key == self._key:
            self._update()
            if not error:
                self.changed.emit()

    def _update(self):
        if self._key is None or self._manager is None:
            self.hide()
            return
        state, done, total, error = self._manager.state(self._key)
        if state == "present" and not self._present:
            self.hide()
            return
        self.show()
        self._bar.setVisible(state == "running")
        self._button.setVisible(state != "present")
        role = "dim"
        if state == "present":
            text, role = self._present, "ok"
        elif state == "running":
            self._bar.setValue(int(1000 * done / total) if total else 0)
            text = f"{100 * done / total if total else 0:.0f} % · {downloads.size_text(done)} z " \
                   f"{downloads.size_text(total)}"
            self._button.setText("Zrušit")
        elif state == "failed":
            text, role = error, "warn"
            self._button.setText("Zkusit znovu")
        else:
            text = f"Není stažený · {downloads.size_text(downloads.ITEMS[self._key].size)}"
            self._button.setText("Stáhnout")
        self._text.setText(text)
        _repolish(self._text, role=role)


class SettingsDialog(QDialog):
    capture_requested = Signal()
    agent_capture_requested = Signal()
    binding_refused = Signal(object)  # a captured dictation key that can't be used: back to this one
    mic_changed = Signal(object)
    voice_preview = Signal(str)

    def __init__(self, cfg: dict, mics: list[str], models: list[str], autostart: bool, level_source,
                 handsfree_mics: set, claude=None, downloads_=None):
        """claude: onboarding.ClaudeConnection, downloads_: onboarding.Downloads (None = unknown / no downloads)."""
        super().__init__(None, Qt.WindowStaysOnTopHint)
        self.setObjectName("settings")
        self.setWindowTitle("Orbit – nastavení")
        self.setWindowIcon(mic_icon("idle"))
        self.setMinimumWidth(820)
        self._cfg = cfg
        self._claude = claude
        self._connected_at_open = self._connected()
        self._usage_before = cfg["show_usage"]

        root = QVBoxLayout(self)
        root.setContentsMargins(28, 22, 28, 22)
        root.setSpacing(18)

        # Hero: the key you hold, and what the microphone hears right now.
        self.keymic = KeyAndMic(cfg["ptt"], cfg["mic"], mics, level_source, handsfree_mics, title="Drž a mluv")
        self.keymic.capture_requested.connect(self.capture_requested)
        self.keymic.mic_changed.connect(self.mic_changed)
        root.addWidget(self.keymic)

        rule = QFrame()
        rule.setProperty("role", "rule")
        root.addWidget(rule)

        body = QWidget()
        columns = QHBoxLayout(body)
        columns.setContentsMargins(0, 0, 12, 0)  # room for the scroll bar
        columns.setSpacing(40)

        transcript = QVBoxLayout()
        transcript.setSpacing(10)
        transcript.addWidget(_label("Přepis", "section"))
        self.model = _combo()  # every known model: one that isn't here yet gets downloaded (_label_models)
        for m in dict.fromkeys([*downloads.WHISPER_MODELS, *(models or []), cfg["model"]]):
            self.model.addItem(m, m)
        self.model.setCurrentIndex(max(0, self.model.findData(cfg["model"])))
        self.model_download = DownloadRow(downloads_, cfg["model"])
        self.model.currentIndexChanged.connect(lambda _: self.model_download.set_key(self.model.currentData()))
        model_box = _field("Model", self.model)
        model_box.addWidget(self.model_download)
        transcript.addLayout(model_box)

        # Slovník, with export/import (for another PC) in its title row
        vocab_title = QHBoxLayout()
        vocab_title.setSpacing(6)
        vocab_title.addWidget(_label("Slovník"), 1)
        self.vocabulary_size = _label("", "dim")  # "41/300": Whisper keeps only so many characters
        self.vocabulary_size.setToolTip(f"Whisper si ze slovníku pamatuje jen {vocab.MAX_CHARS} znaků.")
        vocab_title.addWidget(self.vocabulary_size)
        vocab_title.addSpacing(4)
        for text, tip, slot in (
                ("Exportovat…", "Uloží slovník a opravy do souboru, třeba pro jiný počítač.", self.export_vocabulary),
                ("Importovat…", "Načte slovník a opravy ze souboru: z jiného Orbitu, nebo seznam slov "
                                "(co řádek, to slovo).", self.import_vocabulary)):
            button = QPushButton(text)
            button.setProperty("role", "small")
            button.setCursor(Qt.PointingHandCursor)
            button.setToolTip(tip)
            button.clicked.connect(slot)
            vocab_title.addWidget(button)
        self.vocabulary = QPlainTextEdit(cfg["vocabulary"])
        self.vocabulary.setPlaceholderText("např. jména kolegů, firmy, odborné výrazy")
        self.vocabulary.setFixedHeight(64)
        self.vocabulary_hint = _label("", "dim", wrap=True)
        self.vocabulary.textChanged.connect(self._show_vocabulary_size)
        vocab_box = QVBoxLayout()
        vocab_box.setSpacing(5)
        vocab_box.addLayout(vocab_title)
        vocab_box.addWidget(self.vocabulary)
        vocab_box.addWidget(self.vocabulary_hint)
        transcript.addLayout(vocab_box)
        self.replacements = QPlainTextEdit("\n".join(f"{w} → {r}" for w, r in cfg["replacements"]))
        self.replacements.setPlaceholderText("comgit → Comgate")
        self.replacements.setFixedHeight(64)
        transcript.addLayout(_field("Opravy", self.replacements, "Co řádek, to oprava: špatně → správně."))
        self.import_note = _label("", "dim", wrap=True)  # what an import did
        self.import_note.hide()
        transcript.addWidget(self.import_note)
        self._show_vocabulary_size()

        self.name = QLineEdit(cfg["name"])
        self.name.setMaxLength(config.NAME_MAX)
        self.name.setPlaceholderText("např. Jana")
        self.name.setToolTip("Agent tě zná pod tímhle jménem a podepisuje jím zprávy, které za tebe posílá relacím.")
        self.about = QLineEdit(cfg["about"])
        self.about.setMaxLength(config.ABOUT_MAX)
        self.about.setPlaceholderText("např. pracuju v e-shopu s textilem")
        self.about.setToolTip("Jedna věta o tom, čím se zabýváš. Pomůže Claudovi, když se učí slovník z diktátů.")
        you = QHBoxLayout()
        you.setSpacing(12)
        you.addLayout(_field("Jméno", self.name), 2)
        you.addLayout(_field("O mně", self.about), 5)
        transcript.addLayout(you)
        self.learn = _OptionRow("Učit se z diktátů", "Po 10 diktátech pošle jejich text (ne zvuk) Claudovi a ten "
                                "doplní slovník. Čerpá z tvých limitů.", cfg["learn_vocabulary"])
        transcript.addWidget(self.learn)
        self.check = _OptionRow("Kontrola přepisu Claudem", "Pošle text diktátu (ne zvuk) Claudovi, ten najde "
                                "špatně slyšená slova a Orbit je opraví. Klik na bublinu vrátí původní. Čerpá z tvých "
                                "limitů.", cfg["check_transcripts"])
        transcript.addWidget(self.check)
        size = downloads.size_text(downloads.ITEMS[canary.KEY].size)
        # (the model's name and licence in the text: CC BY asks for it, and a tooltip goes when Claude connects)
        self.second = _OptionRow("S druhým rozpoznávačem", "NVIDIA Canary-1B-v2 (CC BY 4.0) přepíše diktát ještě "
                                 "jednou, taky na grafice (od 8 GB paměti, jinak na procesoru) a jen v počítači. "
                                 f"Claude porovná obě verze a opraví zhruba dvakrát víc chyb. Stáhne {size}.",
                                 cfg["second_opinion"])
        self.second_download = DownloadRow(downloads_, present="")  # shown while it's on and not downloaded
        self.second.toggle.toggled.connect(lambda _: self._show_second())
        self.check.toggle.toggled.connect(lambda _: self._show_second())
        self.check_first = _OptionRow("Vložit až opravený text", "Kde se Whisper a druhý rozpoznávač shodnou, vloží "
                                      "text hned, jinak počká na Clauda (asi 1 s) a napíše rovnou opravený. Vypnuté: "
                                      "text se vloží hned a oprava se přepíše v okně.", cfg["check_first"])
        transcript.addWidget(self.second)
        transcript.addWidget(self.second_download)
        transcript.addWidget(self.check_first)
        if not canary.available():  # a checkout whose .venv lacks transcribe-cpp (requirements.txt)
            self.second.hide()
        self.live = _OptionRow("Přepisovat už během mluvení", "Dlouhý diktát je hotový skoro hned po puštění, "
                               "občas o chlup méně přesně.", cfg["live_transcribe"])
        self.commands = _OptionRow("Hlasové povely", "„Nový řádek“, „(nový) odstavec“. Věta „Odešli.“ na konci "
                                   "zmáčkne Enter, samotné „Stop.“ zmáčkne Esc. Samotné „Smaž to“, „Vyber to“ a "
                                   "„Vlož to znovu“ pracují s posledním diktátem.", cfg["voice_commands"])
        self.edit_mode = _OptionRow("Úpravy textu hlasem", "Drž Ctrl nebo Shift a k tomu klávesu diktování, pak řekni "
                               "pokyn: „nahraď komgit za Comgate“ udělá Orbit sám, „zkrať to“ nebo „udělej z toho "
                               "e-mail“ Claude (dostane označený text, jinak poslední diktát).", cfg["voice_edit"])
        self.keep_history = _OptionRow("Historie diktátů", f"Posledních {history.MAX_ITEMS} jen v tomhle počítači, "
                                       "v menu Orbitu. Odtud je vložíš znovu nebo opravíš.", cfg["keep_history"])
        self.keep = _OptionRow("Ukládat nahrávky", f"Posledních {history.MAX_ITEMS} (asi 250 MB) do složky recordings: "
                               "přehraješ je v historii a dá se na nich změřit, jak přesně Orbit rozumí tvému hlasu.",
                               cfg["keep_recordings"])
        self.keep.setToolTip(str(config.RECORDINGS_DIR))
        transcript.addWidget(self.live)
        transcript.addWidget(self.commands)
        transcript.addWidget(self.edit_mode)
        transcript.addWidget(self.keep_history)
        transcript.addWidget(self.keep)
        transcript.addStretch(1)

        behaviour = QVBoxLayout()
        behaviour.setSpacing(10)
        behaviour.addWidget(_label("Chování", "section"))
        self.mode = _combo()
        self.mode.addItem("Přes schránku (doporučeno)", "paste")
        self.mode.addItem("Psaním znaků", "type")
        self.mode.setCurrentIndex(max(0, self.mode.findData(cfg["insert_mode"])))
        behaviour.addLayout(_field("Vkládání textu", self.mode))
        self.trailing = _OptionRow("Mezera za textem", None, cfg["trailing_space"])
        self.sounds = _OptionRow("Pípnout při nahrávání", "Na začátku a na konci.", cfg["sounds"])
        self.show_btn = _OptionRow("Plovoucí tlačítko", None, cfg["show_button"])
        self.autostart = _OptionRow("Spouštět s Windows", None, autostart)
        for row in (self.trailing, self.sounds):
            behaviour.addWidget(row)
        self.duck = _combo()  # other programs' sound while the microphone is open (ducking.py)
        for value, text in (("keep", "Hraje dál"), ("lower", "Ztiší se"), ("mute", "Úplně se ztlumí")):
            self.duck.addItem(text, value)
        self.duck.setCurrentIndex(max(0, self.duck.findData(cfg["duck_audio"])))
        self.duck.setToolTip("Hudba, videa a ostatní programy, jen dokud je otevřený mikrofon; pak se hned vrátí. "
                             "Orbitova pípnutí zůstanou. Méně hudby v mikrofonu znamená i přesnější přepis.")
        behaviour.addLayout(_field("Hudba a zvuk při diktování", self.duck))
        behaviour.addWidget(self.show_btn)
        self.fade = _combo()  # how long idle before the button and its panel turn almost transparent
        for seconds, text in FADE_CHOICES:
            self.fade.addItem(text, seconds)
        if self.fade.findData(cfg["fade_after_s"]) < 0:  # another value in config.json
            self.fade.addItem(f"za {cfg['fade_after_s']} s", cfg["fade_after_s"])
        self.fade.setCurrentIndex(self.fade.findData(cfg["fade_after_s"]))
        self.fade.setToolTip("Když se nic neděje, tlačítko i panel nad ním skoro zprůhlední. Najetí myší je vrátí.")
        behaviour.addLayout(_field("Zprůhlednit tlačítko", self.fade))
        behaviour.addWidget(self.autostart)

        # Claude: the connection, then what needs it (off and greyed out until it's connected)
        behaviour.addSpacing(6)
        behaviour.addWidget(_label("Claude", "section"))
        behaviour.addWidget(ClaudeBox(claude))
        self.show_usage = _OptionRow("Využití Clauda nad tlačítkem", "5hodinový a týdenní limit. Čte je ze "
                                     "stavového řádku, který přidá do Claude Code (tvůj vlastní zůstane vidět)."
                                     if cfg["usage_source"] == "statusline" else "5hodinový a týdenní limit.",
                                     cfg["show_usage"])
        hooks = cfg["claude_hooks"]  # the overview and the artifacts need Orbit's hooks, which need consent
        self.show_sessions = _OptionRow("Přehled relací Claude Code", "Co která dělá, jestli čeká na tebe a kolik "
                                        "má kontextu. Přidá do nastavení Claude Code hooky Orbitu.",
                                        cfg["show_sessions"] and hooks)
        self.tint = _OptionRow("Barevná okna relací", "Pozadí terminálu každé relace v barvě její složky, jako "
                               "proužek v přehledu. Barvu složky změníš pravým klikem na relaci.", cfg["tint_sessions"])
        self.speak = _OptionRow("Předčítat hotové odpovědi", "Když relace doběhne, přečtu nahlas začátek "
                                "odpovědi. Jen lokálně.", cfg["speak_answers"])
        self.artifacts = _OptionRow("Předčítat souhrn artefaktů", "Když relace zveřejní artefakt, Claude ho shrne "
                                    "do 7 vět a já je přečtu. Čerpá z tvých limitů.", cfg["read_artifacts"] and hooks)
        self.agent = _OptionRow("Hlasový agent pro relace", "Drž jeho tlačítko a mluv, nebo klikni. Ptej se na relace "
                                "a nech ho do nich psát, vždy se nejdřív zeptá.", cfg["agent"])
        for row in (self.show_usage, self.show_sessions, self.tint, self.speak, self.artifacts, self.agent):
            behaviour.addWidget(row)
        # the agent's own button (it takes it over system-wide, so it can't be the dictation's)
        self._agent_binding = dict(cfg["agent_ptt"])
        agent_key = QHBoxLayout()
        agent_key.setSpacing(8)
        self.agent_key_label = _label("Tlačítko agenta", "dim")
        self.agent_key = QPushButton()
        self.agent_key.setProperty("role", "small")
        self.agent_key.setCursor(Qt.PointingHandCursor)
        self.agent_key.setAutoDefault(False)
        self.agent_key.setToolTip("Klikni a stiskni klávesu nebo tlačítko myši pro agenta. Esc zruší změnu.")
        self.agent_key.clicked.connect(self._capture_agent_key)
        agent_key.addWidget(self.agent_key_label)
        agent_key.addWidget(self.agent_key)
        agent_key.addStretch(1)
        behaviour.addLayout(agent_key)
        self.agent_key_hint = _label("", "warn", wrap=True)
        self.agent_key_hint.hide()
        behaviour.addWidget(self.agent_key_hint)
        self.agent.toggle.toggled.connect(lambda _: self._check_keys())
        self._show_agent_key()
        self._claude_rows = (self.learn, self.check, self.second, self.check_first, self.show_sessions, self.tint,
                             self.speak, self.artifacts, self.agent, self.agent_key_label, self.agent_key)

        self.voice = _combo()
        self.voice.currentIndexChanged.connect(lambda _: self._show_voice_note())
        self.listen = QPushButton("Poslechnout")
        self.listen.setProperty("role", "ghost")
        self.listen.setCursor(Qt.PointingHandCursor)
        self.listen.setAutoDefault(False)
        self.listen.clicked.connect(lambda: self.voice_preview.emit(self.voice.currentData()))
        voice_row = QHBoxLayout()
        voice_row.setSpacing(8)
        voice_row.addWidget(self.voice, 1)
        voice_row.addWidget(self.listen)
        voice_box = QVBoxLayout()
        voice_box.setSpacing(5)
        voice_box.addWidget(_label("Hlas pro předčítání"))
        voice_box.addLayout(voice_row)
        self.voice_note = _label("", "warn", wrap=True)  # the chosen voice isn't on this PC
        voice_box.addWidget(self.voice_note)
        self.voice_download = DownloadRow(downloads_, present="")
        self.voice_download.changed.connect(self._fill_voices)
        voice_box.addWidget(self.voice_download)
        self._fill_voices(cfg["voice"])
        behaviour.addLayout(voice_box)
        behaviour.addStretch(1)

        self.model_download.changed.connect(self._label_models)
        self._label_models()
        columns.addLayout(transcript, 1)
        columns.addLayout(behaviour, 1)
        self._scroll = scrolling(body)
        root.addWidget(self._scroll, 1)

        footer = QHBoxLayout()
        footer.setSpacing(10)
        footer.addWidget(_label(f"Orbit {VERSION}", "dim"), 0, Qt.AlignVCenter)
        data = QPushButton("Složka s daty")
        data.setProperty("role", "small")
        data.setCursor(Qt.PointingHandCursor)
        data.setAutoDefault(False)
        data.setToolTip(f"Nastavení, log, nahrávky a stažené modely: {config.DATA_DIR}")
        data.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(config.DATA_DIR))))
        footer.addWidget(data, 0, Qt.AlignVCenter)
        footer.addStretch(1)
        cancel = QPushButton("Zrušit")
        cancel.setProperty("role", "ghost")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        save = QPushButton("Uložit")
        save.setProperty("role", "primary")
        save.setDefault(True)
        save.clicked.connect(self.accept)
        footer.addWidget(cancel)
        footer.addWidget(save)
        root.addLayout(footer)
        if claude is not None:
            claude.changed.connect(self._claude_changed)
            claude.busy_changed.connect(self._claude_busy)
        self._claude_changed()
        self._show_second()

    def showEvent(self, event):
        super().showEvent(event)
        style_titlebar(self)
        fit_to_screen(self, self._scroll)

    def _claude_busy(self, busy: str):
        """Installing and logging in happen in other windows (PowerShell, the browser): stay on top no more, or this
        window would cover them."""
        if busy and self.isVisible():
            # SetWindowPos(HWND_NOTOPMOST, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
            ctypes.windll.user32.SetWindowPos(ctypes.c_void_p(int(self.winId())), ctypes.c_void_p(-2), 0, 0, 0, 0,
                                              0x13)

    def on_captured(self, binding):
        """The dictation key was captured; the agent's button can't be it while the agent is on."""
        refused = ""
        if binding and binding == self._agent_binding and self.agent.isChecked():
            refused = "Tohle tlačítko má hlasový agent. Vyber jiné, nebo agentovi dej jiné."
            self.binding_refused.emit(self.keymic.binding)
        self.keymic.on_captured(binding, refused)
        self._check_keys()

    # -- the agent's button ---------------------------------------------------------------------

    def _capture_agent_key(self):
        self.agent_key.setText("Stiskni klávesu nebo tlačítko myši…")
        self.agent_key.setEnabled(False)
        self.agent_key_hint.hide()
        self.agent_capture_requested.emit()

    def on_agent_captured(self, binding):
        self.agent_key.setEnabled(self._connected())
        if binding and binding == self.keymic.binding:
            self._show_agent_key("Tohle je klávesa pro diktování, agent potřebuje jiné tlačítko.")
            return
        if binding:
            self._agent_binding = dict(binding)
        self._show_agent_key()

    def _show_agent_key(self, problem: str = ""):
        self.agent_key.setText(hotkey.binding_name(self._agent_binding))
        self.agent_key_hint.setText(problem)
        self.agent_key_hint.setVisible(bool(problem))

    def _keys_clash(self) -> bool:
        return self.agent.isChecked() and self._agent_binding == self.keymic.binding

    def _check_keys(self):
        self._show_agent_key("Diktování a agent mají stejné tlačítko. Změň jedno z nich, jinak agent zůstane "
                             "vypnutý." if self._keys_clash() else "")

    # -- Claude, models, voices ---------------------------------------------------------------

    def _connected(self) -> bool:
        return self._claude is not None and self._claude.connected is True

    def _claude_changed(self, *_):
        """What needs Claude works only once it's connected (connecting can happen right here)."""
        connected = self._connected()
        for row in self._claude_rows:
            row.setEnabled(connected)
            row.setToolTip("" if connected else "Potřebuje připojeného Clauda (výš v sekci Claude).")

    def _show_second(self):
        """The second recognizer's download, while it's chosen (it's of use only with the check)."""
        on = self.check.isChecked() and self.second.isChecked() and canary.available()
        self.second_download.set_key(canary.KEY if on else None)

    def _label_models(self):
        advice = downloads.advise()
        for i in range(self.model.count()):
            m = self.model.itemData(i)
            label = MODEL_LABELS.get(m, m) + (" · doporučeno" if m == advice.model else "")
            if not config.model_present(m) and m in downloads.ITEMS:
                label += " · ke stažení"  # the size is in the row below
            self.model.setItemText(i, label)

    def _fill_voices(self, choice: str | None = None):
        """Jakub (marked when Windows lacks him) and the Piper voices, downloaded or not."""
        choice = choice or self.voice.currentData()
        self.voice.blockSignals(True)
        self.voice.clear()
        for key in voice.choices():
            label = voice.VOICES[key]
            if key == voice.JAKUB and not voice.windows_czech():
                label = "Jakub (ve Windows chybí)"
            elif key != voice.JAKUB and not voice.downloaded(key) and key in downloads.ITEMS:
                label += f" · stáhnout {downloads.size_text(downloads.ITEMS[key].size)}"
            self.voice.addItem(label, key)
            if key in voice.CREDITS:  # the voice's licence asks for its author to be named
                self.voice.setItemData(self.voice.count() - 1, voice.CREDITS[key], Qt.ToolTipRole)
        self.voice.setCurrentIndex(max(0, self.voice.findData(choice)))
        self.voice.blockSignals(False)
        self._show_voice_note()

    # -- vocabulary: size, export, import ----------------------------------------------------

    def _vocabulary_now(self) -> tuple[str, list[list[str]]]:
        """What the fields hold now (maybe not saved yet)."""
        return (self.vocabulary.toPlainText().strip(),
                vocab.clean_replacements(vocab.parse_replacement_lines(self.replacements.toPlainText())))

    def _show_vocabulary_size(self):
        size = len(vocab.join_words(vocab.parse_words(self.vocabulary.toPlainText())))
        over = size > vocab.MAX_CHARS
        self.vocabulary_size.setText(f"{size}/{vocab.MAX_CHARS}")
        _repolish(self.vocabulary_size, role="warn" if over else "dim")
        self.vocabulary_hint.setText(f"Slovník je moc dlouhý, Whisper si pamatuje jen {vocab.MAX_CHARS} znaků. "
                                     "Slova na začátku pak nebude znát, nějaká uber." if over else
                                     "Jména a značky, které má psát přesně takhle. Odděl je čárkou.")
        _repolish(self.vocabulary_hint, role="warn" if over else "dim")

    def _note_import(self, text: str, warn: bool = False):
        self.import_note.setText(text)
        _repolish(self.import_note, role="warn" if warn else "dim")
        self.import_note.show()

    def export_vocabulary(self):
        path = export_vocabulary(self, *self._vocabulary_now())
        if path:
            self._note_import(f"Slovník je uložený v {path}.")

    def import_vocabulary(self):
        """Fills the fields; the import takes effect when the settings are saved."""
        result = import_vocabulary(self, *self._vocabulary_now())
        if result is None:
            return
        merged, message = result
        self.vocabulary.setPlainText(merged.vocabulary)
        self.replacements.setPlainText("\n".join(f"{w} → {r}" for w, r in merged.replacements))
        self._note_import(f"{message} Projeví se po uložení.", warn=bool(merged.left_out))

    def _show_voice_note(self):
        """The chosen voice can't read on this PC (Jakub on a Windows without Czech, a Piper voice not downloaded)."""
        key = self.voice.currentData()
        piper = key not in (None, voice.JAKUB)
        self.voice_download.set_key(key if piper else None)
        self.listen.setEnabled(key is not None and voice.effective(key) == key)
        if key is None or voice.effective(key) == key:
            self.voice_note.hide()
            return
        if piper:
            text = "Hlas se stáhne, až nastavení uložíš (nebo hned tady)."
        elif voice.piper_installed():
            text = "Ve Windows chybí český hlas. Vyber si Jirku nebo Kasandru, stáhnou se."
        else:
            text = voice.missing_text()
        self.voice_note.setText(text)
        self.voice_note.show()

    def values(self) -> dict:
        """What to save. Without Claude connected, what needs it stays as it was (its rows are greyed out)."""
        vocabulary, replacements = self._vocabulary_now()
        values = {
            "ptt": self.keymic.binding,
            "mic": self.keymic.mic_choice(),
            "model": self.model.currentData() or self._cfg["model"],
            "insert_mode": self.mode.currentData(),
            "name": config.clean_name(self.name.text()),
            "about": config.clean_about(self.about.text()),
            "vocabulary": vocabulary,
            "replacements": replacements,
            "live_transcribe": self.live.isChecked(),
            "voice_commands": self.commands.isChecked(),
            "voice_edit": self.edit_mode.isChecked(),
            "keep_history": self.keep_history.isChecked(),
            "keep_recordings": self.keep.isChecked(),
            "trailing_space": self.trailing.isChecked(),
            "sounds": self.sounds.isChecked(),
            "duck_audio": self.duck.currentData() or "keep",
            "show_button": self.show_btn.isChecked(),
            "fade_after_s": self.fade.currentData(),
            "show_usage": self.show_usage.isChecked(),
            "voice": self.voice.currentData() or self._cfg["voice"],
            "autostart": self.autostart.isChecked(),
        }
        if self._connected():
            sessions_on, artifacts_on = self.show_sessions.isChecked(), self.artifacts.isChecked()
            values.update(learn_vocabulary=self.learn.isChecked(), check_transcripts=self.check.isChecked(),
                          second_opinion=self.second.isChecked(), check_first=self.check_first.isChecked(),
                          show_sessions=sessions_on,
                          tint_sessions=self.tint.isChecked(),
                          speak_answers=self.speak.isChecked(), read_artifacts=artifacts_on,
                          agent=self.agent.isChecked() and not self._keys_clash(), agent_ptt=self._agent_binding,
                          claude_hooks=sessions_on or artifacts_on)
        # the status line for the limits: a yes when switched on here (or Claude got connected here with it on); the
        # OAuth source (an older config.json) doesn't need it
        usage = self.show_usage.isChecked()
        if self._cfg["usage_source"] != "statusline":
            pass
        elif usage != self._usage_before:
            values["claude_statusline"] = usage
        elif usage and self._connected() and not self._connected_at_open:
            values["claude_statusline"] = True
        return values
