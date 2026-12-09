FROM python:3.13-alpine

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    UPSTREAM_URL=https://nattrak.vatsim.net/api/tracks \
    ACCESS_TOKEN=admin123456 \
    PORT=1674 \
    FETCH_MINUTE=40

RUN apk add --no-cache tzdata

WORKDIR /app
COPY app.py /app/app.py

EXPOSE 1674

CMD ["python", "/app/app.py"]
