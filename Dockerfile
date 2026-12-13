FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN pip install "setuptools<81" wheel && pip install torch==2.5.1 torchaudio==2.5.1 --index-url https://download.pytorch.org/whl/cpu && pip install --no-build-isolation openai-whisper==20250625 stable-ts==2.19.1 && pip install fastapi==0.115.12 uvicorn==0.34.3 python-multipart==0.0.20 Pillow==11.2.1 boto3==1.40.45
COPY racksclips/server/app.py racksclips/server/index.html ./
RUN python -m py_compile app.py && python -c "import stable_whisper, app"
CMD ["sh","-c","uvicorn app:app --host 0.0.0.0 --port ${PORT:-8080}"]
