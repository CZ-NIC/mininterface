"""Tests for the plumbing around the dialogs: interface selection, the `mininterface`
binary, lazy package exports, exceptions, bash integration, the web launcher and
the stdout/input redirection of the `with` block.

Everything here is headless: no window is opened, no network port is bound,
external processes and browsers are mocked.
"""

import io
import os
import sys
import tempfile
import unittest
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import mininterface
from mininterface import interfaces
from mininterface._lib.redirectable import RedirectText, Redirectable
from mininterface._mininterface import MinAdaptor, Mininterface
from mininterface.exceptions import Cancelled, DependencyRequired, InterfaceNotAvailable, _debug_wanted
from mininterface.settings import GuiSettings, MininterfaceSettings, TextSettings, TextualSettings, UiSettings


def _no_dev_tty(*a, **kw):
    raise OSError("no /dev/tty")


class _TtyIn(io.StringIO):
    def isatty(self):
        return True

    def fileno(self):
        raise io.UnsupportedOperation


class _TtyOut(io.StringIO):
    def isatty(self):
        return True


# ---------------------------------------------------------------------------
# interfaces.get_interface
# ---------------------------------------------------------------------------


def _loader_without(*unavailable):
    """A replacement for interfaces._load that pretends some backends are missing."""
    real = interfaces._load

    def _load(name, mod, attr):
        if name in unavailable:
            raise InterfaceNotAvailable(name)
        return real(name, mod, attr)

    return _load


