"""Tests for the GUI (Tk subprocess) interface.

Requires a display. Run with:
    xvfb-run -a python -m unittest tests/test_gui.py

Like test_textual drives the Textual child app in-process with a Pilot, these
drive the **Tk child adaptor in-process** (no subprocess spawn) and introspect
the real widget tree: send a form, assert the right widgets actually appear.

One persistent adaptor is shared across the class — mirroring the real child,
which reuses a single Tk app for every dialog — because a second tkinter.Tk()
in the same process clashes with the first.
"""
import os
import unittest
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from unittest.mock import patch

from mininterface._lib.auxiliary import flatten
from mininterface._lib.form_dict import dataclass_to_tagdict, tagdict_to_widgetdict
from mininterface._lib.subprocess_base import SubprocessAdaptorBase
from mininterface.tag import SelectTag, Tag


def _has_display():
    """True when a usable X display is available (real or Xvfb)."""
    if not os.environ.get("DISPLAY"):
        return False
    try:
        import tkinter
        r = tkinter.Tk()
        r.destroy()
        return True
    except Exception:
        return False


def _make_child_adaptor():
    """Build the persistent Tk child adaptor in-process (no subprocess, no IPC
    worker, no mainloop) so we can build forms and inspect the widget tree."""
    from mininterface._lib.redirectable import Redirectable
    from mininterface._mininterface import Mininterface
    from mininterface._tk_interface.subprocess_child import _make_child_adaptor_class

    AdaptorCls = _make_child_adaptor_class()
    read_fd, write_fd = os.pipe()  # never read — the IPC worker is not started

    class _CI(Redirectable, Mininterface):
        _adaptor: AdaptorCls

        def __init__(self):
            self._child_fds = (read_fd, write_fd)
            super().__init__()

    return _CI()._adaptor


def _walk(widget, acc=None):
    """All descendant widgets of `widget`."""
    acc = [] if acc is None else acc
    for child in widget.winfo_children():
        acc.append(child)
        _walk(child, acc)
    return acc


