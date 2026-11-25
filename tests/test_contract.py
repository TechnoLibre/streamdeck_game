#!/usr/bin/env python3
# © 2026 TechnoLibre (http://www.technolibre.ca)
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl)
"""The games' half of CONTRACT.md, checked with the standard library only.

Every game runs under the test's python with fake hardware packages first
on PYTHONPATH: importing the killing fakes writes a witness file and exits
99, so a game that goes past its command line never reaches a real deck.
The importable fakes let a game define GAME_META and answer --meta; only
DeviceManager().enumerate(), the first step towards a deck, kills it, with
77. The playable fakes go on: DeviceManager().enumerate() gives one fake
deck, PIL draws nothing, and a game plays until it is told to quit.
XDG_RUNTIME_DIR points at an empty directory: a game that took the deck
lock would leave its file there.

    python3 -m unittest discover -s tests
"""

import ast
import concurrent.futures
import importlib.util
import json
import os
import contextlib
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
GAME_FILE = re.compile(r"^game_[a-z0-9]+\.py$")
REQUIRED_META = {
    "name",
    "category",
    "multiplayer",
    "sdplus",
    "description",
    "icon",
}
IMPORT = re.compile(r"^\s*(?:import|from)\s+(\w+)", re.M)
# The top-level module each distribution of requirements.txt brings, the
# only ones a game may import beside the standard library and games_cli.
REQUIREMENT_MODULES = {"pillow": "PIL", "streamdeck": "StreamDeck"}
# The time the gallery gives a game to answer --meta, which CONTRACT.md
# states.
META_TIMEOUT = 5

