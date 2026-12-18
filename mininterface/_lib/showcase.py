from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from tyro.conf import Positional

from .run import run

from ..tag.select_tag import SelectTag

from ..exceptions import Cancelled, ValidationFail
from ..cli import Command, SubcommandPlaceholder
from ..tag.secret_tag import SecretTag

from .. import Options
from ..interfaces import InterfaceName
from ..tag.alias import Validation
from ..validators import not_empty


ChosenInterface = InterfaceName | Literal["all"]


@dataclass
class SharedArgs(Command):
    common: int
    files: Positional[list[Path]] = field(default_factory=list)

    def init(self):
        self.internal = "value"


@dataclass
class Subcommand1(SharedArgs):
    my_local: int = 1

    def run(self):
        print("Subcommand 1 clicked")
        print("Common:", self.common)  # user input
        print("Number:", self.my_local)  # 1 or user input
        print("Internal:", self.internal)
        print("The submit button blocked!")
        raise ValidationFail("The submit button blocked!")


@dataclass
class Subcommand2(SharedArgs):
    def run(self):
        print("Subcommand 2 clicked")
        self._facet.set_title("Button clicked")  # you can access internal self._facet: Facet
        print("Common files", self.files)


@dataclass
class NestedEnv:
    another_number: int = 7
    """ This field is nested """


@dataclass
class Env:
    nested_config: NestedEnv

    my_choice: Annotated[str, Options("one", "two", "three")]
    """ Choose between values. As there is no default value, you will be prompted automatically to fill up the field. """

    my_string: str = "Hello"
    """ A dummy string """

    my_number: int | None = None
    """ This is not just a dummy number, if left empty, it is None. """

    my_flag: bool = False
    """ Checkbox test """

    my_validated: Annotated[str, Validation(not_empty)] = "hello"
    """ A validated field – cannot be left empty. """

    my_complex: list[tuple[int, str]] = field(default_factory=lambda: [(1, "foo")])
    """ List of tuples. """

    my_password: Annotated[str, SecretTag()] = "TOKEN"
    """ Masked input """

    my_time: datetime = datetime.now()
    """ Nice date handling """

    my_multiple: Annotated[str, SelectTag(options=("one", "two", "three"), multiple=True)] = "two"
    """ Choose values """


def dialog_tour(**kw):
    """Open every dialog one after another in a single window."""
    with run(title="Showcase", **kw) as m:
        try:
            m.alert("Welcome to the mininterface showcase!")
            name = m.ask("What's your name?")
            likes = m.confirm("Do you like it so far?")
            capital = m.select(["Berlin", "Paris", "Rome"], "Quiz: what is the capital of France?")
            details = m.form(
                {
                    "Lucky number": 7,
                    "Favourite colour": SelectTag("blue", options=["red", "green", "blue"]),
                    "Subscribe to the newsletter": False,
                },
                "A few more details",
            )
        except Cancelled:
            print("Tour cancelled")
            return
        try:
            m.alert(
                f"Thanks, {name or 'stranger'}!\n"
                f"You {'like' if likes else 'do not like'} it so far.\n"
                f"Quiz: {capital} is {'right' if capital == 'Paris' else 'wrong, it is Paris'}.\n"
                + "\n".join(
                    f"{label}: {('yes' if value else 'no') if isinstance(value, bool) else value}"
                    for label, value in details.items()
                )
            )
        except Cancelled:  # Esc on the summary just closes it
            pass


def showcase(case: int):
    kw = {"args": []}
    if case == 1:
        m = run(Env, title="My program", **kw)
        print("Output", m.env)
    elif case == 2:
        m = run([Subcommand1, Subcommand2, SubcommandPlaceholder], **kw)
    elif case == 3:
        dialog_tour(**kw)
    else:
        print("Unknown showcase")
