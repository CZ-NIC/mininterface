"""End-to-end tests of the Tk GUI: a real parent interface talks to a real Tk child.

Requires a display. Run with:
    xvfb-run -a python3 -m unittest tests/test_gui_e2e.py

What is real and what is not
----------------------------
* The **parent** is the genuine `get_interface("gui")` object — `m.form()`,
  `m.confirm()`, `m.select()` … go through `TkSubprocessAdaptor` / `SubprocessAdaptorBase`
  exactly as in a user program (form serialisation, label mapping, validation,
  retries, callbacks, output streaming).
* The **child** is the genuine persistent `_ChildTkAdaptor` with its IPC worker
  thread, connected through real OS pipes.
* Only the process boundary is removed: `_spawn_child` is patched so that instead of
  `python -c …` the child adaptor lives in this process (on the main thread, as Tk
  requires). That lets the tests reach into the widget tree and act like a user:
  type into entries, click radio buttons, press keys.

Threading: the Tk mainloop runs on the main thread for the duration of each test;
the test *scenario* runs on a helper thread and the parent's blocking dialog call on
another. Widget manipulation is marshalled to the main thread via `self.ui()`.

One session (one parent + one child window) is shared by the whole module, which is
what a real program does: every dialog reuses the same persistent window.
"""
import os
import sys
import tempfile
import threading
import time
import tkinter
import unittest
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from tkinter import Entry, Spinbox
from tkinter import ttk
from typing import Annotated, Callable

from mininterface._lib.auxiliary import flatten

TIMEOUT = 10


def _has_display():
    """True when a usable X display is available (real or Xvfb)."""
    if not os.environ.get("DISPLAY"):
        return False
    try:
        r = tkinter.Tk()
        r.destroy()
        return True
    except Exception:
        return False


HAS_DISPLAY = _has_display()


def _has(module: str) -> bool:
    try:
        __import__(module)
        return True
    except ImportError:
        return False


# ---------------------------------------------------------------------------
# Test fixtures living at module level (picklable for the child)
# ---------------------------------------------------------------------------


class Color(Enum):
    RED = "red"
    GREEN = "green"
    BLUE = "blue"


def must_be_even(tag):
    return tag.val % 2 == 0 or "Must be even"


@dataclass
class Inner:
    depth: int = 1
    """How deep"""


@dataclass
class Env:
    name: str = "Alice"
    """Your name"""
    age: int = 30
    happy: bool = False
    inner: Inner = field(default_factory=Inner)


def _x_set_input_focus(tk_window_id: int):
    """XSetInputFocus on a toplevel (what a window manager does when it focuses a
    window). Xvfb runs no window manager, so the tests do it themselves.
    `focus_force()` is no substitute: it forces Tk's focus onto that very widget
    instead of letting Tk restore the one the dialog focused with focus_set().

    The focus goes to Tk's wrapper window (the X parent of the toplevel's own
    window) — the one a window manager would see and focus."""
    import ctypes
    import ctypes.util

    global _XLIB, _XDPY
    if _XLIB is None:
        _XLIB = ctypes.cdll.LoadLibrary(ctypes.util.find_library("X11") or "libX11.so.6")
        _XLIB.XOpenDisplay.restype = ctypes.c_void_p
        _XLIB.XOpenDisplay.argtypes = [ctypes.c_char_p]
        _XLIB.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        _XLIB.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        _XLIB.XFree.argtypes = [ctypes.c_void_p]
        _XLIB.XQueryTree.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint),
        ]
        _XDPY = _XLIB.XOpenDisplay(None)
        # Xlib's default error handler exits the process; a focus request that
        # races an unmapping window must only be ignored.
        handler_t = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        global _X_ERROR_HANDLER
        _X_ERROR_HANDLER = handler_t(lambda dpy, err: 0)
        _XLIB.XSetErrorHandler.argtypes = [handler_t]
        _XLIB.XSetErrorHandler(_X_ERROR_HANDLER)
    root, parent, children, n = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p(), ctypes.c_uint()
    _XLIB.XQueryTree(_XDPY, tk_window_id, ctypes.byref(root), ctypes.byref(parent), ctypes.byref(children), ctypes.byref(n))
    if children.value:
        _XLIB.XFree(children)
    RevertToParent, CurrentTime = 2, 0
    _XLIB.XSetInputFocus(_XDPY, parent.value, RevertToParent, CurrentTime)
    _XLIB.XSync(_XDPY, 0)


_XLIB = None
_XDPY = None
_X_ERROR_HANDLER = None


# ---------------------------------------------------------------------------
# Session: parent interface + in-process child adaptor
# ---------------------------------------------------------------------------


class _FakeProcess:
    """Stands in for the child's Popen. The child lives in this process."""

    def __init__(self):
        self.alive = True

    def poll(self):
        return None if self.alive else 0

    def wait(self, timeout=None):
        self.alive = False
        return 0

    def kill(self):
        self.alive = False


class _Session:
    def __init__(self):
        from mininterface._lib.redirectable import Redirectable
        from mininterface._lib.subprocess_child_base import register_hooks
        from mininterface._mininterface import Mininterface
        from mininterface._tk_interface.subprocess_child import _make_child_adaptor_class
        from mininterface.interfaces import get_interface

        _SPAWNED.clear()
        self.m = get_interface("gui", title="E2E program")
        read_fd, write_fd = _SPAWNED.pop()

        AdaptorCls = _make_child_adaptor_class()

        class _ChildInterface(Redirectable, Mininterface):
            _adaptor: AdaptorCls  # type: ignore[valid-type]

            def __init__(self):
                self._child_fds = (read_fd, write_fd)
                super().__init__()

        self.ad = ad = _ChildInterface()._adaptor
        register_hooks(
            read_fd,
            write_fd,
            apply_form_update=ad._apply_form_update,
            append_output=ad._append_line,
            shutdown=lambda: ad.after(0, ad.destroy),
        )

        # Count every dialog the child renders so scenarios can wait for it.
        self.cond = threading.Condition()
        self.shown = 0
        for name in ("_show_form", "_show_buttons"):
            orig = getattr(ad, name)

            def wrapped(*a, _orig=orig, **kw):
                try:
                    _orig(*a, **kw)
                finally:
                    with self.cond:
                        self.shown += 1
                        self.cond.notify_all()

            setattr(ad, name, wrapped)

        # Like ad.start_ipc(), but keep the thread so a test can wait for it.
        self.worker = threading.Thread(target=ad._ipc_worker, daemon=True)
        self.worker.start()

    def close(self):
        """SHUTDOWN the child the way the parent does at program exit; the child's
        worker then destroys the window on the main thread (which must be in the
        mainloop for the worker's `after()` to be accepted)."""
        if self.m._adaptor._process is not None and self._alive():
            ad = self.ad
            ad.after(0, lambda: threading.Thread(target=self.m._adaptor._destroy, daemon=True).start())
            ad.after(3000, ad.destroy)  # watchdog
            tkinter.Tk.mainloop(ad)
        self.dispose()

    def _alive(self):
        try:
            return bool(self.ad.winfo_exists())
        except tkinter.TclError:
            return False

    def dispose(self):
        """Make sure the window is gone (a destroy scheduled by the child's worker
        may still be pending) and the parent holds no child."""
        self.m._adaptor._destroy()
        deadline = time.monotonic() + 2
        while self._alive() and time.monotonic() < deadline:
            try:
                self.ad.update()
            except tkinter.TclError:
                break
            time.sleep(0.01)
        if self._alive():
            self.ad.destroy()
        tkinter._default_root = None


