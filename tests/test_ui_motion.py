"""The button's motion (app/motion.py), on a clock moved by hand and with what's really on the screen (the offscreen
platform's window): it ends exactly where a jump would, the microphone's red is there in the first frame from any
state and gone in time, one change of the panel is one animation (a working session or a thinking agent is none), a
click goes to what's painted under the mouse also halfway, and nothing keeps running or adds up afterwards.

And from the key's release to the text in the window (main.Dictation's own methods, a pretend microphone and text
field): what the words next to the circles do when it takes 0.3, 0.6, 1 or 1.8 s, when they get their check mark and
when they mustn't, and that a failure while painting never costs the text.

    .venv\\Scripts\\python.exe -m unittest discover -s tests -p "test_ui*.py"
"""
import atexit
import gc
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(os.environ.get("ORBIT_TEST_ROOT") or Path(__file__).resolve().parent.parent)  # another copy: before/after
if "app.config" not in sys.modules:  # nothing a test does may touch the real data folder or Claude Code
    _tmp = Path(tempfile.mkdtemp(prefix="orbit-test-"))
    atexit.register(shutil.rmtree, _tmp, True)
    os.environ["ORBIT_DATA_DIR"], os.environ["ORBIT_CLAUDE_DIR"] = str(_tmp / "data"), str(_tmp / "claude")
    sys.path.insert(0, str(ROOT))
    logging.getLogger().addHandler(logging.NullHandler())  # the code's warnings aren't test output
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
from PySide6.QtCore import QEvent, QPoint, QPointF, QSize, Qt  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication, QImage, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import colors, editing, foldfx, history, main, motion, theme, ui  # noqa: E402
from app.claude_usage import Limit, Usage  # noqa: E402
from app.sessions import Session  # noqa: E402

FRAME = 0.016
FOLDERS = {"eshop": "orange", "faktury": "green", "web": "blue", "sklad": "purple"}


def usage(percent=42.0, reset_min=134):
    now = datetime.now(timezone.utc)
    return Usage([Limit("session", "5 h", "5hodinové okno", percent, now + timedelta(minutes=reset_min)),
                  Limit("weekly_all", "Týden", "Týdenní limit", 63.0, now + timedelta(days=3))])


def session(name, state="done", **more):
    return Session(id=name, cwd=f"C:\\demo\\{name}", state=state, topic=f"Práce ve složce {name}", **more)


class Time:
    """motion's clock by hand: run() gives everything that moves its frames; the words' own delay too."""

    def __init__(self):
        self.now, self.due = 1000.0, None
        self.chip = None

    def perf_counter(self):
        return self.now

    def run(self, seconds, each=None, frame=FRAME):
        for _ in range(max(1, round(seconds / frame))):
            self.now += frame
            if self.chip is not None:
                self._delay()
            if motion._clock._tickers:
                motion._clock._frame()
            if each:
                each()

    def _delay(self):
        if not self.chip._delay.isActive():
            self.due = None
        elif self.due is None:
            self.due = self.now - FRAME + self.chip.DELAY_MS / 1000
        if self.due is not None and self.now >= self.due - 1e-6:
            self.due = None
            self.chip._delay.stop()
            self.chip._appear()


def mouse(kind, pos: QPointF, origin: QPoint, button=Qt.LeftButton) -> QMouseEvent:
    held = Qt.NoButton if kind == QEvent.MouseButtonRelease else button
    return QMouseEvent(kind, QPointF(pos), QPointF(pos) + QPointF(origin), button, held, Qt.NoModifier)


def red(c: QColor) -> bool:
    """The microphone's red (not the dark red of an error)."""
    return c.red() > 140 and c.green() < 125 and c.red() - c.green() > 75 and c.red() - c.blue() > 60


class Base(unittest.TestCase):
    def setUp(self):
        app = QApplication.instance()
        if app is not None and not isinstance(app, QApplication):  # another test's QGuiApplication: widgets need a
            # QApplication, so this test runs in a process of its own
            run = subprocess.run([sys.executable, "-m", "unittest", self.id().removeprefix("tests.")],
                                 cwd=Path(__file__).parent, capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=240)
            self.assertEqual(run.returncode, 0, run.stderr[-2000:])
            self.skipTest("běželo ve vlastním procesu")  # (passed there: a failure is this test's failure)
        self.app = app or QApplication([])
        self.time, self.effects = Time(), True
        self.morphs = []
        make = motion.PanelMorph

        def morph(*args, **more):
            self.morphs.append(make(*args, **more))
            return self.morphs[-1]
        for patch in (mock.patch.object(motion, "time", self.time), mock.patch.object(motion, "PanelMorph", morph),
                      mock.patch.object(foldfx, "animations_on", lambda: self.effects)):
            patch.start()
            self.addCleanup(patch.stop)
        for ticker in tuple(motion._clock._tickers):  # (other tests' windows)
            ticker.stop()
        self.b = self.button()
        self.chip = self.time.chip = self.b._status
        self.chip._delay.setInterval(10_000_000)  # (Time brings it)
        self.addCleanup(self.close)

    def button(self, below=False) -> ui.FloatingButton:
        b = ui.FloatingButton(lambda: 0.7)
        b._wanted_align = lambda pos: ("right", below)  # (it goes by where the button is on the screen)
        b._align, b._below = "right", below
        b.set_claude(True)
        b.set_folder_colors(FOLDERS)
        b.set_usage_visible(True)
        b.set_usage(usage(), None)
        b.set_sessions([session("eshop"), session("faktury"), session("web")])
        b.set_agent(True)
        b.set_claude_version({"installed": "2.1.304", "latest": "2.1.304", "state": "current", "target": "",
                              "tip": ""})
        b.set_state("idle")
        b.place_button(QPoint(600, 60 if below else 600))
        b.show()
        b._fade_timer.setInterval(10_000_000)
        b._fade.stop()
        b.setWindowOpacity(1.0)
        self.time.run(1.0)  # (from "loading" as it's made)
        self.screen(b)
        self.assertEqual((b._timer.isActive(), b._morph), (False, None))
        self.morphs.clear()
        return b

    def close(self):
        self.b.hide()
        self.chip.close()
        self.b.close()

    def screen(self, w=None) -> QImage:
        """What's on the screen in its window (by way of its own partial repaints)."""
        self.app.processEvents()
        return QGuiApplication.primaryScreen().grabWindow((w or self.b).winId()).toImage().convertToFormat(
            QImage.Format_ARGB32_Premultiplied)

    def whole(self, b=None) -> QImage:
        """The same state painted whole at once, as without any motion."""
        b = b or self.b
        shot = b.grab() if b._collapsed else b._snapshot(b.size())
        return shot.toImage().convertToFormat(QImage.Format_ARGB32_Premultiplied)

    def disc(self, image=None) -> QColor:
        """The mic circle's colour, left of the glyph and inside the arc."""
        return (image or self.screen()).pixelColor((self.b._button_center() - QPointF(15, 0)).toPoint())

    def strip(self, at: QPointF) -> QPointF:
        """Where something of the strip of chips is painted now (it may still be on its way there)."""
        if not self.b._morph:
            return at
        old, new = (parts["strip"][0] for parts in (self.b._morph.old_parts, self.b._morph.new_parts))
        return at + QPointF(0, (old - new) * (1 - self.b._morph.k.value))

    def seen(self, color: QColor, under: QColor) -> QColor:
        """The colour on the screen over a desktop of the other colour, with the window's opacity."""
        return motion.mix(under, color, self.b.windowOpacity())


