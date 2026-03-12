# TestRobin production container — Cloud Run (single worker for WebSocket state)

FROM python:3.11-slim

WORKDIR /app

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pre-compile JSX → plain JS (eliminates runtime Babel dependency)
RUN pip install --no-cache-dir nodeenv && nodeenv --prebuilt -p && npm install -g @babel/cli @babel/core @babel/preset-react

COPY backend/ /app/backend/
COPY dashboard/ /app/dashboard/
COPY VERSION /app/

RUN npx babel /app/dashboard/app.js --presets=@babel/preset-react -o /app/dashboard/app.compiled.js

RUN mkdir -p /app/data/traces /app/data/datasets /app/data/corrections

ENV PORT=8080

EXPOSE 8080

CMD ["python", "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--log-level", "info"]
