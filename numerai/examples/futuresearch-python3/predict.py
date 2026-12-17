"""FutureSearch Classic v6 (Unity) prediction node example in Python 3.

Uses the FutureSearch Python SDK (`futuresearch.ops.agent_map` or
`futuresearch.ops.forecast`) to research a liquid US equity universe from
Numerai Classic `v6.0/live.parquet`, maintains a rolling EMA-smoothed score
cache (local JSON or S3) to control API spend and Classic v6 neutral churn,
and uploads strictly (0, 1)-ranked predictions keyed by `numerai_ticker`.

Execution modes (`--mode` or `RUN_MODE` env var):
  - `research`: refresh due tickers via FutureSearch and persist updated cache.
                Run hours before the 12:00 UTC round open so long batches do
                not race the 1-hour weekday submission window.
  - `submit`:   intersect cached scores with the newly opened `v6.0/live.parquet`,
                rank strictly into (0, 1), and upload in seconds.
  - `all`:      run `research` followed by `submit` (default, works out of the
                box with `numerai node test`).
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError
import futuresearch
from futuresearch.ops import ForecastEffortLevel, agent_map, forecast
from futuresearch.task import EffortLevel
import numerapi
import pandas as pd
from pydantic import BaseModel, Field

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

TOURNAMENT = 8
DATA_VERSION = "v6.0"
MIN_LIVE_TICKERS = 100

DEFAULT_MODEL_ID = None
DEFAULT_PUBLIC_ID = None
DEFAULT_SECRET_KEY = None

MODEL_ID = os.getenv("MODEL_ID", DEFAULT_MODEL_ID)
napi = numerapi.NumerAPI(
    public_id=os.getenv("NUMERAI_PUBLIC_ID", DEFAULT_PUBLIC_ID),
    secret_key=os.getenv("NUMERAI_SECRET_KEY", DEFAULT_SECRET_KEY),
)

DEFAULT_TICKERS_FILE = str(Path(__file__).resolve().parent / "tickers.txt")

AGENT_MAP_TASK = (
    "Research this publicly traded US company's recent fundamentals, earnings "
    "revisions, guidance, valuation relative to sector peers, recent news "
    "catalysts, and 1-to-3 month price/sentiment momentum. Return a forward "
    "20-trading-day market-relative return attractiveness score between -1.0 "
    "(strongly expected to underperform the US equity market) and +1.0 "
    "(strongly expected to outperform the US equity market), with 0.0 neutral. "
    "Use fine-grained decimal values (e.g., -0.42, 0.17, 0.63) so stocks can "
    "be cleanly ranked cross-sectionally."
)

AGENT_MAP_BATCH_TASK = (
    "For EACH publicly traded US ticker listed in the `tickers` column, research "
    "recent fundamentals, earnings revisions, guidance, valuation relative to "
    "peers, recent news catalysts, and 1-to-3 month price/sentiment momentum. "
    "Compare the tickers in this batch cross-sectionally and return one record "
    "per ticker using the exact `numerai_ticker` string from the input list "
    "(e.g., 'AAPL US') with a forward 20-trading-day market-relative return "
    "attractiveness `score` between -1.0 (strongly expected to underperform) "
    "and +1.0 (strongly expected to outperform), with 0.0 neutral. Use "
    "fine-grained decimal values (e.g., -0.42, 0.17, 0.63) so stocks rank "
    "cleanly."
)

FORECAST_CONTEXT = (
    "Each row asks for the 20-trading-day excess return of a liquid US equity "
    "relative to the S&P 500 index, expressed in percentage points (e.g., +2.5 "
    "means outperforming the S&P 500 by 2.5 percentage points over the next 20 "
    "trading days)."
)


class EquitySignal(BaseModel):
    """Structured per-ticker score returned by `futuresearch.ops.agent_map`."""

    score: float = Field(
        ge=-1.0,
        le=1.0,
        description=(
            "Expected 20-trading-day market-relative return signal from -1.0 "
            "(strong underperformance) to +1.0 (strong outperformance)."
        ),
    )
    rationale: str = Field(
        description="Concise summary of the key fundamental and catalyst drivers."
    )


class BatchEquitySignal(BaseModel):
    """Structured item returned per ticker by batched `agent_map(return_table=True)`."""

    numerai_ticker: str = Field(
        description="Exact Numerai ticker from the input batch (e.g., 'AAPL US')."
    )
    score: float = Field(
        ge=-1.0,
        le=1.0,
        description=(
            "Expected 20-trading-day market-relative return signal from -1.0 "
            "(strong underperformance) to +1.0 (strong outperformance)."
        ),
    )
    rationale: str = Field(
        description="Concise summary of the key fundamental and catalyst drivers."
    )


def ensure_futuresearch_api_key() -> str:
    """Ensure FUTURESEARCH_API_KEY is available in the process environment.

    Reads `FUTURESEARCH_API_KEY` directly, or fetches it from AWS Secrets
    Manager when `FUTURESEARCH_SECRET_ARN` is configured.
    """
    api_key = os.getenv("FUTURESEARCH_API_KEY")
    if api_key:
        return api_key

    secret_arn = os.getenv("FUTURESEARCH_SECRET_ARN")
    if secret_arn:
        region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1"
        client = boto3.client("secretsmanager", region_name=region)
        resp = client.get_secret_value(SecretId=secret_arn)
        secret_str = resp.get("SecretString", "").strip()
        try:
            parsed = json.loads(secret_str)
            if isinstance(parsed, dict):
                api_key = (
                    parsed.get("FUTURESEARCH_API_KEY")
                    or parsed.get("api_key")
                    or next(iter(parsed.values()), "")
                )
            else:
                api_key = str(parsed)
        except json.JSONDecodeError:
            api_key = secret_str
        if api_key:
            os.environ["FUTURESEARCH_API_KEY"] = api_key
            return api_key

    raise RuntimeError(
        "FUTURESEARCH_API_KEY is not set (and FUTURESEARCH_SECRET_ARN was not provided)."
    )


def load_live_tickers(api: numerapi.NumerAPI) -> list[str]:
    """Download `v6.0/live.parquet` and return unique non-null `numerai_ticker` values."""
    dataset_path = f"{DATA_VERSION}/live.parquet"
    logger.info("Downloading %s", dataset_path)
    api.download_dataset(dataset_path)
    live_df = pd.read_parquet(dataset_path, columns=["numerai_ticker"])
    tickers = (
        live_df["numerai_ticker"]
        .dropna()
        .astype(str)
        .str.strip()
        .drop_duplicates()
        .tolist()
    )
    logger.info("Loaded %d live tickers from %s", len(tickers), dataset_path)
    return tickers


def load_curated_tickers(tickers_file: str = DEFAULT_TICKERS_FILE) -> list[str]:
    """Read curated liquid tickers (one `numerai_ticker` per line)."""
    path = Path(tickers_file)
    if not path.exists():
        return []
    tickers: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            tickers.append(line)
    return tickers


def select_universe(
    live_tickers: list[str],
    universe_size: int = 150,
    curated_tickers: list[str] | None = None,
) -> list[str]:
    """Pick a deterministic target universe of at least `MIN_LIVE_TICKERS` live tickers."""
    if universe_size < MIN_LIVE_TICKERS:
        raise ValueError(
            f"universe_size ({universe_size}) must be at least {MIN_LIVE_TICKERS}"
        )

    live_set = set(live_tickers)
    selected: list[str] = []
    seen: set[str] = set()

    for ticker in curated_tickers or []:
        if ticker in live_set and ticker not in seen:
            selected.append(ticker)
            seen.add(ticker)
            if len(selected) >= universe_size:
                return selected

    # Deterministically top up with remaining US tickers, then any other live tickers.
    us_remaining = sorted(t for t in live_set if t.endswith(" US") and t not in seen)
    for ticker in us_remaining:
        selected.append(ticker)
        seen.add(ticker)
        if len(selected) >= universe_size:
            return selected

    other_remaining = sorted(t for t in live_set if t not in seen)
    for ticker in other_remaining:
        selected.append(ticker)
        seen.add(ticker)
        if len(selected) >= universe_size:
            return selected

    if len(selected) < MIN_LIVE_TICKERS:
        raise RuntimeError(
            f"Only {len(selected)} live tickers available; need at least {MIN_LIVE_TICKERS}."
        )
    return selected


def load_cache(
    cache_path: str = "./futuresearch_cache.json",
    s3_bucket: str | None = None,
    s3_key: str = "futuresearch/score_cache.json",
) -> dict[str, dict[str, Any]]:
    """Load persisted per-ticker score cache from S3 (if configured) or local JSON."""
    if s3_bucket:
        s3 = boto3.client("s3")
        try:
            obj = s3.get_object(Bucket=s3_bucket, Key=s3_key)
            payload = json.loads(obj["Body"].read().decode("utf-8"))
            scores = payload.get("scores", {})
            logger.info(
                "Loaded %d cached scores from s3://%s/%s", len(scores), s3_bucket, s3_key
            )
            return scores
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "404", "NotFound"):
                logger.info(
                    "No existing cache at s3://%s/%s; starting fresh", s3_bucket, s3_key
                )
                return {}
            raise

    path = Path(cache_path)
    if not path.exists():
        logger.info("No local cache at %s; starting fresh", path)
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    scores = payload.get("scores", {})
    logger.info("Loaded %d cached scores from %s", len(scores), path)
    return scores


def save_cache(
    scores: dict[str, dict[str, Any]],
    cache_path: str = "./futuresearch_cache.json",
    s3_bucket: str | None = None,
    s3_key: str = "futuresearch/score_cache.json",
) -> None:
    """Persist per-ticker score cache to S3 (if configured) and/or local JSON."""
    payload = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "scores": scores,
    }
    encoded = json.dumps(payload, indent=2, sort_keys=True)

    if s3_bucket:
        s3 = boto3.client("s3")
        s3.put_object(
            Bucket=s3_bucket,
            Key=s3_key,
            Body=encoded.encode("utf-8"),
            ContentType="application/json",
        )
        logger.info(
            "Saved %d cached scores to s3://%s/%s", len(scores), s3_bucket, s3_key
        )
        return

    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(encoded, encoding="utf-8")
    logger.info("Saved %d cached scores to %s", len(scores), path)


def select_tickers_to_refresh(
    universe: list[str],
    cache: dict[str, dict[str, Any]],
    refresh_fraction: float = 0.2,
    max_rows_per_run: int | None = None,
) -> list[str]:
    """Choose which tickers to send to FutureSearch on this run.

    While fewer than `MIN_LIVE_TICKERS` universe tickers are cached (cold
    start), unscored tickers are prioritized so the model reaches valid Classic
    v6 coverage. Once populated, refreshes `ceil(len(universe) *
    refresh_fraction)` tickers per run while always reserving budget for the
    stalest cached tickers so persistently failing unscored rows cannot starve
    rolling refreshes.
    """
    unscored = [t for t in universe if t not in cache or cache[t].get("score") is None]
    scored_sorted = sorted(
        (t for t in universe if t in cache and cache[t].get("score") is not None),
        key=lambda t: (str(cache[t].get("updated_at", "")), t),
    )

    if len(scored_sorted) < MIN_LIVE_TICKERS:
        batch = unscored
    else:
        fraction = max(0.0, min(1.0, refresh_fraction))
        if fraction == 0.0:
            return []
        refresh_count = max(1, math.ceil(len(universe) * fraction))
        if unscored and refresh_count > 1:
            unscored_quota = min(len(unscored), max(1, refresh_count // 2))
            stale_quota = refresh_count - unscored_quota
            batch = unscored[:unscored_quota] + scored_sorted[:stale_quota]
        elif unscored:
            batch = scored_sorted[:1]
        else:
            batch = scored_sorted[:refresh_count]

    if max_rows_per_run is not None and max_rows_per_run > 0:
        batch = batch[:max_rows_per_run]
    return batch


def _ticker_to_symbol(numerai_ticker: str) -> str:
    """Convert `AAPL US` -> `AAPL` for cleaner web research prompts."""
    return numerai_ticker.split()[0] if numerai_ticker else numerai_ticker


def _chunk_tickers(tickers: list[str], chunk_size: int) -> list[list[str]]:
    """Split tickers into fixed-size batches for multi-ticker FutureSearch rows."""
    if chunk_size < 1:
        raise ValueError(f"tickers_per_row ({chunk_size}) must be >= 1")
    return [tickers[i : i + chunk_size] for i in range(0, len(tickers), chunk_size)]


def _extract_valid_scores(
    result_df: pd.DataFrame,
    mode: str,
    allowed_tickers: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Extract valid numeric scores from a FutureSearch result DataFrame.

    Isolates partial failures (`_status == "failed"`), normalizes ticker names
    against `allowed_tickers` when provided, and drops NaN/inf rows.
    """
    if result_df.empty or "numerai_ticker" not in result_df.columns:
        return {}

    df = result_df.copy()
    if "_status" in df.columns:
        failed_mask = df["_status"].astype(str).str.lower() == "failed"
        failed_count = int(failed_mask.sum())
        if failed_count:
            logger.warning("Ignoring %d failed FutureSearch rows", failed_count)
        df = df.loc[~failed_mask]

    if df.empty:
        return {}

    if mode == "agent_map":
        if "score" not in df.columns:
            raise KeyError("FutureSearch agent_map result is missing 'score' column")
        raw_scores = pd.to_numeric(df["score"], errors="coerce")
    elif mode == "forecast":
        percentile_cols = [
            col
            for col in (
                "excess_return_20d_p25",
                "excess_return_20d_p50",
                "excess_return_20d_p75",
            )
            if col in df.columns
        ]
        if not percentile_cols:
            raise KeyError(
                "FutureSearch forecast result is missing 'excess_return_20d_p50' column"
            )
        numeric_cols = df[percentile_cols].apply(pd.to_numeric, errors="coerce")
        raw_scores = numeric_cols.mean(axis=1)
    else:
        raise ValueError(f"Unsupported FUTURESEARCH_MODE: {mode}")

    canonical_by_upper: dict[str, str] = {}
    canonical_by_symbol: dict[str, str] = {}
    if allowed_tickers is not None:
        for t in allowed_tickers:
            canonical_by_upper[t.upper()] = t
            sym = _ticker_to_symbol(t).upper()
            if sym not in canonical_by_symbol:
                canonical_by_symbol[sym] = t

    extracted: dict[str, dict[str, Any]] = {}
    for idx, val in raw_scores.items():
        if pd.isna(val) or not math.isfinite(float(val)):
            continue
        raw_ticker = str(df.loc[idx, "numerai_ticker"]).strip()
        if allowed_tickers is not None:
            upper = raw_ticker.upper()
            ticker = canonical_by_upper.get(upper) or canonical_by_symbol.get(
                _ticker_to_symbol(upper)
            )
            if ticker is None:
                continue
        else:
            ticker = raw_ticker
        rationale = ""
        if "rationale" in df.columns and pd.notna(df.loc[idx, "rationale"]):
            rationale = str(df.loc[idx, "rationale"])
        extracted[ticker] = {
            "raw_score": float(val),
            "rationale": rationale,
        }
    return extracted


