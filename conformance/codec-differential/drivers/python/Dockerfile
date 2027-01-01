# Python SDK decoder for the codec differential harness. requirements.txt
# pins the published package and its dependency closure by wheel hash.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt *.whl ./
RUN python -I -m pip install --isolated --disable-pip-version-check --no-cache-dir --root-user-action=ignore \
        --require-hashes --no-deps --only-binary :all: -r requirements.txt \
    && python -I -m pip check
COPY decode.py ./
USER 65534:65534
ENTRYPOINT ["python", "-I", "/app/decode.py"]
