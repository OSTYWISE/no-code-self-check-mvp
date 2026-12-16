FROM python:3.12-slim

WORKDIR /app
COPY server.py db.py integrations.py ./
COPY static ./static

ENV APP_ENV=production \
    APP_DB=/data/app.db \
    PORT=8765

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8765

CMD ["sh", "-c", "python server.py --host 0.0.0.0 --port \"$PORT\""]
