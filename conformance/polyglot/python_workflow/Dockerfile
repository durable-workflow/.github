FROM python:3.12-slim

ARG DURABLE_WORKFLOW_PYTHON_SDK_VERSION

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DURABLE_WORKFLOW_PYTHON_SDK_VERSION=${DURABLE_WORKFLOW_PYTHON_SDK_VERSION}

WORKDIR /app

RUN set -eux; \
    test -n "$DURABLE_WORKFLOW_PYTHON_SDK_VERSION"; \
    pip install --no-cache-dir \
        "durable-workflow==${DURABLE_WORKFLOW_PYTHON_SDK_VERSION}"

COPY workflow.py ./workflow.py
COPY child_workflows.py ./child_workflows.py
COPY timer_upgrades.py ./timer_upgrades.py
COPY replay_fixtures ./replay_fixtures

RUN python workflow.py --replay-fixtures

USER 65532:65532
CMD ["python", "workflow.py"]
