FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    SOCWIKI_DATA_DIR=/data

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY socwiki ./socwiki
RUN pip install --no-cache-dir . \
    && useradd --no-create-home --uid 10001 --home-dir /data --shell /usr/sbin/nologin socwiki \
    && mkdir /data && chown socwiki:socwiki /data

USER socwiki
VOLUME /data
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
    CMD python -c "import urllib.request as u, sys; sys.exit(0 if u.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status == 200 else 1)"

CMD ["socwiki", "run", "--host", "0.0.0.0", "--port", "8080"]
