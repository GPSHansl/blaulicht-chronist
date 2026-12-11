# Blaulicht-Chronist – Laufzeitumgebung mit eingebauten Skripten
# Fertiges Image: ghcr.io/gpshansl/blaulicht-chronist
FROM python:3.12-slim
LABEL org.opencontainers.image.title="Blaulicht-Chronist" \
      org.opencontainers.image.description="Archiv der Pressemeldungen der Bayerischen Polizei (PostgreSQL, optional Paperless-ngx)" \
      org.opencontainers.image.source="https://github.com/GPSHansl/blaulicht-chronist" \
      org.opencontainers.image.licenses="MIT"
RUN pip install --no-cache-dir requests==2.32.3 psycopg2-binary==2.9.10
ENV TZ=Europe/Berlin PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pressearchiv.py paperless_sync.py schema.sql /app/
RUN useradd --system --no-create-home chronist
USER chronist
ENTRYPOINT ["python", "-I", "/app/pressearchiv.py"]
CMD ["update", "--tage", "7"]
