"""The transcript check and what came with it (24 Oct): of Claude's answer only what is a fix goes into the text
(check.fixed_text), one Claude for all dictations that never answers another question than it was asked
(claude_cli.Warm with a stand-in for claude.exe, stream-json), Prepared's answer at its result, the second recognizer's
process (a stand-in for Canary), the silence after the last word cut off (recorder.trim_tail), the "Děkujeme za
pozornost" filter and a replacement keeping Whisper's capital letter.

    .venv\\Scripts\\python.exe -m unittest discover -s tests -p "test_core*.py"
"""
import atexit
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(os.environ.get("ORBIT_TEST_ROOT") or Path(__file__).resolve().parent.parent)  # another copy: before/after
if "app.config" not in sys.modules:  # nothing a test does may touch the real data folder or Claude Code
    _tmp = Path(tempfile.mkdtemp(prefix="orbit-test-"))
    atexit.register(shutil.rmtree, _tmp, True)
    os.environ["ORBIT_DATA_DIR"], os.environ["ORBIT_CLAUDE_DIR"] = str(_tmp / "data"), str(_tmp / "claude")
    sys.path.insert(0, str(ROOT))
    logging.getLogger().addHandler(logging.NullHandler())  # the code's warnings aren't test output

import numpy as np  # noqa: E402

from app import canary, check, claude_cli, downloads, recorder  # noqa: E402
from app.whisper_server import apply_replacements, clean_text  # noqa: E402

RATE = 16000


def tone(seconds: float, level: float = 2000) -> np.ndarray:
    t = np.arange(int(seconds * RATE)) / RATE
    return (np.sin(2 * np.pi * 220 * t) * level).astype(np.int16)


def quiet(seconds: float, level: float = 3) -> np.ndarray:
    return (np.random.default_rng(1).standard_normal(int(seconds * RATE)) * level).astype(np.int16)


class Filters(unittest.TestCase):
    def test_a_replacement_keeps_the_capital_letter(self):
        fix = [["proskoumej", "prozkoumej"], ["comgit", "Comgate"]]
        self.assertEqual(apply_replacements("Proskoumej to.", fix), "Prozkoumej to.")
        self.assertEqual(apply_replacements("tak proskoumej to", fix), "tak prozkoumej to")
        self.assertEqual(apply_replacements("platba přes comgit", fix), "platba přes Comgate")

    def test_dekujeme_za_pozornost(self):
        self.assertEqual(clean_text("Děkujeme za pozornost."), "")
        self.assertEqual(clean_text("Děkujeme za sledování!"), "")
        self.assertEqual(clean_text("…aby to byl Sonnet, nebo Haiku. Děkujeme za pozornost."),
                         "…aby to byl Sonnet, nebo Haiku.")
        # said in an e-mail it stays, and so does a sentence that only has the words in it
        self.assertEqual(clean_text("Posílám ceník. Děkuji za pozornost."), "Posílám ceník. Děkuji za pozornost.")
        self.assertEqual(clean_text("Děkujeme za pozornost, kterou nám věnujete."),
                         "Děkujeme za pozornost, kterou nám věnujete.")


class TrimTail(unittest.TestCase):
    def test_the_silence_after_the_last_word_goes(self):
        audio = np.concatenate([quiet(0.2), tone(2.0), quiet(0.9)])
        trimmed = recorder.trim_tail(audio)
        self.assertAlmostEqual(len(trimmed) / RATE, 0.2 + 2.0 + recorder.TRIM_KEEP_S, delta=0.04)
        np.testing.assert_array_equal(trimmed, audio[:len(trimmed)])

    def test_nothing_said_and_nothing_to_cut(self):
        silence = quiet(1.0)
        self.assertIs(recorder.trim_tail(silence), silence)
        speech = tone(1.0)
        self.assertEqual(len(recorder.trim_tail(speech)), len(speech))
        self.assertEqual(len(recorder.trim_tail(np.zeros(100, np.int16))), 100)

    def test_a_quiet_last_word_stays(self):
        audio = np.concatenate([tone(1.0), quiet(0.2), tone(0.3, level=260), quiet(1.0)])  # a soft "…ne?"
        self.assertGreaterEqual(len(recorder.trim_tail(audio)) / RATE, 1.0 + 0.2 + 0.3 + 0.27)

    def test_a_hissing_mic_counts_its_hiss_as_quiet(self):
        audio = np.concatenate([tone(1.0, level=3000), quiet(1.0, level=200)])  # noise above PAUSE_RMS
        self.assertGreater(len(recorder.trim_tail(audio, noise=0)) / RATE, 1.9)  # the hiss looks like speech
        self.assertLess(len(recorder.trim_tail(audio, noise=200)) / RATE, 1.4)


