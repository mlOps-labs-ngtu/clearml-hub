ARG PROXY_DOCKER_REGISTRY=""
ARG POETRY_VERSION="2.5.1"

FROM ${PROXY_DOCKER_REGISTRY:-docker.io}/python:3.14-slim-bookworm AS builder

ARG PIP_INDEX_URL
ARG POETRY_VERSION
ARG POETRY_EXTRAS=""

ENV POETRY_VIRTUALENVS_IN_PROJECT=true \
  POETRY_NO_INTERACTION=1

WORKDIR /opt/app

COPY pyproject.toml poetry.lock ./
RUN pip install --no-cache-dir "poetry==${POETRY_VERSION}" \
  && poetry install --only main ${POETRY_EXTRAS:+--extras $POETRY_EXTRAS} --no-root --no-interaction --no-ansi

FROM ${PROXY_DOCKER_REGISTRY:-docker.io}/python:3.14-slim-bookworm AS runtime

ENV DEBIAN_FRONTEND=noninteractive \
  PYTHONUNBUFFERED=1 \
  PYTHONPATH=/opt/app \
  PATH="/opt/app/.venv/bin:${PATH}"

WORKDIR /opt/app

COPY --from=builder /opt/app/.venv ./.venv
COPY src ./
COPY config.json .
COPY registry_config.json .

CMD ["python", "app.py"]
