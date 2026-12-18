"""Parent-side adaptor for the persistent Tk subprocess.

Independent of Tk (variant B): the parent never imports tkinter nor builds
widgets — it only ships forms over the pipe and lets the child render them.
Widgetisation, layout rendering and submit handling all happen in the child.
"""
from pathlib import Path

from ..facet import Facet
from .._lib.ipc_command import IpcCommand
from ..settings import GuiSettings
from ..tag import Tag
from .._lib.subprocess_base import SubprocessAdaptorBase

_CHILD_CMD = (
    "from mininterface._tk_interface.subprocess_child import run_child_main;"
    "run_child_main({read_fd},{write_fd})"
)


class _SubprocessTkFacet(Facet):
    """Parent-side facet — no Tk.

    Records the title and raw layout elements so the IPC layer can ship them to
    the child, where the real TkFacet renders them.
    """

    adaptor: "TkSubprocessAdaptor"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._title = ""
        self._raw_layout: list = []

    def set_title(self, title: str):
        self._title = title

    def set_icon(self, path: str | Path):
        # The existence check runs here, in the user's process, so a missing
        # file raises immediately instead of crashing the child.
        super().set_icon(path)
        adaptor = self.adaptor
        if adaptor._process is not None and adaptor._process.poll() is None \
                and adaptor._write_fd is not None:
            try:
                adaptor._send(IpcCommand.SET_ICON, str(self._icon))
            except OSError:
                pass
        # No child yet (or it died): subprocess_base re-sends the remembered
        # path right after SETTINGS when a child (re)spawns.

    def _layout(self, elements):
        self._raw_layout.extend(elements)

    def _clear(self):
        super()._clear()
        self.adaptor._clear_output()  # also empty the child's on-screen output

    # submit() is inherited from Facet — it only records post_submit_action,
    # which the IPC callback channel turns into a CALLBACK("button").


class TkSubprocessAdaptor(SubprocessAdaptorBase):
    """Parent-side adaptor. Communicates with a persistent Tk subprocess."""

    facet: _SubprocessTkFacet
    settings: GuiSettings
    _CHILD_CMD = _CHILD_CMD

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The parent never builds widgets, so it would not notice a missing
        # display. Probe it here (cheap, tkinter only) so get_interface can fall
        # back to a TUI on headless systems, just like the in-process adaptor did.
        self._check_display()
        # Start loading the Tk child process as early as possible (when the
        # interface is created, typically at run()) so its import cost is hidden
        # behind the user code that runs before the first .form call.
        self._ensure_process()

    @staticmethod
    def _check_display():
        """Raises: InterfaceNotAvailable if no usable display is present."""
        import os, sys
        if sys.platform == "linux" and (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        ):
            return
        try:
            import tkinter
        except ImportError:
            # Catches both ModuleNotFoundError (python3-tk absent) and ImportError
            # when _tkinter loads but its shared library is missing (e.g. libtk8.6.so
            # on Alpine/musl) or the DLL fails to load on Windows.
            from ..exceptions import InterfaceNotAvailable
            raise InterfaceNotAvailable
        try:
            root = tkinter.Tk()
            root.destroy()
        except Exception:
            # TclError covers missing display / unreachable X server / init.tcl not
            # found. RuntimeError covers a mismatched Tcl/Tk build. Catch all so any
            # future Tk startup failure still produces a clean fallback.
            from ..exceptions import InterfaceNotAvailable
            raise InterfaceNotAvailable

    def widgetize(self, tag: Tag):
        # Widgetisation happens in the child; the parent never builds widgets.
        pass

    def yes_no(self, text: str, focus_no=True, *, timeout: int = 0):
        return self.buttons(text, [("Yes", True), ("No", False)], int(focus_no) + 1, timeout=timeout)
