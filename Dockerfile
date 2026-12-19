# Disposable invoice API used only inside a per-attempt internal recovery network.
FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN addgroup -S app && adduser -S -G app -u 10001 app \
    && pip install "psycopg[binary]==3.3.10"

WORKDIR /app
COPY clawback/invoice_app.py /app/invoice_app.py

USER app
CMD ["python", "/app/invoice_app.py"]
