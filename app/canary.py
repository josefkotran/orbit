"""The second recognizer for the transcript check (check.py): NVIDIA Canary-1B-v2 on the graphics card next to
Whisper, fully on this PC. Its own transcript of each piece goes to Claude next to Whisper's: where the two differ
Claude takes the one that is real Czech. Measured 24 Oct (WER): FLEURS Whisper 9.3 %, Canary 8.5 %, the check with
Canary's transcript 4.7 % (without it 6.9 %); VoxPopuli (spontaneous speech, 44 speakers) 12.7 %, 9.1 %, 9.4 %. On its
own it's no replacement for Whisper: it has no vocabulary prompt and on Pepa's dictations wrote "SPD" for Speedy and
"nebezpečné" for "zabezpečné", but next to Whisper it gave the check "od Kimiho" (Whisper: "od kým jeho") and "část"
(Whisper: "čas"), and nothing wrong was taken from it.

Model: <data>/models/canary-1b-v2-gguf/ (handy-computer/canary-1b-v2-gguf at a pinned revision, 8-bit, 1.1 GB;
downloads.py), licence CC BY 4.0. Runs with transcribe.cpp (MIT, on ggml like whisper.cpp) through Vulkan; without a
card for it the same file runs on the processor. Until 27 Dec it was the full precision ONNX export on the processor
(onnx-asr, 4 GB): on a busy PC the text waited for it (up to 5 s after Whisper's) and its 8 threads made Whisper
1.24x slower. On the card (RX 9070 XT) a piece takes about 0.1 s, or 0.7 s next to a working Whisper: it's done first
and doesn't slow it down. It writes as well as before (FLEURS 9.0 % both).

It runs in a process of its own (SecondOpinion -> _worker), like Piper (voice.py): when the graphics driver crashes
or hangs, only that process goes, and nothing in it can hold Orbit's GIL (the UI, the system's keyboard and mouse
hooks).
"""
import base64
import contextlib
import importlib.util
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time

import numpy as np

from .config import MODELS_DIR
from .paths import ROOT

log = logging.getLogger(__name__)

KEY = "canary-1b-v2-gguf"  # downloads.ITEMS
MODEL_DIR = MODELS_DIR / KEY
MODEL_FILE = "canary-1b-v2-Q8_0.gguf"
MIN_VRAM = int(7.5 * 2 ** 30)  # an "8 GB" card (Whisper large-v3 takes 3.7 GB, this 1.3 GB); less: the processor
# How long a text for the window waits for this one's transcript once Whisper's is there (main._precheck). On the card
# it's there first; on the processor it isn't on a busy PC, and a hung one is worth no more than this either
GRACE_S = {"vulkan": 0.7, "cpu": 3.0}
# The driver compiles shaders for every new size of input (up to 2 s each the first time): done at the start on noise
# of these lengths, not on the first dictations
WARM_UP_S = (0.5, 1, 2, 4, 8, 15, 30)
MAX_PIECE_S = 40  # longer pieces aren't given to it (it was trained on shorter ones; Whisper's text is checked alone)
WAIT_S = 30  # one piece's transcript, at most (the first one also waits for the model to load)
LOAD_WAIT_S = 60  # not loaded on the card after this long: it hangs (a slow disk needs its time, 1.1 GB)
GPU_DEATHS = 2  # the process ended on its own this often on the card: the next one runs on the processor
MAX_DEATHS = 4  # ... this often altogether: no more tries in this run
HEALTHY_S = 600  # a process that worked this long was fine: its end (a driver update) starts the count again
BELOW_NORMAL_PRIORITY_CLASS = 0x4000
_STARTUP_RE = re.compile(r"ggml_vulkan: (Found|\d+ = )|load_backend: loaded")  # ggml, before it can be told not to
_WORKER_CODE = "import sys; sys.path.insert(0, sys.argv[1]); from app.canary import _worker; _worker(*sys.argv[2:])"


