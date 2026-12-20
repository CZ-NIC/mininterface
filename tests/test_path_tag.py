from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory, gettempdir
from typing import Optional
from mininterface.tag import PathTag
from shared import TestAbstract


class TestPathTag(TestAbstract):
    def test_init_dir(self):
        with TemporaryDirectory() as tmp:
            log = Path(tmp, "log")
            log.mkdir()
            (log / "syslog").touch()
            self.assertEqual(Path(tmp), PathTag(tmp)._get_init_dir())
            self.assertEqual(Path(tmp), PathTag([tmp])._get_init_dir())
            self.assertEqual(log, PathTag([f"{log}/", tmp])._get_init_dir())
            self.assertEqual(log, PathTag([str(log), tmp])._get_init_dir())
            self.assertEqual(log, PathTag([str(log / "syslog"), tmp])._get_init_dir())

    def test_types(self):
        # a directory that exists on every system (/tmp does not on Windows)
        tmp = gettempdir()
        p = PathTag()
        self.assertEqual(Path(tmp), p._validate(Path(tmp)))
        self.assertTrue(p.update(tmp))
        with self.assertRaises(ValueError):
            p._validate(tmp)
        with self.assertRaises(ValueError):
            p._validate(None)

        p = PathTag(is_file=True)
        self.assertFalse(p.update(tmp))
        with self.assertRaises(ValueError):
            p._validate(None)

        # Allows none
        p = PathTag(annotation=Optional[Path])
        self.assertTrue(p.update(tmp))
        self.assertIsNone(p._validate(None))

        # Still allows none (different syntax with pipe) but checks for file
        p = PathTag(annotation=Path | None, is_file=True)
        self.assertFalse(p.update(tmp))
        # a file that exists on every system (/var/log/syslog does not, e.g. in containers or on macOS)
        with NamedTemporaryFile() as f:
            self.assertTrue(p.update(f.name))
        self.assertIsNone(p._validate(None))