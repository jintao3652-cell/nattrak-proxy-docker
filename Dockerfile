FROM python:3.13-alpine

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    UPSTREAM_URL=https://api.flycharts.app/track \
    FAA_NAT_URL=https://nms.aim.faa.gov/datanat/nat.json \
    ACCESS_TOKEN=admin123456 \
    PORT=1674 \
    FETCH_MINUTE=0 \
    NAT_CACHE_FILE=/app/data/nat_cache.json

RUN apk add --no-cache tzdata

WORKDIR /app
COPY app.py /app/app.py

EXPOSE 1674

CMD ["python", "/app/app.py"]
