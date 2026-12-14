FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       tesseract-ocr \
       tesseract-ocr-rus \
       tesseract-ocr-eng \
       tzdata \
       ca-certificates \
    && tesseract --list-langs | grep -qx 'rus' \
    && tesseract --list-langs | grep -qx 'eng' \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py database.py schedule.py ./

CMD ["sh", "-c", "uvicorn bot:app --host 0.0.0.0 --port ${PORT:-10000}"]
