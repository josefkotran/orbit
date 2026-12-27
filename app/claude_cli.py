"""Headless Claude through the local Claude Code CLI, on the user's own subscription (vocabulary learning, artifact
summaries, editing text by voice, the transcript check; the voice agent uses claude_exe() and environment() too).

It runs in safe mode, without tools and without saving the session, so it can't touch anything and doesn't clutter
the user's Claude Code history. Finding Claude Code and its environment: claude_setup.py.

ask() runs it for one question; Prepared starts it before the question is known; Warm keeps it for many questions.
"""
import json
import logging
import queue
import subprocess
import threading
import time

from .claude_setup import environment, find_exe
from .config import ROOT

log = logging.getLogger(__name__)

__all__ = ["ClaudeError", "NOT_CONNECTED", "Prepared", "Warm", "ask", "claude_exe", "environment"]

NOT_CONNECTED = "Claude Code tu není nainstalovaný. Připojíš ho v nastavení Orbitu (Claude › Nainstalovat)."
NOT_LOGGED_IN = "Claude Code není přihlášený. Přihlásíš se v nastavení Orbitu (Claude › Přihlásit se)."

RETRY_S = 1.5  # Warm: a question that failed this soon is asked once more, of a new process
EMPTY_S = 3  # Warm: the rest of an answer and /clear may take this long (0.05 s), else a new process
END_S = 10  # a process told to end (Prepared, once it answered) is killed after this


class ClaudeError(Exception):
    pass


class _Late(ClaudeError):
    """Nothing came in time."""


class _Refused(ClaudeError):
    """Claude Code answered with an error (not logged in, out of the limit, the API failed)."""


def claude_exe() -> str:
    """The real claude.exe (see claude_setup.find_exe), looked up on every call."""
    exe = find_exe()
    if not exe:
        raise ClaudeError(NOT_CONNECTED)
    return exe


def _command(system_prompt: str, schema: dict | None, model: str, effort: str, stream: bool = False) -> list[str]:
    """schema None (Warm): a plain text answer, sent as it's written."""
    output = ["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"] if stream else \
        ["--output-format", "json"]
    output += ["--include-partial-messages"] if schema is None else ["--json-schema", json.dumps(schema)]
    return [claude_exe(), "-p", "--safe-mode", "--model", model, *(["--effort", effort] if effort else []),
            "--tools", "", "--no-session-persistence", *output, "--system-prompt", system_prompt]


def _result(stdout: str, stderr: str, code: int | None) -> dict:
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError:
        result = None
    if not isinstance(result, dict):
        raise ClaudeError(f"Claude Code skončil s kódem {code}: {(stderr or stdout)[:300]}")
    return _structured(result)


def _structured(result: dict) -> dict:
    """What a run's result says, shaped by its JSON schema."""
    if result.get("is_error") or not isinstance(result.get("structured_output"), dict):
        raise _refused(result)
    return result["structured_output"]


def _refused(result: dict) -> ClaudeError:
    if "not logged in" in str(result.get("result", "")).lower():  # "Not logged in · Please run /login"
        return _Refused(NOT_LOGGED_IN)
    return _Refused(f"Claude Code vrátil chybu: {str(result.get('result'))[:300]}")


