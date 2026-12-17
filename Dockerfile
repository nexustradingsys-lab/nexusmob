FROM python:3.12-slim@sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    STAGE1_ARCHIVE_PATH=/var/lib/nexus-mobile/stage1/runs

WORKDIR /opt/nexus-mobile
COPY pyproject.toml ./
COPY requirements.lock ./
COPY app ./app
COPY data/mission04/nse_equity_derivatives_calendar_2026.json data/mission04/nse_trading_calendar_2027.json ./data/mission04/
COPY --from=kite_scanner kite_scanner/ ./kite_scanner/
COPY docs/sop/v6.0 ./docs/sop/v6.0
RUN --mount=type=cache,id=nexus-pip,target=/root/.cache/pip \
    pip install --retries 5 --timeout 120 -r requirements.lock \
  && pip install --no-cache-dir --no-deps .

RUN mkdir -p /var/lib/nexus-mobile/stage1/runs \
   && mkdir -p /var/lib/nexus-mobile/auth \
   && mkdir -p /var/lib/nexus-mobile/analysis/runs \
    && useradd --system --uid 10001 --create-home nexus \
    && chown -R nexus:nexus /var/lib/nexus-mobile \
   && chmod 700 /var/lib/nexus-mobile/auth
USER 10001:10001

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os; from urllib.request import urlopen; urlopen('http://127.0.0.1:'+os.getenv('PORT','8000')+'/mobile', timeout=3).read(1)" || exit 1
CMD ["python", "-m", "app"]
