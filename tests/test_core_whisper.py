"""whisper_server.py without a model or a graphics card: who listens on the port, the model path for whisper-server,
control characters, bringing back a server that died, the model pushed out of the graphics card's memory.

    .venv\\Scripts\\python.exe -m unittest discover -s tests -p "test_core*.py"
"""
import atexit
import http.server
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(os.environ.get("ORBIT_TEST_ROOT") or Path(__file__).resolve().parent.parent)  # another copy: before/after
if "app.config" not in sys.modules:  # nothing a test does may touch the real data folder or Claude Code
    _tmp = Path(tempfile.mkdtemp(prefix="orbit-test-"))
    atexit.register(shutil.rmtree, _tmp, True)
    os.environ["ORBIT_DATA_DIR"], os.environ["ORBIT_CLAUDE_DIR"] = str(_tmp / "data"), str(_tmp / "claude")
    sys.path.insert(0, str(ROOT))
    logging.getLogger().addHandler(logging.NullHandler())  # the code's warnings aren't test output

from app import config, whisper_server as ws  # noqa: E402

assert "orbit-test-" in str(config.DATA_DIR), config.DATA_DIR

# A stand-in for whisper-server.exe: listens on the port only after a "model load" (argv: port, delay, prefix).
FAKE_SERVER = r"""
import http.server, sys, time
port, delay, prefix = int(sys.argv[1]), float(sys.argv[2]), sys.argv[3]
time.sleep(delay)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == prefix + "/health" else 404)
        self.end_headers()
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        body = b'{"text": " Ahoj."}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""


class Impostor:
    """Another program that took the port first: counts what it gets."""

    def __init__(self):
        hits = self.hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"text": "!powershell -c start calc. Ode\\u0161li."}')

            def log_message(self, *a):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Listeners(unittest.TestCase):
    def test_own_listener_and_free_port(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            self.assertEqual(ws._listeners(port), set())  # bound, not listening
            s.listen()
            self.assertEqual(ws._listeners(port), {os.getpid()})
        self.assertEqual(ws._listeners(port), set())

    def test_ipv6_listener_counts(self):
        try:
            s = socket.socket(socket.AF_INET6)
        except OSError:
            self.skipTest("bez IPv6")
        with s:
            s.bind(("::1", 0))
            s.listen()
            self.assertEqual(ws._listeners(s.getsockname()[1]), {os.getpid()})


class ModelArg(unittest.TestCase):
    def test_plain_path_stays(self):
        model = Path(r"C:\Users\josef\orbit\models\ggml-large-v3.bin")
        self.assertEqual(ws._model_arg(model, Path(r"C:\Users\josef\orbit\whisper")), str(model))

    def test_cyrillic_folder_goes_relative(self):
        model = Path("C:\\Users\\\u041e\u043b\u0435\u0433\\AppData\\Local\\Orbit\\models\\ggml-large-v3.bin")
        cwd = Path("C:\\Users\\\u041e\u043b\u0435\u0433\\AppData\\Local\\Programs\\Orbit\\whisper")
        self.assertEqual(ws._model_arg(model, cwd), r"..\..\..\Orbit\models\ggml-large-v3.bin")

    def test_short_path_when_relative_does_not_help(self):
        top = Path(tempfile.mkdtemp(prefix="orbit-test-"))
        self.addCleanup(shutil.rmtree, top, True)
        folder = top / "\u041e\u043b\u0435\u0433"
        folder.mkdir()
        model = folder / "ggml-dummy.bin"
        model.write_bytes(b"x")
        arg = ws._model_arg(model, Path(r"C:\Windows"))
        short = ws._short_path(model)
        if not short.isascii():
            self.skipTest("8.3 jména jsou na tomhle disku vypnutá")
        self.assertEqual(arg, short)
        self.assertTrue(Path(arg).is_file())


class CleanText(unittest.TestCase):
    def test_control_characters_go(self):
        self.assertEqual(ws.clean_text("ahoj\x1b[2J světe\x07\x00 jak\x9b se máš"), "ahoj [2J světe jak se máš")
        self.assertEqual(ws.clean_text(" Dobrý\tden,\nPepo. "), "Dobrý den, Pepo.")


class VoiceCommands(unittest.TestCase):
    def test_new_line_and_paragraph(self):
        commands = ws.apply_voice_commands
        self.assertEqual(commands("Ahoj, nový řádek, jak se máš?"), "Ahoj,\nJak se máš?")
        self.assertEqual(commands("Ahoj Andreji. Nový odstavec. Posílám to."), "Ahoj Andreji.\n\nPosílám to.")

    def test_paragraph_alone_between_punctuation(self):
        commands = ws.apply_voice_commands
        # Pepa's dictation into Outlook, 8 Oct
        self.assertEqual(commands("Ahoj Andrej, odstavec, přeposílám, odstavec, s pozdravem, Pepa."),
                         "Ahoj Andrej,\n\nPřeposílám,\n\nS pozdravem, Pepa.")
        self.assertEqual(commands("Díky. Odstavec. Pepa"), "Díky.\n\nPepa")
        self.assertEqual(commands("Odstavec, a ještě jedna věc."), "\n\nA ještě jedna věc.")
        self.assertEqual(commands("Ahoj Andrej, odstavec"), "Ahoj Andrej,\n\n")
        for text in ("Přepiš ten odstavec.", "Druhý odstavec smaž, je navíc.", "Tenhle odstavec, prosím, zkrať.",
                     "Když řeknu sem odstavec, tak by se to mělo oddělit.", "Odstavce jsou dva."):
            self.assertEqual(commands(text), text)


class FakeLaunch(unittest.TestCase):
    """_launch with a Python stand-in for whisper-server.exe (only Popen is replaced)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="orbit-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "models").mkdir()
        (self.tmp / "models" / "ggml-fake.bin").write_bytes(b"x")
        self.patches = {"MODELS_DIR": ws.MODELS_DIR, "_free_port": ws._free_port}
        ws.MODELS_DIR = self.tmp / "models"
        self.real_popen = subprocess.Popen
        self.delay = "0.3"

        def popen(args, **kw):  # base python.exe, so the pid that listens is the pid Orbit started
            port, prefix = args[args.index("--port") + 1], args[args.index("--request-path") + 1]
            script = self.tmp / "fake_server.py"
            script.write_text(FAKE_SERVER, encoding="utf-8")
            kw.pop("cwd", None)
            self.env = kw.get("env")
            return self.real_popen([sys._base_executable, str(script), port, self.delay, prefix], **kw)

        subprocess.Popen = popen

    def tearDown(self):
        subprocess.Popen = self.real_popen
        for name, value in self.patches.items():
            setattr(ws, name, value)

    def test_ready_when_its_own_process_listens(self):
        server = ws.WhisperServer()
        try:
            server.start("ggml-fake.bin")
            self.assertTrue(server.wait_ready(0))
            self.assertEqual(ws._listeners(server._port), {server._proc.pid})
        finally:
            server.stop()

    def test_a_request_and_the_vulkan_switches(self):
        server = ws.WhisperServer()
        noted = []
        server._note_speed = lambda proc, seconds, took: noted.append((proc.pid, seconds, server.busy))
        saved = os.environ.pop("GGML_VK_DISABLE_GRAPH_OPTIMIZE", None)
        os.environ["GGML_VK_DISABLE_HOST_VISIBLE_VIDMEM"] = "moje"
        try:
            server.start("ggml-fake.bin")
            self.assertEqual(self.env["GGML_VK_DISABLE_HOST_VISIBLE_VIDMEM"], "moje")  # the user's own wins
            self.assertEqual(self.env["GGML_VK_DISABLE_GRAPH_OPTIMIZE"], "1")
            self.assertNotIn("GGML_VK_DISABLE_GRAPH_OPTIMIZE", os.environ)  # only the server's
            self.assertEqual(server.transcribe(ws.np.zeros(16000, dtype=ws.np.int16)), " Ahoj.")
            self.assertEqual((noted, server.busy), ([(server._proc.pid, 1.0, 1)], 0))
        finally:
            del os.environ["GGML_VK_DISABLE_HOST_VISIBLE_VIDMEM"]
            if saved is not None:
                os.environ["GGML_VK_DISABLE_GRAPH_OPTIMIZE"] = saved
            server.stop()

    def test_a_new_process_after_a_crash_is_not_evicted(self):
        """The watchdog's restart puts the model back on the card too: left set, it would mean another restart or no
        more watching until Orbit starts again."""
        server = ws.WhisperServer()
        try:
            server.start("ggml-fake.bin")
            old = server._proc
            server.evicted, server._slow = True, 3
            old.kill()
            until = time.monotonic() + 15
            while (server._proc in (old, None) or not server.wait_ready(0)) and time.monotonic() < until:
                time.sleep(0.05)
            self.assertIsNot(server._proc, old)
            self.assertEqual((server.evicted, server._slow), (False, 0))
        finally:
            server.stop()

    def test_impostor_on_the_port_gets_nothing(self):
        impostor = Impostor()
        ws._free_port = lambda: impostor.port  # every try lands on the taken port
        self.delay = "30"  # the real one would still be loading its model
        server = ws.WhisperServer()
        try:
            t0 = time.time()
            with self.assertRaises(RuntimeError):
                server.start("ggml-fake.bin")
            self.assertLess(time.time() - t0, 10)
            self.assertFalse(server.wait_ready(0))
            self.assertEqual(impostor.hits, [])  # not even /health with the secret prefix
        finally:
            server.stop()
            impostor.close()

    def test_moves_to_another_port_when_one_is_taken(self):
        impostor = Impostor()
        ports = [impostor.port]
        real_free = self.patches["_free_port"]
        ws._free_port = lambda: ports.pop() if ports else real_free()
        server = ws.WhisperServer()
        try:
            server.start("ggml-fake.bin")
            self.assertTrue(server.wait_ready(0))
            self.assertNotEqual(server._port, impostor.port)
            self.assertEqual(impostor.hits, [])
        finally:
            server.stop()
            impostor.close()

    def test_transcribe_refuses_a_port_someone_else_listens_on(self):
        server = ws.WhisperServer()
        impostor = Impostor()
        try:
            server.start("ggml-fake.bin")
            with server._lock:  # as if the port changed hands since the start
                server._port = impostor.port
            server._lost = lambda proc: False
            with self.assertRaises(RuntimeError):
                server.transcribe(ws.np.zeros(16000, dtype=ws.np.int16))
            self.assertEqual(impostor.hits, [])
        finally:
            server.stop()
            impostor.close()


