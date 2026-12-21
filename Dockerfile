FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    DB_PATH=/data/invoice.db \
    TZ=Europe/Sofia

# fonts-dejavu-core: кирилица в PDF; mdbtools: Microinvest .mdb; tesseract + poppler: OCR на разходни фактури
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core tzdata mdbtools ca-certificates \
      tesseract-ocr tesseract-ocr-bul tesseract-ocr-eng poppler-utils \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ .

RUN useradd -u 1000 -m invoice && mkdir -p /data && chown invoice /data
USER invoice
VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"

# 1 worker с нишки: SQLite + опашка за запис без конфликти между процеси
CMD ["gunicorn", "-b", "0.0.0.0:8080", "-w", "1", "--threads", "8", "--timeout", "300", "--access-logfile", "-", "app:app"]
