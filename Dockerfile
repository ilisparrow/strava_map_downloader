FROM python:3.12-slim

WORKDIR /app
COPY hub/requirements.txt hub/requirements.txt
RUN pip install --no-cache-dir -r hub/requirements.txt

COPY hub/ hub/
COPY contrib/contribute.py contrib/contribute.py

ENV DB_PATH=/data/hub.sqlite PYTHONUNBUFFERED=1
USER 1000:1000
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=4)"
CMD ["uvicorn", "hub.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]