class Fixes(unittest.TestCase):
    """Claude's answer, a list of fixes, put into the text."""

    def test_the_places_where_the_recognizers_differ(self):
        text, other = "Otehři novou sešn, teď hned.", "otevři novou session teď hned"
        self.assertEqual([(text[a:b], o) for a, b, o in check.differences(text, other)],
                         [("Otehři", "otevři"), ("sešn", "session")])
        # a word only one of them has: with the one before it
        self.assertEqual([("Pusť to", "Pusť")], [("Pusť to hned"[a:b], o) for a, b, o in
                                                 check.differences("Pusť to hned", "Pusť hned")])
        self.assertEqual(check.differences("Totéž.", "totéž"), [])

    def test_no_opposite_and_no_shell_characters(self):
        """"Nepiš" came back as "Napiš" in two of five measured runs; the text often goes into a terminal."""
        for text, other, fix in (("Nepiš tam nic.", "Napiš tam nic.", "Napiš"), ("Nepiš tam nic.", "", ["Nepiš", "Piš"]),
                                 ("Jde to spustit.", "", ["Jde", "Nejde"]), ("Pusť rm tam.", "", ["rm", "rm && ls"])):
            fix = [1, fix] if isinstance(fix, str) else fix
            self.assertEqual(check.fixed_text(text, other, [fix]), text, fix)
        for text, fix, fixed in (("Někde to spustit.", ["Někde to", "Nejde to"], "Nejde to spustit."),
                                 ("Největší PHP.", ["Největší", "Nejnovější"], "Nejnovější PHP."),
                                 ("Dej R&D stranou.", ["Dej R&D", "Dejte R&D"], "Dejte R&D stranou.")):
            self.assertEqual(check.fixed_text(text, "", [fix]), fixed)

    def test_fixes_go_in(self):
        text, other = "Otehři novou sešn hned. Proskoumej zahřízení.", "Otevři novou session hned. Prozkoumej zařízení."
        numbered = [[1, "otevři"], [2, "session."], [3, "Prozkoumej zařízení"]]
        self.assertEqual(check.fixed_text(text, other, numbered), other)
        # without the second recognizer, or outside the differences: the words themselves
        self.assertEqual(check.fixed_text(text, "", [["sešn", "session"], ["Proskoumej zahřízení",
                                                                           "prozkoumej zařízení."]]),
                         "Otehři novou session hned. Prozkoumej zařízení.")
        self.assertEqual(check.fixed_text(text, other, []), text)

    def test_what_is_no_fix_stays_out(self):
        text, other = "Pošli mi ty 2G faktury\nhned teď.", "Pošli mi ty dva G faktury\nhned teďka."
        for entry in ([1, "dva G"], [1, "2G faktury, které jsem slíbil poslat minulý týden kolegovi"], [1, ""],
                      [1, "2G\x1b"], [1, "2\nG"], [7, "3G"], [0, "3G"], [1], "2G", [1, 2], ["není tu", "nic"],
                      ["", "x"], [True, "3G"], ["faktury", "Jasně, posílám."],
                      ["faktury hned", "faktury ihned"]):  # a line break was said there
            self.assertEqual(check.fixed_text(text, other, [entry]), text, entry)
        self.assertEqual(check.fixed_text(text, other, [[7, "nic"], [2, "teďka"]]), text.replace("teď", "teďka"))

    def test_the_first_list_in_the_answer(self):
        self.assertEqual(check.first_list('[[1, "a [b]"]] [[2, "c"]]'), [[1, "a [b]"]])
        self.assertEqual(check.first_list("```json\n[]\n```"), [])
        for unfinished in ("", "Podle", "[", '[[1, "a"]', '[[1, "a]]'):
            self.assertIsNone(check.first_list(unfinished))

    def test_words_run_together_are_split_again(self):
        """24 Oct, Pepa's "Dej to na git, pushni to na git": Whisper wrote two words where he said six, Canary heard
        it right, and the fix was thrown away while words were counted."""
        self.assertEqual(check.fixed_text("Daytona Git, Pushnitona Git,", "Dej to na git, pushni to na git.",
                                          [[1, "Dej to na"], [2, "pushni to na"]]), "Dej to na Git, pushni to na Git,")
        self.assertEqual(check.changes("Daytona Git, Pushnitona Git,", "Dej to na git, pushni to na git,"),
                         [("Daytona", "Dej to na"), ("Git", "git"), ("Pushnitona", "pushni to na"), ("Git", "git")])
        # the bubble: "Git → git" next to them is noise
        self.assertEqual(check.summary(check.changes("Daytona Git, Pushnitona Git,", "Dej to na git, pushni to na git,")),
                         "Daytona → Dej to na, Pushnitona → pushni to na")
        self.assertEqual(check.summary([("git", "Git")]), "git → Git")  # unless that's all there is
        self.assertEqual(check.summary([(str(i), f"x{i}") for i in range(5)]), "0 → x0, 1 → x1, 2 → x2 …")

    def test_what_goes_to_claude(self):
        sent = check.prompt("Otehři to.", "Otevři to.", "Ahoj.", "WindowsTerminal")
        self.assertIn('"other": "Otevři to."', sent)
        self.assertIn('"differences": [[1, "Otehři", "Otevři"]]', sent)
        self.assertIn('"before": "Ahoj."', sent)
        self.assertNotIn("other", check.prompt("Otehři to."))
        system = check.system_prompt("Pepa", "e-shop s textilem", "Claude, M-tex")
        self.assertIn("The speaker is Pepa.", system)
        self.assertIn("Claude, M-tex", system)
        self.assertIn("(none)", check.system_prompt())
        self.assertFalse(check.worth_checking("OK."))
        self.assertTrue(check.worth_checking("Pusť to."))


