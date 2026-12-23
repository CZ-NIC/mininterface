from pathlib import Path
from tkinter import (
    BooleanVar,
    Button,
    Entry,
    Spinbox,
    StringVar,
    TclError,
    Variable,
    Widget,
)
from tkinter.filedialog import askdirectory, askopenfilename, askopenfilenames
from tkinter.ttk import Checkbutton, Combobox
from tkinter.ttk import Entry as TtkEntry
from tkinter.ttk import Radiobutton

from typing import TYPE_CHECKING


from tkinter_form.tkinter_form import FieldForm, Form

from ..tag.datetime_tag import DatetimeTag

from ..tag.path_tag import PathTag

from ..tag.select_tag import SelectTag

from ..tag.internal import CallbackButtonWidget, FacetButtonWidget, SubmitButtonWidget


from .._lib.auxiliary import flatten
from .._lib.form_dict import TagDict, dict_removed_main

from ..tag import Tag
from ..tag.secret_tag import SecretTag
from .select_input import SelectInputWrapper, VariableAnyWrapper
from .date_entry import DateEntryFrame
from .secret_entry import SecretEntryWrapper
from .subprocess_adaptor import _update_entry_tag

from .external_fix import __create_widgets_monkeypatched

if TYPE_CHECKING:
    from mininterface._tk_interface.adaptor import TkAdaptor


_TEXT_ENTRY_ANNOTATIONS = (str, int, float, str | None, int | None, float | None)


def recursive_set_focus(widget: Widget):
    for child in widget.winfo_children():
        if not child.winfo_manager():
            # This is a hidden widget. Ex. Tkinter_form generates Entry for SelectTag
            # which we hide and put our own SelectTag widget over its place.
            continue
        if isinstance(child, (Entry, Checkbutton, Combobox, Radiobutton)):
            if isinstance(child, Radiobutton) and child.cget("takefocus") == 0:
                # NOTE the takefocus solution is not good.
                # We've set takefocus=0 to all radios that are not selected.
                # But proper way would be to compare the real value, if the radio box is checked.
                # If no radio in group is checked, focus the first.
                # But attention, if adaptor.settings.radio_select_on_focus,
                # the focusing must not trigger the var setting – radio box should stay unchecked.
                continue
            child.focus_set()
            return True
        if recursive_set_focus(child):
            return True


class AnyVariable(Variable):
    """Original Variable is not able to hold lambdas."""

    def __init__(self, val):
        # super().__init__()
        self._name = str(val)
        self.val = val

    def set(self, val):
        self.val = val

    def get(self):
        return self.val


def choose_file_handler(variable: Variable, tag: PathTag):
    """Handler for file/directory selection on PathTag"""

    def _(*_):
        initialdir = str(tag._get_init_dir())

        # Check whether this is a directory selection
        if tag.is_dir:
            # Directory selection using askdirectory
            # NOTE this should support multiple dirs
            kwargs = {"title": "Select Directory", "initialdir": initialdir}
            selected_dir = askdirectory(**kwargs)
            if not selected_dir:  # User cancelled
                return

            if tag.multiple:
                # Handle multiple selection for directories
                current_dirs = tag.val if tag.val else []
                current_dirs.append(Path(selected_dir))
                variable.set(str(list(str(x) for x in current_dirs)))
            else:
                variable.set(selected_dir)
        else:
            # File selection
            # NOTE this should support single dir selection too
            if tag.multiple:
                kwargs = {"title": "Select Files", "initialdir": initialdir}
                selected_files = list(askopenfilenames(**kwargs))
                if selected_files:
                    current_files = tag.val if tag.val else []
                    if not isinstance(current_files, list):
                        current_files = [current_files]
                    for file in selected_files:
                        current_files.append(Path(file))
                    variable.set(str(list(str(x) for x in current_files)))
            else:
                kwargs = {"title": "Select File", "initialdir": initialdir}
                selected_file = askopenfilename(**kwargs)
                if selected_file:
                    variable.set(selected_file)

        # Restore focus to the form after file selection
        if tag._facet and tag._facet.adaptor:
            tag._facet.adaptor.focus_set()
            # Try to focus the first input field
            recursive_set_focus(tag._facet.adaptor.form)

        return None  # Allow event propagation

    return _