def ask(prompt: str, system_prompt: str, schema: dict, model: str = "sonnet", effort: str = "") -> dict:
    """Blocking (tens of seconds): Claude's answer to `prompt`, shaped by the JSON `schema`."""
    try:
        proc = subprocess.run(_command(system_prompt, schema, model, effort), input=prompt, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=300, cwd=ROOT, env=environment(),
                              creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise ClaudeError("Claude neodpověděl do 5 minut.")
    except OSError as e:  # Claude Code removed or updating itself right now
        raise ClaudeError(f"Claude Code nejde spustit: {e}")
    return _result(proc.stdout, proc.stderr, proc.returncode)


class _Stream:
    """A running `claude -p` that speaks stream-json both ways: messages go in (send), its events are read in a thread
    as they come (next). It ends with Orbit (the job object), even when Orbit crashes."""

    def __init__(self, command: list[str]):
        try:
            self._proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, cwd=ROOT, env=environment(),
                                          creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as e:  # Claude Code removed or updating itself right now
            raise ClaudeError(f"Claude Code nejde spustit: {e}")
        from .whisper_server import _tie_to_this_process  # (here: agent_tools.py needs this module without numpy)
        _tie_to_this_process(self._proc)
        self._events: queue.SimpleQueue = queue.SimpleQueue()
        self._said = b""  # what it wrote that wasn't an event (an error text)
        self.session = ""  # Warm: the conversation it's in; /clear begins another one
        self.answers = 0  # Warm: questions it has answered
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_errors, daemon=True).start()

    def _read(self) -> None:
        with self._proc.stdout as out:
            for line in out:
                try:
                    event = json.loads(line)
                except ValueError:
                    event = None
                if isinstance(event, dict):
                    self._events.put(event)
                else:
                    self._said = (self._said + line)[-600:]
        self._proc.wait()
        self._events.put(None)  # it ended

    def _read_errors(self) -> None:
        with self._proc.stderr as err:
            for line in err:
                self._said = (self._said + line)[-600:]

    @property
    def running(self) -> bool:
        return self._proc.poll() is None

    def send(self, text: str) -> None:
        message = {"type": "user", "message": {"role": "user", "content": text}}
        try:
            self._proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
            self._proc.stdin.flush()
        except (OSError, ValueError) as e:  # it has ended (or cancel() ended it)
            raise ClaudeError(f"Claude Code skončil dřív, než odpověděl: {e}")

    def next(self, until: float) -> dict:
        """Blocking: its next event, _Late when none comes until then (time.monotonic())."""
        try:
            event = self._events.get(timeout=max(0.01, until - time.monotonic()))
        except queue.Empty:
            raise _Late("Claude neodpověděl včas.")
        if event is None:
            self._events.put(None)  # for whoever asks next
            said = self._said.decode("utf-8", "replace").strip()
            raise ClaudeError(f"Claude Code skončil s kódem {self._proc.returncode}: {said[:300]}")
        return event

    def let_end(self) -> None:
        """It isn't needed any more and may end on its own (0.5–1.1 s); nobody waits for that."""
        try:
            self._proc.stdin.close()  # it ends on that
        except OSError:
            pass
        timer = threading.Timer(END_S, self.end)
        timer.daemon = True  # never keeps Orbit alive after Ukončit
        timer.start()

    def end(self) -> None:
        """Ends it now; its reading threads let go of the pipes."""
        try:
            if self.running:
                self._proc.kill()
            self._proc.stdin.close()
        except OSError:
            pass


class Prepared:
    """`claude -p` started before its prompt is known (the user is still talking): its own start-up overlaps that,
    answer() then only writes the prompt. One answer per process; cancel() ends one that isn't needed.

    The prompt goes in as a stream-json message: with plain text on stdin Claude Code 2.1.310 gives up when nothing
    has come within 3 s ("no stdin data received in 3s", then "Input must be provided"), and an edit by voice is
    said and transcribed for longer than that (24 Oct: every edit through Claude would have failed). A stream waits.

    The answer is there with the result event; the process takes another 0.5–1.1 s to end, in the background."""

    def __init__(self, system_prompt: str, schema: dict, model: str = "sonnet", effort: str = ""):
        self._stream = _Stream(_command(system_prompt, schema, model, effort, stream=True))

    def answer(self, prompt: str, timeout: float = 120) -> dict:
        """Blocking: Claude's answer to `prompt`."""
        until = time.monotonic() + timeout
        try:
            self._stream.send(prompt)
            while (event := self._stream.next(until)).get("type") != "result":
                pass
        except _Late:
            self.cancel()
            raise ClaudeError(f"Claude neodpověděl do {int(timeout)} s.")
        except ClaudeError:
            self.cancel()
            raise
        self._stream.let_end()
        return _structured(event)

    def cancel(self) -> None:
        self._stream.end()


