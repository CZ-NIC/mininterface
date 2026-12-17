import io
import sys
import unittest
from unittest.mock import patch

from mininterface.__main__ import _utf8_stdout


class TestMain(unittest.TestCase):
    def test_redirected_stdout_is_utf8(self):
        """Windows: a redirected stdout in cp1252 must not fail on a non-ASCII dialog result."""
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="cp1252")
        with patch.object(sys, "stdout", stream):
            _utf8_stdout()
            print("čau")
            stream.flush()
        self.assertEqual("čau\n".encode(), buffer.getvalue().replace(b"\r\n", b"\n"))


if __name__ == "__main__":
    unittest.main()