def on_change_handler(variable: Variable | VariableAnyWrapper, tag: Tag):
    """Closure handler"""

    def _(*_):
        try:
            tag._on_change_trigger(
                variable.get(), lambda value: _update_entry_tag(tag, value)
            )
            if tag.annotation in _TEXT_ENTRY_ANNOTATIONS and isinstance(
                variable, StringVar
            ):
                # An on_change callback can update the live entry.
                tag._last_ui_val = variable.get()
        except TclError:
            # Ex: putting there an empty value to an input entry,
            # self._tk.getdouble(value))
            # _tkinter.TclError: expected floating-point number but got ""
            # NOTE we should refresh the Widget; see facet comment
            pass

    return _


def _set_true(variable: Variable, tag: Tag):
    def _(*_):
        variable.set(True)
        tag._facet.submit()

    return _


def replace_widgets(adaptor: "TkAdaptor", nested_widgets, form: TagDict):
    def replace_variable(variable):
        """On form submit, tkinter_form will return the output of this variable."""
        if widget.winfo_manager() == "grid":
            grid_info = widget.grid_info()
            widget.grid_forget()
            field_form.variable = variable
            return grid_info
        else:
            raise ValueError(f"GuiInterface: Cannot tackle the form, unknown winfo_manager {widget.winfo_manager()}.")

    # NOTE should the button receive tag or directly
    #   the whole facet (to change the current form)? Specifiable by experimental.FacetCallback.
    nested_widgets = widgets_to_dict(nested_widgets)

    # Prevent Enter key in an input field from submitting the form
    # But do not interfere with Tab navigation
    def prevent_submit(event):
        # Only prevent form submission, don't affect Tab navigation
        return None  # Allow event propagation for other handlers

    fform = list(flatten(form))
    for tag, field_form in zip(fform, flatten(nested_widgets)):
        tag: Tag
        field_form: FieldForm
        label1: Widget = field_form.label
        widget: Widget = field_form.widget
        variable = field_form.variable
        master = widget.master
        widget.pack_forget()
        taking_focus = widget
        process_change_handler = True
        """ If False, you process _last_ui_val and launch _on_change_trigger. """
        select_tag = False
        # NOTE this variable exists due to poor design

        # Prevent Enter key in any regular input field from submitting the form
        # But still allow Tab key to work normally
        if isinstance(widget, Entry):
            # Only bind the Enter key, not Tab key
            widget.bind("<Return>", prevent_submit, add="+")

        if isinstance(widget, Checkbutton):
            # toggle the Checkbutton by invoking its shortcut

            def taking_focus(v=variable, w=widget):
                v.set(not v.get())
                return w

        # We implement some of the types the tkinter_form don't know how to handle
        match tag:
            case SelectTag():
                grid_info = widget.grid_info()
                wrapper = SelectInputWrapper(master, tag, grid_info, widget, adaptor, len(fform) == 1)
                select_tag = True
                variable = wrapper.variable_wrapper
                # since tkinter variables do not allow objects,
                # and choice values can be objects (ex. callbacks)
                # we use out special variable_dict instead
                replace_variable(variable)
                widget.grid_forget()
                widget = wrapper.widget
                taking_focus = wrapper.taking_focus
                if tag.multiple:
                    process_change_handler = False

            case PathTag():
                grid_info = widget.grid_info()

                # Create button for file/directory selection with appropriate icon
                file_handler = choose_file_handler(variable, tag)
                button_text = "📁" if tag.is_dir else "…"  # Folder icon for directories
                widget2 = Button(master, text=button_text, command=file_handler)
                widget2.grid(row=grid_info["row"], column=grid_info["column"] + 1)

                # Handle Enter key for file picker button
                def handle_return(event):
                    file_handler()
                    return "break"  # Prevent event propagation

                widget2.bind("<Return>", handle_return)

                # For input field, just prevent form submission on Enter without opening file dialog
                widget.bind("<Return>", prevent_submit)
            case DatetimeTag():
                grid_info = widget.grid_info()
                widget.grid_forget()
                nested_frame = DateEntryFrame(master, adaptor, tag, variable)
                nested_frame.grid(row=grid_info["row"], column=grid_info["column"], sticky="w")
                widget = nested_frame.spinbox
            case SecretTag():
                grid_info = widget.grid_info()
                widget.grid_forget()
                # Create wrapper and store it in the widget list
                wrapper = SecretEntryWrapper(master, tag, variable, grid_info, adaptor)
                widget = wrapper.entry
            case _:
                match tag._recommend_widget():
                    # Special type: Submit button
                    case SubmitButtonWidget():  # NOTE EXPERIMENTAL
                        variable, widget = create_button(master, replace_variable, tag, label1)
                        widget.config(command=_set_true(variable, tag))
                    case FacetButtonWidget():  # NOTE EXPERIMENTAL
                        # Special type: FacetCallback button
                        variable, widget = create_button(
                            master, replace_variable, tag, label1, lambda tag=tag: tag.val(tag._facet)
                        )

                    case CallbackButtonWidget():
                        # Replace with a callback button
                        def inner(tag: Tag):
                            tag._facet.submit(_post_submit=tag._run_callable)

                        variable, widget = create_button(
                            master, replace_variable, tag, label1, lambda tag=tag: inner(tag)
                        )
                    case _ if (
                        tag.annotation is bool
                        or tag.annotation in _TEXT_ENTRY_ANNOTATIONS
                    ):
                        value = tag._get_ui_val()
                        if tag.annotation is bool:
                            variable = BooleanVar(master, value=bool(value))
                            replacement = Checkbutton(master, variable=variable)
                        else:
                            # Keep even incomplete numeric input as text. Tag.update
                            # converts and validates it when the form is submitted.
                            variable = StringVar(master, value=str(value))
                            replacement = TtkEntry(master, textvariable=variable)

                        grid_info = replace_variable(variable)
                        replacement.grid(**grid_info)
                        # Keep the original stacking position for Tk's focus traversal.
                        replacement.lower(widget)
                        widget.destroy()
                        field_form.widget = widget = replacement
                        taking_focus = widget
                        if isinstance(widget, Checkbutton):

                            def taking_focus(w=widget):
                                w.invoke()
                                return w

                    case _:
                        grid_info = replace_variable(variable)
                        # Reposition to the grid so that the Tab order is restored.
                        # (As we replace some widgets with ex. custom DateEntry, these new would have Tab order broken.)
                        widget.grid(row=grid_info["row"], column=grid_info["column"], sticky="we")

        # Add event handler
        if process_change_handler:
            tag._last_ui_val = variable.get()
            h = on_change_handler(variable, tag)
            if select_tag:
                variable.trace_add("write", h)
            elif isinstance(widget, Combobox):
                widget.bind("<<ComboboxSelected>>", h)
            elif isinstance(widget, (Entry, Spinbox)):
                widget.bind("<FocusOut>", h)
            elif isinstance(widget, Checkbutton):
                widget.configure(command=h)

        label: str = tag.label

        char = tag._mnemonic
        underline = -1
        if char:
            try:
                underline = label.lower().index(char)
            except ValueError:
                label += f" ({char})"
                underline = label.lower().index(char)
            # NOTE in case of a radio, put here
            adaptor.bind_shortcut(f"<Alt-{char}>", taking_focus)

            if adaptor.settings.mnemonic_hidden:
                label = tag.label
                underline = -1

        # Change label name as the field name might have changed (ex. highlighted by an asterisk)
        # But we cannot change the dict key itself
        # as the user expects the consistency – the original one in the dict.
        if label:
            label1.config(text=label, underline=underline)


def create_button(master, _fetch, tag: Tag, label1, command=None):
    variable = AnyVariable(tag.val)
    grid_info = _fetch(variable)
    widget2 = Button(master, text=tag.label, command=command)
    widget2.grid(row=grid_info["row"], column=grid_info["column"])
    label1.grid_forget()
    return variable, widget2


def widgets_to_dict(widgets_dict) -> dict[str, dict | FieldForm]:
    """Convert tkinter_form.widgets to a dict"""
    result = {}
    for key, value in widgets_dict.items():
        if isinstance(value, dict):
            result[key] = widgets_to_dict(value)
        elif isinstance(value, Form):
            # this is another tkinter_form.Form, recursively parse
            result[key] = widgets_to_dict(value.fields)
        else:  # value is a tuple of (Label, Widget (like Entry))
            result[key] = value
    return result
