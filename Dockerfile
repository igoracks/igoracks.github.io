FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 RACKS_CAPTIONS_ONLY=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core fontconfig && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN pip install "setuptools<81" wheel && pip install torch==2.5.1 torchaudio==2.5.1 --index-url https://download.pytorch.org/whl/cpu && pip install --no-build-isolation openai-whisper==20250625 stable-ts==2.19.1 && pip install fastapi==0.115.12 uvicorn==0.34.3 python-multipart==0.0.20 Pillow==11.2.1 boto3==1.40.45 fonttools==4.60.1
RUN mkdir -p /usr/local/share/fonts/racks && python -c "import urllib.request; u='https://raw.githubusercontent.com/google/fonts/main/ofl/montserrat/'; urllib.request.urlretrieve(u+'Montserrat%5Bwght%5D.ttf','/tmp/montserrat.ttf'); urllib.request.urlretrieve(u+'OFL.txt','/usr/local/share/fonts/racks/OFL.txt')" && python -c "from fontTools.ttLib import TTFont; from fontTools.varLib.instancer import instantiateVariableFont; f=instantiateVariableFont(TTFont('/tmp/montserrat.ttf'),{'wght':800},updateFontNames=True); f.save('/usr/local/share/fonts/racks/Montserrat-ExtraBold.ttf')" && fc-cache -f && rm /tmp/montserrat.ttf
COPY racksclips/server/app.py racksclips/server/index.html racksclips/server/motion.py racksclips/server/motion_renderer.py racksclips/server/captions.html ./
RUN python -m py_compile app.py motion.py motion_renderer.py && python -c "import stable_whisper, app"
CMD ["sh","-c","uvicorn app:app --host 0.0.0.0 --port ${PORT:-8080}"]
