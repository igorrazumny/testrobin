# TestRobin production container — Cloud Run (single worker for WebSocket state)

# Stage 1: Compile JSX → plain JS
FROM node:20-slim AS jsx-build
WORKDIR /build
RUN npm install @babel/cli @babel/core @babel/preset-react @babel/plugin-transform-optional-chaining
COPY dashboard/app.jsx dashboard/folders.jsx dashboard/panels.jsx ./
RUN npx babel app.jsx --presets=@babel/preset-react --plugins=@babel/plugin-transform-optional-chaining -o app.compiled.js
RUN npx babel folders.jsx --presets=@babel/preset-react --plugins=@babel/plugin-transform-optional-chaining -o folders.compiled.js
RUN npx babel panels.jsx --presets=@babel/preset-react --plugins=@babel/plugin-transform-optional-chaining -o panels.compiled.js

# Stage 2: Python app
FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# REQ-584: provision the Chromium binary + its OS deps for headless execution.
# The `playwright` pip package ships the API, NOT the browser; --with-deps
# apt-installs the ~30 shared libs Chromium needs under python:3.11-slim.
RUN playwright install --with-deps chromium

COPY backend/ /app/backend/
COPY dashboard/ /app/dashboard/
COPY --from=jsx-build /build/app.compiled.js /app/dashboard/app.compiled.js
COPY --from=jsx-build /build/folders.compiled.js /app/dashboard/folders.compiled.js
COPY --from=jsx-build /build/panels.compiled.js /app/dashboard/panels.compiled.js
COPY VERSION /app/
# REQ-573 (amended 2026-11-07): the evidence report names the version the image was built from. The
# deploy passes <UTC date>.<short sha of main>, which replaces the repository file's number; without
# the argument (a local build) the file's value stands.
ARG TESTROBIN_VERSION=""
RUN if [ -n "$TESTROBIN_VERSION" ]; then printf '%s\n' "$TESTROBIN_VERSION" > /app/VERSION; fi
# REQ-450 (2026-05-26): ship Alembic config + migrations into the image
# so the startup hook in backend/db/__init__.py can run pending
# migrations against the live Cloud SQL DB. Without this, new columns
# added via Alembic (e.g., REQ-449 applications.draft_script) silently
# never get applied → runtime 500s.
COPY alembic.ini /app/
COPY alembic/ /app/alembic/

RUN mkdir -p /app/data/traces /app/data/datasets /app/data/corrections

ENV PORT=8080

# REQ-522 critical visibility fix 2026-05-29: PYTHONUNBUFFERED=1 +
# PYTHONIOENCODING=utf-8.
#
# Without unbuffered stdout/stderr, Python's logger.info(...) calls
# stack in the process buffer indefinitely on a long-running WebSocket
# service (the process never gracefully terminates → buffer never
# flushes → Cloud Logging never sees a single application log line).
# Symptom: `gcloud logging logs list` shows NO run.googleapis.com/stdout
# or /stderr stream for the testrobin service, only /requests.
#
# Production consequence (2026-05-29): a step-15 confirmation-loop
# exhaustion bug went undebuggable because we could not read the
# REQ-521 step_intent telemetry, the REQ-052 round-by-round AI
# replies, or any logger.info / logger.warning emitted by the
# orchestrator. Without them a failing run cannot be diagnosed.
#
# Both env vars must be set BEFORE the Python interpreter starts —
# setting them inside the app is too late. uvicorn's --log-level info
# is a separate concern (uvicorn's own access logs); the
# PYTHONUNBUFFERED env governs ALL Python-level writes including the
# application logger.
ENV PYTHONUNBUFFERED=1
ENV PYTHONIOENCODING=utf-8

EXPOSE 8080

# REQ-594 phase 2 step 2: one process serves the app on 8080 and, once a certificate is configured, on TLS
# at 8443, after waiting for a resuming database (backend/serve.py). Still a single worker, as before.
CMD ["python", "-u", "-m", "backend.serve"]
