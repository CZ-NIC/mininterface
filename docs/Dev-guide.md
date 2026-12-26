# Dev Guide

## Getting started

You need Python 3.10+ and git. On Windows, VS Code with the Python extension is enough.

1. Fork [CZ-NIC/mininterface](https://github.com/CZ-NIC/mininterface) on GitHub (button *Fork*).
2. Clone your fork and create a branch for your issue:
   ```bash
   git clone https://github.com/<your-name>/mininterface.git
   cd mininterface
   git switch -c my-issue-name
   ```
3. Create a virtual environment and install the package in editable mode:
   ```bash
   python -m venv .venv
   .venv\Scripts\activate        # Windows
   source .venv/bin/activate     # Linux / macOS
   pip install -e ".[all]"
   ```
   Editable mode (`-e`) means your changes in `mininterface/` take effect immediately, no reinstall.
4. Check it works: `python -m mininterface showcase 1` should open a window.

## Useful commands

| What | Command |
|------|---------|
| Run all tests | `python -m unittest discover -s tests -p "test_*.py"` |
| Run one test file | `python -m unittest tests/test_dialogs.py` |
| Force an interface | PowerShell: `$env:MININTERFACE_INTERFACE="tui"` · bash: `MININTERFACE_INTERFACE=tui python ...` (values: `gui`, `tui`, `text`, `min`) |
| Preview the docs | `pip install mkdocs-material mkdocstrings[python] mkdocs-mermaid2-plugin mkdocs-include-markdown-plugin` then `mkdocs serve` → http://127.0.0.1:8000 |

`min` is an interface that shows nothing and auto-confirms every dialog – handy in tests.

## Sending your work

Commit, push to your fork and open a pull request against `main`. Mention the issue number in the PR description (`Closes #NN`). Small, focused PRs are reviewed fastest.

## Changelog

Write your changelog line to `docs/Changelog.md`, under the topmost heading (if that version is already released, start a new `## Unreleased` heading above it). Do not edit `CHANGELOG.md` in the root: it is a symlink to that file, and on Windows git checks it out as a plain one-line text file.

## New features

All pull requests are welcome. Let's make script creation a better experience together. Alongside the code base change, modify:

* [CHANGELOG.md](Changelog.md) (edit `docs/Changelog.md`, see [Changelog](#changelog) above)
* increase version in pyproject.toml

If adding a dependency, make sure to reflect that in pyproject.toml and in the [README.md](index.md#installation) installation section.

## Interface architecture

Every interface has several uniform objects:

* Mininterface: front-end for the programmer. Easy-to-use, uniform methods.
* Adaptor: Connection point. Its public attributes are not meant to be used by the (end-user) programmer.
* App (optional): External library UI handler. (Like tkinter.)
* Facet: Layout definition.

```mermaid
graph LR
dataclass --> Tags --> Mininterface --> Adaptor --> App
Adaptor --> Facet
Facet --> Tags
```

The programmer uses a value, which is converted to a Tag, which the interface Adaptor converts into a widget.

## Adaptor

::: mininterface._mininterface.adaptor.BackendAdaptor