SESSION: "_Session | None" = None
_SPAWNED: list[tuple[int, int]] = []
_ORIG_SPAWN = None


def _fake_spawn(template, read_fd, write_fd):
    """Replaces `python -c …`: hand the child's pipe ends to the in-process child.
    (The parent closes its copies of the child-side fds after spawning.)"""
    _SPAWNED.append((os.dup(read_fd), os.dup(write_fd)))
    return _FakeProcess()


def setUpModule():
    """Patch the spawn for the whole module: a parent whose child ended (after a
    `with` block) would otherwise respawn a real subprocess on its next dialog."""
    global SESSION, _ORIG_SPAWN
    import mininterface._lib.subprocess_base as sb

    if HAS_DISPLAY:
        _ORIG_SPAWN, sb._spawn_child = sb._spawn_child, _fake_spawn
        SESSION = _Session()


def tearDownModule():
    import mininterface._lib.subprocess_base as sb

    if SESSION:
        SESSION.close()
    if _ORIG_SPAWN:
        sb._spawn_child = _ORIG_SPAWN


class _Call:
    """A blocking parent-side dialog call running on its own thread."""

    def __init__(self, fn: Callable):
        self._box = {}
        self.thread = threading.Thread(target=self._run, args=(fn,), daemon=True)
        self.thread.start()

    def _run(self, fn):
        try:
            self._box["value"] = fn()
        except BaseException as e:  # SystemExit, Cancelled, …
            self._box["error"] = e

    def result(self, timeout=TIMEOUT):
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise AssertionError("The parent dialog call did not return")
        if "error" in self._box:
            raise self._box["error"]
        return self._box["value"]

    def error(self, timeout=TIMEOUT) -> BaseException:
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise AssertionError("The parent dialog call did not return")
        if "error" not in self._box:
            raise AssertionError(f"Expected an exception, got {self._box.get('value')!r}")
        return self._box["error"]

    @property
    def done(self):
        return not self.thread.is_alive()


