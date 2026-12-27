"""Motion: one clock and one kind of value for everything Orbit animates, so it all moves alike and softly.

A Spring is critically damped: it leaves gently, never overshoots, and a new target while it's still moving carries on
from where it is and as fast as it goes (no restart, no jump), which a QPropertyAnimation can't do. The clock is one
precise 16 ms timer (Qt's default coarse timer gives a "33 ms" timer 38–62 ms apart on Windows: 21 jerky frames a
second) that runs only while something moves; values go by the time passed, not by ticks, and a frame that comes late
(the interface was busy) moves them by MAX_DT at most, so nothing leaps. Colours do go by all of it: the microphone's
red must not stay a moment longer because the interface was busy.

Windows' "Animation effects" off (foldfx.animations_on), or a widget that isn't on the screen: values jump (move=False).
A frame that fails ends its animation where it was going: it's logged once, and nothing but the look depends on it.
PanelMorph takes the button's panel from one picture to another: what's in both slides to its new place, what's new
fades in, what's gone fades out."""
import logging
import math
import time

from PySide6.QtCore import QCoreApplication, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QPainter

log = logging.getLogger(__name__)

FRAME_MS = 16
MAX_DT = 0.05
_K = 6.64  # a critically damped spring is within 1 % of its target after 6.64 / its frequency

# how long a change takes to settle (to 1 %), in seconds
RED = 0.09  # the microphone opened: red from the first frame (RED_HEAD of it), all of it within this
RED_HEAD = 0.7
HOVER_IN, HOVER_OUT = 0.11, 0.22  # light under the mouse comes at once and leaves slowly
SOFT = 0.24  # a colour, words, a picture into another
DONE = 0.16  # the busy orange back to grey: slower, its brown halfway is seen
MOVE = 0.30  # something changes its place or its size


def smooth(a: float, b: float, t: float) -> float:
    """0 before a, 1 after b, an S between them."""
    t = max(0.0, min(1.0, (t - a) / (b - a)))
    return t * t * (3 - 2 * t)


def mix(a: QColor, b: QColor, t: float) -> QColor:
    """Between two colours, alpha too."""
    if t <= 0:
        return QColor(a)
    if t >= 1:
        return QColor(b)
    return QColor.fromRgbF(*(x + (y - x) * t for x, y in zip(a.getRgbF(), b.getRgbF())))


class Spring:
    __slots__ = ("value", "target", "speed", "_w", "_eps")

    def __init__(self, value: float = 0.0, settle: float = SOFT, eps: float = 0.004):
        """settle: seconds until it's there; eps: this close to the target is there."""
        self.value, self.target, self.speed = float(value), float(value), 0.0
        self._w, self._eps = _K / settle, eps

    def to(self, target: float, move: bool = True, settle: float | None = None) -> None:
        self.target = float(target)
        if settle:
            self._w = _K / settle
        if not move:
            self.value, self.speed = self.target, 0.0

    @property
    def moving(self) -> bool:
        return self.value != self.target or self.speed != 0.0

    def step(self, dt: float, cap: float = MAX_DT) -> bool:
        """dt seconds later (exact, whatever dt is), cap at most; True while it still moves."""
        if not self.moving:
            return False
        dt = min(dt, cap)
        x, w = self.value - self.target, self._w
        c, e = self.speed + w * x, math.exp(-w * dt)
        x, self.speed = (x + c * dt) * e, (self.speed - w * c * dt) * e
        if abs(x) < self._eps and abs(self.speed) < self._eps * w:
            self.value, self.speed = self.target, 0.0
        else:
            self.value = self.target + x
        return True


class Fade:
    """From whatever was painted to a colour that may itself change (the theme): mix(to) while it moves."""

    def __init__(self):
        self.k, self._from = Spring(1.0), QColor()

    def begin(self, now: QColor, move: bool, settle: float = SOFT, head: float = 0.0) -> None:
        """now: the colour on the screen; head: how much of the new one is there in the first frame."""
        self._from = QColor(now)
        self.k = Spring(1.0 if not move else head, settle)
        self.k.to(1.0)

    def step(self, dt: float) -> bool:
        return self.k.step(dt, math.inf)

    def mix(self, to: QColor) -> QColor:
        return mix(self._from, to, self.k.value) if self.k.value < 1 else QColor(to)


class Ticker:
    """A callback on the shared clock, tick(dt seconds) every frame while it's started (start/stop/isActive as a
    QTimer has them). settle(): a frame failed and it's stopped, everything goes where it was going."""

    def __init__(self, tick, settle):
        self._tick, self._settle, self._on = tick, settle, False

    def start(self) -> None:
        if not self._on:
            self._on = True
            _clock.add(self)

    def stop(self) -> None:
        self._on = False
        _clock.remove(self)

    def isActive(self) -> bool:
        return self._on


