"""Tk GUI against the REAL child process (`python -c …`), driven by real X key events.

tests/test_gui_e2e.py keeps the child in-process to inspect widgets; this module
keeps the process boundary instead — the child imports, unpickles and renders on
its own, exactly as in production — and acts like a user through `xdotool`
(focus the window, type, press keys). The answers are checked in the parent.

Requires a display and xdotool:
    xvfb-run -a python3 -m unittest tests/test_gui_process.py
"""
import os
import shutil
import subprocess
import threading
import time
import unittest
import uuid

from mininterface import Cancelled, Tag

TIMEOUT = 15


def _has_display():
    if not os.environ.get("DISPLAY"):
        return False
    try:
        import tkinter

        tkinter.Tk().destroy()
        return True
    except Exception:
        return False


HAS_DISPLAY = _has_display()


def _xdo(*args: str) -> str:
    return subprocess.run(["xdotool", *args], capture_output=True, text=True, timeout=10).stdout.strip()


@unittest.skipUnless(HAS_DISPLAY and shutil.which("xdotool"), "needs a display (xvfb-run -a) and xdotool")
class TestGuiRealProcess(unittest.TestCase):
    def setUp(self):
        from mininterface.interfaces import get_interface

        # A unique title so xdotool finds exactly our window.
        self.title = f"mininterface-test-{uuid.uuid4().hex[:8]}"
        self.m = get_interface("gui", title=self.title)
        self.addCleanup(self.m._adaptor._destroy)

    # ----------------------------------------------------------- helpers

    def window(self) -> str:
        """Wait for our window to be shown and give it the keyboard focus
        (Xvfb has no window manager to do that)."""
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            ids = _xdo("search", "--onlyvisible", "--name", self.title).split()
            if ids:
                wid = ids[-1]
                _xdo("windowfocus", "--sync", wid)
                time.sleep(0.3)  # let Tk move the focus to the dialog's widget
                return wid
            time.sleep(0.05)
        raise AssertionError("The GUI window did not appear")

    def key(self, *keys: str):
        self.window()
        _xdo("key", "--delay", "50", *keys)

    def type(self, text: str):
        self.window()
        _xdo("type", "--delay", "30", text)

    def dialog(self, fn, *actions):
        """Run fn (a blocking dialog call) on a thread, perform the actions
        (callables) while it waits, return its result / raise its exception."""
        box = {}

        def run():
            try:
                box["value"] = fn()
            except BaseException as e:
                box["error"] = e

        t = threading.Thread(target=run, daemon=True)
        t.start()
        for action in actions:
            action()
        t.join(TIMEOUT)
        if t.is_alive():
            # unblock the parent before failing
            _xdo("key", "Escape")
            t.join(3)
            raise AssertionError("The dialog did not return")
        if "error" in box:
            raise box["error"]
        return box["value"]

    def wait_hidden(self):
        """Between dialogs the child withdraws its window."""
        deadline = time.monotonic() + TIMEOUT
        while _xdo("search", "--onlyvisible", "--name", self.title) and time.monotonic() < deadline:
            time.sleep(0.05)

    # ----------------------------------------------------------- tests

    def test_enter_submits_defaults(self):
        res = self.dialog(lambda: self.m.form({"name": "Alice", "num": 7}), lambda: self.key("Return"))
        self.assertEqual({"name": "Alice", "num": 7}, res)

    def test_typed_text_reaches_the_program(self):
        """The first field has the focus; clear it and type a new value."""

        def act():
            self.key("End", "shift+Home", "BackSpace")
            self.type("Bob")
            self.key("Return")

        res = self.dialog(lambda: self.m.form({"name": "Alice"}), act)
        self.assertEqual({"name": "Bob"}, res)

    def test_int_field_converted(self):
        def act():
            self.key("End", "shift+Home", "BackSpace")
            self.type("123")
            self.key("Return")

        res = self.dialog(lambda: self.m.ask("Number", int), act)
        self.assertEqual(123, res)

    def test_escape_cancels_and_same_child_serves_next_dialog(self):
        pid = self.m._adaptor._process.pid
        with self.assertRaises(Cancelled):
            self.dialog(lambda: self.m.form({"a": 1}), lambda: self.key("Escape"))
        self.wait_hidden()
        res = self.dialog(lambda: self.m.form({"b": 2}), lambda: self.key("Return"))
        self.assertEqual({"b": 2}, res)
        self.assertEqual(pid, self.m._adaptor._process.pid, "no respawn after a cancel")
        self.assertIsNone(self.m._adaptor._process.poll())

    def test_confirm_default_button_answers_enter(self):
        self.assertTrue(self.dialog(lambda: self.m.confirm("Sure?"), lambda: self.key("Return")))
        self.wait_hidden()
        self.assertFalse(self.dialog(lambda: self.m.confirm("Sure?", default=False), lambda: self.key("Return")))

    def test_tab_moves_to_other_button(self):
        """Tab from the focused Yes to No, then Space presses No."""
        res = self.dialog(lambda: self.m.confirm("Sure?"), lambda: self.key("Tab", "space"))
        self.assertFalse(res)

    def test_validation_failure_then_fix(self):
        """A rejected value re-opens the form in the same window; fixing it submits."""

        def act():
            self.key("End", "shift+Home", "BackSpace")
            self.type("3")
            self.key("Return")
            time.sleep(0.5)  # the parent re-sends the form
            self.key("End", "shift+Home", "BackSpace")
            self.type("4")
            self.key("Return")

        res = self.dialog(
            lambda: self.m.form({"even": Tag(2, validation=lambda t: t.val % 2 == 0 or "odd")}), act
        )
        self.assertEqual({"even": 4}, res)

    def test_numeric_validator_invalid_text_tab_and_submit_then_fix(self):
        from dataclasses import dataclass
        from typing import Annotated

        @dataclass
        class Env:
            number: Annotated[int, Tag(validation=lambda t: t.val < 10)] = 1
            decimal: Annotated[float, Tag(validation=lambda t: t.val >= 0)] = 1.25

        env = Env()
        pid = self.m._adaptor._process.pid

        def replace(text):
            self.key("End", "shift+Home", "BackSpace")
            self.type(text)

        def act():
            replace("abc")
            self.key("Tab")
            replace("1.2.3")
            self.key("Return")
            time.sleep(0.5)  # wait for the validation retry
            self.assertEqual((1, 1.25), (env.number, env.decimal))
            replace("4")
            self.key("Tab")
            replace("2.5")
            self.key("Return")

        result = self.dialog(lambda: self.m.form(env), act)
        self.assertIs(result, env)
        self.assertEqual((4, 2.5), (env.number, env.decimal))
        self.assertEqual((int, float), tuple(map(type, vars(env).values())))
        self.assertEqual(pid, self.m._adaptor._process.pid)
        self.assertIsNone(self.m._adaptor._process.poll())

    def test_on_change_update_survives_submit(self):
        """on_change (a lambda — never pickled, it runs in the parent) sets another
        field; the child applies it to its widget, so the submitted form carries it."""
        form = {}

        def mirror(tag):
            form["mirror"].val = f"got {tag.val}"

        form.update({"source": Tag("a", on_change=mirror), "mirror": Tag("")})

        def act():
            self.key("End", "shift+Home", "BackSpace")
            self.type("xyz")
            self.key("Tab")  # FocusOut fires on_change
            time.sleep(0.5)
            self.key("Return")

        res = self.dialog(lambda: self.m.form(form), act)
        self.assertEqual("xyz", res["source"].val if isinstance(res["source"], Tag) else res["source"])
        self.assertEqual("got xyz", res["mirror"].val if isinstance(res["mirror"], Tag) else res["mirror"])

    def test_with_block_keeps_child_then_releases_it(self):
        """Inside `with` the same child serves every dialog; leaving the block ends it."""
        with self.m:
            pid = self.m._adaptor._process.pid
            print("streamed line")
            self.assertEqual({"a": 1}, self.dialog(lambda: self.m.form({"a": 1}), lambda: self.key("Return")))
            self.assertTrue(self.dialog(lambda: self.m.confirm("again?"), lambda: self.key("Return")))
            self.assertEqual(pid, self.m._adaptor._process.pid)
            proc = self.m._adaptor._process
        self.assertIsNone(self.m._adaptor._process)
        proc.wait(5)
        self.assertEqual(0, proc.returncode, "the child exits cleanly on SHUTDOWN")


if __name__ == "__main__":
    unittest.main()