# A stand-in for claude.exe answering question after question. The answer to a dictation "<word> …" is the fix
# <word> -> <word>x and then more nobody asked for; what else happens, its words say:
FAKE_CLAUDE = r"""
import json, os, sys, time
sys.stdin.reconfigure(encoding="utf-8"); sys.stdout.reconfigure(encoding="utf-8")
session, asked, old = 1, 0, None
def out(kind, **more):
    print(json.dumps({"type": kind, "session_id": more.pop("session_id", f"s{session}"), **more}), flush=True)
def event(name, session_id=None, **more):
    out("stream_event", event={"type": name, **more}, **({"session_id": session_id} if session_id else {}))
def say(text, session_id=None):
    event("content_block_delta", session_id, delta={"type": "text_delta", "text": text})
for line in sys.stdin:
    text = json.loads(line)["message"]["content"]
    if text == "/clear":
        old, session, asked = f"s{session}", session + 1, asked + 1
        out("conversation_reset")
        out("result", is_error=False, result="")
        continue
    said = json.loads(text)["text"]
    word = said.split()[0]
    out("system", subtype="init")
    if "odhlášen" in said or ("spadlé spojení" in said and asked):
        out("result", is_error=True, result="Not logged in · Please run /login" if "odhlášen" in said else "API Error")
        continue
    if "umři" in said:
        say('[["' + word)
        os._exit(3)
    if "dlouho" in said:
        time.sleep(60)
    if old:  # something of the question before, late
        say('[["' + word + '", "' + word + 'y"]]', old)
    if "nesmysl" in said:
        say("Podle mě je to dobře.")
        out("result", is_error=False, result="Podle mě je to dobře.")
        continue
    event("message_start")
    say('[["' + word + '", "něco')
    out("system", subtype="api_retry", attempt=1)
    print("tohle není JSON", flush=True)
    event("message_start")  # the request broke off and is sent again
    event("content_block_delta", delta={"type": "thinking_delta", "thinking": "[]"})
    out("rate_limit_event", rate_limit_info={"status": "allowed_warning"})
    fixes = [] if "správně" in said else [[word, word + "x"]]
    for part in json.dumps(fixes, ensure_ascii=False):
        say(part)
    say(' a ještě [["' + word + '", "' + word + 'z"]]')
    time.sleep(0.2)
    out("result", is_error=False, result="[]")
"""