class TestGetInterface(unittest.TestCase):
    def setUp(self):
        env = {k: v for k, v in os.environ.items() if k not in ("MININTERFACE_INTERFACE", "MININTERFACE_ENFORCED_WEB")}
        p = patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        # interfaces._load caches resolved classes in the module globals; keep each test clean
        snapshot = dict(vars(interfaces))
        self.addCleanup(lambda: (vars(interfaces).clear(), vars(interfaces).update(snapshot)))
        for name in ("TkInterface", "TextualInterface", "TextInterface", "WebInterface"):
            vars(interfaces).pop(name, None)

    def test_min(self):
        m = interfaces.get_interface("min")
        self.assertIs(Mininterface, type(m))

    def test_class_is_accepted(self):
        class Custom(Mininterface):
            _adaptor: MinAdaptor

        self.assertIs(Custom, type(interfaces.get_interface(Custom)))

    @unittest.expectedFailure
    def test_plain_subclass_is_accepted(self):
        """BUG: a subclass that does not re-declare `_adaptor: ...` cannot be instantiated.
        `Mininterface.__init__` reads `type(self).__annotations__["_adaptor"]`, which only
        holds the subclass's *own* annotations (Python ≥ 3.10) → KeyError: '_adaptor'.
        Any `class My(Mininterface): def alert(...)` override crashes; the same bug makes
        ReplInterface unusable. Resolving the annotation through the MRO would fix it."""

        class Custom(Mininterface):
            pass

        self.assertIs(Custom, type(interfaces.get_interface(Custom)))

    def test_title_and_env_are_passed(self):
        env = object()
        m = interfaces.get_interface("min", title="My title", env=env)
        self.assertEqual("My title", m.title)
        self.assertIs(env, m.env)

    def test_env_var_is_honoured(self):
        with patch.dict(os.environ, {"MININTERFACE_INTERFACE": "min"}):
            self.assertIs(Mininterface, type(interfaces.get_interface()))

    def test_explicit_argument_beats_env_var(self):
        with (
            patch.dict(os.environ, {"MININTERFACE_INTERFACE": "gui"}),
            patch("sys.stdin", _TtyIn()),
            patch("sys.stdout", _TtyOut()),
        ):
            m = interfaces.get_interface("text")
        self.assertEqual("TextInterface", type(m).__name__)

    def test_settings_interface_is_honoured(self):
        m = interfaces.get_interface(settings=MininterfaceSettings(interface="min"))
        self.assertIs(Mininterface, type(m))

    def test_unknown_name_falls_back(self):
        """An unknown interface name is not an error: the best available one is used."""
        with patch("sys.stdin", io.StringIO()), patch("mininterface._text_interface.open", _no_dev_tty, create=True):
            m = interfaces.get_interface("nonsense")
        self.assertIs(Mininterface, type(m))

    def test_gui_unavailable_falls_back_to_text_on_tty(self):
        with (
            patch.object(interfaces, "_load", _loader_without("TkInterface", "TextualInterface")),
            patch("sys.stdin", _TtyIn()),
            patch("sys.stdout", _TtyOut()),
        ):
            m = interfaces.get_interface("gui")
        self.assertEqual("TextInterface", type(m).__name__)

    def test_tui_prefers_textual_on_tty(self):
        sentinel = type("TextualInterface", (Mininterface,), {"__annotations__": {"_adaptor": MinAdaptor}})
        real = interfaces._load

        def _load(name, mod, attr):
            if name == "TextualInterface":
                return sentinel
            return real(name, mod, attr)

        with patch.object(interfaces, "_load", _load), patch("sys.stdin", _TtyIn()):
            self.assertIs(sentinel, type(interfaces.get_interface("tui")))

    def test_tui_without_tty_is_text(self):
        """Not a TTY: TuiInterface resolves to TextInterface, never Textual."""
        with patch("sys.stdin", io.StringIO()):
            self.assertEqual("TextInterface", interfaces.TuiInterface.__name__)

    def test_cron_falls_back_to_min(self):
        """No display, no terminal (a cron job): everything auto-confirms."""
        with (
            patch.object(interfaces, "_load", _loader_without("TkInterface")),
            patch("sys.stdin", io.StringIO()),
            patch("mininterface._text_interface.open", _no_dev_tty, create=True),
        ):
            m = interfaces.get_interface()
        self.assertIs(Mininterface, type(m))

    def test_unavailable_text_does_not_try_tui(self):
        """Asking for 'text' explicitly: if unavailable, go straight to min."""
        calls = []
        real = interfaces._get_interface_type

        def spy(name=None):
            calls.append(name)
            return real(name)

        with (
            patch.object(interfaces, "_get_interface_type", spy),
            patch("sys.stdin", io.StringIO()),
            patch("mininterface._text_interface.open", _no_dev_tty, create=True),
        ):
            self.assertIs(Mininterface, type(interfaces.get_interface("text")))
        self.assertEqual(["text"], calls)

    def test_enforced_web_overrides_everything(self):
        """MININTERFACE_ENFORCED_WEB (set by the web launcher for the re-run script)
        makes even an explicit interface render as web."""
        with (
            patch.dict(os.environ, {"MININTERFACE_ENFORCED_WEB": "1"}),
            patch.object(interfaces, "_get_interface_type", side_effect=InterfaceNotAvailable) as spy,
            patch("sys.stdin", io.StringIO()),
            patch("mininterface._text_interface.open", _no_dev_tty, create=True),
        ):
            interfaces.get_interface("min")
        self.assertEqual("web", spy.call_args_list[0].args[0])

    def test_interface_type_names(self):
        self.assertIs(Mininterface, interfaces._get_interface_type("min"))
        self.assertEqual("TextInterface", interfaces._get_interface_type("text").__name__)
        with self.assertRaises(InterfaceNotAvailable):
            interfaces._get_interface_type("nonsense")

    def test_gui_alias(self):
        self.assertIs(interfaces.TkInterface, interfaces.GuiInterface)

    def test_settings_section_per_interface(self):
        s = MininterfaceSettings(gui=GuiSettings(), text=TextSettings(), textual=TextualSettings(), ui=UiSettings())

        def kind(name):
            return type(name, (), {})

        self.assertIs(s.gui, interfaces._choose_settings(kind("TkInterface"), s))
        self.assertIs(s.text, interfaces._choose_settings(kind("TextInterface"), s))
        self.assertIs(s.textual, interfaces._choose_settings(kind("TextualInterface"), s))
        self.assertIs(s.web, interfaces._choose_settings(kind("WebInterface"), s))
        self.assertIs(s.ui, interfaces._choose_settings(kind("Mininterface"), s))
        self.assertIsNone(interfaces._choose_settings(kind("Other"), s))
        self.assertIsNone(interfaces._choose_settings(kind("TkInterface"), None))

    def test_text_settings_reach_the_adaptor(self):
        with patch("sys.stdin", _TtyIn()), patch("sys.stdout", _TtyOut()):
            m = interfaces.get_interface("text", settings=MininterfaceSettings(text=TextSettings(plain_menu=True)))
        self.assertTrue(m._adaptor.settings.plain_menu)


# ---------------------------------------------------------------------------
# package surface
# ---------------------------------------------------------------------------