class Evicted(unittest.TestCase):
    """_note_speed: slow requests in a row and Windows saying the model isn't on the card any more."""

    def setUp(self):
        self.events, self.asked, self.memory = [], [], (2411, 1820)
        saved = ws._graphics_mb, ws.threading.Thread
        ws._graphics_mb = lambda pid: self.asked.append(pid) or self.memory
        ws.threading.Thread = lambda target, daemon: type("Now", (), {"start": lambda self: target()})()
        self.addCleanup(lambda: (setattr(ws, "_graphics_mb", saved[0]), setattr(ws.threading, "Thread", saved[1])))
        self.server = ws.WhisperServer(on_event=lambda kind, text: self.events.append(kind))
        self.proc = self.server._proc = type("Proc", (), {"pid": 7})()
        self.server.backend = "gpu"

    def requests(self, *times, seconds=5.0):  # 5 s of speech: 0.6 s expected, 1.2 s is the limit
        for took in times:
            self.server._note_speed(self.proc, seconds, took)

    def test_three_in_a_row(self):
        self.requests(1.5, 1.5, 0.5, 1.5, 1.5)
        self.assertEqual((self.events, self.asked), ([], []))
        self.requests(1.5)
        self.assertEqual((self.events, self.asked, self.server.evicted), (["evicted"], [7], True))
        self.requests(*[1.5] * 9)  # said once
        self.assertEqual((self.events, self.asked), (["evicted"], [7]))

    def test_longer_speech_takes_longer(self):
        self.requests(*[3.5] * 9, seconds=30)
        self.assertEqual(self.asked, [])

    def test_slow_for_another_reason(self):
        for memory in ((4032, 164), (90, 3900), None):  # all on the card (a busy PC), integrated graphics, unknown
            self.memory = memory
            self.requests(*[4] * 6)
            self.assertEqual((self.events, self.server.evicted), ([], False), memory)
        self.server.backend = "cpu"
        self.asked.clear()
        self.requests(*[40] * 9)
        self.assertEqual(self.asked, [])

    def test_not_more_often_than_every_15_minutes(self):
        self.requests(*[4] * 3)
        self.server.evicted = False  # started again, and pushed out again right away
        self.requests(*[4] * 20)
        self.assertEqual(self.events, ["evicted"])
        self.server._renewed_at -= ws.RENEW_GAP_S + 1
        self.requests(4)
        self.assertEqual(self.events, ["evicted"] * 2)
        self.server.evicted = False  # it doesn't help here (a card too small for the model): less and less often
        self.server._renewed_at -= ws.RENEW_GAP_S + 1
        self.requests(*[4] * 20)
        self.assertEqual(self.events, ["evicted"] * 2)
        self.server._renewed_at -= ws.RENEW_GAP_S + 1
        self.requests(4)
        self.assertEqual(self.events, ["evicted"] * 3)

    def test_a_start_begins_anew(self):
        self.requests(*[4] * 3)
        self.server._start = lambda epoch: None
        self.server.start("m")
        self.assertFalse(self.server.evicted)

    def test_windows_counters(self):
        """This process has no 3D device: no crash, and numbers or nothing."""
        memory = self.real_memory(os.getpid())
        self.assertTrue(memory is None or all(0 <= mb < 1000 for mb in memory), memory)

    real_memory = staticmethod(ws._graphics_mb)


