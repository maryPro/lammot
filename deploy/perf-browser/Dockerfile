# Lammot perf-browser: headless Chromium that plays one track and reports when
# audio actually starts.  Built only by docker compose, never published.
#
# The image is deliberately separate from the app image: Chromium plus its
# system libraries add ~700 MB and ~200 MB RSS, which the 2 GB VPS must not pay
# inside the 1400m app container.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Pin the browser version: an unexpected Playwright upgrade changes Chromium
# and would silently move the measured numbers.
RUN pip install playwright==1.49.1 \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY server.py .

ENV PERF_BROWSER_PORT=8001 \
    PERF_APP_INTERNAL_URL=http://app:8000

EXPOSE 8001

CMD ["python", "server.py"]