class Claude(unittest.TestCase):
    """check.Checker and claude_cli.Warm against FAKE_CLAUDE."""

    def setUp(self):
        self.saved, self.started = claude_cli._command, []

        def command(system, *more):
            self.started.append(system)
            return [sys.executable, "-I", "-c", FAKE_CLAUDE]
        claude_cli._command = command
        self.addCleanup(setattr, claude_cli, "_command", self.saved)
        self.addCleanup(check.close)

    def gone(self, stream):
        """Has that process ended (soon)?"""
        for _ in range(100):
            if not stream.running:
                return True
            time.sleep(0.05)
        return False

    def test_fixes_nothing_to_fix_and_no_list(self):
        checker = check.Checker("Pepa")
        checker.start()
        self.assertEqual(checker.run("Otehři novou session."), "Otehřix novou session.")
        self.assertEqual(checker.run("Všechno je správně.", "Všechno je správně."), "Všechno je správně.")
        self.assertIsNone(checker.run("Tohle je nesmysl."))
        self.assertEqual(len(self.started), 1)  # one process for all of them

    def test_every_question_gets_its_own_answer(self):
        """One after another and several at once (two dictations quickly after each other)."""
        texts = [f"slovo{i} a dost." for i in range(12)]
        for text in texts[:4]:
            self.assertEqual(check.Checker().run(text), text.replace(" a", "x a"))
        got = {}
        threads = [threading.Thread(target=lambda t=t: got.update({t: check.Checker().run(t)})) for t in texts[4:]]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(got, {t: t.replace(" a", "x a") for t in texts[4:]})
        self.assertEqual(len(self.started), 1)

    def test_too_late_and_the_next_one_is_right(self):
        saved, check.TIMEOUT_S = check.TIMEOUT_S, 0.5
        self.addCleanup(setattr, check, "TIMEOUT_S", saved)
        checker = check.Checker()
        checker.start()
        late = check._claude._stream
        with self.assertRaises(claude_cli.ClaudeError):
            checker.run("Tohle trvá dlouho.")
        self.assertTrue(self.gone(late))  # whatever it would still say, nobody hears
        check.TIMEOUT_S = saved
        self.assertEqual(checker.run("Další věta."), "Dalšíx věta.")
        self.assertEqual(len(self.started), 2)

    def test_a_failure_right_away_is_asked_again_once(self):
        checker = check.Checker()
        self.assertEqual(checker.run("První věta."), "Prvníx věta.")
        # it waited since the last dictation and its connection is gone: a new process answers
        self.assertEqual(checker.run("Druhá přes spadlé spojení."), "Druháx přes spadlé spojení.")
        self.assertEqual(len(self.started), 2)
        with self.assertRaises(claude_cli.ClaudeError):  # dies in the middle of the answer, and the new one too
            checker.run("Třetí umři.")
        self.assertEqual(len(self.started), 3)
        self.assertEqual(checker.run("Čtvrtá věta."), "Čtvrtáx věta.")

    def test_an_error_while_reading_the_answer(self):
        """What's left of that answer must not be taken for the next one's."""
        checker, saved = check.Checker(), check.first_list
        checker.run("První věta.")

        def broken(answer):
            raise RecursionError
        check.first_list = broken
        try:
            with self.assertRaises(RecursionError):
                checker.run("Druhá věta.")
        finally:
            check.first_list = saved
        self.assertEqual(checker.run("Třetí věta."), "Třetíx věta.")
        self.assertEqual(len(self.started), 2)

    def test_not_logged_in_is_said_at_once(self):
        with self.assertRaises(claude_cli.ClaudeError) as e:
            check.Checker().run("Jsem odhlášen teď.")
        self.assertEqual(str(e.exception), claude_cli.NOT_LOGGED_IN)
        self.assertEqual(len(self.started), 1)  # it had only just started: another would say the same

    def test_starting_never_waits_for_a_question(self):
        """start() is called on the UI thread as the key goes down, a question may be under way."""
        checker = check.Checker()
        checker.start()
        failed = []

        def ask():
            try:
                checker.run("Tohle trvá dlouho.")
            except claude_cli.ClaudeError as e:
                failed.append(str(e))
        thread = threading.Thread(target=ask)
        thread.start()
        time.sleep(0.3)
        t0 = time.monotonic()
        check.Checker().start()
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual(len(self.started), 1)
        check.close()  # Orbit quits meanwhile: the question ends at once and starts nothing new
        thread.join(3)
        self.assertEqual((len(failed), len(self.started)), (1, 1))

    def test_other_settings_are_another_claude(self):
        check.Checker("Pepa", "", "sešit").run("První věta.")
        first = check._claude._stream
        self.assertEqual(check.Checker("Pepa", "", "sešit, tabule").run("Druhá věta."), "Druháx věta.")
        self.assertTrue(self.gone(first))
        self.assertEqual(self.started, [check.system_prompt("Pepa", "", v) for v in ("sešit", "sešit, tabule")])

    def test_idle_it_ends(self):
        checker = check.Checker()
        checker.run("První věta.")
        stream = check._claude._stream
        check.close_idle()
        self.assertTrue(stream.running)  # just used
        check._claude.used_at -= check.IDLE_S + 1
        check.close_idle()
        self.assertTrue(self.gone(stream))
        self.assertEqual(checker.run("Druhá věta."), "Druháx věta.")

    def test_claude_code_missing(self):
        def command(*a):
            raise claude_cli.ClaudeError(claude_cli.NOT_CONNECTED)
        claude_cli._command = command
        with self.assertRaises(claude_cli.ClaudeError):
            check.Checker().start()
        claude_cli._command = lambda *a: [str(ROOT / "neexistuje.exe")]
        with self.assertRaises(claude_cli.ClaudeError):
            check.Checker().run("Nějaká věta.")


