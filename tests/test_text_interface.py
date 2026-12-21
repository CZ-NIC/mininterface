"""Tests for the plain text interface (`mininterface._text_interface`).

Two layers are covered:

* `input_timeout` — the raw keystroke reader — is driven through a real
  pseudo-terminal (`pty`), so the cbreak/select/backspace/escape/countdown logic
  runs for real (POSIX only).
* `TextInterface` and `TextAdaptor` dialogs are driven through a fake terminal:
  stdin/stdout claim to be TTYs, but stdin has no file descriptor, so
  `input_timeout` falls back to `input()`, which we feed with scripted answers.
  This is deterministic whether the suite runs in a real terminal, under
  xvfb-run, or in CI.
"""

import io
import os
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated
from unittest.mock import patch

from mininterface import Tag
from mininterface._lib.run import run
from mininterface._text_interface import ReplInterface, TextInterface
from mininterface._text_interface.adaptor import Submit, TextAdaptor
from mininterface._text_interface.timeout import input_timeout
from mininterface.exceptions import Cancelled, InterfaceNotAvailable
from mininterface.facet import Image
from mininterface.settings import MininterfaceSettings, TextSettings
from mininterface.tag import SecretTag, SelectTag
from mininterface.tag.callback_tag import CallbackTag


# ---------------------------------------------------------------------------
# fake terminal
# ---------------------------------------------------------------------------


class _TtyOut(io.StringIO):
    def isatty(self):
        return True


class _TtyIn(io.StringIO):
    """Claims to be a TTY but has no fd, so input_timeout falls back to input()."""

    def isatty(self):
        return True

    def fileno(self):
        raise io.UnsupportedOperation("fake tty has no fileno")


