"""End-to-end tests of the Textual (TUI) backend: parent ↔ child over real pipes.

Fully headless — Textual's run_test() Pilot, no display or tty needed.

Unlike tests/test_textual.py (which pokes the child app's internals), every test
here runs the **real parent** (`TextualInterface` → `TextualSubprocessAdaptor`,
calling `m.form()` / `m.confirm()` / … in a worker thread) wired by OS pipes to
the **real persistent child app** (its IPC worker thread included), which runs
in-process under a Pilot instead of in a spawned `python -c` subprocess. So the
whole path is exercised: `_safe_form` → pickled FORM → widget building → key
presses → RESULT/CALLBACK → parent-side validation → values in the original tags.

Run with:
    python -m unittest tests.test_textual_widgets -v
"""
import asyncio
import contextlib
import faulthandler
import os
import tempfile
import threading
import unittest
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Literal

from mininterface.exceptions import Cancelled
from mininterface.tag import PathTag, SecretTag, SelectTag, Tag
from mininterface.tag.callback_tag import CallbackTag

SIZE = (90, 40)
TIMEOUT = 10
WATCHDOG = int(os.environ.get("TEST_WATCHDOG", 60))  # seconds before a hung test dumps tracebacks and exits


class _FakeProcess:
    """Stands in for the child's Popen: 'running' until killed."""

    def __init__(self):
        self.alive = True

    def poll(self):
        return None if self.alive else 0

    def wait(self, timeout=None):
        self.alive = False
        return 0

    def kill(self):
        self.alive = False


class Color(Enum):
    RED = "red"
    GREEN = "green"
    BLUE = "blue"