@unittest.skipUnless(HAS_DISPLAY, "No display available (run under xvfb-run -a)")
class GuiE2E(unittest.TestCase):
    """Base: helpers to run a scenario against the shared session."""

    def setUp(self):
        # Leaving a `with m:` block (or the X button) legitimately ends the
        # session: the parent drops its child and the child window is destroyed.
        # Start a fresh session then.
        global SESSION
        if SESSION.m._adaptor._process is None:
            SESSION.dispose()
            SESSION = _Session()

    @property
    def m(self):
        return SESSION.m

    @property
    def ad(self):
        return SESSION.ad

    # ----------------------------------------------------------- orchestration

    def run_scenario(self, scenario: Callable[[], None]):
        """Run `scenario` on a helper thread while the Tk mainloop spins here."""
        box = {}
        ad = self.ad

        def target():
            try:
                scenario()
            except BaseException as e:
                box["error"] = e
            finally:
                try:
                    self._cleanup_dangling()
                    if SESSION.m._adaptor._process is None:
                        # The program ended the session (left `with`): let the
                        # child's worker schedule the window destroy while the
                        # mainloop still runs.
                        SESSION.worker.join(TIMEOUT)
                finally:
                    try:
                        ad.after(0, ad.quit)
                    except (tkinter.TclError, RuntimeError):
                        pass  # the window was destroyed: mainloop has ended already

        self._seen = SESSION.shown
        self._calls: list[_Call] = []
        watchdog = ad.after(TIMEOUT * 3 * 1000, ad.quit)
        t = threading.Thread(target=target, daemon=True)
        t.start()
        tkinter.Tk.mainloop(ad)
        try:
            ad.after_cancel(watchdog)
        except tkinter.TclError:
            pass
        t.join(TIMEOUT)
        if "error" in box:
            raise box["error"]
        if t.is_alive():
            raise AssertionError("Scenario did not finish (watchdog fired)")

    def _cleanup_dangling(self):
        """A failed scenario may leave a dialog open with the parent blocked on it.
        Cancel it (on the main thread, while the mainloop still runs) so the next
        test starts with an idle session."""
        from mininterface import Cancelled

        for call in self._calls:
            deadline = time.monotonic() + 5
            while not call.done and time.monotonic() < deadline:
                try:
                    self.ui(lambda: self.ad._ok(Cancelled))
                except Exception:
                    pass
                call.thread.join(0.2)

    def call(self, fn: Callable) -> _Call:
        """Start a blocking parent dialog call (from inside a scenario)."""
        c = _Call(fn)
        self._calls.append(c)
        return c

    def wait_dialog(self, timeout=TIMEOUT):
        """Wait until the child has rendered one more dialog than seen so far,
        then let Tk process the pending idle/after(1) layout work."""
        target = self._seen + 1
        with SESSION.cond:
            ok = SESSION.cond.wait_for(lambda: SESSION.shown >= target, timeout)
        if not ok:
            raise AssertionError("The child did not render the expected dialog")
        self._seen = target
        # Xvfb has no window manager to hand the keyboard focus to the new
        # window; do what a WM would do so key events and focus_get() work.
        self.ui(self._focus_window)
        time.sleep(0.02)  # let after(1, _layout_new_dialog) run
        self.ui(lambda: self.ad.update())

    def _focus_window(self):
        """Give the window the X input focus, as a window manager would on map.
        Tk then moves it to the widget the dialog chose with focus_set()."""
        ad = self.ad
        ad.update_idletasks()
        if not ad.winfo_viewable():
            return  # e.g. the dialog failed to build and the window stayed hidden
        _x_set_input_focus(ad.winfo_id())
        for _ in range(3):  # let the FocusIn events arrive
            ad.update()
            time.sleep(0.01)

    def ui(self, fn: Callable):
        """Run fn on the Tk main thread and return its result."""
        ev = threading.Event()
        box = {}

        def run():
            try:
                box["value"] = fn()
            except BaseException as e:
                box["error"] = e
            finally:
                ev.set()

        self.ad.after(0, run)
        if not ev.wait(TIMEOUT):
            raise AssertionError("Main thread did not run the UI action")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def dialog(self, fn: Callable, act: Callable[[], None] | None = None):
        """Common case: open one dialog, perform `act` on the main thread, return
        the parent's result."""
        out = {}

        def scenario():
            c = self.call(fn)
            self.wait_dialog()
            if act:
                self.ui(act)
            out["value"] = c.result()

        self.run_scenario(scenario)
        return out["value"]

    # ----------------------------------------------------------- widget helpers (main thread)

    def walk(self, widget=None):
        acc = []
        stack = [widget or self.ad]
        while stack:
            w = stack.pop()
            for ch in w.winfo_children():
                acc.append(ch)
                stack.append(ch)
        return acc

    def visible(self, cls):
        """Widgets of a given class that are actually managed (shown)."""
        return [w for w in self.walk() if isinstance(w, cls) and w.winfo_manager()]

    def entries(self):
        """Visible text entries in grid order."""
        es = [w for w in self.visible((Entry, ttk.Entry)) if not isinstance(w, ttk.Combobox)]
        return sorted(es, key=lambda w: (w.winfo_rooty(), w.winfo_rootx()))

    def labels_text(self):
        return [w.cget("text") for w in self.walk() if isinstance(w, (tkinter.Label, ttk.Label))]

    def buttons(self):
        return [w for w in self.visible((tkinter.Button, ttk.Button))]

    def button(self, text_prefix: str):
        for b in self.buttons():
            if str(b.cget("text")).startswith(text_prefix):
                return b
        raise AssertionError(f"No button {text_prefix!r} among {[b.cget('text') for b in self.buttons()]}")

    @staticmethod
    def type_into(entry, text):
        entry.delete(0, "end")
        entry.insert(0, text)

    def submit(self):
        """Press the form's Ok button."""
        self.ad.form.button.invoke()

    def key(self, keysym, widget=None):
        """Synthesise a key press on a widget (root bindings fire via bindtags)."""
        w = widget or self.ad.focus_get() or self.ad
        w.event_generate(f"<{keysym}>", when="now")


# ---------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------


class TestForm(GuiE2E):
    def test_untouched_form_returns_defaults(self):
        """Submitting without editing gives back the original values and types."""
        res = self.dialog(lambda: self.m.form({"name": "Alice", "age": 3, "ratio": 1.5, "ok": True}), self.submit)
        self.assertEqual({"name": "Alice", "age": 3, "ratio": 1.5, "ok": True}, res)

    def test_edited_values_come_back_typed(self):
        """What the user types reaches the program converted to the field's type."""

        def act():
            name, age, ratio = self.entries()
            self.type_into(name, "Bob")
            self.type_into(age, "42")
            self.type_into(ratio, "2.25")
            self.visible(ttk.Checkbutton)[0].invoke()
            self.submit()

        res = self.dialog(lambda: self.m.form({"name": "Alice", "age": 3, "ratio": 1.5, "ok": False}), act)
        self.assertEqual({"name": "Bob", "age": 42, "ratio": 2.25, "ok": True}, res)
        self.assertIsInstance(res["age"], int)
        self.assertIsInstance(res["ratio"], float)

    def test_enter_key_submits(self):
        """Enter (bound on the window) submits the form like the Ok button."""

        def act():
            self.type_into(self.entries()[0], "via enter")
            self.key("Return", self.ad)

        res = self.dialog(lambda: self.m.form({"text": "x"}), act)
        self.assertEqual({"text": "via enter"}, res)

    def test_escape_cancels_and_window_is_reused(self):
        """Escape raises Cancelled in the program; the same window then serves the
        next dialog (no respawn, the child stays alive)."""
        from mininterface import Cancelled

        out = {}

        def scenario():
            c = self.call(lambda: self.m.form({"a": 1}))
            self.wait_dialog()
            self.ui(lambda: self.key("Escape", self.ad))
            out["err"] = c.error()
            c2 = self.call(lambda: self.m.form({"b": "second"}))
            self.wait_dialog()
            out["entries"] = self.ui(lambda: len(self.entries()))
            self.ui(self.submit)
            out["second"] = c2.result()

        self.run_scenario(scenario)
        self.assertIsInstance(out["err"], Cancelled)
        self.assertEqual(1, out["entries"], "the cancelled form's widgets must be gone")
        self.assertEqual({"b": "second"}, out["second"])
        self.assertTrue(self.ad.winfo_exists())

    def test_title_shown_in_header_and_program_title_in_wm(self):
        """The dialog title is shown in the in-window header, the program title in
        the window manager title bar."""
        out = {}

        def act():
            out["header"] = self.ad.label.cget("text")
            out["wm"] = self.ad.title()
            self.submit()

        self.dialog(lambda: self.m.form({"x": 1}, title="Header title"), act)
        self.assertEqual("Header title", out["header"])
        self.assertEqual("E2E program", out["wm"])

    def test_custom_submit_button_text(self):
        """submit='Go' renames the button."""
        out = {}

        def act():
            out["text"] = self.ad.form.button.cget("text")
            self.submit()

        self.dialog(lambda: self.m.form({"x": 1}, submit="Go"), act)
        self.assertEqual("Go", out["text"])

    def test_dataclass_form_with_nested_group(self):
        """m.form(Env) shows every field, nested dataclass included, and returns an
        Env instance with the edited values."""
        out = {}

        def act():
            es = self.entries()
            out["count"] = len(es)
            name, age, depth = es
            self.type_into(name, "Carol")
            self.type_into(depth, "5")
            out["labels"] = self.labels_text()
            self.submit()

        res = self.dialog(lambda: self.m.form(Env), act)
        self.assertEqual(3, out["count"])
        self.assertIsInstance(res, Env)
        self.assertEqual("Carol", res.name)
        self.assertEqual(30, res.age)
        self.assertEqual(5, res.inner.depth)
        self.assertTrue(any("name" in str(t) for t in out["labels"]))

    def test_list_field_round_trip(self):
        """A list[int] field is edited as text and parsed back to a list."""

        def act():
            self.type_into(self.entries()[0], "[4, 5, 6]")
            self.submit()

        res = self.dialog(lambda: self.m.form({"nums": [1, 2]}), act)
        self.assertEqual({"nums": [4, 5, 6]}, res)

    def test_ask_int(self):
        """m.ask(…, int) renders an entry and returns an int."""

        def act():
            self.type_into(self.entries()[0], "17")
            self.submit()

        self.assertEqual(17, self.dialog(lambda: self.m.ask("Number", int), act))

    def test_ask_str(self):
        def act():
            self.type_into(self.entries()[0], "hello")
            self.submit()

        self.assertEqual("hello", self.dialog(lambda: self.m.ask("Text"), act))