KILLING_FAKE = """import os
with open(os.environ["HARDWARE_WITNESS"], "w") as f:
    f.write(__name__)
os._exit(99)
"""
HARDWARE_PACKAGES = ("StreamDeck", "PIL", "cv2", "requests", "pyudev")
FAKE_WEBBROWSER = """import builtins
import os


def open(*_args, **_kw):
    with builtins.open(os.environ["HARDWARE_WITNESS"], "w") as f:
        f.write("webbrowser")
    os._exit(98)
"""
ANYTHING = """class _Anything:
    def __getattr__(self, _name):
        return _Anything()

    def __call__(self, *_args, **_kw):
        return _Anything()


def __getattr__(_name):
    return _Anything()
"""
FAKE_DEVICE_MANAGER = """import os


class DeviceManager:
    def enumerate(self):
        with open(os.environ["HARDWARE_WITNESS"], "w") as f:
            f.write("enumerate")
        os._exit(77)
"""
IMPORTABLE_HARDWARE = {
    "PIL/__init__.py": ANYTHING,
    "StreamDeck/__init__.py": "",
    "StreamDeck/DeviceManager.py": FAKE_DEVICE_MANAGER,
    "StreamDeck/Devices/__init__.py": "",
    "StreamDeck/Devices/StreamDeck.py": ANYTHING,
    "StreamDeck/ImageHelpers.py": ANYTHING,
    "StreamDeck/Transport/__init__.py": "",
    "StreamDeck/Transport/Transport.py": (
        "class TransportError(Exception):\n    pass\n"
    ),
}
# One deck, a Stream Deck + when the game's GAME_META says sdplus, else a
# 15-key Stream Deck. Its is_open() writes the witness when the main thread
# calls it from a `while` line of the game: the game is then in the loop
# that ends when the player quits.
FAKE_ENUMERATED_DEVICE = """import linecache
import os
import sys
import threading

PLUS = os.environ.get("FAKE_DECK") == "plus"


class FakeDeck:
    DECK_TOUCH = PLUS
    DIAL_COUNT = 4 if PLUS else 0
    KEY_COUNT = 8 if PLUS else 15
    SCREEN_PIXEL_WIDTH = TOUCHSCREEN_PIXEL_WIDTH = 800 if PLUS else 0
    SCREEN_PIXEL_HEIGHT = TOUCHSCREEN_PIXEL_HEIGHT = 100 if PLUS else 0

    def __init__(self):
        self._open = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def open(self):
        self._open = True

    def close(self):
        self._open = False

    def is_open(self):
        if threading.current_thread() is threading.main_thread():
            frame = sys._getframe(1)
            while frame and frame.f_code.co_filename != sys.argv[0]:
                frame = frame.f_back
            if frame and linecache.getline(
                frame.f_code.co_filename, frame.f_lineno
            ).strip().startswith("while"):
                with open(os.environ["HARDWARE_WITNESS"], "w") as f:
                    f.write("playing")
        return self._open

    def is_visual(self):
        return True

    def deck_type(self):
        return "Stream Deck +" if PLUS else "Stream Deck Original"

    def id(self):
        return "fake"

    def get_serial_number(self):
        return "FAKE"

    def key_count(self):
        return self.KEY_COUNT

    def key_layout(self):
        return (2, 4) if PLUS else (3, 5)

    def dial_count(self):
        return self.DIAL_COUNT

    def key_image_format(self):
        side = 120 if PLUS else 72
        return {"size": (side, side), "format": "JPEG",
                "flip": (False, False), "rotation": 0}

    def touchscreen_image_format(self):
        return {"size": (self.TOUCHSCREEN_PIXEL_WIDTH,
                         self.TOUCHSCREEN_PIXEL_HEIGHT),
                "format": "JPEG", "flip": (False, False), "rotation": 0}

    def __getattr__(self, name):
        # reset, set_brightness, set_key_image, set_*_callback and the
        # other setters: a deck that accepts everything.
        if name.startswith(("set_", "reset")):
            return lambda *_args, **_kw: None
        raise AttributeError(name)


class DeviceManager:
    def enumerate(self):
        return [FakeDeck()]
"""
# The three PIL modules the games import, sized like the real ones: an
# image keeps its size, a text box is 6 pixels a character, 10 high.
FAKE_PIL_IMAGE = """class _Image:
    def __init__(self, mode, size, color=None):
        self.mode = mode
        self.size = tuple(size)
        self.width, self.height = self.size

    def __getattr__(self, _name):
        return lambda *_args, **_kw: self


def new(mode, size, color=None):
    return _Image(mode, size, color)
"""
FAKE_PIL_IMAGEDRAW = """class _Draw:
    def __init__(self, image, mode=None):
        self.image = image

    def textbbox(self, xy, text, *_args, **_kw):
        return (xy[0], xy[1], xy[0] + 6 * len(str(text)), xy[1] + 10)

    def textlength(self, text, *_args, **_kw):
        return 6.0 * len(str(text))

    def __getattr__(self, _name):
        return lambda *_args, **_kw: None


def Draw(image, mode=None):
    return _Draw(image, mode)
"""
FAKE_PIL_IMAGEFONT = """class _Font:
    def __init__(self, size=10):
        self.size = size

    def getbbox(self, text, *_args, **_kw):
        return (0, 0, 6 * len(str(text)), self.size)

    def getlength(self, text, *_args, **_kw):
        return 6.0 * len(str(text))


def load_default(size=10):
    return _Font(size)
"""
PLAYABLE_HARDWARE = dict(
    IMPORTABLE_HARDWARE,
    **{
        "StreamDeck/DeviceManager.py": FAKE_ENUMERATED_DEVICE,
        "PIL/__init__.py": "",
        "PIL/Image.py": FAKE_PIL_IMAGE,
        "PIL/ImageDraw.py": FAKE_PIL_IMAGEDRAW,
        "PIL/ImageFont.py": FAKE_PIL_IMAGEFONT,
    },
)
# How long a game may take to reach its loop, then to end once told to.
PLAY_TIMEOUT = 20
QUIT_TIMEOUT = 10


def games():
    """The game files of the repository root, sorted."""
    return sorted(ROOT.glob("game_*.py"))


