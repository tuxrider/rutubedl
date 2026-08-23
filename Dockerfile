FROM python:3.12-slim

# ffmpeg нужен для конвертации в MP3
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Объёмы для скачанных файлов и БД
VOLUME ["/app/downloads", "/app/data"]

ENV RUTUBE_WORKERS=2
ENV PORT=5000

EXPOSE 5000

# waitress — потоковый WSGI-сервер (подходит для SSE и фоновых воркеров)
CMD ["python", "-c", "from waitress import serve; from app import app; import os; serve(app, host='0.0.0.0', port=int(os.environ.get('PORT', 5000)), threads=8)"]