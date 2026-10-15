FROM node:20-alpine AS console-builder

WORKDIR /app/frontend/console

COPY frontend/console/package*.json ./
RUN npm ci

COPY frontend/console ./
RUN mkdir -p /app/app/static/console && npm run build


FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Even read-only tools create a Git-backed task snapshot before reading files.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY . .
COPY --from=console-builder /app/app/static/console ./app/static/console

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