class _Harness(unittest.IsolatedAsyncioTestCase):
    """Wires a real parent interface to an in-process child app."""

    async def asyncSetUp(self):
        # A deadlock (UI thread parked in a proxy round-trip, …) must fail loudly
        # with every thread's traceback instead of hanging the whole suite.
        faulthandler.dump_traceback_later(WATCHDOG, exit=True)
        from mininterface._lib.redirectable import Redirectable
        from mininterface._lib.subprocess_child_base import register_hooks, set_proxies_active
        from mininterface._mininterface import Mininterface
        from mininterface._textual_interface import subprocess_child as sc
        from mininterface._textual_interface.adaptor import TextualAdaptor
        from mininterface._textual_interface.interface import TextualInterface

        # --- parent ---------------------------------------------------------
        self.m = TextualInterface(need_atty=False)
        cmd_r, cmd_w = os.pipe()  # parent → child
        res_r, res_w = os.pipe()  # child → parent
        self._fds = [cmd_r, cmd_w, res_r, res_w]
        ad = self.m._adaptor
        ad._process = _FakeProcess()
        ad._write_fd, ad._read_fd = cmd_w, res_r
        # Behave like inside `with run() as m:` — the child persists between
        # dialogs instead of being torn down to release the terminal.
        self.m._always_shown = True

        # --- child (what run_child_main builds) -----------------------------
        class _ChildInterface(Redirectable, Mininterface):
            _adaptor: TextualAdaptor

        self.child_adaptor = TextualAdaptor(_ChildInterface(), None)
        self.app = sc._make_persistent_child_app_class()(self.child_adaptor, cmd_r, res_w)
        register_hooks(
            cmd_r, res_w,
            apply_form_update=lambda updates, title: sc._apply_form_update(updates, title, self.child_adaptor),
            append_output=self.app._append_output,
            shutdown=self.app._safe_exit,
        )
        set_proxies_active(True)

    async def asyncTearDown(self):
        faulthandler.cancel_dump_traceback_later()
        ad = self.m._adaptor
        ad._process = None  # keep the atexit _destroy from writing to closed pipes
        ad._read_fd = ad._write_fd = None
        for fd in self._fds:
            try:
                os.close(fd)
            except OSError:
                pass

    # ------------------------------------------------------------------ helpers

    @contextlib.asynccontextmanager
    async def session(self):
        """Run the child app under a Pilot; on exit stop its IPC worker cleanly
        (SHUTDOWN, as the parent's _destroy would) so the app quits at once."""
        from mininterface._lib.ipc_command import IpcCommand
        async with self.app.run_test(size=SIZE) as pilot:
            try:
                yield pilot
            finally:
                # Queue SHUTDOWN first, then release a worker that a test failing
                # mid-dialog left parked in _submitted.wait(): it answers, finds
                # SHUTDOWN as its next command (before any re-sent FORM) and exits.
                # (Never touch app._closing: it shadows Textual's MessagePump._closing,
                # and setting it makes the app drop every message, exit() included.)
                try:
                    self.m._adaptor._send(IpcCommand.SHUTDOWN)
                except (OSError, AssertionError):
                    pass
                self.app._submitted.set()
                # No pilot.pause() here: it never returns once the app has exited.
                for _ in range(40):
                    if not self.app.is_running:
                        break
                    await asyncio.sleep(0.05)

    def call(self, fn, *args, **kwargs):
        """Run a (blocking) parent dialog call in a daemon thread; returns a future
        holding (failed, value).

        Exceptions are boxed: Cancelled subclasses SystemExit, which asyncio would
        re-raise straight out of the event loop. A daemon thread (not to_thread)
        so a parent call left blocked on its pipe never stalls the loop shutdown."""
        loop = asyncio.get_running_loop()
        fut = loop.create_future()

        def settle(res):
            if not fut.done():
                fut.set_result(res)

        def run():
            try:
                res = (False, fn(*args, **kwargs))
            except BaseException as e:  # noqa: B902 — Cancelled is a SystemExit
                res = (True, e)
            try:
                loop.call_soon_threadsafe(settle, res)
            except RuntimeError:
                pass  # loop already closed

        threading.Thread(target=run, daemon=True).start()
        return fut

    async def wait_for(self, pilot, predicate, timeout=TIMEOUT, msg="condition not met"):
        """Pump the app until predicate() holds."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            try:
                if predicate():
                    return
            except Exception:
                pass
            await pilot.pause(0.05)
        self.fail(msg)

    async def result(self, pilot, task, timeout=TIMEOUT):
        """Wait for the parent call to finish while keeping the app pumping;
        return its value or re-raise its exception."""
        await self.wait_for(pilot, task.done, timeout, "parent dialog call did not return")
        failed, value = task.result()
        if failed:
            raise value
        return value

    def tag_widgets(self):
        from mininterface._textual_interface.widgets import TagWidget
        return [w for w in self.app.widgets if isinstance(w, TagWidget)]

    async def form_shown(self, pilot, n=None):
        """Wait until the form is rendered (and has n tag widgets, if given)."""
        from mininterface._textual_interface.form_contents import FormContents

        def ready():
            if not list(self.app.query(FormContents)):
                return False
            return n is None or len(self.tag_widgets()) == n
        await self.wait_for(pilot, ready, msg="form was not rendered")
        await pilot.pause(0.1)

    async def buttons_shown(self, pilot):
        from mininterface._textual_interface.button_contents import ButtonContents
        await self.wait_for(pilot, lambda: list(self.app.query(ButtonContents)), msg="buttons not rendered")
        await pilot.pause(0.1)

    def labels(self):
        from textual.widgets import Label
        return [str(lab.render()) for lab in self.app.query(Label)]

    def log_text(self):
        from textual.widgets import RichLog
        log = self.app.query_one("#output-log", RichLog)
        return "\n".join(line.text for line in log.lines)

    async def type_into(self, pilot, widget, text):
        """Set the value of an Input (or a composite widget's .input), as typing would.
        (Pilot key presses cost ~0.5 s each, so the value is set directly; one test
        below types for real.)"""
        inp = getattr(widget, "input", widget)
        inp.focus()
        inp.value = text
        await pilot.pause(0.05)


class TestFormValues(_Harness):
    """Values typed in the TUI come back typed and land in the parent's tags."""

    async def test_str_int_float_bool_round_trip(self):
        """Editing str/int/float/bool fields returns properly typed values."""
        from textual.widgets import Checkbox, Input
        form = {"name": "Alice", "age": 30, "ratio": 1.5, "agree": False}
        async with self.session() as pilot:
            task = self.call(self.m.form, form)
            await self.form_shown(pilot, 4)
            # widgets of the right kind, with the right types for numbers
            inputs = list(self.app.query(Input))
            self.assertEqual(["Alice", "30", "1.5"], [i.value for i in inputs])
            self.assertEqual(["text", "integer", "number"], [i.type for i in inputs])
            self.assertEqual(1, len(list(self.app.query(Checkbox))))

            name, age, ratio, agree = self.tag_widgets()
            await self.type_into(pilot, name, "Bob")
            await self.type_into(pilot, age, "42")
            await self.type_into(pilot, ratio, "2.25")
            agree.focus()
            await pilot.press("space")  # toggle the checkbox
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual({"name": "Bob", "age": 42, "ratio": 2.25, "agree": True}, out)



    async def test_typing_keys_edits_the_value(self):
        """Real key presses (not a value assignment) edit an Input; Enter submits."""
        async with self.session() as pilot:
            task = self.call(self.m.form, {"word": "ab"})
            await self.form_shown(pilot, 1)
            await pilot.press("end", "c", "d", "backspace", "e")
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual({"word": "abce"}, out)

    async def test_untouched_form_returns_defaults(self):
        """Submitting without edits returns the original values (and types)."""
        form = {"n": 5, "f": 0.5, "s": "x", "b": True, "p": Path("/tmp")}
        async with self.session() as pilot:
            task = self.call(self.m.form, dict(form))
            await self.form_shown(pilot, 5)
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual(form, out)

    async def test_invalid_int_is_refused_and_form_redisplayed(self):
        """A non-numeric value in an int field does not submit: the parent rejects
        it, the form comes back with the error text, a fixed value then passes."""
        async with self.session() as pilot:
            task = self.call(self.m.form, {"count": Tag(1, label="count")})
            await self.form_shown(pilot, 1)
            # an Input of type=integer refuses letters; bypass it as a paste could
            (w,) = self.tag_widgets()
            w.value = "1.5"
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: any("must be int" in t for t in self.labels()),
                                msg="error text not shown on the redisplayed form")
            self.assertFalse(task.done(), "invalid value must not submit")
            (w,) = self.tag_widgets()
            await self.type_into(pilot, w, "7")
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual({"count": 7}, out)

    async def test_datetime_and_date(self):
        """DatetimeTag has no dedicated Textual widget: it is edited as text and the
        parent converts the string back to datetime/date."""
        async with self.session() as pilot:
            task = self.call(self.m.form, {"when": datetime(2024, 1, 2, 3, 4), "day": date(2024, 1, 2)})
            await self.form_shown(pilot, 2)
            when, day = self.tag_widgets()
            self.assertEqual("2024-01-02 03:04:00", when.value)
            self.assertEqual("2024-01-02", day.value)
            await self.type_into(pilot, when, "2025-06-07 08:09:00")
            await self.type_into(pilot, day, "2025-12-24")
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual({"when": datetime(2025, 6, 7, 8, 9), "day": date(2025, 12, 24)}, out)

    async def test_nested_dataclass_renders_sections(self):
        """A nested dataclass renders a section header and its fields; edited
        values land in the right (nested) attributes."""

        @dataclass
        class Inner:
            depth: int = 2

        @dataclass
        class Outer:
            name: str = "top"
            inner: Inner = field(default_factory=Inner)

        async with self.session() as pilot:
            task = self.call(self.m.form, Outer)
            await self.form_shown(pilot, 2)
            self.assertTrue(any("=== inner ===" in t.lower() or "=== Inner ===" in t for t in self.labels()),
                            self.labels())
            name, depth = self.tag_widgets()
            await self.type_into(pilot, name, "changed")
            await self.type_into(pilot, depth, "9")
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual("changed", out.name)
        self.assertEqual(9, out.inner.depth)

    async def test_description_is_shown(self):
        """A tag description is rendered under its field."""
        async with self.session() as pilot:
            task = self.call(self.m.form, {"x": Tag(1, description="the help text")})
            await self.form_shown(pilot, 1)
            self.assertIn("the help text", self.labels())
            await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)


