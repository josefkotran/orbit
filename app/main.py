import faulthandler
import logging
import os
import re
import sys
import threading
import time
import unicodedata
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

import numpy as np
from PySide6.QtCore import QObject, QPoint, QtMsgType, QTimer, QUrl, Signal, qInstallMessageHandler
from PySide6.QtGui import QAction, QDesktopServices, QGuiApplication
from PySide6.QtTextToSpeech import QTextToSpeech
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon, QWidgetAction

from . import (agent, artifacts, autopilot, bland, canary, check, claude_cli, claude_settings, claude_setup,
               claude_usage, colors, config, downloads, ducking, editing, favorites, history, hotkey, inserter,
               learning, models, pastsessions, paths, rewrite, sessions, shells, tasks, theme, vocab, voice, winutil)
from .autopilotview import AutopilotWindow, money
from .favoritesview import FavoritesDialog, NewRepoDialog
from .historyview import HistoryWindow
from .inserter import Inserter
from .notebook import Notebook
from .pastsessionsview import SessionHistory
from .onboarding import CANCELLED, ClaudeConnection, Downloads, Wizard
from .recorder import Recorder, input_devices, is_bluetooth_handsfree, is_silent, trim_tail
from .ui import (ADD_GLYPH, CHOOSE_GLYPH, Bubble, FloatingButton, FolderMenu, ModelPicker, SettingsDialog,
                 color_icon, export_vocabulary, fill_color_menu, import_vocabulary, message_box, mic_icon)
from .version import VERSION
from .whisper_server import (SAMPLE_RATE, WhisperServer, apply_replacements, apply_voice_commands, build_prompt,
                             clean_text, terminal_command, to_wav)

log = logging.getLogger("orbit")

TAIL_MS = 250  # keep recording a moment after release – people let go while finishing the last word
KEEP_RECORDINGS = history.MAX_ITEMS  # as many as the history (~250 MB): its entries play them, and they're the
# material for measuring the recognition on the user's own voice (and one day for tuning Whisper to it)
LIVE_FALLBACK_MS = 600  # if the mic sends only exact zeros (e.g. muted), start anyway after this
STATUS_REFRESH_MS = 5_000  # the sessions' limits files (local, cheap); the OAuth endpoint: claude_usage.combined
RELEASE_CHECK_MS = 30 * 60_000  # is there a newer Claude Code (an HTTP request and claude --version)
SESSION_POLL_MS = 1000
ON_TOP_CHECK_MS = 1000  # is the button still in front of other programs' windows (_keep_button_on_top)
NOTIFY_TURN_S = 20  # a finished turn is announced only if Claude worked at least this long (else Pepa watched it)
FORECAST_WARN = timedelta(minutes=60)  # warn when the 5-hour limit runs out sooner than this at the current pace
# The end of the previous piece goes into the prompt. Whisper keeps the last 224 prompt tokens: with a full vocabulary
# (300 characters, ~123 tokens) and the sentence before it (~40) there's room for ~60 more, 150 characters were ~65
# and cut off the start of the prompt (counted with Whisper's tokenizer, 24 Oct).
CONTEXT_CHARS = 100
CLICK_S = 0.35  # the agent's button let go sooner than this = a click: it listens until Pepa stops talking
LISTEN_MAX_MS = 30_000  # hands-free listening ends after this at the latest
CONFIRM_TIMEOUT_MS = 120_000  # a message for a session that Pepa doesn't confirm within this isn't sent
CONFIRM_MAX_CHARS = 500  # longer messages aren't confirmed by voice: the agent has to shorten them
CONFIRM_SEEN_S = 1.0  # a recording started this long after the question showed up in the panel answers it
FEED_KEEP_MS = 90_000  # the agent's part of the panel goes away after this long without anything new
AGENT_IDLE_CHECK_MS = 60_000  # how often a long-idle agent process is ended (agent.VoiceAgent.stop_if_idle)
MAX_RECORDING_S = 300  # a recording ends after this at the latest (a key-up the hook never saw)
WATCH_MS = 1000  # how often a running recording is checked (the key's release, the secure desktop, its length)
SILENT_TELL_S = 1.5  # a recording this long that had nothing in it gets a bubble saying why
# This long into a recording without one block above the mic's noise, not even the start beep (Pepa's mic hears it
# 0.12 s after the start in every recording kept): the mic is deaf. Said while the key is still held, so a mic muted
# on itself costs a few seconds of talking, not the whole dictation.
DEAF_WARN_S = 2.0
REDICTATE_S = 60  # a dictation this soon after "Smaž to", into the same window, probably says the deleted one right
REDICTATE_SIMILAR = 0.5  # ... when it's at least this alike (editing.similar): its differences are corrections
CHECK_SECOND_WAIT_S = 10  # the check waits for the second recognizer's text this long after release, at most
CHECK_SEND_WAIT_MS = 12_000  # "Odešli" with the check on: Enter waits for its fix, this long at most
# The check before the text goes in (check_first): Claude's fix is waited for this long after the recognizers are
# done (its median is 0.8 s, one answer in ten takes over 1.9 s); later the text goes in as Whisper wrote it and the
# fix follows in the window
PRECHECK_WAIT_S = 4
RENEW_RETRY_MS = 10_000  # Whisper's server should be started again, but is in use: another look after this


class Take:
    """One push-to-talk recording. With live transcription it arrives in pieces cut at pauses, which are
    transcribed while the user keeps talking; the text is inserted once, after release."""

    def __init__(self, prompt: str, for_agent: bool = False):
        self.prompt = prompt
        self.agent = for_agent  # said to the voice agent, not typed into a window
        self.audio: list[np.ndarray] = []
        self.raw: list[str] = []
        self.texts: list[str] = []
        self.spoken = False  # at least one piece wasn't silence
        self.cancelled = False
        self.error: str | None = None
        # time.perf_counter() on its way to the window, for the log (times): the key let go, the recording over (TAIL_MS
        # later), Whisper's text ready; then how much longer the second recognizer took and how long Claude was waited for
        self.let_go_at = 0.0
        self.released_at = 0.0
        self.heard_at = 0.0
        self.second_s = self.claude_s = 0.0
        self.target = 0  # the window in front when it ended: the text goes there only if it still is
        self.confirm_id: str | None = None  # for the agent: the "Mám to poslat?" already shown when it started
        self.warned_deaf = False  # "Mikrofon nic neslyší" said while recording (once: the user may be quiet)
        # Ctrl or Shift held: what's said is an instruction for editing text (editing.py, rewrite.py)
        self.edit = False
        self.rewriter: rewrite.Rewriter | None = None  # its Claude, started while the user talks
        self.selection: str | None = None  # what was selected in the window (None = nothing)
        self.selection_done = False  # ... once that's known (inserter.copy_selection)
        self.probed_at = 0.0  # when the selection was read (a key or click after it: it may not be selected now)
        self.heard = False  # the instruction is transcribed
        self.edit_begun = False  # both are known and the edit is under way (_edit_ready runs it once)
        # what came out of it (_finish_take)
        self.text = ""  # after the replacements and the voice commands
        self.key = ""  # "send" / "stop" after it
        self.command: editing.Command | None = None  # the whole dictation is a command ("Smaž to")
        self.raw_text = ""
        self.seconds = 0.0
        self.stem = ""  # its recording in recordings/ ("" = not kept)
        # the transcript check (check.py): its Claude, started while the user talks; the second recognizer's text of
        # each piece (Futures of canary.SecondOpinion.transcribe); once typed, its history entry and place on the trail
        self.checker: check.Checker | None = None
        self.second: list = []
        self.entry_id = ""
        self.typed: editing.Typed | None = None
        self.held_key = ""  # "Odešli" waiting for the check's fix ("" = none, or pressed already)
        self.prechecking = False  # checked before it goes into the window (check_first): not inserted yet
        self.asking = False  # ... the recognizers differ: Claude is asked (the button says so)
        self.late = False  # ... the check took too long: it went in as it was, the fix comes later (_checked)
        self.unchecked = ""  # ... fixed before it went in: Whisper's text
        self.second_text = ""  # the second recognizer's text, once known

    def times(self) -> str:
        """From the key's release until now, when the text is in the window, and where the time went (the rest of the
        sum: the recording's last TAIL_MS and waiting behind a dictation that was still being checked)."""
        return (f"{time.perf_counter() - (self.let_go_at or self.released_at):.2f} s po puštění klávesy (Whisper "
                f"{self.heard_at - self.released_at:.2f} s, čekání na Canary {self.second_s:.2f} s, na Clauda "
                f"{self.claude_s:.2f} s{', nestihl to' if self.late else ''}; {self.seconds:.1f} s zvuku)")

    def drop_rewriter(self) -> None:
        if self.rewriter:
            self.rewriter.cancel()
            self.rewriter = None

    def drop_checker(self) -> None:
        if self.checker:
            self.checker.cancel()
            self.checker = None
        for future in self.second:
            future.cancel()  # (one already running finishes; nothing waits for it)


class Bridge(QObject):
    """Signals used to hop from hook/worker threads into the Qt main thread."""
    ptt_down = Signal()
    mic_live = Signal()
    piece_ready = Signal()
    ptt_up = Signal()
    captured = Signal(object)
    agent_captured = Signal(object)  # the agent's new button (settings), None = Esc
    server_ready = Signal(int)  # which start (a newer one makes an older one's result moot)
    server_failed = Signal(int, str)
    server_event = Signal(str, str)  # see WhisperServer: backend / restarting / restarted / failed
    dictated = Signal(object)  # a Take that's transcribed: its text, a command, or an instruction for an edit
    transcribe_failed = Signal(str, object)  # message, the Take
    input_seen = Signal()  # the user's own key or click after Orbit typed something (the hook, editing.Trail)
    rewritten = Signal(object, object)  # an edit by Claude is back: the Take, (scope, source, typed, rewrite.Result)
    checked = Signal(object, object)  # the transcript check is back: the Take, {"text", "fixed", "second"} or {"error"}
    prechecked = Signal(object, object)  # the check before insertion: the Take, {"fixed"} / {"agree"} / {"late"} / …
    asking = Signal(object)  # ... the recognizers differ, Claude is asked: the Take
    rewrite_failed = Signal(object, str)  # the Take, the message
    retranscribed = Signal(str, object)  # a history entry transcribed again: its id, {"text", "raw"} or {"error"}
    usage_ready = Signal(object)
    usage_failed = Signal(str, object)  # why, the last answer from before a restart (claude_usage.Limited) or None
    learned = Signal(object)
    learn_failed = Signal(str)
    artifact_ready = Signal(object, object)  # artifacts.Published, artifacts.Summary
    artifact_failed = Signal(object, str)
    agent_down = Signal()
    agent_up = Signal()
    speech_over = Signal()  # hands-free listening: Pepa stopped talking
    agent_heard = Signal(str, object, object)  # text, the confirmation it may answer (Take.confirm_id), the Take
    agent_event = Signal(str, object)  # see agent.VoiceAgent
    task_done = Signal(str, bool, str)  # a task's session: task id, opened, the message (tasks.start_session)
    favorite_failed = Signal(str, str)  # a session in a favourite folder didn't open: the folder, why
    past_resumed = Signal(str, bool, str)  # a past session going on (the session history): its id, opened, message


