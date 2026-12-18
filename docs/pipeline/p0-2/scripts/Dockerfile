# Throwaway image for the P0-2 spike measurements (not part of the application).
FROM python:3.12-slim
RUN pip install --no-cache-dir pyarrow huggingface_hub celery redis requests fsspec aiohttp \
 && pip freeze | grep -iE "^(pyarrow|huggingface-hub|celery|redis|requests|fsspec|aiohttp|kombu|billiard|numpy)==" > /versions.txt
