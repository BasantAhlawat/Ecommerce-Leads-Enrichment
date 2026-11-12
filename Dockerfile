FROM python:3.12-slim

ARG INSTALL_PLAYWRIGHT=false
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt \
 && if [ "$INSTALL_PLAYWRIGHT" = "true" ]; then pip install playwright && playwright install --with-deps chromium; fi

COPY app ./app
COPY config ./config

RUN useradd --create-home appuser && mkdir -p /app/data /app/logs && chown -R appuser /app
USER appuser

ENV LEE_DATABASE_URL=sqlite:////app/data/leads.db \
    LEE_DATA_DIR=/app/data \
    LEE_LOG_DIR=/app/logs
EXPOSE 8000
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
