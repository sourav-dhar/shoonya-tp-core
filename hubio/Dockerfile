# The hub-io image: the only part of the platform that talks to Hugging Face. Build from the repository root:
#   docker build -f hubio/Dockerfile -t shoonya-hubio .                      # the worker (default target)
#   docker build -f hubio/Dockerfile --target test -t shoonya-hubio-test .   # the worker plus the tests
# The base is pinned by digest: the newest python:3.12-slim at least two weeks old on 2026-12-22.
FROM python:3.12.15-slim@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704 AS base

# HF_HUB_DISABLE_XET: the native Xet transfer opens its own connections, past the egress guard (hubio/egress.py).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONNOUSERSITE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    HF_HOME=/tmp/hf \
    HF_HUB_DISABLE_XET=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    HF_HUB_DISABLE_IMPLICIT_TOKEN=1

RUN useradd --uid 10001 --user-group --no-create-home --home-dir /tmp --shell /usr/sbin/nologin hubio \
    && install -d -o 10001 -g 10001 -m 750 /var/lib/shoonya-hub

COPY hubio/requirements.txt /app/hubio/requirements.txt
RUN pip install --require-hashes --only-binary=:all: -r /app/hubio/requirements.txt

# the layout of the repository, so that hubio/contract.py finds the contract in both
COPY hub-contract.json /app/hub-contract.json
COPY hubio/hubio /app/hubio/hubio
WORKDIR /app/hubio

FROM base AS test
COPY hubio/requirements-test.txt /app/hubio/requirements-test.txt
RUN pip install --require-hashes --only-binary=:all: -r /app/hubio/requirements-test.txt
COPY hubio/pytest.ini /app/hubio/pytest.ini
COPY hubio/tests /app/hubio/tests
USER 10001
CMD ["python", "-m", "pytest", "-q"]

# last, so it is the default target
FROM base AS runtime
USER 10001
CMD ["celery", "-A", "hubio.app", "worker", "--queues=hubio", "--concurrency=1", "--loglevel=info"]