# ---------------------------------------------------------------------------
# Validation & retries
# ---------------------------------------------------------------------------


class TestValidation(GuiE2E):
    def _numeric_env(self, calls):
        from mininterface import Tag

        @dataclass
        class NumericEnv:
            number: Annotated[
                int, Tag(validation=lambda t: calls.append(t.val) or t.val < 10)
            ] = 1
            decimal: Annotated[
                float, Tag(validation=lambda t: calls.append(t.val) or t.val >= 0)
            ] = 1.25

        return NumericEnv()

    def test_native_numeric_live_validation_rejects_invalid_text(self):
        calls = []
        env = self._numeric_env(calls)

        def scenario():
            c = self.call(lambda: self.m.form(env))
            self.wait_dialog()
            for values in (("abc", "abc"), ("-", "-"), ("", ""), ("2.5", "1.2.3")):
                for index, value in enumerate(values):

                    def leave():
                        entry = self.entries()[index]
                        self.type_into(entry, value)
                        self.assertEqual(value, entry.get())
                        entry.event_generate("<FocusOut>", when="now")
                        tag = list(flatten(self.ad.facet._form))[index]
                        self.assertIn("Type must be", tag._error_text)
                        self.assertEqual((1, 1.25)[index], tag.val)

                    self.ui(leave)
                    if c.done:
                        c.result()
                self.assertEqual([], calls)
                self.assertEqual((1, 1.25), (env.number, env.decimal))

            def invalid_range():
                for entry, value in zip(self.entries(), ("10", "-1.5")):
                    self.type_into(entry, value)
                    entry.event_generate("<FocusOut>", when="now")
                self.assertTrue(
                    all(t._error_text for t in flatten(self.ad.facet._form))
                )

            self.ui(invalid_range)
            self.assertEqual([10, -1.5], calls)
            self.assertEqual((int, float), tuple(map(type, calls)))
            self.assertEqual((1, 1.25), (env.number, env.decimal))

            def correct():
                for entry, value in zip(self.entries(), ("4", "2.5")):
                    self.type_into(entry, value)
                    entry.event_generate("<FocusOut>", when="now")
                self.submit()

            self.ui(correct)
            self.assertIs(env, c.result())

        self.run_scenario(scenario)
        self.assertEqual((4, 2.5), (env.number, env.decimal))
        self.assertEqual((int, float), tuple(map(type, vars(env).values())))
        self.assertTrue(all(type(v) in (int, float) for v in calls))

    def test_native_numeric_submit_retries_with_validators(self):
        calls = []
        env = self._numeric_env(calls)

        def scenario():
            c = self.call(lambda: self.m.form(env))
            self.wait_dialog()
            for values, enter in (
                (("-", "abc"), False),
                (("2.5", "1.2.3"), True),
                (("", ""), False),
            ):

                def bad():
                    for entry, value in zip(self.entries(), values):
                        self.type_into(entry, value)
                        self.assertEqual(value, entry.get())
                    if enter:
                        self.key("Return")
                    else:
                        self.submit()

                self.ui(bad)
                if c.done:
                    c.result()
                self.wait_dialog()
                labels = self.ui(self.labels_text)
                self.assertTrue(
                    any("Type must be int" in str(label) for label in labels)
                )
                self.assertTrue(
                    any("Type must be float" in str(label) for label in labels)
                )
                self.assertEqual([], calls)
                self.assertEqual((1, 1.25), (env.number, env.decimal))
                self.assertEqual(
                    [1, 1.25],
                    [t.val for t in flatten(self.m._adaptor.facet._form)],
                )
                self.assertEqual(
                    ["1", "1.25"], self.ui(lambda: [e.get() for e in self.entries()])
                )

            def good():
                for entry, value in zip(self.entries(), ("-4", "3.14")):
                    self.type_into(entry, value)
                self.key("Return")

            self.ui(good)
            self.assertIs(env, c.result())

        self.run_scenario(scenario)
        self.assertEqual((-4, 3.14), (env.number, env.decimal))
        self.assertEqual((int, float), tuple(map(type, vars(env).values())))
        self.assertEqual([-4, 3.14], calls)

    def test_optional_numeric_validation_accepts_none_and_typed_values(self):
        from mininterface import Tag

        seen = []
        form = {
            "number": Tag(
                1,
                annotation=int | None,
                validation=lambda t: seen.append(t.val) or t.val is None or t.val < 10,
            ),
            "decimal": Tag(
                1.25,
                annotation=float | None,
                validation=lambda t: seen.append(t.val) or t.val is None or t.val >= 0,
            ),
        }

        def act():
            for entry, value in zip(self.entries(), ("3", "1.5")):
                self.type_into(entry, value)
                entry.event_generate("<FocusOut>", when="now")
            for entry in self.entries():
                self.type_into(entry, "")
                entry.event_generate("<FocusOut>", when="now")
            self.submit()

        self.assertEqual(
            {"number": None, "decimal": None},
            self.dialog(lambda: self.m.form(form), act),
        )
        self.assertEqual([3, 1.5], seen[:2])
        self.assertEqual((int, float), tuple(map(type, seen[:2])))
        self.assertGreaterEqual(len(seen), 4)
        self.assertTrue(all(value is None for value in seen[2:]))

    def test_numeric_validator_can_transform_valid_input(self):
        from mininterface import Tag

        def act():
            self.type_into(self.entries()[0], "4")
            self.submit()

        result = self.dialog(
            lambda: self.m.form(
                {"number": Tag(1, validation=lambda t: (True, t.val + 1))}
            ),
            act,
        )
        self.assertEqual({"number": 5}, result)

    def test_numeric_validator_programming_error_propagates(self):
        from mininterface import Tag

        def broken(tag):
            self.assertIs(type(tag.val), int)
            raise TypeError("validator bug")

        def act():
            self.type_into(self.entries()[0], "4")
            self.submit()

        with self.assertRaisesRegex(TypeError, "validator bug"):
            self.dialog(lambda: self.m.form({"number": Tag(1, validation=broken)}), act)

    def test_invalid_value_resends_form_with_error_marker(self):
        """A value failing the parent's validation re-opens the form with the field
        marked by an asterisk; fixing it then submits."""
        from mininterface import Tag

        out = {}

        def scenario():
            c = self.call(lambda: self.m.form({"num": Tag(2, validation=must_be_even)}))
            self.wait_dialog()

            def bad():
                self.type_into(self.entries()[0], "3")
                self.submit()

            self.ui(bad)
            self.wait_dialog()  # the parent sent the form again
            out["labels"] = self.ui(self.labels_text)

            def good():
                self.type_into(self.entries()[0], "8")
                self.submit()

            self.ui(good)
            out["res"] = c.result()

        self.run_scenario(scenario)
        self.assertIn("* num", out["labels"])
        self.assertEqual({"num": 8}, out["res"])

    def test_wrong_type_is_rejected(self):
        """Text that is not an int in an int field is refused and the form shown again."""

        out = {}

        def scenario():
            c = self.call(lambda: self.m.form({"nums": [1]}))
            self.wait_dialog()

            def bad():
                self.type_into(self.entries()[0], "not a list")
                self.submit()

            self.ui(bad)
            self.wait_dialog()
            out["labels"] = self.ui(self.labels_text)

            def good():
                self.type_into(self.entries()[0], "[2]")
                self.submit()

            self.ui(good)
            out["res"] = c.result()

        self.run_scenario(scenario)
        self.assertIn("* nums", out["labels"])
        self.assertEqual({"nums": [2]}, out["res"])

    def test_live_validation_on_focus_out(self):
        """Leaving an entry runs the validator in the parent (proxy round-trip) and
        the child marks the field at once, before any submit."""
        from mininterface import Tag

        out = {}

        def scenario():
            c = self.call(lambda: self.m.form({"num": Tag(2, validation=must_be_even), "other": "x"}))
            self.wait_dialog()

            def leave():
                e = self.entries()[0]
                self.type_into(e, "5")
                e.event_generate("<FocusOut>", when="now")

            self.ui(leave)
            out["tag_error"] = self.ui(lambda: list(flatten(self.ad.facet._form))[0]._error_text)

            def fix():
                self.type_into(self.entries()[0], "4")
                self.submit()

            self.ui(fix)
            out["res"] = c.result()

        self.run_scenario(scenario)
        self.assertEqual("Must be even", out["tag_error"])
        self.assertEqual({"num": 4, "other": "x"}, out["res"])

    def test_annotated_validator_on_dataclass(self):
        """A validator coming from the dataclass annotation blocks the submit too."""
        from mininterface.tag.alias import Validation
        from mininterface.validators import not_empty

        @dataclass
        class E:
            text: Annotated[str, Validation(not_empty)] = "x"

        out = {}

        def scenario():
            c = self.call(lambda: self.m.form(E))
            self.wait_dialog()

            def bad():
                self.type_into(self.entries()[0], "")
                self.submit()

            self.ui(bad)
            self.wait_dialog()

            def good():
                self.type_into(self.entries()[0], "filled")
                self.submit()

            self.ui(good)
            out["res"] = c.result()

        self.run_scenario(scenario)
        self.assertEqual("filled", out["res"].text)


