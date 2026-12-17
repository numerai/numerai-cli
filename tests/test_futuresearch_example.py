"""Unit tests for the FutureSearch Classic v6 example."""

from contextlib import asynccontextmanager
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pandas as pd


EXAMPLE = (
    Path(__file__).resolve().parents[1]
    / "numerai/examples/futuresearch-python3/predict.py"
)
spec = importlib.util.spec_from_file_location("futuresearch_example", EXAMPLE)
fs_example = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fs_example)


def _make_tickers(count: int, suffix: str = "US") -> list[str]:
    return [f"T{i:03d} {suffix}" for i in range(count)]


class FutureSearchExampleTest(unittest.TestCase):
    def test_select_universe_uses_curated_then_tops_up_us(self):
        live = _make_tickers(120, "US") + _make_tickers(20, "JP")
        curated = ["MISSING US", "T010 US", "T005 US", "T010 US"]
        universe = fs_example.select_universe(
            live_tickers=live,
            universe_size=105,
            curated_tickers=curated,
        )
        self.assertEqual(len(universe), 105)
        self.assertEqual(universe[:2], ["T010 US", "T005 US"])
        self.assertEqual(len(set(universe)), 105)
        self.assertTrue(all(t.endswith(" US") for t in universe))

    def test_select_universe_rejects_under_minimum(self):
        with self.assertRaises(ValueError):
            fs_example.select_universe(_make_tickers(120), universe_size=50)

    def test_select_tickers_to_refresh_cold_start_and_rolling(self):
        universe = _make_tickers(100)
        # Cold start: all unscored returned first.
        cold = fs_example.select_tickers_to_refresh(universe, cache={}, refresh_fraction=0.2)
        self.assertEqual(cold, universe)

        # Rolling refresh: picks oldest 20% once universe is populated.
        cache = {
            ticker: {
                "score": float(i) / 100.0,
                "updated_at": f"2026-12-{(i % 28) + 1:02d}T09:00:00+00:00",
            }
            for i, ticker in enumerate(universe)
        }
        rolling = fs_example.select_tickers_to_refresh(
            universe, cache=cache, refresh_fraction=0.2
        )
        self.assertEqual(len(rolling), 20)
        # All chosen tickers should be among the earliest dates (Dec 01 - Dec 06).
        self.assertTrue(
            all(cache[t]["updated_at"] <= "2026-12-06T09:00:00+00:00" for t in rolling)
        )

        capped = fs_example.select_tickers_to_refresh(
            universe, cache=cache, refresh_fraction=0.5, max_rows_per_run=7
        )
        self.assertEqual(len(capped), 7)

    def test_select_tickers_to_refresh_unscored_failure_does_not_starve_stale_refresh(self):
        universe = _make_tickers(150)
        # 149 cached tickers + 1 persistently failing unscored ticker.
        cache = {
            ticker: {
                "score": float(i) / 150.0,
                "updated_at": f"2026-12-{(i % 28) + 1:02d}T09:00:00+00:00",
            }
            for i, ticker in enumerate(universe[:-1])
        }
        batch = fs_example.select_tickers_to_refresh(
            universe, cache=cache, refresh_fraction=0.2
        )
        self.assertEqual(len(batch), 30)
        self.assertIn(universe[-1], batch)
        cached_in_batch = [t for t in batch if t in cache]
        self.assertEqual(len(cached_in_batch), 29)

        # Even with many unscored tickers, at least half the budget refreshes stale cached rows.
        smaller_cache = {t: cache[t] for t in universe[:110]}
        split_batch = fs_example.select_tickers_to_refresh(
            universe, cache=smaller_cache, refresh_fraction=0.2
        )
        self.assertEqual(len(split_batch), 30)
        self.assertEqual(sum(1 for t in split_batch if t not in smaller_cache), 15)
        self.assertEqual(sum(1 for t in split_batch if t in smaller_cache), 15)

    def test_extract_valid_scores_isolates_failed_rows_agent_map(self):
        result_df = pd.DataFrame(
            [
                {"numerai_ticker": "AAPL US", "score": 0.45, "rationale": "Strong", "_status": "completed"},
                {"numerai_ticker": "MSFT US", "score": 0.99, "rationale": "Err", "_status": "failed"},
                {"numerai_ticker": "NVDA US", "score": float("nan"), "rationale": "NaN", "_status": "completed"},
                {"numerai_ticker": "AMZN US", "score": -0.25, "rationale": "Weak", "_status": "completed"},
            ]
        )
        extracted = fs_example._extract_valid_scores(result_df, mode="agent_map")
        self.assertEqual(sorted(extracted.keys()), ["AAPL US", "AMZN US"])
        self.assertAlmostEqual(extracted["AAPL US"]["raw_score"], 0.45)
        self.assertAlmostEqual(extracted["AMZN US"]["raw_score"], -0.25)

    def test_extract_valid_scores_normalizes_and_filters_batched_tickers(self):
        result_df = pd.DataFrame(
            [
                {"numerai_ticker": "aapl", "score": 0.4, "rationale": "short symbol"},
                {"numerai_ticker": "MSFT US", "score": -0.2, "rationale": "exact"},
                {"numerai_ticker": "HALLUCINATED US", "score": 0.9, "rationale": "drop me"},
            ]
        )
        extracted = fs_example._extract_valid_scores(
            result_df, mode="agent_map", allowed_tickers=["AAPL US", "MSFT US"]
        )
        self.assertEqual(sorted(extracted.keys()), ["AAPL US", "MSFT US"])
        self.assertAlmostEqual(extracted["AAPL US"]["raw_score"], 0.4)
        self.assertAlmostEqual(extracted["MSFT US"]["raw_score"], -0.2)

    def test_extract_valid_scores_forecast_mode(self):
        result_df = pd.DataFrame(
            [
                {
                    "numerai_ticker": "AAPL US",
                    "excess_return_20d_p25": 1.0,
                    "excess_return_20d_p50": 2.0,
                    "excess_return_20d_p75": 3.0,
                    "rationale": "Bullish",
                    "_status": "completed",
                },
                {
                    "numerai_ticker": "MSFT US",
                    "excess_return_20d_p25": 0.0,
                    "excess_return_20d_p50": 0.0,
                    "excess_return_20d_p75": 0.0,
                    "_status": "failed",
                },
            ]
        )
        extracted = fs_example._extract_valid_scores(result_df, mode="forecast")
        self.assertEqual(list(extracted.keys()), ["AAPL US"])
        self.assertAlmostEqual(extracted["AAPL US"]["raw_score"], 2.0)

    def test_merge_scores_ema_blending_and_failure_preservation(self):
        cache = {
            "AAPL US": {"score": 0.2, "raw_score": 0.2, "updated_at": "2026-12-01T00:00:00+00:00"},
            "MSFT US": {"score": -0.5, "raw_score": -0.5, "updated_at": "2026-12-01T00:00:00+00:00"},
        }
        new_scores = {
            "AAPL US": {"raw_score": 0.8, "rationale": "Beat"},
            "NVDA US": {"raw_score": 0.9, "rationale": "New"},
        }
        merged = fs_example.merge_scores_into_cache(
            cache,
            new_scores,
            ema_alpha=0.25,
            mode="agent_map",
            now_iso="2026-12-16T09:00:00+00:00",
        )
        # 0.25 * 0.8 + 0.75 * 0.2 = 0.35
        self.assertAlmostEqual(merged["AAPL US"]["score"], 0.35)
        self.assertAlmostEqual(merged["NVDA US"]["score"], 0.9)
        # Unrefreshed / failed ticker keeps previous cached score
        self.assertAlmostEqual(merged["MSFT US"]["score"], -0.5)

    def test_build_predictions_strictly_between_zero_and_one(self):
        live = _make_tickers(120)
        cache = {ticker: {"score": float(i) - 60.0} for i, ticker in enumerate(live[:105])}
        cache["DELISTED US"] = {"score": 100.0}
        preds = fs_example.build_predictions(live_tickers=live, cache=cache)
        self.assertEqual(preds.index.name, "numerai_ticker")
        self.assertEqual(len(preds), 105)
        self.assertNotIn("DELISTED US", preds.index)
        self.assertGreater(preds["prediction"].min(), 0.0)
        self.assertLess(preds["prediction"].max(), 1.0)

    def test_build_predictions_enforces_min_100_live_tickers(self):
        live = _make_tickers(120)
        cache = {ticker: {"score": float(i)} for i, ticker in enumerate(live[:99])}
        with self.assertRaisesRegex(RuntimeError, "at least 100"):
            fs_example.build_predictions(live_tickers=live, cache=cache)

    def test_s3_cache_roundtrip_and_missing_key(self):
        mock_s3 = MagicMock()
        mock_s3.get_object.side_effect = fs_example.ClientError(
            {"Error": {"Code": "NoSuchKey", "Message": "Not found"}}, "GetObject"
        )
        with patch.object(fs_example.boto3, "client", return_value=mock_s3):
            empty = fs_example.load_cache(s3_bucket="test-bucket", s3_key="k.json")
            self.assertEqual(empty, {})

            scores = {"AAPL US": {"score": 0.42, "updated_at": "2026-12-16T09:00:00+00:00"}}
            fs_example.save_cache(scores, s3_bucket="test-bucket", s3_key="k.json")

        put_kwargs = mock_s3.put_object.call_args.kwargs
        self.assertEqual(put_kwargs["Bucket"], "test-bucket")
        self.assertEqual(put_kwargs["Key"], "k.json")
        body_bytes = put_kwargs["Body"]

        mock_s3.get_object.side_effect = None
        mock_s3.get_object.return_value = {"Body": io.BytesIO(body_bytes)}
        with patch.object(fs_example.boto3, "client", return_value=mock_s3):
            loaded = fs_example.load_cache(s3_bucket="test-bucket", s3_key="k.json")
        self.assertEqual(loaded["AAPL US"]["score"], 0.42)

    def test_run_pipeline_research_then_submit_end_to_end(self):
        live_tickers = _make_tickers(110)
        live_df = pd.DataFrame({"numerai_ticker": live_tickers})
        api = Mock()

        fake_result_df = pd.DataFrame(
            [
                {
                    "numerai_ticker": ticker,
                    "score": (i - 55) / 55.0,
                    "rationale": f"thesis {i}",
                    "_status": "completed",
                }
                for i, ticker in enumerate(live_tickers[:105])
            ]
        )
        fake_table_result = Mock(data=fake_result_df, error=None)

        @asynccontextmanager
        async def fake_create_session(name=None):
            yield Mock(name=name)

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = str(Path(tmpdir) / "cache.json")
            pred_file = str(Path(tmpdir) / "predictions.csv")
            env_overrides = {
                "FUTURESEARCH_API_KEY": "test-fs-key",
                "FUTURESEARCH_MODE": "agent_map",
                "FUTURESEARCH_EFFORT": "low",
                "TICKERS_PER_ROW": "10",
                "UNIVERSE_SIZE": "105",
                "REFRESH_FRACTION": "0.2",
                "EMA_ALPHA": "0.3",
                "CACHE_PATH": cache_file,
                "CACHE_S3_BUCKET": "",
                "PREDICTIONS_PATH": pred_file,
            }
            with (
                patch.dict(os.environ, env_overrides, clear=False),
                patch.object(fs_example.pd, "read_parquet", return_value=live_df),
                patch.object(
                    fs_example.futuresearch,
                    "get_billing_balance",
                    new=AsyncMock(return_value=Mock(current_balance_dollars=20.0)),
                ),
                patch.object(
                    fs_example.futuresearch, "create_session", side_effect=fake_create_session
                ),
                patch.object(
                    fs_example,
                    "agent_map",
                    new=AsyncMock(return_value=fake_table_result),
                ) as mock_agent_map,
            ):
                # Stage 1: research-only updates cache without uploading.
                res1 = fs_example.run_pipeline(
                    mode="research", dry_run=False, api=api, model_id="model-123"
                )
                self.assertIsNone(res1)
                api.upload_predictions.assert_not_called()
                mock_agent_map.assert_awaited_once()
                # 105 tickers batched at 10 per row -> 11 FutureSearch rows with return_table=True.
                call_kwargs = mock_agent_map.await_args.kwargs
                self.assertTrue(call_kwargs["return_table"])
                self.assertEqual(len(call_kwargs["input"]), 11)
                saved = json.loads(Path(cache_file).read_text(encoding="utf-8"))
                self.assertEqual(len(saved["scores"]), 105)

                # Stage 2: submit-only reads cache, intersects live, and uploads.
                preds = fs_example.run_pipeline(
                    mode="submit", dry_run=False, api=api, model_id="model-123"
                )
                self.assertIsNotNone(preds)
                self.assertEqual(len(preds), 105)
                api.upload_predictions.assert_called_once_with(
                    pred_file, model_id="model-123"
                )
                uploaded = pd.read_csv(pred_file)
                self.assertEqual(list(uploaded.columns), ["numerai_ticker", "prediction"])
                self.assertEqual(len(uploaded), 105)
                self.assertGreater(uploaded["prediction"].min(), 0.0)
                self.assertLess(uploaded["prediction"].max(), 1.0)


if __name__ == "__main__":
    unittest.main()
