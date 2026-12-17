# Provides a working Python 3.13 environment (futuresearch requires Python >= 3.12).
FROM python:3.13

# Standard build arguments passed by `numerai node deploy/test`.
ARG NUMERAI_PUBLIC_ID
ENV NUMERAI_PUBLIC_ID=$NUMERAI_PUBLIC_ID

ARG NUMERAI_SECRET_KEY
ENV NUMERAI_SECRET_KEY=$NUMERAI_SECRET_KEY

ARG MODEL_ID
ENV MODEL_ID=$MODEL_ID

ARG SRC_PATH=.
ENV SRC_PATH=$SRC_PATH

# Optional runtime configuration (recommended to inject FUTURESEARCH_API_KEY
# via container environment / Secrets Manager rather than baking into an image).
ENV RUN_MODE=all
ENV FUTURESEARCH_MODE=agent_map
ENV FUTURESEARCH_EFFORT=low
ENV TICKERS_PER_ROW=10
ENV UNIVERSE_SIZE=150
ENV REFRESH_FRACTION=0.2
ENV EMA_ALPHA=0.3
ENV CACHE_PATH=./futuresearch_cache.json

ADD $SRC_PATH/requirements.txt .
RUN pip install -r requirements.txt --no-cache-dir

ADD $SRC_PATH .

CMD [ "python", "./predict.py" ]