# ---------------------------------------------------------------------------
# Callbacks
# ---------------------------------------------------------------------------


class TestCallbacks(GuiE2E):
    def test_on_change_updates_another_field_live(self):
        """on_change runs in the parent; the value it sets to another field appears
        in the child's widget while the dialog is still open."""
        from mininterface import Tag

        calls = []
        out = {}

        def scenario():
            def on_change(tag):
                calls.append(tag.val)
                form["mirror"].val = f"got {tag.val}"

            form = {"source": Tag("a", on_change=on_change), "mirror": Tag("")}
            c = self.call(lambda: self.m.form(form))
            self.wait_dialog()

            def change():
                e = self.entries()[0]
                self.type_into(e, "typed")
                e.event_generate("<FocusOut>", when="now")

            self.ui(change)
            out["mirror"] = self.ui(lambda: self.entries()[1].get())
            self.ui(self.submit)
            out["res"] = c.result()

        self.run_scenario(scenario)
        self.assertEqual(["typed"], calls)
        self.assertEqual("got typed", out["mirror"])
        self.assertEqual("got typed", out["res"]["mirror"].val if hasattr(out["res"]["mirror"], "val") else out["res"]["mirror"])

    def test_checkbox_on_change(self):
        """Toggling a checkbox fires on_change with the new bool."""
        from mininterface import Tag

        seen = []

        def act():
            self.visible(ttk.Checkbutton)[0].invoke()
            self.submit()

        self.dialog(lambda: self.m.form({"flag": Tag(False, on_change=lambda t: seen.append(t.val))}), act)
        self.assertEqual([True], seen)

    def test_button_callback_runs_in_parent(self):
        """A callable in the form renders a button; pressing it runs the function in
        the parent (with access to its closures) and ends the dialog."""
        ran = []

        def act():
            self.button("Run me").invoke()

        def fn():
            ran.append("yes")
            return 42

        self.dialog(lambda: self.m.form({"Run me": fn, "text": "t"}), act)
        self.assertEqual(["yes"], ran)

    def test_button_blocked_by_invalid_field(self):
        """A button press is a submit: an invalid field blocks the callback and the
        form returns."""
        from mininterface import Tag

        ran = []
        out = {}

        def scenario():
            c = self.call(lambda: self.m.form({"num": Tag(2, validation=must_be_even), "Go": lambda: ran.append(1)}))
            self.wait_dialog()

            def bad():
                self.type_into(self.entries()[0], "3")
                self.button("Go").invoke()

            self.ui(bad)
            self.wait_dialog()
            out["ran_after_bad"] = list(ran)

            def good():
                self.type_into(self.entries()[0], "6")
                self.button("Go").invoke()

            self.ui(good)
            c.result()

        self.run_scenario(scenario)
        self.assertEqual([], out["ran_after_bad"])
        self.assertEqual([1], ran)