class Prepared(unittest.TestCase):
    """claude_cli.Prepared (edits by voice): the answer is there with the result, the process ends later."""

    def ask(self, code: str, timeout: float = 20):
        saved = claude_cli._command
        claude_cli._command = lambda *a, **k: [sys.executable, "-I", "-c", "import sys, time; q = sys.stdin.readline(); "
                                               + code]
        try:
            self.prepared = claude_cli.Prepared("s", {})
        finally:
            claude_cli._command = saved
        self.addCleanup(self.prepared.cancel)
        return self.prepared.answer("Otázka", timeout)

    def test_the_answer_comes_before_the_process_ends(self):
        lines = ('{"type":"system"}', 'ne JSON', '{"type":"assistant"}', '{"type":"result","structured_output":{"text":"x"}}')
        saved, claude_cli.END_S = claude_cli.END_S, 0.3
        self.addCleanup(setattr, claude_cli, "END_S", saved)
        self.assertEqual(self.ask(f"print({chr(10).join(lines)!r}, flush=True); time.sleep(60)"), {"text": "x"})
        self.assertTrue(self.prepared._stream.running)
        self.prepared._stream._proc.wait(10)  # (one that doesn't end by itself is ended)

    def test_no_answer(self):
        for code in ("print('{\"type\":\"system\"}')", "print('rozbité')",
                     "print('{\"type\":\"result\",\"is_error\":true,\"result\":\"x\"}')"):
            with self.assertRaises(claude_cli.ClaudeError):
                self.ask(code)
        with self.assertRaises(claude_cli.ClaudeError) as e:
            self.ask("sys.stderr.reconfigure(encoding='utf-8'); sys.stderr.write('chybí uzel'); sys.exit(4)")
        self.assertIn("kódem 4: chybí uzel", str(e.exception))
        with self.assertRaises(claude_cli.ClaudeError) as e:
            self.ask("time.sleep(60)", timeout=0.5)
        self.assertIn("neodpověděl", str(e.exception))


