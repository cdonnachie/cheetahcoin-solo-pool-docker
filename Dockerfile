# Cheetahcoin solo pool: a stratum v1 server for SHA256d miners and its page. Python, aiohttp only.
FROM python:3.12-alpine

LABEL org.opencontainers.image.title="Cheetahcoin Solo Pool" \
      org.opencontainers.image.source="https://github.com/cdonnachie/cheetahcoin-solo-pool-docker" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && install -d -o 1000 -g 1000 /data
COPY chtapool ./chtapool

ENV PYTHONUNBUFFERED=1 DATA_DIR=/data
USER 1000:1000
# Stratum, page
EXPOSE 54327 3000
CMD ["python", "-m", "chtapool"]
