from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Optional
from unittest.mock import Mock, patch

from mininterface._tk_interface.utils import choose_file_handler
from mininterface.tag import PathTag
from shared import TestAbstract


class TestPathTag(TestAbstract):
    def test_init_dir(self):
        file = Path(__file__)
        directory = file.parent
        self.assertEqual(directory, PathTag(str(directory))._get_init_dir())
        self.assertEqual(directory, PathTag([str(directory)])._get_init_dir())
        self.assertEqual(directory, PathTag([f"{directory}/", "."])._get_init_dir())
        self.assertEqual(directory, PathTag([str(directory), "."])._get_init_dir())
        self.assertEqual(directory, PathTag([str(file), "."])._get_init_dir())

    def test_save_as_validation(self):
        for option in ("multiple", "is_dir", "exist", "is_file"):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, option):
                PathTag(save_as=True, **{option: True})
        with self.assertRaises(ValueError):
            PathTag([Path("file")], save_as=True)
        with self.assertRaises(ValueError):
            PathTag(default_extension=".xlsx")
        tag = PathTag(save_as=True)
        self.assertTrue(tag.update(__file__))
        self.assertTrue(tag.update("new.xlsx"))
        self.assertFalse(tag.update("."))

    def test_open_dialogs(self):
        for tag, name in [
            (PathTag(), "askopenfilename"),
            (PathTag(multiple=True), "askopenfilenames"),
            (PathTag(is_dir=True), "askdirectory"),
        ]:
            with self.subTest(dialog=name), patch(f"mininterface._tk_interface.utils.{name}", return_value="") as dialog:
                variable = Mock()
                choose_file_handler(variable, tag)()
                dialog.assert_called_once()
                variable.set.assert_not_called()

    @patch("mininterface._tk_interface.utils.asksaveasfilename")
    def test_save_as_dialog(self, dialog):
        variable = Mock()
        variable.get.return_value = "edited.xlsx"
        handler = choose_file_handler(variable, PathTag(Path("old.xlsx"), save_as=True, default_extension=".xlsx"))
        dialog.return_value = ""
        handler()
        dialog.assert_called_once_with(
            title="Save As",
            initialdir=str(Path.cwd()),
            initialfile="edited.xlsx",
            defaultextension=".xlsx",
            confirmoverwrite=True,
        )
        variable.set.assert_not_called()

        directory = Path(__file__).parent
        variable.get.return_value = str(directory / "draft.xlsx")
        output = directory / "new-output.xlsx"
        dialog.return_value = str(output)
        handler()
        self.assertEqual(dialog.call_args.kwargs["initialdir"], str(directory))
        self.assertEqual(dialog.call_args.kwargs["initialfile"], "draft.xlsx")
        variable.set.assert_called_once_with(str(output))
        self.assertFalse(output.exists())

        variable.get.return_value = str(directory)
        dialog.return_value = __file__
        choose_file_handler(variable, PathTag(save_as=True))()
        self.assertNotIn("defaultextension", dialog.call_args.kwargs)
        self.assertNotIn("initialfile", dialog.call_args.kwargs)
        variable.set.assert_called_with(__file__)

    def test_types(self):
        p = PathTag()
        self.assertEqual(Path("/tmp"), p._validate(Path("/tmp")))
        self.assertTrue(p.update("/tmp"))
        with self.assertRaises(ValueError):
            p._validate("/tmp")
        with self.assertRaises(ValueError):
            p._validate(None)

        p = PathTag(is_file=True)
        self.assertFalse(p.update("/tmp"))
        with self.assertRaises(ValueError):
            p._validate(None)

        # Allows none
        p = PathTag(annotation=Optional[Path])
        self.assertTrue(p.update("/tmp"))
        self.assertIsNone(p._validate(None))

        # Still allows none (different syntax with pipe) but checks for file
        p = PathTag(annotation=Path | None, is_file=True)
        self.assertFalse(p.update("/tmp"))
        # a file that exists on every system (/var/log/syslog does not, e.g. in containers or on macOS)
        with NamedTemporaryFile() as f:
            self.assertTrue(p.update(f.name))
        self.assertIsNone(p._validate(None))