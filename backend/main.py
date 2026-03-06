"""TestRobin Backend — FastAPI application."""

import json
import logging
import os

from fastapi import FastAPI, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from backend.compiler import compile_steps
from backend.parser import parse_test_case

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("testrobin")

app = FastAPI(title="TestRobin", version="0.1.0")

# CORS — allow dashboard and extension origins
ALLOWED_ORIGINS = os.getenv(
    "ALLOWED_ORIGINS",
    "http://localhost:3000",
).split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Active extension connections ---
# session_id -> WebSocket
active_connections: dict[str, WebSocket] = {}


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "testrobin",
        "connections": len(active_connections),
    }


MAX_UPLOAD_SIZE = 5 * 1024 * 1024  # 5 MB


@app.post("/test-cases/upload")
def upload_test_case(file: UploadFile):
    """Upload a test case file and parse it into steps."""
    raw = file.file.read(MAX_UPLOAD_SIZE + 1)
    if len(raw) > MAX_UPLOAD_SIZE:
        return {"error": "File too large (max 5 MB)"}
    content = raw.decode("utf-8")
    parsed = parse_test_case(content, file.filename)
    logger.info("Parsed %d steps from %s", len(parsed["steps"]), file.filename)
    return parsed


@app.post("/test-cases/compile")
def compile_test_case(file: UploadFile):
    """Upload, parse, and compile a test case into executable steps."""
    raw = file.file.read(MAX_UPLOAD_SIZE + 1)
    if len(raw) > MAX_UPLOAD_SIZE:
        return {"error": "File too large (max 5 MB)"}
    content = raw.decode("utf-8")
    parsed = parse_test_case(content, file.filename)
    compiled = compile_steps(parsed["steps"])
    logger.info("Compiled %d steps from %s", len(compiled), file.filename)
    return {
        "title": parsed["title"],
        "source_file": parsed["source_file"],
        "steps": compiled,
    }


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    """WebSocket endpoint for Chrome Extension communication.

    Protocol:
    - Extension connects and sends {"type": "register", "session_id": "..."}
    - Backend sends commands: {"type": "execute_action", "step": N, "action": {...}}
    - Extension responds: {"type": "action_result", "step": N, "data": {...}}
    - Backend sends {"type": "read_dom"} to request page state
    - Extension responds: {"type": "dom_state", "data": {...}}
    """
    await ws.accept()
    session_id = None

    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)
            msg_type = msg.get("type", "unknown")

            if msg_type == "register":
                session_id = msg.get("session_id", "default")
                active_connections[session_id] = ws
                logger.info("Extension registered: %s", session_id)
                await ws.send_json({"type": "registered", "session_id": session_id})

            elif msg_type == "action_result":
                logger.info("Action result for step %s: %s",
                            msg.get("step"), msg.get("data", {}).get("status"))
                # Will be consumed by orchestrator in TR-204

            elif msg_type == "dom_state":
                logger.info("DOM state received: %d elements",
                            msg.get("data", {}).get("elementCount", 0))
                # Will be consumed by orchestrator in TR-204

            elif msg_type == "pong":
                logger.debug("Pong from extension")

            else:
                logger.warning("Unknown message type: %s", msg_type)

    except WebSocketDisconnect:
        logger.info("Extension disconnected: %s", session_id)
    except Exception as e:
        logger.error("WebSocket error: %s", e)
    finally:
        if session_id and session_id in active_connections:
            del active_connections[session_id]


async def send_to_extension(session_id: str, message: dict) -> bool:
    """Send a command to a connected extension."""
    ws = active_connections.get(session_id)
    if not ws:
        logger.warning("No connection for session: %s", session_id)
        return False
    await ws.send_json(message)
    return True
