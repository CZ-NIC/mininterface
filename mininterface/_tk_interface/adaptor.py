from types import FunctionType
import sys
from tkinter import LEFT, Button, Frame, Label, StringVar, TclError, Text, Tk, Toplevel, Widget
from typing import TYPE_CHECKING, Any, Callable

try:
    from tkscrollableframe import ScrolledFrame
    from tktooltip import ToolTip
    from tkinter_form import Form, Value
except ImportError:
    from ..exceptions import DependencyRequired

    raise DependencyRequired("basic")

from ..exceptions import Cancelled, InterfaceNotAvailable
from .._lib.form_dict import TagDict, tagdict_to_widgetdict
from .._mininterface.adaptor import BackendAdaptor
from .._mininterface.mixin import RichUiAdaptor
from ..settings import GuiSettings
from ..tag import Tag
from .facet import TkFacet
from .utils import recursive_set_focus, replace_widgets
from .timeout import TkTimeout


class TkAdaptor(Tk, RichUiAdaptor, BackendAdaptor):
    """An editing Tk window."""

    facet: TkFacet
    settings: GuiSettings

    _instance = None
    """ singleton """

    def __new__(cls, *args, **kwargs):
        # Singleton.
        # Why enforcing singleton?
        # Invoking second tk would mean a strange second window
        # and non-responding tkinter variables in the second invocation.
        #    get_interface("gui")
        #    m = get_interface("gui")
        #    m.select([1,2,3])  # cannot choose the value
        if cls._instance is None:
            return Tk.__new__(cls)
        return cls._instance

    def __init__(self, *args):
        if self._instance:
            return
        else:
            self.__class__._instance = self

        BackendAdaptor.__init__(self, *args)

        try:
            Tk.__init__(self)
        except TclError:
            # even when installed the libraries are installed, display might not be available, hence tkinter fails
            raise InterfaceNotAvailable
        self._initialized = True

        self.params = None
        self._result = None
        self._event_bindings = {}
        # NOTE: I'd prefer to have shortcuts somewhere ex. in the status bar ad hoc
        self.shortcuts = set(
            ["F1: Show this help", "Enter: Submit form", "Escape: Cancel", "Ctrl+C: Copy dialog text"]
        )
        self.title(self.interface.title)
        self.bind("<Escape>", lambda _: self._ok(Cancelled))
        self.bind("<F1>", self._show_help)  # Help with Ctrl+H

        # NOTE it would be nice to auto-hide the scrollbars if not needed
        self.sf = ScrolledFrame(self, use_ttk=True)
        """ scrollable superframe """
        self.sf.pack(side="top", expand=1, fill="both")

        self.frame = self.sf.display_widget(Frame)
        """ dialog frame """

        # Without label frame, self.label would be repacked to the end, not to the top.
        # (As the packing does not occur in __init__ but later via facet.set_title.)
        self.label_frame = Frame(self.frame)
        self.label_frame.pack()
        self.label = Label(self.label_frame, text="")

        self.text_widget = Text(self.frame, wrap="word", height=20, width=80)
        self.text_widget.pack_forget()
        self.pending_buffer = []
        """ Text that has been written to the text widget but might not be yet seen by user.
            Because no mainloop was invoked.
        """

    def _show_help(self, event=None):
        """Show help information in a popup window"""
        help_window = Tk()
        help_window.title("Keyboard Shortcuts")

        # Display all shortcuts
        help_text = "Keyboard Shortcuts:\n" + "\n".join(f"- {hint}" for hint in sorted(self.shortcuts))
        help_label = Label(help_window, text=help_text, justify=LEFT, padx=20, pady=20)
        help_label.pack()
        help_window.bind("<Escape>", lambda e: help_window.destroy())
        help_window.focus_set()

    def widgetize(self, tag: Tag) -> Value:
        """Wrap Tag to a textual widget."""
        v = tag._get_ui_val()
        if tag.annotation is bool and not isinstance(v, bool):
            # tkinter_form unfortunately needs the bool type to display correct widget,
            # otherwise we end up with a text Entry.
            v = bool(v)
        elif not isinstance(v, (float, int, str, bool)):
            v = str(v)
        return Value(v, tag.description)

    def _build_form(self, form: TagDict, title: str = "", submit: bool | str = True) -> None:
        """Build the Tk widgets for the form (no mainloop).

        Shared between the in-process run_dialog and the persistent subprocess child.
        """
        if title:
            self.facet.set_title(title)

        self.form = Form(
            self.frame,
            name_form="",
            form_dict=tagdict_to_widgetdict(form, self.widgetize),
            name_button=submit if isinstance(submit, str) else "Ok",
            button_command=self._ok if submit else None,
        )
        self.form.pack()

        # Add radio etc.
        replace_widgets(self, self.form.fields, form)

        # Set the submit and exit settings
        if self.form.button:
            tip, keysym = ("Enter", "<Return>")
            ToolTip(self.form.button, msg=tip)  # NOTE is not destroyed in _clear
            self._bind_event(keysym, self._ok)

            # submit button styling
            # self.form.button.grid_configure(sticky="", pady=15)
            # self.form.button.config(width=15)

        # focus the first element and run
        recursive_set_focus(self.form)

        # status bar would look like this
        # status_var = StringVar()
        # status_var.set("|".join(self.shortcuts))
        # status_label = Label(self.frame, textvariable=status_var, relief="sunken", anchor="w", padx=5)
        # status_label.pack(side="bottom", fill="x", pady=(20, 0))

    def run_dialog(self, form: TagDict, title: str = "", submit: bool | str = True) -> TagDict:
        """Let the user edit the form_dict values in a GUI window.
        On abrupt window close, the program exits.
        """
        super().run_dialog(form, title, submit)
        self._build_form(form, title, submit)
        self.protocol("WM_DELETE_WINDOW", lambda: sys.exit(0))
        return self.mainloop(lambda: self.validate(form, title, submit))

    def validate(self, form: TagDict, title: str, submit) -> TagDict:
        if not Tag._submit(form, self.form.get()) or not self.submit_done():
            return self.run_dialog(form, title, submit)
        return form

    def yes_no(self, text: str, focus_no=True, *, timeout: int = 0):
        return self.buttons(text, [("Yes", True), ("No", False)], int(focus_no) + 1, timeout=timeout)

    def _build_buttons(self, text: str, buttons: list[tuple[str, Any]], focused: int = 1, *, timeout: int = 0):
        """Build the Tk widgets for a buttons dialog (no mainloop).

        Shared between the in-process buttons() and the persistent subprocess child.
        """
        label = Label(self.frame, text=text)
        label.pack(pady=10)
        message = text
        self._bind_event("<Control-c>", lambda event: self._copy_dialog_text(message, event))
        b_focused = None

        for i, (text, value) in enumerate(buttons):
            button = Button(self.frame, text=text, command=lambda v=value: self._ok(v))
            button.pack(side=LEFT, padx=10)
            if i == focused - 1:
                button.focus_set()
                b_focused = button
                button.bind("<Return>", lambda _, b=b_focused: b.invoke())

        if timeout:
            if not b_focused:
                raise ValueError("Don't know what to timeout")
            TkTimeout(timeout, self, b_focused)

    def _copy_dialog_text(self, message: str, event=None):
        # The binding sits on the root, so it also fires for widgets inside
        # the dialog (ex. the output Text). When the event widget holds a
        # selection, its own class binding has already copied that selection
        # (class bindings run before the toplevel one), so do not overwrite it
        # with the whole dialog message.
        widget = getattr(event, "widget", None)
        if isinstance(widget, str):
            try:
                widget = self.nametowidget(widget)
            except (KeyError, TclError):
                widget = None
        if widget is not None and self._widget_has_selection(widget):
            return None
        self.clipboard_clear()
        self.clipboard_append(message)
        self._show_copied_popup()
        return "break"

    @staticmethod
    def _widget_has_selection(widget) -> bool:
        """True when a Text/Entry-like widget currently has selected text."""
        try:
            return bool(widget.tag_ranges("sel"))  # Text
        except (AttributeError, TclError):
            pass
        try:
            return bool(widget.selection_present())  # Entry, Spinbox, ttk entry
        except (AttributeError, TclError):
            return False

    def _show_copied_popup(self):
        """Brief "Copied to clipboard" note in its own window, like
        DateEntryFrame.show_popup, so showing it cannot widen the dialog
        the way a packed label would. Parented to the dialog frame, hence
        _clear_dialog destroys it together with the rest of the dialog."""
        self._destroy_copied_popup()
        focused = self.focus_get()
        popup = Toplevel(self.frame)
        popup.wm_title("")
        popup.transient(self)
        Label(popup, text="Copied to clipboard", padx=10, pady=5).pack()
        popup.update_idletasks()
        x = self.winfo_rootx() + max(0, (self.winfo_width() - popup.winfo_reqwidth()) // 2)
        y = self.winfo_rooty() + 10
        popup.geometry(f"+{max(0, x)}+{max(0, y)}")
        self._copied_popup = popup
        self._copied_popup_after = self.after(1000, lambda: self._destroy_copied_popup(popup))
        # The popup must not steal the keyboard from the dialog buttons.
        if focused is not None and focused.winfo_exists():
            focused.focus_set()

    def _destroy_copied_popup(self, popup=None):
        """Destroy the copied popup. With `popup` given (the timer), only
        when it is still the current one: a newer popup must not be
        closed by an older popup's timer."""
        current = getattr(self, "_copied_popup", None)
        if popup is not None and current is not popup:
            return
        after_id = getattr(self, "_copied_popup_after", None)
        if after_id is not None:
            try:
                self.after_cancel(after_id)
            except TclError:
                pass
            self._copied_popup_after = None
        self._copied_popup = None
        if current is not None and current.winfo_exists():
            current.destroy()

    def buttons(self, text: str, buttons: list[tuple[str, Any]], focused: int = 1, *, timeout: int = 0):
        self._build_buttons(text, buttons, focused, timeout=timeout)
        return self.mainloop()

    def _bind_event(self, event, handler):
        self._event_bindings[event] = handler
        self.bind(event, handler)

    def _refresh_size(self):
        """Autoshow scrollbars."""
        self.update_idletasks()  # finish drawing
        width = self.frame.winfo_width()
        height = self.frame.winfo_height()

        if width < self.winfo_screenwidth():
            self.sf._x_scrollbar.grid_forget()
        else:
            self.sf._x_scrollbar.grid(row=1, column=0, sticky="we")

        if height < self.winfo_screenheight():
            self.sf._y_scrollbar.grid_forget()
        else:
            self.sf._y_scrollbar.grid(row=0, column=1, sticky="ns")

        # The widgets do not know their size at the begginning, they must be drawn.
        # Hence we recommend the window size here and not in the constructor.
        self.geometry(f"{width}x{height}")

    def mainloop(self, callback: Callable = None):
        self.deiconify()  # show if hidden
        self.pending_buffer.clear()
        self.after(1, self._refresh_size)
        super().mainloop()
        if not self.interface._always_shown:
            self.withdraw()  # hide

        if self._result is Cancelled:
            raise Cancelled
        if callback:
            return callback()
        return self._result

    def _ok(self, val=None):
        # self.destroy()
        self.quit()
        # self.withdraw()
        self._clear_dialog()
        self._result = val

    def _clear_dialog(self):
        self.frame.pack_forget()
        for widget in self.frame.winfo_children():
            widget: Widget
            if widget not in [self.text_widget, self.label_frame, self.label]:
                widget.destroy()
        for key in self._event_bindings:
            self.unbind(key)
        self._event_bindings.clear()
        self._result = None
        self.geometry("")  # resize the window so that it does not end up large

    def _destroy(self):
        self.destroy()

    def bind_shortcut(self, shortcut: str, widget: Widget | Callable[[], Widget]):
        def _(event=None):
            nonlocal widget
            if isinstance(widget, FunctionType):
                widget().focus_set()
            else:
                widget.focus_set()
            return "break"

        self.bind(shortcut, _)
