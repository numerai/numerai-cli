"""Tests for the terraform helper."""

import unittest
from unittest.mock import patch

from numerai.cli.util import docker


class TerraformRefreshTests(unittest.TestCase):
    @patch("numerai.cli.util.docker.execute")
    def test_refreshes_and_retries_after_missing_resource(self, execute):
        execute.side_effect = [
            (b"Error: ResourceNotFoundException", b""),
            (b"refreshed", b""),
            (b"applied", b""),
        ]

        stdout = docker.terraform("apply -auto-approve", False, provider="aws")

        self.assertEqual(stdout, b"applied")
        commands = [call.args[0] for call in execute.call_args_list]
        self.assertIn("-chdir=aws refresh", commands[1])
        self.assertIn("-chdir=aws apply", commands[2])
        self.assertEqual(commands[0], commands[2])


if __name__ == "__main__":
    unittest.main()
