FROM python:3.12-slim AS builder
WORKDIR /build
RUN pip install --no-cache-dir build
COPY pyproject.toml README.md ./
COPY associateflow ./associateflow
RUN python -m build --wheel --outdir /dist

FROM python:3.12-slim AS runtime
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONHASHSEED=0
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin af
WORKDIR /app
COPY --from=builder /dist/*.whl /tmp/
RUN pip install --no-cache-dir "$(ls /tmp/*.whl)" && rm -rf /tmp/*.whl
USER 10001
EXPOSE 8200
HEALTHCHECK --interval=15s --timeout=3s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8200/healthz',timeout=2).status==200 else 1)"
CMD ["uvicorn", "associateflow.api:app", "--host", "0.0.0.0", "--port", "8200"]
