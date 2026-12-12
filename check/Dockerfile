FROM prom/prometheus:v3.5.0 AS prom

FROM python:3.12-slim
COPY --from=prom /bin/promtool /usr/local/bin/promtool
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY check.py .
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/app/check.py"]
