FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY preempt ./preempt
COPY wsgi.py .

RUN useradd --create-home --uid 10001 drill \
    && chown -R drill:drill /app
USER drill

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=2)"

# 单个同步 worker：演练状态在内存中，多 worker 会导致状态分裂。
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", \
     "--threads", "4", "--timeout", "30", "--access-logfile", "-", "wsgi:application"]