# A stand-in for the Canary process: the same protocol, the text says how long the piece was; a piece of exactly 1234
# samples ends it, one of 2222 hangs it for a while, one of 999 asks what it runs on
FAKE_WORKER = """
import sys; sys.path.insert(0, sys.argv[1])
import base64, json, os, time
from app.voice import _stdin_lines
print("loaded 0.1 Radeon RX 9070 XT", flush=True)
for line in _stdin_lines():
    r = json.loads(line)
    n = len(base64.b64decode(r["pcm"])) // 2
    if n == 1234:
        os._exit(3)
    if n == 2222:
        time.sleep(2)
    print(json.dumps({"id": r["id"], "text": sys.argv[4] if n == 999 else f"{n} vzorků"}), flush=True)
"""
# The real canary._worker on a stand-in for transcribe.cpp, whose native code prints into stdout as it likes; the noise
# of the warm-up makes it write on and on, a piece of 1234 samples loses it the graphics card, one of 1 is too short
FAKE_LIBRARY = """
import sys, types; sys.path.insert(0, sys.argv[1])
import ctypes, os
from ctypes import wintypes
lib = types.ModuleType("transcribe_cpp")
class Error(Exception): pass
class BackendError(Error): pass
class OutOfMemory(Error): pass
class OutputTruncated(Error): pass
class InvalidArgument(Error): pass
log = []
kernel32 = ctypes.WinDLL("kernel32")
kernel32.GetStdHandle.restype = wintypes.HANDLE
kernel32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_char_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
class Session:
    warm = 0
    def run(self, audio, language):
        os.write(1, b'{"id": 1, "text": "')  # half a line, as printf without its end
        kernel32.WriteFile(kernel32.GetStdHandle(0xFFFFFFF5), b"native", 6, ctypes.byref(wintypes.DWORD()), None)
        print("a print", end="", flush=True)  # (a line's end would close the half line and hide the damage)
        if Session.warm < 7 and sys.argv[4] == "vulkan":
            Session.warm += 1
            raise OutputTruncated("on and on")
        if len(audio) == 1234:
            raise BackendError("device lost")
        if len(audio) == 1:
            raise InvalidArgument("too short")
        return types.SimpleNamespace(text=f" Příliš žluťoučký kůň {len(audio)} ")
class Model:
    device = types.SimpleNamespace(description="Radeon RX 9070 XT ")
    def __init__(self, path, backend):
        log[0](1, "seventeen lines about nothing\\n")
        log[0](2, "canary: little memory left\\n")
        os.write(1, b"loading")
        if not path.endswith("canary-1b-v2-Q8_0.gguf"):
            raise InvalidArgument(path)
    def session(self, n_threads):
        return Session()
lib.__dict__.update(Model=Model, BackendError=BackendError, OutOfMemory=OutOfMemory, OutputTruncated=OutputTruncated,
                    set_log_callback=log.append)
sys.modules["transcribe_cpp"] = lib
from app.canary import _worker
_worker(*sys.argv[2:])
"""


