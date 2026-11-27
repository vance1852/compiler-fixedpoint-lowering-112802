"""验证交接样本确实可用，并检查变更能被识别。"""

from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from fixture_tool import load


class FixtureTests(unittest.TestCase):
    def test_input_files(self):
        source, data = load("fixtures")
        self.assertGreater(len(source.splitlines()), 2)
        self.assertIsInstance(data, dict)
        self.assertTrue(data)

    def test_fixture_change(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "fixtures"
            shutil.copytree("fixtures", root)
            path = root / "program.txt"
            path.write_bytes(path.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "program.txt"):
                load(root)