def available() -> bool:
    """transcribe.cpp's Python package is part of this Orbit (the installer always has it)."""
    return importlib.util.find_spec("transcribe_cpp") is not None


def downloaded() -> bool:
    from .downloads import ITEMS
    return ITEMS[KEY].present()


def usable() -> bool:
    return available() and downloaded()


def pick_backend() -> str:
    """"vulkan" when there's a card with room for it next to Whisper, otherwise "cpu"."""
    from . import downloads
    cards = downloads.gpus()
    return "vulkan" if cards and cards[0].vram >= MIN_VRAM and downloads.vulkan() else "cpu"


class SecondOpinion:
    """transcribe() from any thread (one at a time is fine: the process does one piece after another). Nothing here
    but transcribe() ever waits for the process, however badly it hangs."""

    def __init__(self, worker_code: str = _WORKER_CODE, model_dir=MODEL_DIR, backend: str = ""):
        self._code, self._dir = worker_code, model_dir
        self.backend = backend or pick_backend()  # "vulkan" | "cpu"
        self._lock = threading.Lock()  # the process, its queue, the waiting answers
        self._proc: subprocess.Popen | None = None
        self._lines: queue.SimpleQueue = queue.SimpleQueue()  # for its stdin (_write), None = close it
        self._waiting: dict[int, list] = {}  # request id -> [threading.Event, answer]
        self._next = 0
        self._deaths = 0
        self._started, self._ready = 0.0, False  # this process: since when, its model loaded
        self.loaded_s: float | None = None  # how long the model took to load (once it has)

    @property
    def grace_s(self) -> float:
        """How long a text for the window waits for this one's transcript once Whisper's is there."""
        return GRACE_S[self.backend]

    def start(self) -> None:
        """Loads the model right away, so the first dictation doesn't wait for it."""
        with self._lock:
            if self._proc is None and self._deaths < MAX_DEATHS:
                self._spawn()

    def _spawn(self) -> None:
        """Under _lock. The same pythonw that runs Orbit, without the user's environment variables (-I)."""
        from .whisper_server import _quiet_child, _tie_to_this_process
        on_card = self.backend == "vulkan"
        threads = 4 if on_card else max(1, min(8, (os.cpu_count() or 2) // 2))  # on the processor its physical cores
        env = dict(os.environ)
        env.setdefault("OPENBLAS_NUM_THREADS", "1")  # numpy: no idle thread per processor (see Orbit.pyw)
        env["VK_LOADER_LAYERS_DISABLE"] = "~implicit~"  # overlays (Steam, OBS…) stay out of this process
        # on the card it needs a moment of the processor per word and mustn't wait for it on a busy PC; on the
        # processor a burst of decoding on all cores mustn't stutter anything else
        priority = 0 if on_card else BELOW_NORMAL_PRIORITY_CLASS
        try:
            with _quiet_child():  # a crash in the driver's code ends it, no Windows dialog keeps it hanging
                proc = subprocess.Popen([sys.executable, "-I", "-c", self._code, str(ROOT),
                                         str(self._dir / MODEL_FILE), str(threads), self.backend],
                                        cwd=str(ROOT), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW | priority)
        except OSError:
            log.exception("Druhý rozpoznávač: proces nejde spustit")
            self._deaths = MAX_DEATHS
            return
        _tie_to_this_process(proc)  # it ends with Orbit, even when Orbit crashes (and on stdin's end anyway)
        self._proc, self._lines = proc, queue.SimpleQueue()
        self._started, self._ready = time.monotonic(), False
        for target, args in ((self._read, (proc,)), (self._write, (proc, self._lines)), (self._log_errors, (proc,))):
            threading.Thread(target=target, args=args, daemon=True).start()

    def transcribe(self, audio: np.ndarray, timeout: float = WAIT_S) -> str | None:
        """Blocking: Canary's text of 16 kHz int16 audio; None when it's not running, failed or took too long."""
        if len(audio) > MAX_PIECE_S * 16000:
            return None
        pcm = base64.b64encode(np.ascontiguousarray(audio, dtype=np.int16).tobytes()).decode("ascii")
        with self._lock:
            if self._proc is None and self._deaths < MAX_DEATHS:
                self._spawn()
            if self._proc is None:
                return None
            self._next += 1
            number, slot, proc = self._next, [threading.Event(), None], self._proc
            self._waiting[number] = slot
            self._lines.put(json.dumps({"id": number, "pcm": pcm}).encode("ascii") + b"\n")
        got = slot[0].wait(timeout)  # (also set when the process ends)
        with self._lock:
            self._waiting.pop(number, None)
        if not got:
            log.warning("Druhý rozpoznávač neodpověděl do %d s", timeout)
            # ggml waits for the card without any limit: a new process instead of one that never answers again (on
            # the processor it's just slow)
            if self.backend == "vulkan" and (self._ready or time.monotonic() - self._started > LOAD_WAIT_S):
                proc.kill()
                self._ended(proc, "neodpovídá")
        return slot[1] if got else None

    def close(self) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
            waiting, self._waiting = self._waiting, {}
            self._deaths = MAX_DEATHS  # nothing starts it again (a piece still queued in Orbit)
            self._lines.put(None)  # its stdin closes, it ends on that
        for slot in waiting.values():
            slot[0].set()
        if proc is not None:
            kill = threading.Timer(10, lambda: proc.poll() is None and proc.kill())
            kill.daemon = True  # never keeps Orbit alive after Ukončit
            kill.start()

    @staticmethod
    def _write(proc: subprocess.Popen, lines: queue.SimpleQueue) -> None:
        """Its stdin. A process that hangs (or still loads) doesn't read it and a longer piece doesn't fit into the
        pipe, so the write waits here, in its own thread, not under _lock (close() runs on the UI thread)."""
        with contextlib.suppress(OSError, ValueError):  # it has ended (_read notices)
            while (line := lines.get()) is not None:
                proc.stdin.write(line)
                proc.stdin.flush()
        with contextlib.suppress(OSError):
            proc.stdin.close()

    @staticmethod
    def _log_errors(proc: subprocess.Popen) -> None:
        """What it wrote besides the protocol: a traceback, the native library's warnings and last words."""
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").strip()
            if line:
                level = logging.DEBUG if _STARTUP_RE.match(line) else logging.INFO
                log.log(level, "Druhý rozpoznávač: %s", line[:300])
        proc.stderr.close()

    def _read(self, proc: subprocess.Popen) -> None:
        """The process's lines, until it ends."""
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("{"):
                try:
                    answer = json.loads(line)
                except ValueError:
                    continue
                with self._lock:
                    slot = self._waiting.get(answer.get("id"))
                if slot is None:
                    continue
                if "error" in answer:
                    log.warning("Druhý rozpoznávač: %s", answer["error"])
                else:
                    slot[1] = str(answer.get("text", ""))
                slot[0].set()
            elif line.startswith("loaded "):
                _, seconds, *device = line.split()
                self.loaded_s, self._ready = float(seconds), True
                log.info("Druhý rozpoznávač Canary načten (%s s, %s)", seconds, " ".join(device) or self.backend)
            elif line.startswith("error "):
                log.warning("Druhý rozpoznávač: %s", line[6:300])
        code = proc.wait()
        proc.stdout.close()
        from .whisper_server import exit_text
        self._ended(proc, exit_text(code))

    def _ended(self, proc: subprocess.Popen, why: str) -> None:
        """Whoever waits for this process gets no answer; another one starts, or none after too many deaths."""
        with self._lock:
            if proc is not self._proc:  # closed by Orbit, or killed (and counted) already
                return
            self._proc = None
            self._lines.put(None)
            self._deaths = 1 if time.monotonic() - self._started > HEALTHY_S else self._deaths + 1
            deaths, moved = self._deaths, self._deaths >= GPU_DEATHS and self.backend != "cpu"
            if moved:
                self.backend = "cpu"
            waiting, self._waiting = self._waiting, {}
        for slot in waiting.values():
            slot[0].set()
        then = ", znovu už ho nespouštím" if deaths >= MAX_DEATHS else ", dál poběží na procesoru" if moved else ""
        log.warning("Druhý rozpoznávač: proces skončil (%s)%s", why, then)
        self.start()  # right away (2-4 s), so the next dictation needn't go without it


# --- the Canary process -------------------------------------------------------------------------

def _orbits_pipe():
    """stdout for the protocol alone. What anything else writes there from now on (printf in a native library) goes
    to stderr, which Orbit only logs: a stray line, or half of one, can't break an answer."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    pipe = open(os.dup(1), "w", encoding="utf-8", newline="\n")
    sys.stderr.reconfigure(encoding="utf-8")
    os.dup2(2, 1)
    set_handle = ctypes.WinDLL("kernel32").SetStdHandle  # for a DLL with a C runtime of its own
    set_handle.argtypes = [wintypes.DWORD, wintypes.HANDLE]
    set_handle(0xFFFFFFF5, msvcrt.get_osfhandle(1))  # STD_OUTPUT_HANDLE
    return pipe


def _worker(model: str, threads: str = "4", backend: str = "cpu") -> None:
    """The Canary process (SecondOpinion). In (stdin): {"id", "pcm": base64 of 16 kHz int16} per line, end of input =
    Orbit is gone. Out (stdout): "loaded <seconds> <device>", then {"id", "text"} or {"id", "error"} per piece."""
    from .voice import _stdin_lines  # never a blocking read of stdin (see there)

    pipe = _orbits_pipe()

    def send(line: str) -> None:
        pipe.write(line + "\n")
        pipe.flush()

    def native_log(level: int, text: str) -> None:
        if level in (2, 3):  # warnings and errors (the rest is a dozen lines per piece)
            print(text.rstrip(), file=sys.stderr, flush=True)

    try:
        t0 = time.perf_counter()
        import transcribe_cpp
        transcribe_cpp.set_log_callback(native_log)
        loaded = transcribe_cpp.Model(model, backend=backend)
        session = loaded.session(n_threads=int(threads))
        noise = np.random.default_rng(0)
        for seconds in WARM_UP_S if backend != "cpu" else ():
            with contextlib.suppress(transcribe_cpp.OutputTruncated):  # noise can make it write on and on
                session.run((noise.standard_normal(int(seconds * 16000)) * 0.02).astype(np.float32), language="cs")
        send(f"loaded {time.perf_counter() - t0:.1f} {loaded.device.description.strip()}")
    except Exception as e:
        send("error " + " ".join(f"model nejde načíst: {type(e).__name__}: {e}".split()))
        os._exit(1)
    for line in _stdin_lines():  # (JSON with only ASCII both ways)
        request = None
        try:
            request = json.loads(line)
            audio = np.frombuffer(base64.b64decode(request["pcm"]), dtype=np.int16).astype(np.float32) / 32768
            text = session.run(audio, language="cs").text.strip() if len(audio) else ""
            send(json.dumps({"id": request.get("id"), "text": text}))
        except (transcribe_cpp.BackendError, transcribe_cpp.OutOfMemory) as e:
            print(f"\n{type(e).__name__}: {e}", file=sys.stderr, flush=True)  # (its own line, whatever came before)
            os._exit(2)  # the card is lost to this process (a driver reset or update): only a new one gets it back
        except Exception as e:
            send(json.dumps({"id": request.get("id") if isinstance(request, dict) else None,
                             "error": f"{type(e).__name__}: {e}"}))
    os._exit(0)
