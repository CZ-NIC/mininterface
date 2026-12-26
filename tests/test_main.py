import io
import sys
import unittest
from unittest.mock import patch

from mininterface import Mininterface
from mininterface.__main__ import _utf8_stdout, main
from mininterface._lib.showcase import showcase
from mininterface.exceptions import Cancelled


class TestMain(unittest.TestCase):
    def test_redirected_stdout_is_utf8(self):
        """Windows: a redirected stdout in cp1252 must not fail on a non-ASCII dialog result."""
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="cp1252")
        with patch.object(sys, "stdout", stream):
            _utf8_stdout()
            print("čau")
            stream.flush()
        self.assertEqual("čau\n".encode(), buffer.getvalue().replace(b"\r\n", b"\n"))


@patch.dict("os.environ", {"MININTERFACE_INTERFACE": "min"})
class TestShowcase(unittest.TestCase):
    def test_cli_accepts_showcase_3(self):
        with (
            patch.object(sys, "argv", ["mininterface", "showcase", "3"]),
            patch("mininterface.__main__.showcase") as mock,
        ):
            main()
        mock.assert_called_once_with(3)

    def test_tour_opens_every_dialog(self):
        with (
            patch.object(Mininterface, "alert") as alert,
            patch.object(Mininterface, "ask", return_value="Ada") as ask,
            patch.object(Mininterface, "confirm", return_value=True) as confirm,
            patch.object(Mininterface, "select", return_value="Paris") as select,
            patch.object(
                Mininterface,
                "form",
                return_value={
                    "Lucky number": 7,
                    "Favourite colour": "blue",
                    "Newsletter": False,
                },
            ) as form,
        ):
            showcase(3)
        for dialog in (ask, confirm, select, form):
            dialog.assert_called_once()
        self.assertEqual(2, alert.call_count)
        self.assertEqual(
            "Welcome to the mininterface showcase!", alert.call_args_list[0].args[0]
        )
        summary = alert.call_args_list[1].args[0]
        for text in (
            "Ada",
            "like it",
            "Paris is right",
            "Lucky number: 7",
            "Favourite colour: blue",
            "Newsletter: no",
        ):
            self.assertIn(text, summary)

    def test_escape_on_the_summary_is_not_a_cancelled_tour(self):
        out = io.StringIO()
        with (
            patch.object(Mininterface, "alert", side_effect=[None, Cancelled]),
            patch.object(Mininterface, "ask", return_value="Ada"),
            patch.object(Mininterface, "select", return_value="Paris"),
            patch.object(sys, "stdout", out),
        ):
            showcase(3)
        self.assertNotIn("Tour cancelled", out.getvalue())

    def test_escape_ends_the_tour_cleanly(self):
        out = io.StringIO()
        with (
            patch.object(Mininterface, "alert") as alert,
            patch.object(Mininterface, "ask", return_value="Ada"),
            patch.object(Mininterface, "confirm", side_effect=Cancelled),
            patch.object(Mininterface, "select") as select,
            patch.object(sys, "stdout", out),
        ):
            showcase(3)  # no exception escapes
        select.assert_not_called()
        alert.assert_called_once()  # only the welcome, no summary
        self.assertIn("Tour cancelled", out.getvalue())


if __name__ == "__main__":
    unittest.main()
