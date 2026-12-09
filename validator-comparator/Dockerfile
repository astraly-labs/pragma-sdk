# Built from the repository root:
#   docker build -f validator-comparator/Dockerfile -t validator-comparator .
FROM ghcr.io/astral-sh/uv:0.9.30@sha256:538e0b39736e7feae937a65983e49d2ab75e1559d35041f9878b7b7e51de91e4 AS uv

FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

FROM base AS builder

COPY --from=uv /uv /bin/uv
RUN apt-get update && \
    apt-get install --no-install-recommends -y gcc libgmp3-dev && \
    rm -rf /var/lib/apt/lists/*

COPY pragma-sdk/ /opt/pragma-sdk/
COPY pragma-utils/ /opt/pragma-utils/
COPY price-pusher/ /opt/price-pusher/
COPY validator-publisher/ /opt/validator-publisher/
COPY validator-comparator/ /opt/validator-comparator/
WORKDIR /opt/validator-comparator
RUN uv sync --frozen --no-dev --no-editable

FROM base AS final
RUN apt-get update && \
    apt-get install --no-install-recommends -y tini && \
    rm -rf /var/lib/apt/lists/* && \
    useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin comparator && \
    install -d -m 700 -o 10001 -g 10001 /data
COPY --from=builder /opt/validator-comparator/.venv /opt/validator-comparator/.venv
ENV PATH="/opt/validator-comparator/.venv/bin:${PATH}"
USER 10001
VOLUME /data
EXPOSE 9110
# PILOT_RPC_URL and MAINNET_RPC_URL come from the environment
ENTRYPOINT ["/usr/bin/tini", "--", "pragma-validator-compare"]
CMD ["run", "--network", "sepolia", "--db", "/data/comparator.sqlite"]
