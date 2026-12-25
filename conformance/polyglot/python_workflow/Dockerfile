FROM python:3.12-slim

ARG DURABLE_WORKFLOW_PYTHON_SDK_VERSION
ARG FASTAVRO_PYTHON_VERSION=1.12.2

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DURABLE_WORKFLOW_PYTHON_SDK_VERSION=${DURABLE_WORKFLOW_PYTHON_SDK_VERSION}

WORKDIR /app

RUN set -eux; \
    test -n "$DURABLE_WORKFLOW_PYTHON_SDK_VERSION"; \
    pip install --no-cache-dir \
        --find-links "https://raw.githubusercontent.com/durable-workflow/.github/d6e7379bb260b7ae535f90b26987e773124503f7/conformance/ci-only/durable_workflow-2.65.0-py3-none-any.whl" \
        "fastavro==${FASTAVRO_PYTHON_VERSION}" \
        "durable-workflow==${DURABLE_WORKFLOW_PYTHON_SDK_VERSION}"

COPY workflow.py ./workflow.py
COPY child_workflows.py ./child_workflows.py
COPY timer_upgrades.py ./timer_upgrades.py
COPY activity_upgrades.py ./activity_upgrades.py
COPY replay_fixtures ./replay_fixtures

RUN python workflow.py --replay-fixtures

USER 65532:65532
CMD ["python", "workflow.py"]