class TestSelect(_Harness):
    """SelectTag: radio buttons (single) and SelectionList (multiple)."""

    async def test_radio_keyboard_selection_returns_enum(self):
        """Moving in the RadioSet and pressing Enter selects an option (without
        submitting a multi-field form); the label maps back to the enum member."""
        from textual.widgets import RadioButton
        async with self.session() as pilot:
            task = self.call(self.m.form, {"color": Color.GREEN, "other": 1})
            await self.form_shown(pilot, 2)
            radios = list(self.app.query(RadioButton))
            self.assertEqual(3, len(radios))
            self.assertEqual([False, True, False], [r.value for r in radios])
            radioset = self.tag_widgets()[0]
            radioset.focus()
            while radioset._selected != 2:  # highlight BLUE
                await pilot.press("down")
            await pilot.press("enter")     # select it — must NOT submit yet
            await pilot.pause(0.1)
            self.assertFalse(task.done(), "Enter on an unselected radio must only select it")
            self.assertEqual([False, False, True], [r.value for r in radios])
            self.assertIs(radioset, self.app.focused)
            await pilot.press("enter")     # now selected → submits
            out = await self.result(pilot, task)
        self.assertEqual({"color": Color.BLUE, "other": 1}, out)

    @unittest.expectedFailure
    async def test_enter_keeps_preselected_radio(self):
        """BUG: Enter right away must submit the default, not the first option.

        Textual's RadioSet highlights its *first* button on mount, not the pressed
        one. MyRadioSet.on_key treats Enter on a highlighted-but-unpressed button as
        "select it", so `m.select(["one", "two", "three"], default="two")` followed
        by a plain Enter returns "one". MyRadioSet should start its highlight on
        the pressed button (e.g. `self._selected = self.pressed_index` on mount)."""
        async with self.session() as pilot:
            task = self.call(self.m.select, ["one", "two", "three"], default="two")
            await self.form_shown(pilot, 1)
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual("two", out)

    async def test_radio_click(self):
        """Clicking a radio button selects it."""
        from textual.widgets import RadioButton
        async with self.session() as pilot:
            task = self.call(self.m.form, {"choice": SelectTag("a", options=["a", "b", "c"])})
            await self.form_shown(pilot, 1)
            third = list(self.app.query(RadioButton))[2]
            await pilot.click(third)
            await pilot.pause(0.1)
            self.assertTrue(third.value)
            self.app.action_confirm()
            out = await self.result(pilot, task)
        self.assertEqual({"choice": "c"}, out)

    async def test_literal_dataclass_field(self):
        """A Literal field renders radios and returns the chosen literal.

        Enter on an unpressed radio only selects it, a second Enter submits. (In a
        flat one-field dict, see test_m_select_enter_selects_and_submits, the first
        Enter submits too: MyRadioSet.on_key compares against the first *top-level*
        form value, which for a dataclass form is the nested dict, not the tag.)"""

        @dataclass
        class Env:
            mode: Literal["fast", "slow", "auto"] = "slow"

        async with self.session() as pilot:
            task = self.call(self.m.form, Env)
            await self.form_shown(pilot, 1)
            (rs,) = self.tag_widgets()
            self.assertEqual("slow", rs.get_ui_value())
            rs.focus()
            while rs._selected != 2:  # highlight "auto"
                await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause(0.1)
            self.assertEqual("auto", rs.get_ui_value())
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual("auto", out.mode)

    async def test_m_select_enter_selects_and_submits(self):
        """In a one-field select, Enter on a highlighted option picks it and submits."""
        async with self.session() as pilot:
            task = self.call(self.m.select, ["one", "two", "three"], default="one")
            await self.form_shown(pilot, 1)
            (rs,) = self.tag_widgets()
            rs.focus()
            while rs._selected != 1:
                await pilot.press("down")
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual("two", out)

    async def test_multiple_select_selection_list(self):
        """multiple=True renders a SelectionList; toggling items returns real values."""
        from textual.widgets import SelectionList
        tag = SelectTag([Color.RED], options=Color, multiple=True)
        async with self.session() as pilot:
            task = self.call(self.m.form, {"colors": tag})
            await self.form_shown(pilot, 1)
            sl = self.app.query_one(SelectionList)
            self.assertEqual(3, sl.option_count)
            self.assertEqual(1, len(sl.selected))
            sl.focus()
            await pilot.press("down", "down", "space")  # toggle BLUE on
            await pilot.pause(0.1)
            self.assertEqual(2, len(sl.selected))
            self.app.action_confirm()
            out = await self.result(pilot, task)
        self.assertEqual([Color.RED, Color.BLUE], sorted(out["colors"], key=lambda c: c.value != "red"))

    async def test_m_select_single(self):
        """m.select() shows the options (default pressed) and returns the chosen one."""
        from textual.widgets import RadioButton
        async with self.session() as pilot:
            task = self.call(self.m.select, ["one", "two", "three"], default="two")
            await self.form_shown(pilot, 1)
            radios = list(self.app.query(RadioButton))
            self.assertEqual([False, True, False], [r.value for r in radios])
            await pilot.click(radios[2])
            await pilot.pause(0.1)
            self.app.action_confirm()
            out = await self.result(pilot, task)
        self.assertEqual("three", out)

    async def test_m_select_multiple(self):
        """m.select(multiple=True) returns a list of the selected options."""
        async with self.session() as pilot:
            task = self.call(self.m.select, ["one", "two", "three"], default=["one", "three"])
            await self.form_shown(pilot)
            self.app.action_confirm()
            out = await self.result(pilot, task)
        self.assertEqual(["one", "three"], out)