async def _run_futuresearch_async(
    tickers: list[str],
    mode: str = "agent_map",
    effort: str = "low",
    tickers_per_row: int = 10,
) -> dict[str, dict[str, Any]]:
    """Call FutureSearch asynchronously for a batch of tickers."""
    if not tickers:
        return {}

    try:
        balance = await futuresearch.get_billing_balance()
        if balance.current_balance_dollars is not None:
            logger.info(
                "FutureSearch billing balance: $%.2f", balance.current_balance_dollars
            )
    except Exception as exc:
        logger.debug("Skipping billing balance check: %s", exc)

    as_of_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    session_name = f"numerai-v6-{mode}-{as_of_date}"

    async with futuresearch.create_session(name=session_name) as session:
        if mode == "agent_map":
            effort_enum = EffortLevel(effort.lower())
            if tickers_per_row > 1:
                chunks = _chunk_tickers(tickers, tickers_per_row)
                input_df = pd.DataFrame(
                    [
                        {
                            "batch_id": idx + 1,
                            "tickers": ", ".join(chunk),
                            "as_of_date": as_of_date,
                        }
                        for idx, chunk in enumerate(chunks)
                    ]
                )
                logger.info(
                    "Running batched FutureSearch agent_map: %d tickers across %d rows "
                    "(tickers_per_row=%d, effort=%s)",
                    len(tickers),
                    len(chunks),
                    tickers_per_row,
                    effort_enum.value,
                )
                result = await agent_map(
                    task=AGENT_MAP_BATCH_TASK,
                    session=session,
                    input=input_df,
                    response_model=BatchEquitySignal,
                    return_table=True,
                    effort_level=effort_enum,
                )
            else:
                input_df = pd.DataFrame(
                    [
                        {
                            "numerai_ticker": ticker,
                            "symbol": _ticker_to_symbol(ticker),
                            "as_of_date": as_of_date,
                        }
                        for ticker in tickers
                    ]
                )
                logger.info(
                    "Running FutureSearch agent_map on %d tickers (effort=%s)",
                    len(tickers),
                    effort_enum.value,
                )
                result = await agent_map(
                    task=AGENT_MAP_TASK,
                    session=session,
                    input=input_df,
                    response_model=EquitySignal,
                    effort_level=effort_enum,
                )
        elif mode == "forecast":
            input_df = pd.DataFrame(
                [
                    {
                        "numerai_ticker": ticker,
                        "symbol": _ticker_to_symbol(ticker),
                        "question": (
                            f"As of {as_of_date}, what will be the 20-trading-day "
                            f"excess return (in percentage points vs the S&P 500) "
                            f"of {_ticker_to_symbol(ticker)} ({ticker})?"
                        ),
                    }
                    for ticker in tickers
                ]
            )
            effort_enum = ForecastEffortLevel(effort.lower())
            logger.info(
                "Running FutureSearch forecast on %d tickers (effort=%s)",
                len(tickers),
                effort_enum.value,
            )
            result = await forecast(
                input=input_df,
                context=FORECAST_CONTEXT,
                session=session,
                forecast_type="numeric",
                output_field="excess_return_20d",
                units="percent",
                effort_level=effort_enum,
            )
        else:
            raise ValueError(f"Unsupported FUTURESEARCH_MODE: {mode}")

    if result.error:
        logger.warning("FutureSearch reported task-level error: %s", result.error)
    return _extract_valid_scores(result.data, mode=mode, allowed_tickers=tickers)