class Warm:
    """One `claude -p` kept for question after question, each in an empty conversation (/clear after every answer), so
    no question waits for a process to start (1.5 s) or to end (0.5–1.1 s). The answer is taken while it's being
    written, as soon as there's enough of it.

    An answer never ends up with another question: they go one at a time (_turn), a process that failed or was late
    is ended with whatever it would still say, and every /clear begins a conversation with a new session_id, so an
    event of an earlier one is told apart and skipped."""

    def __init__(self, system_prompt: str, model: str, effort: str):
        self.system_prompt = system_prompt
        self._args = system_prompt, None, model, effort, True
        # held from a question until the conversation is empty again, so another thread lets go of it (_empty)
        self._turn = threading.Lock()
        self._guard = threading.Lock()  # _stream, _closed; held for moments only: start() is called on the UI thread
        self._stream: _Stream | None = None
        self._closed = False
        self.used_at = time.monotonic()

    def start(self) -> _Stream:
        """The process, started when none runs. Doesn't wait for a question being answered."""
        with self._guard:
            if self._closed:
                raise ClaudeError("Claude Code už je ukončený.")
            self.used_at = time.monotonic()
            if self._stream is None or not self._stream.running:
                self._stream = _Stream(_command(*self._args))
            return self._stream

    def ask(self, question: str, enough, timeout: float):
        """Blocking: enough(the answer so far) as soon as it isn't None, else enough(the whole answer). A failure within
        RETRY_S (the process waited for hours and its connection is dead, it ended meanwhile, a login from before) gets
        one more try with a new process."""
        until = time.monotonic() + timeout
        if not self._turn.acquire(timeout=timeout):
            raise ClaudeError("Claude ještě nedopověděl na předchozí otázku.")
        try:
            asked, stream = time.monotonic(), self.start()
            waited = stream.answers > 0
            try:
                answer, whole = self._answer(stream, question, enough, until)
            except ClaudeError as e:
                # (an error from a process that has only just started would come again: not logged in, no limit left)
                if time.monotonic() - asked > RETRY_S or isinstance(e, _Late) or \
                        (isinstance(e, _Refused) and not waited):
                    raise
                log.info("Claude selhal hned (%s), ptám se znovu nového", str(e)[:120])
                stream = self.start()
                answer, whole = self._answer(stream, question, enough, until)
            threading.Thread(target=self._empty, args=(stream, whole), daemon=True).start()
        except BaseException:
            self._turn.release()
            raise
        return answer

    def _answer(self, stream: _Stream, question: str, enough, until: float) -> tuple:
        """(what enough() gave, whether the answer is over)."""
        try:
            stream.send(question)
            answer = ""
            while True:
                event = stream.next(until)
                session = event.get("session_id") or stream.session
                if stream.session and session != stream.session:
                    continue  # of an earlier question
                stream.session = session
                if event.get("type") == "stream_event":
                    part = event.get("event") or {}
                    if part.get("type") == "message_start":  # (again when Claude Code repeats a request that broke off)
                        answer = ""
                    delta = part.get("delta") or {}
                    if delta.get("type") != "text_delta":
                        continue
                    answer += str(delta.get("text") or "")
                    if (found := enough(answer)) is not None:
                        return found, False
                elif event.get("type") == "result":
                    if event.get("is_error"):
                        raise _refused(event)
                    return enough(str(event.get("result") or answer)), True
        except BaseException:  # whatever it was: the rest of this answer mustn't be there for the next question
            self._drop(stream)
            raise

    def _empty(self, stream: _Stream, whole: bool) -> None:
        """In a thread of its own: the rest of the answer, then an empty conversation for the next question. If
        anything goes wrong with that, the next question gets a new process."""
        try:
            until = time.monotonic() + EMPTY_S
            while not whole:
                whole = stream.next(until).get("type") == "result"
            stream.send("/clear")
            while (event := stream.next(until)).get("type") != "result":
                pass
            session = event.get("session_id") or ""
            if not session or session == stream.session:
                raise ClaudeError("konverzace nejde vyprázdnit")
            stream.session, stream.answers = session, stream.answers + 1
        except Exception as e:
            if not self._closed:
                log.info("Claude pro další otázku začne znovu: %s", str(e)[:120])
            self._drop(stream)
        finally:
            self._turn.release()

    def _drop(self, stream: _Stream) -> None:
        with self._guard:
            if self._stream is stream:
                self._stream = None
        stream.end()

    def close(self) -> None:
        """Ends it for good; a question being answered fails."""
        with self._guard:
            self._closed, stream, self._stream = True, self._stream, None
        if stream:
            stream.end()

    def retire(self) -> None:
        """Ends it for good once it has answered what it was asked (another prompt takes over)."""
        def run():
            waited = self._turn.acquire(timeout=60)
            self.close()
            if waited:
                self._turn.release()
        threading.Thread(target=run, daemon=True).start()