def static_meta(game):
    """GAME_META of `game` read without running it, as ERPLibre's TODO menu
    reads it: the value of the module-level assignment, which must be a
    literal. None when there is no such assignment."""
    tree = ast.parse(game.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "GAME_META"
            for t in node.targets
        ):
            return ast.literal_eval(node.value)
    return None


@contextlib.contextmanager
def sandbox(fakes=None):
    """Yields (tmp, env, witness, run_dir): env puts the fake packages and a
    fake webbrowser first on PYTHONPATH, points XDG_RUNTIME_DIR at the empty
    run_dir and the other XDG directories and HOME inside tmp; a fake writes
    the file `witness`. `fakes`, {relative path: source}, replaces the
    killing fakes, for instance with IMPORTABLE_HARDWARE."""
    if fakes is None:
        fakes = {
            "%s/__init__.py" % package: KILLING_FAKE
            for package in HARDWARE_PACKAGES
        }
    with tempfile.TemporaryDirectory() as tmp:
        fake_dir = os.path.join(tmp, "fakes")
        sources = dict(fakes, **{"webbrowser/__init__.py": FAKE_WEBBROWSER})
        for relative, source in sources.items():
            path = os.path.join(fake_dir, relative)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(source)
        run_dir = os.path.join(tmp, "run")
        os.makedirs(run_dir, mode=0o700)
        witness = os.path.join(tmp, "witness")
        env = dict(
            os.environ,
            PYTHONPATH=fake_dir,
            XDG_RUNTIME_DIR=run_dir,
            XDG_CONFIG_HOME=os.path.join(tmp, "config"),
            XDG_CACHE_HOME=os.path.join(tmp, "cache"),
            XDG_DATA_HOME=os.path.join(tmp, "data"),
            HOME=os.path.join(tmp, "home"),
            HARDWARE_WITNESS=witness,
        )
        yield tmp, env, witness, run_dir


