FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py index.html ./
ENV LIVETEXT_HOST=0.0.0.0 LIVETEXT_DB=/data/livetext.sqlite3 HF_HOME=/models
CMD ["python", "-u", "app.py"]