class TestPackageExports(unittest.TestCase):
    def test_lazy_names_resolve(self):
        from mininterface._lib.run import run
        from mininterface.exceptions import Cancelled as C
        from mininterface.tag import Tag
        from mininterface.tag.alias import Options, Validation

        self.assertIs(run, mininterface.run)
        self.assertIs(Mininterface, mininterface.Mininterface)
        self.assertIs(Tag, mininterface.Tag)
        self.assertIs(C, mininterface.Cancelled)
        self.assertIs(Validation, mininterface.Validation)
        self.assertIs(Options, mininterface.Options)
        self.assertEqual("mininterface.dialogs", mininterface.dialogs.__name__)
        self.assertEqual("mininterface.cli", mininterface.cli.__name__)

    def test_all_matches_lazy_table(self):
        self.assertEqual(sorted(mininterface._LAZY), sorted(mininterface.__all__))
        for name in mininterface.__all__:
            self.assertIsNotNone(getattr(mininterface, name))

    def test_resolved_names_are_cached(self):
        mininterface.Tag
        self.assertIn("Tag", vars(mininterface))

    def test_unknown_attribute(self):
        with self.assertRaises(AttributeError):
            mininterface.does_not_exist

    def test_version(self):
        v = mininterface.__version__
        self.assertIsInstance(v, str)
        self.assertRegex(v, r"^\d+\.\d+")

    def test_version_from_source_tree(self):
        from importlib.metadata import PackageNotFoundError

        vars(mininterface).pop("__version__", None)
        try:
            with patch("importlib.metadata.version", side_effect=PackageNotFoundError):
                self.assertEqual("0.0.0+unknown", mininterface.__version__)
        finally:
            vars(mininterface).pop("__version__", None)

    def test_dir_advertises_public_names(self):
        d = dir(mininterface)
        for name in mininterface.__all__:
            self.assertIn(name, d)

    def test_cli_namespace(self):
        from mininterface import cli

        self.assertEqual({"Command", "SubcommandPlaceholder", "Positional"}, set(cli.__all__))


# ---------------------------------------------------------------------------
# exceptions
# ---------------------------------------------------------------------------


class TestExceptions(unittest.TestCase):
    def test_cancelled_is_a_quiet_exit(self):
        """Cancelled is a SystemExit: an uncaught Esc ends the program without a traceback."""
        self.assertTrue(issubclass(Cancelled, SystemExit))
        self.assertFalse(issubclass(Cancelled, Exception))

    def test_dependency_required_message(self):
        e = DependencyRequired("web")
        self.assertIsInstance(e, InterfaceNotAvailable)
        self.assertIsInstance(e, ImportError)
        self.assertEqual("Install the missing dependency by running: pip install mininterface[web]", str(e))

    def test_dependency_required_exit(self):
        e = DependencyRequired("basic")
        with self.assertRaises(SystemExit) as cm:
            e.exit()
        self.assertIs(e, cm.exception.code)

    def test_dependency_required_as_missing_function(self):
        """Used as a stand-in for a function that could not be imported."""
        parse_cli = DependencyRequired("basic")
        with self.assertRaises(SystemExit) as cm:
            parse_cli("any", arg=1)
        self.assertIn("pip install mininterface[basic]", str(cm.exception.code))

    def test_debug_wanted_off_by_default(self):
        with patch.dict(os.environ, {"MININTERFACE_DEBUG": "0"}):
            self.assertIsNone(_debug_wanted(ValueError()))

    def test_debug_wanted_starts_post_mortem(self):
        ipdb = ModuleType("ipdb")
        ipdb.post_mortem = MagicMock()
        e = ValueError("boom")
        with (
            patch.dict(os.environ, {"MININTERFACE_DEBUG": "1"}),
            patch.dict(sys.modules, {"ipdb": ipdb}),
            patch("sys.stderr", io.StringIO()),
        ):
            self.assertTrue(_debug_wanted(e))
        ipdb.post_mortem.assert_called_once_with(e)


# ---------------------------------------------------------------------------
# mininterface binary
# ---------------------------------------------------------------------------


