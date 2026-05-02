FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN adduser --disabled-password --gecos "" --uid 10001 appuser

WORKDIR /app

COPY mail-triage-docker/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY mail-triage-docker/app /app
COPY mail-triage-docker/docker-entrypoint.sh /usr/local/bin/mail-triage-docker-entrypoint

RUN chmod 755 /usr/local/bin/mail-triage-docker-entrypoint \
    && chown -R appuser:appuser /app

USER appuser

ENTRYPOINT ["mail-triage-docker-entrypoint"]
CMD ["sh", "-lc", "uvicorn main:app --host 0.0.0.0 --port \"${MAIL_TRIAGE_PORT:-8742}\""]