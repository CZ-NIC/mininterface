from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Generic, Optional, TypeVar
from warnings import warn

from .._lib.redirectable import Redirectable
from .._lib.form_types import EnvClass

if TYPE_CHECKING:
    from .._mininterface.adaptor import BackendAdaptor
    from typing import Self  # remove the line as of Python3.11 and make `"Self" -> Self`
    from .._lib.form_dict import TagDict


@dataclass
class Image:
    """NOTE. Experimental."""

    src: str | Path
    """ Src to the image. """


LayoutElement = TypeVar("LayoutElement", str, Image, Path, "Self")
""" Either a string, Path or facet.Image. """


class Facet(Generic[EnvClass]):
    """A frontend side of the interface. While a dialog is open,
        this allows to set frontend properties like the heading.

    Read [`Tag.facet`][mininterface.Tag.facet] to see how to access it from the front-end side.
    Read [`Mininterface.facet`][mininterface.Mininterface.facet] to see how to access it from the back-end side.
    """

    # Every UI adopts this object through BackendAdaptor methods.

    _form: TagDict | None = None
    """ Experimental (apparently read-only) access to the current form. """
    _env: EnvClass | None = None
    """ Experimental access to the Mininterface.env.
    If you change something, it will not probably be shown in the form because there is no refresh mechanism.
    """

    def __init__(self, adaptor: "BackendAdaptor", env: EnvClass):
        self.adaptor = adaptor
        self._env = env
        self._icon: Path | None = None

    def _fetch_from_adaptor(self, form: TagDict):
        self._form = form

    def _clear(self):
        """Experimental.
        Clear redirected text."""
        if isinstance(self.adaptor.interface, Redirectable):
            self.adaptor.interface._redirected.clear()

    def set_title(self, text):
        """Set the main heading."""
        print("Title", text)

    def set_icon(self, path: str | Path):
        """Set the GUI window icon (shown in the title bar and taskbar).

        PNG and GIF files are supported. In interfaces without a window
        (text, TUI, web, min) the call has no visible effect, but a missing
        file raises `FileNotFoundError` and a file that is not a PNG or GIF
        raises `ValueError` in every interface.

        ```python
        from mininterface import run

        with run(title="Photo tool") as m:
            m.facet.set_icon("icon.png")
            m.alert("Hello")
        ```
        """
        icon = Path(path)
        if not icon.is_file():
            raise FileNotFoundError(f"Icon file not found: {path}")
        # Sniff the magic bytes here, in the user's process: an unsupported
        # or corrupt image would otherwise only fail inside the GUI child,
        # where the user never sees the exception.
        with icon.open("rb") as f:
            header = f.read(8)
        if not (header.startswith(b"\x89PNG\r\n\x1a\n")
                or header.startswith((b"GIF87a", b"GIF89a"))):
            raise ValueError(f"Icon must be a PNG or GIF file: {path}")
        # Absolute, so a subprocess child (whose cwd may differ) finds it too.
        self._icon = icon.absolute()

    def _layout(self, elements: list[LayoutElement]):
        """Experimental. Input is a list of `LayoutElements`."""
        # NOTE remove warn when working in textual
        warn("Facet layout not implemented for this interface.")

    def submit(self, _post_submit=None):
        """Submits the whole form.

        ```python
        from mininterface import run, Tag

        def callback(tag: Tag):
            tag.facet.submit()

        m = run()
        out = m.form({
            "My choice": Tag(options=["one", "two"], on_change=callback)
        })
        # continue here immediately after clicking on a radio button
        ```

        """
        self.adaptor.post_submit_action = _post_submit

    # NOTE we should get
    # Access to the fields. What is a catch,
    # if we change a value in the UI, their respective tag val is unchanged. Do we publish Tag values or UI values?
    # We would like to be able to refresh the Widget when update fails. However, facet does not allow method for that yet.