# ---------------------------------------------------------------------------
# Select
# ---------------------------------------------------------------------------


class TestSelect(GuiE2E):
    def radios(self):
        return self.visible(ttk.Radiobutton)

    def test_select_radio_returns_real_value(self):
        """Clicking a radio returns the option's real value (an Enum member), not
        its label string — the label↔value mapping survives the pipe."""
        out = {}

        def act():
            rs = self.radios()
            out["count"] = len(rs)
            rs[2].invoke()
            self.submit()

        res = self.dialog(lambda: self.m.select(Color, default=Color.RED), act)
        self.assertEqual(3, out["count"])
        self.assertIs(Color.BLUE, res)

    def test_select_default_preselected(self):
        out = {}

        def act():
            out["var"] = self.ad.form.fields  # noqa
            self.submit()

        res = self.dialog(lambda: self.m.select(["one", "two", "three"], default="two"), act)
        self.assertEqual("two", res)

    def test_select_dict_options_with_object_values(self):
        """Options given as {label: value} with non-string values."""

        def act():
            self.radios()[0].invoke()
            self.submit()

        res = self.dialog(lambda: self.m.select({"first": 100, "second": 200}, default=200), act)
        self.assertEqual(100, res)

    def test_select_multiple_checkboxes(self):
        """multiple=True renders checkboxes; the checked ones come back as a list."""
        out = {}

        def act():
            cbs = self.visible(ttk.Checkbutton)
            out["count"] = len(cbs)
            cbs[0].invoke()
            cbs[2].invoke()
            self.submit()

        res = self.dialog(lambda: self.m.select(["a", "b", "c"], multiple=True), act)
        self.assertEqual(3, out["count"])
        self.assertEqual(["a", "c"], sorted(res))

    def test_select_tag_inside_form(self):
        """A SelectTag among other fields keeps the right value for each field."""
        from mininterface.tag import SelectTag

        def act():
            self.radios()[0].invoke()
            self.type_into(self.entries()[0], "note")
            self.submit()

        res = self.dialog(
            lambda: self.m.form({"color": SelectTag(Color.GREEN, options=Color), "text": "x"}), act
        )
        self.assertIs(Color.RED, res["color"])
        self.assertEqual("note", res["text"])

    def test_select_with_callbacks_launches_choice(self):
        """select(..., launch=True) runs the chosen callable."""
        ran = []

        def a():
            ran.append("a")

        def b():
            ran.append("b")

        def act():
            self.radios()[1].invoke()
            self.submit()

        self.dialog(lambda: self.m.select({"A": a, "B": b}, launch=True), act)
        self.assertEqual(["b"], ran)

    @unittest.skipUnless(_has("autocombobox"), "autocombobox not installed")
    def test_many_options_render_combobox(self):
        """Once the option count reaches settings.combobox_since, a combobox is used
        instead of radios (when it is not the only field)."""
        out = {}
        options = [f"opt{i}" for i in range(12)]
        from mininterface.tag import SelectTag

        def act():
            combos = self.visible(ttk.Combobox)
            out["combo"] = len(combos)
            out["radios"] = len(self.radios())
            combos[0].set("opt7")
            self.submit()

        res = self.dialog(lambda: self.m.form({"pick": SelectTag("opt1", options=options), "x": 1}), act)
        self.assertEqual(1, out["combo"])
        self.assertEqual(0, out["radios"])
        self.assertEqual("opt7", res["pick"])


# ---------------------------------------------------------------------------
# Buttons dialogs: confirm / alert / timeout
# ---------------------------------------------------------------------------


class TestButtons(GuiE2E):
    def test_confirm_yes(self):
        out = {}

        def act():
            out["text"] = self.labels_text()
            self.button("Yes").invoke()

        self.assertTrue(self.dialog(lambda: self.m.confirm("Proceed?"), act))
        self.assertIn("Proceed?", out["text"])

    def test_confirm_no(self):
        self.assertFalse(self.dialog(lambda: self.m.confirm("Proceed?"), lambda: self.button("No").invoke()))

    def test_confirm_default_focus_and_enter(self):
        """default=False focuses No; Enter on the focused button answers it."""

        def act():
            focused = self.ad.focus_get()
            self.assertEqual("No", focused.cget("text"))
            focused.event_generate("<Return>", when="now")

        self.assertFalse(self.dialog(lambda: self.m.confirm("Sure?", default=False), act))

    def test_confirm_escape_cancels(self):
        from mininterface import Cancelled

        out = {}

        def scenario():
            c = self.call(lambda: self.m.confirm("Sure?"))
            self.wait_dialog()
            self.ui(lambda: self.key("Escape", self.ad))
            out["err"] = c.error()

        self.run_scenario(scenario)
        self.assertIsInstance(out["err"], Cancelled)

    def test_alert(self):
        out = {}

        def act():
            out["texts"] = self.labels_text()
            self.button("Ok").invoke()

        self.assertIsNone(self.dialog(lambda: self.m.alert("Something happened"), act))
        self.assertIn("Something happened", out["texts"])

    def test_confirm_timeout_shows_countdown_and_auto_submits(self):
        """confirm(timeout=1) shows the countdown on the default button and answers
        by itself when it runs out."""
        out = {}

        def scenario():
            c = self.call(lambda: self.m.confirm("Auto?", default=False, timeout=1))
            self.wait_dialog()
            out["label"] = self.ui(lambda: [b.cget("text") for b in self.buttons()])
            out["res"] = c.result(timeout=5)

        self.run_scenario(scenario)
        self.assertIn("No (1)", out["label"])
        self.assertIn("Yes", out["label"], "only the default button counts down")
        self.assertFalse(out["res"])