class Dictation:
    def __init__(self):
        first_run = config.is_first_run()
        self.cfg = config.load()
        # config.json couldn't be read, the defaults hold: they mustn't take Orbit's hooks or status line out of
        # Claude Code (the defaults say no to both) until the user saves settings themselves
        self._cfg_doubtful = bool(config.problem)
        if first_run:
            self.cfg["wizard_pending"] = True  # cleared when the wizard closes; a crash before that shows it again
        if "claude_hooks" in config.missing:
            # config.json from before the consents: the hooks this copy already has stay (Pepa's setup)
            self.cfg["claude_hooks"] = claude_settings.hooks_installed()
            log.info("Souhlas s hooky Claude Code převzat ze stávajícího nastavení: %s", self.cfg["claude_hooks"])
        if "usage_source" in config.missing:
            self.cfg["usage_source"] = "oauth"  # config.json from before the status line: its limits stay as they were
        if first_run or config.missing:
            config.save(self.cfg)
        theme.set_theme(self.cfg["theme"])
        theme.apply(QApplication.instance())
        self.server_state = "loading"  # loading / ready / error / nomodel (not downloaded yet)
        self._server_gen = 0
        self.pending = 0
        self.dialog: SettingsDialog | None = None
        self.wizard: Wizard | None = None
        self.claude = ClaudeConnection()  # checked in the background; what needs Claude waits for it
        self._claude_was: bool | None = None
        self.downloads = Downloads()
        self.usage: claude_usage.Usage | None = None
        self.usage_error: str | None = None
        self._usage_inflight = False
        self.take: Take | None = None
        self._retry_take: Take | None = None  # the last dictation whose transcription failed (Přepsat znovu)
        self._recording_since = 0.0
        self._desktop_ok = True  # the user's desktop was the input desktop when the recording started
        self._cpu_told = False  # told once that the transcription runs on the processor
        self._restart_told = False  # told once that Whisper died and comes back
        self._learning = False
        self._learn_retry_at = 0.0
        self.trail = editing.Trail()  # what Orbit typed last: "Smaž to", "Vyber to", edits of the last dictation
        self._watching = False  # the hook reports the user's next key or click (it ends the trail)
        self._edit_pending = 0  # instructions for an edit being transcribed (the button shows a pencil)
        self._rewriting = 0  # edits Claude is working on (the button shows it)
        self.history = history.History(self.cfg["keep_history"])
        self.history_window: HistoryWindow | None = None
        self.past_sessions = pastsessions.Index()  # past Claude Code sessions (the clock above the panel)
        self.past_window: SessionHistory | None = None
        self.ducker = ducking.Ducker(config.DATA_DIR / "ducked.json")  # other programs quieter while dictating
        self.ducker.restore_leftover()  # what a run that died mid-dictation left quiet

        self.bridge = Bridge()
        self.server = WhisperServer(on_event=self.bridge.server_event.emit)
        self.recorder = Recorder(on_live=self.bridge.mic_live.emit, on_piece=self.bridge.piece_ready.emit,
                                 on_end=self.bridge.speech_over.emit)
        self.recorder.may_refresh = self._release_sound_card
        self.recorder.configure(self.cfg["mic"])
        self.recorder.split = self.cfg["live_transcribe"]
        self.live_timer = QTimer(singleShot=True, interval=LIVE_FALLBACK_MS)
        self.live_timer.timeout.connect(self.recorder.force_live)
        self.inserter = Inserter()
        self.executor = ThreadPoolExecutor(max_workers=1)
        # the transcript check's second recognizer (canary.py), its own process; its pieces one after another
        self.second_opinion: canary.SecondOpinion | None = None
        self.second_executor = ThreadPoolExecutor(max_workers=1)
        self._held_takes: list[Take] = []  # dictations waiting for the check before insertion, and what came after
        self.stop_timer = QTimer(singleShot=True, interval=TAIL_MS)
        self.stop_timer.timeout.connect(self._finish_recording)
        self.watch_timer = QTimer(interval=WATCH_MS)
        self.watch_timer.timeout.connect(self._watch_recording)

        self.icons = {s: mic_icon(s) for s in ("idle", "loading", "recording", "busy", "error")}
        self.edit_icons = {s: mic_icon(s, editing=True) for s in ("recording", "busy")}  # a pencil: an edit
        self.button = FloatingButton(lambda: self.recorder.level)
        self.button.pressed.connect(self.start_recording)
        self.button.released.connect(self.stop_recording)
        self.button.cancelled.connect(self.cancel_recording)
        self.button.moved.connect(self._button_moved)
        self.button.menu_requested.connect(self._show_menu)
        self.button.folder_menu_requested.connect(self._show_folder_menu)
        self.button.set_folder_colors(self.cfg["folder_colors"])
        self._tinted: dict[int, str | None] = {}  # claude.exe PID -> the background its terminal got (colors.py)
        self.bubble: Bubble | None = None
        self.button.session_clicked.connect(self._focus_session)
        self.button.mute_toggled.connect(self._toggle_mute)
        self.button.stop_reading.connect(self._stop_reading)
        self.button.speaker_menu_requested.connect(self._show_speaker_menu)
        self.button.theme_chosen.connect(self._set_theme)
        self.button.set_muted(self.cfg["muted"])
        self.tracker = sessions.SessionTracker()
        self.stopper = shells.Stopper()  # background shells to stop, through the session's mod orbit-mozek
        # sessions Orbit switches to another model (a right click in the panel, models.py): session id ->
        # {"id", "model", "label", "at", "told"}; requests an Orbit before this one left behind go on here
        self._model_switches: dict[str, dict] = {
            r["session_id"]: {"id": r["id"], "model": r.get("model", ""), "label": models.label(r.get("model")),
                              "at": float(r.get("time") or 0), "told": False} for r in models.leftovers()}
        # sessions working in rounds that call the user after each one (the phone above the panel); moved on every
        # second with the session overview (_poll_sessions)
        self._bland_key = bland.unprotect(self.cfg["autopilot_key"])
        self.autopilot = autopilot.Autopilot(self._autopilot_settings)
        self.autopilot_window: AutopilotWindow | None = None
        self.session_timer = QTimer(interval=SESSION_POLL_MS)
        self.session_timer.timeout.connect(self._poll_sessions)
        self.tts: QTextToSpeech | None = None
        self.piper: voice.PiperSpeaker | None = None
        self._speech: list[tuple[str, str]] = []  # (text, kind) waiting to be read (see _speak)
        self._speaking = False
        self._reading_artifact = False  # what's being read now is an artifact summary
        self._said_at = 0.0
        self.summarizer = artifacts.Summarizer()
        self._summary_lock = threading.Lock()  # one artifact after another
        self._artifact_speech = ""  # the last artifact summary, for reading it again
        self._last_speech: tuple[str, str] = ("", "")  # the last text read aloud and its kind (the speaker's menu)
        self._usage_samples: list[tuple[datetime, float]] = []
        self._samples_window = None  # resets_at of the 5-hour window the samples belong to
        self._forecast_warned = None  # the 5-hour window we already warned about
        self.agent = agent.VoiceAgent(self.cfg["agent_model"], self.bridge.agent_event.emit, self.cfg["name"],
                                      bypass=self._sessions_bypass)
        self._no_voice_told = False  # told once that there's no voice to read Czech with
        self.agent_ptt: hotkey.PushToTalk | None = None
        self._agent_capture: hotkey.PushToTalk | None = None  # a hook capturing the agent's new button (settings)
        self._agent_capture_wait = 0
        self._agent_capture_timer = QTimer(interval=100)
        self._agent_capture_timer.timeout.connect(self._poll_agent_capture)
        self._agent_state = "idle"  # what its chip shows (listening comes from the recorder)
        self._agent_pressed_at = 0.0
        self._hands_free = False  # the agent listens until Pepa stops talking (a click, not a hold)
        self._feed: dict = {}  # the agent's last exchange, as shown in the panel
        self._agent_entry = ""  # the history entry of what was said to the agent, while its turn lasts
        self._confirm: dict | None = None  # a message the agent wants to send, waiting for Pepa's yes
        self.listen_timer = QTimer(singleShot=True, interval=LISTEN_MAX_MS)
        self.listen_timer.timeout.connect(self._speech_over)
        self.confirm_timer = QTimer(singleShot=True, interval=CONFIRM_TIMEOUT_MS)
        self.confirm_timer.timeout.connect(self._confirm_expired)
        self.feed_timer = QTimer(singleShot=True, interval=FEED_KEEP_MS)
        self.feed_timer.timeout.connect(self._feed_expired)
        self.agent_idle_timer = QTimer(interval=AGENT_IDLE_CHECK_MS)
        # in a thread: ending the process waits for it (up to 3 s), the UI mustn't
        self.agent_idle_timer.timeout.connect(
            lambda: threading.Thread(target=self.agent.stop_if_idle, daemon=True).start())
        self.agent_idle_timer.timeout.connect(check.close_idle)
        self.agent_idle_timer.start()
        self.button.agent_clicked.connect(self._agent_clicked)
        # the user's own tasks (notebook.py): every half hour the first active one is offered as a new session
        self.tasks = tasks.load()
        if tasks.settle_started(self.tasks):  # started before a running session meant Hotovo
            try:
                tasks.save(self.tasks)
            except OSError:
                log.exception("Úkoly nejde uložit")
        self.notebook: Notebook | None = None
        self.tasks_timer = QTimer()
        self.tasks_timer.timeout.connect(self._check_tasks)
        self.tasks_timer.start(tasks.FIRST_CHECK_MS)  # then every CHECK_EVERY_MS (_check_tasks)
        # what a task's session says about it (the orbit-ukoly mod): a note, or "done"
        self.inbox_timer = QTimer(interval=tasks.INBOX_EVERY_MS)
        self.inbox_timer.timeout.connect(self._check_inbox)
        self.inbox_timer.start()
        self.bridge.task_done.connect(self._task_done)
        self.button.notes_clicked.connect(self.open_notebook)
        self.button.dictation_history_clicked.connect(self.open_history)
        self.button.sessions_history_clicked.connect(self.open_past_sessions)
        self.button.new_session_clicked.connect(self._show_favorites)
        self.button.autopilot_clicked.connect(self.open_autopilot)
        self.button.set_autopilot_count(len(self.autopilot.pilots))
        self.bridge.favorite_failed.connect(self._favorite_failed)
        self.bridge.past_resumed.connect(self._past_resumed)
        self.favorites_dialog: FavoritesDialog | None = None
        self.repo_dialog: NewRepoDialog | None = None
        self._favorites_popup: QMenu | None = None  # the +'s menu while it's open
        self.button.set_notes_count(sum(t.status == "active" for t in self.tasks))
        self.button.connect_clicked.connect(lambda: self.open_wizard("claude"))
        self.button.statusline_clicked.connect(self._enable_statusline)
        self.button.claude_update_clicked.connect(self.claude.update_claude)  # the panel itself shows it running
        self.button.set_usage_visible(self.cfg["show_usage"])
        self.button.set_fade_after(self.cfg["fade_after_s"])
        self.button.set_collapsed(self.cfg["collapsed"])
        self.button.collapse_toggled.connect(self._set_collapsed)
        self._place_button()
        self._watch_screens()
        self._buried_logged = 0.0  # when the log last said Windows pushed the button down (once a minute at most)
        self.on_top_timer = QTimer(interval=ON_TOP_CHECK_MS)
        self.on_top_timer.timeout.connect(self._keep_button_on_top)
        self.on_top_timer.start()

        self.menu = QMenu()
        self.hint_action = self.menu.addAction("")
        self.hint_action.setEnabled(False)
        self.menu.addSeparator()
        self.menu.addAction("Nastavení…", self.open_settings)
        self.menu.addAction("Průvodce nastavením…", self.open_wizard)
        self.menu.addAction("Poznámky…", self.open_notebook)
        # the + above the panel, also here: without the panel there is nowhere else to click
        self.favorites_menu = FolderMenu("Nová relace Claude Code")
        self.menu.addMenu(self.favorites_menu)
        self.favorites_menu.right_clicked.connect(
            lambda folder, pos: self._favorite_color(self.favorites_menu, folder, pos))
        self.favorites_menu.aboutToShow.connect(lambda: self._fill_favorites(self.favorites_menu, heading=False))
        self._fill_favorites(self.favorites_menu, heading=False)  # (an empty submenu may not open at all)
        self.menu.addAction("Historie relací…", self.open_past_sessions)  # the clock above the panel
        self.menu.addAction("Autopilot…", self.open_autopilot)  # the phone above the panel
        self.toggle_action = QAction("Zobrazovat plovoucí tlačítko", self.menu, checkable=True)
        self.toggle_action.setChecked(self.cfg["show_button"])
        self.toggle_action.toggled.connect(self._set_button_visible)
        self.menu.addAction(self.toggle_action)
        self.collapse_action = QAction("Zbalit do ikonky", self.menu, checkable=True)  # the panel's fold button too
        self.collapse_action.setChecked(self.cfg["collapsed"])
        self.collapse_action.toggled.connect(self._set_collapsed)
        self.menu.addAction(self.collapse_action)
        self.menu.addAction("Historie diktátů…", self.open_history)
        self.menu.addAction("Vložit poslední diktát", lambda: self._paste_last(from_menu=True))
        self.menu.addAction("Kopírovat poslední diktát", self._copy_last)
        self.retry_action = self.menu.addAction("Přepsat znovu poslední diktát", self._retry_dictation)
        self.retry_action.setEnabled(False)
        self.menu.addAction("Obnovit využití Clauda", lambda: self._fetch_usage(force=True))
        # Claude Code's version, or its update on offer (_show_claude_version)
        self.claude_version_action = self.menu.addAction("Claude Code", self._update_claude_from_menu)
        self.claude_version_action.setVisible(False)
        self.menu.addAction("Naučit slovník z nových diktátů", lambda: self._maybe_learn(force=True))
        self.menu.addAction("Exportovat slovník…", self._export_vocabulary)
        self.menu.addAction("Importovat slovník…", self._import_vocabulary)
        self.reread_action = self.menu.addAction("Přečíst znovu poslední artefakt", self._reread_artifact)
        self.reread_action.setEnabled(False)
        self.menu.addSeparator()
        self.menu.addAction("Ukončit", QApplication.quit)
        self.menu.aboutToShow.connect(self._menu_opening)
        self.tray = QSystemTrayIcon(self.icons["loading"])
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

        b = self.bridge
        b.ptt_down.connect(self.start_recording)
        b.ptt_up.connect(self.stop_recording)
        b.mic_live.connect(self._mic_live)
        b.piece_ready.connect(self._take_pieces)
        b.server_ready.connect(self._server_ready)
        b.server_failed.connect(self._server_failed)
        b.server_event.connect(self._server_event)
        b.dictated.connect(self._dictated)
        b.transcribe_failed.connect(self._transcribe_failed)
        b.input_seen.connect(lambda: self.ptt.watch_clicks(False))
        b.rewritten.connect(self._rewritten)
        b.rewrite_failed.connect(self._rewrite_failed)
        b.checked.connect(self._checked)
        b.prechecked.connect(self._prechecked)
        b.asking.connect(self._asking)
        b.retranscribed.connect(self._retranscribed)
        b.usage_ready.connect(self._usage_ready)
        b.usage_failed.connect(self._usage_failed)
        b.learned.connect(self._learned)
        b.learn_failed.connect(self._learn_failed)
        b.artifact_ready.connect(self._artifact_ready)
        b.artifact_failed.connect(self._artifact_failed)
        b.agent_down.connect(self._agent_down)
        b.agent_up.connect(self._agent_up)
        b.speech_over.connect(self._speech_over)
        b.agent_heard.connect(self._agent_heard)
        b.agent_event.connect(self._agent_event)
        b.captured.connect(self._key_captured)
        b.agent_captured.connect(self._agent_key_captured)
        self.usage_timer = QTimer(interval=STATUS_REFRESH_MS)
        self.usage_timer.timeout.connect(lambda: self._fetch_usage())
        self.claude.changed.connect(self._claude_changed)
        self.claude.release_changed.connect(self._show_claude_version)
        self.claude.updated.connect(self._claude_updated)
        # the panel shows the version all the time: a newer one turns up there without opening a menu
        self.release_timer = QTimer(interval=RELEASE_CHECK_MS)
        self.release_timer.timeout.connect(lambda: self.claude.check_release(max_age=RELEASE_CHECK_MS / 1000 - 60))
        self.release_timer.start()
        self.downloads.progress.connect(self._download_progress)
        self.downloads.finished.connect(self._download_finished)

        self.ptt = hotkey.PushToTalk(self.cfg["ptt"], b.ptt_down.emit, b.ptt_up.emit, on_input=self._user_input,
                                     on_space=self.trail.space_seen,
                                     own_point=inserter.own_point)
        self.ptt.start()
        self._start_server()
        self._set_button_visible(self.cfg["show_button"])
        # Claude's features (limits, sessions and their hooks, the agent) start once the check says it's connected
        self._apply_usage_setting()
        self._apply_sessions_setting()
        self._apply_agent_setting()
        self.claude.refresh()
        self._prepare_voice()
        self._apply_check_setting()
        self.refresh()
        if config.problem:
            QTimer.singleShot(0, lambda: self._notify(config.problem, error=True))
        if self.cfg["wizard_pending"]:
            QTimer.singleShot(0, self.open_wizard)

    # -- whisper server ---------------------------------------------------------------------

    def _start_server(self):
        """(Re)starts Whisper with the model from the settings. Without the model file (not downloaded yet) there is
        nothing to start: the button says so and dictation waits for the download."""
        self._server_gen += 1
        gen, model = self._server_gen, self.cfg["model"]
        if not config.model_present(model):
            log.info("Model %s není stažený, rozpoznávání čeká", model)
            # another model's server goes (in a thread: killing it can take a moment), unless a newer start came
            threading.Thread(target=lambda: gen == self._server_gen and self.server.stop(), daemon=True).start()
            self.server_state = "nomodel"
            self.refresh()
            return
        self.server_state = "loading"
        self.refresh()

        def run():
            try:
                self.server.start(model)
                self.bridge.server_ready.emit(gen)
            except Exception as e:
                log.exception("Start whisper serveru selhal")
                self.bridge.server_failed.emit(gen, str(e))

        threading.Thread(target=run, daemon=True).start()

    def _server_ready(self, gen: int):
        if gen == self._server_gen:
            self.server_state = "ready"
            self.refresh()

    def _server_failed(self, gen: int, msg):
        if gen != self._server_gen:  # a newer start (another model, a finished download) replaced this one
            return
        self.server_state = "error"
        self.refresh()
        self._notify(f"Rozpoznávání řeči se nespustilo: {msg}", error=True)

    def _server_event(self, kind: str, text: str):
        """What the Whisper server says on its own (WhisperServer.on_event)."""
        if kind == "backend":
            if text == "cpu":
                self._tell_cpu()
            return
        if self.server_state == "nomodel":  # a start for a model that's gone since: nothing of it matters
            return
        if kind == "evicted":
            self._renew_server()
            return
        if kind == "restarting":
            self.server_state = "loading"
            if not self._restart_told:  # once: it may die again, the button shows it anyway
                self._restart_told = True
                self._notify("Rozpoznávání řeči spadlo, spouštím ho znovu. Za chvilku zase můžeš diktovat, rozpracovaný "
                             "diktát se dopíše.", title="Rozpoznávání řeči")
        elif kind == "restarted":
            self.server_state = "ready"
        elif kind == "failed":
            self.server_state = "error"
            self._notify(text, error=True, title="Rozpoznávání řeči")
        self.refresh()

    def _renew_server(self):
        """Part of Whisper's model was moved out of the graphics card's memory (WhisperServer.evicted): it's started
        again (~2 s) once nobody needs it, without a bubble. A dictation begun meanwhile waits for it, as after any
        start."""
        if not self.server.evicted or self.server_state != "ready":  # started again meanwhile (another model, a crash)
            return
        if (self.recorder.active or self.take or self.pending or self._held_takes or self.server.busy
                or self._agent_state == "transcribing"):
            QTimer.singleShot(RENEW_RETRY_MS, self._renew_server)
            return
        log.info("Whisper spouštím znovu, ať má celý model v paměti grafiky")
        self._start_server()

    def _tell_cpu(self):
        """Once per run: the transcription runs on the processor. Not when that's expected (no usable graphics card)
        and the model is already the one recommended for it."""
        if self._cpu_told:
            return
        self._cpu_told = True
        turbo = "turbo" in self.cfg["model"]
        if turbo and downloads.advise().slow:
            return
        if turbo:
            text = ("Přepis běží jen na procesoru, takže bude pomalejší. Whisper nemůže použít grafickou kartu, pomoct "
                    "může nový ovladač grafiky.")
        else:
            text = ("Přepis běží na procesoru, takže bude pomalý. Doporučuju model turbo (Nastavení › Přepis › "
                    "Model).")
        self._notify(text, title="Rozpoznávání řeči")

    def _model_missing_text(self) -> str:
        model = self.cfg["model"]
        if self.downloads.running(model):
            return (f"Model pro rozpoznávání řeči se ještě stahuje ({self.downloads.percent(model)} %). Diktovat půjde, "
                    "až bude hotový.")
        return "Chybí model pro rozpoznávání řeči. Stáhneš ho v nastavení (Přepis › Model) nebo v průvodci."

    # -- downloads (models, voices) ----------------------------------------------------------

    def _download_progress(self, key: str, done, total):
        if key == self.cfg["model"] and self.server_state == "nomodel":
            self.refresh()

    def _download_finished(self, key: str, error: str):
        item = downloads.ITEMS.get(key)
        label = item.label if item else key
        if error == CANCELLED:
            log.info("Stahování %s zrušeno", key)
        elif error:
            self._notify(f"Stahování ({label}) se nepovedlo: {error}", error=True)
        elif key == self.cfg["model"]:
            self._notify("Model je stažený, za chvilku můžeš diktovat.", title="Rozpoznávání řeči", kind="done")
            self._start_server()
        elif key in voice.VOICES:
            self._notify(f"Český {label} je stažený.", title="Předčítání", kind="done")
            self._prepare_voice()
        elif key == canary.KEY:
            self._notify("Druhý rozpoznávač je stažený, kontrola přepisu ho teď bere v úvahu.",
                         title="Kontrola přepisu", kind="done")
            self._apply_check_setting()
        else:  # a model that isn't the one in use (downloaded from the settings and not saved)
            self._notify(f"{label[:1].upper()}{label[1:]} je stažený.", kind="done")
        self.refresh()

    # -- Claude usage -----------------------------------------------------------------------

    def _apply_usage_setting(self):
        """Without Claude connected the panel shows a "Připojit Clauda" link instead (FloatingButton.set_claude).
        The limits come from Orbit's status line (read every few seconds) or, opted in, from the OAuth endpoint."""
        self.button.set_usage_visible(self.cfg["show_usage"])
        self._apply_statusline()
        if self.cfg["show_usage"] and self.claude.connected:
            # the sessions' files every few seconds; the OAuth endpoint (usage_source "oauth") only on top of them,
            # claude_usage.combined decides when it's asked (every 10 minutes, every 2 without the sessions' figures)
            if not self.usage_timer.isActive() or self.usage_timer.interval() != STATUS_REFRESH_MS:
                self.usage_timer.start(STATUS_REFRESH_MS)
                self._fetch_usage()
        else:
            self.usage_timer.stop()

    def _apply_statusline(self):
        """Orbit's status line in Claude Code (the limits, the sessions' exact context): put in with the user's yes
        (claude_statusline), taken out without it. Like the hooks: only while Claude is connected, and Claude Code's
        folder is never created."""
        if not self.claude.connected or not paths.claude_dir().is_dir():
            return
        if self._cfg_doubtful and not self.cfg["claude_statusline"]:
            return  # a "no" only because config.json couldn't be read
        try:
            claude_settings.set_statusline(self.cfg["claude_statusline"])
        except claude_settings.SettingsError as e:
            self._notify(str(e), error=True)
        except Exception as e:
            log.exception("Stavový řádek Claude Code nejde nastavit")
            self._notify(f"Stavový řádek v Claude Code nejde nastavit: {e}", error=True)

    def _enable_statusline(self):
        """The "Zapnout →" link in the panel: the user's yes to the status line."""
        self.cfg["claude_statusline"] = True
        config.save(self.cfg)
        log.info("Stavový řádek pro limity zapnut z panelu")
        self._apply_usage_setting()
        self._fetch_usage()  # the link goes away right now, not with the next read
        if claude_settings.statusline_installed():
            self._notify("V Claude Code teď běží stavový řádek Orbitu. Limity se ukážou po první zprávě v kterékoli "
                         "relaci.", title="Limity Clauda", kind="done")

    # -- Claude connection ------------------------------------------------------------------

    def _claude_changed(self, status):
        """After every check of Claude Code (start, every 5 min while it isn't connected, during install / login).
        What needs it is switched on or off only when "connected" itself changes."""
        connected = self.claude.connected
        self.button.set_claude(connected)
        if connected:
            self.claude.check_release()  # is there a newer Claude Code (at most once an hour)
            if status.exe and status.version:  # which model each alias stands for ("Sonnet 5.5"), once a version
                threading.Thread(target=models.refresh_names, args=(status.exe, status.version), daemon=True).start()
        self._show_claude_version()
        if connected == self._claude_was:
            return
        self._claude_was = connected
        if not connected:
            check.close()
            self.usage, self.usage_error = None, None
            self.button.set_usage(None, None)
        self._apply_usage_setting()
        self._apply_sessions_setting()
        self._apply_agent_setting()
        self.refresh()

    def _fetch_usage(self, force: bool = False):
        """force: the menu's "Obnovit využití Clauda", the OAuth endpoint asked now (unless it said to wait)."""
        if self._usage_inflight:
            return
        source = self.cfg["usage_source"]
        if source == "statusline" and not self.cfg["claude_statusline"]:  # no yes to the status line yet
            usage = claude_usage.from_status_line()  # the orbit-mozek mod's files need no status line
            self._usage_ready(usage if usage.limits else claude_usage.Usage(
                [], note="Limity Orbit čte ze stavového řádku Claude Code.", source=source, action="statusline"))
            return
        self._usage_inflight = True

        def run():
            try:
                self.bridge.usage_ready.emit(claude_usage.fetch(source, force))
            except claude_usage.Limited as e:
                self.bridge.usage_failed.emit(str(e), e.last)
            except claude_usage.UsageError as e:
                self.bridge.usage_failed.emit(str(e), None)
            except Exception as e:
                log.exception("Načtení využití Clauda selhalo")
                self.bridge.usage_failed.emit(f"Načtení využití selhalo: {e}", None)

        threading.Thread(target=run, daemon=True).start()

    def _usage_ready(self, usage):
        self._usage_inflight = False
        self.usage, self.usage_error = usage, None
        self.button.set_usage(usage, None)
        self._update_forecast(usage)
        self.refresh()

    def _update_forecast(self, usage):
        """Track the 5-hour window's pace; warn once per window when it would run out within FORECAST_WARN."""
        lim = usage.get("session")
        if lim is None:
            return
        now, samples = datetime.now(timezone.utc), self._usage_samples
        if samples and (lim.percent < samples[-1][1] - 1 or self._samples_window != lim.resets_at):
            samples.clear()  # a new window started
        self._samples_window = lim.resets_at
        # a sample when it moved or every 2 minutes (the status line's files are read every few seconds): 60 of them
        # still reach back further than the 30 minutes the forecast looks at
        if not samples or lim.percent != samples[-1][1] or now - samples[-1][0] >= timedelta(minutes=2):
            samples.append((now, lim.percent))
        del samples[:-60]
        eta = claude_usage.forecast(samples, lim.resets_at)
        self.button.set_forecast(eta)
        if eta and eta - now <= FORECAST_WARN and self._forecast_warned != lim.resets_at:
            self._forecast_warned = lim.resets_at
            self._notify(claude_usage.forecast_text(eta, lim.resets_at), title="Limit Clauda")

    def _usage_failed(self, msg, last=None):
        self._usage_inflight = False
        if msg != self.usage_error:
            log.warning("Využití Clauda: %s", msg)
        if self.usage is None and last is not None:
            self.usage = last  # just restarted and Claude says wait: the last answer (marked "neaktuální") over nothing
        self.usage_error = msg
        self.button.set_usage(self.usage, msg)
        self.refresh()

    # -- recording --------------------------------------------------------------------------

    def start_recording(self, for_agent: bool = False):
        if self.stop_timer.isActive():  # pressed again during the tail – just keep recording
            if self.take and self.take.agent == for_agent:
                self.stop_timer.stop()
                self.take.let_go_at = 0.0
                self.button.let_go(False)
            return
        if self.recorder.active:
            return
        self._stop_speech()  # don't talk over (or into) a dictation
        if self.server_state == "error":  # the mic stays closed; maybe it starts this time (a driver came back)
            self._notify("Rozpoznávání řeči neběží, zkouším ho spustit znovu. Za chvilku to zkus.",
                         title="Rozpoznávání řeči")
            self._start_server()
            return
        if self.server_state == "nomodel":  # the mic stays closed: there'd be nothing to transcribe with
            self._notify(self._model_missing_text(), title="Rozpoznávání řeči")
            return
        vocabulary = self.cfg["vocabulary"]
        if for_agent:
            try:
                self.agent.start()  # gets ready while Pepa talks
            except Exception as e:
                log.exception("Agent nejde spustit")
                self._notify(f"Agent nejde spustit: {e}", error=True)
                return
            # the sessions' folders, so Whisper spells them right
            vocabulary = ", ".join([vocabulary, *sorted({s.folder for s in self.tracker.sessions.values()})])
        self.live_timer.start()
        self.take = Take(build_prompt(vocabulary), for_agent)
        self._check_edit(self.take)
        self._start_check(self.take)
        # Only a question already in the panel can be answered: what was said before it came is no answer to it.
        # Not waiting until it's read to the end: a long one takes half a minute, Pepa reads it and cuts it short.
        if for_agent and self._confirm and time.monotonic() - self._confirm["shown"] >= CONFIRM_SEEN_S:
            self.take.confirm_id = self._confirm["id"]
        try:
            self.recorder.start()
        except Exception as e:
            self.live_timer.stop()
            self.take.drop_rewriter()
            self.take.drop_checker()
            self.take = None
            log.exception("Mikrofon nejde spustit")
            self._notify(f"Mikrofon nejde spustit: {e}", error=True)
            return
        self._recording_since = time.monotonic()
        self._desktop_ok = winutil.on_user_desktop()
        self.ducker.duck(self.cfg["duck_audio"], {os.getpid()})  # Orbit's own beeps stay
        self.watch_timer.start()
        if not for_agent:
            self._follow_pointer()
        self.refresh()

    def _mic_live(self):
        """Audio is really flowing now – only now tell the user to speak (beep + red button)."""
        self.live_timer.stop()
        if not self.recorder.active:
            return
        if self.take:  # Ctrl pressed a moment after the mouse button still counts
            self._check_edit(self.take)
        if self.cfg["sounds"] and not self.cfg["muted"]:
            winutil.play("start")
        self.refresh()

    def _ptt_key(self) -> int:
        """The dictation key's code when it's a key (held as well: Right Ctrl doesn't make a dictation an edit)."""
        return self.cfg["ptt"]["code"] if self.cfg["ptt"].get("kind") == "key" else 0

    def _follow_pointer(self):
        """A mouse button for dictation acts where the pointer is, like a click (its own click never reaches the
        window: the hook swallows it): the window under the pointer comes to the front, when it's pressed and again
        when the recording ends. Pepa 17 Oct: a Claude session driving Chrome kept bringing Chrome to the front and
        the dictation went into Chrome, not into the terminal under the mouse, unless he clicked it first. A key for
        dictation leaves the window in front alone."""
        if self.cfg["ptt"].get("kind") != "mouse":
            return
        window, front = inserter.pointed(), inserter.foreground()
        if not window or inserter.same_window(window, front):
            return
        brought = sessions.focus_window(window)
        log.info("Diktát jde do okna pod myší (%s), v popředí bylo %s%s", inserter.app_name(window) or "?",
                 inserter.app_name(front) or "nic", "" if brought else " – do popředí ho dát nešlo")

    def _check_edit(self, take: Take):
        """Ctrl or Shift held as the dictation starts: an instruction for editing text, not text. Claude (for what
        isn't a plain "Nahraď X za Y") starts right away, while the user talks."""
        if take.edit or take.agent or not self.cfg["voice_edit"] or not inserter.edit_held(self._ptt_key()):
            return
        take.edit = True
        take.drop_checker()  # an instruction isn't text to check
        log.info("Diktát je pokyn pro úpravu textu")
        if self.claude.connected:
            take.rewriter = rewrite.Rewriter(self.cfg["name"], self.cfg["about"])
            try:
                take.rewriter.start()
            except claude_cli.ClaudeError as e:
                log.warning("Claude pro úpravu textu nejde spustit: %s", e)
                take.rewriter = None
        self.refresh()

    def stop_recording(self, for_agent: bool = False):
        if self.take and self.take.agent != for_agent:  # the other button's recording
            return
        if self.recorder.active and not self.stop_timer.isActive():
            self.stop_timer.start()
            if self.take:
                self.take.let_go_at = time.perf_counter()
            self.button.let_go()  # the ring settles at once: the key's release is seen before the mic closes

    def cancel_recording(self):
        """The mic button was dragged: it only ever starts dictation, so the agent's recording goes on."""
        if self.take and self.take.agent:
            return
        self._drop_recording()

    def _drop_recording(self):
        """Ends the recording and throws it away."""
        self.ducker.restore()
        self.stop_timer.stop()
        self.live_timer.stop()
        self.listen_timer.stop()
        self.watch_timer.stop()
        self._hands_free = False
        if self.take:
            if self.take.agent:
                self._agent_state = self._agent_rest()
            self.take.cancelled = True
            self.take.drop_rewriter()
            self.take.drop_checker()
            self.take = None
        if self.recorder.active:
            self.recorder.stop()
            self.recorder.pop_pieces()
        self.refresh()

    def _watch_recording(self):
        """Every second while recording: a key-up the hook never saw, Windows' secure desktop, the length cap."""
        if not self.recorder.active:
            self.watch_timer.stop()
            return
        if self._desktop_ok and not winutil.on_user_desktop():
            # the lock screen or a UAC prompt: the user isn't dictating any more, and the key's release won't come
            log.warning("Windows přepnul na zabezpečenou plochu (zamčení, UAC), nahrávání ruším")
            for ptt in (self.ptt, self.agent_ptt):
                if ptt:
                    ptt.reset()
            self._drop_recording()
            return
        take = self.take
        if take and not take.warned_deaf and self.recorder.live and self.recorder.voiced_s == 0 \
                and time.monotonic() - self._recording_since >= DEAF_WARN_S:
            take.warned_deaf = True
            self._tell_silence(take.agent, still_recording=True)
        if time.monotonic() - self._recording_since > MAX_RECORDING_S and not self.stop_timer.isActive():
            log.warning("Nahrávání trvá přes %d s, ukončuji ho", MAX_RECORDING_S)
            for ptt in (self.ptt, self.agent_ptt):
                if ptt:
                    ptt.reset()
            self._finish_recording()
            self._notify(f"Nahrávání jsem po {MAX_RECORDING_S // 60} minutách zastavil a přepisuju, co zaznělo. "
                         "Nedržíš omylem klávesu?", title="Diktování")
            return
        for ptt in (self.ptt, self.agent_ptt):
            if ptt:
                ptt.check_stuck()  # calls its on_release: the recording ends the usual way

    def _take_pieces(self):
        if self.take:
            for piece in self.recorder.pop_pieces():
                self._queue_piece(self.take, piece)

    def _submit(self, fn, *args):
        """On the transcription worker; an exception there would otherwise vanish in its Future."""
        def run():
            try:
                fn(*args)
            except Exception:
                log.exception("Chyba ve vlákně přepisu (%s)", fn.__name__)
        return self.executor.submit(run)

    def _queue_piece(self, take: Take, audio, last: bool = False):
        """last: the piece up to the release, transcribed without the quiet after the last word (trim_tail); the
        recording keeps it."""
        take.audio.append(audio)
        if not is_silent(audio, self.recorder.noise):
            take.spoken = True
            heard = trim_tail(audio, self.recorder.noise) if last else audio
            self._submit(self._transcribe_piece, take, heard)
            if take.checker and self.second_opinion:  # Canary at the same time, in its own process
                take.second.append(self.second_executor.submit(self.second_opinion.transcribe, heard))

    def _finish_recording(self):
        self.ducker.restore()  # the music back as soon as the microphone closes
        self.live_timer.stop()
        self.listen_timer.stop()
        self.stop_timer.stop()
        self.watch_timer.stop()
        self._hands_free = False
        if not self.recorder.active or self.take is None:
            return
        was_live = self.recorder.live
        tail = self.recorder.stop()
        take, self.take = self.take, None
        if not take.agent:
            self._follow_pointer()  # (it may have been taken away from it meanwhile)
        take.target = inserter.foreground()
        for piece in self.recorder.pop_pieces():  # cut just before release, not picked up yet
            self._queue_piece(take, piece)
        self._queue_piece(take, tail, last=True)
        if self.cfg["sounds"] and not self.cfg["muted"] and was_live:
            winutil.play("stop")  # after queueing: nothing may cost the dictation
        if not take.spoken:
            seconds = sum(map(len, take.audio)) / SAMPLE_RATE
            log.info("Nahrávka %.2f s je ticho nebo moc krátká – přeskakuji (signál: %s, šum %.1f, nejhlasitější "
                     "%.0f, nad šumem %.2f s)", seconds, self.recorder.got_signal, self.recorder.noise,
                     self.recorder.peak, self.recorder.voiced_s)
            take.drop_rewriter()
            take.drop_checker()
            if take.agent:
                self._agent_state = self._agent_rest()
            if seconds >= SILENT_TELL_S:
                self._tell_silence(take.agent)
            self.refresh()
            return
        take.released_at = time.perf_counter()
        if take.agent:
            self._agent_state = "transcribing"
        else:
            self.pending += 1
        if take.edit:  # what's selected is read while Whisper transcribes the instruction
            self._edit_pending += 1
            self._probe_selection(take)
        self._submit(self._finish_take, take, list(self.cfg["replacements"]), self.cfg["voice_commands"],
                     self.cfg["keep_recordings"], self.cfg["learn_vocabulary"])
        self.refresh()  # after it's on its way: nothing the button shows may cost the dictation

    def _tell_silence(self, for_agent: bool, still_recording: bool = False):
        """A recording long enough to be meant had nothing in it: say why, or it looks like Orbit ignored it (it
        beeped at the start and the end as always). still_recording: DEAF_WARN_S into it, the key still held."""
        if not self.recorder.got_signal:  # exact zeros all the time: muted, or Windows doesn't let apps use the mic
            text = ("Mikrofon posílá jen ticho. Není ztlumený? A mají aplikace přístup k mikrofonu (Nastavení "
                    "Windows › Soukromí a zabezpečení › Mikrofon)?")
            why = "jen nuly"
        elif self.recorder.voiced_s == 0:
            # Only the mic's own hiss, not even the start beep: muted on the mic itself (a muted SoloCast sends its
            # hiss, not zeros; 13. 10. twice, before that 8. 10., 3. 10., 1. 10.…), or another mic than spoken into.
            text = ("Mikrofon nic neslyší." if still_recording else "Mikrofon nic nezachytil, nahrávka je jen ticho.") \
                + " Není ztlumený přímo na mikrofonu (tlačítkem nebo dotykem) nebo ve Windows?"
            why = "jen šum mikrofonu"
        elif self.recorder.voiced_s >= 0.5:  # something like speech, only too quiet to count
            text = ("Skoro nic jsem neslyšel, mikrofon je moc potichu. Zesil ho v nastavení zvuku ve Windows, nebo "
                    "mluv blíž k němu.")
            why = "moc potichu"
        else:
            return  # a beep, a click or a cough above the noise, nothing said
        log.info("%s: %s (nejhlasitější %.0f)", "Mikrofon zatím nic neslyší" if still_recording else
                 "Nahrávka bez řeči", why, self.recorder.peak)
        if for_agent:
            self._feed_update(you="…", reply=text, send=None)
        else:
            self._notify(text, title="Diktování", error=why != "moc potichu")  # the dictation is lost

    def _transcribe_piece(self, take: Take, audio):
        """Worker thread. Pieces of one take run in order, so the previous piece's text is known here."""
        if take.cancelled or take.error:
            return
        context = " ".join(take.texts)[-CONTEXT_CHARS:]
        try:
            raw = self.server.transcribe(audio, f"{take.prompt} {context}" if context else take.prompt)
            text = clean_text(raw)
        except Exception as e:
            log.warning("Přepis selhal: %s", e, exc_info=not isinstance(e, RuntimeError))
            take.error = str(e)
            return
        if raw.strip() and not text:
            log.info("Přepis odfiltrován jako halucinace (%d znaků)", len(raw.strip()))
            log.debug("Odfiltrováno: %r", raw)
        take.raw.append(raw.strip())
        if text:
            take.texts.append(text)

    def _finish_take(self, take: Take, replacements, voice_commands, keep, learn):
        """Worker thread, queued after all pieces of the take. Always ends with a signal, or the button would stay
        on "Přepisuji…" (an exception in an executor task is lost otherwise)."""
        try:
            if take.error:
                self.bridge.transcribe_failed.emit(take.error, take)
                return
            text, key = apply_replacements(" ".join(take.texts), replacements), ""
            take.heard_at = time.perf_counter()
            if not take.agent:
                # a whole dictation that's a command ("Smaž to"); in edit mode "Nahraď X za Y" too
                take.command = editing.command(text, edit=True) if take.edit else \
                    editing.command(text) if voice_commands else None
                if voice_commands and not take.edit and take.command is None:
                    text, key = terminal_command(apply_voice_commands(text))
            take.text, take.key = text, key
            audio = np.concatenate(take.audio)
            take.seconds, take.raw_text = len(audio) / SAMPLE_RATE, " ".join(take.raw)
            if keep:
                take.stem = self._recording_stem()
            what = (" pro agenta" if take.agent else " (pokyn pro úpravu)" if take.edit else
                    f" (povel {take.command.kind})" if take.command else "")
            # the text only when vocabulary learning (which reads it back from the log) is on
            log.info("Přepis %.1f s zvuku za %.2f s po puštění (kusů: %d)%s: %s%s", take.seconds,
                     time.perf_counter() - take.released_at, len(take.raw), what,
                     repr(text) if learn else f"{len(text)} znaků", f" + {key}" if key else "")
        except Exception as e:
            log.exception("Dokončení přepisu selhalo")
            self.bridge.transcribe_failed.emit(str(e), take)
            return
        if take.agent:
            self.bridge.agent_heard.emit(text, take.confirm_id, take)
        else:
            self.bridge.dictated.emit(take)
        if keep:  # after the text is on its way: writing the WAV took ~11 ms (up to 50) on the way to the window
            self._save_recording(audio, take.raw_text, take.stem)

    @staticmethod
    def _recording_stem() -> str:
        """The name a recording gets in recordings/ (its history entry knows it before it's written)."""
        stem = datetime.now().strftime("%Y%m%d-%H%M%S")
        if (config.RECORDINGS_DIR / f"{stem}.wav").exists():  # two in one second
            stem += "-2"
        return stem

    @staticmethod
    def _save_recording(audio, text, stem: str = ""):
        try:
            config.RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
            stem = config.RECORDINGS_DIR / (stem or Dictation._recording_stem())
            stem.with_suffix(".wav").write_bytes(to_wav(audio))
            stem.with_suffix(".txt").write_text(text.strip(), encoding="utf-8")
            for old in sorted(config.RECORDINGS_DIR.glob("*.wav"))[:-KEEP_RECORDINGS]:
                old.unlink()
                old.with_suffix(".txt").unlink(missing_ok=True)
        except Exception:
            log.exception("Uložení nahrávky selhalo")

    def _dictated(self, take: Take):
        """A dictation is transcribed. With the check before insertion (check_first) its text first waits for
        Claude; what's dictated meanwhile waits behind it, so everything goes in in the order it was said."""
        if self._wants_precheck(take):
            self._held_takes.append(take)
            try:
                self._precheck(take)
            except Exception:  # it goes in unchecked: left prechecking, it would hold itself and all after it for good
                log.exception("Kontrola přepisu před vložením nezačala")
                self._prechecked(take, {"error": ""})
        elif self._held_takes:
            self._held_takes.append(take)
        else:
            self._deliver(take)

    def _deliver(self, take: Take):
        """An instruction for an edit, a command ("Smaž to"), or text for the window."""
        if take.edit:
            self.pending -= 1
            self._edit_pending -= 1
            take.heard = True
            self._edit_ready(take)
            self.refresh()
        elif take.command:
            self.pending -= 1
            take.drop_checker()
            self.refresh()
            self._run_command(take.command, take)
        else:
            self._insert_text(take.text, take.key, take.target, take)

    def _insert_text(self, text, key, target=0, take: Take | None = None):
        self.pending -= 1
        landed = False
        try:  # the text first: nothing the button shows may hold it up or cost it (or those waiting behind it)
            landed = self._put_text(text, key, target, take)
        finally:
            try:
                self._landed = landed  # (refresh lets the button say so)
                self.refresh()
            except Exception:
                log.exception("Tlačítko se nepodařilo překreslit")

    def _put_text(self, text, key, target=0, take: Take | None = None, entry: history.Entry | None = None) -> bool:
        """Into the window that was in front when the recording ended, only if it still is (no text, and above all
        no Enter, for another chat or terminal). Otherwise, and where Windows won't let Orbit type (a window running
        as administrator), the text goes to the clipboard. A dictation (take) gets its history entry; text from the
        history (entry) keeps its own. What was typed goes on the trail, for "Smaž to". True when text went in."""
        if not text and not key:
            return False
        spoken = text
        if text and self.cfg["trailing_space"] and not text.endswith("\n") and key != "send":
            text += " "
        window = inserter.foreground()
        problem = ""
        if target == -1:  # a retry from Orbit's own menu: no window of the user's to type into
            problem = "Přepis je hotový"
        elif target and not inserter.same_window(target, window):
            problem = "Okno se mezitím změnilo"
        elif inserter.runs_as_admin(window):
            problem = "Okno běží jako správce a Windows do něj Orbitu nedovolí psát"
        typed = hold = False
        try:
            if problem:
                log.info("Text nevkládám: %s", problem)
                if take is not None:
                    take.drop_checker()
                if text.strip():
                    self.inserter.to_clipboard(text)
                    entry = self._remember(spoken, take, history.CLIPBOARD, target or window, key) or entry
                    entry_id = entry.id if entry else ""
                    self._notify(f"{problem}, text máš ve schránce (vlož ho Ctrl+V)."
                                 + (" Nebo klikni sem a vložím ho, kam teď píšeš." if entry_id else ""),
                                 title="Diktování",
                                 on_click=(lambda: self._insert_entry(entry_id)) if entry_id else None)
                elif key:
                    self._notify(f"{problem}, povel jsem neprovedl.", title="Diktování")
                return False
            if text and not self.inserter.insert(text, self.cfg["insert_mode"]):
                if take is not None:
                    take.drop_checker()
                self._remember(spoken, take, history.CLIPBOARD, window, key)
                self._notify("Windows nevzal všechny klávesy, text máš pro jistotu ve schránce (Ctrl+V).",
                             title="Diktování")
                return False  # no Enter after a text that may not be there
            typed = bool(text)
            if take is not None and typed:
                log.info("Diktát je v okně %s", take.times())
            # "Odešli" with the check on: Enter once the check's fix is in (_release_key), so the fixed text is sent
            hold = key == "send" and typed and take is not None and (take.checker is not None or take.late)
            if key and not hold:
                self._press(key, text)
        except Exception as e:
            log.exception("Vložení textu selhalo")
            self._notify(f"Text se nepodařilo vložit: {e}", error=True)
        if key and not hold:  # sent (Enter) or interrupted (Esc): nothing typed before it can be taken back
            self.trail.clear()
        if typed:
            entry = self._remember(spoken, take, history.INSERTED, window, key) or entry
            if not key or hold:
                if take is not None and not key:
                    self._redictated(spoken, window)
                self._typed(text, window, entry.id if entry else "")
            if take is not None and (take.checker is not None or take.late or take.unchecked):
                take.entry_id = entry.id if entry else ""
                take.typed = self.trail.items[-1] if (not key or hold) and self.trail.items else None
                if hold:
                    take.held_key = key
                    QTimer.singleShot(CHECK_SEND_WAIT_MS, lambda: self._release_key(take))
                if take.checker is not None:
                    self._run_check(take, spoken, window)
                if take.unchecked:  # fixed before it went in: what changed, and a way back
                    self._tell_fixed(take, entry)
        elif take is not None:
            take.drop_checker()
        if text:
            self._maybe_learn()
        return typed

    def _press(self, key: str, after_text: str = ""):
        said = "Odešli" if key == "send" else "Stop"
        self.inserter.press(key, after_text=after_text, on_skipped=lambda: self._notify(
            f"Okno se mezitím změnilo, povel „{said}“ jsem neprovedl.", title="Diktování"))

    def _release_key(self, take: Take):
        """The "Odešli" that waited for the check (its fix is in, it failed, or CHECK_SEND_WAIT_MS passed): Enter, if
        the dictation's window is still in front."""
        key, take.held_key = take.held_key, ""
        if not key:
            return
        if take.typed is None or not inserter.same_window(take.typed.window, inserter.foreground()):
            self._notify("Okno se mezitím změnilo, povel „Odešli“ jsem neprovedl.", title="Diktování")
            return
        self._press(key, ".")  # a short wait: what the check retyped may still be on its way into a terminal
        self.trail.clear()

    def _transcribe_failed(self, msg, take):
        """The transcription failed (the server died twice, it took too long): the recording is kept, a click on
        the bubble or the menu item transcribes it again."""
        retry = not take.agent and not take.edit and bool(take.audio)
        if take.agent:
            self._agent_state = self._agent_rest()
        else:
            self.pending -= 1
        if take.edit:
            self._edit_pending -= 1
            take.drop_rewriter()
        take.drop_checker()
        if retry:
            self._retry_take = take
            self.retry_action.setEnabled(True)
        self.refresh()
        self._notify(f"Přepis selhal: {msg}" + (" Klikni sem a zkusím ho znovu." if retry else ""), error=True,
                     on_click=self._retry_dictation if retry else None)

    def _retry_dictation(self):
        """The last dictation whose transcription failed, transcribed again as one piece, into the window in front."""
        take = self._retry_take
        if take is None:
            return
        if self.server_state != "ready":
            if self.server_state == "error":
                self._start_server()
            self._notify("Rozpoznávání řeči ještě není připravené, zkus to za chvilku znovu.",
                         title="Rozpoznávání řeči")
            return
        self._retry_take = None
        self.retry_action.setEnabled(False)
        again = Take(take.prompt)
        again.audio, again.spoken = [np.concatenate(take.audio)], True
        window = inserter.foreground()  # the bubble takes no focus; the tray menu does (then: the clipboard)
        again.released_at, again.target = time.perf_counter(), -1 if inserter.own_window(window) else window
        log.info("Přepisuji znovu diktát, který selhal (%.1f s)", len(again.audio[0]) / SAMPLE_RATE)
        self.pending += 1
        self.refresh()
        self._submit(self._transcribe_piece, again, trim_tail(again.audio[0], self.recorder.noise))
        self._submit(self._finish_take, again, list(self.cfg["replacements"]), self.cfg["voice_commands"],
                     self.cfg["keep_recordings"], self.cfg["learn_vocabulary"])

    # -- taking back and editing what was typed (editing.py, rewrite.py) -------------------------

    UNDO_WHY = {  # why the last dictation can't be acted on (editing.Trail.check)
        "empty": "Není s čím pracovat: poslední diktát už odešel (Enter), nebo Orbit zatím nic nenapsal.",
        "input": "Od diktátu přišla klávesa nebo klik, kurzor už může být jinde. Naslepo nic mazat nebudu, poslední "
                 "diktáty najdeš v menu Orbitu: Historie diktátů.",
        "window": "Poslední diktát je v jiném okně. Přepni se do něj a řekni to znovu.",
    }

    def _user_input(self):
        """Hook thread: the user's own key or click. After it what Orbit typed can't be taken back blindly."""
        self.trail.input_seen()
        if self._watching:
            self._watching = False
            self.bridge.input_seen.emit()  # the mouse hook a keyboard binding doesn't need goes again

    def _typed(self, text: str, window: int, entry_id: str = ""):
        """Orbit typed text into a window: on the trail, and the user's next key or click is watched for."""
        self.trail.push(editing.Typed(text, window, time.monotonic(), inserter.is_terminal(window), entry=entry_id),
                        inserter.same_window)
        self._watching = True
        self.ptt.watch_clicks(True)

    def _remember(self, text: str, take: Take | None, outcome: str, window: int, key: str = "", **more):
        """A dictation's history entry (text inserted again from the history keeps its own: take is None)."""
        if take is None or not text.strip():
            return None
        if take.unchecked:  # the check fixed it before it went in
            more.setdefault("unchecked", take.unchecked)
        if take.second_text:
            more.setdefault("second", take.second_text)
        entry = self.history.add(text.strip(), raw=take.raw_text, app=inserter.app_name(window), outcome=outcome,
                                 seconds=round(take.seconds, 1), recording=take.stem, key=key, **more)
        self._history_changed()
        return entry

    def _run_command(self, cmd: editing.Command, take: Take):
        log.info("Povel: %s", cmd.kind)
        if cmd.kind == editing.PASTE_AGAIN:
            self._paste_last(target=take.target)
        elif cmd.kind in (editing.DELETE, editing.SELECT):
            self._take_back(cmd.kind, take.target)

    def _take_back(self, kind: str, target: int):
        """"Smaž to" (Backspace over the last dictation, again for the one before it) and "Vyber to" (Shift+Left
        over it): only while the cursor is surely right after it (editing.Trail)."""
        title = "Smaž to" if kind == editing.DELETE else "Vyber to"
        window = inserter.foreground()
        if target and not inserter.same_window(target, window):
            self._notify("Okno se mezitím změnilo, nic jsem neudělal.", title=title)
            return
        top, why = self.trail.check(window, inserter.same_window)
        if top is None:
            self._notify(self.UNDO_WHY[why], title=title)
            return
        if top.terminal and kind == editing.SELECT:
            self._notify("V terminálu text označovat neumím. Smazat ho jde: „Smaž to“.", title=title)
            return
        if top.terminal and not editing.terminal_safe(top.text):
            self._notify("Delší text v terminálu nesmažu: Claude Code ho mohl sbalit do jednoho bloku a smazal bych i "
                         "to, co bylo před ním. Řádek smaže Ctrl+U.", title=title)
            return
        if kind == editing.SELECT and top.selected:
            return
        count = 1 if top.selected else editing.keystrokes(top.text)  # a selection goes with one Backspace
        if count > editing.MAX_DELETE_CHARS:
            self._notify("Diktát je na smazání po znacích moc dlouhý, smaž ho prosím ručně.", title=title)
            return

        def go(ok: bool):
            again, _ = self.trail.check(inserter.foreground(), inserter.same_window)
            if not ok:
                self._notify("Pusť Ctrl a Shift, pak to řekni znovu.", title=title)
            elif again is not top:
                self._notify("Mezitím přišla klávesa nebo klik, nic jsem neudělal.", title=title)
            elif kind == editing.DELETE:
                if inserter.delete_back(count):
                    self.trail.pop()
                    log.info("Smazán poslední diktát (%d znaků)", count)
                else:
                    self._notify("Windows nevzal všechny klávesy, diktát možná nezmizel celý.", title=title)
            elif inserter.select_back(count):
                top.selected = True
                log.info("Označen poslední diktát (%d znaků)", count)
        self.inserter.when_keys_up(go, self._ptt_key())

    def _paste_last(self, target: int = 0, from_menu: bool = False):
        """"Vlož to znovu" (into the window it was said in), or the menu item (into the window in front once the
        menu has gone; from the tray that's the taskbar: then the clipboard)."""
        entry = self.history.last()
        if entry is None:
            self._notify("Zatím není co vložit, žádný diktát tu ještě není.", title="Diktování")
        elif from_menu:
            QTimer.singleShot(200, lambda: self._insert_entry(entry.id))
        else:
            self._put_text(entry.best, "", target, entry=entry)

    def _copy_last(self):
        entry = self.history.last()
        if entry is None:
            self._notify("Zatím není co kopírovat, žádný diktát tu ještě není.", title="Diktování")
            return
        self.inserter.to_clipboard(entry.best)
        self._notify("Poslední diktát máš ve schránce (vlož ho Ctrl+V).", title="Diktování")

    def _insert_entry(self, entry_id: str):
        """A text from the history (its window, the bubble of a text that went to the clipboard, the menu): into the
        window in front, unless that's Orbit's own or the taskbar."""
        entry = self.history.get(entry_id)
        if entry is None:
            return
        window = inserter.foreground()
        if not window or inserter.own_window(window) or inserter.is_shell(window):
            self.inserter.to_clipboard(entry.best)
            self._notify("Nevím, kam text vložit, máš ho ve schránce (vlož ho Ctrl+V).", title="Diktování")
            return
        self.inserter.when_keys_up(lambda ok: self._put_text(entry.best, "", window, entry=entry), self._ptt_key())

    # edit mode: Ctrl or Shift held with the dictation key

    def _probe_selection(self, take: Take):
        """What's selected in the window (Ctrl+Insert), once the user lets go of Ctrl and Shift."""
        def copied(text):
            take.selection, take.selection_done = text, True
            self._edit_ready(take)

        def keys_up(ok: bool):
            if not ok:  # still held: no Ctrl+Insert (it would be Ctrl+Shift+Insert)
                take.selection_done = True
                self._edit_ready(take)
                return
            take.probed_at = time.monotonic()
            self.inserter.copy_selection(copied)
        self.inserter.when_keys_up(keys_up, self._ptt_key())

    def _edit_ready(self, take: Take):
        """The instruction and the selection are both known: a command, a replacement Orbit does itself, or Claude."""
        if not (take.heard and take.selection_done) or take.edit_begun:
            return
        take.edit_begun = True
        title = "Úprava textu"
        instruction = take.text.strip()
        if not instruction:
            take.drop_rewriter()
            return
        window = inserter.foreground()
        if take.target and not inserter.same_window(take.target, window):
            take.drop_rewriter()
            self._notify("Okno se mezitím změnilo, úpravu jsem neprovedl.", title=title)
            return
        cmd = take.command
        if cmd and cmd.kind != editing.REPLACE:  # "Smaž to" with Ctrl held is still "Smaž to"
            take.drop_rewriter()
            self._run_command(cmd, take)
            return
        top, why = self.trail.check(window, inserter.same_window)
        if take.selection is not None:
            scope, source = rewrite.SELECTION, take.selection
        elif top is not None and not top.selected:
            scope, source = rewrite.LAST, top.text
        else:
            scope, source = rewrite.NOTHING, ""
        if cmd and source and (done := editing.replace(source, cmd)):
            take.drop_rewriter()
            new, wrong, right = done
            log.info("Úprava textu: náhrada slov (%s)", scope)
            self._apply_edit(take, scope, source, new, top,
                             lambda entry: self._corrected([(wrong, right)], learning.BY_VOICE, new.strip()))
            return
        if cmd and not source:
            take.drop_rewriter()
            self._notify(self.UNDO_WHY[why] if why in ("input", "window") else
                         "Není v čem nahrazovat. Označ text, nebo to řekni hned po diktátu.", title=title)
            return
        if not self.claude.connected:
            take.drop_rewriter()
            self._notify("Tenhle pokyn umí jen Claude a ten není připojený (Nastavení › Claude). Bez něj umím "
                         "„Nahraď X za Y“, „Smaž to“ a „Vyber to“.", title=title)
            return
        if len(source) > rewrite.MAX_SOURCE_CHARS:
            take.drop_rewriter()
            self._notify(f"Označený text je na úpravu moc dlouhý (víc než {rewrite.MAX_SOURCE_CHARS} znaků).",
                         title=title)
            return
        rewriter, take.rewriter = take.rewriter or rewrite.Rewriter(self.cfg["name"], self.cfg["about"]), None
        app = inserter.app_name(window)
        self._rewriting += 1
        self.refresh()
        log.info("Úprava textu přes Clauda (%s, %d znaků)", scope, len(source))

        def run():
            try:
                result = rewriter.run(instruction, source.rstrip(), scope, app)
            except Exception as e:
                log.warning("Úprava textu selhala: %s", e, exc_info=not isinstance(e, claude_cli.ClaudeError))
                self.bridge.rewrite_failed.emit(take, str(e))
                return
            self.bridge.rewritten.emit(take, (scope, source, top, result))
        threading.Thread(target=run, daemon=True).start()  # a daemon: quitting Orbit mustn't wait for Claude

    def _rewritten(self, take: Take, data):
        self._rewriting -= 1
        self.refresh()
        scope, source, top, result = data
        title = "Úprava textu"
        if not result.text:
            self._notify(result.problem or "Claude nic nevrátil, text zůstal, jak byl.", title=title)
            return
        # the space after the last dictation stays where it was
        new = result.text + source[len(source.rstrip()):] if scope == rewrite.LAST else result.text
        if new == source:
            self._notify(result.problem or "Claude na textu nic nezměnil.", title=title)
            return
        log.info("Úprava textu hotová (%d → %d znaků)", len(source), len(new))
        replace = take.command is not None and take.command.kind == editing.REPLACE

        def done(entry):
            fixes = editing.word_changes(source, new) if replace and scope != rewrite.NOTHING else []
            if fixes:  # "Nahraď X za Y" that only Claude understood: still a correction of the recognition
                self._corrected(fixes, learning.BY_VOICE, new.strip())
            elif scope == rewrite.NOTHING:
                self._notify(f"Napsáno podle pokynu „{take.text.strip()}“. Klikni sem a zase to smažu.", title=title,
                             kind="done", on_click=lambda: self._revert_edit(entry.id))
            else:
                self._notify(f"Hotovo: „{take.text.strip()}“. Klikni sem a vrátím původní text.", title=title,
                             kind="done", on_click=lambda: self._revert_edit(entry.id))
        self._apply_edit(take, scope, source, new, top, done)

    def _rewrite_failed(self, take: Take, msg: str):
        self._rewriting -= 1
        self.refresh()
        self._notify(f"Úprava se nepovedla: {msg}", error=True, title="Úprava textu")

    def _apply_edit(self, take: Take, scope: str, source: str, new: str, top: editing.Typed | None, on_done):
        """The edited text instead of the old one: over the selection (pasted: replaces it, and where the selection
        isn't in a text field nothing happens, while typed letters could be a web page's shortcuts), over the last
        dictation (Backspace from where they differ, then the rest), or at the cursor. When it can't go there safely
        (another window, a key or click meanwhile) it goes to the clipboard."""
        title = "Úprava textu"
        original = source.strip()
        window = inserter.foreground()

        def to_clipboard(reason: str):
            self.inserter.to_clipboard(new.strip())
            self._remember(new, take, history.CLIPBOARD, window, instruction=take.text.strip(), original=original)
            self._notify(f"{reason}, upravený text máš ve schránce (vlož ho Ctrl+V).", title=title)

        if take.target and not inserter.same_window(take.target, window):
            to_clipboard("Okno se mezitím změnilo")
            return
        if inserter.runs_as_admin(window):
            to_clipboard("Okno běží jako správce a Windows do něj Orbitu nedovolí psát")
            return

        def go(ok: bool):
            if not ok:
                to_clipboard("Ctrl nebo Shift zůstal držený")
                return
            now = inserter.foreground()
            if take.target and not inserter.same_window(take.target, now):
                to_clipboard("Okno se mezitím změnilo")
                return
            if scope == rewrite.SELECTION:
                if self.trail.last_input > take.probed_at:
                    to_clipboard("Mezitím přišla klávesa nebo klik, takže text už nemusí být označený")
                    return
                text, ok = new, self.inserter.insert(new, "paste")
            elif scope == rewrite.LAST:
                current, _ = self.trail.check(now, inserter.same_window)
                if current is not top:
                    to_clipboard("Mezitím přišla klávesa nebo klik")
                    return
                if top.terminal and not editing.terminal_safe(top.text):
                    to_clipboard("Delší text v terminálu nepřepíšu (Claude Code ho mohl sbalit do jednoho bloku)")
                    return
                same = len(os.path.commonprefix([source, new]))
                ok = inserter.delete_back(editing.keystrokes(source[same:]))
                ok = ok and (not new[same:] or self.inserter.insert(new[same:], self.cfg["insert_mode"]))
                text = new
            else:
                text = new + (" " if self.cfg["trailing_space"] and not new.endswith("\n") else "")
                ok = self.inserter.insert(text, self.cfg["insert_mode"])
            if not ok:
                self._notify("Windows nevzal všechny klávesy, upravený text máš pro jistotu ve schránce (Ctrl+V).",
                             title=title)
                self.inserter.to_clipboard(new.strip())
                return
            entry = self._remember(new, take, history.INSERTED, now, instruction=take.text.strip(), original=original)
            if scope == rewrite.LAST:  # the same place on the trail, with the new text
                top.text, top.at, top.selected, top.entry = new, time.monotonic(), False, entry.id if entry else ""
                self._watching = True
                self.ptt.watch_clicks(True)
            else:
                self._typed(text, now, entry.id if entry else "")
            if entry:
                on_done(entry)
        self.inserter.when_keys_up(go, self._ptt_key())

    def _revert_edit(self, entry_id: str):
        """The edit's bubble was clicked: the text from before it back (only while it's surely still right before
        the cursor; otherwise the original goes to the clipboard)."""
        entry = self.history.get(entry_id)
        if entry is None:
            return
        window = inserter.foreground()
        top, why = self.trail.check(window, inserter.same_window)

        def fallback(reason: str):
            if entry.original:
                self.inserter.to_clipboard(entry.original)
                self._notify(f"{reason}, původní text máš ve schránce (vlož ho Ctrl+V).", title="Úprava textu")
            else:
                self._notify(reason + ".", title="Úprava textu")

        if top is None or top.entry != entry_id:
            fallback("Text už není hned před kurzorem" if why in ("", "empty") else
                     "Od úpravy přišla klávesa nebo klik" if why == "input" else "Upravený text je v jiném okně")
            return
        if top.terminal and not editing.terminal_safe(top.text):
            fallback("Delší text v terminálu nepřepíšu")
            return

        def go(ok: bool):
            again, _ = self.trail.check(inserter.foreground(), inserter.same_window)
            if not ok or again is not top:
                fallback("Mezitím přišla klávesa nebo klik")
                return
            tail = top.text[len(top.text.rstrip()):]
            old = entry.original + tail if entry.original else ""
            same = len(os.path.commonprefix([top.text, old]))
            inserter.delete_back(editing.keystrokes(top.text[same:]))
            if old[same:]:
                self.inserter.insert(old[same:], self.cfg["insert_mode"])
            if old:
                top.text, top.at, top.entry = old, time.monotonic(), ""
            else:
                self.trail.pop()
            log.info("Úprava textu vrácena")
        self.inserter.when_keys_up(go, self._ptt_key())

    # corrections: what Whisper wrote and what the user meant (learning.py)

    def _corrected(self, pairs: list[tuple[str, str]], source: str, context: str = ""):
        """The user's own corrections: kept for vocabulary learning, and a bubble offers to fix them every time."""
        kept = [(w, r) for w, r in pairs if learning.add_correction(w, r, context, source)]
        if not kept:
            return
        if source != learning.REDICTATED:  # a guess from saying it again: only for learning, no bubble
            shown = ", ".join(f"{w} → {r}" for w, r in kept[:4])
            self._notify(f"Opraveno: {shown}. Klikni sem a budu to tak opravovat vždycky.", title="Oprava",
                         kind="done", on_click=lambda: self._always_fix(kept))
        self._maybe_learn()

    def _always_fix(self, pairs: list[tuple[str, str]]):
        """The correction's bubble was clicked: a fix of letter case into the vocabulary ("claude" → "Claude"),
        another into the replacements, applied to every dictation from now on."""
        if self.dialog is not None:  # Uložit there would write over it
            self._notify("Nejdřív zavři nastavení, pak klikni na opravu znovu.", title="Slovník")
            return
        words = [r for w, r in pairs if w.lower() == r.lower()]
        fixes = [[w, r] for w, r in pairs if w.lower() != r.lower()]
        merged = vocab.merge(self.cfg["vocabulary"], self.cfg["replacements"], words, fixes)
        self.cfg.update(vocabulary=merged.vocabulary, replacements=merged.replacements)
        config.save(self.cfg)
        log.info("Opravy z diktátu do slovníku: + %d slov, + %d oprav", len(merged.added_words),
                 len(merged.added_fixes))
        self._notify(vocab.describe(merged), title="Slovník", kind="done")

    def _redictated(self, text: str, window: int):
        """A dictation right after "Smaž to" into the same place, much like the deleted one: what differs is most
        likely what Whisper got wrong the first time (a weaker hint than a correction, for learning only)."""
        deleted, self.trail.deleted = self.trail.deleted, None
        if not deleted or time.monotonic() - self.trail.deleted_at > REDICTATE_S or \
                not inserter.same_window(deleted.window, window):
            return
        if not REDICTATE_SIMILAR <= editing.similar(deleted.text, text) < 1:
            return
        pairs = [(w, r) for w, r in editing.word_changes(deleted.text, text) if w.lower() != r.lower()]
        if pairs:
            self._corrected(pairs, learning.REDICTATED, text.strip())

    # the transcript check (check.py, canary.py): Claude fixes the misheard words once the text is in the window

    def _apply_check_setting(self):
        """The second recognizer runs (its own process, the model loaded) while the check is on and wants it; a model
        not downloaded yet is downloaded first. Switched off, the check's Claude ends too."""
        if not self.cfg["check_transcripts"]:
            check.close()
        want = self.cfg["check_transcripts"] and self.cfg["second_opinion"] and canary.available()
        if want and not canary.downloaded():
            if not self.downloads.running(canary.KEY):
                self.downloads.start(canary.KEY)
            want = False
        if want and self.second_opinion is None:
            self.second_opinion = canary.SecondOpinion()
            self.second_opinion.start()
        elif not want and self.second_opinion is not None:
            self.second_opinion.close()
            self.second_opinion = None

    def _start_check(self, take: Take):
        """The check's Claude, if none waits already, starts while the user talks (its start-up then costs nothing);
        not asked when the dictation turns out to be a command, an instruction or nothing."""
        if take.agent or take.edit or not self.cfg["check_transcripts"] or not self.claude.connected:
            return
        take.checker = check.Checker(self.cfg["name"], self.cfg["about"], self.cfg["vocabulary"])
        try:
            take.checker.start()
        except claude_cli.ClaudeError as e:
            log.warning("Claude pro kontrolu přepisu nejde spustit: %s", e)
            take.checker = None

    def _run_check(self, take: Take, text: str, window: int):
        """The dictation is in the window: Claude checks it in a thread (with the second recognizer's text once
        that's there), the answer comes back in _checked."""
        checker, take.checker = take.checker, None
        if not check.worth_checking(text):
            checker.cancel()
            take.drop_checker()
            self._release_key(take)
            return
        items = self.trail.items
        k = next((i for i, item in enumerate(items) if item is take.typed), len(items))
        before = items[k - 1].text if k > 0 else ""  # what was dictated into that place just before: context
        app = inserter.app_name(window)
        second_text = self._second_text_of(take)

        def run():
            second = take.second_text or second_text()
            t0 = time.perf_counter()
            try:
                fixed = checker.run(text, second, before, app)
            except Exception as e:
                log.warning("Kontrola přepisu selhala: %s", e, exc_info=not isinstance(e, claude_cli.ClaudeError))
                self.bridge.checked.emit(take, {"error": str(e), "second": second})
                return
            self.bridge.checked.emit(take, {"text": text, "fixed": fixed, "second": second,
                                            "seconds": time.perf_counter() - t0})
        threading.Thread(target=run, daemon=True).start()  # a daemon: quitting Orbit mustn't wait for Claude

    def _second_text_of(self, take: Take, before_typing: bool = False):
        """A function giving (blocking, in a worker thread) the second recognizer's text of the take as Whisper's
        is made of its own: "" when there's none, a piece is missing or it takes too long. before_typing: the user
        waits for the text, so only a moment more than Whisper took (canary.SecondOpinion.grace_s)."""
        futures, until = list(take.second), take.released_at + CHECK_SECOND_WAIT_S
        if before_typing:
            until = take.heard_at + getattr(self.second_opinion, "grace_s", 3.0)
        replacements, commands = list(self.cfg["replacements"]), self.cfg["voice_commands"]

        def wait() -> str:
            if not futures:
                return ""
            try:
                texts = [f.result(timeout=max(0.05, until - time.perf_counter())) for f in futures]
            except Exception as e:  # took too long, or cancelled
                log.info("Kontrola přepisu bez druhého rozpoznávače (%s)", type(e).__name__)
                return ""
            if not all(t is not None for t in texts):  # a piece missing would make it look wrong
                return ""
            second = apply_replacements(" ".join(clean_text(t) for t in texts).strip(), replacements)
            if commands:  # its "Odešli" or "nový řádek" as Whisper's text has it
                second = terminal_command(apply_voice_commands(second))[0]
            return second
        return wait

    # ... before the text goes into the window (check_first): no wrong text first and a fix after it

    def _wants_precheck(self, take: Take) -> bool:
        return (take.checker is not None and self.cfg["check_first"] and not take.edit and not take.command
                and not take.agent and check.worth_checking(take.text))

    def _precheck(self, take: Take):
        """Where the two recognizers write the same, the text goes in at once (and is checked after, as without
        check_first); where they differ, Whisper's mistakes usually are, so Claude's fix is waited for (up to
        PRECHECK_WAIT_S) and the fixed text goes in. Pepa 24 Oct: "chtěl bych, aby se to rovnou napsalo opravené,
        a ne první špatně"."""
        take.prechecking = True
        window = take.target if take.target and take.target != -1 else inserter.foreground()
        top, _ = self.trail.check(window, inserter.same_window)
        before, app, text = top.text if top else "", inserter.app_name(window), take.text
        second_text, checker = self._second_text_of(take, before_typing=True), take.checker

        def run():
            t0 = time.perf_counter()
            second = second_text()
            take.second_text, take.second_s = second, time.perf_counter() - t0
            if second and check.same_words(text, second):
                self.bridge.prechecked.emit(take, {"agree": True})
                return
            lock, done, box = threading.Lock(), threading.Event(), {}
            self.bridge.asking.emit(take)

            def ask():
                t0 = time.perf_counter()
                try:
                    answer = {"text": text, "fixed": checker.run(text, second, before, app), "second": second}
                except Exception as e:
                    log.warning("Kontrola přepisu selhala: %s", e, exc_info=not isinstance(e, claude_cli.ClaudeError))
                    answer = {"error": str(e), "second": second}
                answer["seconds"] = time.perf_counter() - t0
                with lock:
                    box.update(answer)
                    done.set()
                    late = box.get("late")
                if late:  # it went in as Whisper wrote it meanwhile: the fix goes into the window now
                    self.bridge.checked.emit(take, answer)
            t0 = time.perf_counter()
            threading.Thread(target=ask, daemon=True).start()
            done.wait(PRECHECK_WAIT_S)
            take.claude_s = time.perf_counter() - t0
            with lock:
                if not done.is_set():
                    box["late"] = True
                self.bridge.prechecked.emit(take, dict(box))  # (under the lock: a late fix is sent after its text)

        def safely():
            try:
                run()
            except Exception as e:  # without an answer this text would wait for good, and all after it
                log.exception("Kontrola přepisu před vložením selhala")
                self.bridge.prechecked.emit(take, {"error": str(e)})
        threading.Thread(target=safely, daemon=True).start()  # a daemon: quitting Orbit mustn't wait for Claude

    def _asking(self, take: Take):
        if take.prechecking:
            take.asking = True
            self.refresh()

    def _prechecked(self, take: Take, result: dict):
        take.prechecking = take.asking = False
        try:
            if result.get("agree"):
                log.info("Kontrola přepisu: Whisper i druhý rozpoznávač píšou totéž, vkládám hned")
            else:
                take.checker = None  # asked already: no second check after it goes in
                if result.get("late"):
                    take.late = True
                    log.info("Kontrola přepisu nestihla %d s, vkládám text Whisperu, oprava přijde do okna",
                             PRECHECK_WAIT_S)
                elif "error" not in result:
                    fixed = result.get("fixed")
                    pairs = check.changes(take.text, fixed) if fixed else []
                    outcome = "odpověď zahozena (nebyla to oprava)" if not fixed else "beze změny" if not pairs else \
                        f"{len(pairs)} změn" + (f" {pairs}" if self.cfg["learn_vocabulary"] else "")
                    log.info("Kontrola přepisu před vložením za %.1f s%s: %s", result.get("seconds", 0),
                             " (s Canary)" if result.get("second") else "", outcome)
                    if pairs:
                        take.unchecked, take.text = take.text, fixed
        finally:
            self._release_held()
            self.refresh()

    def _release_held(self):
        """What waited for the check goes into the window, in order, up to the first one still being checked."""
        while self._held_takes and not self._held_takes[0].prechecking:
            take = self._held_takes.pop(0)
            try:
                self._deliver(take)
            except Exception:  # (what's behind it still goes in)
                log.exception("Diktát se nepodařilo dokončit")
                self.trail.clear()  # it may be in the window without us knowing: nothing gets deleted or fixed over it

    def _tell_fixed(self, take: Take, entry):
        """A quiet bubble for a text the check fixed before it went in: what changed, and a click takes it back."""
        shown = check.summary(check.changes(take.unchecked, take.text))
        self._notify(f"Opraveno: {shown}. Klikni sem a vrátím, co napsal Whisper.", title="Kontrola přepisu",
                     kind="done", quiet=True, on_click=(lambda: self._revert_check(entry.id)) if entry else None)

    def _checked(self, take: Take, result: dict):
        """The check is back: the fixed words into the window in place of the misheard ones (while that's safe),
        else its fix is kept in the history and the bubble offers it on the clipboard."""
        entry = self.history.get(take.entry_id) if take.entry_id else None
        if entry is not None and result.get("second"):
            self.history.update(entry, second=result["second"])
        if "error" in result:
            self._release_key(take)
            return
        text, fixed = result["text"], result["fixed"]
        pairs = check.changes(text, fixed) if fixed else []
        if not fixed:
            outcome = "odpověď zahozena (nebyla to oprava)"
        elif not pairs:
            outcome = "beze změny"
        else:  # the words only when vocabulary learning (which reads the log) is on
            outcome = f"{len(pairs)} změn" + (f" {pairs}" if self.cfg["learn_vocabulary"] else "")
        log.info("Kontrola přepisu za %.1f s%s: %s", result["seconds"], " (s Canary)" if result["second"] else "",
                 outcome)
        if not pairs:  # nothing to fix, an answer that wasn't a list of fixes, or punctuation only
            self._release_key(take)
            return
        shown = check.summary(pairs)
        title = "Kontrola přepisu"

        def not_applied(why: str):
            log.info("Kontrola přepisu: oprava zůstala mimo okno (%s)", why)
            if entry is not None:
                self.history.update(entry, checked=fixed)
                self._history_changed()
            self._notify(f"Opravil bych: {shown}. {why}, text v okně jsem nechal. Klikni sem a opravený text dám do "
                         "schránky.", title=title, quiet=True, on_click=lambda: self.inserter.to_clipboard(fixed))
            self._release_key(take)

        def applied():
            if entry is not None:
                self.history.update(entry, text=fixed, unchecked=text, checked="")
                self._history_changed()
            self._notify(f"Opraveno: {shown}. Klikni sem a vrátím původní.", title=title, kind="done", quiet=True,
                         on_click=(lambda: self._revert_check(entry.id)) if entry is not None else None)
            self._release_key(take)

        typed = take.typed
        if typed is None:
            not_applied("Text už odešel")
            return
        lead, tail = typed.text[:len(typed.text) - len(typed.text.lstrip())], typed.text[len(typed.text.rstrip()):]
        self._retype(typed, lead + fixed + tail, applied, not_applied)

    def _revert_check(self, entry_id: str):
        """The check's bubble was clicked: the text from before its fix back (where it's still safe, else on the
        clipboard)."""
        entry = self.history.get(entry_id)
        if entry is None or not entry.unchecked:
            return
        typed = next((item for item in self.trail.items if item.entry == entry_id), None)
        original, fixed = entry.unchecked, entry.text

        def failed(why: str):
            self.inserter.to_clipboard(original)
            self._notify(f"{why}, původní text máš ve schránce (vlož ho Ctrl+V).", title="Kontrola přepisu")

        def done():
            self.history.update(entry, text=original, unchecked="", checked=fixed)
            self._history_changed()
            log.info("Oprava z kontroly přepisu vrácena")

        if typed is None:
            failed("Text už není hned před kurzorem")
            return
        lead, tail = typed.text[:len(typed.text) - len(typed.text.lstrip())], typed.text[len(typed.text.rstrip()):]
        self._retype(typed, lead + original + tail, done, failed)

    def _retype(self, typed: editing.Typed, new: str, on_done, on_failed):
        """A text Orbit typed (on the trail) becomes `new` in its window: Backspace back to where they differ, over
        what was dictated after it too, and the rest typed again. Only while that's surely right before the cursor
        (the same window, no key or click of the user's since: editing.Trail); on_failed(why) otherwise."""
        def place() -> tuple[int, str]:
            top, why = self.trail.check(inserter.foreground(), inserter.same_window)
            if top is None:
                return -1, {"input": "Mezitím přišla klávesa nebo klik", "window": "Okno se mezitím změnilo"}.get(
                    why, "Text už odešel")
            items = self.trail.items
            k = next((i for i, item in enumerate(items) if item is typed), -1)
            if k < 0:
                return -1, "Text už odešel"
            if any(item.selected for item in items[k:]):
                return -1, "Text je označený"
            if any(item.terminal for item in items[k:]) and                     not editing.terminal_safe("".join(item.text for item in items[k:])):
                return -1, "Delší text v terminálu nepřepíšu (Claude Code ho mohl sbalit do jednoho bloku)"
            return k, ""

        k, why = place()
        if k < 0:
            on_failed(why)
            return

        def go(ok: bool):
            if not ok:
                on_failed("Ctrl nebo Shift zůstal držený")
                return
            k, why = place()
            if k < 0:
                on_failed(why)
                return
            items = self.trail.items
            after = "".join(item.text for item in items[k + 1:])
            old, now = typed.text + after, new + after
            same = len(os.path.commonprefix([old, now]))
            count = editing.keystrokes(old[same:])
            if count > editing.MAX_DELETE_CHARS:
                on_failed("Text je na přepsání po znacích moc dlouhý")
                return
            ok = inserter.delete_back(count) and (not now[same:] or self.inserter.insert(now[same:],
                                                                                         self.cfg["insert_mode"]))
            typed.text = new
            if not ok:
                self._notify("Windows nevzal všechny klávesy, text v okně možná není celý. Opravený máš ve schránce "
                             "(Ctrl+V).", error=True, title="Kontrola přepisu")
                self.inserter.to_clipboard(now.strip())
                return
            on_done()
        self.inserter.when_keys_up(go, self._ptt_key())

    # the history window

    def open_history(self):
        window = self.history_window
        if window is None:
            window = self.history_window = HistoryWindow(self.history, config.RECORDINGS_DIR)
            window.insert_requested.connect(self._insert_entry)
            window.copy_requested.connect(self._copy_entry)
            window.retranscribe_requested.connect(self._retranscribe_entry)
            window.correction_saved.connect(self._entry_corrected)
            window.remove_requested.connect(lambda entry_id: (self.history.remove(entry_id), window.refresh()))
            window.clear_requested.connect(lambda: (self.history.clear(), window.refresh()))
        window.refresh()
        window.showNormal()
        window.raise_()
        window.activateWindow()

    def _history_changed(self, select: str | None = None, status: str = ""):
        if self.history_window is not None and self.history_window.isVisible():
            self.history_window.refresh(select, status)

    def _copy_entry(self, entry_id: str):
        entry = self.history.get(entry_id)
        if entry:
            self.inserter.to_clipboard(entry.best)

    def _entry_corrected(self, entry_id: str, text: str):
        """The user corrected a text in the history: what changed in a dictation is a correction for learning (an
        edit's result is Claude's text, not Whisper's: just saved)."""
        entry = self.history.get(entry_id)
        if entry is None:
            return
        before = entry.best
        self.history.update(entry, corrected=text)
        fixes = [] if entry.instruction else editing.word_changes(before, text)
        self._history_changed(entry_id, "Oprava uložená." + (" Opravená slova si Orbit vezme do učení slovníku."
                                                             if fixes else ""))
        if fixes:
            self._corrected(fixes, learning.IN_HISTORY, text)

    def _retranscribe_entry(self, entry_id: str):
        """Its recording transcribed again, with today's vocabulary (in the transcription worker, after any
        dictation in progress)."""
        entry = self.history.get(entry_id)
        if entry is None or not entry.recording:
            return
        if self.server_state != "ready":
            self._history_changed(entry_id, "Rozpoznávání řeči ještě není připravené, zkus to za chvilku.")
            return
        wav = config.RECORDINGS_DIR / f"{entry.recording}.wav"
        prompt, replacements = build_prompt(self.cfg["vocabulary"]), list(self.cfg["replacements"])
        commands = self.cfg["voice_commands"] and not entry.instruction

        def run():
            try:
                with wave.open(str(wav), "rb") as w:
                    audio = np.frombuffer(w.readframes(w.getnframes()), np.int16)
                raw = self.server.transcribe(trim_tail(audio, self.recorder.noise), prompt)
                text = apply_replacements(clean_text(raw), replacements)
                if commands:
                    text = terminal_command(apply_voice_commands(text))[0]
                self.bridge.retranscribed.emit(entry_id, {"text": text, "raw": raw.strip()})
            except Exception as e:
                log.warning("Nový přepis nahrávky selhal: %s", e)
                self.bridge.retranscribed.emit(entry_id, {"error": str(e)})
        self._submit(run)

    def _retranscribed(self, entry_id: str, result: dict):
        entry = self.history.get(entry_id)
        if entry is None:
            return
        if result.get("error"):
            self._history_changed(entry_id, f"Přepis se nepovedl: {result['error']}")
            return
        same = result["text"].strip() == entry.text.strip()
        self.history.update(entry, text=result["text"].strip(), raw=result["raw"], corrected="")
        self._history_changed(entry_id, "Přepsáno znovu, vyšlo to stejně." if same else "Přepsáno znovu.")

    # -- Claude Code sessions ---------------------------------------------------------------

    def _apply_sessions_setting(self):
        """The session overview and reading artifacts aloud both need Orbit's hooks in Claude Code, which are added
        only with the user's yes (claude_hooks) and only while Claude Code is connected. Not connected (or not
        checked yet): the hooks aren't touched either way and nothing is polled."""
        on = self.cfg["claude_hooks"] and (self.cfg["show_sessions"] or self.cfg["read_artifacts"])
        if not self.claude.connected or (on and not paths.claude_dir().is_dir()):  # never create Claude's folder
            on = False
        elif self._cfg_doubtful and not on:
            pass  # a "no" only because config.json couldn't be read: the hooks stay as they are
        else:
            try:
                if claude_settings.set_hooks(on) and on:
                    self._notify("Orbit se napojil na Claude Code: přehled relací a čtení artefaktů.")
            except claude_settings.SettingsError as e:
                self._notify(str(e), error=True)
            except Exception as e:
                log.exception("Úprava hooků Claude Code selhala")
                self._notify(f"Nepodařilo se upravit nastavení Claude Code: {e}", error=True)
        if on:
            self.session_timer.start()
            self._poll_sessions()
        else:
            self.session_timer.stop()
        if not (on and self.cfg["show_sessions"]):
            self.button.set_sessions([])
            self.button.set_attention(False)
            # no overview, no colours: the windows Orbit tinted get their own background back
            tinted, self._tinted = [(pid, None) for pid, bg in self._tinted.items() if bg], {}
            if tinted:
                colors.tint_sessions(tinted)

    def _poll_sessions(self):
        for pub in artifacts.take_new():
            if not self.cfg["read_artifacts"]:
                artifacts.done(pub)
                continue
            log.info("Relace ve složce %s zveřejnila artefakt", pub.name)
            log.debug("Artefakt %s (%s)", pub.url or "?", pub.path)
            # a daemon thread: quitting Orbit mustn't wait for Claude
            threading.Thread(target=self._summarize_artifact, args=(pub,), daemon=True).start()
        if not self.cfg["show_sessions"]:
            return
        for session_id, task, ok, text in self.stopper.answers():
            self._shell_stopped(session_id, task, ok, text)
        changes = self.tracker.poll()
        current = sorted(self.tracker.sessions.values(), key=lambda s: (s.folder.lower(), s.started))
        self._watch_model_switches(current)
        self._drive_autopilot(current)
        self.button.set_sessions(current)
        self.button.set_attention(any(s.state == "waiting" for s in current))
        self._tint_sessions(current)
        for s, state in changes:
            self._session_changed(s, state)

    def _tint_sessions(self, current: list[sessions.Session]):
        """Each session's terminal background in its folder's colour (tint_sessions), once per session and colour;
        switched off, the ones Orbit tinted get their own background back. A new session gets it within a second."""
        pairs = []
        for s in current:
            if not s.pid:
                continue
            color = colors.color_for(s.cwd or s.folder, self.cfg["folder_colors"])
            want = colors.shade(color) if self.cfg["tint_sessions"] else None
            if want != self._tinted.get(s.pid):
                pairs.append((s.pid, want))
                self._tinted[s.pid] = want
        alive = {s.pid for s in current}
        self._tinted = {pid: bg for pid, bg in self._tinted.items() if pid in alive}
        if pairs:
            try:
                colors.tint_sessions(pairs)
            except OSError:
                log.exception("Obarvení oken relací selhalo")

    def _show_folder_menu(self, folder: str, session_id: str, pos: QPoint):
        """A right click on a session in the panel: its background shells to stop, its model, its folder's colour
        (the panel and, with tint_sessions, its terminals), then Orbit's own menu."""
        menu = QMenu()
        menu.setToolTipsVisible(True)
        s = self.tracker.sessions.get(session_id)
        if s and s.shells:
            self._fill_shell_menu(menu, s)
            menu.addSeparator()
        if s:
            self._fill_model_menu(menu, s)
            menu.addSeparator()
        fill_color_menu(menu, folder, self.cfg["folder_colors"],
                        lambda color: self._set_folder_color(colors.key(folder), color))
        menu.addSeparator()
        self.menu.setTitle("Orbit")
        menu.addMenu(self.menu)
        self._folder_menu = menu  # (kept while it's open)
        menu.popup(pos)

    def _fill_model_menu(self, menu: QMenu, s: sessions.Session):
        """The session's model: the one it runs on checked, a click on another switches just this session
        (_switch_model)."""
        current, switching = models.family(s.model), self._model_switches.get(s.id)
        head = f"Model: {models.label(s.model) or 'zatím nevím'}"
        menu.addAction(head + (f" → {switching['label']}…" if switching else "")).setEnabled(False)
        cost = f"\nDalší zpráva pak znovu načte celou konverzaci (asi {s.context_tokens // 1000} tis. tokenů) bez " \
            "mezipaměti, to jednou víc ubere z limitů." if s.context_tokens >= 20_000 else ""
        for family in models.FAMILIES:
            action = menu.addAction(models.name(family))
            action.setCheckable(True)
            action.setChecked(family == current)
            action.setEnabled(not switching)
            action.setToolTip(f"{models.ABOUT[family]}\n" + (
                "Na tomhle relace běží." if family == current else
                "Přepne jen tuhle relaci, výchozí model pro nové relace zůstane." + cost))
            action.triggered.connect(lambda _=False, f=family: self._switch_model(s.id, f))

    def _switch_model(self, session_id: str, family: str):
        """Switches a running session to another model: /model in it, run by its mod orbit-mozek (0.5+), whose
        question in the session's window Orbit's PreModelSwitch hook answers; _watch_model_switches follows it."""
        s = self.tracker.sessions.get(session_id)
        if s is None or session_id in self._model_switches or models.family(s.model) == family:
            return
        model = models.alias(family)
        # another switch not through yet may have saved its model as the default already: the one it found goes back
        pending = next(filter(None, (models.request(other, switch["id"])
                                     for other, switch in self._model_switches.items())), None)
        try:
            request_id = models.ask(session_id, model, pending)
        except (OSError, ValueError):
            log.exception("Žádost o přepnutí modelu nejde zapsat")
            self._notify("Přepnutí modelu se nepovedlo zadat.", error=True, title=s.name)
            return
        log.info("Přepínám model relace ve složce %s na %s", s.folder, model)
        self._model_switches[session_id] = {"id": request_id, "model": model, "label": models.name(family),
                                            "at": time.time(), "told": False}
        self._poll_sessions()  # its row says "→ Sonnet" right away

    def _watch_model_switches(self, current: list[sessions.Session]):
        """Orbit's model switches as the sessions' mods answer them: the default for new sessions back as it was,
        a bubble when it didn't work; meanwhile its row says "→ Sonnet"."""
        by_id = {s.id: s for s in current}
        for session_id, switch in list(self._model_switches.items()):
            s, done = by_id.get(session_id), models.answer(session_id, switch["id"])
            age = time.time() - switch["at"]
            if done is None and s is not None and age < models.ASK_FRESH_S:
                if not models.acked(session_id, switch["id"]):
                    if age > models.ACK_WAIT_S:
                        self._model_switch_over(session_id, switch, None)
                        s.model_switch = ""
                        log.info("Relace ve složce %s na přepnutí modelu neodpověděla (bez modu 0.5)", s.folder)
                        self._notify(f"Na {switch['label']} jsem ji nepřepnul: relace na žádost neodpověděla (nemá "
                                     "mod orbit-mozek 0.5 nebo novější, běží ze starší verze). V jejím okně napiš "
                                     f"/reload-plugins a zkus to znovu, nebo tam rovnou /model {switch['model']}.",
                                     title=s.name, kind="waiting", note="model", session_id=session_id)
                        continue
                elif not switch["told"] and s.state != "working" \
                        and time.time() - max(switch["at"], s.since) > models.CONFIRM_WAIT_S:
                    switch["told"] = True  # taken, idle, not through: it asks in its window (no Orbit hook there)
                    self._notify(f"Relace se ptá, jestli opravdu přepnout na {switch['label']}. Klikni sem "
                                 "a potvrď to v jejím okně.", title=s.name, kind="waiting", note="model",
                                 session_id=session_id)
                s.model_switch = switch["label"]
                continue
            self._model_switch_over(session_id, switch, done)
            if s is None:
                continue
            s.model_switch = ""
            if done and done.get("ok"):
                log.info("Relace ve složce %s běží na %s", s.folder, done.get("model") or switch["model"])
                s.model = str(done.get("model") or s.model)
            elif done and str(done.get("text", "")).startswith("Kept model"):
                log.info("Přepnutí modelu relace ve složce %s odmítnuto v jejím okně", s.folder)  # the user's no
            elif done:
                log.info("Relace ve složce %s model nepřepnula: %s", s.folder, done.get("text", ""))
                self._notify(f"Na {switch['label']} se nepřepnula: {done.get('text') or 'Claude Code to odmítl.'}",
                             title=s.name, error=True, session_id=session_id)
            else:
                self._notify(f"Na {switch['label']} se do 10 minut nepřepnula. Zkus to znovu.", title=s.name,
                             kind="waiting", note="model", session_id=session_id)

    def _model_switch_over(self, session_id: str, switch: dict, done: dict | None):
        """A switch is through (or given up): /model saved the session's model as the default for new sessions,
        that goes back; the request and the answers go."""
        if done is not None:
            models.restore_default(models.request(session_id, switch["id"]) or {})
        models.forget(session_id, switch["id"])
        self._model_switches.pop(session_id, None)

    def _fill_shell_menu(self, menu: QMenu, s: sessions.Session):
        """Each background shell with what it does, a click stops it; the ones it most likely doesn't need at once."""
        menu.addAction("Příkazy na pozadí").setEnabled(False)
        whats = {t.get("id"): t.get("what", "") for t in s.background}
        for shell in s.shells:
            what = whats.get(shell.task) or shell.what or "příkaz"
            what = what if len(what) <= 50 else what[:49] + "…"
            if self.stopper.asked(s.id, shell.task):
                menu.addAction(f"{what}: zastavuju…").setEnabled(False)
                continue
            action = menu.addAction(f"Zastavit: {what} ({shell.text})")
            action.triggered.connect(lambda _=False, task=shell.task: self._stop_shells(s.id, [task]))
        needless = [shell.task for shell in s.needless if not self.stopper.asked(s.id, shell.task)]
        if len(needless) > 1:
            menu.addAction(f"Zastavit nepotřebné ({len(needless)})").triggered.connect(
                lambda: self._stop_shells(s.id, needless))

    def _stop_shells(self, session_id: str, tasks: list[str]):
        """Asks the session to stop them (its mod orbit-mozek calls TaskStop: Claude Code knows, the session isn't
        woken up); the answer comes in _shell_stopped."""
        s = self.tracker.sessions.get(session_id)
        for task in tasks:
            if self.stopper.ask(session_id, task):
                log.info("Zastavuji příkaz na pozadí v relaci ve složce %s", s.folder if s else "?")

    def _shell_stopped(self, session_id: str, task: str, ok: bool | None, text: str):
        s = self.tracker.sessions.get(session_id)
        if s is None:
            return  # the session ended meanwhile, its shells with it
        shell = next((shell for shell in s.shells if shell.task == task), None)
        what = next((t.get("what") for t in s.background if t.get("id") == task), "") or "příkaz"
        if ok or (ok is False and shell is not None and shell.kind == "gone"):  # stopped, or it had ended already
            log.info("Příkaz na pozadí v relaci ve složce %s zastaven", s.folder)
            self.tracker.watch.stopped.add((session_id, task))
            s.announced = max(s.announced, s.since)  # its turn's end, once nothing waits, isn't news now
        elif ok is None:
            log.info("Relace ve složce %s na žádost o zastavení příkazu neodpověděla", s.folder)
            self._notify(f"„{what}“ se nezastavil: relace na žádost neodpověděla (nemá mod orbit-mozek 0.3 nebo "
                         f"novější). Klikni sem a ukončím ho natvrdo, relace se to ale dozví jako chybu příkazu "
                         f"a ozve se.", title=s.name, kind="waiting", note="příkaz na pozadí",
                         on_click=lambda: self._kill_shell(session_id, task))
        else:
            log.info("Claude Code příkaz na pozadí nezastavil: %s", text)
            self._notify(f"Claude Code „{what}“ nezastavil: {text or 'neznámá chyba'}", title=s.name, error=True)

    def _kill_shell(self, session_id: str, task: str):
        if self.tracker.watch.kill(session_id, task):
            log.info("Příkaz na pozadí ukončen natvrdo")
            self._poll_sessions()
        else:
            self._notify("Ten příkaz už neběží.", title="Příkaz na pozadí")

    def _favorite_color(self, owner: QMenu, folder: str, pos: QPoint):
        """A right click on a folder under the + (or in Orbit's menu): its colours over that menu, which stays open
        and shows the new colour right away. (Closing it first and opening the colours on their own didn't work: Qt
        closed a popup opened while it still handled the click straight away.)"""
        def pick(color):
            self._set_folder_color(colors.key(folder), color)
            if owner.isVisible():
                self._fill_favorites(owner, heading=owner is not self.favorites_menu, keep_model=True)
        menu = self._folder_menu = QMenu(owner)
        fill_color_menu(menu, folder, self.cfg["folder_colors"], pick)
        menu.popup(pos)

    def _set_folder_color(self, name: str, color: str | None):
        chosen = {k: v for k, v in self.cfg["folder_colors"].items() if k != name}
        if color:
            chosen[name] = color
        self.cfg["folder_colors"] = chosen
        config.save(self.cfg)
        log.info("Barva složky %s: %s", name, color or "automaticky")
        self.button.set_folder_colors(chosen)
        if self.favorites_dialog is not None and self.favorites_dialog.isVisible():
            self.favorites_dialog.set_colors(chosen)  # its dots (the automatic ones may have moved too)
        self._poll_sessions()  # its sessions' windows (and the automatic colours of the others) right away

    def _session_changed(self, s: sessions.Session, state: str):
        log.info("Relace ve složce %s: %s (tah %.0f s)", s.folder, state, s.turn_s)  # (the topic is content)
        if sessions.is_foreground(s):
            return  # Pepa is looking at it
        fallback = {"waiting": "Čeká na tvoji odpověď.", "error": "Claude skončil chybou.", "done": "Hotovo."}
        if state in ("waiting", "error") or (state == "done" and s.turn_s >= NOTIFY_TURN_S):
            self._notify(sessions.summary(s.message, 2) or fallback[state], title=s.name, kind=state,
                         note=sessions.STATE_LABELS[state], session_id=s.id)
        if state == "done" and s.turn_s >= NOTIFY_TURN_S:
            if self.cfg["speak_answers"]:
                self._speak(f"Hotovo: {s.name}. {sessions.summary(s.message, 2)}")

    def _focus_session(self, session_id: str):
        """Its window to the front as well as it goes (a terminal, an IDE); without a known window nothing happens."""
        s = self.tracker.sessions.get(session_id)
        if s and s.hwnd and not sessions.focus(s):
            log.info("Okno relace ve složce %s nejde přenést do popředí", s.folder)

    def _sessions_bypass(self) -> bool:
        """Do the user's sessions run without permission prompts (the agent may then send in that class)?"""
        tracked = list(self.tracker.sessions.values())
        return any(s.mode_class == "bypass" for s in tracked) or sessions.bypass_in_use(tracked)

    def _speak(self, text: str, wait: bool = False, kind: str = "", force: bool = False) -> bool:
        """Reads text aloud after whatever is being read now. While Pepa dictates it's dropped, or with `wait`
        read once he's done. kind: "artifact" (an artifact summary), "agent" (its chip glows), "confirm" (the
        agent's question, see _ask_confirm) or "preview" (a voice sample); force: even when Orbit is muted (he asked
        for it). Anything read lights up the speaker button.
        False when it won't be read at all (muted, a full-screen game, no Czech voice)."""
        if self.cfg["muted"] and not force:
            return False
        if self.recorder.active:
            if wait:
                QTimer.singleShot(1000, lambda: self._speak(text, wait, kind, force))
            return wait
        if not winutil.accepts_notifications():
            log.info("Nečtu nahlas: hra nebo prezentace na celou obrazovku")
            return False
        speaker = self._speaker()
        if speaker is None:  # no Czech voice here: Czech read by an English voice is gibberish
            if not self._no_voice_told:
                self._no_voice_told = True
                log.warning("Nečtu nahlas: žádný český hlas")
                self._notify(voice.missing_text(), title="Předčítání",
                             on_click=self._download_voice if voice.piper_installed() else None)
            return False
        # Not QTextToSpeech.enqueue: with the winrt engine two texts queued before it starts speaking (in the same
        # moment) drop the first one. The next text is said only once the previous one has finished.
        self._speech.append((text, kind))
        busy = speaker.speaking if speaker is self.piper else speaker.state() == QTextToSpeech.State.Speaking
        if not self._speaking or (not busy and time.monotonic() - self._said_at > 3):
            self._say_next()
        return True

    def _speaker(self):
        """The voice from settings: a local Piper voice (voice.PiperSpeaker), or Windows' Jakub (QTextToSpeech).
        Another one when that one isn't there; None when there's no Czech voice at all."""
        model = voice.effective(self.cfg["voice"])
        if model is None:
            return None
        if model != voice.JAKUB:
            if self.piper is None or self.piper.model != model:
                if self.piper:
                    self.piper.stop()
                self.piper = voice.PiperSpeaker(model)
                self.piper.finished.connect(lambda: QTimer.singleShot(0, self._say_next))
            return self.piper
        if self.tts is None:
            self.tts = QTextToSpeech("winrt")
            czech = next((v for v in self.tts.availableVoices() if v.locale().name() == "cs_CZ"), None)
            if czech:
                self.tts.setVoice(czech)
            self.tts.stateChanged.connect(self._speech_state)
            log.info("Předčítání: engine %s, hlas %s, hlasitost %.2f", self.tts.engine(),
                     czech.name() if czech else "výchozí (český nenalezen)", self.tts.volume())
        return self.tts

    def _say_next(self):
        self._speaking = bool(self._speech)
        text, kind = self._speech.pop(0) if self._speech else ("", "")
        self._reading_artifact = kind == "artifact"
        if kind in ("agent", "confirm"):
            self._set_agent_state("speaking")
        elif self._agent_state == "speaking":
            self._set_agent_state(self._agent_rest())
        speaker = self._speaker() if text else None
        # whatever is read, the speaker button shows it (and a click on it stops it, _stop_reading)
        self.button.set_reading(speaker is not None)
        if speaker:
            self._said_at = time.monotonic()
            if kind not in ("confirm", "preview"):  # a question to answer now, a voice sample: not worth again
                self._last_speech = (text, kind)
            log.info("Čtu nahlas (%d znaků)", len(text))
            log.debug("Čtu: %s", text)
            speaker.say(text)
        elif text:
            self._speaking = False

    def _speech_state(self, state):
        log.info("Předčítání: %s%s", state.name, f" – {self.tts.errorString()}" if state == QTextToSpeech.State.Error
                 else "")
        if state in (QTextToSpeech.State.Ready, QTextToSpeech.State.Error):
            # not right here: after stop() winrt ignores a say() made while it reports Ready
            QTimer.singleShot(0, self._say_next)

    def _stop_speech(self, artifacts_only: bool = False):
        """Silence now and forget what's queued (or only the artifact summaries; an answer after them still comes)."""
        self._speech = [s for s in self._speech if s[1] != "artifact"] if artifacts_only else []
        if self._reading_artifact or not artifacts_only:
            for speaker in (self.tts, self.piper):
                if speaker:
                    speaker.stop()

    def _prepare_voice(self):
        """A Piper voice loads its model in the background right away, so the first text doesn't wait for it.
        A chosen Piper voice that isn't here yet gets downloaded."""
        choice = self.cfg["voice"]
        if choice == voice.JAKUB:
            return
        if voice.piper_installed() and not voice.downloaded(choice):
            self.downloads.start(choice)
        if voice.effective(choice) not in (None, voice.JAKUB):
            self._speaker()

    def _download_voice(self):
        """The "no Czech voice" bubble was clicked: Jirka, the Piper voice offered then."""
        self.cfg["voice"] = voice.FALLBACK
        config.save(self.cfg)
        self._no_voice_told = False
        self.downloads.start(voice.FALLBACK)

    def _preview_voice(self, model: str):
        """The settings' "Poslechnout" button: a sample sentence in that voice (kept only if the settings are saved)."""
        self.cfg["voice"] = model
        self._stop_speech()
        self._speak(voice.PREVIEW, kind="preview", force=True)

    # -- artifacts read aloud ---------------------------------------------------------------

    def _summarize_artifact(self, pub: artifacts.Published):
        """Worker thread (tens of seconds)."""
        try:
            with self._summary_lock:
                summary = self.summarizer.summarize(pub)
        except Exception as e:
            log.warning("Souhrn artefaktu ze složky %s selhal: %s", pub.name, e,
                        exc_info=not isinstance(e, (claude_cli.ClaudeError, OSError)))
            self.bridge.artifact_failed.emit(pub, str(e))
            return
        finally:
            artifacts.done(pub)
        if summary:
            self.bridge.artifact_ready.emit(pub, summary)

    def _artifact_ready(self, pub: artifacts.Published, summary: artifacts.Summary):
        log.info("Souhrn artefaktu hotový (%d vět)", len(summary.sentences))
        log.debug("Souhrn artefaktu %s: %s – %s", pub.url or pub.path, summary.title, " ".join(summary.sentences))
        if not self.cfg["read_artifacts"]:
            return
        kind = "Aktualizovaný artefakt" if summary.updated else "Artefakt"
        session = self.tracker.sessions.get(pub.session_id)
        name = session.name if session else sessions.topic(pub.transcript) or pub.name
        self._artifact_speech = f"{kind} z relace {name}: {summary.title}. {' '.join(summary.sentences)}"
        self.reread_action.setEnabled(True)
        self._notify(" ".join(summary.sentences[:2]), title=summary.title, kind="done",
                     note=session.folder if session else pub.name, url=pub.url)
        self._speak(self._artifact_speech, wait=True, kind="artifact")

    def _artifact_failed(self, pub: artifacts.Published, msg: str):
        if self.cfg["read_artifacts"]:
            self._notify(f"Souhrn artefaktu {pub.title or pub.name} se nepovedl: {msg}", error=True, url=pub.url)

    def _reread_artifact(self):
        self._stop_speech()
        self._speak(self._artifact_speech, kind="artifact", force=True)

    def _toggle_mute(self):
        """The speaker button by the mic was clicked: no beeps, chimes or reading aloud (or all of them back, with a
        soft chime: that's how it sounds now)."""
        muted = self.cfg["muted"] = not self.cfg["muted"]
        config.save(self.cfg)
        log.info("Zvuky %s", "ztlumeny" if muted else "zapnuty")
        self.button.set_muted(muted)
        if muted:
            self._stop_speech()
        else:
            winutil.play("info")

    def _stop_reading(self):
        """The speaker button was clicked while Orbit read: silence now and forget what's queued. Not muting (until
        10 Oct it did: a click to stop one answer left Orbit without beeps and reading until it was clicked again)."""
        log.info("Čtení zastaveno tlačítkem reproduktoru")
        self._stop_speech()
        self.button.set_reading(False)

    def _reread_last(self):
        """The speaker's menu: the last text read aloud once more (a session's answer, an artifact, the agent's
        reply), also when Orbit is muted (asked for)."""
        text, kind = self._last_speech
        if text:
            self._stop_speech()
            self._speak(text, kind="artifact" if kind == "artifact" else "", force=True)

    def _show_speaker_menu(self, pos: QPoint):
        """A right click on the speaker button: what's read now, the last text again, and Orbit's sound options."""
        menu = QMenu()
        if self._speaking:
            menu.addAction("Zastavit čtení", self._stop_reading)
        menu.addAction("Přečíst znovu poslední", self._reread_last).setEnabled(bool(self._last_speech[0]))
        menu.addSeparator()
        options = [("muted", "Ztlumit Orbit")]
        if self.dialog is None:  # the open settings would put their own values back on Uložit
            options.append(("sounds", "Pípnout při nahrávání"))
            if self.claude.connected and self.cfg["claude_hooks"] and self.cfg["show_sessions"]:
                options.append(("speak_answers", "Předčítat hotové odpovědi relací"))
        for key, label in options:
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self.cfg[key])
            action.triggered.connect(self._toggle_mute if key == "muted" else
                                     lambda on, key=key: self._set_sound_option(key, on))
        if self.dialog is None:
            voices = menu.addMenu("Hlas pro předčítání")
            voices.aboutToShow.connect(lambda: self._fill_voice_menu(voices))
            self._fill_voice_menu(voices, ask_windows=False)  # (an empty submenu may not open at all)
        menu.addSeparator()
        menu.addAction("Nastavení…", self.open_settings)
        self._speaker_menu = menu  # (kept while it's open)
        menu.popup(pos)

    def _fill_voice_menu(self, menu: QMenu, ask_windows: bool = True):
        """The voices that can read here, the current one checked. Whether Windows has Jakub is asked only when the
        submenu opens: that loads Windows' speech engine (~25 MB)."""
        menu.clear()
        current = voice.effective(self.cfg["voice"])
        keys = voice.usable() if ask_windows else [current] if current else []
        for key in keys:
            action = menu.addAction(voice.VOICES[key])
            action.setCheckable(True)
            action.setChecked(key == current)
            action.triggered.connect(lambda _=False, key=key: self._choose_voice(key))
        if not keys:
            menu.addAction("Žádný český hlas tu není").setEnabled(False)

    def _set_sound_option(self, key: str, on: bool):
        self.cfg[key] = on
        config.save(self.cfg)
        log.info("Zvuk %s: %s", key, on)

    def _choose_voice(self, model: str):
        """A voice from the speaker's menu: saved, and a sample sentence in it right away."""
        self.cfg["voice"] = model
        config.save(self.cfg)
        log.info("Hlas pro předčítání: %s", model)
        self._stop_speech()
        self._prepare_voice()
        self._speak(voice.PREVIEW, kind="preview", force=True)

    def _set_theme(self, name: str):
        """A colour dot above the panel was clicked."""
        self.cfg["theme"] = name
        config.save(self.cfg)
        log.info("Barva vzhledu: %s", name)
        theme.set_theme(name)
        theme.apply(QApplication.instance())
        self.icons = {s: mic_icon(s) for s in self.icons}
        self.edit_icons = {s: mic_icon(s, editing=True) for s in self.edit_icons}
        self._tray_look = None  # the new icon even in the same state
        self.button.update()
        if self.bubble:
            self.bubble.update()
        self.refresh()

    # -- voice agent ------------------------------------------------------------------------

    def _apply_agent_setting(self):
        """The agent (and its button, which it takes over system-wide) only while Claude is connected."""
        on = self.cfg["agent"] and bool(self.claude.connected) and self.cfg["agent_ptt"] != self.cfg["ptt"]
        self.button.set_agent(on, hotkey.binding_name(self.cfg["agent_ptt"]))
        self.ptt.ignore(self.cfg["agent_ptt"] if on else None)  # talking to the agent moves no cursor
        if on and self.agent_ptt is None:
            if self._agent_capture is not None:  # its button is being captured right now: back on after that
                return
            self.agent_ptt = hotkey.PushToTalk(self.cfg["agent_ptt"], self.bridge.agent_down.emit,
                                               self.bridge.agent_up.emit)
            self.agent_ptt.start()
        elif on:
            self.agent_ptt.set_binding(self.cfg["agent_ptt"])  # (changed in the settings)
        elif self.agent_ptt is not None:
            self.agent_ptt.stop()
            self.agent_ptt = None
            self.agent.stop()

    def _agent_down(self):
        """The agent's button (mouse back): hold = push-to-talk, a click = it listens until Pepa stops talking."""
        if self.recorder.active:
            if self.take and self.take.agent and self._hands_free:
                self._finish_recording()  # a second click: done talking
            return
        self._agent_pressed_at = time.monotonic()
        self.start_recording(for_agent=True)

    def _agent_up(self):
        if not (self.take and self.take.agent) or self._hands_free:
            return
        if time.monotonic() - self._agent_pressed_at < CLICK_S:
            self._listen_hands_free()
        else:
            self.stop_recording(for_agent=True)

    def _agent_clicked(self):
        """The agent's chip by the colour dots: like a click of its button."""
        if self.recorder.active:
            if self.take and self.take.agent and self._hands_free:
                self._finish_recording()
            return
        self.start_recording(for_agent=True)
        if self.take and self.take.agent:
            self._listen_hands_free()

    def _listen_hands_free(self):
        self._hands_free = True
        self.recorder.end_on_silence = True
        self.listen_timer.start()

    def _speech_over(self):
        if self._hands_free and self.take and self.take.agent and self.recorder.active:
            self._finish_recording()

    def _agent_heard(self, text: str, confirm_id=None, take: Take | None = None):
        """What Pepa said to the agent: an answer to "Mám to poslat?" (only when the question was already in the
        panel when the recording started, confirm_id), or something for the agent. A recording (take) goes to the
        dictation history as said to the agent, except a plain yes or no to the question (Pepa, 10 Oct: the "jo"
        shouldn't be kept); "ano, ale do jiné relace" is kept, it says something new. The question's entry then gets
        how the sending went."""
        text = text.strip()
        answer = bool(self._confirm) and confirm_id is not None and confirm_id == self._confirm["id"] \
            and agent.confirmation(text) is not None
        if take is not None and text and not answer:
            self._remember_agent(text, take)
        if self._confirm and text and self._confirm.get("kind") == "task" and confirm_id != self._confirm["id"]:
            # said before Orbit asked about a task: meant for the agent; the task waits for the next check
            self._drop_confirm("")
            if send := self._feed.get("send"):
                self._feed_update(send=dict(send, status="expired"))
        if self._confirm:
            if not text:
                self._set_agent_state(self._agent_rest())
            elif confirm_id is not None and confirm_id == self._confirm["id"]:
                self._feed_update(you=text)
                self._answer_confirm(text)
            else:  # started before the question came: it's no answer to it
                request, self._confirm = self._confirm, None
                self.confirm_timer.stop()
                log.info("Agent: věta začala dřív, než přišla otázka, nic neodchází")
                self.agent.resolve(request["id"], False, f"Uživatel začal mluvit dřív, než se otázka na potvrzení "
                                   f"ukázala, a řekl: „{text}“. Nic neodešlo. Reaguj na to a případně požádej "
                                   "o potvrzení znovu.")
                send = self._feed.get("send")
                self._feed_update(you=text, **({"send": dict(send, status="changed")} if send else {}))
                self._set_agent_state("thinking")
            return
        if not text:
            self._feed_update(you="…", reply="Nic jsem nezachytil.", send=None)
            self._set_agent_state(self._agent_rest())
            return
        self._feed_update(you=text, reply="", send=None)
        if not self.cfg["show_sessions"]:
            self.tracker.poll()  # the overview doesn't keep it current then
        current = sorted(self.tracker.sessions.values(), key=lambda s: (s.folder.lower(), s.started))
        try:
            self.agent.ask(agent.context(current, text, self.cfg["name"]))
        except Exception as e:
            log.exception("Agentovi nejde nic poslat")
            self._feed_update(reply=f"Agent nejde spustit: {e}")
            self._set_agent_state(self._agent_rest())
            return
        self._set_agent_state("thinking")

    def _remember_agent(self, text: str, take: Take):
        """What was said to the agent, in the dictation history (only a kept one: with keep_history off the one
        entry in memory stays the last dictation, for "Vlož to znovu"). The agent's answer and what it sent or opened
        follow from the panel's feed (_feed_to_history) until its turn ends."""
        if not self.history.persist:
            return
        entry = self.history.add(text, raw=take.raw_text, kind=history.AGENT, outcome="",
                                 seconds=round(take.seconds, 1), recording=take.stem)
        self._agent_entry = entry.id
        self._history_changed()

    def _feed_to_history(self):
        """The agent's answer and its message's line ("→ Ceník Profodu, m-tex · odesláno ✓" and the text) into the
        history entry of what was said to it last, while its turn lasts."""
        entry = self.history.get(self._agent_entry) if self._agent_entry else None
        if entry is None:
            return
        reply, send = self._feed.get("reply", ""), self._feed.get("send")
        action = ""
        if send:
            label = FloatingButton.SEND_STATUS.get(send.get("status", ""), (send.get("status", ""), None))[0]
            where = ", ".join(x for x in (send.get("name"), send.get("folder")) if x)
            action = f"→ {where} · {label}" + (f"\n{send['message']}" if send.get("message") else "")
        if (reply, action) != (entry.reply, entry.action):
            self.history.update(entry, reply=reply, action=action)
            self._history_changed()

    def _agent_event(self, kind: str, data):
        if kind == "reply":
            log.info("Agent odpověděl (%d znaků)", len(data))
            log.debug("Agent říká: %s", data)
            self._feed_update(reply=data)
            self._speak(data, kind="agent")
        elif kind == "confirm":
            self._ask_confirm(data)
        elif kind == "page":  # opens straight away, nothing to confirm: just show which page
            host = data["url"].split("://", 1)[-1].removeprefix("www.")
            log.info("Agent otevírá v Chromu stránku z %s", host.split("/")[0])
            log.debug("Stránka %s (%s)", data["url"], data["title"])
            self._feed_update(send={"tool": "page", "name": data["title"] or host.split("/")[0], "folder": "Chrome",
                                    "message": host, "status": "opening", "session_id": ""})
        elif kind == "send_result":
            send = self._feed.get("send")
            if send and send.get("status") in ("sending", "opening"):
                done = "opened" if send.get("tool") in ("open", "page") else "sent"
                text = data["text"].lower()
                if send.get("tool") == "send" and "held" in text and "approv" in text:
                    done = "held"  # the session holds it for approval in its window (another permission class)
                log.info("Agent: %s %s", "stránka" if send.get("tool") == "page" else data["to"],
                         done if data["ok"] else "nepovedlo se")
                log.debug("Výsledek: %s", data["text"])
                self._feed_update(send=dict(send, status=done if data["ok"] else "failed"))
        elif kind == "done":
            if data["error"]:
                log.warning("Agent: chyba %s", data["error"])
                self._feed_update(reply=f"Chyba agenta: {sessions.summary(data['error'], 2, 200)}")
            if self._agent_state == "thinking":
                self._set_agent_state(self._agent_rest())
            if not self._confirm:  # its turn is over: a turn a session's message starts isn't Pepa's
                self._agent_entry = ""
        elif kind in ("exit", "reset"):
            if self._confirm and self._confirm.get("kind") != "task":  # (a task's question isn't the agent's)
                self._confirm = None
                self.confirm_timer.stop()
                if send := self._feed.get("send"):
                    self._feed_update(send=dict(send, status="expired"))
            if kind == "exit" and self._agent_state in ("thinking", "confirm") and not self._confirm:
                self._feed_update(reply="Agent se ukončil, zkus to prosím znovu.")
                self._set_agent_state(self._agent_rest())
            self._agent_entry = ""

    @staticmethod
    def _readable(text: str) -> str:
        """The whole message as it's read out: Markdown marks dropped, an address as its server and the words of its
        path ("evil.example, cesta x install ps1"), so nothing in it goes unheard (the panel shows it whole)."""
        def address(m: re.Match) -> str:
            words = re.findall(r"[^\W_]+", m.group(2))
            return m.group(1).removeprefix("www.") + (f", cesta {' '.join(words)}," if words else "")
        text = re.sub(r"https?://([^\s/?#]+)(\S*)", address, text)
        return sessions.summary(text, 10_000, 1_000_000)

    @staticmethod
    def _unreadable(text: str) -> str:
        """Why a message can't be confirmed by voice ("" = it can): what's heard must be all that's sent."""
        if "```" in text:
            return ("Zpráva obsahuje blok kódu a ten nejde přečíst nahlas. Napiš ji prostým textem bez kódu a pošli "
                    "ji znovu ke schválení.")
        if re.search(r"\[[^\]]*\]\([^)]*\)", text):  # the link's target wouldn't be read out
            return ("Zpráva obsahuje odkaz v Markdownu a jeho cíl nejde přečíst nahlas. Napiš ji prostým textem "
                    "a pošli ji znovu ke schválení.")
        if any(unicodedata.category(c).startswith("C") and c != "\n" for c in text):  # zero-width, bidi, tags
            return ("Zpráva obsahuje neviditelné nebo řídicí znaky. Napiš ji obyčejným textem a pošli ji znovu "
                    "ke schválení.")
        if "(hlasem přes orbit)" in text.lower():  # what stood before it was never read out
            return ("Zpráva má „(hlasem přes Orbit)“ jinde než na začátku nebo s jiným jménem. Začni ji přesně "
                    "předepsanými slovy a pošli ji znovu ke schválení.")
        if len(text) > CONFIRM_MAX_CHARS or text.count("\n") > 6:
            return (f"Zpráva je na přečtení nahlas moc dlouhá. Zkrať ji pod {CONFIRM_MAX_CHARS} znaků (pár vět na "
                    "jednom řádku) a pošli ji znovu ke schválení.")
        return ""

    def _ask_confirm(self, data: dict):
        """The agent wants to send a message to a session or open a new one: show it, read all of it out and wait
        for Pepa's yes. What can't be read out whole, or a folder that isn't one of his, goes back to the agent."""
        if self._confirm:  # a second one while the first waits: the first is off
            self._drop_confirm("Mezitím přišel jiný požadavek, tohle neproběhlo.")
        if data["tool"] == "open":
            known, prompt = agent.known_folder(data["folder"]), agent.without_prefix(data["prompt"], self.agent.name)
            refused = self._unreadable(prompt) if known else \
                f"Složka {data['folder']} není v seznamu složek pro nové relace. Vezmi celou cestu ze seznamu."
            label = agent.folder_label(known) if known else Path(data["folder"]).name
            # the user's newest screenshot, when the agent wants one attached: Orbit picks it and names it in the
            # question, the agent never gives a path
            shot = agent.latest_screenshot() if (data.get("input") or {}).get("screenshot") else None
            if known and not refused and (data.get("input") or {}).get("screenshot") and not shot:
                refused = (f"Ve složce se snímky obrazovky ({agent.screenshots_folder()}) žádný není, relaci jsem "
                           "neotevřel. Řekni to uživateli: Výstřižky ho tam uloží, když mají zapnuté automatické "
                           "ukládání snímků.")
            log.info("Agent chce otevřít relaci v %s (zadání %d znaků%s)", data["folder"], len(prompt),
                     ", se snímkem obrazovky" if shot else "")
            log.debug("Zadání: %r", prompt)
            attached = f"snímek obrazovky z {agent.when(shot)}" if shot else ""
            send = {"tool": "open", "name": "nová relace", "folder": label, "status": "confirm",
                    "message": (prompt or "jen otevřít, bez zadání") + (f"\n+ {attached}" if shot else ""),
                    "session_id": ""}
            speech = f"Otevřu novou relaci ve složce {label}" + (
                f" se zadáním: {self._readable(prompt)}" if prompt else ".") + \
                (f" A přiložím poslední {attached}." if shot else "") + " Mám?"
            mode = ""
            # what goes out: the known folder, exactly the task that was read aloud and the screenshot it named
            # (agent_tools adds only that path)
            updated = dict(data.get("input") or {}, folder=known or data["folder"],
                           prompt=agent.with_prefix(prompt, self.agent.name))
            updated.pop("screenshot", None)
            if shot:
                updated["screenshot"] = str(shot)
        else:
            to = data["to"].split(" [")[0].strip()
            s = next((s for s in self.tracker.sessions.values() if s.peer == to), None)
            name, folder = (s.name, s.folder) if s else (to, "")
            folder = "" if folder == name else folder
            message = agent.without_prefix(data["message"], self.agent.name)
            # only a session in the overview (one on this PC that Pepa sees), with exactly what was read aloud
            refused = self._unreadable(message) if s else \
                f"Relace {to} není v přehledu relací na tomhle počítači. Vezmi adresu přesně z přehledu."
            updated = dict(data.get("input") or {}, message=agent.with_prefix(message, self.agent.name))
            log.info("Agent chce poslat do %s zprávu (%d znaků)", to, len(message))
            log.debug("Zpráva pro %s: %r", name, message)
            send = {"tool": "send", "name": name, "folder": folder, "message": message, "status": "confirm",
                    "session_id": s.id if s else ""}
            where = f"{name}, složka {folder}" if folder else name
            speech = f"Pošlu do relace {where}: {self._readable(message)}"
            # sent in the target's permission class, or the session would hold it for approval in its window; a
            # session that hasn't told its mode yet runs the way the user's sessions usually do
            target = s.mode_class if s else ""
            bypass = target == "bypass" or (not target and sessions.bypass_in_use(self.tracker.sessions.values()))
            mode = agent.BYPASS_MODE if bypass and self.agent.can_bypass else agent.DEFAULT_MODE
            if bypass and not self.agent.can_bypass:
                speech += " Relace běží bez ptaní na oprávnění, takže tam zpráva počká, až ji v jejím okně schválíš."
            speech += " Mám to poslat?"
        if refused:
            log.info("Agent: návrh vrácen (%s)", refused)
            self.agent.resolve(data["id"], False, refused)
            self._feed_update(send=dict(send, status="changed"))
            return
        self._confirm = dict(data, mode=mode, shown=time.monotonic(), updated=updated)
        self.confirm_timer.start()
        self._feed_update(send=send)
        self._set_agent_state("confirm")
        self._speak(speech, wait=True, kind="confirm")

    def _answer_confirm(self, text: str):
        request, self._confirm = self._confirm, None
        self.confirm_timer.stop()
        verdict = agent.confirmation(text)
        if request.get("kind") == "task":
            self._answer_task(request, verdict, text)
            return
        if verdict:
            self.agent.resolve(request["id"], True, mode=request.get("mode", ""),
                               updated_input=request.get("updated"))
            status = "sending"
        elif verdict is False:
            self.agent.resolve(request["id"], False, "Uživatel odeslání zrušil, nic neodešlo. Jen to krátce potvrď.")
            status = "cancelled"
        else:
            self.agent.resolve(request["id"], False, f"Místo potvrzení přišlo: „{text}“. Uprav podle toho zprávu "
                               "a pošli ji znovu ke schválení, nebo krátce odpověz.")
            status = "changed"
        log.info("Agent: odeslání %s", status)
        log.debug("Odpověď na potvrzení: %r", text)
        if send := self._feed.get("send"):
            self._feed_update(send=dict(send, status=status))
        self._set_agent_state("thinking")

    def _confirm_expired(self):
        if not self._confirm:
            return
        self._drop_confirm("Do dvou minut nepřišlo potvrzení, zpráva neodešla. Nic neříkej.")
        if send := self._feed.get("send"):
            self._feed_update(send=dict(send, status="expired"))
        self._set_agent_state(self._agent_rest())

    def _drop_confirm(self, reason: str):
        """The question waiting for the user's yes is off: the agent's tool gets a no with the reason; a task's
        question just goes (the task waits for the next check)."""
        request, self._confirm = self._confirm, None
        self.confirm_timer.stop()
        if request and request.get("kind") != "task":
            self.agent.resolve(request["id"], False, reason)
        elif request:  # nobody answered the task's question (or it had to go): asked again in a while
            self.tasks_timer.start(tasks.RETRY_MS)

    # -- the user's own tasks (notebook) -------------------------------------------------------

    # -- favourite folders: the + above the panel (favorites.py) ------------------------------

    def _show_favorites(self, anchor: QPoint, up: bool):
        menu = self._favorites_popup = FolderMenu()  # (kept while it's open)
        menu.right_clicked.connect(lambda folder, pos: self._favorite_color(menu, folder, pos))
        self._fill_favorites(menu)
        menu.popup(anchor - QPoint(0, menu.sizeHint().height()) if up else anchor)

    def _fill_favorites(self, menu: QMenu, heading: bool = True, keep_model: bool = False):
        """A new Claude Code session in one of the favourite folders (each in its colour) with the model picked at
        the top (Claude Code's default to start with; keep_model: the one picked stays, the menu is only drawn
        again), a new repo, which folders show here."""
        chosen = getattr(menu, "model_choice", None) if keep_model else None
        menu.clear()
        menu.setToolTipsVisible(True)
        if not self.claude.connected:
            menu.addAction("Připojit Clauda…").triggered.connect(lambda: self.open_wizard("claude"))
            return
        if heading:
            menu.addAction("Nová relace Claude Code ve složce").setEnabled(False)
        picker = ModelPicker(menu, chosen)
        menu.model_choice = picker.chosen
        picker.changed.connect(lambda family: setattr(menu, "model_choice", family))
        holder = QWidgetAction(menu)
        holder.setDefaultWidget(picker)
        menu.addAction(holder)

        def model() -> str:
            return models.launch_model(getattr(menu, "model_choice", ""))
        folders = [f for f in favorites.ordered(self.cfg["favorite_folders"]) if os.path.isdir(f)]
        names = favorites.labels(folders)
        for folder in folders:
            action = menu.addAction(color_icon(colors.accent(colors.color_for(folder, self.cfg["folder_colors"]))),
                                    names[folder])
            action.setData(folder)  # (FolderMenu: a right click asks for its colour)
            action.setToolTip(f"{folder}\nPravým klikem změníš barvu složky.")
            action.triggered.connect(lambda _=False, f=folder: self._open_favorite(f, model()))
        if not folders:
            menu.addAction("Zatím tu žádná složka není").setEnabled(False)
        menu.addSeparator()
        menu.addAction(theme.glyph_icon(ADD_GLYPH, theme.DIM, 16), "Nové repo…").triggered.connect(
            lambda: self._new_repo(model()))
        menu.addAction(theme.glyph_icon(CHOOSE_GLYPH, theme.DIM, 16), "Vybrat složky a barvy…").triggered.connect(
            self._choose_favorites)

    def _open_favorite(self, folder: str, model: str = ""):
        """model: --model, "" = Claude Code's default (models.launch_model)."""
        log.info("Nová relace v oblíbené složce %s%s", Path(folder).name, f" ({model})" if model else "")

        def run():
            ok, text = favorites.start_session(folder, model=model)
            if not ok:
                self.bridge.favorite_failed.emit(folder, text)
        threading.Thread(target=run, daemon=True).start()

    def _favorite_failed(self, folder: str, text: str):
        log.info("Relace v oblíbené složce %s se neotevřela", Path(folder).name)
        self._notify(text, error=True, title=f"Relace ve složce {Path(folder).name} se neotevřela")

    # -- past sessions: the clock above the panel (pastsessions.py) ------------------------------

    def open_past_sessions(self):
        if self._bring_window(self.past_window):
            return
        if self.past_window is None:
            self.past_window = SessionHistory(self.past_sessions, lambda: self.cfg["folder_colors"],
                                              sessions.running_ids)
            self.past_window.resume_requested.connect(self._resume_past)
        self.past_window.show()
        self._bring_window(self.past_window)

    def _resume_past(self, session_id: str, model: str = ""):
        """A past session going on in its folder (claude --resume, a window like the +'s sessions; model: --model,
        "" = the one it ran on). One that runs right now gets its window to the front instead of opening a second
        time."""
        past, window = self.past_sessions.get(session_id), self.past_window
        if past is None:
            return
        if session_id in sessions.running_ids():
            s = self.tracker.sessions.get(session_id)
            if s and s.hwnd and sessions.focus(s):
                window.say("Relace už běží, její okno je teď vepředu.")
            else:
                window.say("Relace už běží v jiném okně, podruhé ji neotevřu. Najdeš ji na liště.", warn=True)
            return
        log.info("Pokračuje minulá relace ve složce %s", past.folder)
        window.say(f"Otevírám relaci ve složce {past.folder}…")

        def run():
            self.bridge.past_resumed.emit(session_id, *favorites.start_session(past.cwd, resume=session_id,
                                                                               model=model))
        threading.Thread(target=run, daemon=True).start()

    def _past_resumed(self, session_id: str, ok: bool, text: str):
        past = self.past_sessions.get(session_id)
        folder = past.folder if past else "?"
        if not ok:
            log.info("Minulá relace ve složce %s se neotevřela", folder)
            self._notify(text, error=True, title=f"Relace ve složce {folder} se neotevřela")
        if self.past_window is not None and self.past_window.isVisible():
            self.past_window.say(text if ok else f"Neotevřela se: {text}", warn=not ok)

    # -- the Autopilot (autopilot.py: a session in rounds, a phone call after each) -----------------------------

    def _autopilot_settings(self) -> dict:
        return {"phone": self.cfg["autopilot_phone"], "key": self._bland_key, "voice": self.cfg["autopilot_voice"],
                "name": self.cfg["name"], "quiet": self.cfg["autopilot_quiet"]}

    def _autopilot_ready(self) -> str:
        """"" when the Autopilot can run, otherwise why not: it needs the session overview (its hooks)."""
        if not self.claude.connected:
            return "Autopilot potřebuje připojený Claude Code."
        if not (self.cfg["claude_hooks"] and self.cfg["show_sessions"]):
            return "Autopilot potřebuje přehled relací: zapni ho v Nastavení › Claude."
        return ""

    def _drive_autopilot(self, current: list[sessions.Session]):
        """Every second with the session overview: the sessions on the Autopilot move on, the panel shows their
        round or next call, what happened comes as a bubble, the window (when open) follows."""
        ap = self.autopilot
        ap.tick(self.tracker.sessions)
        for s in current:
            pilot = ap.pilots.get(s.id)
            s.autopilot, s.autopilot_note = (pilot.label(), pilot.describe()) if pilot else ("", "")
        self.button.set_autopilot_count(len(ap.pilots))
        window = self.autopilot_window
        for kind, session_id, title, text in ap.drain_events():
            if kind in ("test", "account"):
                if window is not None:
                    if kind == "account":
                        window.say_calls(f"Klíč funguje, kredit na účtu Bland AI: {money(float(text))}." if text else
                                         "Klíč funguje.", ok=True)
                    else:
                        window.say_calls(text, ok=True)
            elif kind in ("test-error", "account-error"):
                if window is not None and window.isVisible():
                    window.say_calls(text, warn=True)
                else:
                    self._notify(text, error=True, title="Autopilot")
            else:
                self._notify(text, title=title or "Autopilot", kind=kind, note="autopilot",
                             on_click=lambda sid=session_id: self.open_autopilot(sid))
        if window is not None and window.isVisible():
            window.show_state(current, ap.pilots)

    def open_autopilot(self, session_id: str = ""):
        if self.autopilot_window is None:
            window = self.autopilot_window = AutopilotWindow(self.cfg, lambda: self.cfg["folder_colors"])
            window.settings_saved.connect(self._autopilot_saved)
            window.test_requested.connect(self._autopilot_test)
            window.start_requested.connect(self._autopilot_start)
            window.stop_requested.connect(self._autopilot_stop)
            window.call_requested.connect(self._autopilot_call)
        window = self.autopilot_window
        if session_id:
            window.choose(session_id)
        current = sorted(self.tracker.sessions.values(), key=lambda s: (s.folder.lower(), s.started))
        window.show_state(current if self.session_timer.isActive() else [], self.autopilot.pilots)
        if not self._bring_window(window):
            window.show()
            self._bring_window(window)
        if why := self._autopilot_ready():
            window.say_calls(why, warn=True)
        elif not (self.cfg["autopilot_phone"] and self._bland_key):
            window.say_calls("Vyplň svoje číslo a klíč Bland AI, ulož a zkus hovor.")

    def _autopilot_saved(self, values: dict):
        self.cfg["autopilot_phone"] = values["phone"]
        self.cfg["autopilot_voice"] = values["voice"]
        self.cfg["autopilot_quiet"] = values["quiet"]
        if values["key"] is not None:
            self._bland_key = values["key"]
            self.cfg["autopilot_key"] = bland.protect(values["key"])
        config.save(self.cfg)
        log.info("Autopilot: nastavení hovorů uloženo (číslo %s, klíč %s)", bland.masked(values["phone"]),
                 "je" if self._bland_key else "není")
        window = self.autopilot_window
        window.key_saved(bool(self._bland_key))
        if self._bland_key:
            window.say_calls("Uloženo, ověřuji klíč…")
            self.autopilot.check_account(self._bland_key)
        else:
            window.say_calls("Uloženo. Bez klíče Bland AI Autopilot volat nebude.", warn=True)

    def _autopilot_test(self):
        window = self.autopilot_window
        if why := self.autopilot.test_call():
            window.say_calls(why, warn=True)
        else:
            log.info("Autopilot: zkušební hovor na %s", bland.masked(self.cfg["autopilot_phone"]))
            window.say_calls("Volám přes Bland AI…")

    def _autopilot_start(self, session_id: str, goal: str, interval: int):
        window, s = self.autopilot_window, self.tracker.sessions.get(session_id)
        why = self._autopilot_ready() or ("Relace mezitím skončila." if s is None else "") or \
            self.autopilot.start(s, goal, interval)
        if why:
            window.say(why, warn=True)
            return
        window.say("Předávám relaci zadání prvního kola…")
        self._poll_sessions()

    def _autopilot_stop(self, session_id: str):
        self.autopilot.stop(session_id, "vypnuto v okně Autopilot")
        self.autopilot_window.say("Autopilot je vypnutý, relace běží dál jako dřív.")
        self._poll_sessions()

    def _autopilot_call(self, session_id: str):
        self.autopilot.call_now(session_id)
        self._poll_sessions()

    @staticmethod
    def _bring_window(window) -> bool:
        """An Orbit window that is already open to the front (True), or False when there is none."""
        if window is None or not window.isVisible():
            return False
        window.showNormal()
        window.raise_()
        window.activateWindow()
        return True

    def _choose_favorites(self):
        if self._bring_window(self.favorites_dialog):
            return
        dialog = self.favorites_dialog = FavoritesDialog(self.cfg["favorite_folders"], agent.project_folders(),
                                                         self.cfg["folder_colors"])
        dialog.saved.connect(self._favorites_saved)
        dialog.color_chosen.connect(lambda folder, color: self._set_folder_color(colors.key(folder), color or None))
        dialog.show()
        self._bring_window(dialog)

    def _favorites_saved(self, folders: list):
        self.cfg["favorite_folders"] = folders
        config.save(self.cfg)
        log.info("Oblíbené složky: %d", len(folders))

    def _new_repo(self, model: str = ""):
        """model: the one picked under the +, for the session that opens in the new repo."""
        self._repo_model = model
        if self._bring_window(self.repo_dialog):
            return
        dialog = self.repo_dialog = NewRepoDialog(
            favorites.default_parent(self.cfg["favorite_folders"] or agent.project_folders()))
        dialog.created.connect(self._repo_created)
        dialog.show()
        self._bring_window(dialog)

    def _repo_created(self, path: str, git_problem: str):
        log.info("Nové repo %s%s", Path(path).name, " (bez gitu)" if git_problem else "")
        self.cfg["favorite_folders"] = favorites.add(self.cfg["favorite_folders"], path)
        config.save(self.cfg)
        if self.favorites_dialog is not None and self.favorites_dialog.isVisible():
            self.favorites_dialog.include(path)  # its Uložit mustn't drop the new one
        if git_problem:
            self._notify(f"Složka {Path(path).name} je založená, ale {git_problem}")
        self._open_favorite(path, getattr(self, "_repo_model", ""))

    def open_notebook(self):
        if self.notebook and self.notebook.isVisible():
            self.notebook.showNormal()
            self.notebook.raise_()
            self.notebook.activateWindow()
            return
        self.notebook = Notebook(self.tasks, agent.project_folders(), self.cfg["folder_colors"], self._next_check)
        self.notebook.changed.connect(self._tasks_changed)
        self.notebook.start_requested.connect(lambda task_id: self._check_tasks(task_id))
        self.notebook.show()

    def _next_check(self) -> str:
        """When the active tasks are looked at next ("10:30")."""
        if not self.tasks_timer.isActive():
            return ""
        at = time.localtime(time.time() + self.tasks_timer.remainingTime() / 1000)
        return f"{at.tm_hour}:{at.tm_min:02d}"

    def _tasks_changed(self):
        self.button.set_notes_count(sum(t.status == "active" for t in self.tasks))

    def _check_tasks(self, task_id: str = ""):
        """Every half hour (or "Začít teď", task_id): the first active task that hasn't run yet gets offered as a new
        session in its folder, after the user's yes (by voice through the agent, or a click on the bubble)."""
        asked = bool(task_id)
        if not asked:
            self.tasks_timer.start(tasks.CHECK_EVERY_MS)  # the half hour again (a sooner check is a one-off)
        task = next((t for t in self.tasks if t.id == task_id), None) if asked else tasks.next_to_offer(self.tasks)
        if not task:
            return
        if not self.claude.connected:
            if asked:
                self._notify("Úkol spustím, až bude Claude připojený (Nastavení › Claude).", error=True)
            return
        folder = agent.known_folder(task.folder)
        if not folder:
            if asked:
                self._notify(f"Složka {task.folder or '(žádná)'} není v seznamu složek Claude Code, úkol nemá kde "
                             "běžet. Vyber v poznámkách jinou.", error=True)
            return
        if self._confirm:  # another question waits for the user: this one comes a minute later
            if asked:
                self._notify("Nejdřív odpověz na otázku, která čeká, pak úkol začni znovu.")
            else:
                self.tasks_timer.start(tasks.NEXT_SOON_MS)
            return
        label = agent.folder_label(folder)
        title = task.title or "bez názvu"
        log.info("Úkol ve složce %s: nabízím spuštění", label)
        self._confirm = {"id": f"task-{task.id}-{time.monotonic()}", "kind": "task", "task": task.id,
                         "shown": time.monotonic()}
        self.confirm_timer.start()
        self._feed_update(you="", reply="", send={"tool": "task", "name": f"Úkol: {title}", "folder": label,
                                                  "message": "nová relace se zadáním úkolu", "status": "confirm",
                                                  "session_id": ""})
        self._set_agent_state("confirm")
        answer = " Klikni sem a začnu" + (", nebo řekni agentovi „jo“." if self.cfg["agent"] else ".")
        confirm_id = self._confirm["id"]
        self._notify(f"Otevřu pro něj novou relaci ve složce {label}.{answer}", kind="waiting", title=f"Úkol: {title}",
                     on_click=lambda: self._task_clicked(confirm_id))
        self._speak(f"{'Úkol' if asked else 'Aktivní úkol'}: {title}. Otevřu pro něj novou relaci ve složce {label}. "
                    "Mám?", wait=True, kind="confirm")

    def _task_clicked(self, confirm_id: str):
        """A click on the task's bubble: yes, while that question still waits."""
        if self._confirm and self._confirm["id"] == confirm_id:
            request, self._confirm = self._confirm, None
            self.confirm_timer.stop()
            self._answer_task(request, True, "")

    def _answer_task(self, request: dict, verdict: bool | None, text: str):
        task = next((t for t in self.tasks if t.id == request["task"]), None)
        if verdict and task:
            log.info("Úkol: spouštím")
            self._feed_update(send=dict(self._feed.get("send") or {}, status="opening"))
            self._set_agent_state(self._agent_rest())
            prompt, name = tasks.prompt_for(task), self.cfg["name"]
            threading.Thread(target=lambda: self.bridge.task_done.emit(
                task.id, *tasks.start_session(task.folder, prompt, name, task_id=task.id)), daemon=True).start()
            return
        if verdict is False and task:
            task.declined = time.time()  # not offered again by itself
            self._save_tasks()
            log.info("Úkol: odmítnut")
        # turned down: the next active one comes a minute later; no answer to it: this one again in a while
        self.tasks_timer.start(tasks.NEXT_SOON_MS if verdict is False else tasks.RETRY_MS)
        if send := self._feed.get("send"):
            self._feed_update(send=dict(send, status="cancelled" if verdict is False else "expired"))
        self._set_agent_state(self._agent_rest())
        if verdict is None and text:  # no answer to it ("a co m-tex?"): meant for the agent
            self._agent_heard(text)

    def _task_done(self, task_id: str, ok: bool, text: str):
        task = next((t for t in self.tasks if t.id == task_id), None)
        log.info("Úkol: relace %s", "otevřena" if ok else "nejde otevřít")
        if ok and task:
            # its session runs: off the active ones, into Hotovo (the session reports there through orbit-ukoly)
            task.started, task.status = time.time(), "done"
            self._save_tasks()
            self.tasks_timer.start(tasks.NEXT_SOON_MS)  # the next active task a minute later
        if send := self._feed.get("send"):
            self._feed_update(send=dict(send, status="opened" if ok else "failed"))
        if not ok:
            self._notify(text, error=True, title="Úkol se nespustil")

    def _check_inbox(self):
        """What the session of a task left in the inbox (the orbit-ukoly mod): its notes go to the task, "done"
        moves it to Hotovo with a bubble. Orbit stays the only writer of tasks.json."""
        applied = tasks.apply_inbox(self.tasks, tasks.read_inbox())
        if not applied:
            return
        log.info("Zprávy od relací k úkolům: %d", len(applied))
        self._save_tasks()
        for task, msg in applied:
            if msg["action"] == "done":
                self._notify(msg["text"] or "Relace úkol dokončila, je v Hotovo.", kind="done",
                             title=f"Hotovo: {task.title or 'úkol bez názvu'}", on_click=self.open_notebook)

    def _save_tasks(self):
        try:
            tasks.save(self.tasks)
        except OSError as e:
            log.exception("Úkoly nejde uložit")
            self._notify(f"Úkoly nejde uložit: {e}", error=True)
        if self.notebook and self.notebook.isVisible():
            self.notebook.refresh()
        self._tasks_changed()

    def _agent_rest(self) -> str:
        """What the agent's chip shows when it isn't listening or speaking."""
        return "confirm" if self._confirm else "thinking" if self.agent.busy else "idle"

    def _set_agent_state(self, state: str):
        self._agent_state = state
        self.refresh()

    def _feed_update(self, **changes):
        self._feed.update(changes)
        self._feed = {k: v for k, v in self._feed.items() if v}
        self.button.set_agent_feed(dict(self._feed))
        self.feed_timer.start()
        self._feed_to_history()

    def _feed_expired(self):
        if self._agent_state != "idle":
            self.feed_timer.start()
            return
        self._feed = {}
        self.button.set_agent_feed(None)

    # -- self-improving vocabulary ----------------------------------------------------------

    def _maybe_learn(self, force: bool = False):
        """After every LEARN_EVERY new transcripts in the log or CORRECTIONS_EVERY corrections of the user's (or on
        request), let Claude extend the vocabulary."""
        if self._learning or (not force and (not self.cfg["learn_vocabulary"] or time.time() < self._learn_retry_at)):
            return
        if not self.claude.connected:
            if force:
                self._notify("Slovník se učí přes Clauda, a ten není připojený. Připojíš ho v nastavení (Claude).")
            return
        self._learning = True
        since = self.cfg["learned_until"]
        words, fixes = vocab.parse_words(self.cfg["vocabulary"]), list(self.cfg["replacements"])
        name, about = self.cfg["name"], self.cfg["about"]

        def run():
            try:
                new, corrections = learning.transcripts_since(since), learning.corrections_since(since)
                enough = (new or corrections) if force else (
                    len(new) >= learning.LEARN_EVERY or len(corrections) >= learning.CORRECTIONS_EVERY)
                if not enough:
                    self.bridge.learned.emit({"force": force, "count": len(new)})
                    return
                suggestion = learning.suggest([t for _, t in new], words, fixes, name, about, corrections)
                until = max([at for at, _ in new[-1:]] + [c["at"] for c in corrections])
                self.bridge.learned.emit({"force": force, "count": len(new), "corrections": len(corrections),
                                          "until": until, "suggestion": suggestion})
            except Exception as e:
                log.warning("Učení slovníku selhalo: %s", e, exc_info=not isinstance(e, claude_cli.ClaudeError))
                self.bridge.learn_failed.emit(str(e) if force else "")

        threading.Thread(target=run, daemon=True).start()

    def _learned(self, result):
        if self.dialog is not None:  # the settings dialog would overwrite the vocabulary on save
            QTimer.singleShot(5000, lambda: self._learned(result))
            return
        self._learning = False
        if "suggestion" not in result:
            if result["force"]:
                self._notify("Od posledního učení nepřibyly žádné diktáty.")
            return
        vocabulary, replacements, words, fixes = learning.merge(self.cfg["vocabulary"], self.cfg["replacements"],
                                                                result["suggestion"])
        self.cfg.update(vocabulary=vocabulary, replacements=replacements, learned_until=result["until"])
        config.save(self.cfg)
        log.info("Učení z %d diktátů a %d oprav: slovník + %s, opravy + %s", result["count"],
                 result.get("corrections", 0), words, fixes)
        lines = [f"Slovník: {', '.join(words)}"] if words else []
        lines += [f"Oprava: {w} → {r}" for w, r in fixes]
        if lines:
            self._notify("Naučil jsem se z diktátů\n" + "\n".join(lines))
        elif result["force"]:
            self._notify(f"Z {result['count']} nových diktátů není co se učit.")

    def _learn_failed(self, msg):
        self._learning = False
        self._learn_retry_at = time.time() + 3600
        if msg:
            self._notify(f"Učení slovníku selhalo: {msg}", error=True)

    # -- UI ---------------------------------------------------------------------------------

    def refresh(self):
        key = hotkey.binding_name(self.cfg["ptt"])
        for_agent = self.take is not None and self.take.agent
        pencil = False  # an edit: a pencil on the button instead of the microphone
        status = ""  # what it's busy with, in words next to the circles (FloatingButton.set_status)
        if self.recorder.live and not for_agent:
            pencil = self.take is not None and self.take.edit
            state, tip = "recording", ("Úprava textu: řekni, co s textem udělat, a pusť klávesu" if pencil else
                                       "Nahrávám… pusť klávesu a text se vloží")
        elif self.pending or self._rewriting:
            pencil = self.pending <= self._edit_pending
            state, tip = "busy", "Upravuji text podle pokynu…" if pencil else "Přepisuji…"
            if pencil:
                status = "Claude upravuje text…" if self._rewriting and not self.pending else "Přepisuji pokyn…"
            elif any(t.asking for t in self._held_takes):
                status = "Claude kontroluje přepis…"
                tip = (f"Claude kontroluje přepis: Whisper a druhý rozpoznávač slyšeli něco jinak, tak text vložím "
                       f"až opravený (čekám nejvýš {PRECHECK_WAIT_S} s).")
            else:
                status = "Přepisuji…"
        elif self.server_state == "nomodel" and self.downloads.running(self.cfg["model"]):
            state = "loading"
            tip = f"Stahuji model pro rozpoznávání řeči… {self.downloads.percent(self.cfg['model'])} %"
        elif self.server_state == "nomodel":
            state, tip = "error", "Chybí model pro rozpoznávání řeči. Stáhneš ho v nastavení."
        elif self.server_state == "loading":
            state, tip = "loading", "Načítám model pro rozpoznávání řeči…"
        elif self.server_state == "error":
            state, tip = "error", "Rozpoznávání řeči neběží. Podrž klávesu a zkusím ho spustit znovu."
        else:
            state, tip = "idle", f"Drž {key} (nebo toto tlačítko) a mluv"
        self.button.set_state(state, pencil)
        self.button.set_button_tip(tip)
        self.button.set_status(status)
        if getattr(self, "_landed", False):  # a dictation's text has just gone into the window (_insert_text)
            self._landed = False
            self.button.landed()
        self.button.set_agent_state("listening" if self.recorder.live and for_agent else self._agent_state)
        tray_tip = f"Orbit – {tip}"
        if self.cfg["show_usage"] and self.usage and self.usage.limits:
            tray_tip += "\nClaude: " + " · ".join(f"{lim.label} {lim.percent:.0f} %" for lim in self.usage.limits)
        if getattr(self, "_tray_look", None) != (state, pencil, tray_tip[:127]):  # each is a round trip to Explorer
            self._tray_look = (state, pencil, tray_tip[:127])
            self.tray.setIcon(self.edit_icons[state] if pencil else self.icons[state])
            self.tray.setToolTip(tray_tip[:127])
        self.hint_action.setText(f"Mluvení: drž {key}")

    def _notify(self, msg, error=False, title="Orbit", kind=None, note="", session_id=None, url="", on_click=None,
                quiet=False):
        """Orbit's bubble at the mic button, with Orbit's sound. kind: 'done', 'waiting', 'error' or 'info'
        (default from `error`); note: small text right of the title; session_id: a click switches to it;
        url: a click opens it; on_click: called on a click; quiet: no sound (the transcript check's, which comes
        after many dictations)."""
        kind = kind or ("error" if error else "info")
        if not winutil.accepts_notifications():  # full-screen game or presentation: Windows holds it for later
            icon = QSystemTrayIcon.Warning if kind == "error" else QSystemTrayIcon.Information
            self.tray.showMessage(title, msg, icon, 6000)
            return
        # the new one opens out of the one before it, or out of the words next to the circles
        old, out_of = self.bubble, None
        try:
            if self.button.isVisible():
                out_of = old.handover() if old else self.button.status_handover()
        except Exception:  # (it just comes the way it did without)
            log.exception("Bublina se nemá z čeho otevřít")
        if old and out_of is None:
            old.dismiss()
        bubble = self.bubble = Bubble(kind, title, msg, note)
        if on_click:
            bubble.clicked.connect(on_click)
        elif session_id:
            bubble.clicked.connect(lambda: self._focus_session(session_id))
        elif url.startswith("https://claude.ai/"):  # an artifact (the URL comes from a hook file: nothing else)
            bubble.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(url)))
        bubble.closed.connect(lambda: self._bubble_closed(bubble))
        if self.button.isVisible():
            self.button.set_held(True)
            self.button.wake()
            bubble.show_near(*self.button.bubble_anchor(), out_of)
        else:
            bubble.show_near(None)
        if not self.cfg["muted"] and not quiet:
            winutil.play(kind)

    def _bubble_closed(self, bubble):
        if self.bubble is bubble:
            self.bubble = None
            self.button.set_held(False)

    def _tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.open_settings()

    def _show_menu(self, pos: QPoint):
        self.menu.popup(pos)

    def _menu_opening(self):
        self.claude.check_release()  # at most once an hour; the item changes when the answer comes
        self._show_claude_version()

    def _show_claude_version(self):
        """Claude Code's version in the panel (between it and the circles) and in the menu: whether it's the newest,
        or the update on offer."""
        self.button.set_claude_version(self._claude_version_line())
        c, s = self.claude, self.claude.status
        action = self.claude_version_action
        action.setVisible(bool(s and s.installed))
        if not action.isVisible():
            return
        r = c.release
        name = f"Claude Code {r.installed if r and r.installed else s.version}".strip()
        if c.updating:
            text = "Aktualizuju Claude Code…"
        elif r is not None and r.behind:
            text = f"Aktualizovat Claude Code na {r.latest} (teď {r.installed})"
        elif r is not None and r.latest:
            text = f"{name}: nejnovější verze"
        else:
            text = f"{name}: zjišťuju novou verzi…" if c.checking_release else name
        action.setText(text)
        action.setEnabled(not c.updating and r is not None and r.behind)

    def _claude_version_line(self) -> dict | None:
        """What the panel's version pill shows (ui.FloatingButton.set_claude_version); None without Claude Code or
        while its version isn't known."""
        c, s = self.claude, self.claude.status
        r = c.release
        installed = (r.installed if r and r.installed else s.version) if s and s.installed else ""
        if not installed:
            return None
        note, ok = c.update_note
        state = "updating" if c.updating else "failed" if not ok and r and r.behind else \
            "new" if r and r.behind else "current" if r and r.latest else "unknown"
        if state == "updating":
            tip = "Běží oficiální aktualizace Claude Code (claude update) na pozadí, obvykle do minuty."
        elif state == "failed":
            tip = f"{note}\nKlikni na Zkusit znovu."
        elif state == "new":
            tip = (f"Je nová verze Claude Code {r.latest} (teď máš {installed}).\nKlikni na Aktualizovat a spustím "
                   "oficiální aktualizaci (claude update) na pozadí, obvykle do minuty. Běžící relace jedou dál na "
                   "staré verzi, nová platí pro relace spuštěné potom.")
            if not r.auto_updates:
                tip += "\nAutomatické aktualizace má Claude Code vypnuté, proto sama nepřišla."
        elif state == "current":
            tip = f"Claude Code {installed} je nejnovější verze" + (
                f" (kanál {r.channel})." if r.channel != "latest" else ".")
        else:
            tip = r.error if r and r.error else "Zjišťuju, jestli je novější verze."
        if state != "updating" and (stale := claude_setup.stale_sessions_text(c.old_sessions)):
            tip += "\n" + stale
        return {"installed": installed, "latest": r.latest if r else "", "state": state, "target": c.updating,
                "tip": tip}

    def _update_claude_from_menu(self):
        r = self.claude.release
        self.claude.update_claude()
        if self.claude.updating:
            self._notify("Běží to na pozadí, obvykle do minuty. Ozvu se, až to bude hotové.",
                         title=f"Aktualizuju Claude Code na {r.latest}" if r and r.behind else "Aktualizuju Claude Code")

    def _claude_updated(self, result):
        """How the update ended, in a bubble (open settings show it in their Claude box); a click opens the settings."""
        if self.dialog is not None:
            return
        if not result.ok:
            self._notify(result.text, title="Claude Code se neaktualizoval", error=True, on_click=self.open_settings)
            return
        stale = len(self.claude.old_sessions)
        text = (f"Hotovo: {result.before} → {result.after}." if result.after != result.before else result.text) + (
            f" Běžící relace ({stale}) jedou na staré verzi, dokud je neotevřeš znovu." if stale else "")
        self._notify(text, title="Claude Code je aktualizovaný" if result.after != result.before else "Claude Code",
                     kind="done", on_click=self.open_settings)

    def _set_button_visible(self, visible: bool):
        self.cfg["show_button"] = visible
        config.save(self.cfg)
        if self.toggle_action.isChecked() != visible:
            self.toggle_action.setChecked(visible)
        self.button.setVisible(visible)

    def _set_collapsed(self, on: bool):
        """Orbit folded into its icon or unfolded: the panel's fold button, a click on the icon, the menu."""
        if self.cfg["collapsed"] != on:
            self.cfg["collapsed"] = on
            config.save(self.cfg)
        if self.collapse_action.isChecked() != on:
            self.collapse_action.setChecked(on)
        self.button.set_collapsed(on, animate=True)

    def _place_button(self):
        """At the saved place when both circles fit on a screen there, pulled onto the screen when they stick out
        (another resolution, scaling or monitor layout), bottom right of the main screen the first time."""
        pos = self.cfg.get("button_pos")
        if pos:
            self.button.place_button(self._on_screen(QPoint(*pos)))
        else:
            geo = QGuiApplication.primaryScreen().availableGeometry()
            side = FloatingButton.DIAMETER + 2 * FloatingButton.MARGIN
            self.button.place_button(QPoint(geo.right() - side - 24, geo.bottom() - side - 24))

    def _on_screen(self, pos: QPoint) -> QPoint:
        """pos (the mic square's top left), moved so that both circles are on one screen."""
        rect = self.button.button_rect(pos)
        if any(s.availableGeometry().contains(rect) for s in QGuiApplication.screens()):
            return pos
        geo = (QGuiApplication.screenAt(rect.center()) or QGuiApplication.primaryScreen()).availableGeometry()
        left = min(max(rect.left(), geo.left()), geo.right() + 1 - rect.width())
        top = min(max(rect.top(), geo.top()), geo.bottom() + 1 - rect.height())
        return QPoint(left + pos.x() - rect.left(), top)

    def _watch_screens(self):
        """A monitor unplugged or the taskbar moved while Orbit runs: keep the button reachable (not saved, so it
        goes back to its place when the monitor is back)."""
        app = QGuiApplication.instance()
        check = lambda *_: QTimer.singleShot(500, self._keep_button_on_screen)
        app.screenAdded.connect(lambda s: (s.availableGeometryChanged.connect(check), check()))
        app.screenRemoved.connect(check)
        for s in QGuiApplication.screens():
            s.availableGeometryChanged.connect(check)

    def _keep_button_on_screen(self):
        pos = self.button.button_pos()
        fitted = self._on_screen(pos)
        if fitted != pos:
            log.info("Tlačítko bylo mimo obrazovku, přesouvám ho")
            self.button.place_button(fitted)

    def _keep_button_on_top(self):
        """Every second: the button back in front when Windows has put other programs' windows over it (Pepa 17 Oct:
        "Orbit goes behind the browser"; it stays flagged topmost then and Qt never fixes it, winutil.windows_above),
        or it lost being topmost. Not while a full-screen game, video or presentation is in front: Windows' call,
        the button comes back when it's over."""
        if not self.button.isVisible():
            return
        hwnd = int(self.button.winId())
        above, topmost = winutil.windows_above(hwnd), winutil.is_topmost(hwnd)
        if not above and topmost:
            return
        if not winutil.accepts_notifications():
            return
        winutil.put_on_top(hwnd)
        if time.monotonic() - self._buried_logged > 60:
            self._buried_logged = time.monotonic()
            names = list(dict.fromkeys(inserter.app_name(h) or "?" for h in above))
            log.info("Tlačítko bylo za okny jiných programů (%s%s), vracím ho dopředu", ", ".join(names[:4]) or "žádné",
                     "" if topmost else ", ztratilo „vždy navrchu“")

    def _button_moved(self, pos: QPoint):
        self.cfg["button_pos"] = [pos.x(), pos.y()]
        config.save(self.cfg)

    def _export_vocabulary(self):
        if self.dialog is not None:  # the settings hold the newest words, maybe not saved yet
            self.dialog.raise_()
            self.dialog.export_vocabulary()
            return
        path = export_vocabulary(None, self.cfg["vocabulary"], self.cfg["replacements"])
        if path:
            self._notify(f"Slovník je uložený v {path}. Na jiném počítači ho načteš v menu Orbitu: Importovat "
                         "slovník.", title="Slovník")

    def _import_vocabulary(self):
        if self.dialog is not None:  # it would overwrite the import on save: import into its fields instead
            self.dialog.raise_()
            self.dialog.import_vocabulary()
            return
        result = import_vocabulary(None, self.cfg["vocabulary"], self.cfg["replacements"])
        if result is None:
            return
        merged, message = result
        self.cfg.update(vocabulary=merged.vocabulary, replacements=merged.replacements)
        config.save(self.cfg)
        log.info("Import slovníku: + %d slov, + %d oprav, nevešlo se %d", len(merged.added_words),
                 len(merged.added_fixes), len(merged.left_out))
        if merged.left_out:  # the whole list, a bubble would cut it
            message_box(None, "Slovník je načtený, ale celý se nevešel.", message, warning=True)
        else:
            self._notify(message, title="Slovník", kind="done")

    def _mic_list(self) -> tuple[list[str], set]:
        """The microphones now (PortAudio re-initialized to see newly plugged ones, when no stream is open) and
        which of them are Bluetooth hands-free."""
        refresh = not self.recorder.active
        if refresh:
            self._stop_speech()
            refresh = self._release_sound_card(wait=3)
        if refresh:
            self.recorder.shutdown()  # PortAudio re-init needs the stream closed
        mics = input_devices(refresh=refresh)
        return mics, {m for m in (None, *mics) if is_bluetooth_handsfree(m)}

    def _release_sound_card(self, wait: float = 1) -> bool:
        """Before PortAudio is re-initialized (Recorder.may_refresh): Pa_Terminate frees every stream, Piper's playing
        one too, under its thread (a native crash). Piper stops and lets go first; False when it doesn't in time."""
        if self.piper is None:
            return True
        self.piper.stop()
        return self.piper.release(wait)

    def open_settings(self):
        if self.dialog is not None:
            self.dialog.raise_()
            self.dialog.activateWindow()
            return
        if self.wizard is not None:  # one window with the mic and the key capture at a time
            self.wizard.raise_()
            self.wizard.activateWindow()
            return
        mics, handsfree = self._mic_list()
        self.recorder.set_monitor(True)  # the live meter in settings – only while the window is open
        dlg = SettingsDialog(self.cfg, mics, config.available_models(), winutil.autostart_enabled(),
                             lambda: self.recorder.level, handsfree, self.claude, self.downloads)
        self.dialog = dlg
        dlg.mic_changed.connect(self.recorder.configure)
        dlg.voice_preview.connect(self._preview_voice)
        voice_before = self.cfg["voice"]
        dlg.capture_requested.connect(self._capture_key)
        dlg.binding_refused.connect(self.ptt.set_binding)
        dlg.agent_capture_requested.connect(self._capture_agent_key)
        self.bridge.captured.connect(dlg.on_captured)
        self.bridge.agent_captured.connect(dlg.on_agent_captured)
        self.claude.refresh()  # installed or logged in from a terminal since the last check
        self.claude.check_release(max_age=600)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        accepted = dlg.exec() == SettingsDialog.Accepted
        self.bridge.captured.disconnect(dlg.on_captured)
        self.bridge.agent_captured.disconnect(dlg.on_agent_captured)
        self.ptt.cancel_capture()
        self._end_agent_capture()
        self.recorder.set_monitor(False)
        self.dialog = None
        self._apply_agent_setting()  # its hook may have been paused for a capture
        if not accepted:
            self.cfg["voice"] = voice_before  # a voice only listened to
            self.ptt.set_binding(self.cfg["ptt"])  # capture already switched it – revert
            self.recorder.configure(self.cfg["mic"])
            return
        self._apply_values(dlg.values())

    def open_wizard(self, start: str = "welcome"):
        """The first-run wizard (also from the menu, and from "Připojit Clauda" in the panel: start="claude")."""
        if self.wizard is not None:
            self.wizard.raise_()
            self.wizard.activateWindow()
            return
        if self.dialog is not None:
            self.dialog.raise_()
            self.dialog.activateWindow()
            return
        mics, handsfree = self._mic_list()
        wizard = self.wizard = Wizard(self.cfg, mics, handsfree, lambda: self.recorder.level, self.claude,
                                      self.downloads, winutil.autostart_enabled(), self.cfg["wizard_pending"], start)
        wizard.mic_changed.connect(self.recorder.configure)
        wizard.monitor.connect(self.recorder.set_monitor)  # the mic is open only while its page is on screen
        wizard.model_chosen.connect(self._wizard_model)
        wizard.capture_requested.connect(self._capture_key)
        wizard.binding_refused.connect(self.ptt.set_binding)
        self.bridge.captured.connect(wizard.on_captured)
        wizard.finished.connect(self._wizard_closed)
        self.claude.refresh()
        log.info("Průvodce nastavením otevřen (%s)", start)
        wizard.show()
        wizard.raise_()
        wizard.activateWindow()

    # -- capturing a new key (settings, wizard) ---------------------------------------------

    def _capture_key(self):
        """The dictation's next key or button press becomes its new binding. The agent's hook is off meanwhile: as
        the newer hook it would see the press first and start listening instead."""
        self._pause_agent_key()
        self.ptt.capture(self.bridge.captured.emit)

    def _pause_agent_key(self):
        if self.agent_ptt is not None:
            self.agent_ptt.stop()
            self.agent_ptt = None  # _key_captured puts it back (_apply_agent_setting)

    def _key_captured(self, _binding=None):
        if self.dialog is None and self.wizard is None:
            return
        QTimer.singleShot(1500, self._resume_agent_key)  # after the captured key's release (swallowed by its hook)

    def _resume_agent_key(self):
        if self._agent_capture is not None:
            return  # _end_agent_capture puts it back
        if not self.ptt.released():  # another capture started meanwhile
            QTimer.singleShot(500, self._resume_agent_key)
            return
        self._apply_agent_setting()

    def _capture_agent_key(self):
        """Settings: the agent's new button. A hook of its own just for this (the dictation's would take the key as
        its own); stopped once the captured key is let go."""
        self._end_agent_capture()
        self._pause_agent_key()
        capture = self._agent_capture = hotkey.PushToTalk({"kind": "key", "code": -1}, lambda: None, lambda: None)
        capture.start()
        capture.capture(self.bridge.agent_captured.emit)

    def _agent_key_captured(self, _binding=None):
        self._agent_capture_wait = 0
        self._agent_capture_timer.start()

    def _poll_agent_capture(self):
        """Stops the capture hook once it has swallowed the release too (or after 10 s)."""
        capture = self._agent_capture
        self._agent_capture_wait += 1
        if capture is None or capture.released() or self._agent_capture_wait > 100:
            self._end_agent_capture()

    def _end_agent_capture(self):
        self._agent_capture_timer.stop()
        capture, self._agent_capture = self._agent_capture, None
        if capture is not None:
            capture.stop()
            self._apply_agent_setting()

    def _wizard_model(self, model: str):
        """The wizard's model page was left: that model from now on, so the last page can try it out."""
        if model != self.cfg["model"]:
            self.cfg["model"] = model
            config.save(self.cfg)
            self._start_server()

    def _wizard_closed(self, _result=None):
        """Finished or closed early: what was set so far counts (consents only from the page that asks)."""
        wizard, self.wizard = self.wizard, None
        if wizard is None:
            return
        self.bridge.captured.disconnect(wizard.on_captured)
        self.ptt.cancel_capture()
        self.recorder.set_monitor(False)
        values = wizard.values()
        wizard.deleteLater()
        log.info("Průvodce nastavením zavřen")
        self.cfg["wizard_pending"] = False
        self._apply_values(values)
        if self.server_state == "nomodel" and not self.downloads.running(self.cfg["model"]):
            self._notify(self._model_missing_text(), title="Rozpoznávání řeči")

    def _apply_values(self, values: dict):
        """New settings from the settings dialog or the wizard: save them and make them take effect."""
        self._cfg_doubtful = False  # the user's own choice now, also a "no"
        autostart = values.pop("autostart", None)
        if autostart is not None and autostart != winutil.autostart_enabled():
            try:
                winutil.set_autostart(autostart)
            except OSError as e:
                log.exception("Spouštění s Windows nejde nastavit")
                self._notify(f"Spouštění s Windows nejde nastavit: {e}", error=True)
        restart_server = values.get("model", self.cfg["model"]) != self.cfg["model"] or \
            self.server_state in ("nomodel", "error")
        if self.cfg["read_artifacts"] and not values.get("read_artifacts", True):
            self._stop_speech(artifacts_only=True)
        self.cfg.update(values)
        config.save(self.cfg)
        self.history.set_persist(self.cfg["keep_history"])
        self._history_changed()
        self.agent.name = self.cfg["name"]  # its next conversation uses it
        self.ptt.set_binding(self.cfg["ptt"])
        self.recorder.configure(self.cfg["mic"])
        self.recorder.split = self.cfg["live_transcribe"]
        self._set_button_visible(self.cfg["show_button"])
        self.button.set_fade_after(self.cfg["fade_after_s"])
        self._apply_usage_setting()
        self._apply_sessions_setting()
        self._apply_agent_setting()
        self._prepare_voice()
        self._apply_check_setting()
        if "model" in values and not config.model_present(self.cfg["model"]):
            self.downloads.start(self.cfg["model"])  # a model chosen but not here yet
        if restart_server:
            self._start_server()
        self.refresh()

    def shutdown(self):
        self.downloads.cancel_all()  # the .part files stay: the next start resumes them
        if self.take:
            self.take.cancelled = True
            self.take.drop_rewriter()
            self.take.drop_checker()
        # queued pieces would wait for a server that's gone and keep Orbit (and its single-instance mutex) alive
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.second_executor.shutdown(wait=False, cancel_futures=True)
        if self.second_opinion:
            self.second_opinion.close()
        check.close()
        self.ptt.stop()
        if self.agent_ptt:
            self.agent_ptt.stop()
        self.agent.stop()
        self.autopilot.shutdown()
        self.recorder.shutdown()
        self.ducker.shutdown()
        self.server.stop()
        self.tray.hide()