@patch.dict(os.environ, {"MININTERFACE_INTERFACE": "min"})
class TestBinary(unittest.TestCase):
    def _main(self, *argv):
        from mininterface.__main__ import main

        out = io.StringIO()
        with patch.object(sys, "argv", ["mininterface", *argv]), patch("sys.stdout", out):
            main()
        return out.getvalue()

    def test_alert(self):
        with patch.object(Mininterface, "alert") as alert:
            self._main("alert", "Hello there")
        alert.assert_called_once_with("Hello there")

    def test_ask_prints_the_answer(self):
        with patch.object(Mininterface, "ask", return_value="Ada") as ask:
            out = self._main("ask", "Your name")
        self.assertEqual("Ada\n", out)
        self.assertEqual(("Your name", str), ask.call_args.args)

    def test_ask_annotations(self):
        from mininterface.tag.path_tag import PathTag

        cases = {"int": int, "float": float, "str": str, "Path": Path, "date": date, "datetime": datetime, "time": time}
        for name, expected in cases.items():
            with self.subTest(name), patch.object(Mininterface, "ask", return_value=1) as ask:
                self._main("ask", "q", name)
                self.assertIs(expected, ask.call_args.args[1])
        for name, attr in (("file", "is_file"), ("dir", "is_dir")):
            with self.subTest(name), patch.object(Mininterface, "ask", return_value=1) as ask:
                self._main("ask", "q", name)
                tag = ask.call_args.args[1]
                self.assertIsInstance(tag, PathTag)
                self.assertTrue(getattr(tag, attr))

    def test_ask_unknown_annotation_is_refused_by_cli(self):
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as cm:
            self._main("ask", "q", "complex")
        self.assertEqual(2, cm.exception.code)

    def test_confirm_prints_1_or_0(self):
        with patch.object(Mininterface, "confirm", return_value=True) as confirm:
            self.assertEqual("1\n", self._main("confirm", "Sure?"))
        confirm.assert_called_once_with("Sure?", True)
        with patch.object(Mininterface, "confirm", return_value=False) as confirm:
            self.assertEqual("0\n", self._main("confirm", "Sure?", "no"))
        confirm.assert_called_once_with("Sure?", False)

    def test_select_prints_choice(self):
        with patch.object(Mininterface, "select", return_value="two") as select:
            self.assertEqual("two\n", self._main("select", "one", "two", "--title", "Pick"))
        select.assert_called_once_with(["one", "two"], "Pick")

    def test_integrate_reruns_program_with_flag(self):
        with tempfile.NamedTemporaryFile(suffix=".py") as f:
            seen_env = {}

            def fake_run(cmd, env):
                seen_env.update(env)

            with (
                patch("mininterface.__main__.srun", side_effect=fake_run) as srun,
                patch.dict(os.environ, {}),
                # the code calls the `quit()` site helper, which would close the real sys.stdin
                patch("builtins.quit", side_effect=SystemExit),
                self.assertRaises(SystemExit),
            ):
                self._main("integrate", f.name)
        self.assertEqual(Path(f.name).absolute(), srun.call_args.args[0])
        self.assertEqual("1", seen_env["MININTERFACE_INTEGRATE_TO_SYSTEM"])

    def test_integrate_needs_existing_file(self):
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as cm:
            self._main("integrate", "/nonexistent/program.py")
        self.assertNotEqual(0, cm.exception.code)

    def test_web_launches_server_for_the_script(self):
        with tempfile.NamedTemporaryFile(suffix=".py") as f:
            with patch("mininterface._web_interface.WebInterface") as web:
                self._main("web", f.name, "--port", "8080")
        web.assert_called_once()
        self.assertEqual(Path(f.name), web.call_args.kwargs["cmd"])
        self.assertEqual(8080, web.call_args.kwargs["port"])

    def test_help_lists_commands(self):
        buf = io.StringIO()
        from mininterface.__main__ import main

        with patch.object(sys, "argv", ["mininterface", "--help"]), patch("sys.stdout", buf), self.assertRaises(SystemExit):
            main()
        for cmd in ("alert", "ask", "confirm", "select", "integrate", "showcase", "web"):
            self.assertIn(cmd, buf.getvalue())


# ---------------------------------------------------------------------------
# Start.integrate (bash completion)
# ---------------------------------------------------------------------------


