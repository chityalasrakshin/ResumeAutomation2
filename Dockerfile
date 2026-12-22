FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    STUDIO_HOST=0.0.0.0 STUDIO_REQUIRE_AUTH=true STUDIO_SECURE_COOKIE=true \
    STUDIO_DATA_DIR=/tmp/resume-studio STUDIO_OCR_ENGINE=tesseract
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    libreoffice-writer fonts-dejavu-core libgl1 libglib2.0-0 tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml README.md ./
COPY src/resume_automation ./src/resume_automation
RUN pip install --no-cache-dir --timeout 120 . && useradd --create-home --uid 10001 studio
USER studio
CMD ["sh", "-c", "exec python -m resume_automation.studio --port ${PORT:-10000}"]
