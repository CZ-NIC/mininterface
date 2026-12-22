from typing import Optional
from .._lib.auxiliary import allows_none, common_iterables
from .tag import Tag, TagValue


from dataclasses import dataclass
from pathlib import Path


@dataclass(repr=False)
class PathTag(Tag[Path | list[Path] | TagValue]):
    """
    Contains a Path or their list. Use this helper object to select files.

    In the following example, we see that it is not always needed to use this
    object.

    * File 1 – plain detection, button to a file picker appeared.
    * File 2 – the same.
    * File 3 – we specified multiple paths can be selected.

    ```python
    from pathlib import Path
    from mininterface import run, Tag
    from mininterface.tag import PathTag

    m = run()
    out = m.form({
        "File 1": Path("/tmp"),
        "File 2": Tag("", annotation=Path),
        "File 3": PathTag([Path("/tmp")], multiple=True),
    })
    print(out)
    # {'File 1': PosixPath('/tmp'), 'File 2': PosixPath('.')}
    # {'File 3': [PosixPath('/tmp')]}
    ```

    ![File picker](asset/file_picker.avif)

    To choose an output file in the Tk GUI, annotate a single path:

    ```python
    from dataclasses import dataclass
    from pathlib import Path
    from typing import Annotated
    from tyro.conf import Positional
    from mininterface.tag import PathTag

    @dataclass
    class Env:
        output: Annotated[Positional[Path], PathTag(save_as=True, default_extension=".xlsx")] = Path("report.xlsx")
    ```

    Leave `multiple`, `is_dir`, `exist` and `is_file` unset to allow a new file.
    The dialog asks before replacing an existing file. Choosing a path does
    not write anything. Your application handles saving and any overwrite
    checks for paths typed directly into the form or passed on the CLI.
    """

    multiple: Optional[bool] = None
    """ The user can select multiple files. """

    exist: Optional[bool] = None
    """ If True, validates that the selected file exists """

    is_dir: Optional[bool] = None
    """ If True, validates that the selected path is a directory """

    is_file: Optional[bool] = None
    """ If True, validates that the selected path is a file """

    save_as: bool = False
    """Open a Save As dialog allowing a new or existing file."""

    default_extension: Optional[str] = None
    """Default file extension for the Save As dialog, including the dot (e.g. .xlsx)."""

    def __hash__(self):
        return super().__hash__()

    def __post_init__(self):
        # Determine annotation from multiple
        if not self.annotation and self.multiple is not None:
            self.annotation = list[Path] if self.multiple else Path

        # Determine the annotation from the value and correct it,
        # as the Tag.guess_type will fetch a mere `str` from `PathTag("/var")`
        super().__post_init__()
        if self.annotation == str:  # PathTag("/var")
            self.annotation = Path
        if self.annotation == list[str]:  # PathTag(["/var"])
            self.annotation = list[Path]
        if self.annotation == list:  # PathTag([])
            self.annotation = list[Path]
        if self.annotation is None:  # the .val seems None but we need an annotation
            self.annotation = Path

        # Determine multiple from annotation
        if self.multiple is None:
            for origin, _ in self._get_possible_types():
                if origin in common_iterables:
                    self.multiple = True
                    break

        if self.save_as and (self.multiple or self.is_dir or self.exist or self.is_file):
            raise ValueError("save_as cannot be combined with multiple, is_dir, exist or is_file set to True")
        if self.default_extension is not None and not self.save_as:
            raise ValueError("default_extension requires save_as=True")

    def _validate(self, value):
        """Validate the path value based on exist and is_dir attributes"""

        value = super()._validate(value)
        # Check for multiple paths before any conversion
        if not self.multiple and isinstance(value, (list, tuple)):
            raise ValueError("Multiple paths are not allowed")
        # Convert to list for validation
        paths = value if isinstance(value, list) else [value]

        # Allows `path: Optional[Path] = None`
        if len(paths) == 1 and paths[0] is None and allows_none(paths[0]):
            return value

        # Validate each path
        for path in paths:
            if not isinstance(path, Path):
                try:
                    path = Path(path)
                except Exception:
                    raise ValueError(f"Invalid path format: {path}")

            if self.exist and not path.exists():
                raise ValueError(f"Path does not exist: {path}")

            if self.save_as and path.is_dir():
                raise ValueError(f"Cannot save a file to a directory path: {path}")

            if self.is_dir and self.is_file:
                raise ValueError(f"Path cannot be both a file and a directory: {path}")

            if self.is_dir and not path.is_dir():
                raise ValueError(f"Path is not a directory: {path}")

            if self.is_file and not path.is_file():
                raise ValueError(f"Path is not a file: {path}")

        return value

    def _get_init_dir(self):
        """For ['/var/log/syslog'] start in '/var/log'"""
        v = self.val
        if not v:
            return Path().cwd()
        if isinstance(v, list):
            v = v[0]
        try:
            v = Path(v)
        except:  # ex: v is instance of MissingTagValue. We cannot test it directly due to circular imports.
            return Path().cwd()
        v = v if v.is_dir() else v.parent
        return v
