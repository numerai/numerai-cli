# FutureSearch Classic v6 Example (`futuresearch-python3`)

This example uses the [FutureSearch](https://futuresearch.ai) Python SDK to research liquid US equities from Numerai Classic `v6.0/live.parquet` (`numerai_ticker`), smooth scores across daily runs, and submit strictly `(0, 1)`-ranked predictions to Numerai Classic (tournament `8`).

## Why this architecture

- **Partial coverage (`>= 100` live tickers):** Classic v6 ("Unity") accepts real tickers (`numerai_ticker`) down to 100 live tickers. Scoring a focused liquid universe (default `150` tickers from `tickers.txt`) avoids paying to research all ~7,000 stocks every day.
- **Rolling refresh + EMA smoothing:** Classic v6 applies a neutral-churn penalty against your previous 5 on-time rounds, and re-scoring every stock from scratch daily is both noisy and expensive. After an initial cold-start pass, each daily run refreshes only the stalest `REFRESH_FRACTION` (default `0.2`, ~30 tickers/day) and EMA-blends (`EMA_ALPHA=0.3`) new scores into the persistent cache.
- **Two-stage scheduling for the 1-hour weekday window:** Weekday rounds open no earlier than 12:00 UTC and close no earlier than 13:00 UTC. Run `--mode research` a few hours before round open (persisting scores to S3 via `CACHE_S3_BUCKET`), then run `--mode submit` right after 12:00 UTC (or via Numerai's round-open webhook) to intersect cached scores with the freshly opened `v6.0/live.parquet` and upload in seconds.

## Configuration

| Environment Variable | Default | Description |
| --- | --- | --- |
| `FUTURESEARCH_API_KEY` | *(required)* | FutureSearch API key (or set `FUTURESEARCH_SECRET_ARN` for AWS Secrets Manager) |
| `NUMERAI_PUBLIC_ID` | *(required for upload)* | Numerai API public ID |
| `NUMERAI_SECRET_KEY` | *(required for upload)* | Numerai API secret key |
| `MODEL_ID` | *(required for upload)* | Numerai Classic model UUID |
| `RUN_MODE` | `all` | `research`, `submit`, or `all` |
| `FUTURESEARCH_MODE` | `agent_map` | `agent_map` (cheaper per-row web research + Pydantic score) or `forecast` (numeric percentiles) |
| `FUTURESEARCH_EFFORT` | `low` | `low`, `medium`, or `high` (`forecast` supports `low` or `high`) |
| `UNIVERSE_SIZE` | `150` | Number of live tickers to cover (`>= 100`) |
| `REFRESH_FRACTION` | `0.2` | Fraction of cached universe refreshed per daily run |
| `MAX_ROWS_PER_RUN` | *(unset)* | Optional hard cap on FutureSearch rows per run |
| `EMA_ALPHA` | `0.3` | Weight on new FutureSearch score when blending with cached score |
| `CACHE_PATH` | `./futuresearch_cache.json` | Local cache file path (used when `CACHE_S3_BUCKET` is unset) |
| `CACHE_S3_BUCKET` | *(unset)* | S3 bucket for persistent score cache across container runs |
| `CACHE_S3_KEY` | `futuresearch/score_cache.json` | S3 object key for the score cache |

## Quick start

```shell
numerai copy-example --example futuresearch-python3
cd futuresearch-python3
pip install -r requirements.txt

# Local dry run (writes predictions.csv without uploading)
export FUTURESEARCH_API_KEY="your-key"
python predict.py --mode all --dry-run
```

For cloud deployment with `numerai-cli`:

```shell
numerai node -m <your-classic-model> config --example futuresearch-python3
numerai node -m <your-classic-model> deploy
```

> **Note:** Inject `FUTURESEARCH_API_KEY` (or `FUTURESEARCH_SECRET_ARN`) and `CACHE_S3_BUCKET` into your container runtime (for example, via AWS Batch job definition environment variables / Secrets Manager) rather than hardcoding secrets in your `Dockerfile`.