def score_tickers(
    tickers: list[str],
    mode: str = "agent_map",
    effort: str = "low",
    tickers_per_row: int = 10,
) -> dict[str, dict[str, Any]]:
    """Synchronous wrapper around FutureSearch scoring."""
    if not tickers:
        return {}
    ensure_futuresearch_api_key()
    return asyncio.run(
        _run_futuresearch_async(
            tickers,
            mode=mode,
            effort=effort,
            tickers_per_row=tickers_per_row,
        )
    )


def merge_scores_into_cache(
    cache: dict[str, dict[str, Any]],
    new_scores: dict[str, dict[str, Any]],
    ema_alpha: float = 0.3,
    mode: str = "agent_map",
    now_iso: str | None = None,
) -> dict[str, dict[str, Any]]:
    """EMA-blend newly fetched scores into the cache to limit neutral churn."""
    if not 0.0 < ema_alpha <= 1.0:
        raise ValueError(f"ema_alpha ({ema_alpha}) must be in (0, 1]")

    timestamp = now_iso or datetime.now(timezone.utc).isoformat()
    updated = {k: dict(v) for k, v in cache.items()}

    for ticker, item in new_scores.items():
        raw_score = float(item["raw_score"])
        prev = updated.get(ticker)
        if prev is not None and prev.get("score") is not None:
            blended = ema_alpha * raw_score + (1.0 - ema_alpha) * float(prev["score"])
        else:
            blended = raw_score
        updated[ticker] = {
            "score": blended,
            "raw_score": raw_score,
            "updated_at": timestamp,
            "mode": mode,
            "rationale": item.get("rationale", ""),
        }
    return updated