def run_without_hardware(script, *args, fakes=None):
    """Runs `script` in a sandbox(fakes). Returns the CompletedProcess,
    whether a fake wrote its witness, and the content of XDG_RUNTIME_DIR.
    Asserts nothing, so a thread can call it."""
    with sandbox(fakes) as (tmp, env, witness, run_dir):
        res = subprocess.run(
            [sys.executable, str(script)] + list(args),
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return res, os.path.exists(witness), os.listdir(run_dir)


def play_then_quit(script):
    """Runs `script` without an option in a sandbox(PLAYABLE_HARDWARE),
    waits up to PLAY_TIMEOUT for its loop, then sends it SIGINT, the Ctrl+C
    of the terminal. Returns its exit code, None when it did not end within
    QUIT_TIMEOUT (it is then killed), whether it reached its loop, and its
    stderr. Asserts nothing, so a thread can call it."""
    with sandbox(PLAYABLE_HARDWARE) as (tmp, env, witness, _run_dir):
        sdplus = static_meta(Path(script))["sdplus"]
        env["FAKE_DECK"] = "plus" if sdplus else "original"
        proc = subprocess.Popen(
            [sys.executable, str(script)],
            cwd=tmp,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + PLAY_TIMEOUT
        while (
            not os.path.exists(witness)
            and proc.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        playing = os.path.exists(witness)
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
        try:
            _out, err = proc.communicate(timeout=QUIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            _out, err = proc.communicate()
            return None, playing, err
        return proc.returncode, playing, err


def run_all(*args, fakes=None):
    """(file name, CompletedProcess, witness written, run dir) for every
    game, eight at a time."""
    paths = games()
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        results = list(
            pool.map(
                lambda p: run_without_hardware(p, *args, fakes=fakes), paths
            )
        )
    return [(p.name,) + r for p, r in zip(paths, results)]


class TestLayout(unittest.TestCase):
    def test_every_game_is_named_executable_and_has_its_shebang(self):
        self.assertEqual(45, len(games()))
        for game in games():
            with self.subTest(game=game.name):
                self.assertRegex(game.name, GAME_FILE)
                self.assertTrue(os.access(game, os.X_OK))
                first = game.read_text(encoding="utf-8").split("\n")[0]
                self.assertEqual("#!/usr/bin/env python3", first)

    def test_every_game_opens_on_a_one_line_description(self):
        """The TODO menu shows the docstring's first line."""
        for game in games():
            with self.subTest(game=game.name):
                doc = game.read_text(encoding="utf-8").split('"""')[1]
                self.assertTrue(doc.split("\n")[0].strip())

    def test_every_game_reads_its_command_line_through_games_cli(self):
        for game in games():
            with self.subTest(game=game.name):
                text = game.read_text(encoding="utf-8")
                self.assertIn("\nimport games_cli\n", text)
                self.assertIn("games_cli.parser(__doc__)", text)

    def test_no_game_imports_a_sibling_but_games_cli(self):
        siblings = {p.stem for p in ROOT.glob("*.py")} - {"games_cli"}
        for game in games():
            with self.subTest(game=game.name):
                imported = set(IMPORT.findall(game.read_text("utf-8")))
                self.assertEqual(set(), imported & siblings)

    def test_a_game_imports_nothing_above_the_repository(self):
        """Every import of a game, a nested one included, names a module of
        the standard library, games_cli or a package of requirements.txt:
        never deck_lock nor another module of ERPLibre, which a game run on
        its own does not have. No game imports relatively, touches sys.path
        or imports by name at run time."""
        wanted = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        distributions = {
            re.match(r"[A-Za-z0-9_.-]+", line).group(0).lower()
            for line in wanted.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        self.assertEqual(set(REQUIREMENT_MODULES), distributions)
        allowed = set(sys.stdlib_module_names) | {"games_cli"}
        allowed |= set(REQUIREMENT_MODULES.values())
        dynamic = {"importlib", "imp", "runpy", "pkgutil", "zipimport"}
        for game in games():
            with self.subTest(game=game.name):
                tree = ast.parse(game.read_text(encoding="utf-8"))
                imported = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imported |= {a.name.split(".")[0] for a in node.names}
                    elif isinstance(node, ast.ImportFrom):
                        self.assertEqual(0, node.level, "relative import")
                        imported.add(node.module.split(".")[0])
                    elif isinstance(node, ast.Attribute):
                        self.assertFalse(
                            isinstance(node.value, ast.Name)
                            and node.value.id == "sys"
                            and node.attr == "path",
                            "sys.path",
                        )
                    elif isinstance(node, ast.Name):
                        self.assertNotEqual("__import__", node.id)
                self.assertEqual(set(), imported - allowed)
                self.assertEqual(set(), imported & dynamic)

    def test_games_cli_is_not_a_game_and_imports_the_stdlib_only(self):
        cli = ROOT / "games_cli.py"
        self.assertNotIn(cli, games())
        imported = set(IMPORT.findall(cli.read_text(encoding="utf-8")))
        self.assertEqual({"argparse", "os", "shutil"}, imported)

    def test_the_gallery_its_page_and_the_requirements_exist(self):
        self.assertTrue((ROOT / "gallery_server.py").is_file())
        self.assertTrue((ROOT / "index.html").is_file())
        wanted = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("streamdeck", wanted.lower().split())
        self.assertRegex(wanted, r"(?m)^Pillow")


class TestContractVersion(unittest.TestCase):
    def test_games_cli_carries_the_version_of_contract_md(self):
        spec = importlib.util.spec_from_file_location(
            "games_cli", ROOT / "games_cli.py"
        )
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        self.assertRegex(cli.CONTRACT_VERSION, r"^\d+\.\d+$")
        text = (ROOT / "CONTRACT.md").read_text(encoding="utf-8")
        found = re.findall(r"\*\*Contract version: (\d+\.\d+)\*\*", text)
        self.assertEqual([cli.CONTRACT_VERSION], found)


class TestCommandLine(unittest.TestCase):
    """-h, --help and an unknown option end before the hardware imports and
    without the deck lock; without an option, a game goes on to them."""

    def test_help_prints_the_usage_and_exits_0(self):
        for option in ("-h", "--help"):
            for name, res, imported, run_dir in run_all(option):
                with self.subTest(game=name, option=option):
                    self.assertFalse(imported, res.stderr)
                    self.assertEqual([], run_dir)
                    self.assertEqual(0, res.returncode, res.stderr)
                    self.assertIn("usage: %s" % name, res.stdout)
                    self.assertIn("--meta", res.stdout)
                    self.assertEqual("", res.stderr)

    def test_an_unknown_option_exits_2_with_the_usage(self):
        for name, res, imported, run_dir in run_all("--bogus"):
            with self.subTest(game=name):
                self.assertFalse(imported, res.stderr)
                self.assertEqual([], run_dir)
                self.assertEqual(2, res.returncode, res.stderr)
                self.assertIn("usage:", res.stderr)
                self.assertEqual("", res.stdout)

    def test_without_an_option_every_game_goes_on_to_the_hardware(self):
        for name, res, imported, run_dir in run_all():
            with self.subTest(game=name):
                self.assertTrue(imported, res.stderr)
                self.assertEqual(99, res.returncode, res.stderr)
                self.assertEqual([], run_dir)

    def test_the_options_of_a_game_are_still_read(self):
        """Hangman and Minesweeper add theirs to the shared parser."""
        for game, args in (
            ("game_hangman.py", ["-l", "en"]),
            ("game_minesweeper.py", ["-m", "6", "-v"]),
        ):
            res, imported, _ = run_without_hardware(ROOT / game, *args)
            self.assertTrue(imported, res.stderr)
            self.assertEqual(99, res.returncode, (game, res.stderr))
        res, imported, _ = run_without_hardware(
            ROOT / "game_hangman.py", "-l", "de"
        )
        self.assertFalse(imported, res.stderr)
        self.assertEqual(2, res.returncode, res.stderr)


class TestMeta(unittest.TestCase):
    def test_every_game_answers_meta_with_the_required_keys(self):
        for name, res, imported, run_dir in run_all(
            "--meta", fakes=IMPORTABLE_HARDWARE
        ):
            with self.subTest(game=name):
                self.assertFalse(imported, res.stderr)
                self.assertEqual([], run_dir)
                self.assertEqual(0, res.returncode, res.stderr)
                meta = json.loads(res.stdout)
                self.assertLessEqual(REQUIRED_META, set(meta))
                self.assertIsInstance(meta["multiplayer"], bool)
                self.assertIsInstance(meta["sdplus"], bool)
                self.assertEqual(static_meta(ROOT / name), meta)

    def test_every_game_answers_meta_within_the_gallery_timeout(self):
        """--meta answers within META_TIMEOUT, the timeout the gallery gives
        each game when it lists them, without opening a deck. The games run
        one after the other, so that each time is that game's own."""
        spec = importlib.util.spec_from_file_location(
            "gallery_timeout", ROOT / "gallery_server.py"
        )
        gallery = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gallery)
        timeouts = set()

        def meta(argv, **kw):
            timeouts.add(kw.get("timeout"))
            return subprocess.CompletedProcess(argv, 0, '{"name": "x"}', "")

        with mock.patch.object(gallery.subprocess, "run", side_effect=meta):
            gallery._scan_games()
        self.assertEqual({META_TIMEOUT}, timeouts)
        for game in games():
            with self.subTest(game=game.name):
                start = time.monotonic()
                res, imported, run_dir = run_without_hardware(
                    game, "--meta", fakes=IMPORTABLE_HARDWARE
                )
                elapsed = time.monotonic() - start
                self.assertFalse(imported, res.stderr)
                self.assertEqual([], run_dir)
                self.assertEqual(0, res.returncode, res.stderr)
                self.assertLess(elapsed, META_TIMEOUT)

    def test_every_game_describes_itself_in_french(self):
        """description_fr, optional for a reader, is in every game here;
        description stays the English one."""
        for game in games():
            with self.subTest(game=game.name):
                meta = static_meta(game)
                self.assertIsInstance(meta.get("description_fr"), str)
                self.assertTrue(meta["description_fr"].strip())
                self.assertNotEqual(
                    meta["description"], meta["description_fr"]
                )

    def test_meta_answers_wherever_it_stands_among_the_options(self):
        for game, args in (
            ("game_hangman.py", ["-l", "en", "--meta"]),
            ("game_minesweeper.py", ["-v", "--meta", "-m", "3"]),
        ):
            with self.subTest(game=game, args=args):
                res, imported, _ = run_without_hardware(
                    ROOT / game, *args, fakes=IMPORTABLE_HARDWARE
                )
                self.assertFalse(imported, res.stderr)
                self.assertEqual(0, res.returncode, res.stderr)
                self.assertIn("name", json.loads(res.stdout))

    def test_the_importable_fake_reaches_the_deck(self):
        """The witness of the tests above: without --meta, the same fake
        leads a game to enumerate()."""
        res, imported, _ = run_without_hardware(
            ROOT / "game_hangman.py", "-l", "en", fakes=IMPORTABLE_HARDWARE
        )
        self.assertTrue(imported, res.stderr)
        self.assertEqual(77, res.returncode, res.stderr)


class TestPlaying(unittest.TestCase):
    """CONTRACT.md, Playing: without an option a game opens the first deck,
    plays, and exits when the player quits. --help names no way of its
    own to quit, so every game quits as a terminal program does, by Ctrl+C:
    SIGINT. Inside ERPLibre, the hand-over passes that exit code on; its
    own tests cover that."""

    def test_every_game_quit_by_sigint_exits_0(self):
        paths = games()
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            results = list(pool.map(play_then_quit, paths))
        for path, (code, playing, err) in zip(paths, results):
            with self.subTest(game=path.name):
                self.assertTrue(playing, err)
                self.assertEqual(0, code, err)


class TestGallery(unittest.TestCase):
    """The gallery answers its command line without listening, launching a
    game or opening a browser, and lists exactly the root game files."""

    SCRIPT = ROOT / "gallery_server.py"

    def test_help_prints_the_usage_and_exits_0(self):
        for option in ("-h", "--help"):
            res, imported, run_dir = run_without_hardware(self.SCRIPT, option)
            self.assertFalse(imported, res.stderr)
            self.assertEqual([], run_dir)
            self.assertEqual(0, res.returncode, res.stderr)
            self.assertIn("http://localhost:8042", res.stdout)

    def test_an_unknown_option_exits_2_with_the_usage(self):
        for args in (["--bogus"], ["8042"]):
            res, imported, _ = run_without_hardware(self.SCRIPT, *args)
            self.assertFalse(imported, res.stderr)
            self.assertEqual(2, res.returncode, args)
            self.assertIn("usage:", res.stderr, args)

    def test_api_games_lists_every_game_with_its_id(self):
        """The real glob; only the --meta subprocess is simulated."""
        spec = importlib.util.spec_from_file_location(
            "gallery_server", self.SCRIPT
        )
        gallery = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gallery)
        scanned = []

        def meta(argv, **_kw):
            scanned.append(argv[1])
            self.assertEqual("--meta", argv[2])
            return subprocess.CompletedProcess(argv, 0, '{"name": "x"}', "")

        with mock.patch.object(gallery.subprocess, "run", side_effect=meta):
            listed = gallery._scan_games()
        self.assertEqual([str(p) for p in games()], sorted(scanned))
        self.assertEqual(
            sorted(p.stem[len("game_") :] for p in games()),
            sorted(g["id"] for g in listed),
        )


if __name__ == "__main__":
    unittest.main()
