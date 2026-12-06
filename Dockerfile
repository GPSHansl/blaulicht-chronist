# Laufzeitumgebung für pressearchiv.py (das Skript selbst wird zur Laufzeit eingebunden,
# Änderungen daran wirken also ohne Neubau des Images)
FROM python:3.12-slim
RUN pip install --no-cache-dir requests==2.32.3 psycopg2-binary==2.9.10
ENV TZ=Europe/Berlin PYTHONIOENCODING=utf-8
WORKDIR /app
ENTRYPOINT ["python", "-I", "/app/pressearchiv.py"]
CMD ["update", "--tage", "7"]