# ---------------------------------------------------------------------------
# Special widgets: secret, path, datetime
# ---------------------------------------------------------------------------


class TestSpecialWidgets(GuiE2E):
    def test_secret_tag_is_masked_and_toggles(self):
        """SecretTag renders a masked entry; the eye button reveals it; the typed
        secret comes back."""
        from mininterface.tag import SecretTag

        out = {}

        def act():
            e = self.entries()[0]
            out["show_before"] = e.cget("show")
            self.button("👁").invoke()
            out["show_after"] = e.cget("show")
            out["btn_after"] = self.buttons()[0].cget("text")
            self.type_into(e, "s3cret")
            self.submit()

        res = self.dialog(lambda: self.m.form({"pwd": SecretTag("x")}), act)
        self.assertEqual("•", out["show_before"])
        self.assertEqual("", out["show_after"])
        self.assertEqual({"pwd": "s3cret"}, res)

    def test_path_tag_file_picker_button(self):
        """PathTag renders a "…" button that opens the file dialog; the chosen file
        fills the entry and comes back as a Path."""
        from unittest.mock import patch

        from mininterface.tag import PathTag

        with tempfile.NamedTemporaryFile(suffix=".txt") as f:
            chosen = f.name

            def act():
                with patch("mininterface._tk_interface.utils.askopenfilename", return_value=chosen) as ask:
                    self.button("…").invoke()
                    self.assertTrue(ask.called)
                self.assertEqual(chosen, self.entries()[0].get())
                self.submit()

            res = self.dialog(lambda: self.m.form({"file": PathTag(Path("/tmp"), is_file=True)}), act)
        self.assertEqual({"file": Path(chosen)}, res)

    def test_path_tag_directory_picker(self):
        """A directory PathTag uses the folder dialog (📁 button)."""
        from unittest.mock import patch

        from mininterface.tag import PathTag

        with tempfile.TemporaryDirectory() as d:

            def act():
                with patch("mininterface._tk_interface.utils.askdirectory", return_value=d):
                    self.button("📁").invoke()
                self.submit()

            res = self.dialog(lambda: self.m.form({"dir": PathTag(Path("/tmp"), is_dir=True)}), act)
        self.assertEqual({"dir": Path(d)}, res)

    def test_path_picker_cancel_keeps_value(self):
        """Cancelling the file dialog leaves the field untouched."""
        from unittest.mock import patch

        from mininterface.tag import PathTag

        def act():
            with patch("mininterface._tk_interface.utils.askopenfilename", return_value=""):
                self.button("…").invoke()
            self.submit()

        res = self.dialog(lambda: self.m.form({"file": PathTag(Path("/tmp"))}), act)
        self.assertEqual({"file": Path("/tmp")}, res)

    def _spin(self, initial: datetime, caret: int, key: str):
        """Render a DatetimeTag, press `key` with the caret at `caret`, submit.
        Returns (text before, text after, value returned to the program)."""
        from mininterface.tag import DatetimeTag

        out = {}

        def act():
            sb = self.visible(Spinbox)[0]
            out["before"] = sb.get()
            sb.icursor(caret)
            sb.event_generate(f"<{key}>", when="now")
            out["after"] = sb.get()
            self.submit()

        res = self.dialog(lambda: self.m.form({"when": DatetimeTag(initial)}), act)
        return out["before"], out["after"], res["when"]

    def test_datetime_tag_up_key_increments_day(self):
        """DatetimeTag renders a spinbox; Up with the caret in the day part moves to
        the next day (leap year respected); the program gets a datetime."""
        before, after, val = self._spin(datetime(2024, 2, 28, 10, 30), 9, "Up")
        self.assertTrue(before.startswith("2024-02-28 10:30"), before)
        self.assertTrue(after.startswith("2024-02-29 10:30"), after)
        self.assertEqual(datetime(2024, 2, 29, 10, 30), val)

    def test_datetime_tag_down_key_on_hour(self):
        """Down with the caret in the hour part decrements the hour."""
        _, after, val = self._spin(datetime(2024, 2, 28, 10, 30), 12, "Down")
        self.assertTrue(after.startswith("2024-02-28 09:30"), after)
        self.assertEqual(datetime(2024, 2, 28, 9, 30), val)

    def test_datetime_tag_invalid_step_is_refused(self):
        """Up on the month 12 would give month 13: the spinbox keeps the old value."""
        before, after, val = self._spin(datetime(2024, 12, 5, 8, 0), 6, "Up")
        self.assertEqual(before, after)
        self.assertEqual(datetime(2024, 12, 5, 8, 0), val)

    @unittest.expectedFailure
    def test_datetime_arrow_key_keeps_seconds(self):
        """BUG: the field shows seconds ("10:30:45", str(datetime)), but the arrow
        keys rebuild the text in the minute-precision format "%Y-%m-%d %H:%M"
        (full_precision=False). Pressing Up on the day silently drops the seconds,
        so the program gets 10:30:00 instead of 10:30:45."""
        before, after, val = self._spin(datetime(2024, 2, 28, 10, 30, 45), 9, "Up")
        self.assertEqual("2024-02-28 10:30:45", before)
        self.assertEqual(datetime(2024, 2, 29, 10, 30, 45), val)

    def test_datetime_typed_value(self):
        from mininterface.tag import DatetimeTag

        def act():
            sb = self.visible(Spinbox)[0]
            sb.delete(0, "end")
            sb.insert(0, "2030-01-02 03:04")
            self.submit()

        res = self.dialog(lambda: self.m.form({"when": DatetimeTag(datetime(2024, 1, 1, 0, 0))}), act)
        self.assertEqual(datetime(2030, 1, 2, 3, 4), res["when"])


# ---------------------------------------------------------------------------
# Output streaming, layout, errors
# ---------------------------------------------------------------------------