class TestStartIntegrate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.comp_dir = Path(self.tmp.name)
        self.m = MagicMock()
        real_path = Path

        def fake_path(p, *a):
            if str(p) == "/etc/bash_completion.d/":
                return self.comp_dir
            return real_path(p, *a)

        for target, value in (
            ("mininterface._lib.start.Path", fake_path),
            ("mininterface._lib.start.get_interface", MagicMock(return_value=self.m)),
            ("mininterface._lib.start.run", MagicMock()),
            ("sys.argv", ["/usr/local/bin/myprog"]),
        ):
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def _integrate(self):
        from mininterface._lib import start

        start.Start("Title", "min").integrate()
        return start.run

    def test_writes_completion_after_confirmation(self):
        self.m.confirm.return_value = True
        run = self._integrate()
        target = self.comp_dir / "myprog"
        self.assertIn(str(target), self.m.confirm.call_args.args[0])
        run.assert_called_once_with(["sudo", "-E", "/usr/local/bin/myprog", "--tyro-write-completion", "bash", target])
        self.assertIn("Integration completed", self.m.alert.call_args.args[0])

    def test_existing_target_is_not_overwritten(self):
        (self.comp_dir / "myprog").write_text("old")
        run = self._integrate()
        run.assert_not_called()
        self.m.confirm.assert_not_called()
        self.assertIn("already exists", self.m.alert.call_args.args[0])

    def test_declined(self):
        self.m.confirm.return_value = False
        run = self._integrate()
        run.assert_not_called()
        self.assertIn("--tyro-print-completion", self.m.alert.call_args.args[0])

    def test_no_completion_dir(self):
        self.tmp.cleanup()
        run = self._integrate()
        run.assert_not_called()
        self.m.confirm.assert_not_called()
        self.assertIn("Cannot auto-detect", self.m.alert.call_args.args[0])

    def test_run_triggers_integration_by_env_var(self):
        """`mininterface integrate prog.py` re-runs prog.py with this env var;
        run() then integrates instead of running the program and quits."""
        from mininterface._lib.run import run

        @dataclass
        class Env:
            x: int = 1

        with (
            patch.dict(os.environ, {"MININTERFACE_INTEGRATE_TO_SYSTEM": "1"}),
            patch("mininterface._lib.start.Start.integrate") as integrate,
            patch("builtins.quit", side_effect=SystemExit),  # would close the real sys.stdin
            self.assertRaises(SystemExit),
        ):
            run(Env, interface="min", args=[])
        integrate.assert_called_once()
        self.assertNotIn("MININTERFACE_INTEGRATE_TO_SYSTEM", os.environ)


# ---------------------------------------------------------------------------
# web launcher (no server started, no browser opened)
# ---------------------------------------------------------------------------


class TestWebLauncher(unittest.TestCase):
    def setUp(self):
        try:
            import mininterface._web_interface  # noqa: F401
        except ImportError:
            self.skipTest("textual not installed")
        self.popen = MagicMock()
        # textual-serve itself is never started; a stub satisfies the availability check
        server = ModuleType("textual_serve.server")
        server.Server = MagicMock()
        p = patch.dict(sys.modules, {"textual_serve": ModuleType("textual_serve"), "textual_serve.server": server})
        p.start()
        self.addCleanup(p.stop)
        for target, value in (
            ("mininterface._web_interface.subprocess.Popen", MagicMock(return_value=self.popen)),
            ("mininterface._web_interface.time.sleep", MagicMock()),
            ("mininterface._web_interface.webbrowser.open", MagicMock()),
            ("sys.stdout", io.StringIO()),
        ):
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        env = {k: v for k, v in os.environ.items() if k != "TEXTUAL_DRIVER"}
        p = patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def test_launcher_serves_given_script_and_opens_browser(self):
        from mininterface import _web_interface as w

        with self.assertRaises(SystemExit) as cm:
            w.WebInterface(cmd=Path("/srv/app.py"), port=8765)
        self.assertEqual(0, cm.exception.code)

        popen_args, popen_kw = w.subprocess.Popen.call_args
        argv = popen_args[0]
        self.assertEqual([sys.executable, "-c"], argv[:2])
        self.assertIn("/srv/app.py", argv[2])
        self.assertIn("port=8765", argv[2])
        self.assertEqual("1", popen_kw["env"]["MININTERFACE_ENFORCED_WEB"])
        w.webbrowser.open.assert_called_once_with("http://localhost:8765")
        self.assertIn("http://localhost:8765", sys.stdout.getvalue())
        self.popen.wait.assert_called()

    def test_launcher_without_cmd_reruns_current_argv(self):
        from mininterface import _web_interface as w

        with patch.object(sys, "argv", ["myscript.py", "--flag"]):
            w._launch_web_server()
        code = w.subprocess.Popen.call_args.args[0][2]
        self.assertIn("myscript.py --flag", code)
        self.assertIn("port=64646", code)

    def test_ctrl_c_terminates_server(self):
        from mininterface import _web_interface as w

        self.popen.wait.side_effect = [KeyboardInterrupt, None]
        w._launch_web_server(cmd="x.py")
        self.popen.terminate.assert_called_once()

    def test_missing_textual_serve(self):
        from mininterface import _web_interface as w

        with patch.dict(sys.modules, {"textual_serve.server": None}):
            with self.assertRaises(DependencyRequired) as cm:
                w._launch_web_server(cmd="x.py")
        self.assertIn("mininterface[web]", str(cm.exception))
        w.subprocess.Popen.assert_not_called()

    def test_served_code_is_valid_python(self):
        from mininterface import _web_interface as w

        w._launch_web_server(cmd="it's.py")  # quoting must survive
        compile(w.subprocess.Popen.call_args.args[0][2], "<serve>", "exec")


