FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    MAX_CONCURRENT=1 \
    MAX_FILE_SIZE=1000M

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py ./
COPY web ./web

RUN useradd --create-home app \
    && mkdir -p /app/downloads \
    && chown -R app:app /app

USER app

EXPOSE 8000

CMD ["python", "server.py"]