class Terminal:
    """Scripted answers for input(); records the prompts and the printed output."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.out = _TtyOut()

    def input(self, prompt=""):
        self.prompts.append(prompt)
        self.out.write(prompt)
        if not self.answers:
            raise EOFError("no more scripted answers")
        a = self.answers.pop(0)
        if isinstance(a, BaseException) or (isinstance(a, type) and issubclass(a, BaseException)):
            raise a
        self.out.write(str(a) + "\n")
        return a

    @property
    def text(self):
        return self.out.getvalue()


@contextmanager
def terminal(*answers):
    term = Terminal(answers)
    with (
        patch("sys.stdin", _TtyIn()),
        patch("sys.stdout", term.out),
        patch("builtins.input", term.input),
    ):
        yield term


def plain(**kw):
    return TextInterface(settings=TextSettings(plain_menu=True, **kw))


# ---------------------------------------------------------------------------
# input_timeout over a real pty
# ---------------------------------------------------------------------------


@unittest.skipIf(sys.platform == "win32", "pty / termios are POSIX only")
class TestInputTimeoutPty(unittest.TestCase):
    """The raw keystroke reader, fed by a real pseudo-terminal."""

    def setUp(self):
        import pty

        self.master, slave = pty.openpty()
        self.stdin = os.fdopen(slave, "r")
        self.out = io.StringIO()
        self.threads: list[threading.Thread] = []

    def tearDown(self):
        # Keystroke threads must finish before the fds close: a new pty in the next
        # test would reuse the fd number and receive their leftover keys.
        for t in self.threads:
            t.join(5)
        self.stdin.close()
        os.close(self.master)

    def _type(self, keys: str, delay=0.03, start=0.15):
        """Type `keys` one by one from a background thread."""

        def _():
            time.sleep(start)
            for k in keys:
                os.write(self.master, k.encode())
                time.sleep(delay)

        t = threading.Thread(target=_, daemon=True)
        t.start()
        self.threads.append(t)
        return t

    def _read(self, prompt="P", **kw):
        with patch("sys.stdin", self.stdin), patch("sys.stdout", self.out):
            return input_timeout(prompt, **kw)

    def test_typed_line_with_backspace(self):
        """Characters are echoed, backspace erases the last one, Enter returns."""
        self._type("ab\x7fc\n")
        self.assertEqual("ac", self._read())
        self.assertEqual("P ab\b \bc\n", self.out.getvalue())

    def test_backspace_on_empty_input_is_ignored(self):
        self._type("\x7f\x7fx\n")
        self.assertEqual("x", self._read())

    def test_escape_cancels(self):
        self._type("ab\x1b")
        with self.assertRaises(Cancelled):
            self._read()

    def test_exit_on_keypress_returns_after_one_key(self):
        """`alert` uses this: any key dismisses, the rest stays unread."""
        self._type("qrs")
        self.assertEqual("q", self._read(exit_on_keypress=True))
        self.assertEqual("P q\n", self.out.getvalue())

    def test_timeout_expires_with_countdown_dots(self):
        start = time.time()
        self.assertEqual("", self._read("T", timeout=1))
        self.assertLess(time.time() - start, 2.5)
        out = self.out.getvalue()
        self.assertTrue(out.startswith("T (countdown 1 sec)"), out)
        self.assertTrue(out.endswith("\n"))

    def test_typing_stops_the_countdown(self):
        """Once the user starts typing, the timeout no longer applies:
        the line is kept even though Enter comes after the deadline."""
        self._type("hi", start=0.2)
        enter = threading.Timer(1.6, lambda: os.write(self.master, b"\n"))
        enter.start()
        self.threads.append(enter)
        try:
            self.assertEqual("hi", self._read("T", timeout=1))
        finally:
            enter.cancel()

    def test_terminal_settings_are_restored(self):
        """cbreak mode is undone, even after Escape."""
        import termios

        before = termios.tcgetattr(self.stdin.fileno())
        self._type("x\n")
        self._read()
        self.assertEqual(before, termios.tcgetattr(self.stdin.fileno()))

        self._type("\x1b")
        with self.assertRaises(Cancelled):
            self._read()
        self.assertEqual(before, termios.tcgetattr(self.stdin.fileno()))

    @unittest.expectedFailure
    def test_pasted_line_is_read_at_once(self):
        """BUG: pasting a whole line into a prompt stalls until more keys are pressed.

        input_timeout polls the *file descriptor* with select() but reads through the
        buffered `sys.stdin.read(1)`. A paste delivers "xyz\\n" in one chunk; the first
        read(1) pulls all of it into the TextIOWrapper buffer and returns "x", then
        select() reports the fd empty and the loop waits forever – only further
        keystrokes release the buffered characters one by one.
        (The same applies to fast typists or a terminal sending a burst.)"""
        # all at once, like a paste (after the prompt is up: tty.setcbreak flushes type-ahead)
        paste = threading.Timer(0.2, lambda: os.write(self.master, b"xyz\n"))
        paste.start()
        self.threads.append(paste)
        # If the bug is present, unblock the reader with single keystrokes (each one
        # wakes select() and releases one buffered char), so the test does not hang.
        done = threading.Event()

        def rescue():
            if done.wait(1.7):
                return
            while not done.is_set():
                os.write(self.master, b".")
                time.sleep(0.05)

        t = threading.Thread(target=rescue, daemon=True)
        t.start()
        self.threads.append(t)
        try:
            start = time.time()
            result = self._read()
            elapsed = time.time() - start
        finally:
            done.set()
        self.assertEqual("xyz", result)
        self.assertLess(elapsed, 1.0, "the pasted line stalled until other keys arrived")


class TestInputTimeoutFallback(unittest.TestCase):
    def test_stdin_without_fileno_falls_back_to_input(self):
        """Under IDE runners / pytest capture there is no fd: plain input() is used."""
        with terminal("answer") as term:
            self.assertEqual("answer", input_timeout("Question"))
        self.assertEqual(["Question "], term.prompts)

    @unittest.expectedFailure
    def test_fallback_prompt_is_printed_once(self):
        """BUG: when the fd cannot be put to cbreak mode (no fileno, a pipe, a dumb
        terminal), the prompt is printed twice: `input_timeout` prints it before trying
        termios, then the fallback `input(prompt + " ")` prints it again –
        "Choose: Choose: "."""
        out = io.StringIO()
        with patch("sys.stdin", _TtyIn()), patch("sys.stdout", out), patch("builtins.input", lambda p="": out.write(p) and "a"):
            input_timeout("Question")
        self.assertEqual("Question ", out.getvalue())


# ---------------------------------------------------------------------------
# TextInterface dialogs
# ---------------------------------------------------------------------------


class TestTextDialogs(unittest.TestCase):
    def test_ask_retries_until_type_matches(self):
        """An invalid int is refused with an explanation and asked again."""
        with terminal("abc", "4.5", "42") as term:
            m = plain()
            self.assertEqual(42, m.ask("Number", int))
        self.assertEqual(["Number: "] * 3, term.prompts)
        self.assertIn("Type must be int!", term.text)

    def test_ask_runs_validation(self):
        def even(tag: Tag):
            return tag.val % 2 == 0 or "Must be even"

        with terminal("3", "4") as term:
            self.assertEqual(4, plain().ask("Even", int, validation=even))
        self.assertIn("Must be even", term.text)
        self.assertEqual(2, len(term.prompts))

    def test_ask_eof_cancels(self):
        with terminal(EOFError):
            with self.assertRaises(Cancelled):
                plain().ask("Name")

    def test_ask_empty_prompt(self):
        with terminal("x") as term:
            self.assertEqual("x", plain().ask(""))
        self.assertEqual([" "], term.prompts)

    def test_ask_types(self):
        from datetime import date

        with terminal("3.5", "2024-02-29", "/tmp/x"):
            m = plain()
            self.assertEqual(3.5, m.ask("f", float))
            self.assertEqual(date(2024, 2, 29), m.ask("d", date))
            self.assertEqual(Path("/tmp/x"), m.ask("p", Path))

    def test_confirm_prompt_shows_default(self):
        with terminal("", "") as term:
            m = plain()
            self.assertTrue(m.confirm("Sure?"))
            self.assertFalse(m.confirm("Sure?", default=False))
        self.assertEqual(["Sure? [y]/n: ", "Sure? y/[n]: "], term.prompts)

    def test_confirm_accepts_words_case_insensitive(self):
        with terminal("YES", "No", "yes", "nO"):
            m = plain()
            self.assertTrue(m.confirm("a", default=False))
            self.assertFalse(m.confirm("a"))
            self.assertTrue(m.confirm("a", default=False))
            self.assertFalse(m.confirm("a"))

    def test_confirm_reasks_on_gibberish(self):
        with terminal("maybe", "perhaps", "n") as term:
            self.assertFalse(plain().confirm("Delete?"))
        self.assertEqual(3, len(term.prompts))

    def test_confirm_eof_cancels(self):
        with terminal(EOFError):
            with self.assertRaises(Cancelled):
                plain().confirm("Sure?")

    def test_alert_hit_any_key(self):
        with terminal("") as term:
            plain().alert("Done")
        self.assertEqual(["Done Hit any key. "], term.prompts)

    def test_select_by_number(self):
        with terminal("3") as term:
            self.assertEqual("c", plain().select(["a", "b", "c"], title="Pick one"))
        self.assertIn("Pick one", term.text)
        for line in ("[1] a", "[2] b", "[3] c"):
            self.assertIn(line, term.text)

    def test_select_tips_are_marked(self):
        with terminal("1") as term:
            plain().select(["a", "b"], tips=["b"])
        self.assertIn("b <--", term.text)

    def test_select_multiple(self):
        """Numbers can be separated by spaces or commas, duplicates collapse."""
        with terminal("3,1 1") as term:
            self.assertEqual(["a", "c"], plain().select(["a", "b", "c"], multiple=True))
        self.assertIn("numbers separated by a space", term.prompts[0])

    def test_select_multiple_invalid_token_reasks(self):
        with terminal("1 x", "2") as term:
            self.assertEqual(["b"], plain().select(["a", "b", "c"], multiple=True))
        self.assertIn("Not understood", term.text)

    def test_select_dict_options(self):
        with terminal("2"):
            self.assertEqual(20, plain().select({"ten": 10, "twenty": 20}))

    def test_select_ctrl_c_cancels(self):
        with terminal(KeyboardInterrupt):
            with self.assertRaises(Cancelled):
                plain().select(["a", "b"])

    def test_single_secret_field_is_asked_plainly(self):
        with terminal("hunter2") as term:
            out = plain().form({"password": SecretTag("")})
        self.assertEqual("hunter2", out["password"])
        self.assertEqual(["password: "], term.prompts)

    def test_secret_value_masked_in_menu(self):
        with terminal("") as term:
            plain().form({"password": SecretTag("hunter2"), "user": "me"})
        self.assertNotIn("hunter2", term.text)
        self.assertIn("password: •••••••\n", term.text)


def _no_tty(*a, **kw):
    raise OSError("no /dev/tty")


class TestTextNonInteractive(unittest.TestCase):
    def test_no_tty_raises_not_available(self):
        """Not a TTY and /dev/tty cannot be opened (cron) → the interface refuses."""
        with (
            patch("sys.stdin", io.StringIO()),
            patch("mininterface._text_interface.open", _no_tty, create=True),
        ):
            with self.assertRaises(InterfaceNotAvailable):
                TextInterface()

    def test_piped_program_reopens_the_terminal(self):
        """`echo x | program.py`: stdin is a pipe, so the interface reads /dev/tty instead.
        Inside `with`, stdin/stdout are swapped to the terminal and restored after."""
        opened = []

        def fake_open(path, mode="r", *a, **kw):
            opened.append((path, mode))
            return _TtyIn() if mode == "r" else _TtyOut()

        pipe_in, pipe_out = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdin", pipe_in),
            patch("sys.stdout", pipe_out),
            patch("mininterface._text_interface.open", fake_open, create=True),
        ):
            m = plain()
            self.assertEqual([("/dev/tty", "r"), ("/dev/tty", "w")], opened)
            with m:
                self.assertIsInstance(sys.stdin, _TtyIn)
                self.assertIsInstance(sys.stdout, _TtyOut)
                self.assertTrue(m.interactive)
            self.assertIs(pipe_in, sys.stdin)
            self.assertIs(pipe_out, sys.stdout)

    def test_dev_tty_that_is_not_a_tty_is_refused(self):
        with (
            patch("sys.stdin", io.StringIO()),
            patch("mininterface._text_interface.open", lambda *a, **kw: io.StringIO(), create=True),
        ):
            with self.assertRaises(InterfaceNotAvailable):
                TextInterface()

    def test_stdin_wrapper(self):
        from mininterface._text_interface import StdinTTYWrapper

        tty = _TtyIn()
        pipe = io.StringIO()
        with patch("sys.stdin", pipe), patch("mininterface._text_interface.open", lambda *a: tty, create=True):
            with StdinTTYWrapper() as stdin:
                self.assertIs(tty, stdin)
                self.assertIs(tty, sys.stdin)
            self.assertIs(pipe, sys.stdin)
        with patch("sys.stdin", pipe), patch("mininterface._text_interface.open", _no_tty, create=True):
            with StdinTTYWrapper() as stdin:
                self.assertIs(pipe, stdin)  # no terminal at all: keep the pipe

    def test_entered_context_is_interactive(self):
        """Inside `with`, the interface counts as interactive even without TTYs."""
        with terminal():
            m = plain()
        self.assertFalse(m.interactive)  # outside the fake terminal: StringIO stdout
        with patch("sys.stdin", _TtyIn()), patch("sys.stdout", _TtyOut()):
            self.assertTrue(m.interactive)
        m._entered = True
        self.assertTrue(m.interactive)


# ---------------------------------------------------------------------------
# forms
# ---------------------------------------------------------------------------


@dataclass
class Env:
    name: str = "Alice"
    """Your name"""
    age: int = 30
    happy: bool = False


@dataclass
class Validated:
    count: Annotated[int, Tag(validation=lambda t: t.val > 0 or "Must be positive")] = 0
    other: str = "x"


@dataclass
class Nested:
    title: str = "t"
    inner: Env = field(default_factory=Env)


class TestTextForm(unittest.TestCase):
    def _run(self, env, *answers, **kw):
        with terminal(*answers) as term:
            m = run(env, interface=TextInterface, settings=MininterfaceSettings(text=TextSettings(plain_menu=True)), args=[], **kw)
            m.form()
        return m, term

    def test_menu_lists_fields_with_values_and_descriptions(self):
        m, term = self._run(Env, "")
        self.assertIn("[0] ok", term.text)
        self.assertIn("[1] name: Alice | Your name", term.text)
        self.assertIn("[2] age: 30", term.text)
        self.assertIn("[3] happy: ×", term.text)
        self.assertIn("Choose (Enter = ok): ", term.prompts)

    def test_edit_dataclass_fields(self):
        m, term = self._run(Env, "1", "Bob", "2", "41", "3", "y", "ok")
        self.assertEqual(Env("Bob", 41, True), m.env)
        # the field description is printed before asking for the value
        self.assertIn("Your name", term.text)
        # values are refreshed in the menu shown after the edits
        self.assertIn("happy: ✓", term.text)

    def test_invalid_type_is_asked_again_in_place(self):
        m, term = self._run(Env, "2", "old", "50", "0")
        self.assertEqual(50, m.env.age)
        self.assertIn("Type must be int!", term.text)

    def test_failed_validation_marks_field_and_blocks_submit(self):
        """Submitting an invalid form re-opens the menu with the field starred."""
        with terminal("", "1", "5", "") as term:
            out = plain().form(Validated)
        self.assertEqual(5, out.count)
        self.assertIn("[1] * count:", term.text)
        self.assertIn("| Must be positive", term.text)
        self.assertIn("[1] count: 5", term.text)

    def test_run_asks_for_invalid_default_first(self):
        """run() itself refuses an invalid default and opens the form before returning."""
        m, term = self._run(Validated, "1", "3", "", "")
        self.assertEqual(3, m.env.count)
        self.assertIn("Must be positive", term.text)

    @unittest.expectedFailure
    def test_zero_is_not_shown_as_empty(self):
        """BUG: a numeric 0 is displayed as "(empty)" in the menu, because
        `_get_tag_val` uses `widgetize(...) or '(empty)'` and 0 is falsy.
        (Visible in the startup form of a dataclass with `count: int = 0`.)"""
        with terminal("") as term:
            plain().form({"count": 0, "other": "x"})
        self.assertIn("count: 0", term.text)

    def test_nested_dataclass_is_a_submenu(self):
        m, term = self._run(Nested, "2", "2", "18", "", "")
        self.assertEqual(18, m.env.inner.age)
        self.assertIn("inner... (3×)", term.text)

    def test_ctrl_c_in_field_returns_to_menu(self):
        """Ctrl+C while editing one field of many goes back to the menu, keeps the value."""
        with terminal("1", KeyboardInterrupt, "") as term:
            out = plain().form({"a": "orig", "b": 1})
        self.assertEqual("orig", out["a"])
        self.assertEqual(3, len(term.prompts))

    def test_ctrl_c_in_single_field_cancels(self):
        with terminal(KeyboardInterrupt):
            with self.assertRaises(Cancelled):
                plain().form({"a": "orig"})

    def test_eof_in_menu_cancels(self):
        with terminal(EOFError):
            with self.assertRaises(Cancelled):
                plain().form({"a": 1, "b": 2})

    def test_on_change_is_triggered(self):
        seen = []
        form = {"a": Tag(1, on_change=lambda t: seen.append(t.val)), "b": 2}
        with terminal("1", "7", ""):
            plain().form(form)
        self.assertEqual([7], seen)

    def test_select_field_in_form(self):
        with terminal("1", "2", "") as term:
            out = plain().form({"color": SelectTag("red", options=["red", "blue"]), "x": 1})
        self.assertEqual("blue", out["color"])
        self.assertIn("color: red", term.text)

    def test_multiple_select_in_form_shows_count(self):
        with terminal("1", "1 2", "") as term:
            out = plain().form({"s": SelectTag(options=["a", "b", "c"], multiple=True), "x": 1})
        self.assertEqual(["a", "b"], out["s"])
        self.assertIn("s: (3 options)", term.text)

    def test_callback_button_runs_callback(self):
        """Choosing a callback button submits the form and runs the callback with its tag."""
        calls = []

        def go(tag):
            calls.append(tag.label)

        with terminal("2") as term:
            out = plain().form({"x": 1, "Run": CallbackTag(go)})
        self.assertEqual(["Run"], calls)
        self.assertEqual(1, out["x"])
        self.assertIn("Run: (submit)", term.text)

    def test_title_is_printed(self):
        with terminal("") as term:
            plain().form({"a": 1, "b": 2}, title="My form")
        self.assertIn(">>> My form <<<", term.text)

    def test_newlines_in_values_do_not_break_menu_lines(self):
        with terminal("") as term:
            plain().form({"a": "line1\nline2", "b": 1})
        self.assertIn("a: line1 line2", term.text)

    def test_mnemonic_letter_shortcut(self):
        """A field with a mnemonic is chosen by its letter instead of a number."""
        with terminal("g", "y", "") as term:
            out = plain().form({"foo": False, "bar": Tag(False, mnemonic="g")})
        self.assertTrue(out["bar"])
        self.assertIn("[g] bar", term.text)
        self.assertIn("[1] foo", term.text)

    def test_mnemonic_over_number_true(self):
        with terminal("b", "y", "") as term:
            out = plain(mnemonic_over_number=True).form({"foo": False, "bar": False})
        self.assertTrue(out["bar"])
        self.assertIn("[f] foo", term.text)
        self.assertIn("[b] bar", term.text)

    def test_mnemonic_over_number_false(self):
        with terminal("") as term:
            plain(mnemonic_over_number=False).form({"foo": False, "bar": Tag(False, mnemonic="g")})
        self.assertNotIn("[g]", term.text)
        self.assertIn("[2] bar", term.text)

    def test_number_still_works_for_mnemonic_item(self):
        with terminal("2", "y", ""):
            out = plain().form({"foo": False, "bar": Tag(False, mnemonic="g")})
        self.assertTrue(out["bar"])


# ---------------------------------------------------------------------------
# the arrow-key TerminalMenu branch (simple-term-menu mocked)
# ---------------------------------------------------------------------------


class FakeMenu:
    """Stands in for simple_term_menu.TerminalMenu; returns scripted indices."""

    results: list = []
    calls: list = []

    def __init__(self, items, title=None, multi_select=False, **kwargs):
        FakeMenu.calls.append({"items": list(items), "title": title, "multi_select": multi_select, **kwargs})

    def show(self):
        r = FakeMenu.results.pop(0)
        if isinstance(r, BaseException) or (isinstance(r, type) and issubclass(r, BaseException)):
            raise r
        return r


class TestTerminalMenu(unittest.TestCase):
    def setUp(self):
        FakeMenu.results = []
        FakeMenu.calls = []
        p = patch("mininterface._text_interface.adaptor.TerminalMenu", FakeMenu)
        p.start()
        self.addCleanup(p.stop)

    def _adaptor(self) -> TextAdaptor:
        with terminal():
            return TextInterface()._adaptor

    def test_numbers_prepended_for_short_lists(self):
        FakeMenu.results = [1]
        self.assertEqual(1, self._adaptor()._choose(["a", "[x] b"]))
        self.assertEqual(["[1] a", "[x] b"], FakeMenu.calls[0]["items"])

    def test_long_list_uses_search_instead_of_numbers(self):
        items = [f"i{n}" for n in range(12)]
        FakeMenu.results = [11]
        self.assertEqual(11, self._adaptor()._choose(items))
        self.assertEqual(items, FakeMenu.calls[0]["items"])
        self.assertTrue(FakeMenu.calls[0]["show_search_hint"])

    def test_ok_item_is_prepended_and_offset(self):
        ad = self._adaptor()
        FakeMenu.results = [2, 0]
        self.assertEqual(1, ad._choose(["a", "b"], append_ok=True))
        self.assertEqual("ok", FakeMenu.calls[0]["items"][0])
        with self.assertRaises(Submit):
            ad._choose(["a", "b"], append_ok=True)

    def test_multiple(self):
        ad = self._adaptor()
        FakeMenu.results = [(0, 2), (1, 2), (0, 1)]
        self.assertEqual((0, 2), ad._choose(["a", "b", "c"], multiple=True))
        self.assertTrue(FakeMenu.calls[0]["multi_select"])
        self.assertEqual(["a", "b", "c"], FakeMenu.calls[0]["items"])  # no number prefixes
        self.assertEqual((0, 1), ad._choose(["a", "b", "c"], append_ok=True, multiple=True))
        with self.assertRaises(Submit):
            ad._choose(["a", "b", "c"], append_ok=True, multiple=True)

    def test_escape_cancels(self):
        FakeMenu.results = [None]
        with self.assertRaises(Cancelled):
            self._adaptor()._choose(["a"])

    def test_library_value_error_is_retried(self):
        FakeMenu.results = [ValueError, 0]
        self.assertEqual(0, self._adaptor()._choose(["a", "b"]))
        self.assertEqual(2, len(FakeMenu.calls))

    def test_pipe_is_escaped(self):
        FakeMenu.results = [0]
        self._adaptor()._choose(["a|b"])
        self.assertEqual(["[1] a\\|b"], FakeMenu.calls[0]["items"])

    def test_no_real_terminal_falls_back_to_plain_menu_for_good(self):
        """TerminalMenu raising NotImplementedError switches to the plain menu permanently."""
        ad = self._adaptor()
        FakeMenu.results = [NotImplementedError]
        with terminal("2", "1"):
            self.assertEqual(1, ad._choose(["a", "b"]))
            self.assertEqual(0, ad._choose(["a", "b"]))
        self.assertTrue(ad._plain_menu_fallback)
        self.assertEqual(1, len(FakeMenu.calls))

    def test_plain_menu_setting_bypasses_terminal_menu(self):
        with terminal("1"):
            self.assertEqual("a", plain().select(["a", "b"]))
        self.assertEqual([], FakeMenu.calls)

    def test_whole_form_through_menu(self):
        FakeMenu.results = [2, 0]  # pick "b" (index 2 with ok on top), then ok
        with terminal("7"):
            out = TextInterface().form({"a": 1, "b": 2})
        self.assertEqual({"a": 1, "b": 7}, out)


# ---------------------------------------------------------------------------
# facet
# ---------------------------------------------------------------------------


class TestTextFacet(unittest.TestCase):
    def test_set_title(self):
        with terminal() as term:
            plain().facet.set_title("Hello")
        self.assertEqual(">>> Hello <<<\n", term.text)

    def test_layout_elements(self):
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".txt") as f:
            f.write(b"x" * 2048)
            f.flush()
            with terminal() as term:
                plain().facet._layout(["plain text", Path(f.name), Image("pic.png"), 42])
        lines = term.text.splitlines()
        self.assertEqual("plain text", lines[0])
        self.assertTrue(lines[1].startswith(f"{f.name} / 2.0 kB / "), lines[1])
        self.assertEqual("Image: pic.png", lines[2])
        self.assertIn("Error in the layout", lines[3])

    @unittest.expectedFailure
    def test_layout_unknown_element_names_it(self):
        """BUG: the fallback message is missing its f-prefix, so it prints the literal
        '{el}' instead of the offending element."""
        with terminal() as term:
            plain().facet._layout([42])
        self.assertIn("42", term.text)


# ---------------------------------------------------------------------------
# ReplInterface
# ---------------------------------------------------------------------------


class TestReplInterface(unittest.TestCase):
    @unittest.expectedFailure
    def test_repl_interface_works(self):
        """BUG: ReplInterface is broken twice over.
        1. It cannot be instantiated: it lacks the `_adaptor: TextAdaptor` annotation,
           so `Mininterface.__init__` hits `KeyError: '_adaptor'`.
        2. Even then its `__getattr__` would never start the REPL: it is only consulted
           for names normal lookup does NOT find, so the real `ask`/`form`… bypass it
           and `breakpoint()` is never reached.
        The class is not reachable from the public API (dead code)."""
        with terminal("x"):
            m = ReplInterface(settings=TextSettings(plain_menu=True))
            with patch("builtins.breakpoint") as bp:
                m.ask("q")
        bp.assert_called_once()


if __name__ == "__main__":
    unittest.main()
