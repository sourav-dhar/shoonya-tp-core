# Throwaway image for the P0-2 spike measurements (not part of the application).
FROM python:3.12-slim
RUN pip install --no-cache-dir pyarrow==26.0.1 huggingface_hub==2.8.0 celery==5.7.0 redis==8.2.1 requests==2.34.2 fsspec==2026.9.0 \
 && pip freeze > /versions.txt
