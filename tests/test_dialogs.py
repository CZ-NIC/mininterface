from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import subprocess
import sys
from unittest import expectedFailure
from unittest.mock import Mock, patch

from mininterface import Mininterface, Tag
import mininterface.dialogs as dialogs

from shared import TestAbstract


@dataclass
class Settings:
    count: int = 3
    name: str = "sample"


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
    def test_form_dataclass(self):
        for form, expected in ((Settings, Settings()), (Settings(count=7), Settings(count=7))):
            with self.subTest(form=form):
                self.assertEqual(expected, dialogs.form(form))

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_form_without_argument_uses_shared_environment(self):
        self.assertEqual(Settings(), dialogs.form(Settings))
        self.assertEqual(Settings(), dialogs.form())

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_select_multiple_and_mapping_defaults(self):
        for options, kwargs, expected in (
            (["a", "b"], {"multiple": True}, []),
            (["a", "b", "c"], {"default": ["a", "c"]}, ["a", "c"]),
            ({"A": 1, "B": 2}, {"default": 2}, 2),
        ):
            with self.subTest(options=options, kwargs=kwargs):
                self.assertEqual(expected, dialogs.select(options, **kwargs))

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_select_without_default_exits(self):
        with self.assertRaises(SystemExit) as raised:
            dialogs.select(["a", "b"])
        self.assertIn("Must be one of", str(raised.exception))

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_ask_path_and_datetime(self):
        self.assertEqual(Path("."), dialogs.ask("Path", Path))
        self.assertIsInstance(dialogs.ask("Date", datetime), datetime)

    @expectedFailure
    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_ask_tag_value_is_used_as_default(self):
        # The minimal interface currently constructs a default from the type and ignores Tag.val.
        self.assertEqual(5, dialogs.ask("Number", Tag(5)))

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_ask_does_not_run_validation_on_min_interface(self):
        validate = Mock(return_value=False)
        self.assertEqual(0, dialogs.ask("Number", int, validation=validate))
        validate.assert_not_called()

    @patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
    def test_alert_and_confirm_accept_timeout_without_waiting(self):
        with patch("time.sleep") as sleep:
            with self.assertOutputs("Alert text Hello"):
                self.assertIsNone(dialogs.alert("Hello", timeout=1))
            self.assertFalse(dialogs.confirm("OK?", False, timeout=1))
        sleep.assert_not_called()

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
