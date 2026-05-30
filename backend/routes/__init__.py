"""REQ-530: route module split.

backend/main.py exceeded the 1500-line file cap. Routes are being extracted
into per-domain modules under backend/routes/. Each module defines an
APIRouter that main.py mounts via app.include_router(). Routes keep their
existing paths byte-identical — no API contract changes.
"""
