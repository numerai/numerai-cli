"""Tests for copying example files."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from numerai.cli.util import docker, files


class CopyExampleTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name).resolve()
        self.src = root / "src"
        self.dst = root / "dst"
        for directory in (self.src, self.dst):
            directory.mkdir()
        for name in ("Dockerfile", "predict.py", "train.py"):
            (self.src / name).write_text("new")

    @patch("numerai.cli.util.files.click.confirm", return_value=False)
    def test_declining_one_file_still_copies_the_others(self, _confirm):
        (self.dst / "Dockerfile").write_text("old")

        # the order of os.listdir is not defined, so put the existing file first
        with patch(
            "numerai.cli.util.files.os.listdir",
            return_value=["Dockerfile", "predict.py", "train.py"],
        ):
            files.copy_files(str(self.src), str(self.dst), verbose=False)

        self.assertEqual((self.dst / "Dockerfile").read_text(), "old")
        self.assertEqual((self.dst / "predict.py").read_text(), "new")
        self.assertEqual((self.dst / "train.py").read_text(), "new")

    @patch("numerai.cli.util.files.copy_files")
    def test_refuses_the_home_directory(self, copy_files):
        with patch.object(Path, "home", return_value=self.dst):
            with self.assertRaises(SystemExit):
                files.copy_example("tournament-python3", str(self.dst), False)
        copy_files.assert_not_called()

    def test_refuses_a_dockerfile_in_the_home_directory(self):
        with patch.object(Path, "home", return_value=self.src):
            with self.assertRaises(SystemExit):
                docker.check_for_dockerfile(str(self.src))


if __name__ == "__main__":
    unittest.main()
