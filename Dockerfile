FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8080 QC_DATA_DIR=/data HF_HUB_DISABLE_XET=1
WORKDIR /opt/film-qc/app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && python -c "from faster_whisper.utils import download_model; download_model('base', cache_dir='/opt/film-qc/app/models')" \
    && mkdir -p /data && chown -R 10001:10001 /data /opt/film-qc/app/models

COPY server.py quality.py script_match.py serve_web.py ./
COPY web ./web

USER 10001:10001
ENV HF_HUB_OFFLINE=1
EXPOSE 8080
CMD ["python", "-B", "serve_web.py"]
