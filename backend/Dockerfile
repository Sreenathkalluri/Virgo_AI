FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 APP_ENV=production
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --system app
COPY *.py postgres_cache.sql postgres_knowledge.sql CHAT_RESPONSE_STYLE.md ./
COPY migrations/011_pms_records.sql ./migrations/
COPY routes ./routes
USER app
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-server-header"]