_crash_file = None  # kept open: faulthandler writes into it when the process dies in native code


def _setup_logging():
    """orbit.log in the data folder, at most ~3 MB (1 MB + 2 older ones). Vocabulary learning reads it back.
    What people said, read or opened is logged only as lengths (ORBIT_DEBUG=1: the texts too, at debug level).
    Every error ends up there: in Qt slots (Orbit keeps running), in threads, Qt's own warnings (debug level), and a
    crash in native code (PortAudio, Qt, a driver) writes every thread's Python stack to crash.log."""
    global _crash_file
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(config.LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    level = logging.DEBUG if os.environ.get("ORBIT_DEBUG") else logging.INFO
    logging.basicConfig(level=level, handlers=[handler], format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.INFO)  # one line per request at debug
    sys.excepthook = lambda *exc: log.critical("Neošetřená výjimka", exc_info=exc)
    threading.excepthook = lambda a: log.critical("Neošetřená výjimka ve vlákně %s", a.thread.name if a.thread else "?",
                                                  exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    sys.unraisablehook = lambda u: log.error("Výjimka, kterou nešlo předat dál (%s)", u.err_msg or u.object,
                                             exc_info=(u.exc_type, u.exc_value, u.exc_traceback))
    qt_log = logging.getLogger("qt")
    qInstallMessageHandler(lambda mode, context, message: qt_log.log(
        logging.CRITICAL if mode == QtMsgType.QtFatalMsg else logging.DEBUG, "%s", message))
    try:
        _crash_file = open(config.DATA_DIR / "crash.log", "a", encoding="utf-8")
        faulthandler.enable(_crash_file, all_threads=True)
    except OSError:
        log.warning("crash.log nejde otevřít, pád v nativním kódu nebude zapsaný")


def main():
    _setup_logging()
    winutil.set_app_id()
    app = QApplication(sys.argv)
    app.setApplicationName("Orbit")
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(mic_icon("idle"))
    theme.apply(app)
    if winutil.already_running():
        QMessageBox.information(None, "Orbit", "Orbit už běží – najdeš ho v oznamovací oblasti vedle hodin.")
        return
    log.info("Start Orbit %s (data: %s)", VERSION, config.DATA_DIR)
    try:
        dictation = Dictation()
    except Exception as e:
        log.exception("Orbit se nespustil")
        message_box(None, "Orbit se nespustil.", f"{e}\n\nPodrobnosti jsou v {config.LOG_PATH}", warning=True)
        return
    app.aboutToQuit.connect(dictation.shutdown)
    app.exec()
    log.info("Konec")
