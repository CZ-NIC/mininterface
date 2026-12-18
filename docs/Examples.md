# Examples

The powerful [`m.form`](https://cz-nic.github.io/mininterface/Mininterface/#mininterface.Mininterface.form) dialog method accepts either a dataclass or a dict. Take a look at both.

## Beginner examples

Save either example as a Python file and run it after installing Mininterface.
To try the terminal UI, set `MININTERFACE_INTERFACE=tui` before running it.

### Quiz

`select` returns the chosen answer, so you can compare it with the correct one.
`alert` shows the score after the last question.

```python
from mininterface.dialogs import alert, select

questions = [
    ("How many sides does a triangle have?", ["3", "4", "5"], "3"),
    ("Which planet is known as the Red Planet?", ["Earth", "Mars", "Venus"], "Mars"),
]

score = 0
for question, choices, correct in questions:
    if select(choices, title=question) == correct:
        score += 1

alert(f"You scored {score}/{len(questions)}.")
```

![Quiz dialog with three answer choices](asset/beginner_quiz.avif)

### Unit converter

`form` asks for a value and offers a fixed list of units for the input and result.
The calculation goes through metres, so the same formula works in either direction.

```python
from dataclasses import dataclass
from typing import Literal

from mininterface.dialogs import alert, form

Unit = Literal["km", "m", "mile"]
metres = {"km": 1000, "m": 1, "mile": 1609.344}

@dataclass
class Conversion:
    value: float = 1.0
    from_unit: Unit = "km"
    to_unit: Unit = "mile"

result = form(Conversion(), title="Unit converter")
converted = result.value * metres[result.from_unit] / metres[result.to_unit]
alert(f"{result.value:g} {result.from_unit} = {converted:.6g} {result.to_unit}")
```

![Unit converter form with a value and two unit choices](asset/beginner_unit_converter.avif)

## A complex dataclass

```python
from typing import Annotated
from dataclasses import dataclass
from mininterface.validators import not_empty
from mininterface import run, Tag, Validation

@dataclass
class NestedEnv:
  another_number: int = 7
  """ This field is nested """

@dataclass
class Env:
  nested_config: NestedEnv

  mandatory_str: str
  """ As there is no default value, you will be prompted automatically to fill in the field """

  my_number: int | None = None
  """ This is not just a dummy number, if left empty, it is None. """

  my_string: str = "Hello"
  """ A dummy string """

  my_flag: bool = False
  """ Checkbox test """

  my_validated: Annotated[str, Validation(not_empty)] = "hello"
  """ A validated field """

m = run(Env, title="My program")
# See some values
print(m.env.nested_config.another_number)  # 7
print(m.env)
# Env(nested_config=NestedEnv(another_number=7), my_number=5, my_string='Hello', my_flag=False, my_validated='hello')

# Edit values in a dialog
m.form()
```

As the attribute `mandatory_str` requires a value, a prompt appears automatically:

![Complex example missing field](asset/complex_example_missing_field.avif)

Then, the full form appears:

![Complex example](asset/complex_example.avif)

## Form with paths

We have a dict with some paths. This is how it looks.

```python
from pathlib import Path
from mininterface import run, Tag

m = run(title="My program")
my_dictionary = {
  "paths": Tag("", annotation=list[Path]),
  "default_paths": Tag([Path("/tmp"), Path("/usr")], annotation=list[Path])
  }

# Edit values in a dialog
m.form(my_dictionary)
```

![List of paths](asset/list_of_paths.avif)
