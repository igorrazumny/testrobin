# TestRobin production container — Cloud Run (single worker for WebSocket state)

# Stage 1: Compile JSX → plain JS
FROM node:20-slim AS jsx-build
WORKDIR /build
RUN npm install @babel/cli @babel/core @babel/preset-react @babel/plugin-transform-optional-chaining
COPY dashboard/app.jsx .
RUN npx babel app.jsx --presets=@babel/preset-react --plugins=@babel/plugin-transform-optional-chaining -o app.compiled.js

# Stage 2: Python app
FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ /app/backend/
COPY dashboard/ /app/dashboard/
COPY --from=jsx-build /build/app.compiled.js /app/dashboard/app.compiled.js
COPY VERSION /app/
# REQ-450 (2026-05-26): ship Alembic config + migrations into the image
# so the startup hook in backend/db/__init__.py can run pending
# migrations against the live Cloud SQL DB. Without this, new columns
# added via Alembic (e.g., REQ-449 applications.draft_script) silently
# never get applied → runtime 500s.
COPY alembic.ini /app/
COPY alembic/ /app/alembic/

RUN mkdir -p /app/data/traces /app/data/datasets /app/data/corrections

ENV PORT=8080

EXPOSE 8080

CMD ["python", "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--log-level", "info"]
