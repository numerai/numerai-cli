"""Tests for Signals-merge model resolution and round lookup in node commands."""

import importlib
import sys
import unittest
from unittest.mock import Mock, patch

import click
from click.testing import CliRunner


TOURNAMENTS_RESPONSE = {
    "data": {
        "tournaments": [
            {"tournament": 8, "name": "tournament"},
            {"tournament": 11, "name": "signals"},
            {"tournament": 12, "name": "crypto"},
        ]
    }
}

MODELS_RESPONSE = {
    "data": {
        "account": {
            "models": [
                {
                    "id": "11111111-1111-1111-1111-111111111111",
                    "name": "classic_only",
                    "tournament": 8,
                    "sourceTournament": 8,
                },
                {
                    "id": "22222222-2222-2222-2222-222222222222",
                    "name": "signals_pre",
                    "tournament": 11,
                    "sourceTournament": 11,
                },
                {
                    "id": "33333333-3333-3333-3333-333333333333",
                    "name": "signals_rehomed",
                    "tournament": 8,
                    "sourceTournament": 11,
                },
                {
                    "id": "44444444-4444-4444-4444-444444444444",
                    "name": "crypto_only",
                    "tournament": 12,
                    "sourceTournament": 12,
                },
            ]
        }
    }
}


def _import_node_module():
    if "numerai.cli.node" in sys.modules:
        return sys.modules["numerai.cli.node"]
    with patch("numerapi.base_api.Api.raw_query", return_value=TOURNAMENTS_RESPONSE):
        return importlib.import_module("numerai.cli.node")


class SignalsMergeNodeTest(unittest.TestCase):
    def test_get_models_resolves_rehomed_signals_models(self):
        node_mod = _import_node_module()

        def fake_raw_query(self, query, *args, **kwargs):
            if "tournaments" in query:
                return TOURNAMENTS_RESPONSE
            return MODELS_RESPONSE

        with (
            patch.object(node_mod, "get_numerai_keys", return_value=("pub", "sec")),
            patch("numerapi.base_api.Api.raw_query", new=fake_raw_query),
        ):
            models = node_mod.get_models(11)

        self.assertEqual(
            models,
            {
                "signals_pre": {
                    "id": "22222222-2222-2222-2222-222222222222",
                    "name": "signals-signals_pre",
                    "tournament": 11,
                },
                "signals_rehomed": {
                    "id": "33333333-3333-3333-3333-333333333333",
                    "name": "signals-signals_rehomed",
                    "tournament": 11,
                },
            },
        )

    def test_node_cli_resolves_rehomed_signals_model_with_t_11(self):
        node_mod = _import_node_module()
        captured = {}

        @click.command("inspect-model")
        @click.pass_context
        def inspect_model(ctx):
            captured["model"] = ctx.obj["model"]

        node_mod.node.add_command(inspect_model)
        try:
            def fake_raw_query(self, query, *args, **kwargs):
                if "tournaments" in query:
                    return TOURNAMENTS_RESPONSE
                return MODELS_RESPONSE

            with (
                patch.object(node_mod.os.path, "exists", return_value=True),
                patch.object(node_mod, "get_numerai_keys", return_value=("pub", "sec")),
                patch("numerapi.base_api.Api.raw_query", new=fake_raw_query),
            ):
                result = CliRunner().invoke(
                    node_mod.node,
                    ["-t", "11", "-m", "signals_rehomed", "inspect-model"],
                )
        finally:
            node_mod.node.commands.pop("inspect-model", None)

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(
            captured["model"],
            {
                "id": "33333333-3333-3333-3333-333333333333",
                "name": "signals-signals_rehomed",
                "tournament": 11,
            },
        )

    def test_current_submission_round_for_signals_before_and_after_merge(self):
        _import_node_module()
        node_test = sys.modules["numerai.cli.node.test"]

        # Before round 1433: stays on Signals round 1432.
        api_before = Mock()
        api_before.get_current_round.side_effect = lambda t: 1432 if t in (8, 11) else 999
        self.assertEqual(node_test._get_current_submission_round(api_before, 11), 1432)

        # At/after round 1433 (even when Signals has no open round): uses Classic round.
        api_after = Mock()

        def round_after(t):
            if t == 8:
                return 1433
            raise ValueError("No currently open rounds!")

        api_after.get_current_round.side_effect = round_after
        self.assertEqual(node_test._get_current_submission_round(api_after, 11), 1433)

        # Classic and Crypto pass through directly.
        api_classic = Mock()
        api_classic.get_current_round.return_value = 1433
        self.assertEqual(node_test._get_current_submission_round(api_classic, 8), 1433)
        api_classic.get_current_round.assert_called_once_with(8)


if __name__ == "__main__":
    unittest.main()