def build_predictions(
    live_tickers: list[str],
    cache: dict[str, dict[str, Any]],
    min_tickers: int = MIN_LIVE_TICKERS,
) -> pd.DataFrame:
    """Intersect cached scores with live tickers and rank strictly into (0, 1)."""
    live_set = set(live_tickers)
    rows = []
    for ticker, entry in cache.items():
        if ticker not in live_set:
            continue
        score = entry.get("score")
        if score is None:
            continue
        val = float(score)
        if not math.isfinite(val):
            continue
        rows.append({"numerai_ticker": ticker, "score": val})

    if len(rows) < min_tickers:
        raise RuntimeError(
            f"Only {len(rows)} live tickers have valid cached scores; "
            f"Classic v6 requires at least {min_tickers}."
        )

    df = pd.DataFrame(rows).sort_values("numerai_ticker").set_index("numerai_ticker")
    # Strict (0, 1) percentile rank: average rank / (N + 1) never hits 0.0 or 1.0.
    ranked = df["score"].rank(method="average") / (len(df) + 1)
    return pd.DataFrame({"prediction": ranked}, index=df.index)


def submit(
    predictions: pd.DataFrame,
    predict_output_path: str = "predictions.csv",
    model_id: str | None = None,
    api: numerapi.NumerAPI | None = None,
) -> None:
    """Write `numerai_ticker,prediction` CSV and upload to Numerai Classic v6."""
    client = api or napi
    logger.info(
        "Writing %d predictions to %s and uploading for model_id=%s",
        len(predictions),
        predict_output_path,
        model_id,
    )
    include_index = predictions.index.name is not None
    predictions.to_csv(predict_output_path, index=include_index)
    client.upload_predictions(predict_output_path, model_id=model_id)