class _Clock:
    def __init__(self):
        self._timer: QTimer | None = None
        self._tickers: list[Ticker] = []
        self._last = 0.0

    def add(self, ticker: Ticker) -> None:
        self._tickers.append(ticker)
        if self._timer is None:
            self._timer = QTimer(interval=FRAME_MS, timerType=Qt.PreciseTimer)
            self._timer.timeout.connect(self._frame)
            if app := QCoreApplication.instance():
                app.aboutToQuit.connect(self._timer.stop)
        if not self._timer.isActive():
            self._last = time.perf_counter()
            self._timer.start()

    def remove(self, ticker: Ticker) -> None:
        if ticker in self._tickers:
            self._tickers.remove(ticker)
        if not self._tickers and self._timer is not None:
            self._timer.stop()

    def _frame(self) -> None:
        now = time.perf_counter()
        dt, self._last = now - self._last, now
        for ticker in tuple(self._tickers):
            if ticker.isActive():
                try:
                    ticker._tick(dt)
                except Exception:  # (the next frame would fail too, 60 times a second)
                    log.exception("Animace selhala, dokončuji ji naráz")
                    ticker.stop()
                    ticker._settle()


_clock = _Clock()


class PanelMorph:
    """The panel from its old picture to its new one. parts: {key: band} from top to bottom, each band (top, bottom)
    measured from the circles (they never move); a band in both slides, a new one fades in, an old one fades out, all
    inside the panel's card, which grows or shrinks with them. "card" is the panel itself, "strip" the chips."""

    def __init__(self, old: QImage, old_parts: dict, old_y: float, new: QImage, new_parts: dict, new_y: float,
                 strip_now: bool = False):
        """old_y, new_y: where the circles' top is in each picture. strip_now: the chips are the new ones from the
        first frame (the agent's is red while it listens and not a moment longer)."""
        self.strip_now = strip_now
        self.old, self.old_parts, self.old_y = old, old_parts, old_y
        self.new, self.new_parts, self.new_y = new, new_parts, new_y
        self.moves = old_parts != new_parts
        self.k = Spring(0.0, MOVE if self.moves else SOFT, 0.01)
        self.k.to(1.0)

    def step(self, dt: float) -> bool:
        return self.k.step(dt)

    def parts_now(self) -> dict:
        """The bands as they're painted now (another change starts from them)."""
        k = self.k.value
        now = {key: self._band(key, k) for key in self.new_parts}
        now.update({key: band for key, band in self.old_parts.items() if key not in now and k < 0.5})
        return now

    def rest(self, y: float) -> float | None:
        """Where what's painted at y of the window now is going to be; None = nothing that stays (what's fading
        out)."""
        at = y - self.new_y
        # what's painted last is on top (paint: the new ones, then the ones in both, each from top to bottom)
        for key in sorted(reversed(self.new_parts), key=lambda key: key not in self.old_parts):
            top, bottom = self.new_parts[key]
            now = self._band(key, self.k.value)[0]
            if key != "card" and now <= at < now + bottom - top:
                return y + top - now
        return None

    def _band(self, key: str, k: float) -> tuple[float, float]:
        new = self.new_parts[key]
        old = self.old_parts.get(key)
        return new if old is None else tuple(a + (b - a) * k for a, b in zip(old, new))

    def paint(self, p: QPainter, card) -> None:
        """Into a window whose circles' top is at new_y. card(painter, top, bottom) paints the empty panel."""
        k = self.k.value
        p.save()
        p.setCompositionMode(QPainter.CompositionMode_Source)  # with an opacity: exactly between the two pictures
        if not self.moves and self.old.size() == self.new.size():
            p.drawImage(0, 0, self.old)
            p.setOpacity(k)
            p.drawImage(0, 0, self.new)
            if self.strip_now:
                self._slice(p, self.new, self.new_y, *self.new_parts["strip"], self.new_parts["strip"][0], 1.0, None)
            p.restore()
            return
        top, bottom = self._band("card", k)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        card(p, top + self.new_y, bottom + self.new_y)
        p.setCompositionMode(QPainter.CompositionMode_Source)
        for key, (y0, y1) in self.old_parts.items():  # gone
            if key not in self.new_parts:
                self._slice(p, self.old, self.old_y, y0, y1, max(y0, top + 1), 1 - smooth(0, 0.6, k), bottom)
        for key, (y0, y1) in self.new_parts.items():  # new
            if key not in self.old_parts:
                self._slice(p, self.new, self.new_y, y0, y1, y0, smooth(0.25, 1, k), bottom, top)
        for key in self.new_parts:  # in both
            if key == "card" or key not in self.old_parts:
                continue
            at = self._band(key, k)[0]
            limit = bottom if key not in ("strip", "version") else None
            self._slice(p, self.old, self.old_y, *self.old_parts[key], at, 1.0, limit)
            self._slice(p, self.new, self.new_y, *self.new_parts[key], at,
                        1.0 if key == "strip" and self.strip_now else smooth(0, 0.7, k), limit)
        p.restore()

    def _slice(self, p: QPainter, image: QImage, image_y: float, y0: float, y1: float, at: float, opacity: float,
               bottom: float | None, top: float | None = None) -> None:
        """The band y0–y1 of a picture, its top at `at` (whole device pixels: the text stays sharp), cut off at the
        card's bottom edge (and top)."""
        ratio = image.devicePixelRatio()
        height = y1 - y0
        if bottom is not None:
            height = min(height, bottom - at)
        if top is not None and at < top:
            y0, height, at = y0 + top - at, height - (top - at), top
        if height <= 0 or opacity <= 0:
            return
        y = round((at + self.new_y) * ratio) / ratio
        source = QRectF(0, round((y0 + image_y) * ratio), image.width(), round(height * ratio))
        p.setOpacity(opacity)
        p.drawImage(QRectF(0, y, image.width() / ratio, source.height() / ratio), image, source)
