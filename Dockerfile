FROM python:3.12-slim

# tzdata so dates use Edmonton time
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY server.py codes.csv ./
COPY public ./public

# The database lives in /data (mount a volume there)
RUN useradd --system --uid 10001 vale && mkdir /data && chown vale /data
USER vale

ENV DB_PATH=/data/vale.db HOST=0.0.0.0 PORT=8080 TRUST_PROXY=1
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)" || exit 1

CMD ["python3", "server.py"]
