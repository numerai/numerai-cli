"""Tests for the confirmation prompt of `numerai destroy-all`."""

import importlib
import unittest
from unittest.mock import patch

from click.testing import CliRunner


class DestroyAllConfirmationTest(unittest.TestCase):
    def run_with_answer(self, answer):
        """Answers the prompt and returns the terraform mock."""
        # The package replaces the module name with the command of the same name.
        module = importlib.import_module("numerai.cli.destroy_all")
        nodes = {"my-node": {"provider": "aws"}}

        with (
            patch.object(module.os.path, "exists", return_value=True),
            patch.object(module, "load_or_init_nodes", return_value=nodes),
            patch.object(module, "get_provider_keys", return_value={}),
            patch.object(module, "get_numerai_keys", return_value=("pub", "sec")),
            patch.object(module, "copy_file"),
            patch.object(module, "store_config"),
            patch.object(module, "terraform") as terraform,
        ):
            result = CliRunner().invoke(module.destroy_all, input=answer)

        self.assertEqual(result.exit_code, 0, result.output)
        return terraform

    def test_answering_no_destroys_nothing(self):
        for answer in ("n\n", "no\n", "\n"):
            with self.subTest(answer=answer):
                self.run_with_answer(answer).assert_not_called()

    def test_answering_yes_destroys_the_nodes(self):
        self.run_with_answer("y\n").assert_called_once()


if __name__ == "__main__":
    unittest.main()