# ---------------------------------------------------------------------------
# Redirectable – the `with run() as m:` block
# ---------------------------------------------------------------------------


class _RI(Redirectable, Mininterface):
    _adaptor: MinAdaptor


class TestRedirectable(unittest.TestCase):
    def test_print_inside_with_is_buffered_and_flushed_on_exit(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            m = _RI()
            with m:
                print("inside")
                self.assertEqual("", out.getvalue())
            self.assertEqual("inside\n", out.getvalue())
            print("after")
        self.assertEqual("inside\nafter\n", out.getvalue())

    def test_input_becomes_a_dialog(self):
        m = _RI()
        with patch.object(_RI, "ask", return_value="Ada") as ask:
            with m:
                self.assertEqual("Ada", input("Name? "))
        ask.assert_called_once_with("Name? ")

    def test_input_cancel_is_eof(self):
        m = _RI()
        with patch.object(_RI, "ask", side_effect=Cancelled):
            with m:
                with self.assertRaises(EOFError):
                    input("Name? ")

    def test_input_restored_after_with(self):
        import builtins

        original = builtins.input
        with _RI():
            self.assertIsNot(original, builtins.input)
        self.assertIs(original, builtins.input)

    def test_getpass_becomes_a_secret_dialog(self):
        import getpass

        from mininterface.tag import SecretTag

        original = getpass.getpass
        m = _RI()
        with patch.object(_RI, "ask", return_value="s3cret") as ask:
            with m:
                self.assertEqual("s3cret", getpass.getpass())
        ask.assert_called_once_with("Password: ", SecretTag)
        self.assertIs(original, getpass.getpass)

    def test_getpass_cancel_is_eof(self):
        import getpass

        with patch.object(_RI, "ask", side_effect=Cancelled):
            with _RI():
                with self.assertRaises(EOFError):
                    getpass.getpass("PIN: ")

    def test_getpass_not_imported_is_left_alone(self):
        """getpass is patched only when the program already imported it."""
        with patch.dict(sys.modules):
            sys.modules.pop("getpass", None)
            with _RI() as m:
                self.assertIsNone(m._getpass)
            self.assertNotIn("getpass", sys.modules)

    def test_streamed_tail_is_reprinted_after_ui_shutdown(self):
        """Lines the child never showed are replayed – after the UI shut down."""
        order = []
        out = io.StringIO()

        class Shutdown:
            def _shutdown_ui(self):
                order.append(("shutdown", out.getvalue()))

        with patch("sys.stdout", out):
            m = _RI()
            m._adaptor = Shutdown()
            with m:
                m._redirected.output_callback = lambda line: None
                print("shown")
                m._redirected.confirm_streamed()
                print("tail 1")
                print("tail 2", end="")
        self.assertEqual([("shutdown", "")], order)
        self.assertEqual("tail 1\ntail 2\n", out.getvalue())

    def test_failing_shutdown_does_not_lose_output(self):
        class Broken:
            def _shutdown_ui(self):
                raise RuntimeError("child already gone")

        out = io.StringIO()
        with patch("sys.stdout", out):
            m = _RI()
            m._adaptor = Broken()
            with m:
                print("kept")
        self.assertEqual("kept\n", out.getvalue())


class TestRedirectText(unittest.TestCase):
    def test_without_callback_buffers(self):
        r = RedirectText()
        r.write("a")
        r.write("b\n")
        self.assertEqual("ab\n", r.join())
        self.assertEqual("", r.join())
        self.assertFalse(r.isatty())
        r.flush()  # no-op, required by the sys.stdout protocol

    def test_callback_gets_whole_lines(self):
        lines = []
        r = RedirectText()
        r.output_callback = lines.append
        r.write("par")
        self.assertEqual([], lines)
        r.write("tial\nnext\nlast")
        self.assertEqual(["partial", "next"], lines)
        self.assertEqual(["partial", "next"], r.streamed_buffer)
        self.assertEqual("last", r._line_buffer)
        r.confirm_streamed()
        self.assertEqual([], r.streamed_buffer)


if __name__ == "__main__":
    unittest.main()