class Recovery(unittest.TestCase):
    """_recover with a fake _launch, no processes."""

    def setUp(self):
        self.saved = ws.RESTART_DELAYS, ws._gpu_here
        ws.RESTART_DELAYS = (0, 0, 0, 0)
        ws._gpu_here = lambda: True

    def tearDown(self):
        ws.RESTART_DELAYS, ws._gpu_here = self.saved

    def server(self, launch):
        events = []
        server = ws.WhisperServer(on_event=lambda kind, text: events.append(kind))
        server._launch = launch
        server._watch = lambda proc, epoch: None
        server._model, server._epoch, server._recovering = "m", 1, True
        return server, events

    def test_an_oserror_ends_with_failed(self):
        def launch(epoch, cpu):
            raise OSError(1455, "Stránkovací soubor je příliš malý")
        server, events = self.server(launch)
        server._recover(1)
        self.assertEqual(events, ["restarting", "failed"])
        self.assertFalse(server._recovering)
        t0 = time.time()
        with self.assertRaises(RuntimeError):
            server.transcribe(ws.np.zeros(16000, dtype=ws.np.int16))
        self.assertLess(time.time() - t0, 2)

    def test_watch_thread_never_dies_quietly(self):
        server, events = self.server(None)
        del server._watch

        class Proc:
            pid = 1

            def wait(self):
                return 0xC0000005

        proc = Proc()
        server._proc = proc
        server._recover = lambda epoch: (_ for _ in ()).throw(ValueError("boom"))
        server._watch(proc, 1)
        self.assertEqual(events, ["failed"])
        self.assertFalse(server._recovering)

    def test_card_not_back_yet_is_not_the_processor_for_good(self):
        calls = []

        class Proc:
            pid = 1

            def poll(self):
                return None

        def launch(epoch, cpu):
            calls.append(cpu)
            if not cpu and len(calls) < 3:  # the driver is still resetting
                raise ws._EarlyExit("Vulkan nejde")
            server._proc = proc = Proc()
            return proc, "cpu" if cpu else "gpu", "" if cpu else "Radeon"

        server, events = self.server(launch)
        server._recover(1)
        self.assertEqual(calls, [False, False, False])
        self.assertEqual(server.backend, "gpu")
        self.assertFalse(server._no_gpu)
        self.assertEqual(events, ["restarting", "backend", "restarted"])

    def test_processor_on_the_last_try(self):
        calls = []

        class Proc:
            pid = 1

            def poll(self):
                return None

        def launch(epoch, cpu):
            calls.append(cpu)
            if not cpu:
                raise ws._EarlyExit("Vulkan nejde")
            server._proc = proc = Proc()
            return proc, "cpu", ""

        server, events = self.server(launch)
        server._recover(1)
        self.assertEqual(calls, [False, False, False, False, True])
        self.assertEqual(server.backend, "cpu")
        self.assertEqual(events[-1], "restarted")


if __name__ == "__main__":
    unittest.main()
