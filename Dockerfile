FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    JOBS_DIR=/tmp/vidjobs

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app.py index.html ./

RUN useradd -m appuser && chown -R appuser /app
USER appuser

EXPOSE 7860
CMD ["gunicorn", "-w", "1", "--threads", "16", "-b", "0.0.0.0:7860", "--timeout", "120", "app:app"]