@unittest.skipUnless(_has_display(), "No display available (run under xvfb-run -a)")
class TestGuiWidgets(unittest.TestCase):
    """A form sent to the child renders the expected Tk widgets."""

    @classmethod
    def setUpClass(cls):
        cls.adaptor = _make_child_adaptor()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.adaptor.destroy()
        except Exception:
            pass
        # Don't leave a destroyed Tk root as the process-wide default — a later
        # tkinter-using test could otherwise pick it up (flaky cross-test state).
        import tkinter
        tkinter._default_root = None

    def _render(self, raw_form, title="Form"):
        """Send a form through the same path the real child uses and realise the
        widgets. Returns the adaptor."""
        ad = self.adaptor
        ad._clear_dialog()
        form = SubprocessAdaptorBase._safe_form(raw_form)  # what the child receives
        # Populate labels, including nested fields.
        tagdict_to_widgetdict(form, lambda tag: tag)
        for t in flatten(form):
            t._facet = ad.facet
        ad._setup_form_facet(form)
        ad._build_form(form, title, True)
        ad.update_idletasks()
        ad.update()
        return ad

    def _of_class(self, cls):
        return [w for w in _walk(self.adaptor) if w.winfo_class() == cls]

    def test_single_input_renders_one_entry(self):
        """A form with one str field shows exactly one input field with its value."""
        ad = self._render({"name": Tag("Alice")})
        self.assertEqual(1, len(self._of_class("TEntry")))
        self.assertEqual({"name": "Alice"}, ad.form.get())

    def test_multiple_fields_render(self):
        """Each field of a multi-field form is rendered and reports its value."""
        ad = self._render({"first": Tag("a"), "second": Tag("b"), "third": Tag("c")})
        self.assertEqual(3, len(self._of_class("TEntry")))
        self.assertEqual({"first": "a", "second": "b", "third": "c"}, ad.form.get())

    def test_bool_renders_checkbutton(self):
        """A bool field renders a checkbox, not a text entry."""
        ad = self._render({"agree": Tag(True)})
        self.assertEqual(1, len(self._of_class("TCheckbutton")))
        self.assertEqual({"agree": True}, ad.form.get())

    def _submit(self, raw_form):
        """Invoke the real form button and perform the parent's Tag submission."""
        from mininterface._lib.ipc_command import IpcCommand

        ad = self.adaptor
        ad.form.button.invoke()
        command, values = ad._ipc_result
        self.assertEqual(IpcCommand.RESULT, command)
        tags = list(flatten(raw_form))
        values = SubprocessAdaptorBase._resolve_select_labels(tags, values)
        return Tag._submit_values(zip(tags, values))

    def test_basic_fields_replace_original_widgets_and_round_trip(self):
        from tkinter import BooleanVar, StringVar
        from tkinter.ttk import Checkbutton, Entry

        from tkinter_form import FieldForm

        @dataclass
        class Env:
            text: str = "hello"
            number: int = 0
            decimal: float = 1.25
            flag: bool = False

        env = Env()
        raw_form = dataclass_to_tagdict(env)
        originals = []
        init = FieldForm.__init__

        def record(field, *args, **kwargs):
            init(field, *args, **kwargs)
            originals.append((field.widget, field.variable, field.widget.grid_info()))

        with patch.object(FieldForm, "__init__", record):
            ad = self._render(raw_form)
        fields = list(ad.form.fields[""].fields.values())
        self.assertEqual(4, len(originals))
        for field, (old_widget, old_variable, grid) in zip(fields, originals):
            with self.subTest(field=field.label.cget("text")):
                self.assertIsNot(field.widget, old_widget)
                self.assertIsNot(field.variable, old_variable)
                self.assertFalse(old_widget.winfo_exists())
                self.assertEqual(grid, field.widget.grid_info())

        for field, default, edited in zip(
            fields[:3], ("hello", "0", "1.25"), ("中文测试", "-42", "-3.14")
        ):
            self.assertIsInstance(field.widget, Entry)
            self.assertIsInstance(field.variable, StringVar)
            self.assertEqual(default, field.widget.get())
            field.widget.delete(0, "end")
            field.widget.insert(0, edited)
            self.assertEqual(edited, field.variable.get())
        flag = fields[3]
        self.assertIsInstance(flag.widget, Checkbutton)
        self.assertIsInstance(flag.variable, BooleanVar)
        self.assertIs(flag.variable.get(), False)
        flag.widget.invoke()
        self.assertIs(flag.variable.get(), True)
        self.assertTrue(self._submit(raw_form))
        for key, expected in zip(vars(env), ("中文测试", -42, -3.14, True)):
            self.assertEqual(expected, getattr(env, key))
            self.assertIs(type(getattr(env, key)), type(expected))

    def test_required_basic_fields_and_consecutive_forms(self):
        from mininterface.tag.tag import MissingTagValue

        @dataclass
        class Env:
            text: str
            number: int
            decimal: float
            flag: bool

        for values in (
            ("00123", "-42", "-3.14", True),
            ("  中文  ", "0", "1e-10", False),
            ("", "0", "0", False),
        ):
            with self.subTest(values=values):
                env = Env(*(MissingTagValue() for _ in range(4)))
                raw_form = dataclass_to_tagdict(env)
                ad = self._render(raw_form)
                fields = list(ad.form.fields[""].fields.values())
                self.assertEqual(["", "", ""], [f.widget.get() for f in fields[:3]])
                self.assertIs(fields[3].variable.get(), False)
                for field, value in zip(fields[:3], values[:3]):
                    field.widget.insert(0, value)
                if values[3]:
                    for state in (True, False, True):
                        fields[3].widget.invoke()
                        self.assertIs(fields[3].variable.get(), state)
                self.assertTrue(self._submit(raw_form))
                expected = (values[0], int(values[1]), float(values[2]), values[3])
                self.assertEqual(expected, tuple(vars(env).values()))
                self.assertEqual(
                    (str, int, float, bool), tuple(map(type, vars(env).values()))
                )

    def test_optional_text_and_numbers_can_be_cleared(self):
        from typing import Optional

        form = {
            "text": Tag("hello", annotation=str | None),
            "number": Tag(7, annotation=Optional[int]),
            "decimal": Tag(1.25, annotation=Optional[float]),
        }
        ad = self._render(form)
        fields = list(ad.form.fields.values())
        self.assertEqual(["hello", "7", "1.25"], [f.widget.get() for f in fields])
        ad._apply_form_update([(0, None)], "")
        self.assertEqual("", fields[0].widget.get())
        for field in fields[1:]:
            field.widget.delete(0, "end")
        self.assertTrue(self._submit(form))
        self.assertEqual([None, None, None], [tag.val for tag in form.values()])

    def test_invalid_numbers_can_be_corrected(self):
        form = {"number": Tag(0), "decimal": Tag(1.25)}
        for invalid in (("", "-"), ("-", ""), ("2.5", "abc"), ("abc", "1.2.3")):
            with self.subTest(invalid=invalid):
                ad = self._render(form)
                for field, value in zip(ad.form.fields.values(), invalid):
                    field.widget.delete(0, "end")
                    field.widget.insert(0, value)
                    self.assertEqual(value, field.widget.get())
                self.assertFalse(self._submit(form))
                self.assertTrue(all(tag._error_text for tag in form.values()))
                self.assertEqual([0, 1.25], [tag.val for tag in form.values()])

        ad = self._render(form)
        for field in ad.form.fields.values():
            self.assertIn("Type must be", field.description.cget("text"))
        for field, value in zip(ad.form.fields.values(), ("-42", "-3.141592653589793")):
            field.widget.delete(0, "end")
            field.widget.insert(0, value)
        self.assertTrue(self._submit(form))
        self.assertEqual(-42, form["number"].val)
        self.assertEqual(-3.141592653589793, form["decimal"].val)

    def test_basic_fields_with_nested_and_special_fields(self):
        from mininterface.tag import DatetimeTag, PathTag, SecretTag

        raw_form = {
            "text": Tag("hello"),
            "nested": {"number": Tag(5), "flag": Tag(False)},
            "date": DatetimeTag(date(2026, 1, 2)),
            "password": SecretTag("secret"),
            "path": PathTag(Path("/tmp")),
            "choice": SelectTag("b", options=["a", "b"]),
            "optional": Tag(None, annotation=int | None),
        }
        ad = self._render(raw_form)
        self.assertEqual(1, len(self._of_class("Spinbox")))
        self.assertTrue(any(w.cget("show") == "•" for w in self._of_class("Entry")))
        self.assertEqual(2, len(self._of_class("TRadiobutton")))
        self.assertTrue(any(w.cget("text") == "…" for w in self._of_class("Button")))
        nested = ad.form.fields["nested"].fields
        ad.deiconify()
        ad.update()
        self.assertEqual(
            nested["number"].widget, ad.form.fields["text"].widget.tk_focusNext()
        )
        self.assertEqual(nested["flag"].widget, nested["number"].widget.tk_focusNext())
        nested["number"].widget.delete(0, "end")
        nested["number"].widget.insert(0, "-9")
        nested["flag"].widget.invoke()
        self.assertTrue(self._submit(raw_form))
        self.assertEqual(-9, raw_form["nested"]["number"].val)
        self.assertIs(raw_form["nested"]["flag"].val, True)
        self.assertEqual(date(2026, 1, 2), raw_form["date"].val)
        self.assertEqual("secret", raw_form["password"].val)
        self.assertEqual(Path("/tmp"), raw_form["path"].val)
        self.assertEqual("b", raw_form["choice"].val)
        self.assertIsNone(raw_form["optional"].val)

    def test_basic_fields_keep_special_buttons(self):
        from mininterface.experimental import SubmitButton

        self._render(
            {
                "number": Tag(0),
                "apply": Tag(annotation=SubmitButton),
                "action": Tag(lambda: None),
            }
        )
        entries = [w for w in self._of_class("TEntry") if w.winfo_manager()]
        self.assertEqual(1, len(entries))
        buttons = self._of_class("Button")
        self.assertCountEqual(
            ["apply", "action"], [button.cget("text") for button in buttons]
        )
        self.assertFalse(any(w.winfo_manager() for w in self._of_class("TCheckbutton")))

    def test_basic_focus_mnemonic_and_change_validation(self):
        changes = []
        ad = self._render({"text": Tag("hello"), "number": Tag(1), "flag": Tag(False)})
        text, number, flag = (f.widget for f in ad.form.fields.values())
        tags = ad.facet._form
        # The in-process test has no IPC worker. Attach callbacks to the child tags
        # directly, then drive the same FocusOut and Checkbutton command bindings.
        tags["number"].validation = lambda tag: tag.val < 10

        def change_number(tag):
            changes.append(tag.val)
            ad._apply_form_update([(1, 8)], "")

        tags["number"].on_change = change_number
        tags["flag"].on_change = lambda tag: changes.append(tag.val)
        ad.deiconify()
        ad.update()
        self.assertEqual(number, text.tk_focusNext())
        self.assertEqual(flag, number.tk_focusNext())
        self.assertEqual(ad.form.button, flag.tk_focusNext())
        number.delete(0, "end")
        number.insert(0, "12")
        number.event_generate("<FocusOut>")
        self.assertTrue(tags["number"]._error_text)
        self.assertEqual([], changes)
        number.delete(0, "end")
        number.insert(0, "-4")
        number.event_generate("<FocusOut>")
        number.event_generate("<FocusOut>")
        self.assertEqual([-4], changes)
        self.assertIs(type(changes[0]), int)
        self.assertEqual("8", number.get())
        # Mnemonics use the same command as a real checkbox click.
        ad.focus_force()
        flag.event_generate("<Alt-f>")
        ad.update()
        self.assertEqual([-4, True], changes)
        self.assertIs(tags["flag"].val, True)

        # Programmatic updates from the parent carry Python numbers. FocusOut
        # compares the raw text so an unchanged field must not fire again.
        ad._apply_form_update([(1, 9)], "")
        self.assertEqual("9", number.get())
        number.event_generate("<FocusOut>")
        self.assertEqual([-4, True], changes)

        # The prior mnemonic (and its Tcl callback) must disappear with the form.
        shortcut = ad._event_bindings["<Alt-f>"]
        ad._clear_dialog()
        self.assertFalse(ad.bind("<Alt-f>"))
        # Tk derives command names from Python object ids. Check deletion before
        # a new form can register a different callback under the same name.
        self.assertFalse(ad.tk.call("info", "commands", shortcut))
        self.assertNotIn(shortcut, ad._tclCommands)
        self._render({"other": Tag("new")})
        self.assertFalse(ad.bind("<Alt-f>"))

    def test_basic_enter_submits_and_annotation_is_preserved(self):
        from typing import Annotated

        @dataclass
        class Env:
            number: Annotated[int, Tag()] = 1
            decimal: float = 0.12345678901234567

        env = Env()
        raw_form = dataclass_to_tagdict(env)
        ad = self._render(raw_form)
        fields = ad.form.fields[""].fields
        self.assertEqual(str(env.decimal), fields["decimal"].widget.get())
        field = fields["number"].widget
        ad.deiconify()
        ad.update()
        field.focus_force()
        ad.update()
        field.delete(0, "end")
        field.insert(0, "-2")
        field.event_generate("<Return>")
        ad.update()
        from mininterface._lib.ipc_command import IpcCommand

        command, values = ad._ipc_result
        self.assertEqual(IpcCommand.RESULT, command)
        self.assertTrue(Tag._submit_values(zip(flatten(raw_form), values)))
        self.assertEqual(Env(-2, 0.12345678901234567), env)

    def test_select_renders_one_radiobutton_per_option(self):
        """A SelectTag with N options renders N radio buttons and keeps the value."""
        ad = self._render({"choice": SelectTag("b", options=["a", "b", "c"])})
        self.assertEqual(3, len(self._of_class("TRadiobutton")))
        self.assertEqual({"choice": "b"}, ad.form.get())

    def test_title_is_shown_in_header(self):
        """The form title appears in the in-window header label."""
        ad = self._render({"x": Tag(1)}, title="My Title")
        self.assertEqual("My Title", ad.label.cget("text"))

    def test_redirected_output_is_displayed(self):
        """Program output sent to the child shows up in the output text widget."""
        ad = self._render({"x": Tag(1)})
        ad._write_output("hello from program\n")
        ad.update_idletasks()
        self.assertIn("hello from program", ad.text_widget.get("1.0", "end"))

    def test_enter_on_unselected_radio_selects_before_submitting(self):
        """Enter on a radio that is not selected only selects it; a second
        Enter (now on the selected radio) submits the form."""
        from mininterface._lib.ipc_command import IpcCommand

        ad = self._render({"name": Tag("x"), "choice": SelectTag(options=["one", "two", "three"])})
        radios = self._of_class("TRadiobutton")
        self.assertEqual(3, len(radios))
        ad._ipc_result = None

        # Key events go to the focused widget, so the window must be shown.
        ad.deiconify()
        ad.update()
        ad.focus_force()
        radios[0].focus_force()
        ad.update()

        radios[0].event_generate("<Return>")
        ad.update()
        self.assertEqual({"name": "x", "choice": "one"}, ad.form.get())
        self.assertIsNone(ad._ipc_result, "the first Enter must not submit the form")

        radios[0].event_generate("<Return>")
        ad.update()
        self.assertEqual((IpcCommand.RESULT, ["x", "one"]), ad._ipc_result)

    def test_cancel_keeps_window_alive_for_next_dialog(self):
        """A plain Esc cancel must NOT destroy the persistent window: the worker's
        CANCEL post-processing leaves the root alive so the next dialog reuses it.
        Regression for the cancel-then-reuse hang/exit.

        The worker decides between destroy (session closing) and _after_submit
        (keep alive) on `_closing`. A plain Esc → _ok(Cancelled) never sets
        _closing, so the window survives; only _on_close (the X button) does."""
        from mininterface._lib.ipc_command import IpcCommand
        from mininterface.exceptions import Cancelled

        ad = self._render({"x": Tag(1)})
        self.assertFalse(ad._closing)

        # Esc routes to _ok(Cancelled): cancel result, dialog cleared, NOT closing.
        ad._ok(Cancelled)
        self.assertEqual(IpcCommand.CANCEL, ad._ipc_result[0])
        self.assertFalse(ad._closing, "a plain Esc cancel must not flag the session closing")
        self.assertTrue(ad.winfo_exists(), "window must stay alive after a plain cancel")

        # A second form renders fine on the same live adaptor (the reuse the
        # parent relies on after catching Cancelled).
        self._render({"y": Tag(2)})
        self.assertEqual(1, len(self._of_class("TEntry")))


@unittest.skipUnless(_has_display(), "No display available (run under xvfb-run -a)")
class TestGuiSubprocess(unittest.TestCase):
    """Smoke test of the real subprocess wiring (the `python -c` child)."""

    def test_process_spawned_eagerly(self):
        """Creating the GUI interface spawns a live child process immediately."""
        from mininterface.interfaces import get_interface
        m = get_interface("gui", title="TestApp")
        try:
            self.assertIsNotNone(m._adaptor._process)
            self.assertIsNone(m._adaptor._process.poll(), "child should be running")
        finally:
            m._adaptor._destroy()


if __name__ == "__main__":
    unittest.main()
