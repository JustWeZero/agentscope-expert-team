FROM python@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b AS base
FROM base AS wheels
ARG TARGETARCH
COPY deploy/compose/offline/${TARGETARCH}/ /build/
RUN python -I -m pip install --disable-pip-version-check --no-cache-dir \
    --no-index --only-binary=:all: --require-hashes --find-links=/build \
    -r /build/requirements.txt && python -I -m pip check

FROM base
COPY --from=wheels /usr/local/lib/python3.12/site-packages/ /usr/local/lib/python3.12/site-packages/
COPY --from=wheels --chmod=755 /build/docker /usr/local/bin/docker
WORKDIR /aet
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY app app
COPY db db
COPY ops/ ops/
COPY contracts contracts
COPY examples examples
COPY deploy/runner/guest.py deploy/runner/
COPY deploy/compose/*.py deploy/compose/*.sql deploy/compose/
CMD ["python", "-m", "deploy.compose.service", "api"]