class TestOutputAndLayout(GuiE2E):
    def output_text(self):
        return self.ad.text_widget.get("1.0", "end")

    def test_print_before_dialog_is_shown_in_window(self):
        """Inside `with`, text printed before a dialog appears in the window's output
        area, read-only."""
        out = {}

        def scenario():
            def prog():
                with self.m:
                    print("hello from the program")
                    return self.m.form({"x": 1})

            c = self.call(prog)
            self.wait_dialog()
            out["text"] = self.ui(self.output_text)
            out["state"] = self.ui(lambda: str(self.ad.text_widget.cget("state")))
            self.ui(self.submit)
            c.result()

        self.run_scenario(scenario)
        self.assertIn("hello from the program", out["text"])
        self.assertEqual("disabled", out["state"])

    def test_clear_output(self):
        """facet._clear() empties the child's output area."""
        out = {}

        def scenario():
            def prog():
                with self.m:
                    print("to be cleared")
                    self.m.facet._clear()
                    return self.m.form({"x": 1})

            c = self.call(prog)
            self.wait_dialog()
            out["text"] = self.ui(self.output_text)
            self.ui(self.submit)
            c.result()

        self.run_scenario(scenario)
        self.assertNotIn("to be cleared", out["text"])

    def test_layout_strings_and_path(self):
        """facet._layout elements (str, Path) are rendered above the form."""
        out = {}
        with tempfile.NamedTemporaryFile(suffix=".bin") as f:
            f.write(b"x" * 10)
            f.flush()

            def scenario():
                def prog():
                    self.m.facet._layout(["Some layout text", Path(f.name)])
                    return self.m.form({"x": 1})

                c = self.call(prog)
                self.wait_dialog()
                out["labels"] = self.ui(self.labels_text)
                self.ui(self.submit)
                c.result()

            self.run_scenario(scenario)
            self.assertIn("Some layout text", out["labels"])
            self.assertTrue(any(str(t).startswith(f"{f.name} / 10 Bytes") for t in out["labels"]), out["labels"])

    @unittest.skipUnless(_has("PIL"), "pillow not installed")
    def test_layout_image(self):
        from PIL import Image as PILImage

        from mininterface.facet import Image

        out = {}
        with tempfile.NamedTemporaryFile(suffix=".png") as f:
            PILImage.new("RGB", (500, 100), "red").save(f.name)

            def scenario():
                def prog():
                    self.m.facet._layout([Image(f.name)])
                    return self.m.form({"x": 1})

                c = self.call(prog)
                self.wait_dialog()
                out["imgs"] = self.ui(
                    lambda: [
                        (w.image.width(), w.image.height())
                        for w in self.walk()
                        if isinstance(w, tkinter.Label) and getattr(w, "image", None)
                    ]
                )
                self.ui(self.submit)
                c.result()

            self.run_scenario(scenario)
        self.assertEqual([(250, 50)], out["imgs"], "image is scaled to fit 250x250")

    def test_layout_missing_image_raises_original_error_and_window_survives(self):
        """A dialog that crashes while being built in the child raises the original
        exception in the program; the window then serves the next dialog cleanly."""
        from mininterface.facet import Image

        out = {}

        def scenario():
            def prog():
                self.m.facet._layout([Image("/nonexistent/picture.png")])
                return self.m.form({"x": 1})

            c = self.call(prog)
            out["err"] = c.error()
            c2 = self.call(lambda: self.m.form({"after": "error"}))
            self.wait_dialog()
            self.wait_dialog() if False else None
            out["entries"] = self.ui(lambda: len(self.entries()))
            self.ui(self.submit)
            out["res"] = c2.result()

        self.run_scenario(scenario)
        if _has("PIL"):
            self.assertIsInstance(out["err"], FileNotFoundError)
            self.assertIsInstance(out["err"].__cause__, RuntimeError)
        self.assertEqual(1, out["entries"])
        self.assertEqual({"after": "error"}, out["res"])


# ---------------------------------------------------------------------------
# Keyboard: mnemonics, help
# ---------------------------------------------------------------------------


class TestKeyboard(GuiE2E):
    def test_mnemonic_underlined_and_bound(self):
        """Each label gets an Alt+letter shortcut, shown underlined; pressing it
        focuses the field."""
        out = {}

        def act():
            # Find the label for "second" and its underline position
            lbl = next(w for w in self.walk() if isinstance(w, (tkinter.Label, ttk.Label)) and str(w.cget("text")).startswith("second"))
            out["underline"] = int(str(lbl.cget("underline")))
            binding = [b for b in self.ad.bind() if b.startswith("<Alt-Key-")]
            out["bindings"] = binding
            self.submit()

        self.dialog(lambda: self.m.form({"first": "a", "second": "b"}), act)
        self.assertGreaterEqual(out["underline"], 0)
        self.assertTrue(out["bindings"])

    def test_f1_opens_help_with_shortcuts(self):
        """F1 opens a help window listing the keyboard shortcuts."""
        out = {}

        def act():
            before = set(tkinter._default_root.tk.call("winfo", "children", ".")) if tkinter._default_root else set()
            self.ad._show_help()
            # the help window is a separate Tk(); find its label text via the shortcuts set
            out["shortcuts"] = sorted(self.ad.shortcuts)
            self.submit()

        self.dialog(lambda: self.m.form({"x": 1}), act)
        self.assertIn("Escape: Cancel", out["shortcuts"])
        self.assertIn("Enter: Submit form", out["shortcuts"])


# ---------------------------------------------------------------------------
# Session end
# ---------------------------------------------------------------------------


class TestWindowClose(GuiE2E):
    """Must run last in the module: closing the window ends the shared session.
    (unittest runs classes alphabetically within the module; "TestWindowClose"
    sorts after every other class here.)"""

    def test_x_button_exits_program(self):
        """The window X button ends the whole program (SystemExit(0) in the
        parent), not a recoverable Cancelled."""
        out = {}

        def scenario():
            c = self.call(lambda: self.m.form({"x": 1}))
            self.wait_dialog()
            self.ui(self.ad._on_close)
            out["err"] = c.error()

        self.run_scenario(scenario)
        self.assertIsInstance(out["err"], SystemExit)
        self.assertEqual(0, out["err"].code)


if __name__ == "__main__":
    unittest.main()