class TestSecretInput(_Harness):
    """SecretTag renders a masked Input with a visibility toggle."""

    async def test_masked_toggle_and_value(self):
        """Starts masked; the eye button unmasks and masks again; the edited value
        is returned; Enter inside the composite widget submits the form."""
        from textual.widgets import Button, Input
        async with self.session() as pilot:
            task = self.call(self.m.form, {"pwd": SecretTag("hunter2")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            inp = w.query_one(Input)
            self.assertTrue(inp.password, "secret must start masked")
            self.assertEqual("hunter2", inp.value)
            await pilot.click(w.query_one("#toggle_visibility", Button))
            await pilot.pause(0.1)
            self.assertFalse(inp.password, "toggle button must unmask")
            await pilot.click(w.query_one("#toggle_visibility", Button))
            await pilot.pause(0.1)
            self.assertTrue(inp.password)
            await self.type_into(pilot, w, "s3cret")
            await pilot.press("enter")  # Input.Submitted → TagWidgetWithInput submits
            out = await self.result(pilot, task)
        self.assertEqual({"pwd": "s3cret"}, out)

    @unittest.expectedFailure
    async def test_toggle_button_label_consistent(self):
        """BUG: the eye button shows a different icon for the same (masked) state.

        SecretInput creates the button as "👁" while masked, but
        action_toggle_visibility sets "🙈" if masked else "👁" — so after
        unmask + mask the masked field shows "🙈", and while unmasked it shows
        "👁", the same icon it had when masked at start."""
        from textual.widgets import Button
        async with self.session() as pilot:
            task = self.call(self.m.form, {"pwd": SecretTag("x")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            masked_label = str(w.button.label)
            btn = w.query_one("#toggle_visibility", Button)
            await pilot.click(btn)
            await pilot.pause(0.1)
            unmasked_label = str(w.button.label)
            await pilot.click(btn)
            await pilot.pause(0.1)
            remasked_label = str(w.button.label)
            await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)
        self.assertNotEqual(masked_label, unmasked_label)
        self.assertEqual(masked_label, remasked_label)

    async def test_toggle_shortcut(self):
        """The settings' toggle_widget key (F4) toggles the mask from the input."""
        from textual.widgets import Input
        async with self.session() as pilot:
            task = self.call(self.m.form, {"pwd": SecretTag("x")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            w.query_one(Input).focus()
            await pilot.press("f4")
            await pilot.pause(0.1)
            self.assertFalse(w.query_one(Input).password)
            await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)


class TestFilePicker(_Harness):
    """PathTag renders an Input plus a file browser."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        (self.dir / "alpha.txt").write_text("a")
        (self.dir / "beta.txt").write_text("b")
        (self.dir / "sub").mkdir()
        (self.dir / "sub" / "inner.txt").write_text("i")
        (self.dir / ".hidden").write_text("h")

    def tearDown(self):
        self._tmp.cleanup()

    def _tree_labels(self, browser):
        def walk(node):
            for ch in node.children:
                yield str(ch.label)
                yield from walk(ch)
        return list(walk(browser._tree.root))

    async def _open_browser(self, pilot, w):
        """Mount the browser as the '...' button does, minus its _focus_tree step,
        which auto-picks the first entry (see the expected-failure tests)."""
        from mininterface._textual_interface.file_picker_input import FileBrowser
        w.browser = FileBrowser(w.tag)
        w.browser.selected_paths = w.selected_paths.copy()
        await w.mount(w.browser)
        await pilot.pause(0.2)
        w.browser._tree.focus()
        await pilot.pause(0.05)
        return w.browser

    async def _click_open(self, pilot, w):
        """Open the browser for real, via the '...' button."""
        await pilot.click(w.button)
        await pilot.pause(0.4)

    async def test_typed_path_is_returned_as_path(self):
        async with self.session() as pilot:
            task = self.call(self.m.form, {"p": PathTag(self.dir / "alpha.txt")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            self.assertEqual(str(self.dir / "alpha.txt"), w.get_ui_value())
            await self.type_into(pilot, w, str(self.dir / "beta.txt"))
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual({"p": self.dir / "beta.txt"}, out)

    async def test_browser_lists_dir_and_picks_a_file(self):
        """The browser starts in the file's directory, lists dirs first and hides
        dotfiles; selecting a file writes it into the input and closes the browser."""
        from textual.widgets import Tree
        from mininterface._textual_interface.file_picker_input import FileBrowser
        async with self.session() as pilot:
            task = self.call(self.m.form, {"p": PathTag(self.dir / "alpha.txt")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            browser = await self._open_browser(pilot, w)
            self.assertEqual(self.dir, browser._start_path)
            labels = self._tree_labels(browser)
            self.assertEqual(["📁 sub", "📄 alpha.txt", "📄 beta.txt"], [lab for lab in labels if lab != "Loading..."])
            self.assertNotIn(".hidden", " ".join(labels))
            self.assertIn("Navigate with arrows", str(browser._status.render()))
            beta = next(n for n in browser._tree.root.children if str(n.label) == "📄 beta.txt")
            browser.on_tree_node_selected(Tree.NodeSelected(beta))
            await pilot.pause(0.2)
            self.assertEqual(str(self.dir / "beta.txt"), w.input.value)
            self.assertFalse(list(self.app.query(FileBrowser)), "single pick must close the browser")
            self.app.action_confirm()
            out = await self.result(pilot, task)
        self.assertEqual({"p": self.dir / "beta.txt"}, out)

    async def test_browser_selecting_dir_navigates_into_it(self):
        """In file mode, selecting a directory enters it (lazy-loads its children)."""
        from textual.widgets import Tree
        async with self.session() as pilot:
            task = self.call(self.m.form, {"p": PathTag(self.dir / "alpha.txt")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            browser = await self._open_browser(pilot, w)
            sub = browser._tree.root.children[0]
            browser.on_tree_node_selected(Tree.NodeSelected(sub))
            await pilot.pause(0.2)
            self.assertEqual(self.dir / "sub", browser._start_path)
            self.assertEqual(["📄 inner.txt"], [str(n.label) for n in sub.children])
            self.assertEqual(str(self.dir / "alpha.txt"), w.input.value, "entering a dir must not pick it")
            await pilot.press("escape")  # closes the browser
            await pilot.pause(0.1)
            await pilot.press("escape")  # cancels the form
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)

    @unittest.expectedFailure
    async def test_open_button_does_not_pick_first_file(self):
        """BUG: opening the browser with '...' silently picks the first entry.

        FilePickerInput._focus_tree calls Tree.select_node(first child), and
        select_node posts Tree.NodeSelected — the same message as a real pick. In a
        directory whose first entry is a file, that file is written into the input
        and the browser closes at once; the user never gets to choose. Moving the
        cursor (tree.move_cursor / cursor_line) instead of select_node avoids it."""
        from mininterface._textual_interface.file_picker_input import FileBrowser
        async with self.session() as pilot:
            task = self.call(self.m.form, {"p": PathTag(self.dir / "sub" / "inner.txt")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            (self.dir / "sub" / "another.txt").write_text("x")  # first entry: another.txt
            await self._click_open(pilot, w)
            still_open = bool(list(self.app.query(FileBrowser)))
            value = w.input.value
            await pilot.press("escape")
            await pilot.pause(0.1)
            if not task.done():
                await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)
        self.assertEqual(str(self.dir / "sub" / "inner.txt"), value)
        self.assertTrue(still_open)

    @unittest.expectedFailure
    async def test_open_button_does_not_enter_first_dir(self):
        """BUG: same root cause in file mode when the first entry is a directory:
        opening the browser navigates into it (header/start path change)."""
        async with self.session() as pilot:
            task = self.call(self.m.form, {"p": PathTag(self.dir / "alpha.txt")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            await self._click_open(pilot, w)
            start = w.browser._start_path
            await pilot.press("escape")
            await pilot.pause(0.1)
            if not task.done():
                await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)
        self.assertEqual(self.dir, start)

    @unittest.expectedFailure
    async def test_open_button_dir_mode_does_not_pick_first_dir(self):
        """BUG: same root cause with is_dir=True: opening the browser picks the
        first subdirectory into the input and removes the browser — while
        FilePickerInput.browser still references it, so the next '...' press
        only "closes" the stale browser and a third press is needed to reopen."""
        async with self.session() as pilot:
            task = self.call(self.m.form, {"d": PathTag(self.dir, is_dir=True)})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            await self._click_open(pilot, w)
            value = w.input.value
            await pilot.press("escape")
            await pilot.pause(0.1)
            if not task.done():
                await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)
        self.assertEqual(str(self.dir), value)

    async def test_browser_keyboard_quick_search_and_enter(self):
        """Typing a prefix in the tree jumps to the matching entry; Enter picks it."""
        async with self.session() as pilot:
            task = self.call(self.m.form, {"p": PathTag(self.dir / "alpha.txt")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            browser = await self._open_browser(pilot, w)
            await pilot.press("b")
            await pilot.pause(0.1)
            self.assertEqual("📄 beta.txt", str(browser._tree.cursor_node.label))
            self.assertIn("Searching: b", str(browser._status.render()))
            await pilot.press("enter")
            await pilot.pause(0.2)
            self.assertEqual(str(self.dir / "beta.txt"), w.input.value)
            await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)

    async def test_browser_parent_dir_and_toggle_close(self):
        """Backspace goes to the parent directory; the '...' button closes it again."""
        from mininterface._textual_interface.file_picker_input import FileBrowser
        async with self.session() as pilot:
            task = self.call(self.m.form, {"p": PathTag(self.dir / "sub" / "inner.txt")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            browser = await self._open_browser(pilot, w)
            self.assertEqual(self.dir / "sub", browser._start_path)
            await pilot.press("backspace")
            await pilot.pause(0.1)
            self.assertEqual(self.dir, browser._start_path)
            self.assertIn(str(self.dir), str(browser._header.render()))
            self.assertIn("📁 sub", [str(n.label) for n in browser._tree.root.children])
            await pilot.click(w.button)  # pressing '...' again closes it
            await pilot.pause(0.2)
            self.assertFalse(list(self.app.query(FileBrowser)))
            self.assertIsNone(w.browser)
            await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)

    async def test_f4_opens_browser(self):
        """The toggle_widget key (F4) opens the browser from the focused input."""
        from mininterface._textual_interface.file_picker_input import FileBrowser
        async with self.session() as pilot:
            task = self.call(self.m.form, {"p": PathTag(self.dir / "alpha.txt")})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            w.input.focus()
            await pilot.press("f4")
            await self.wait_for(pilot, lambda: list(self.app.query(FileBrowser)), msg="F4 did not open the browser")
            await pilot.press("escape")
            await pilot.pause(0.1)
            if not task.done():
                await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)

    async def test_dir_mode_lists_only_directories(self):
        """is_dir=True hides files and picking a directory returns it."""
        from textual.widgets import Tree
        async with self.session() as pilot:
            task = self.call(self.m.form, {"d": PathTag(self.dir, is_dir=True)})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            browser = await self._open_browser(pilot, w)
            top = [str(n.label) for n in browser._tree.root.children]
            self.assertEqual(["📁 sub"], top)
            browser.on_tree_node_selected(Tree.NodeSelected(browser._tree.root.children[0]))
            await pilot.pause(0.2)
            self.assertEqual(str(self.dir / "sub"), w.input.value)
            self.app.action_confirm()
            out = await self.result(pilot, task)
        self.assertEqual({"d": self.dir / "sub"}, out)

    async def test_multiple_paths(self):
        """multiple=True: each picked file is accumulated into a list."""
        from textual.widgets import Tree
        async with self.session() as pilot:
            task = self.call(self.m.form, {"ps": PathTag([self.dir / "alpha.txt"], multiple=True)})
            await self.form_shown(pilot, 1)
            (w,) = self.tag_widgets()
            self.assertEqual([self.dir / "alpha.txt"], w.selected_paths)
            browser = await self._open_browser(pilot, w)
            beta = next(n for n in browser._tree.root.children if str(n.label) == "📄 beta.txt")
            browser.on_tree_node_selected(Tree.NodeSelected(beta))
            await pilot.pause(0.1)
            self.assertIn("Selected 2 items", str(browser._status.render()))
            self.app.action_confirm()
            out = await self.result(pilot, task)
        self.assertEqual({"ps": [self.dir / "alpha.txt", self.dir / "beta.txt"]}, out)


class TestCallbacks(_Harness):
    """on_change, live validation and button callbacks round-trip to the parent."""

    async def test_on_change_updates_another_field(self):
        """Leaving a field fires its on_change in the parent; the values that
        callback changed are pushed back into the child's widgets."""
        seen = []
        b = Tag(0, label="b")

        def on_change(tag):
            seen.append(tag.val)
            b.val = tag.val * 10

        form = {"a": Tag(1, label="a", on_change=on_change), "b": b}
        async with self.session() as pilot:
            task = self.call(self.m.form, form)
            await self.form_shown(pilot, 2)
            wa, wb = self.tag_widgets()
            await self.type_into(pilot, wa, "4")
            wb.focus()  # blur a → on_change round-trip
            await self.wait_for(pilot, lambda: wb.value == "40", msg="on_change update not applied in the UI")
            self.assertEqual([4], seen)
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual({"a": 4, "b": 40}, out)

    async def test_on_change_checkbox_and_set_title(self):
        """A checkbox change fires on_change; facet.set_title from it renames the window."""
        def on_change(tag):
            self.m.facet.set_title(f"agree={tag.val}")

        async with self.session() as pilot:
            task = self.call(self.m.form, {"agree": Tag(False, on_change=on_change)}, "Start")
            await self.form_shown(pilot, 1)
            self.assertEqual("Start", self.app.title)
            (w,) = self.tag_widgets()
            w.focus()
            await pilot.press("space")
            await self.wait_for(pilot, lambda: self.app.title == "agree=True", msg="title not updated")
            await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)

    async def test_on_change_radio_updates_checkbox(self):
        """Clicking a radio fires on_change with the real (enum) value in the
        parent; a checkbox it toggles is updated in the child."""
        from textual.widgets import Checkbox, RadioButton
        flag = Tag(False, label="is blue")
        received = []

        def on_change(tag):
            received.append(tag.val)
            flag.val = tag.val is Color.BLUE

        form = {"color": Tag(Color.RED, on_change=on_change), "flag": flag}
        async with self.session() as pilot:
            task = self.call(self.m.form, form)
            await self.form_shown(pilot, 2)
            box = self.app.query_one(Checkbox)
            self.assertFalse(box.value)
            await pilot.click(list(self.app.query(RadioButton))[2])
            await self.wait_for(pilot, lambda: box.value is True, msg="checkbox not updated by on_change")
            self.assertEqual([Color.BLUE], received)
            self.app.action_confirm()
            out = await self.result(pilot, task)
        self.assertEqual({"color": Color.BLUE, "flag": True}, out)

    async def test_live_validation_runs_in_parent(self):
        """On blur, the parent's validator runs (the child holds only a proxy)."""
        calls = []

        def validation(tag):
            calls.append(tag.val)
            return tag.val > 0 or "must be positive"

        async with self.session() as pilot:
            task = self.call(self.m.form, {"n": Tag(1, validation=validation), "other": 0})
            await self.form_shown(pilot, 2)
            wn, wo = self.tag_widgets()
            await self.type_into(pilot, wn, "-3")
            wo.focus()
            await self.wait_for(pilot, lambda: -3 in calls, msg="validator not called live")
            # submit is blocked by the same validator, the error is shown
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: any("must be positive" in t for t in self.labels()),
                                msg="validation error not shown")
            self.assertFalse(task.done())
            wn, wo = self.tag_widgets()
            await self.type_into(pilot, wn, "5")
            await pilot.press("enter")
            out = await self.result(pilot, task)
        self.assertEqual(5, out["n"])

    async def test_button_runs_callback(self):
        """A callable in the form renders a button; pressing it runs the parent
        function and ends the dialog."""
        from textual.widgets import Button
        ran = []

        def do_it():
            ran.append(True)

        async with self.session() as pilot:
            task = self.call(self.m.form, {"name": "x", "Do it": do_it})
            await self.form_shown(pilot)
            buttons = [b for b in self.app.query(Button) if str(b.label) == "Do it"]
            self.assertEqual(1, len(buttons))
            await pilot.click(buttons[0])
            await self.result(pilot, task)
        self.assertEqual([True], ran)

    async def test_button_blocked_by_invalid_field(self):
        """A button press is a submit: an invalid field blocks the callback and the
        form comes back; after fixing it the callback runs."""
        from mininterface.validators import not_empty
        from textual.widgets import Button
        ran = []

        async with self.session() as pilot:
            task = self.call(self.m.form, {"req": Tag("", validation=not_empty),
                                           "Go": CallbackTag(lambda tag: ran.append(tag.label))})
            await self.form_shown(pilot)
            btn = next(b for b in self.app.query(Button) if str(b.label) == "Go")
            await pilot.click(btn)
            await self.wait_for(pilot, lambda: any("*" in t for t in self.labels()) or
                                any("Fill" in t or "empty" in t.lower() for t in self.labels()),
                                msg="required-field error not shown")
            self.assertEqual([], ran)
            self.assertFalse(task.done())
            req = self.tag_widgets()[0]
            await self.type_into(pilot, req, "filled")
            btn = next(b for b in self.app.query(Button) if str(b.label) == "Go")
            await pilot.click(btn)
            await self.result(pilot, task)
        self.assertEqual(["Go"], ran)  # CallbackTag passes itself to the callback


class TestButtons(_Harness):
    """confirm / alert dialogs (ButtonContents) and the timeout countdown."""

    def button_labels(self):
        from textual.widgets import Button
        return [str(b.label) for b in self.app.query(Button)]

    async def test_confirm_keys(self):
        """'n' presses No, 'y' presses Yes; the question is shown."""
        async with self.session() as pilot:
            task = self.call(self.m.confirm, "Really?")
            await self.buttons_shown(pilot)
            self.assertIn("Really?", self.labels())
            self.assertEqual(["Yes", "No"], self.button_labels())
            await pilot.press("n")
            self.assertFalse(await self.result(pilot, task))

            task = self.call(self.m.confirm, "Again?", False)
            await self.buttons_shown(pilot)
            await pilot.press("y")
            self.assertTrue(await self.result(pilot, task))

    async def test_confirm_default_focus_and_arrows(self):
        """default=False focuses No; arrows move focus; Enter presses focused."""
        async with self.session() as pilot:
            task = self.call(self.m.confirm, "Q", False)
            await self.buttons_shown(pilot)
            self.assertEqual("No", str(self.app.focused.label))
            await pilot.press("left")
            self.assertEqual("Yes", str(self.app.focused.label))
            await pilot.press("right", "right")  # wraps around
            self.assertEqual("Yes", str(self.app.focused.label))
            await pilot.press("enter")
            self.assertTrue(await self.result(pilot, task))

    async def test_confirm_escape_cancels(self):
        """Escape on a confirm raises Cancelled in the parent; the app survives."""
        async with self.session() as pilot:
            task = self.call(self.m.confirm, "Q")
            await self.buttons_shown(pilot)
            await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)
            task = self.call(self.m.confirm, "Q2")
            await self.buttons_shown(pilot)
            await pilot.press("enter")
            self.assertTrue(await self.result(pilot, task))

    async def test_alert(self):
        """alert shows the text with a single Ok button."""
        async with self.session() as pilot:
            task = self.call(self.m.alert, "Hello there")
            await self.buttons_shown(pilot)
            self.assertIn("Hello there", self.labels())
            self.assertEqual(["Ok"], self.button_labels())
            await pilot.press("enter")
            await self.result(pilot, task)

    async def test_timeout_counts_down_and_auto_submits(self):
        """With timeout, the focused button shows a countdown and presses itself."""
        async with self.session() as pilot:
            task = self.call(self.m.confirm, "Auto?", False, timeout=2)
            await self.buttons_shown(pilot)
            self.assertEqual("No (2)", str(self.app.focused.label))
            await self.wait_for(pilot, lambda: str(self.app.focused.label) == "No (1)", timeout=3,
                                msg="countdown did not tick")
            self.assertFalse(await self.result(pilot, task, timeout=4))

    async def test_timeout_cancelled_by_moving_focus(self):
        """Moving focus away stops the countdown and restores the label."""
        async with self.session() as pilot:
            task = self.call(self.m.confirm, "Auto?", True, timeout=1)
            await self.buttons_shown(pilot)
            await pilot.press("right")  # blur Yes → cancel the countdown
            await pilot.pause(0.1)
            self.assertEqual(["Yes", "No"], self.button_labels())
            await pilot.pause(1.5)
            self.assertFalse(task.done(), "a cancelled countdown must not auto-submit")
            await pilot.press("enter")  # No is focused
            self.assertFalse(await self.result(pilot, task))


class TestSessionFlow(_Harness):
    """Persistent-app behaviour across dialogs: output, layout, cancel, errors."""

    async def test_output_and_clear_output(self):
        """Streamed program output shows in the log; facet._clear() empties it."""
        async with self.session() as pilot:
            await pilot.pause(0.2)
            self.m._adaptor._send_output("line one")
            self.m._adaptor._send_output("line two")
            await self.wait_for(pilot, lambda: "line two" in self.log_text(), msg="output not shown")
            self.assertIn("line one", self.log_text())
            self.m.facet._clear()
            await self.wait_for(pilot, lambda: self.log_text().strip() == "", msg="CLEAR_OUTPUT did not clear")

    async def test_layout_text_and_path(self):
        """facet._layout() elements (text, file info) are rendered above the form."""
        with tempfile.NamedTemporaryFile(suffix=".bin") as f:
            f.write(b"x" * 2048)
            f.flush()
            async with self.session() as pilot:
                self.m.facet._layout(["Some intro text", Path(f.name)])
                task = self.call(self.m.form, {"x": 1})
                await self.form_shown(pilot, 1)
                labels = self.labels()
                self.assertIn("Some intro text", labels)
                info = next(t for t in labels if t.startswith(f.name))
                self.assertIn("2.0 kB", info)
                await pilot.press("enter")
                await self.result(pilot, task)

    async def test_layout_with_confirm(self):
        """A layout set before confirm() is shown in the button dialog too."""
        async with self.session() as pilot:
            self.m.facet._layout(["Layout before confirm"])
            task = self.call(self.m.confirm, "Q")
            await self.buttons_shown(pilot)
            self.assertIn("Layout before confirm", self.labels())
            await pilot.press("enter")
            await self.result(pilot, task)

    async def test_missing_layout_file_raises_original_error(self):
        """A dialog that fails to build in the child re-raises the original
        exception in the parent; the app stays usable for the next dialog."""
        async with self.session() as pilot:
            self.m.facet._layout([Path("/nonexistent/file.png")])
            task = self.call(self.m.form, {"x": 1})
            with self.assertRaises(FileNotFoundError):
                await self.result(pilot, task)
            task = self.call(self.m.form, {"y": 2})
            await self.form_shown(pilot, 1)
            await pilot.press("enter")
            self.assertEqual({"y": 2}, await self.result(pilot, task))

    async def test_cancel_then_next_dialog_reuses_app(self):
        """Esc raises Cancelled; a following dialog renders in the same app."""
        async with self.session() as pilot:
            task = self.call(self.m.form, {"a": 1})
            await self.form_shown(pilot, 1)
            await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)
            task = self.call(self.m.form, {"b": "x", "c": "y"})
            await self.form_shown(pilot, 2)
            self.assertEqual(["b", "c"], [w.tag.label for w in self.tag_widgets()])
            await pilot.press("enter")
            self.assertEqual({"b": "x", "c": "y"}, await self.result(pilot, task))

    async def test_up_down_navigation_wraps(self):
        """Arrow keys move focus between fields and wrap around."""
        async with self.session() as pilot:
            task = self.call(self.m.form, {"a": "1", "b": "2", "c": "3"})
            await self.form_shown(pilot, 3)
            a, b, c = self.tag_widgets()
            self.assertIs(a, self.app.focused)
            await pilot.press("down")
            self.assertIs(b, self.app.focused)
            await pilot.press("down", "down")
            self.assertIs(a, self.app.focused)
            await pilot.press("up")
            self.assertIs(c, self.app.focused)
            await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)

    async def test_letter_jumps_to_checkbox(self):
        """From a non-text widget, a letter jumps to the next field with that initial."""
        async with self.session() as pilot:
            task = self.call(self.m.form, {"alpha": True, "beta": False, "gamma": True})
            await self.form_shown(pilot, 3)
            alpha, beta, gamma = self.tag_widgets()
            alpha.focus()
            await pilot.press("g")
            self.assertIs(gamma, self.app.focused)
            await pilot.press("b")
            self.assertIs(beta, self.app.focused)
            await pilot.press("escape")
            with self.assertRaises(Cancelled):
                await self.result(pilot, task)

    async def test_ask(self):
        """m.ask() with an int annotation returns an int."""
        async with self.session() as pilot:
            task = self.call(self.m.ask, "How many?", int)
            await self.form_shown(pilot, 1)
            self.assertIn("How many?", self.labels())
            await self.type_into(pilot, self.tag_widgets()[0], "12")
            await pilot.press("enter")
            self.assertEqual(12, await self.result(pilot, task))


if __name__ == "__main__":
    unittest.main()