def run_pipeline(
    mode: str = "all",
    dry_run: bool = False,
    api: numerapi.NumerAPI | None = None,
    model_id: str | None = None,
) -> pd.DataFrame | None:
    """Run `research`, `submit`, or `all` using environment-driven settings."""
    client = api or napi
    resolved_model_id = model_id if model_id is not None else MODEL_ID

    fs_mode = os.getenv("FUTURESEARCH_MODE", "agent_map").strip().lower()
    fs_effort = os.getenv("FUTURESEARCH_EFFORT", "low").strip().lower()
    tickers_per_row = int(os.getenv("TICKERS_PER_ROW", "10"))
    universe_size = int(os.getenv("UNIVERSE_SIZE", "150"))
    refresh_fraction = float(os.getenv("REFRESH_FRACTION", "0.2"))
    max_rows_env = os.getenv("MAX_ROWS_PER_RUN", "").strip()
    max_rows_per_run = int(max_rows_env) if max_rows_env else None
    ema_alpha = float(os.getenv("EMA_ALPHA", "0.3"))
    tickers_file = os.getenv("TICKERS_FILE", DEFAULT_TICKERS_FILE)
    cache_path = os.getenv("CACHE_PATH", "./futuresearch_cache.json")
    s3_bucket = os.getenv("CACHE_S3_BUCKET", "").strip() or None
    s3_key = os.getenv("CACHE_S3_KEY", "futuresearch/score_cache.json").strip()
    output_path = os.getenv("PREDICTIONS_PATH", "predictions.csv")

    live_tickers = load_live_tickers(client)
    cache = load_cache(cache_path=cache_path, s3_bucket=s3_bucket, s3_key=s3_key)

    if mode in ("research", "all"):
        curated = load_curated_tickers(tickers_file)
        universe = select_universe(
            live_tickers=live_tickers,
            universe_size=universe_size,
            curated_tickers=curated,
        )
        to_refresh = select_tickers_to_refresh(
            universe=universe,
            cache=cache,
            refresh_fraction=refresh_fraction,
            max_rows_per_run=max_rows_per_run,
        )
        logger.info(
            "Universe=%d, cached=%d, refreshing=%d tickers",
            len(universe),
            len(cache),
            len(to_refresh),
        )
        if to_refresh:
            new_scores = score_tickers(
                to_refresh,
                mode=fs_mode,
                effort=fs_effort,
                tickers_per_row=tickers_per_row,
            )
            logger.info(
                "FutureSearch returned %d/%d valid scores",
                len(new_scores),
                len(to_refresh),
            )
            cache = merge_scores_into_cache(
                cache=cache,
                new_scores=new_scores,
                ema_alpha=ema_alpha,
                mode=fs_mode,
            )
            save_cache(
                cache,
                cache_path=cache_path,
                s3_bucket=s3_bucket,
                s3_key=s3_key,
            )

    if mode in ("submit", "all"):
        predictions = build_predictions(live_tickers=live_tickers, cache=cache)
        if dry_run:
            predictions.to_csv(output_path, index=True)
            logger.info(
                "Dry run complete: wrote %d predictions to %s (upload skipped)",
                len(predictions),
                output_path,
            )
        else:
            submit(
                predictions,
                predict_output_path=output_path,
                model_id=resolved_model_id,
                api=client,
            )
        return predictions

    return None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="FutureSearch Numerai Classic v6 prediction node"
    )
    parser.add_argument(
        "--mode",
        choices=("all", "research", "submit"),
        default=os.getenv("RUN_MODE", "all").strip().lower(),
        help="Pipeline stage to run (default: RUN_MODE env var or 'all').",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate predictions.csv without uploading to Numerai.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run_pipeline(mode=args.mode, dry_run=args.dry_run)
