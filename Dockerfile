# TestRobin production container — nginx + FastAPI (single worker for WebSocket state)

FROM python:3.11-slim

RUN apt-get update && apt-get install -y \
    nginx \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/nginx/sites-enabled/default

WORKDIR /app

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ /app/backend/
COPY dashboard/ /app/dashboard/
COPY VERSION /app/

COPY nginx/nginx.conf /etc/nginx/conf.d/default.conf
COPY docker/entrypoint.sh /app/docker/entrypoint.sh
RUN chmod +x /app/docker/entrypoint.sh

RUN mkdir -p /app/data/traces /app/data/datasets /app/data/corrections

ENV PORT=8100

EXPOSE 80

ENTRYPOINT ["/app/docker/entrypoint.sh"]
