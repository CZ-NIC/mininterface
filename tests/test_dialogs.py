import subprocess
import sys
import time
import unittest
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from mininterface import Mininterface, Tag
import mininterface.dialogs as dialogs

from shared import TestAbstract


@dataclass
class Env:
    name: str = "joe"
    count: int = 3


class TestDialogs(TestAbstract):
    """The static `mininterface.dialogs` shortcut."""

    def setUp(self):
        super().setUp()
        dialogs._m = None  # reset the cached singleton

    def tearDown(self):
        super().tearDown()
        dialogs._m = None

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_singleton(self):
        m1 = dialogs._get_interface()
        m2 = dialogs._get_interface()
        self.assertIs(m1, m2)
        # dialog functions reuse that very interface, never spawn a new one
        with patch.object(m1, "confirm", return_value=False) as mock:
            self.assertFalse(dialogs.confirm("OK?"))
        mock.assert_called_once()

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_env_override(self):
        self.assertIs(type(dialogs._get_interface()), Mininterface)

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_delegates(self):
        self.assertEqual(0, dialogs.ask("Number", int))
        self.assertTrue(dialogs.confirm("OK?"))
        self.assertFalse(dialogs.confirm("OK?", False))
        self.assertEqual({"count": 3}, dialogs.form({"count": 3}))
        self.assertEqual("b", dialogs.select(["a", "b"], default="b"))

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_alert_outputs(self):
        with self.assertOutputs("Alert text Hello"):
            dialogs.alert("Hello")

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_form_variants(self):
        with self.subTest("dataclass type"):
            self.assertEqual(Env(), dialogs.form(Env))
        with self.subTest("dataclass instance"):
            env = Env(name="ann")
            self.assertIs(env, dialogs.form(env))

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_form_without_argument_reuses_last_env(self):
        # form() edits the shared interface's env, which form(Env) replaced
        env = dialogs.form(Env)
        self.assertIs(env, dialogs.form())

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_select_variants(self):
        with self.subTest("multiple=True"):
            self.assertEqual([], dialogs.select(["a", "b"], multiple=True))
        with self.subTest("default is a list"):
            self.assertEqual(["a", "c"], dialogs.select(["a", "b", "c"], default=["a", "c"]))
        with self.subTest("options as a dict"):
            # the value is returned, not the label
            self.assertEqual(2, dialogs.select({"A": 1, "B": 2}, default=2))

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_select_without_default_exits(self):
        with self.assertRaises(SystemExit) as cm:
            dialogs.select(["a", "b"])
        self.assertIn("Must be one of", str(cm.exception))

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_ask_variants(self):
        with self.subTest("Path"):
            self.assertEqual(Path("."), dialogs.ask("Path", Path))
        with self.subTest("datetime"):
            self.assertIsInstance(dialogs.ask("Time", datetime), datetime)
        with self.subTest("validation"):
            # min does not run the validation, it returns the default
            validation = Mock(return_value="Invalid")
            self.assertEqual(0, dialogs.ask("Number", int, validation))
            validation.assert_not_called()

    @unittest.expectedFailure
    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_ask_tag_is_default(self):
        # The value of a Tag should act as the default (NOTE in Mininterface.ask). Currently returns 0.
        self.assertEqual(5, dialogs.ask("Number", Tag(5)))

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_timeout_returns_immediately(self):
        for name, call in (
            ("alert", lambda: dialogs.alert("Hello", timeout=1)),
            ("confirm", lambda: dialogs.confirm("OK?", timeout=1)),
        ):
            with self.subTest(name):
                start = time.monotonic()
                call()
                self.assertLess(time.monotonic() - start, 0.5)

    def test_top_level_access(self):
        import mininterface
        self.assertIn("dialogs", mininterface.__all__)
        # the lazy __getattr__ must resolve the submodule without recursing (regression)
        self.assertIs(mininterface.__getattr__("dialogs"), dialogs)
        # and the real-world fresh-import path: `import mininterface; mininterface.dialogs`
        out = subprocess.run(
            [sys.executable, "-c", "import mininterface; print(mininterface.dialogs.__name__)"],
            capture_output=True, text=True,
        )
        self.assertEqual("mininterface.dialogs", out.stdout.strip(), out.stderr)
