FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements-runtime.txt .
RUN pip install -r requirements-runtime.txt

COPY hivemind_mesh ./hivemind_mesh
COPY scripts ./scripts
COPY config ./config

RUN useradd --create-home --uid 10001 hive && chown -R hive /app
USER hive

EXPOSE 5149 9101-9108 9201-9208
CMD ["sh", "-c", "exec python -m hivemind_mesh.hive --port ${PORT:-5149}"]