class Settled(Base):
    """After every animation: the pixels a jump would give."""

    def test_states_end_exactly_where_a_jump_would(self):
        for state, editing_ in (("recording", False), ("busy", False), ("idle", False), ("recording", True),
                                ("busy", True), ("error", False), ("loading", False), ("idle", False)):
            self.b.set_state(state, editing_)
            self.time.run(0.1, self.screen)
            self.time.run(1.0)
            self.b.update()
            self.assertEqual(self.screen(), self.whole(), state)
            disc = ui.mic_colors(state)[0]
            self.assertEqual(self.disc().getRgb(), disc.getRgb(), state)
            self.assertEqual((self.b._ring.value, self.b._arc.value, self.b._pencil.value),
                             (state == "recording", state in ("busy", "loading"), editing_))

    def test_a_loud_word_leaves_no_trace_beside_the_circle(self):
        """The ring reaches into the speaker's square only when it's loud: quiet again, that has to go too."""
        level = [1.0]
        self.b._level_source = lambda: level[0]
        self.b.set_state("recording")
        self.time.run(0.6, self.screen)
        level[0] = 0.0
        self.time.run(1.5, self.screen)
        self.assertLess(self.b._level, 0.01)
        self.assertEqual(self.screen(), self.whole())

    def test_rows_come_and_go(self):
        rows = [session("eshop"), session("faktury"), session("web")]
        for now in (rows[:1] + [session("sklad", "working")] + rows[1:], rows[1:], rows[:0], rows):
            self.b.set_sessions(now)
            self.time.run(0.6, self.screen)
            self.b._work_timer.stop()
            self.assertIsNone(self.b._morph)
            self.assertEqual(self.screen(), self.whole(), [s.id for s in now])

    def test_the_folded_icon(self):
        self.b.set_collapsed(True)
        for state in ("recording", "busy", "idle"):
            self.b.set_state(state)
            self.time.run(1.0, self.screen)
            image = self.screen()
            self.assertEqual(image.size(), QSize(self.b._side, self.b._side))
            at = image.pixelColor(self.b._side // 2 - 18, self.b._side // 2)
            self.assertEqual(red(at), state == "recording", state)
            if state != "recording":
                self.assertEqual(at.getRgb(), theme.tint("#0B1020").getRgb())


class Red(Base):
    """Privacy: the microphone open = red in the first frame painted; closed = not red a moment longer than its
    easing."""

    def first_frame(self, at=None):
        """The mic circle's colour in the first frame after now, over a white and over a black desktop."""
        self.time.run(FRAME)
        image = self.screen()
        color = image.pixelColor(at) if at else self.disc(image)
        return [self.seen(color, QColor(under)) for under in ("#FFFFFF", "#000000")]

    def test_at_once_from_every_state(self):
        def busy():
            self.b.set_state("busy")
            self.time.run(0.5)

        def leaving_busy():
            busy()
            self.b.set_state("idle")
            self.time.run(0.05)

        def faded():
            self.b.setWindowOpacity(self.b.FADED_OPACITY)

        def panel_changing():
            self.b.set_sessions([session("sklad"), session("web")])
            self.time.run(0.1, self.screen)
            self.assertIsNotNone(self.b._morph)
        for before in (lambda: None, busy, leaving_busy, faded, panel_changing):
            before()
            self.b.set_state("recording")
            for color in self.first_frame():
                self.assertTrue(red(color), (before.__name__, color.getRgb()))
            self.time.run(motion.RED + 0.03)
            self.assertEqual(self.disc().getRgb(), ui.mic_colors("recording")[0].getRgb())  # and all of it soon
            self.b.set_state("idle")
            self.b._fade.stop()
            self.b.setWindowOpacity(1.0)
            self.time.run(1.0, self.screen)

    def test_at_once_folded_and_while_folding(self):
        spot = QPoint(self.b._side // 2 - 18, self.b._side // 2)
        for listen, stop in ((lambda: self.b.set_state("recording"), lambda: self.b.set_state("idle")),
                             (lambda: self.b.set_agent_state("listening"), lambda: self.b.set_agent_state("idle"))):
            self.b.set_collapsed(True)
            self.b.setWindowOpacity(self.b.FADED_OPACITY)
            listen()
            for color in self.first_frame(spot):
                self.assertTrue(red(color), color.getRgb())
            stop()
            self.time.run(1.0)
            self.b._fade.stop()
            self.b.setWindowOpacity(1.0)
            self.b.set_collapsed(False)
            self.b.set_collapsed(True, animate=True)  # the fold animation plays: it ends, the red icon is there
            self.assertIsNotNone(self.b._fx)
            listen()
            self.assertIsNone(self.b._fx)
            for color in self.first_frame(spot):
                self.assertTrue(red(color), color.getRgb())
            stop()
            self.time.run(1.0)
            self.b.set_collapsed(False)
            self.screen()

    def test_the_agents_chip_is_red_while_it_listens_and_not_after(self):
        """At once both ways, also in the middle of a change of the panel (its row in the panel comes with it)."""
        def chip(image):
            c = self.strip(self.b._agent_center())
            return image.pixelColor(QPoint(round(c.x() - 11), round(c.y() - 5)))
        quiet = self.screen()
        was = chip(quiet).getRgb()
        for changing in (False, True):
            if changing:
                self.b.set_sessions([session("eshop"), session("web")])
                self.time.run(0.08, self.screen)
                self.assertIsNotNone(self.b._morph)
            self.b.setWindowOpacity(self.b.FADED_OPACITY)
            self.b.set_agent_state("listening")
            for under in (QColor("#FFFFFF"), QColor("#000000")):
                self.assertTrue(red(self.seen(chip(self.screen()), under)), changing)
            self.time.run(0.6, self.screen)
            self.b.set_agent_state("transcribing")  # the microphone is closed
            self.assertFalse(red(chip(self.screen())), changing)
            self.time.run(0.1, lambda: self.assertFalse(red(chip(self.screen())), changing))
            self.b.set_agent_state("idle")
            self.time.run(0.6, self.screen)
            self.b._fade.stop()
            self.b.setWindowOpacity(1.0)
        self.assertEqual(chip(self.screen()).getRgb(), was)

    def test_closed_it_is_not_red_for_longer_than_the_easing(self):
        """By the clock, not by frames: a busy interface (a frame every 120 ms) doesn't make it stay."""
        for frame in (FRAME, 0.12):
            for after in ("busy", "idle"):
                self.b.set_state("recording")
                self.time.run(1.0)
                self.b.set_state(after)
                self.time.run(motion.SOFT, frame=frame)
                self.assertFalse(red(self.disc()), (frame, after))
                self.assertLess(self.b._ring.value, 0.05)
                self.time.run(1.0)

    def test_the_folded_icon_is_never_red_with_the_microphone_closed(self):
        """(The prototype's icon went through red on any change of the state.)"""
        self.b.set_collapsed(True)
        spot = QPoint(self.b._side // 2 - 18, self.b._side // 2)
        for state in ("busy", "idle", "loading", "idle", "busy", "error", "idle"):
            self.b.set_state(state)
            self.time.run(0.4, lambda: self.assertFalse(red(self.screen().pixelColor(spot)), state))

    def test_orange_goes_to_grey_quickly(self):
        """Halfway between them is brown: 0.16 s."""
        self.b.set_state("busy")
        self.time.run(1.0)
        self.b.set_state("idle")
        self.time.run(0.176)
        now, grey = self.disc().getRgb(), ui.mic_colors("idle")[0].getRgb()
        self.assertLessEqual(max(abs(a - b) for a, b in zip(now, grey)), 2)
        self.assertLess(self.b._arc.value, 0.02)

    def test_the_key_pressed_again_before_the_microphone_closed(self):
        """The ring settled when it was let go; the recording goes on, so it goes with the voice again."""
        self.b.set_state("recording")
        self.time.run(0.5)
        self.assertGreater(self.b._level, 0.6)
        self.b.let_go()
        self.time.run(0.2)
        self.assertLess(self.b._level, 0.3)
        self.assertTrue(red(self.disc()))  # the microphone is still open: red
        self.b.let_go(False)
        self.time.run(0.3)
        self.assertGreater(self.b._level, 0.6)


class Morph(Base):
    """The panel from one picture to the next."""

    def test_one_change_is_one_animation(self):
        rows = [session("eshop"), session("faktury"), session("web")]
        changes = [lambda: setattr(rows[0], "state", "working"), lambda: rows.insert(1, session("sklad")),
                   lambda: rows.pop(0), lambda: self.b.set_usage(usage(3.0), None),
                   lambda: self.b.set_notes_count(4), lambda: (theme.set_theme("violet"), self.b.update())]
        self.addCleanup(theme.set_theme, "blue")
        for i, change in enumerate(changes):
            change()

            def second():  # what goes on anyway: a poll of the sessions, the limits, the screwdrivers
                self.b.set_sessions(list(rows))
                self.b.set_usage(self.b._usage, None)
                self.b._work_tick()
                self.screen()
            for _ in range(4):
                second()
                self.time.run(0.25, self.screen)
            self.assertEqual(len(self.morphs), i + 1, i)
            self.assertIsNone(self.b._morph)

    def test_nothing_that_goes_on_by_itself_starts_one(self):
        """A session that works, the agent that thinks and speaks, the countdown in the header, the mouse."""
        self.b.set_sessions([session("eshop", "working"), session("faktury"), session("web", "working")])
        self.b.set_agent_feed({"you": "Co dělá eshop?", "reply": "Překládá katalog.", "send": None})
        self.b.set_agent_state("thinking")
        self.time.run(0.6, self.screen)
        self.morphs.clear()
        for i in range(40):
            self.b._work_tick()
            self.b.set_usage(usage(reset_min=134 - i), None)  # the reset is a minute closer: just another number
            self.b.update()
            self.time.run(0.1, self.screen)
            if i == 20:
                self.b.set_agent_state("speaking")
                self.time.run(0.4, self.screen)
                self.assertEqual(len(self.morphs), 1)  # (its row says so)
        self.assertEqual(len(self.morphs), 1)
        row = self.b._session_rows[1][0].center()
        self.b.mouseMoveEvent(mouse(QEvent.MouseMove, row, self.b.pos(), Qt.NoButton))
        self.b.update()
        self.time.run(0.6, self.screen)
        self.assertEqual(len(self.morphs), 1)
        self.b.set_agent_state("idle")
        self.b.set_agent_feed(None)

    def test_the_window_and_the_circles_stay_where_they_are(self):
        for below in (False, True):
            b = self.b if not below else self.button(below=True)
            rows = [session("eshop"), session("faktury"), session("web")]
            place = b.button_pos()
            b.set_sessions(rows + [session("sklad")])  # the first one makes room for three rows, then nothing moves
            self.time.run(0.5, lambda: self.screen(b))
            moved = []
            with mock.patch.object(b, "setGeometry", lambda *a: moved.append(a)):
                for now in (rows, rows + [session("a"), session("b")], rows[:1], rows + [session("sklad")], rows):
                    b.set_sessions(list(now))
                    self.time.run(0.1, lambda: self.screen(b))
                    self.assertEqual(b.button_pos(), place)
                self.time.run(0.6, lambda: self.screen(b))
            self.assertEqual(moved, [])
            self.assertEqual(b.bubble_anchor()[0].center().y(), place.y() + b._side // 2 - 1)
            self.assertEqual(self.screen(b), self.whole(b))
            if below:
                b.hide()
                b.close()

    def test_the_spare_room_is_see_through(self):
        """Windows gives the clicks on pixels that aren't there to the window underneath (checked on Windows with
        WindowFromPoint): there must be nothing in the room, not even a trace."""
        for below in (False, True):
            b = self.button(below)
            b.set_sessions([session("eshop"), session("faktury")])
            self.time.run(0.6, lambda: self.screen(b))
            b.set_sessions([session("eshop")])
            seen = []

            def look():
                image = self.screen(b)
                y = image.height() - b._slack // 2 if below else b._slack // 2
                seen.append(max(image.pixelColor(x, y).alpha() for x in range(0, image.width(), 7)))
            self.time.run(0.6, look)
            self.assertEqual(b._slack, 2 * b.ROW_H)
            self.assertEqual(max(seen), 0)
            b.hide()
            b.close()

    def test_the_room_ends_at_the_screens_edge(self):
        """Reaching far onto a monitor above with another scaling, Windows would count the window to that one."""
        need = self.b._btn_off.y() - self.b._slack
        self.b.place_button(QPoint(600, need + 20))
        self.b.set_sessions([session("eshop"), session("faktury"), session("web"), session("sklad")])
        self.time.run(0.6, self.screen)
        self.assertEqual(self.b._slack, 20 - self.b.ROW_H)
        self.assertEqual(self.b.pos().y(), 0)
        self.b.place_button(QPoint(600, 600))
        self.b.set_sessions([session("eshop"), session("faktury")])
        self.time.run(0.6, self.screen)
        self.assertEqual(self.b._slack, 2 + 2 * self.b.ROW_H)
        grip, origin = self.b._speaker_center(), self.b.pos()  # dragged up until only 5 px of the room are left
        up = QPoint(0, 5 - self.b._slack - origin.y())
        self.b.mousePressEvent(mouse(QEvent.MouseButtonPress, grip, origin))
        self.b.mouseMoveEvent(mouse(QEvent.MouseMove, grip + QPointF(up), origin))
        self.b.mouseReleaseEvent(mouse(QEvent.MouseButtonRelease, grip + QPointF(up), origin))
        self.assertEqual((self.b._slack, self.b.pos().y(), self.b.button_pos().y()), (5, 0, 600 + up.y()))

    def stripe(self, image: QImage, name: str, b) -> int | None:
        """Where the session's row is painted now: the middle of what's seen of its folder's colour at the panel's
        left edge."""
        hue, x = QColor(colors.accent(FOLDERS[name])), round(b._panel.left() + 5)
        rows = [y for y in range(image.height()) if (c := image.pixelColor(x, y)).alpha() > 200 and max(
            abs(c.red() - hue.red()), abs(c.green() - hue.green()), abs(c.blue() - hue.blue())) < 12]
        return rows[len(rows) // 2] if rows else None

    def test_a_click_goes_to_what_is_painted_there(self):
        for below in (False, True):
            b = self.button(below)
            clicked, hits, moved = [], [0], []
            b.session_clicked.connect(clicked.append)
            rows = {name: session(name) for name in ("eshop", "faktury", "web", "sklad")}

            def click_all():
                image = self.screen(b)
                for name in names:
                    y = self.stripe(image, name, b)
                    if y is None:  # (not there yet)
                        continue
                    at = QPointF(120, y + 0.5)
                    moved.append(abs(y - next(r for r, s in b._session_rows if s.id == name).center().y()) > 3)
                    clicked.clear()
                    b.mousePressEvent(mouse(QEvent.MouseButtonPress, at, b.pos()))
                    b.mouseReleaseEvent(mouse(QEvent.MouseButtonRelease, at, b.pos()))
                    self.assertEqual(clicked, [name], (below, name, y))
                    self.assertEqual(b._zone_at(b._at(at)), f"row:{name}")
                    hits[0] += 1
            for names in (("eshop", "sklad", "faktury", "web"), ("faktury", "web"), ("web", "faktury", "eshop")):
                b.set_sessions([rows[n] for n in names])
                self.time.run(0.5, click_all)
            self.assertGreater(hits[0], 150)
            self.assertTrue(any(moved))  # (there were frames where the row wasn't where it was going to be)
            b.hide()
            b.close()

    def test_a_row_that_is_going_takes_no_click(self):
        b, clicked = self.b, []
        b.session_clicked.connect(clicked.append)
        y = self.stripe(self.screen(), "eshop", b)
        b.set_sessions([session("faktury"), session("web")])
        self.time.run(0.03, self.screen)
        self.assertEqual(self.stripe(self.screen(), "eshop", b) is None, False)  # still seen, just paler
        at = QPointF(120, y)
        b.mousePressEvent(mouse(QEvent.MouseButtonPress, at, b.pos()))
        b.mouseReleaseEvent(mouse(QEvent.MouseButtonRelease, at, b.pos()))
        self.assertEqual((clicked, b._zone_at(b._at(at))), ([], ""))

    def test_the_chips_and_the_mic_take_clicks_meanwhile(self):
        got = []
        self.b.notes_clicked.connect(lambda: got.append("notes"))
        self.b.pressed.connect(lambda: got.append("pressed"))
        self.b.released.connect(lambda: got.append("released"))
        self.b.set_sessions([session("web")])
        self.time.run(0.08, self.screen)
        self.assertIsNotNone(self.b._morph)
        painted = self.strip(self.b._notes_center())
        self.assertGreater(abs(painted.y() - self.b._notes_center().y()), 5)  # still on its way down
        for at in (painted, self.b._button_center()):
            self.b.mousePressEvent(mouse(QEvent.MouseButtonPress, at, self.b.pos()))
            self.b.mouseReleaseEvent(mouse(QEvent.MouseButtonRelease, at, self.b.pos()))
        self.assertEqual(got, ["notes", "pressed", "released"])

    def test_a_click_on_the_agents_answer_without_a_message(self):
        """The agent answered and sent nothing (send is None then, not missing): nothing to click, no error."""
        self.b.session_clicked.connect(lambda which: self.fail(which))
        self.b.set_agent_feed({"you": "Co dělá web?", "reply": "Pracuje na ceníku.", "send": None})
        self.time.run(0.6, self.screen)
        at = self.b._feed_rect.center()
        self.assertFalse(self.b._feed_rect.isEmpty())
        self.b.mousePressEvent(mouse(QEvent.MouseButtonPress, at, self.b.pos()))
        self.b.mouseReleaseEvent(mouse(QEvent.MouseButtonRelease, at, self.b.pos()))

    def test_dragged_while_the_panel_changes(self):
        """The circles stay under the mouse, whatever rows come and go meanwhile."""
        b, start = self.b, self.b.button_pos()
        b.set_sessions([session("web")])
        self.time.run(0.05, self.screen)
        self.assertIsNotNone(b._morph)
        grip, origin = b._speaker_center(), b.pos()
        b.mousePressEvent(mouse(QEvent.MouseButtonPress, grip, origin))
        for i, rows in enumerate((1, 1, 4, 4, 9, 2)):  # (nine rows: more than the spare room holds)
            b.set_sessions([session(n) for n in ("web", "eshop", "faktury", "sklad", "e", "f", "g", "h", "i")[:rows]])
            step = QPoint(-20 * (i + 1), -8 * (i + 1))
            b.mouseMoveEvent(mouse(QEvent.MouseMove, grip + QPointF(step), origin))
            self.assertEqual(b.button_pos(), start + step)
            self.time.run(0.05, self.screen)
        moved = []
        b.moved.connect(moved.append)
        b.mouseReleaseEvent(mouse(QEvent.MouseButtonRelease, grip + QPointF(step), origin))
        self.assertEqual(moved, [start + step])
        self.time.run(0.6, self.screen)
        self.assertEqual(self.screen(), self.whole())

    def test_folded_and_unfolded_in_the_middle_of_one(self):
        self.b.set_sessions([session("web"), session("sklad")])
        self.time.run(0.08, self.screen)
        self.assertIsNotNone(self.b._morph)
        seen, place = self.screen(), self.b.button_pos()
        self.b.set_collapsed(True, animate=True)
        self.assertEqual(self.b._fx._shot.toImage().convertToFormat(seen.format()), seen)  # from what was there
        self.b._fx.finished.emit()
        self.assertEqual((self.b._morph, self.b._slack, self.b.size()), (None, 0, QSize(self.b._side, self.b._side)))
        self.b.set_sessions([session("eshop")])  # changed while it's folded: nothing to come out of
        self.morphs.clear()
        self.b.set_collapsed(False, animate=True)
        shot = self.b._fx._shot.toImage()
        self.b._fx.finished.emit()
        self.time.run(0.3, self.screen)
        self.assertEqual((self.morphs, self.b.button_pos()), ([], place))
        self.assertEqual(self.screen(), self.whole())
        self.assertEqual(shot.convertToFormat(seen.format()), self.whole())

    def test_another_scaling_hidden_and_the_limits_switched_off(self):
        self.b.devicePixelRatioF = lambda: 1.5  # dropped on a monitor with 150 %: painted anew, nothing has changed
        self.b.update()
        self.screen()
        self.assertEqual((self.morphs, self.b._layer.devicePixelRatio()), ([], 1.5))
        del self.b.devicePixelRatioF
        self.b.update()
        self.screen()
        self.b.set_sessions([session("web")])
        self.time.run(0.05, self.screen)
        self.b.hide()  # in the middle of a change
        self.assertEqual((self.b._morph, self.b._timer.isActive()), (None, False))
        self.b.set_sessions([session("eshop"), session("web")])
        self.b.show()
        self.assertEqual(self.screen(), self.whole())
        self.assertEqual(len(self.morphs), 1)
        self.b.set_usage(usage(80.0), None)
        self.time.run(0.05, self.screen)
        self.b.set_sessions([])
        self.b.set_usage_visible(False)
        self.assertEqual((self.b._morph, self.b.size()), (None, QSize(self.b._slot + self.b._side, self.b._side)))
        self.time.run(0.3, self.screen)
        self.assertEqual(self.screen(), self.whole())
        self.assertFalse(self.b._timer.isActive())


class Still(Base):
    """Nothing runs when nothing moves, and nothing adds up."""

    def test_the_light_under_the_mouse_comes_and_goes(self):
        for zone in (self.b._new_center(), self.b._session_rows[1][0].center(), self.b._speaker_center(),
                     self.b._dots()[1][1]):
            dark = self.screen()
            self.b.mouseMoveEvent(mouse(QEvent.MouseMove, zone, self.b.pos(), Qt.NoButton))
            self.time.run(0.3, self.screen)
            self.assertNotEqual(self.screen(), dark)
            self.assertFalse(self.b._timer.isActive())
            self.b.leaveEvent(QEvent(QEvent.Leave))
            self.time.run(0.4, self.screen)
            self.assertEqual(self.screen(), dark)
            self.assertEqual((self.b._glow, self.b._timer.isActive(), self.morphs), ({}, False, []))

    def test_windows_effects_off_everything_switches_at_once(self):
        self.effects = False
        b, chip = self.b, self.chip
        for change in (lambda: b.set_sessions([session("web")]), lambda: b.set_usage(usage(5.0), None),
                       lambda: b.mouseMoveEvent(mouse(QEvent.MouseMove, b._new_center(), b.pos(), Qt.NoButton)),
                       lambda: b.leaveEvent(QEvent(QEvent.Leave)), lambda: b.set_state("error"),
                       lambda: b.set_agent_feed({"you": "Ahoj", "reply": "Ahoj.", "send": None}),
                       lambda: b.set_agent_feed(None), lambda: b.set_state("idle"),
                       lambda: b.set_collapsed(True, animate=True), lambda: b.set_collapsed(False, animate=True)):
            change()
            self.assertEqual(self.screen(), self.whole())
            self.assertEqual((motion._clock._tickers, b._slack, b._fx), ([], 0, None))
        self.assertEqual((self.morphs, b._glow), ([], {}))
        for state in ("recording", "busy", "idle"):  # (these turn and breathe as they always did)
            b.set_state(state)
            self.assertEqual(self.disc().getRgb(), ui.mic_colors(state)[0].getRgb())
            self.assertEqual(b._timer.isActive(), state != "idle")
        b.set_status("Přepisuji…")
        self.time.run(0.5)
        self.assertTrue(chip.isVisible())
        self.assertEqual((chip._said, chip._width.moving, chip.windowOpacity()), ("Přepisuji…", False, 1.0))
        b.set_status("Claude kontroluje přepis…")
        self.assertEqual((chip._said, chip._words.moving), ("Claude kontroluje přepis…", False))
        b.set_status("")
        b.landed()
        self.assertEqual((chip.isVisible(), motion._clock._tickers), (False, []))
        self.assertIsNone(b.status_handover())

    def test_a_working_session_costs_less_while_it_is_faded(self):
        """The screwdrivers turn for hours: faded every other frame, just as fast."""
        b = self.b
        b.set_sessions([session("eshop", "working")])
        b._wake()
        self.assertEqual(b._work_timer.interval(), b.WORK_MS)
        b._work_phase = 0.0
        b._work_tick()
        step = b._work_phase
        b._fade_out()
        self.assertEqual(b._work_timer.interval(), 2 * b.WORK_MS)
        b._work_tick()
        self.assertAlmostEqual(b._work_phase, 3 * step)
        b._wake()
        self.assertEqual(b._work_timer.interval(), b.WORK_MS)
        b._fade.stop()
        b._work_timer.stop()

    def test_words_that_fail_to_paint_stay_away(self):
        self.b.set_state("busy")
        self.b.set_status("Přepisuji…")
        self.time.run(0.6)
        self.assertTrue(self.chip.isVisible())
        with mock.patch.object(self.chip, "_change_words", side_effect=RuntimeError("písmo")), \
                self.assertLogs(motion.log, "ERROR") as logged:
            self.time.run(3.0)
        self.assertEqual((len(logged.records), self.chip.isVisible()), (1, False))
        self.b.set_status("")
        self.b.set_state("idle")
        self.time.run(0.5)

    def test_a_frame_that_fails_ends_where_it_was_going(self):
        """And isn't tried again 60 times a second."""
        self.b._level_source = mock.Mock(side_effect=RuntimeError("mikrofon je pryč"))
        self.b.set_state("recording")
        with self.assertLogs(motion.log, "ERROR") as logged:
            self.time.run(0.5)
        self.assertEqual(len(logged.records), 1)
        self.assertEqual(self.disc().getRgb(), ui.mic_colors("recording")[0].getRgb())
        self.b.set_state("idle")
        self.time.run(0.5)
        self.assertEqual(self.disc().getRgb(), ui.mic_colors("idle")[0].getRgb())
        self.assertEqual(motion._clock._tickers, [])


class Field:
    """The window the text goes into."""

    def __init__(self):
        self.text, self.window, self.takes = "", 5, True

    def insert(self, text, mode):
        if self.takes is None:
            raise OSError("nejde to")
        self.text += text if self.takes else ""
        return self.takes

    def to_clipboard(self, text):
        self.clipboard = text

    def when_keys_up(self, done, exclude=0, timeout=3):
        done(True)

    def press(self, key, after_text="", on_skipped=None):
        pass


class Microphone:
    noise, peak, voiced_s, got_signal = 5.0, 900.0, 1.0, True

    def __init__(self):
        self.active = self.live = False

    def start(self):
        self.active = True

    def stop(self):
        self.active = self.live = False
        return np.full(16000, 3000, np.int16)

    def pop_pieces(self):
        return []


class Timer:
    def __init__(self):
        self.on = False

    def isActive(self):
        return self.on

    def start(self, *_):
        self.on = True

    def stop(self):
        self.on = False


class Orbit:
    """main.Dictation's way from the key to the window, with the real button and bubbles."""

    def __init__(self, button, field):
        self.button, self.field, self.inserter, self.recorder = button, field, field, Microphone()
        self.cfg = {"ptt": {"kind": "mouse", "code": 6}, "trailing_space": True, "insert_mode": "type",
                    "voice_commands": True, "learn_vocabulary": False, "replacements": [], "check_first": True,
                    "vocabulary": "", "sounds": False, "muted": True, "voice_edit": False, "duck_audio": "keep",
                    "show_usage": False, "keep_recordings": False, "model": "x", "name": "", "about": ""}
        self.trail, self.history = editing.Trail(), history.History(persist=False)
        self.ptt = SimpleNamespace(watch_clicks=lambda on: None)
        self.live_timer, self.stop_timer, self.listen_timer, self.watch_timer = Timer(), Timer(), Timer(), Timer()
        self.ducker = SimpleNamespace(duck=lambda *a: None, restore=lambda: None)
        self.agent = SimpleNamespace(start=lambda: None)
        self.tracker = SimpleNamespace(sessions={})
        self.claude = SimpleNamespace(connected=False)
        self.tray = SimpleNamespace(setIcon=lambda i: None, setToolTip=lambda t: None)
        self.icons = self.edit_icons = {state: None for state in ui.COLORS}
        self.hint_action = SimpleNamespace(setText=lambda t: None)
        self.server_state, self.take, self.usage, self.bubble = "ready", None, None, None
        self.pending = self._edit_pending = self._rewriting = 0
        self.second_opinion = self._confirm = self.history_window = None
        self._held_takes, self._agent_state, self._watching, self._hands_free = [], "idle", False, False
        self.submitted = []

    def _submit(self, fn, *args):
        self.submitted.append(fn)

    def _stop_speech(self):
        pass

    def _start_check(self, take):
        pass

    def _maybe_learn(self, force=False):
        pass

    def _follow_pointer(self):
        pass

    def _agent_rest(self):
        return "idle"

    def _transcribe_piece(self, *a):
        pass

    def _finish_take(self, *a):
        pass

    # what happens

    def key(self, for_agent=False):
        self.start_recording(for_agent)
        self.recorder.live = True
        self._mic_live()

    def let_go(self, for_agent=False):
        self.stop_recording(for_agent)

    def closed(self) -> main.Take:
        """TAIL_MS later: the microphone closes."""
        take = self.take
        self._finish_recording()
        return take

    def said(self, take, text, **more):
        take.raw_text = take.text = text
        take.command = editing.command(text)
        for name, value in more.items():
            setattr(take, name, value)
        self._dictated(take)


for _name in ("start_recording", "_mic_live", "stop_recording", "cancel_recording", "_drop_recording", "_check_edit",
              "_finish_recording", "_queue_piece", "_dictated", "_wants_precheck", "_deliver", "_insert_text",
              "_put_text", "_typed", "_remember", "_redictated", "_history_changed", "_ptt_key", "_press",
              "_run_command", "_take_back", "_paste_last", "_insert_entry", "_prechecked", "_release_held", "_asking",
              "_tell_fixed", "_checked", "_retype", "_revert_check", "_release_key", "refresh", "_notify",
              "_bubble_closed", "UNDO_WHY"):
    setattr(Orbit, _name, getattr(main.Dictation, _name))


class Handoff(Base):
    """From the key's release to the text in the window."""

    def setUp(self):
        super().setUp()
        self.field = Field()
        self.d = Orbit(self.b, self.field)
        ins = main.inserter
        for target, name, value in (
                (ins, "foreground", lambda: self.field.window), (ins, "same_window", lambda a, b: a == b),
                (ins, "runs_as_admin", lambda w: False), (ins, "is_terminal", lambda w: False),
                (ins, "own_window", lambda w: False), (ins, "is_shell", lambda w: False),
                (ins, "app_name", lambda w: "notepad"), (ins, "edit_held", lambda key: False),
                (ins, "delete_back", self.delete_back), (main.winutil, "on_user_desktop", lambda: True),
                (main.winutil, "accepts_notifications", lambda: True), (main.winutil, "play", lambda kind: None)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def close(self):
        if self.d.bubble:
            self.d.bubble.close()
        super().close()

    def delete_back(self, count):
        self.field.text = self.field.text[:-count]
        return True

    def dictate(self) -> main.Take:
        """Said and the microphone closed (250 ms after the key)."""
        self.d.key()
        self.time.run(1.0)
        self.d.let_go()
        self.time.run(0.25)
        return self.d.closed()

    def ticks(self) -> bool:
        return self.chip.isVisible() and self.chip._check.target == 1.0

    def test_four_timings(self):
        """How much of the words there is goes by how long it takes: 0.3 and 0.6 s none, a second the orbit alone,
        1.8 s the words; then the check mark, and it's all gone 0.9 s after the text."""
        for lands, asks, orbit, words in ((0.3, None, False, set()), (0.6, None, False, set()),
                                          (1.0, None, True, set()),
                                          (1.8, 1.3, True, {"Přepisuji…", "Claude kontroluje přepis…"})):
            take, seen, shown = self.dictate(), set(), []

            def look():
                shown.append(self.chip.isVisible())
                if self.chip.isVisible() and self.chip._said and self.chip._words_look()[0] > 0.5:
                    seen.add(self.chip._said)
            if asks:
                self.time.run(asks - 0.25, look)
                take.prechecking = True
                self.d._held_takes.append(take)
                self.d._asking(take)
                self.time.run(lands - asks, look)
                take.text = take.raw_text = "Ahoj."
                self.d._prechecked(take, {"agree": True})
            else:
                self.time.run(lands - 0.25, look)
                self.d.said(take, "Ahoj.")
            self.assertEqual((any(shown), seen), (orbit, words), lands)
            self.assertEqual(self.field.text[-6:], "Ahoj. ")
            self.assertEqual(self.ticks(), orbit, lands)
            self.time.run(0.2)
            self.assertEqual(self.disc().getRgb(), ui.mic_colors("idle")[0].getRgb())
            self.time.run(0.72)
            self.assertFalse(self.chip.isVisible())
            self.assertEqual(motion._clock._tickers, [])

    def test_words_that_only_just_come_do_not_light_up_to_go(self):
        take = self.dictate()
        self.time.run(0.45 + self.chip.ORBIT_S + 0.08)
        self.assertEqual(self.chip._said, "Přepisuji…")
        before = self.chip._words_look()[0]
        self.assertLess(before, 0.3)
        self.d.said(take, "Ahoj.")
        self.assertAlmostEqual(self.chip._before_look[0], before)
        self.time.run(1.0)

    def busy(self) -> main.Take:
        """A dictation being transcribed for long enough that its words are there."""
        take = self.dictate()
        self.time.run(1.6)
        self.assertEqual(self.chip._said, "Přepisuji…")
        return take

    def test_no_check_mark_when_the_text_did_not_go_in(self):
        """Nor for a command, an edit, or a text from the history: nothing of theirs says "the dictation is in"."""
        d, field = self.d, self.field

        def elsewhere(take):
            field.window = 6
            d.said(take, "Do jiného okna.")

        def refused(take):
            field.takes = False
            d.said(take, "Klávesy neprošly.")

        def failed(take):
            field.takes = None
            d.said(take, "Spadlo to.")

        def edited(take):
            take.edit, take.target = True, 6
            d._edit_pending += 1
            d._edit_ready = lambda take: None
            d.said(take, "Napiš to formálněji.")
        for case in (elsewhere, refused, failed, lambda take: d.said(take, "Smaž to."),
                     lambda take: d.said(take, "Vlož to znovu."), lambda take: d.said(take, ""), edited):
            field.window, field.takes, field.text = 5, True, ""
            first = self.busy()
            d.said(first, "Ahoj.")
            self.time.run(1.0)
            take = self.busy()
            case(take)
            self.assertFalse(self.ticks(), case)
            self.time.run(0.4, lambda: self.assertFalse(self.ticks()))
            self.assertFalse(self.chip.isVisible())
            field.window, field.takes = 5, True
            d.refresh()  # and not later either
            self.assertFalse(self.ticks())
            if d.bubble:
                d.bubble.close()

    def test_nor_for_the_agent_or_a_cancelled_recording(self):
        d = self.d
        d.key(for_agent=True)
        self.time.run(1.0)
        d.let_go(for_agent=True)
        self.time.run(0.25)
        d.closed()
        self.time.run(1.0)
        d._agent_state = "idle"
        d.refresh()
        self.time.run(0.5, lambda: self.assertFalse(self.chip.isVisible()))
        d.key()
        self.time.run(0.5)
        d.cancel_recording()
        self.time.run(1.0, lambda: self.assertFalse(self.chip.isVisible()))
        self.assertEqual(self.disc().getRgb(), ui.mic_colors("idle")[0].getRgb())
        take = self.busy()  # a text pasted from the history while this one is still transcribed
        d.history.add("Dřívější diktát.", raw="Dřívější diktát.", app="notepad", outcome=history.INSERTED)
        d._paste_last(target=5)
        d.refresh()
        self.assertFalse(self.ticks())
        self.assertTrue(self.chip.isVisible())
        d.said(take, "Ahoj.")
        self.assertTrue(self.ticks())
        self.time.run(1.0)

    def test_several_in_a_row(self):
        d = self.d
        one = self.busy()
        d.key()  # the next one is said while the first is transcribed: red, the words go
        self.assertEqual(self.b._state, "recording")
        self.time.run(0.3)
        self.assertFalse(self.chip.isVisible())
        d.said(one, "První.")  # its text lands meanwhile: nothing green next to the red
        self.time.run(0.1, lambda: self.assertFalse(self.chip.isVisible()))
        self.assertTrue(red(self.disc()))
        d.let_go()
        self.time.run(0.25)
        two = d.closed()
        d.key()
        self.time.run(0.5)
        d.let_go()
        self.time.run(0.25)
        three = d.closed()  # two and three wait
        self.time.run(1.2)
        d.said(two, "Druhý.")
        self.assertEqual((self.b._state, self.ticks()), ("busy", False))  # one of them is still on its way
        self.assertTrue(self.chip.isVisible())
        d.said(three, "Třetí.")
        self.assertTrue(self.ticks())
        self.time.run(0.1)
        d.key()  # said again while the check mark is there: it doesn't stay next to the red
        self.assertEqual(self.chip._there.target, 0.0)
        self.time.run(0.25)
        self.assertFalse(self.chip.isVisible())
        d.cancel_recording()
        self.assertEqual(self.field.text, "První. Druhý. Třetí. ")
        self.time.run(1.0)
        self.assertEqual(motion._clock._tickers, [])

    def test_the_key_again_before_the_microphone_closed(self):
        d = self.d
        d.key()
        self.time.run(0.5)
        d.let_go()
        self.time.run(0.1)
        self.assertTrue(self.b._letting_go)
        d.key()
        self.assertFalse(self.b._letting_go)
        self.assertFalse(d.stop_timer.isActive())
        d.cancel_recording()
        self.time.run(0.5)

    def test_late_and_fixed_afterwards(self):
        """Claude took too long: the text goes in as Whisper wrote it (check mark), its fix comes with a bubble."""
        take = self.busy()
        take.late = True
        self.d.said(take, "Otehři to.")
        self.assertTrue(self.ticks())
        self.time.run(1.5)
        self.assertFalse(self.chip.isVisible())
        self.d._checked(take, {"text": "Otehři to.", "fixed": "Otevři to.", "second": "", "seconds": 9.0})
        self.assertEqual(self.field.text, "Otevři to. ")
        self.assertIsNotNone(self.d.bubble)
        self.time.run(1.0)
        self.assertFalse(self.chip.isVisible())

    def test_a_fixed_text_opens_its_bubble_out_of_the_words(self):
        take = self.busy()
        pill = self.chip._pill().translated(QPointF(self.chip.pos()))
        self.d.said(take, "Pushni to.", unchecked="Pouští to.")
        bubble = self.d.bubble
        self.assertFalse(self.chip.isVisible())
        now = bubble._card_now().translated(QPointF(bubble.pos()))
        self.assertLess(abs(now.width() - pill.width()) + abs(now.x() - pill.x()) + abs(now.y() - pill.y()), 1)
        self.assertEqual((bubble.windowOpacity(), bubble.isVisible()), (1.0, True))
        self.time.run(0.6)
        self.assertEqual(bubble._card_now(), bubble._card())
        self.assertIsNone(bubble._from)
        opened = self.screen(bubble)
        plain = ui.Bubble("done", "Kontrola přepisu", "x")  # the same card painted without coming out of anything
        plain._title, plain._lines, plain._card_h = bubble._title, bubble._lines, bubble._card_h
        plain._tail, plain._tail_y = bubble._tail, bubble._tail_y
        plain.setFixedSize(bubble.size())
        self.assertEqual(plain.grab().toImage().convertToFormat(opened.format()), opened)
        plain.close()
        self.d._notify("Relace skončila.", title="Jiná", kind="done")  # the next one opens out of this one
        self.assertIsNot(self.d.bubble, bubble)
        self.assertFalse(bubble.isVisible())
        self.assertIsNotNone(self.d.bubble._from)
        self.time.run(0.6)

    def test_a_bubble_that_took_the_words_gives_them_back_while_it_is_busy(self):
        self.busy()
        self.d._notify("Relace skončila.", title="Jiná", kind="done")
        self.assertFalse(self.chip.isVisible())
        self.time.run(1.2)
        self.assertTrue(self.chip.isVisible())  # under the bubble, there when it goes
        self.d.pending = 0
        self.d.refresh()
        self.time.run(0.5)

    def test_a_failure_while_painting_never_costs_the_text(self):
        d, boom = self.d, RuntimeError("malování")

        def broken(*a, **k):
            raise boom
        hook = mock.patch.object(sys, "excepthook", lambda *a: None)  # (paintEvent's own errors end up there)
        hook.start()
        self.addCleanup(hook.stop)
        for owner, name in ((self.b, "_paint_panel"), (self.b, "_paint_mic"), (self.b, "set_state"),
                            (self.b, "landed"), (self.b, "set_status"), (self.chip, "tick_off"),
                            (self.b, "status_handover"), (self.chip, "handover")):
            self.field.text = ""
            one, two = self.busy(), None
            d.key()
            self.time.run(0.3)
            d.let_go()
            self.time.run(0.25)
            two = d.closed()
            one.prechecking, one.text, one.raw_text, one.unchecked = True, "První.", "První.", "Prví."
            two.text = two.raw_text = "Druhý."
            d._held_takes = [one, two]
            with mock.patch.object(owner, name, broken), self.capture():
                self.b.set_sessions([session("web", "working")])
                try:
                    d._prechecked(one, {"agree": True})
                except RuntimeError:  # (after everything is in: the last refresh)
                    pass
                self.app.processEvents()
            self.assertEqual((self.field.text, d._held_takes, d.pending), ("První. Druhý. ", [], 0), name)
            self.b.set_sessions([session("eshop")])
            d.refresh()
            self.b.update()
            self.time.run(1.0, self.screen)
            self.b._work_timer.stop()
            self.assertEqual(self.screen(), self.whole(), name)
        with mock.patch.object(self.b, "set_state", broken):  # nor when it's just been said
            d.recorder.active, d.take = True, main.Take("")
            d.submitted.clear()
            with self.assertRaises(RuntimeError):
                d._finish_recording()
            self.assertIn(d._finish_take, d.submitted)
        d.pending = 0
        d.refresh()
        self.time.run(0.5)

    def capture(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        return mock.MagicMock(__enter__=lambda s: s, __exit__=lambda s, *a: logging.disable(logging.NOTSET))

    def test_hundreds_of_dictations_leave_nothing_behind(self):
        def left():
            self.app.processEvents()
            self.app.sendPostedEvents(None, QEvent.DeferredDelete)
            gc.collect()
            kinds = [type(o) for o in gc.get_objects()]
            return (len(QApplication.topLevelWidgets()), kinds.count(ui.Bubble), kinds.count(ui.Handover),
                    kinds.count(motion.PanelMorph), len(self.b.children()), len(self.b._glow),
                    len(motion._clock._tickers))
        others, counts = left(), []  # (other tests' windows)
        for i in range(240):
            take = self.dictate()
            self.time.run((0.05, 0.35, 0.75, 1.55)[i % 4], frame=0.05)
            more = {"unchecked": "Pouští to."} if i % 3 == 0 else {}
            self.d.said(take, "Pushni to.", **more)
            self.b.set_sessions([session("web", id_state) for id_state in ("working", "done")[: 1 + i % 2]])
            self.b._set_hot(f"row:{i}" if i % 2 else "")
            self.time.run(0.1, frame=0.05)
            if i % 10 == 9:
                self.screen()
                self.time.run(1.2, frame=0.05)
            self.morphs.clear()
            if i % 80 == 79:
                self.b._set_hot("")
                self.b._work_timer.stop()
                self.time.run(1.5, self.app.processEvents, frame=0.05)
                self.morphs.clear()
                counts.append(left())
        self.assertEqual(counts[1:], counts[:-1])
        self.assertEqual(counts[-1][1:4], (others[1] + 1, others[2], others[3]))  # (the last bubble is still up)
        self.assertEqual(counts[-1][-2:], (0, 0))
        self.assertFalse(motion._clock._timer.isActive())
        self.assertFalse(self.b._timer.isActive())
        self.assertEqual(self.field.text, "Pushni to. " * 240)


if __name__ == "__main__":
    unittest.main()
