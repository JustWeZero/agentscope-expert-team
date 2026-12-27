FROM python@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b AS base

FROM base AS wheels
ARG TARGETARCH
COPY requirements-runner.lock /build/
COPY deploy/runner/offline/${TARGETARCH}/ /build/wheels/
RUN python -I -m pip install --disable-pip-version-check --no-cache-dir \
    --no-index --only-binary=:all: --require-hashes --find-links=/build/wheels \
    -r /build/requirements-runner.lock && python -I -m pip check

FROM base
COPY --from=wheels /usr/local/lib/python3.12/site-packages/ /usr/local/lib/python3.12/site-packages/
LABEL aet.agentscope="2.0.13"