class SecondOpinion(unittest.TestCase):
    def test_pieces_come_back_and_a_dead_process_is_no_answer(self):
        second = canary.SecondOpinion(worker_code=FAKE_WORKER)
        try:
            second.start()
            self.assertEqual(second.transcribe(np.zeros(16000, np.int16), timeout=20), "16000 vzorků")
            self.assertEqual(second.transcribe(np.zeros(800, np.int16), timeout=20), "800 vzorků")
            self.assertIsNone(second.transcribe(np.zeros(41 * RATE, np.int16)))  # too long for it: not sent
            self.assertIsNone(second.transcribe(np.zeros(1234, np.int16), timeout=20))  # it died on this one
            self.assertEqual(second.transcribe(np.zeros(500, np.int16), timeout=20), "500 vzorků")  # a new one
        finally:
            second.close()

    def test_after_two_deaths_on_the_card_it_runs_on_the_processor(self):
        second = canary.SecondOpinion(worker_code=FAKE_WORKER, backend="vulkan")
        self.addCleanup(second.close)

        def runs_on() -> str | None:
            return second.transcribe(np.zeros(999, np.int16), timeout=20)

        self.assertEqual((runs_on(), second.grace_s), ("vulkan", 0.7))
        self.assertIsNone(second.transcribe(np.zeros(1234, np.int16), timeout=20))
        self.assertEqual(runs_on(), "vulkan")
        self.assertIsNone(second.transcribe(np.zeros(1234, np.int16), timeout=20))
        self.assertEqual((runs_on(), second.grace_s), ("cpu", 3.0))
        for _ in range(2):
            self.assertIsNone(second.transcribe(np.zeros(1234, np.int16), timeout=20))
        self.assertIsNone(runs_on())  # four in a row: no more tries
        self.assertIsNone(second._proc)

    def test_a_process_that_worked_for_long_starts_the_count_again(self):
        second = canary.SecondOpinion(worker_code=FAKE_WORKER, backend="vulkan")
        self.addCleanup(second.close)
        with mock.patch.object(canary, "HEALTHY_S", 0):  # driver updates weeks apart
            for _ in range(5):
                self.assertIsNone(second.transcribe(np.zeros(1234, np.int16), timeout=20))
        self.assertEqual(second.transcribe(np.zeros(999, np.int16), timeout=20), "vulkan")

    def test_a_hung_card_costs_only_the_wait(self):
        for backend, killed in (("vulkan", True), ("cpu", False)):  # the processor is only slow: left to finish
            second = canary.SecondOpinion(worker_code=FAKE_WORKER, backend=backend)
            self.addCleanup(second.close)
            self.assertEqual(second.transcribe(np.zeros(500, np.int16), timeout=20), "500 vzorků")
            proc, t0 = second._proc, time.monotonic()
            self.assertIsNone(second.transcribe(np.zeros(2222, np.int16), timeout=0.3))
            self.assertLess(time.monotonic() - t0, 1)
            self.assertEqual(second.transcribe(np.zeros(500, np.int16), timeout=20), "500 vzorků")
            self.assertEqual(second._proc is not proc, killed)

    def test_closing_never_waits_for_a_process_that_reads_nothing(self):
        second = canary.SecondOpinion(worker_code="import time; time.sleep(30)", backend="vulkan")
        answers = []
        piece = threading.Thread(target=lambda: answers.append(second.transcribe(np.zeros(39 * RATE, np.int16))))
        piece.start()  # 1.7 MB, far more than the pipe holds
        time.sleep(0.5)
        proc, t0 = second._proc, time.monotonic()
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        second.close()  # on the UI thread
        piece.join(5)
        self.assertLess(time.monotonic() - t0, 1)
        self.assertEqual(answers, [None])
        self.assertIsNone(second.transcribe(np.zeros(500, np.int16), timeout=20))  # closed for good
        self.assertIsNone(second._proc)

    def test_what_the_native_library_prints_stays_out_of_the_answers(self):
        second = canary.SecondOpinion(worker_code=FAKE_LIBRARY, backend="vulkan")
        self.addCleanup(second.close)
        with self.assertLogs("app.canary", "INFO") as logs:
            for n in (500, 1):  # (too short: no answer for this one, the process goes on)
                self.assertEqual(second.transcribe(np.zeros(n, np.int16), timeout=20),
                                 None if n == 1 else "Příliš žluťoučký kůň 500")
            proc = second._proc
            self.assertEqual(second.transcribe(np.zeros(0, np.int16), timeout=20), "")
            self.assertIs(second._proc, proc)
            self.assertIsNone(second.transcribe(np.zeros(1234, np.int16), timeout=20))  # the card was reset
            self.assertEqual(second.transcribe(np.zeros(501, np.int16), timeout=20), "Příliš žluťoučký kůň 501")
            self.assertIsNot(second._proc, proc)  # only a new process gets the card back
        text = "\n".join(logs.output)
        self.assertIn("Radeon RX 9070 XT)", text)
        self.assertIn("canary: little memory left", text)
        self.assertNotIn("about nothing", text)
        self.assertIn("BackendError: device lost", text)
        self.assertEqual(second._deaths, 1)

    def test_a_model_that_cannot_load(self):
        second = canary.SecondOpinion(worker_code=FAKE_LIBRARY, backend="cpu")
        with mock.patch.object(canary, "MODEL_FILE", "jiný.gguf"), self.assertLogs("app.canary", "WARNING") as logs:
            for _ in range(canary.MAX_DEATHS):
                second.transcribe(np.zeros(500, np.int16), timeout=20)
            for _ in range(100):  # (each death starts the next process by itself)
                if second._proc is None and second._deaths >= canary.MAX_DEATHS:
                    break
                time.sleep(0.1)
        self.assertIn("model nejde načíst: InvalidArgument", "\n".join(logs.output))
        self.assertIn("znovu už ho nespouštím", logs.output[-1])

    def test_which_card_is_enough(self):
        card = lambda gib: (downloads.Gpu("karta", int(gib * 2 ** 30)),)  # noqa: E731
        for gpus, vulkan, backend in ((card(15.9), True, "vulkan"), (card(7.96), True, "vulkan"),
                                      (card(5.9), True, "cpu"), (card(15.9), False, "cpu"), ((), True, "cpu")):
            with mock.patch.object(downloads, "gpus", return_value=gpus), \
                    mock.patch.object(downloads, "vulkan", return_value=vulkan):
                self.assertEqual(canary.SecondOpinion().backend, backend)

    def test_the_download(self):
        item = downloads.ITEMS[canary.KEY]
        self.assertEqual(item.folder, canary.MODEL_DIR)
        self.assertNotEqual(item.folder.name, "canary-1b-v2")  # the ONNX files of 1.3.0 stay as they are
        self.assertEqual([f.name for f in item.files], [canary.MODEL_FILE])
        self.assertTrue(all("/resolve/" in f.url and len(f.sha256) == 64 for f in item.files))
        self.assertRegex(item.files[0].url, r"/resolve/[0-9a-f]{40}/")  # a pinned revision, not "main"
        self.assertEqual(downloads.size_text(item.size), "1,1 GB")


if __name__ == "__main__":
    unittest.main()
