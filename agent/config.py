"""TestRobin Agent configuration."""

import os

# Backend connection
BACKEND_URL = os.getenv("TESTROBIN_BACKEND_URL", "ws://localhost:8000/ws/agent")
AGENT_ID = os.getenv("TESTROBIN_AGENT_ID", "local-agent-1")

# Execution safety
ACTION_DELAY_MS = int(os.getenv("TESTROBIN_ACTION_DELAY_MS", "200"))
SCREENSHOT_DELAY_MS = int(os.getenv("TESTROBIN_SCREENSHOT_DELAY_MS", "300"))

# Screen bounds (0 = auto-detect)
SCREEN_WIDTH = int(os.getenv("TESTROBIN_SCREEN_WIDTH", "0"))
SCREEN_HEIGHT = int(os.getenv("TESTROBIN_SCREEN_HEIGHT", "0"))

# Vision AI
VISION_MODEL = os.getenv("TESTROBIN_VISION_MODEL", "gpt-4o")
VISION_API_URL = os.getenv("TESTROBIN_VISION_API_URL", "https://coldvault.ai/api/v1/query")
VISION_API_KEY = os.getenv("TESTROBIN_VISION_API_KEY", "")

# Logging
LOG_LEVEL = os.getenv("TESTROBIN_LOG_LEVEL", "INFO")
